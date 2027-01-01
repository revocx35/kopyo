"""The job loop: queued requests become telerouter agent sessions; their progress comes back over ADM's MCP
server (the agent's tools) and telerouter's session state (turn over, failed, closed).

    queued -> starting (session requested) -> working (task typed in) -> done | failed | cancelled

A job ends when the agent calls complete_request / fail_request, when the owner cancels it, when it runs past
its timeout, or when the agent stops (its turn ended) without finishing even after `max_nudges` reminders.
Its MCP token is revoked, its staged uploads deleted, and its tmux session closed (unless keep_sessions).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .. import security
from ..net import RemoteError
from . import sandbox
from .config import via_telerouter
from .remote import TelerouterClient, main_machine, offered
from .sshrun import SshError, SshRunner
from .store import ACTIVE, FINISHED, hide

if TYPE_CHECKING:
    from .state import State

log = logging.getLogger("kopyo.adm.jobs")

TICK = 10.0
RETRY_START = 60.0
LOST_S = 1800.0
MAX_STARTS = 30                # half an hour of trying to start an agent, then the job fails and goes back
KIND_WORD = {"movies": "movie", "shows": "TV show"}

PROMPT = """You are ADM's download agent (ADM = the owner's agentic download manager). Fulfil this media request \
end to end and report through the `adm` MCP tools. Nobody is watching live; ADM tracks the job.

REQUEST {rid}: {kind_word} "{title}"{year}{details}
{notes}Target library: "{library}" ({kind}).
Target folder: "{folder}/" inside that library. Every file goes in there (create it if needed); nothing else is accepted.
{guidance}
How to work:
1. Call adm get_request first: it has the full request and the rules for uploads.
2. Work only in your current folder (the job folder); keep downloads and temporary files here.
3. Find a copy of the requested {kind_word} on the internet and download it here. Follow the owner's guidance \
above on sources, quality and language. Call report_progress when you move to a new stage \
(searching, downloading, verifying, uploading, importing). While a download runs, report stage="downloading" with the \
real percent about every two minutes; never wait longer than that in one command.
4. Check what you got: the right title, year{check_extra}; complete and readable (ffprobe/file if installed); no \
samples, trailers, executables or password-protected archives. Extract archives here.
5. Look at the library before naming anything: list_library (and find_in_library to see whether it is already \
there). Name the new files exactly the way the existing entries are named and nested, inside the target folder. Episode files must have SxxEyy in their names.
6. For every file: start_upload, run the curl command it returns, then import_media with the path inside the \
library. Subtitles that belong to a video may be imported next to it.
7. Finish with complete_request (a short summary: what you imported and from where). If you can't get a usable \
copy, call fail_request with the reason instead of importing something wrong.
8. Delete the downloads in the job folder once they are imported.
Don't phone, message or announce anything about this job: ADM reports it to the owner."""

NUDGE = ("[ADM] Your turn ended but request {rid} is still open. If the work is done, call adm complete_request; if "
         "it can't be done, call adm fail_request with the reason; otherwise continue with the next step.")

