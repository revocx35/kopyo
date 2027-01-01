"""ADM's MCP server for download agents (Streamable HTTP, JSON responses, tools only, stateless).

Each job gets its own bearer token (`adj_...`, 256-bit, only its SHA-256 stored), handed to the agent's Claude
Code through telerouter's per-session MCP config. The token reaches exactly one request and one library, and
dies when the job ends. There is no tool that reads or writes outside that library, and no tool that runs
anything on the ADM host.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import shlex
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .. import __version__, dubsync
from ..db import loads
from ..probe import ProbeError, probe, probe_audio
from ..security import Locked, bearer, new_token, token_hash
from . import dubworker, library, sandbox
from .config import via_telerouter
from .store import ACTIVE

log = logging.getLogger("kopyo.adm.mcp")

PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
MAX_BODY = 128 * 1024
S = {"type": "string"}
STAGES = ["searching", "downloading", "verifying", "uploading", "importing", "other"]
FILENAME_RE = re.compile(r"^[^/\\\x00-\x1f]{1,200}$")
INSTRUCTIONS = ("ADM (agentic download manager): you are fulfilling one media request. get_request first; "
                "list_library before naming files; start_upload + curl + import_media per file; then "
                "complete_request or fail_request.")


class ToolError(Exception):
    def __init__(self, message, *, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class Tool:
    name: str
    description: str
    schema: dict
    fn: Callable[..., Awaitable[Any]]


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


def _wrong(v: Any, schema: dict) -> str:
    """Why an argument does not fit its schema (the small part of JSON Schema used here), '' = fine."""
    want = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}.get(schema.get("type", ""))
    if want and (not isinstance(v, want) or isinstance(v, bool) and want is not bool):
        return f"must be of type {schema['type']}"
    if "minimum" in schema and v < schema["minimum"] or "maximum" in schema and v > schema["maximum"]:
        return "out of range"
    return "must be one of " + ", ".join(schema["enum"]) if "enum" in schema and v not in schema["enum"] else ""


def free_in(folder: str) -> int:
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return shutil.disk_usage(folder).free


class McpServer:
    def __init__(self, state):
        self.st = state
        self.tools: dict[str, Tool] = {}
        self.imports: dict[str, asyncio.Task] = {}      # upload id -> its import, while it runs or until its result is read
        self.closing = False
        self.dubs = None
        self.playing = lambda: False
        self.sync_queue = dubsync.SyncQueue()
        self.running_dubs = {}
        self.preparing = {}
        self.st.jobs.importing_dub = lambda rid: any(key[0] == rid for key in self.running_dubs)
        self.syncing = {}
        self._define()

    async def _prepare_reference(self, rid, mid):
        """Overlap a single movie's likely stereo-dub analysis with search, only when idle."""
        ctx, queue = self.st.ctx, self.sync_queue
        try:
            m = ctx.db.one("SELECT * FROM media WHERE id=? AND gone=0", (mid,))
            info = loads(m["probe"], {}) if m else {}
            if not info.get("audio") or queue.running or queue.waiting or self.playing():
                return
            audio = next((a for a in info["audio"] if a.get("default")), info["audio"][0])
            mixed = audio["channels"] >= 5
            key = ((mid, m["size"], m["mtime"]), mixed, m["path"], audio["index"], audio["channels"],
                   float(info.get("duration") or 0))
            if key in queue.cache:
                return

            def check(_=0):
                if self.closing or self.playing() or any(t[0] < 1000 for t in queue.waiting) or (self.st.db.request(rid) or {}).get("state") not in ACTIVE:
                    raise dubsync.SyncError("Stopped background analysis")

            async with queue.slot(1000, self.playing, check), ctx.opened(m["path"]) as fd:
                st = await ctx.fs(os.fstat, fd, wait=10)
                if (st.st_size, st.st_mtime) != (m["size"], m["mtime"]):
                    return
                result = await dubsync._stream_envelope(ctx.settings.ffmpeg, m["path"], audio["index"], audio["channels"],
                                                        True, fd=fd, on_seconds=check, front_pair=mixed)
                queue.remember(key, result)
        except Exception:
            # A failed prediction must never fail the import. Normal sync will do its own analysis.
            log.debug("Background analysis skipped for %s", rid, exc_info=True)

    async def stop(self) -> None:
        """Kopyo shuts down: copies stop and leave nothing behind, finished ones are written down. The agent asks again later."""
        self.closing = True
        for task in self.preparing.values():
            task.cancel()
        await asyncio.gather(*self.preparing.values(), return_exceptions=True)
        if self.imports:
            _done, stuck = await asyncio.wait(self.imports.values(), timeout=15)
            for t in stuck:                             # a share that hangs. Its thread can't be stopped, but nobody listens to
                t.cancel()                              # it any more; the next import_media finds out what became of the file
            if stuck:
                await asyncio.wait(stuck, timeout=2)

    # -- auth ---------------------------------------------------------------------------------------
    def job_for(self, request_or_headers) -> dict | None:
        headers = getattr(request_or_headers, "headers", request_or_headers)
        tok = bearer(headers)
        if re.fullmatch(r"adw_[A-Za-z0-9_-]{32,120}", tok):
            digest = token_hash(tok)
            for j in self.st.db.q("SELECT * FROM requests WHERE state IN ('starting','working')"):
                if hmac.compare_digest(loads(j["runtime"], {}).get("dub", {}).get("worker_hash", ""), digest):
                    return j | {"worker": digest}
            return None
        if not tok.startswith("adj_"):
            return None
        j = self.st.db.by_token(token_hash(tok))
        return j if j and j["state"] in ACTIVE else None

    async def _lib(self, job: dict):
        lib = self.st.store.library(job["library_id"])
        if not lib or not lib.enabled:
            raise ToolError("the request's library is gone or disabled; call fail_request")
        try:
            root = await self.st.fs(library.root_of, lib.path, self.st.settings.media_roots, wait=30)
        except (library.LibraryError, OSError) as e:
            raise ToolError(f"the library is not available right now: {e}", retry_after=30) from e
        return lib, root

    def _base(self, job: dict) -> str:
        """Where this job's agent reaches ADM: its SSH tunnel (http://127.0.0.1:port) or the configured address."""
        # from the machine itself, not the job's saved runtime: the agent's first calls can arrive before ADM
        # has stored the runtime of the turn it just started (that race once handed out an empty upload URL)
        runner = job.get("runner") or "telerouter"
        if runner == sandbox.RUNNER:
            return sandbox.BASE
        if not via_telerouter(runner):
            m = next((x for x in self.st.store.config.machines if x.id == runner), None)
            if m:
                return f"http://127.0.0.1:{m.tunnel_port}"
        return self.st.store.config.agent.adm_url

    def _curl(self, base: str, uid: str, token: str, local_name: str) -> str:
        """The upload command. Through an SSH tunnel: plain loopback HTTP (SSH encrypts it). With ADM's own
        certificate: curl pins its key (checked on every connection; -k only skips the public-CA chain check a
        private certificate can't pass). With an own certificate: normal verification."""
        url = f"{base}/upload/{uid}"
        tls = ""
        if url.startswith("https://") and self.st.spki_pin and not self.st.own_cert:
            tls = f"--pinnedpubkey {shlex.quote('sha256//' + self.st.spki_pin)} -k "
        return (f"curl --fail-with-body -sS {tls}-H {shlex.quote('Authorization: Bearer ' + token)} "
                f"-T {shlex.quote(local_name)} {shlex.quote(url)}")

    # -- tools --------------------------------------------------------------------------------------
    def _define(self) -> None:
        def tool(name, desc, schema):
            def deco(fn):
                self.tools[name] = Tool(name, desc, schema, fn)
                return fn
            return deco

        db = self.st.db

        @tool("get_request", "The media request you are fulfilling, its target library and the upload rules.", _obj({}))
        async def get_request(job):
            lib, _root = await self._lib(job)
            rt = db.runtime(job["id"])
            dub = rt.get("dub")
            out = {"id": job["id"], "kind": job["kind"], "title": job["title"], "year": job["year"],
                   "details": job["details"], "notes": job["notes"],
                   "target_folder": job["folder"],
                   "library": {"name": lib.name, "kind": lib.kind,
                               "allowed_file_types": sorted(library.ALLOWED[lib.kind])},
                   "owner_guidance": self.st.store.config.agent.guidance,
                   "uploads": ("start_upload(filename, size_bytes) per audio file gives a curl command; "
                               "then import_dub(upload_id, media_id) immediately for each ready file, without waiting for other downloads"
                               if dub else
                               "start_upload(filename, size_bytes) per file gives a curl command with a one-time "
                               "token for that file; then import_media(upload_id, path)"),
                   "imported_so_far": [i["path"] for i in db.imports(job["id"])]}
            if dub:
                # A fast agent can reach the tools before the session poll reports it working.
                db.move(job["id"], ("starting",), state="working", stage="searching")
                if len(dub["targets"]) > 1:
                    out["uploads"] = "Use dub_worker only. Supply original unmodified sources. Two rejected sources per episode maximum."
                out["dub"] = {k: v for k, v in dub.items() if k != "worker_hash"}
            return out

        @tool("worker_alive", "Check whether a background dub worker can continue.", _obj({}))
        async def worker_alive(job):
            rt = db.runtime(job["id"])
            if not rt.get("dub", {}).get("worker_hash"):
                raise ToolError("no worker registered")
            rt["dub"]["worker_seen"] = time.time()
            db.set_runtime(job["id"], rt)
            return {"ok": True, "imported": rt["dub"].get("imported_targets", [])}

        @tool("dub_worker", "Register the SHA256 hex digest of the local .dub-key and return the background worker command.",
              _obj({"digest": S}, ["digest"]))
        async def dub_worker(job, digest: str):
            rt = db.runtime(job["id"])
            dub = rt.get("dub")
            if not dub or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ToolError("expected a dub request and a SHA256 hex digest")
            base = self._base(job).rstrip("/")
            if not (base.startswith("https://") or re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]+", base)):
                raise ToolError("worker needs HTTPS or a local tunnel")
            targets = [t["media_id"] for t in dub["targets"] if t["media_id"] not in dub.get("imported_targets", [])]
            code = dubworker.bootstrap(base, self.st.tls_ca_pem, targets)
            dub["worker_hash"] = digest
            dub["worker_seen"] = time.time()
            db.set_runtime(job["id"], rt)
            return {"command": "umask 077; nohup python3 -I -c " + shlex.quote(code) + " </dev/null >dub-worker.log 2>&1 &"}

        @tool("report_progress", "Tell the owner what you are doing now (shown in ADM).",
              _obj({"stage": {"type": "string", "enum": STAGES},
                    "message": {**S, "description": "one line, e.g. 'downloading 1080p WEB-DL, 4.2 GB'"},
                    "percent": {"type": "number", "minimum": 0, "maximum": 100}}, ["stage", "message"]))
        async def report_progress(job, stage: str, message: str, percent: float | None = None):
            if stage not in STAGES:
                raise ToolError(f"stage must be one of {', '.join(STAGES)}")
            msg = " ".join(str(message).split())[:300]
            db.update(job["id"], stage=stage, message=msg, progress=percent,
                      state="working" if job["state"] == "starting" else job["state"])
            db.event(job["id"], "progress", f"{stage}: {msg}" + (f" ({percent:.0f}%)" if percent is not None else ""))
            dub = db.runtime(job["id"]).get("dub")
            rid = job["id"]
            if (job["runner"] == sandbox.RUNNER and stage == "searching" and job["kind"] == "movies"
                    and dub and len(dub["targets"]) == 1 and rid not in self.preparing):
                task = asyncio.create_task(self._prepare_reference(rid, dub["targets"][0]["media_id"]))
                self.preparing[rid] = task
                task.add_done_callback(lambda _: self.preparing.pop(rid, None))
            if dub and dub.get("worker_hash"):
                return {"ok": True, "note": "Check dub-worker.log. Map a different source for failed targets after starting the others."}
            if job["kind"] == "shows" and dub:
                return {"ok": True, "note": "Start dub_worker now for multiple targets. Process each ready episode "
                        "immediately while the others download. All targets must be imported before complete_request."}
            return {"ok": True}

        @tool("list_library", "Folders and files in the target library (relative paths). Start at the top, then "
              "look inside a few existing entries to copy their naming and nesting.",
              _obj({"path": {**S, "description": "folder inside the library; '' = the top"},
                    "depth": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1}}))
        async def list_library(job, path: str = "", depth: int = 1):
            _lib, root = await self._lib(job)
            try:
                return await self.st.fs(library.tree, root, path, int(depth), wait=120)
            except OSError as e:
                raise ToolError("the library does not answer right now") from e
            except library.LibraryError as e:
                raise ToolError(str(e)) from e

        @tool("find_in_library", "Search the library's folder and file names (all words must match), e.g. to see "
              "whether the title is already there.", _obj({"query": S}, ["query"]))
        async def find_in_library(job, query: str):
            _lib, root = await self._lib(job)
            return {"matches": await self.st.fs(library.find, root, str(query)[:200])}

        @tool("start_upload", "Announce one finished file you will import. Returns an upload id and the curl "
              "command that sends the file to ADM (run it from the folder the file is in).",
              _obj({"filename": {**S, "description": "the local file name, e.g. Movie.2024.1080p.mkv"},
                    "upload_digest": {**S, "description": "Reserved for the automated dub worker"},
                    "size_bytes": {"type": "integer", "minimum": 1}}, ["filename", "size_bytes"]))
        async def start_upload(job, filename: str, size_bytes: int, upload_digest: str = ""):
            lib, _root = await self._lib(job)
            name = os.path.basename(str(filename).strip())
            if not FILENAME_RE.match(name):
                raise ToolError("give the plain file name")
            library.check_ext(lib.kind, library.PurePosixPath(name))
            size = int(size_bytes)
            cap = self.st.settings.max_upload_gb * 1024 ** 3
            if size > cap:
                raise ToolError(f"files over {self.st.settings.max_upload_gb} GB are refused")
            free = await self.st.fs(free_in, self.st.settings.staging, wait=30)
            # no waiting from here on: two uploads must not both count on the same space
            if size + db.upload_backlog() + 2 * 1024 ** 3 > free:
                raise ToolError(f"ADM has only {free / 1024 ** 3:.1f} GB free for uploads", retry_after=30)
            if len([u for u in db.uploads(job["id"]) if u["state"] == "open"]) >= 50:
                raise ToolError("too many unfinished uploads for this request")
            if upload_digest and not re.fullmatch("[0-9a-f]{64}", upload_digest):
                raise ToolError("invalid upload digest")
            token = new_token("adu_")
            u = db.new_upload(job["id"], name, size, upload_digest or token_hash(token))
            db.event(job["id"], "progress", f"uploading {name} ({human(size)})")
            if upload_digest:
                return {"upload_id": u["id"]}
            base = self._base(job)
            is_dub = bool(db.runtime(job["id"]).get("dub"))
            return {"upload_id": u["id"], "url": f"{base}/upload/{u['id']}",
                    "command": self._curl(base, u["id"], token, name),
                    "resume": "if it breaks off: upload_status, then the same command with "
                              "-C <received_bytes> to continue",
                    "then": "import_dub(upload_id, media_id)" if is_dub else "import_media(upload_id, path inside the library)"}

        @tool("upload_status", "How many bytes of an upload arrived.", _obj({"upload_id": S}, ["upload_id"]))
        async def upload_status(job, upload_id: str):
            u = db.upload(str(upload_id))
            if not u or u["request_id"] != job["id"]:
                raise ToolError("no such upload")
            return {"upload_id": u["id"], "filename": u["filename"], "size": u["size"], "received_bytes": u["received"],
                    "state": u["state"]}

        @tool("import_media", "Put an uploaded file into the library at `path` (relative to the library root, "
              "folders are created). Never overwrites. Name it like the existing entries.",
              _obj({"upload_id": S,
                    "path": {**S, "description": "e.g. 'Dune (2021)/Dune (2021).mkv' or "
                                                  "'Show/Season 01/Show - S01E02 - Title.mkv'"}},
                   ["upload_id", "path"]))
        async def import_media(job, upload_id: str, path: str):
            if db.runtime(job["id"]).get("dub"):
                raise ToolError("this is a dub job; use import_dub(upload_id, media_id) so the audio is auto-synced")
            lib, root = await self._lib(job)
            u = db.upload(str(upload_id))
            if not u or u["request_id"] != job["id"]:
                raise ToolError("no such upload")
            if u["state"] == "imported":                    # asked again after the answer got lost, or after a long copy
                self.imports.pop(u["id"], None)
                return {"imported": u["placed"], "library": lib.name, "size": u["size"]}
            if u["state"] != "complete":
                raise ToolError(f"the upload is {u['state']} ({u['received']} of {u['size']} bytes)")
            if job["folder"] and not str(library.clean_rel(str(path))).startswith(job["folder"].rstrip("/") + "/"):
                raise ToolError(f"this request's files belong in '{job['folder']}/': other software watches that exact folder")
            # a large file on a slow share takes longer than an agent waits for an answer: the copy goes on by itself
            task = self.imports.get(u["id"])
            if not task:
                task = self.imports[u["id"]] = asyncio.create_task(self._import(job["id"], u["id"], lib, root, str(path)))
                task.add_done_callback(lambda t: t.cancelled() or t.exception())
            await asyncio.wait({task}, timeout=45)
            if not task.done():
                return {"state": "importing", "note": "still copying. Call import_media again with the same arguments in a minute"}
            self.imports.pop(u["id"], None)
            return task.result()

        @tool("import_dub", "Auto-sync an uploaded dub audio file against an existing library video and save it as a .mka sidecar next to the video.",
              _obj({"upload_id": S,
                    "background": {"type": "boolean"},
                    "media_id": {"type": "integer", "minimum": 1, "description": "media_id from get_request().dub.targets"}},
                   ["upload_id", "media_id"]))
        async def import_dub(job, upload_id: str, media_id: int, background: bool = False):
            lib, root = await self._lib(job)
            dub = db.runtime(job["id"]).get("dub")
            if not dub:
                raise ToolError("this request is not a dub job; use import_media")
            target = next((t for t in dub.get("targets") or [] if int(t["media_id"]) == int(media_id)), None)
            if not target:
                raise ToolError(f"media_id {media_id} is not one of this job's dub targets")
            u = db.upload(str(upload_id))
            if not u or u["request_id"] != job["id"]:
                raise ToolError("no such upload")
            if u["state"] == "imported":
                want_rel = str(library.clean_rel(str(target["dub_rel"])))
                if u["placed"] != want_rel:
                    raise ToolError("this upload was already imported for a different target")
                self.imports.pop(u["id"], None)
                return {"imported": u["placed"], "library": lib.name, "media_id": int(media_id), "lang": dub["lang"]}
            if u["state"] != "complete":
                raise ToolError(f"the upload is {u['state']} ({u['received']} of {u['size']} bytes)")
            rejected = dub.get("rejected", {}).get(str(media_id), [])
            if u["id"] not in self.imports and (u["id"] in rejected or len(rejected) >= 2):
                raise ToolError("Source already rejected or episode limit reached. Continue with other episodes.")
            key = (job["id"], media_id)
            task = self.imports.get(u["id"])
            if task and getattr(task, "dub_key", None) != key:
                raise ToolError("upload already assigned to a different episode")
            if not task:
                if media_id in dub.get("imported_targets", []):
                    raise ToolError("this episode was already imported")
                if key in self.running_dubs:
                    raise ToolError("this episode is already syncing")
                async def attempt():
                    try:
                        return await self._import_dub(job["id"], u["id"], lib, root, target, dub)
                    except ToolError as exc:
                        if not exc.retry_after:
                            rt = db.runtime(job["id"])
                            rt["dub"].setdefault("rejected", {}).setdefault(str(media_id), []).append(u["id"])
                            db.set_runtime(job["id"], rt)
                            db.event(job["id"], "system", f"Rejected dub for media {media_id}. Continuing with other episodes.")
                        raise

                task = self.imports[u["id"]] = asyncio.create_task(attempt())
                task.dub_key = key
                self.running_dubs[key] = task
                task.add_done_callback(lambda t: self.running_dubs.pop(key, None))
                task.add_done_callback(lambda t: t.cancelled() or t.exception())
            if not background:
                await asyncio.wait({task}, timeout=90)
            elif not task.done():
                return {"state": "importing"}
            if not task.done():
                return {"state": "importing", "note": "still syncing and placing the dub. Call import_dub again with the same arguments in a minute"}
            self.imports.pop(u["id"], None)
            return task.result()

        @tool("complete_request", "Finish the request after importing everything. Ends the job.",
              _obj({"summary": {**S, "description": "what you imported, the quality and where it came from"}},
                   ["summary"]))
        async def complete_request(job, summary: str):
            dub = db.runtime(job["id"]).get("dub")
            if any(not t.done() and (db.upload(uid) or {}).get("request_id") == job["id"] for uid, t in self.imports.items()):
                tool = "import_dub" if dub else "import_media"
                raise ToolError(f"a file is still being copied into the library: call {tool} again until it says imported")
            if dub:
                imported = set(dub.get("imported_targets") or [])
                missing = [t["media_id"] for t in dub["targets"] if t["media_id"] not in imported]
                if missing:
                    ids = ", ".join(map(str, missing[:20]))
                    raise ToolError(f"{len(missing)} dub targets still missing (media IDs: {ids}). "
                                    "Call import_dub for each remaining target. Check get_request for the full list. "
                                    "If some are unavailable, finish the others then use fail_request with the reasons.")
            elif not any(library.PurePosixPath(i["path"]).suffix.lower() in library.VIDEO for i in db.imports(job["id"])):
                raise ToolError("no video was imported yet: import_media first (or fail_request)")
            await self.st.jobs.finish(job["id"], "done", summary=str(summary)[:4000], by_agent=True)
            return {"ok": True, "note": "thanks; delete the job folder's downloads now. ADM will close this session."}

        @tool("fail_request", "Give up on the request with the reason (nothing usable found, ...). Ends the job.",
              _obj({"reason": S}, ["reason"]))
        async def fail_request(job, reason: str):
            if self.st.jobs.importing_dub(job["id"]):
                raise ToolError("a dub is still importing, wait for import_dub before failing the request")
            rt = db.runtime(job["id"])
            dub = rt.get("dub")
            if dub and dub.get("targets"):
                imported = set(dub.get("imported_targets") or [])
                rejected = dub.get("rejected") or {}
                checked = set(dub.get("fallback_checked") or [])
                missing = [t["media_id"] for t in dub["targets"] if t["media_id"] not in imported]
                if not missing:
                    raise ToolError("every dub target is already imported: call complete_request instead of fail_request")
                untried = [mid for mid in missing if len(rejected.get(str(mid), [])) < 2 and mid not in checked]
                if untried:
                    dub["fallback_checked"] = sorted(checked | set(untried))
                    db.set_runtime(job["id"], rt)
                    ids = ", ".join(map(str, untried[:20]))
                    db.event(job["id"], "system", f"Refused early failure; requiring another independent source for media IDs: {ids}")
                    raise ToolError(
                        f"Before failing, search for and try another independent source (not another server or variant of "
                        f"the failed source) for missing media IDs: {ids}. Keep existing imports intact and report "
                        f"stage='searching' while looking. Call fail_request again only if another independent source is also unavailable."
                    )
            await self.st.jobs.finish(job["id"], "failed", error=str(reason)[:2000], by_agent=True)
            return {"ok": True}

    async def _import(self, rid: str, uid: str, lib, root, path: str) -> dict:
        db, src = self.st.db, self.st.jobs.staged(uid)
        u = db.upload(uid)
        if u["placed"] and u["placed"] == str(library.clean_rel(path)) and \
                await asyncio.to_thread(library.was_placed, src, root, path, u["made"]):
            db.imported(uid, rid, lib.id, u["placed"], u["size"])               # Kopyo was stopped right after the copy
            self.st.pool.submit(src.unlink, True)
            return {"imported": u["placed"], "library": lib.name, "size": u["size"]}
        if library.PurePosixPath(path).suffix.lower() in library.VIDEO:
            try:
                info = await probe(self.st.settings.ffprobe, str(src))
                if not info["duration"]:
                    raise ProbeError("it has no length")
            except ProbeError as e:
                raise ToolError(f"this is not a video that can be played ({e}); find another copy") from e

        def wanted() -> bool:
            return not self.closing and active()

        def active() -> bool:
            return (db.request(rid) or {}).get("state") in ACTIVE
        try:
            db.set_upload(uid, placed=str(library.clean_rel(path)), made="")         # so that a crash after the copy is no riddle
            rel, size, new = await asyncio.to_thread(library.place, src, root, lib.kind, path, wanted,
                                                     lambda which: db.set_upload(uid, made=which))
        except library.LibraryError as e:
            raise ToolError(str(e)) from e
        except OSError as e:
            raise ToolError(f"could not write into the library ({e.__class__.__name__}: {e.strerror})") from e
        if not active():
            await asyncio.to_thread(library.take_back, root, rel, new)
            raise ToolError("the request has ended")
        db.imported(uid, rid, lib.id, rel, size)
        self.st.pool.submit(src.unlink, True)
        db.update(rid, progress=None, stage="importing", message=f"imported {rel}")
        db.event(rid, "import", f"{lib.name}: {rel} ({human(size)})")
        return {"imported": rel, "library": lib.name, "size": size}

    async def _import_dub(self, rid: str, uid: str, lib, root, target: dict, dub: dict) -> dict:
        db, src = self.st.db, self.st.jobs.staged(uid)
        ctx = self.st.ctx
        mid = int(target["media_id"])
        lang_code = str(dub["lang"])
        lang_name = str(dub.get("lang_name") or lang_code)
        m = ctx.db.one("SELECT * FROM media WHERE id=? AND gone=0", (mid,))
        vinfo = loads(m["probe"], None) if m else None
        if not m or not vinfo:
            raise ToolError("the target video is no longer in the library")
        pinned = (m["size"], m["mtime"])
        try:
            dinfo = await probe_audio(ctx.settings.ffprobe, str(src))
            if not dinfo["duration"]:
                raise ProbeError("audio has no length")
        except ProbeError as e:
            raise ToolError(f"this is not a playable audio file ({e}); find another copy") from e

        free = await self.st.fs(free_in, self.st.settings.staging, wait=30)
        if free < max(src.stat().st_size * 2, 512 * 1024 * 1024):
            raise ToolError("not enough free staging space to render the synced dub", retry_after=30)

        synced = src.with_suffix(".synced.mka")
        shown = -1

        def check_active():
            if self.closing or (db.request(rid) or {}).get("state") not in ACTIVE:
                raise ToolError("the request has ended or Kopyo is restarting", retry_after=30)

        def syncing(percent: float) -> None:
            nonlocal shown
            if int(percent) == shown and percent > 0:
                return
            check_active()
            if int(percent) == shown or self.syncing.setdefault(rid, uid) != uid:
                return
            shown = int(percent)
            db.update(rid, stage="verifying", progress=shown, message=f"auto-syncing {lang_name} dub")
        try:
            try:
                priority = next(i for i, t in enumerate(dub["targets"]) if t["media_id"] == mid)
                if rid in self.preparing:
                    task = self.preparing[rid]
                    ref = next((a for a in vinfo["audio"] if a.get("default")), vinfo["audio"][0])
                    a, b = ref["channels"], dinfo["audio"][0]["channels"]
                    mismatch = (a >= 5) != (min(a, b) == 2 and max(a, b) >= 5)
                    if mismatch or abs(float(vinfo.get("duration") or 0) - dinfo["duration"]) <= 2:
                        task.cancel()  # Let the seven-sample check run immediately.
                    await asyncio.wait([task])
                async with self.sync_queue.slot(priority, self.playing, check_active), ctx.opened(m["path"]) as vfd:
                    syncing(0)
                    plan = await dubsync.plan_sync(ctx.settings.ffmpeg, ctx.settings.ffprobe, m["path"], vinfo, str(src), video_fd=vfd,
                                                   on_progress=syncing, cache_key=(mid, *pinned), queue=self.sync_queue)
                    await dubsync.render_synced(ctx.settings.ffmpeg, str(src), dinfo, plan, synced,
                                                lang_code=lang_code, title=lang_name, ffprobe=ctx.settings.ffprobe)
                out_info = await probe_audio(ctx.settings.ffprobe, str(synced))
            except dubsync.SyncSlow as e:
                raise ToolError("Kopyo could not read the files fast enough to sync them. Nothing is wrong with this dub: don't look for "
                                "another copy. Wait five minutes, then call import_dub again with the same arguments.", retry_after=300) from e
            except dubsync.SyncError as e:
                raise ToolError(f"Auto-sync failed: {e} Find another dubbed copy and try again.") from e
            except (ProbeError, OSError) as e:
                raise ToolError(f"Could not sync this dub ({e}); try another copy.") from e

            # Verify the target video was not replaced while syncing
            m_now = ctx.db.one("SELECT size, mtime, gone FROM media WHERE id=?", (mid,))
            if not m_now or m_now["gone"] or (m_now["size"], m_now["mtime"]) != pinned:
                raise ToolError("the target video changed while syncing; retry the dub request")

            def active() -> bool:
                return (db.request(rid) or {}).get("state") in ACTIVE

            def wanted() -> bool:
                return not self.closing and active()

            dub_rel = str(target["dub_rel"])
            try:
                db.set_upload(uid, placed=str(library.clean_rel(dub_rel)), made="")
                rel, size, new = await asyncio.to_thread(library.place, synced, root, lib.kind, dub_rel, wanted,
                                                         lambda which: db.set_upload(uid, made=which))
            except library.LibraryError as e:
                raise ToolError(str(e)) from e
            except OSError as e:
                raise ToolError(f"could not write into the library ({e.__class__.__name__}: {e.strerror})") from e

            if not active():
                await asyncio.to_thread(library.take_back, root, rel, new)
                raise ToolError("the request has ended")
        finally:
            if self.syncing.get(rid) == uid:
                del self.syncing[rid]
            synced.unlink(missing_ok=True)

        full_path = str(root / rel)
        mark = f"{new.st_ino}:{new.st_size}:{new.st_mtime_ns}" if new is not None else ""
        if self.dubs:
            self.dubs.attach(mid, lang_code, full_path, out_info, plan, title=lang_name, mark=mark, source="adm")
        # Record verified import on the dub runtime so complete_request enforces import_dub
        rt = db.runtime(rid)
        if "dub" in rt:
            done_ids = list(rt["dub"].get("imported_targets") or [])
            if mid not in done_ids:
                done_ids.append(mid)
            rt["dub"]["imported_targets"] = done_ids
            db.set_runtime(rid, rt)
        db.imported(uid, rid, lib.id, rel, size)
        self.st.pool.submit(src.unlink, True)
        summary = f"synced {rel} ({plan.mode}, offset {plan.offset:+.3f}s, ratio {plan.ratio:.5f}, conf {plan.confidence:.2f})"
        if rid in self.syncing:
            db.update(rid, nudges=0)
        else:
            db.update(rid, nudges=0, progress=None, stage="importing", message=summary)
        db.event(rid, "import", f"{lib.name}: {summary}")
        return {"imported": rel, "library": lib.name, "size": size, "media_id": mid, "lang": lang_code,
                "sync": {"offset_s": plan.offset, "ratio": plan.ratio, "confidence": plan.confidence,
                         "mode": plan.mode, "anchors": plan.anchors, "fine_std_ms": plan.fine_std_ms,
                         "playback_delay_s": plan.playback_delay}}

    # -- protocol -----------------------------------------------------------------------------------
    async def handle(self, request: Request, ip: str, throttle) -> Response:
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        if request.headers.get("origin"):
            return JSONResponse({"error": "browsers may not call this"}, status_code=403)
        job = self.job_for(request)
        if not job:
            try:
                throttle.begin(f"mcp:{ip}")
            except Locked:
                return JSONResponse({"error": "too many attempts"}, status_code=429)
            return JSONResponse({"error": "unauthorized"}, status_code=401,
                                headers={"WWW-Authenticate": 'Bearer realm="adm"'})
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                return JSONResponse({"error": "too large"}, status_code=413)
        try:
            msg = json.loads(body)
        except ValueError:
            return JSONResponse(_err(None, -32700, "parse error"), status_code=400)
        if job.get("worker") and isinstance(msg, dict) and msg.get("method") == "dub/worker":
            return Response(Path(dubworker.__file__).read_bytes(), media_type="text/plain")
        if isinstance(msg, list):
            results = [r for r in [await self._one(job, m) for m in msg[:20]] if r is not None]
            return JSONResponse(results) if results else Response(status_code=202)
        res = await self._one(job, msg)
        return JSONResponse(res) if res is not None else Response(status_code=202)

    async def _one(self, job: dict, msg: Any) -> dict | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _err(None, -32600, "invalid request")
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if mid is None:
            return None
        if method == "initialize":
            want = str(params.get("protocolVersion") or "")
            return _ok(mid, {"protocolVersion": want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                             "capabilities": {"tools": {"listChanged": False}},
                             "serverInfo": {"name": "adm", "version": __version__}, "instructions": INSTRUCTIONS})
        if method == "ping":
            return _ok(mid, {})
        if method == "tools/list":
            return _ok(mid, {"tools": [{"name": t.name, "description": t.description, "inputSchema": t.schema}
                                       for t in self.tools.values()]})
        if method != "tools/call":
            return _err(mid, -32601, f"method not found: {method}")
        name = str(params.get("name") or "")
        if job.get("worker") and (name not in ("start_upload", "import_dub", "upload_status", "worker_alive") or (
            not hmac.compare_digest(self.st.db.runtime(job["id"]).get("dub", {}).get("worker_hash", ""), job["worker"])
        )):
            return _err(mid, -32601, "worker operation refused")
        if name in ("start_upload", "import_dub") and not job.get("worker"):
            dub = self.st.db.runtime(job["id"]).get("dub")
            if dub and len(dub["targets"]) > 1:
                return _ok(mid, {"isError": True, "content": [{"type": "text", "text":
                    "Multi-episode requests require dub_worker. Map the unmodified source in downloads.json."}]})
        args = params.get("arguments") or {}
        t = self.tools.get(name)
        if not t:
            return _err(mid, -32602, f"unknown tool: {name}")
        if not isinstance(args, dict) or set(args) - set(t.schema["properties"]):
            return _err(mid, -32602, "invalid arguments")
        for k in t.schema.get("required", []):
            if k not in args:
                return _err(mid, -32602, f"missing argument: {k}")
        for k, v in args.items():
            if problem := _wrong(v, t.schema["properties"][k]):
                return _err(mid, -32602, f"{k}: {problem}")
        job = self.st.db.request(job["id"]) or job          # fresh state (an earlier call may have ended it)
        if job["state"] not in ACTIVE:
            return _ok(mid, {"content": [{"type": "text", "text": f"the request is {job['state']}"}], "isError": True})
        if not args.get("background") and name != "worker_alive":
            log.info("MCP %s for %s", name, job["id"])
        try:
            result = await asyncio.wait_for(t.fn(job, **args), 600)
            return _ok(mid, {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                             "structuredContent": result, "isError": False})
        except ToolError as ex:
            return _ok(mid, {"content": [{"type": "text", "text": str(ex)}], "isError": True,
                             "_meta": {"retry_after": ex.retry_after}})
        except library.LibraryError as ex:
            return _ok(mid, {"content": [{"type": "text", "text": str(ex)}], "isError": True})
        except TimeoutError:
            return _ok(mid, {"content": [{"type": "text", "text": "timed out"}], "isError": True, "_meta": {"retry_after": 30}})
        except (TypeError, ValueError) as ex:
            return _err(mid, -32602, f"invalid arguments: {ex}")
        except Exception as ex:
            log.exception("MCP tool %s failed", name)
            return _ok(mid, {"content": [{"type": "text", "text": f"failed: {ex.__class__.__name__}"}], "isError": True})


def _ok(mid, result) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def human(n: int) -> str:
    for unit, div in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if n >= div:
            return f"{n / div:.1f} {unit}"
    return f"{n} B"