DUB_PROMPT = """You are ADM's download agent. Fulfil this dub audio request end to end and report through the `adm` MCP tools.

REQUEST {rid}: {lang_name} ({lang}) dub for {kind_word} "{title}"{year}{details}
{notes}Target library: "{library}" ({kind}).
Existing video files that need the {lang_name} dub:
{targets}
{guidance}
How to work:
1. Call adm get_request first: it has the exact `dub.targets` list (media_id, video_rel, dub_rel) and upload rules.
2. Work only in this job folder. Never read or download the library video, inspect other jobs, or run Kopyo code.
   Use only real unmodified dubbed audio. Never mix in original audio, create channels, change speed, filter,
   test with another language, or synthesize a track. The worker handles timestamps. Kopyo handles alignment.
   For multiple targets the worker is REQUIRED. Register and start it immediately with an empty downloads.json.
   Target first playback under 10 minutes. Download the next episodes concurrently so each is ready before
   the previous one ends. Start the first listed episode as soon as a source is found, never wait for other links.
   Keep at least three downloads moving when available. For segmented sources fetch independent segments
   concurrently with a small pool, check completeness and preserve order. Never serialize the season on sync.
   After a rejection or invalid/incomplete source, continue other episodes first, then search for another
   independent source for the missing episode(s). Try at most two distinct sources per episode, never variants or mirrors of a broken source.
3. Search independent sources concurrently (up to three). Prefer verified standalone {lang_name} audio,
   then a matching dub with the smallest download that preserves audio quality. Do not download redundant copies.
   Start the first listed episode first, then following episodes in order. Give each its own completion signal.
   Find a real {lang_name} dubbed copy (or standalone {lang_name} dub audio track) of this {kind_word}. Do NOT replace the existing video. Report each stage through adm report_progress with a short message:
   use stage="searching" before searching, stage="downloading" as soon as a transfer starts with its percent, and again with the
   real percent about every two minutes while it runs (never wait longer than that in one command),
   then "verifying" while checking audio and "uploading" when sending it. Report "searching" again if trying another source.
   For shows, keep downloads running in the background and check individual files at least every minute.
   Process each episode immediately via the worker below. Never wait for the season,
   pack or show to finish. Prioritize the first target when several are ready. Skip media IDs in dub.imported_targets.
   Automate steps 4-6 on Python 3.10+ with ffmpeg. Start this worker once while transfers run:
   umask 077; python3 -I -c 'import secrets,hashlib,pathlib; k="adw_"+secrets.token_urlsafe(32); pathlib.Path(".dub-key").open("x").write(k); print(hashlib.sha256(k.encode()).hexdigest())'
   Call dub_worker(digest) with ONLY the printed digest. Never reveal the key. Atomically write downloads.json:
   {{"123":{{"path":"episode.mkv","stream":1,"ready":"episode.done"}}}} (123 is the media_id, stream is the absolute
   ffprobe audio stream index). Use a downloader completion hook or background polling every 3 seconds to create
   each marker ONLY after verifying that file is complete, correct episode/language, not commentary or a sample.
   Never rely on size alone. Update mappings atomically. Run the returned command once. Check dub-worker.log and
   get_request regularly. Report while searching at least every two minutes. Keep the agent active until imports finish.
   Replace a failed source with a fresh path and fresh marker. Don't also manually upload the same target.
   If the worker's worker_seen timestamp is stale by over two minutes, restart it with a fresh key.
   Manual steps 4-7 are only for single-target jobs. For shows update mappings and let the worker import.
4. If you downloaded a full dubbed video, extract ONLY the {lang_name} audio stream locally so the upload is small and fast:
   ffmpeg -i <video> -map 0:<absolute_audio_stream_index> -c copy <name>.mka
5. Check the extracted audio (ffprobe): right language, right episode/movie, complete length, not a sample or commentary.
6. For each target file: call start_upload(filename, size_bytes), run the curl command it returns, then call import_dub(upload_id, media_id). Kopyo will automatically sync the dub to the existing video and save it next to the video as a .mka sidecar.
7. If import_dub says auto-sync failed (wrong release/cut/episode), find another source and try again. If it says Kopyo was too slow, keep this dub and call it again later.
   If import_dub returns importing, check again with the same arguments in a minute. Keep uploading other ready episodes.
8. Call complete_request only after every target is imported. If a source is invalid or missing episodes, finish all
   other targets first and try another independent source for the missing targets before calling fail_request with the
   missing targets and reasons. Delete local downloads when done.
Don't phone, message or announce anything about this job: ADM reports it to the owner."""


def build_prompt(job: dict, library_name: str, guidance: str, runtime: dict | None = None) -> str:
    kind = job["kind"]
    details = f" ({job['details']})" if job.get("details") else ""
    dub = (runtime or {}).get("dub")
    if dub:
        lines = []
        if dub.get("recovered"):
            if job.get("runner") == sandbox.RUNNER:
                lines.append("Fresh sandbox after recovery. Check imported targets before resuming.")
            else:
                lines.append("Resuming a silent job. Inspect existing files and transfers first. Reuse them and avoid duplicate downloads.")
        for t in dub.get("targets") or []:
            ep = f" S{t['season']:02d}E{t['episode']:02d}" if kind == "shows" else ""
            lines.append(f"- media_id={t['media_id']}{ep}: {t['video_rel']} -> {t['dub_rel']}")
        return DUB_PROMPT.format(
            rid=job["id"], lang_name=dub.get("lang_name") or dub.get("lang", ""), lang=dub.get("lang", ""),
            kind_word=KIND_WORD[kind], title=job["title"], year=f" ({job['year']})" if job.get("year") else "",
            details=details, notes=f"Notes from the owner: {job['notes']}\n" if job.get("notes") else "",
            library=library_name, kind=kind, targets="\n".join(lines),
            guidance=f"Owner's standing guidance for every job:\n{guidance.strip()}\n" if guidance.strip() else "",
        )
    return PROMPT.format(
        rid=job["id"], kind_word=KIND_WORD[kind], title=job["title"],
        year=f" ({job['year']})" if job.get("year") else "", details=details,
        notes=f"Notes from the owner: {job['notes']}\n" if job.get("notes") else "",
        library=library_name, kind=kind, folder=job["folder"],
        guidance=f"Owner's standing guidance for every job:\n{guidance.strip()}\n" if guidance.strip() else "",
        check_extra=", season and episodes" if kind == "shows" else "")


def gone(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def sweep(staging: Path, keep: set[str]) -> None:
    """Uploads and temporary synced dubs that ended while Kopyo was not there to remove them."""
    for p in staging.glob("u_*.part"):
        if p.stem not in keep:
            gone(p)
    for p in staging.glob("*.synced.mka"):
        gone(p)


def session_name(j: dict) -> str:
    return "kopyo-" + j["id"][2:]


class Jobs:
    def __init__(self, state: State):
        self.st = state
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._next_try: dict[str, float] = {}
        self._fails: dict[str, int] = {}
        self.sandboxes: dict[str, sandbox.Acp] = {}
        self.transport = None          # tests: an httpx transport for telerouter
        self.importing_dub = lambda rid: False
        self.on_finish = None          # called with the job id when a job ends
        self.ssh: SshRunner = SshRunner(state.settings.data_dir, state.settings.internal_port)

    # -- lifecycle --------------------------------------------------------------------------------
    def start(self) -> None:
        if not self._task:
            keep = {u["id"] for u in self.st.db.q("SELECT id FROM uploads WHERE state IN ('open','complete')")}
            self.st.pool.submit(sweep, Path(self.st.settings.staging), keep)
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        for rid in list(self.sandboxes):
            await self._close_sandbox(rid)
        await self.ssh.close_all()

    def wake(self) -> None:
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("job loop")
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), TICK)

    def client(self) -> TelerouterClient:
        return TelerouterClient(self.st.store.config.telerouter, transport=self.transport)

    # -- one pass ---------------------------------------------------------------------------------
    def machine(self, runner: str):
        return next((m for m in self.st.store.config.machines if m.id == runner), None)

    async def tick(self) -> None:
        db = self.st.db
        rows = db.outstanding()
        active = [j for j in rows if j["state"] in ACTIVE]
        queued = [j for j in rows if j["state"] == "queued"]
        tr_jobs = [j for j in active if via_telerouter(j["runner"])]
        if tr_jobs:
            try:
                async with self.client() as tr:
                    for j in tr_jobs:
                        await self._check(tr, j)
            except RemoteError as e:
                log.info("telerouter: %s", e)
        for j in active:
            if j["runner"] == sandbox.RUNNER:
                await self._check_sandbox(j)
            elif not via_telerouter(j["runner"]):
                await self._check_ssh(j)
        for j in db.to_clean():              # finished jobs whose agent is still there
            if j["runner"] == sandbox.RUNNER:
                rt = db.runtime(j["id"])
                agent = self.sandboxes.get(j["id"])
                if agent and not agent.turn.done() and time.time() < rt["cleanup_after"]:
                    continue
                await self._close_sandbox(j["id"])
                rt.pop("cleanup_after", None)
                db.set_runtime(j["id"], rt)
                continue
            await (self._cleanup_telerouter(j) if via_telerouter(j["runner"]) else self._cleanup_ssh(j))
        free = self.st.store.config.agent.max_concurrent - len([j for j in db.outstanding() if j["state"] in ACTIVE])
        now = time.time()
        for j in queued:
            if free <= 0:
                break
            if self._next_try.get(j["id"], 0) > now:
                continue
            if j["runner"] == sandbox.RUNNER and self.sandboxes:
                continue
            free -= 1
            await self._start(j)

    async def _requeue(self, j: dict, why: str) -> None:
        """The agent did not start: try again in a minute, but not forever."""
        n = self._fails[j["id"]] = self._fails.get(j["id"], 0) + 1
        if n >= MAX_STARTS:
            await self.finish(j["id"], "failed", error=f"the agent could not be started: {why}")
            return
        if self.st.db.move(j["id"], ("queued", *ACTIVE), state="queued", token_hash="", message=f"waiting: {why}", stage=""):
            if n == 1:
                self.st.db.event(j["id"], "system", f"could not start the agent: {why}")
            self._next_try[j["id"]] = time.time() + RETRY_START

    async def _start(self, j: dict) -> None:
        cfg = self.st.store.config
        db = self.st.db
        lib = self.st.store.library(j["library_id"])
        m = self.machine(j["runner"]) if not via_telerouter(j["runner"]) else None
        if j["runner"] == sandbox.RUNNER:
            problem = "" if sandbox.Acp(self.st.settings.data_dir).path.is_socket() else "Hermes sandbox unavailable"
            if j["model"] and j["model"] != sandbox.MODEL:
                await self.finish(j["id"], "failed", error="Unsupported sandbox model")
                return
        elif via_telerouter(j["runner"]):
            problem = ("Kopyo's address for agents is not set (Admin, Built-in ADM)" if not cfg.agent.adm_url else
                       "telerouter is not set up (Admin, Built-in ADM)"
                       if not (cfg.telerouter.url and cfg.telerouter.token) else "")
        else:
            problem = ("its agent machine was removed" if not m else f"{m.name} is disabled" if not m.enabled else "")
        problem = "its library was removed" if not lib else problem
        if problem:
            await self._requeue(j, problem)
            return
        token = security.new_token("adj_")
        model = j["model"] or (m.default_model if m else (cfg.agent.telerouter_model if j["runner"] == cfg.agent.default_runner else ""))
        if j["runner"] == sandbox.RUNNER:
            model = sandbox.MODEL
        import json as _json
        prev_rt = db.runtime(j["id"])
        keep_rt = {"dub": prev_rt["dub"]} if "dub" in prev_rt else {}
        if j["runner"] == sandbox.RUNNER:
            for key in ("worker_hash", "worker_seen"):
                keep_rt.get("dub", {}).pop(key, None)
            if prev_rt.get("owner_messages"):
                keep_rt["owner_messages"] = prev_rt["owner_messages"]
        if not db.move(j["id"], ("queued",), state="starting", token_hash=security.token_hash(token), message="", stage="starting",
                  error="", started=time.time(), attempts=j["attempts"] + 1, nudges=0, session_turns=0,
                  session_id="", session_name="", runtime=_json.dumps(keep_rt)):
            return                       # cancelled while we were busy with another job
        db.event(j["id"], "state", "starting the agent" + (f" ({model})" if model else ""))
        prompt = build_prompt(j, lib.name, cfg.agent.guidance, prev_rt)
        if j["runner"] == sandbox.RUNNER:
            agent = self.sandboxes[j["id"]] = sandbox.Acp(self.st.settings.data_dir)
            db.update(j["id"], model=model)
            agent.send(prompt + sandbox.HINT, token)
            return
        if m:
            await self._start_ssh(j, m, prompt, token, model)
            return
        name = session_name(j)
        server = {"name": "adm", "url": f"{cfg.agent.adm_url}/mcp", "token": token,
                  "description": "ADM: the media request you are fulfilling"}
        if self.st.tls_ca_pem and not self.st.own_cert:
            server["tls_ca"] = self.st.tls_ca_pem
        body = {"name": name, "folder": f"{cfg.telerouter.folder.rstrip('/')}/{j['id']}", "prompt": prompt,
                "timeout": int(min(cfg.agent.job_timeout_hours * 3600, 86_400)), "mcp_servers": [server]}
        if j["runner"] != "telerouter":
            body["machine"] = j["runner"][3:]
        elif cfg.telerouter.machine:
            body["machine"] = cfg.telerouter.machine
        if model:
            body["model"] = model
        try:
            async with self.client() as tr:
                if "machine" not in body:         # telerouter wants a name as soon as there is more than one
                    main = main_machine(cfg.telerouter, offered(await tr.machines()))
                    if main:
                        body["machine"] = main["id"]
                old = await tr.named(name)        # from a start whose answer never came: its token is no longer valid
                if old:
                    await tr.close(str(old["id"]))
                s = await tr.create(**body)
        except RemoteError as e:
            await self._requeue(j, str(e))  # telerouter down or refusing: back to the queue, retry in a minute
            return
        self._next_try.pop(j["id"], None)
        self._fails.pop(j["id"], None)
        db.update(j["id"], session_id=str(s.get("id", "")), session_name=str(s.get("name") or name))
        if db.request(j["id"])["state"] in FINISHED:       # cancelled while the session was being made: close it
            db.set_runtime(j["id"], {"cleanup_after": 0})
            return
        db.update(j["id"], message=f"session {s.get('name')} on {s.get('machine')}")
        db.event(j["id"], "system", f"agent session {s.get('name')} on {s.get('machine')} (folder {s.get('folder')})")
        log.info("job %s: session %s on %s", j["id"], s.get("name"), s.get("machine"))

    async def _close_sandbox(self, rid):
        agent = self.sandboxes.pop(rid, None)
        if agent:
            await agent.close()

    async def _check_sandbox(self, j):
        rid, db = j["id"], self.st.db
        j = db.request(rid)
        if not j or j["state"] not in ACTIVE:
            return
        agent = self.sandboxes.get(rid)
        if self._timed_out(j):
            await self.finish(rid, "failed", error="Hermes sandbox timed out")
            return
        if not agent:
            await self._requeue(j, "Hermes connection interrupted")
            return
        if agent.session:
            self._next_try.pop(rid, None)
            self._fails.pop(rid, None)
        if agent.session and j["state"] == "starting":
            db.move(rid, ("starting",), state="working", stage="searching", session_name="Hermes ACP")
        rt = db.runtime(rid)
        if rt.get("offset") != agent.activity:
            rt.update(offset=agent.activity, last_output=time.time())
            db.set_runtime(rid, rt)
        if not agent.turn.done():
            if self._watch_dub(rid):
                await self._close_sandbox(rid)
            return
        if agent.turn.cancelled() or agent.turn.exception():
            detail = "cancelled" if agent.turn.cancelled() else type(agent.turn.exception()).__name__
            db.event(rid, "system", f"Hermes ACP stopped ({detail})")
            await self._close_sandbox(rid)
            if j["attempts"] >= 3:
                await self.finish(rid, "failed", error="Hermes disconnected repeatedly")
            else:
                await self._requeue(j, "Hermes connection failed")
            return
        if self.importing_dub(rid) or (self._wait_for_dubs(rid) and not rt.get("owner_messages")):
            rt["waiting_dub"] = True
            db.set_runtime(rid, rt)
            return
        waiting = rt.pop("waiting_dub", False)
        result = agent.turn.result()
        reason = result.get("stopReason") if isinstance(result, dict) else None
        db.event(rid, "system", "Hermes turn ended: " + (reason if reason in ("end_turn", "max_tokens", "cancelled") else "other"))
        pending = rt.pop("owner_messages", [])
        db.set_runtime(rid, rt)
        if pending:
            agent.send("\n".join(f"[ADM, from the owner about request {rid}] {t}" for t in pending))
            return
        if waiting:
            agent.send("Check get_request and dub-worker.log. Finish or recover remaining targets.")
            return

        async def send(text):
            agent.send(text)
        await self._turn_over(j, "", send)

    async def _start_ssh(self, j: dict, m, prompt: str, token: str, model: str) -> None:
        db = self.st.db
        try:
            # known before the launch, so that a job cancelled half-way can still be cleaned up
            first = {"machine": m.id, "model": model, "dir": await self.ssh.job_dir(m, j["id"])}
            self._save_turn(j["id"], first)
            rt = await self.ssh.start_turn(m, j["id"], first, prompt, token, model)
        except SshError as e:
            await self._requeue(j, str(e))
            return
        except Exception as e:           # never leave a job in "starting" with no agent behind it
            log.exception("job %s: starting the agent on %s", j["id"], m.name)
            await self._requeue(j, f"{m.name}: {type(e).__name__}: {e}"[:300])
            return
        self._next_try.pop(j["id"], None)
        self._fails.pop(j["id"], None)
        self._save_turn(j["id"], rt)
        db.event(j["id"], "system", f"agent started on {m.name} over SSH (folder {rt['dir']})")
        # a fast agent may already have finished the job, or the owner cancelled it, while the turn was being started
        db.move(j["id"], ("starting",), state="working", stage="searching", session_name=f"{m.name} pid {rt['pid']}",
                  message=f"{m.agent} on {m.name}")

    def _save_turn(self, rid: str, rt: dict) -> None:
        """Store a just-started turn's runtime without losing what arrived meanwhile: the agent runs from the
        moment it is launched, so it may already have ended the job (cleanup_after) or the owner written to it."""
        cur = self.st.db.runtime(rid)
        for k in ("cleanup_after", "owner_messages", "dub"):
            if k in cur:
                rt[k] = cur[k]
        self.st.db.set_runtime(rid, rt)

    def _timed_out(self, j: dict) -> bool:
        cfg = self.st.store.config
        return bool(j["started"] and time.time() - j["started"] > cfg.agent.job_timeout_hours * 3600)

    async def _turn_over(self, j: dict, reply: str, send) -> None:
        """A turn ended while the request is still open: the owner's queued messages, a reminder, or give up."""
        db, cfg = self.st.db, self.st.store.config
        if reply:
            db.event(j["id"], "agent", reply)
        j = db.request(j["id"])
        if not j or j["state"] in FINISHED:
            return
        if j["nudges"] < cfg.agent.max_nudges:
            if not db.move(j["id"], ACTIVE, nudges=j["nudges"] + 1, state="working"):
                return
            db.event(j["id"], "system", "the agent stopped without finishing; reminding it")
            await send(NUDGE.format(rid=j["id"]))
        else:
            await self.finish(j["id"], "failed", error="the agent stopped without completing the request" +
                                                       (f": {reply[:500]}" if reply else ""))

    def _dub_activity(self, rid):
        db = self.st.db
        j = db.request(rid)
        last = db.one("SELECT MAX(at) AS at FROM events WHERE request_id=? AND kind IN ('progress','import')", (rid,))["at"]
        upload = db.one("SELECT MAX(updated) AS at FROM uploads WHERE request_id=?", (rid,))["at"]
        return max(last or 0, upload or 0, j["started"] or j["created"])

    def _wait_for_dubs(self, rid):
        """Leave the finished agent turn unconsumed while the worker makes progress."""
        if self.importing_dub(rid):
            return True
        dub = self.st.db.runtime(rid).get("dub")
        if not dub or time.time() - dub.get("worker_seen", 0) > 120:
            return False
        return (len(dub.get("imported_targets", [])) < len(dub["targets"])
                and time.time() - self._dub_activity(rid) < 600)

    def _watch_dub(self, rid: str) -> bool:
        """Busy agents cannot receive a message. Retry once in the same folder after sustained silence."""
        db = self.st.db
        j = db.request(rid)
        if not j or j["state"] != "working":
            return False
        rt = db.runtime(rid)
        dub = rt.get("dub")
        if not dub or dub.get("recovered") or rt.get("owner_messages") or self.importing_dub(rid):
            return False
        if time.time() - max(self._dub_activity(rid), rt.get("last_output", 0), dub.get("worker_seen", 0)) < 900:
            return False
        if any(u["state"] == "open" for u in db.uploads(rid)):
            return False
        if not db.move(rid, ("working",), state="queued", token_hash="", stage="", progress=None,
                       message="Retrying a silent dub request"):
            return False
        dub["recovered"] = True
        dub.pop("worker_hash", None)
        dub.pop("worker_seen", None)
        db.set_runtime(rid, rt)
        db.event(rid, "recovery", "No dub activity for 15 minutes. Retrying once.")
        return True

    async def _check(self, tr: TelerouterClient, j: dict) -> None:
        db, cfg = self.st.db, self.st.store.config
        if self._timed_out(j):
            await self.finish(j["id"], "failed", error=f"timed out after {cfg.agent.job_timeout_hours:g} h")
            return
        if not j["session_id"]:                 # Kopyo stopped between asking for the session and hearing its id
            try:
                s = await tr.named(session_name(j))
            except RemoteError:
                return
            if s:
                db.update(j["id"], session_id=str(s["id"]), session_name=str(s["name"]))
            else:
                await self._requeue(j, "the agent did not start; trying again")
            return
        try:
            s = await tr.get(j["session_id"])
        except RemoteError as e:
            if "no such session" in str(e):
                await self.finish(j["id"], "failed", error="telerouter no longer knows the agent session")
            return
        state = s.get("state")
        if state == "working" and j["state"] == "starting":
            if not db.move(j["id"], ("starting",), state="working", stage=j["stage"] if j["stage"] != "starting" else "searching"):
                return
            db.event(j["id"], "state", "the agent is working on it")
        elif state == "working":
            self._watch_dub(j["id"])
        elif state == "failed":
            await self.finish(j["id"], "failed", error=f"agent session failed: {s.get('error') or 'unknown'}")
        elif state == "lost" and time.time() - j["updated"] > LOST_S:
            # telerouter restarted, or stopped waiting. The agent may still be at work, then it reports to Kopyo itself
            await self.finish(j["id"], "failed", error="telerouter lost the agent and nothing was heard from it since")
        elif state == "closed":
            await self.finish(j["id"], "failed", error="the agent session was closed")
        elif state == "idle" and int(s.get("turns") or 0) > j["session_turns"]:
            if self._wait_for_dubs(j["id"]):
                return
            db.update(j["id"], session_turns=int(s.get("turns") or 0))

            async def send(text: str) -> None:
                with contextlib.suppress(RemoteError):
                    await tr.send(j["session_id"], text, timeout=int(min(cfg.agent.job_timeout_hours * 3600, 86_400)))
            await self._turn_over(j, str(s.get("reply") or "").strip(), send)

    async def _check_ssh(self, j: dict) -> None:
        db, cfg = self.st.db, self.st.store.config
        m = self.machine(j["runner"])
        if not m:
            await self.finish(j["id"], "failed", error="its agent machine was removed")
            return
        if self._timed_out(j):
            await self.finish(j["id"], "failed", error=f"timed out after {cfg.agent.job_timeout_hours:g} h")
            return
        rt = db.runtime(j["id"])
        if not rt.get("pid"):
            if j["state"] == "starting":     # a start that never got an agent (crash/restart mid-start): retry
                await self._requeue(j, "the agent did not start; trying again")
            return
        if rt.get("waiting_dub"):
            if self._wait_for_dubs(j["id"]) and not rt.get("owner_messages"):
                return
            rt.pop("waiting_dub")
            pending = rt.pop("owner_messages", [])
            db.set_runtime(j["id"], rt)
            await self._next_turn(j, m, "\n".join(pending) or "Check get_request and dub-worker.log. Finish or recover remaining targets.")
            return
        offset = rt.get("offset")
        try:
            rt, result = await self.ssh.poll(m, rt)
        except SshError as e:
            db.update(j["id"], message=f"can't reach {m.name}: {e}")    # the agent keeps working; look again later
            return
        if offset != rt.get("offset"):
            rt["last_output"] = time.time()
        self._save_turn(j["id"], rt)       # not over what a cancel or the owner wrote while we were asking
        if result is None and self._watch_dub(j["id"]):
            try:
                await self.ssh.stop(m, rt)
            except SshError:
                await self.finish(j["id"], "failed", error="could not stop the silent agent safely")
        if result is None or db.request(j["id"])["state"] in FINISHED:
            return
        if not rt.get("owner_messages") and self._wait_for_dubs(j["id"]):
            rt["waiting_dub"] = True
            db.set_runtime(j["id"], rt)
            return
        db.update(j["id"], session_turns=int(rt.get("turn") or 0))
        if result["error"] and not result["text"]:
            db.event(j["id"], "system", f"turn {rt.get('turn')} ended: {result['error']}")
            if not rt.get("session") or result["exit"] not in (0, 1):
                await self.finish(j["id"], "failed", error=f"the agent failed: {result['error']}")
                return
        pending = list(rt.get("owner_messages") or [])

        async def send(text: str) -> None:
            await self._next_turn(j, m, text)
        if pending and db.request(j["id"])["state"] not in FINISHED:
            rt["owner_messages"] = []
            db.set_runtime(j["id"], rt)
            if result["text"]:
                db.event(j["id"], "agent", result["text"])
            await self._next_turn(j, m, "\n\n".join(f"[ADM, from the owner about request {j['id']}] {t}"
                                                     for t in pending))
            return
        await self._turn_over(j, result["text"].strip(), send)

    async def _next_turn(self, j: dict, m, text: str) -> None:
        db = self.st.db
        rt = db.runtime(j["id"])
        token = ""                                   # the job's MCP config from turn 1 is reused
        try:
            rt = await self.ssh.start_turn(m, j["id"], rt, text, token, rt.get("model", ""))
        except SshError as e:
            await self.finish(j["id"], "failed", error=f"could not continue the agent: {e}")
            return
        self._save_turn(j["id"], rt)
        db.update(j["id"], session_name=f"{m.name} pid {rt['pid']}")

    async def message(self, j: dict, text: str) -> str:
        """The owner writes to the agent: telerouter types it in; over SSH it is queued for the next turn."""
        cfg = self.st.store.config
        if via_telerouter(j["runner"]):
            async with self.client() as tr:
                await tr.send(j["session_id"], f"[ADM, from the owner about request {j['id']}] {text}",
                              timeout=int(min(cfg.agent.job_timeout_hours * 3600, 86_400)))
            return "sent"
        rt = self.st.db.runtime(j["id"])
        rt["owner_messages"] = (list(rt.get("owner_messages") or []) + [text])[-10:]
        self.st.db.set_runtime(j["id"], rt)
        return "queued: the agent gets it when its current turn ends"

    def agent_label(self, j: dict) -> str:
        """Where and with what a request runs, for the request page."""
        if j["runner"] == sandbox.RUNNER:
            return "Hermes sandbox · " + sandbox.MODEL
        if via_telerouter(j["runner"]):
            return " · ".join(x for x in ("telerouter", j["session_name"], j["model"]) if x)
        m = self.machine(j["runner"])
        model = j["model"] or self.st.db.runtime(j["id"]).get("model") or (m.default_model if m else "")
        kind = m.agent if m else "?"
        return " · ".join(x for x in ((m.name if m else "removed machine"), f"{kind} over SSH", model) if x)

    def screen(self, j: dict) -> str | None:
        """SSH jobs: the agent's recent output; None for telerouter jobs (ask telerouter)."""
        if via_telerouter(j["runner"]):
            return None
        if j["runner"] == sandbox.RUNNER:
            return f"Hermes ACP activity updates: {self.st.db.runtime(j['id']).get('offset', 0)}"
        return "\n".join(self.st.db.runtime(j["id"]).get("screen") or []) or "(no output yet)"

    # -- ending a job -----------------------------------------------------------------------------
    async def finish(self, rid: str, state: str, error: str = "", summary: str = "", by_agent: bool = False) -> None:
        db, cfg = self.st.db, self.st.store.config
        j = db.request(rid)
        if not j or not db.move(rid, ("queued", *ACTIVE), state=state, token_hash="", finished=time.time(), error=error[:2000],
                  summary=summary[:4000] or j["summary"], stage=state, message=""):
            return
        self._fails.pop(rid, None)
        self._next_try.pop(rid, None)
        db.event(rid, "state", state + (f": {error}" if error else (f": {summary}" if summary else "")))
        log.info("job %s %s%s", rid, state, f" ({hide(error)})" if error else "")
        self.discard_uploads(rid)
        if self.on_finish:
            self.on_finish(rid)
        if not via_telerouter(j["runner"]) or (j["session_id"] and not cfg.agent.keep_sessions):
            # the job loop cleans up, so whoever ended the job does not wait for another machine. An agent that ended
            # it itself is still finishing its turn: let it (max 3 min)
            rt = db.runtime(rid)
            grace = 12 if j["runner"] == sandbox.RUNNER else 180
            rt["cleanup_after"] = time.time() + (grace if by_agent and not via_telerouter(j["runner"]) else 0)
            db.set_runtime(rid, rt)
        self.wake()

    async def _cleanup_telerouter(self, j: dict) -> None:
        db, rt = self.st.db, self.st.db.runtime(j["id"])
        if j["session_id"]:
            try:
                async with self.client() as tr:
                    await tr.close(j["session_id"])
            except RemoteError as e:
                rt["tries"] = rt.get("tries", 0) + 1
                if rt["tries"] < 20:
                    db.set_runtime(j["id"], rt)
                    return
                db.event(j["id"], "system", f"could not close the agent session: {e}")
        rt.pop("cleanup_after", None)
        db.set_runtime(j["id"], rt)

    async def _cleanup_ssh(self, j: dict) -> None:
        db, cfg = self.st.db, self.st.store.config
        rt = db.runtime(j["id"])
        m = self.machine(j["runner"])
        if not m or not rt.get("dir"):
            rt.pop("cleanup_after", None)
            db.set_runtime(j["id"], rt)
            return
        try:
            if rt.get("pid") and rt.get("turn"):
                with contextlib.suppress(SshError, KeyError):
                    rt, _r = await self.ssh.poll(m, rt)        # the output the agent wrote since the last look
                    keep_after = db.runtime(j["id"]).get("cleanup_after")
                    rt["cleanup_after"] = keep_after if keep_after is not None else rt.get("cleanup_after", 0)
                    db.set_runtime(j["id"], rt)
            if time.time() < float(rt.get("cleanup_after") or 0):
                _code, out, _e = await self.ssh.sh(m, f"kill -0 {int(rt.get('pid') or 0)} 2>/dev/null && echo ALIVE")
                if "ALIVE" in out:
                    return                                    # still wrapping up; next tick
            await self.ssh.stop(m, rt)
            await self.ssh.cleanup(m, rt, keep=cfg.agent.keep_sessions)
        except SshError as e:
            log.info("job %s: cleanup on %s postponed: %s", j["id"], m.name, e)
            return
        rt.pop("cleanup_after", None)
        db.set_runtime(j["id"], rt)
        db.event(j["id"], "system", "agent stopped and job folder " + ("secrets removed" if cfg.agent.keep_sessions
                                                                       else "removed") + f" on {m.name}")

    def discard_uploads(self, rid: str) -> None:
        for u in self.st.db.uploads(rid):
            if u["state"] != "imported":
                self.st.db.set_upload(u["id"], state="discarded")
            self.st.pool.submit(gone, self.staged(u["id"]))      # staging can be on a share that does not answer

    def staged(self, uid: str) -> Path:
        return Path(self.st.settings.staging) / f"{uid}.part"
