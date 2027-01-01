"""ADM's HTTP side: the endpoints agents use (/mcp and /upload/, each with its own bearer token, also served on a
loopback-only port for agents behind SSH tunnels) and the admin's settings for telerouter and agent machines."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import Counter
from pathlib import Path
from typing import BinaryIO

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect

from .. import security
from ..config import merge_secrets, redact
from ..ctx import Ctx, validate
from ..net import RemoteError
from . import sandbox
from .config import AGENTS, MODEL_RE, AgentSettings, Machine, Telerouter, via_telerouter
from .jobs import Jobs, gone
from .mcp import McpServer
from .remote import TelerouterClient, main_machine, offered
from .sshrun import SshError, fetch_host_key, fingerprint
from .state import State
from .store import ACTIVE

log = logging.getLogger("kopyo.adm")
CHUNK = 4 * 1024 * 1024
DISK_S = 60


def size_of(path: Path) -> int:
    return path.stat().st_size if path.exists() else 0


def start_at(path: Path, start: int) -> BinaryIO:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    f = open(path, "r+b" if start else "wb")  # noqa: SIM115 - the upload closes it
    f.seek(start)
    return f


class Part:
    """The staged file of one running upload. Staging can be on a share that stops answering: then the caller gives up after
    a while, but the operation goes on, and end() waits until it is really over. Only then may somebody else touch the file."""

    def __init__(self, ctx: Ctx, path: Path):
        self.ctx, self.path, self.file = ctx, path, None
        self._last: asyncio.Future | None = None

    @property
    def busy(self) -> bool:
        return bool(self._last and not self._last.done())

    async def do(self, fn, *args):
        self._last = job = asyncio.get_running_loop().run_in_executor(self.ctx.stream_pool, fn, *args)
        await asyncio.wait({job}, timeout=DISK_S)
        if not job.done():
            raise OSError(5, "the staging folder does not answer")
        return job.result()

    async def open(self, start: int) -> None:
        def go() -> None:
            self.file = start_at(self.path, start)
        await self.do(go)

    async def end(self) -> None:
        if self._last:
            await asyncio.wait({self._last})
            if not self._last.cancelled():
                self._last.exception()                      # seen
        if self.file:
            with contextlib.suppress(OSError):
                await asyncio.get_running_loop().run_in_executor(self.ctx.stream_pool, self.file.close)


class HostKey(BaseModel):
    host: str = Field(pattern=r"^[A-Za-z0-9.\-:\[\]]{1,253}$")
    port: int = Field(default=22, ge=1, le=65535)


class Adm:
    """The built-in download manager as one service."""

    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.st = State(ctx)
        self.jobs = self.st.jobs = Jobs(self.st)
        self.jobs.transport = ctx.transport
        self.mcp = McpServer(self.st)
        self.db = self.st.db
        self.locks: dict[str, asyncio.Lock] = {}          # per upload, for both listeners
        self.offered: list[dict] = []                      # telerouter's machines, when last asked
        self.silent = False                               # it did not answer then
        self._asked, self._looked = ("", ""), 0.0
        self.ending: set[asyncio.Task] = set()            # uploads whose last disk operation is still running

    async def start(self) -> None:
        self.jobs.start()

    async def stop(self) -> None:
        await self.jobs.stop()
        await self.mcp.stop()
        self.db.close()

    def problem(self, runner: str = "") -> str:
        """What is missing in the settings for ADM (or this one of its agents) to take a job; '' = nothing."""
        c = self.ctx.cfg.adm
        runner = runner or c.agent.default_runner
        if runner == sandbox.RUNNER:
            return "" if sandbox.Acp(self.st.settings.data_dir).path.is_socket() else "Hermes sandbox unavailable"
        if via_telerouter(runner):
            if not (c.telerouter.url and c.telerouter.token):
                return "no agent is set up yet"
            return "" if c.agent.adm_url else "Kopyo's address for agents is not set"
        m = next((m for m in c.machines if m.id == runner), None)
        if not m:
            return "no agent is set up yet"
        return f"{m.name} is turned off" if not m.enabled else "" if m.host_key else f"{m.name}: its host key is not confirmed"

    def trouble(self, runner: str = "") -> str:
        """problem(), and what telerouter said when look() last asked it."""
        c = self.ctx.cfg.adm
        runner = runner or c.agent.default_runner
        why = self.problem(runner)
        if why or not via_telerouter(runner) or not self._looked:
            return why
        if self.silent:
            return "telerouter can't be reached now"
        m = main_machine(c.telerouter, self.offered) if runner == "telerouter" else next((m for m in self.offered if f"tr:{m['id']}" == runner), None)
        return m["problem"] if m else "telerouter does not offer that agent" if self.offered else "no machine in telerouter lets apps start agents"

    def new_job(self, kind: str, title: str, year: int | None, details: str, notes: str, library: str, folder: str,
                runner: str = "", model: str = "") -> str:
        """runner and model: an admin's choice for this job; empty = the settings, read when the job starts."""
        j = self.db.new_request("shows" if kind == "show" else "movies", title, str(year or ""), details, notes, library, folder,
                                runner=runner or self.ctx.cfg.adm.agent.default_runner, model=model)
        self.jobs.wake()
        return j["id"]

    async def look(self) -> None:
        """Ask telerouter which agents it offers. Without an answer the last list stays."""
        c = self.ctx.cfg.adm.telerouter
        if not (c.url and c.token) or self._asked == (c.url, c.token) and time.monotonic() - self._looked < 30:
            return
        if self._asked != (c.url, c.token):
            self.offered = []
        self._asked, self._looked = (c.url, c.token), time.monotonic()
        try:
            async with asyncio.timeout(6), TelerouterClient(c, transport=self.ctx.transport) as tr:
                self.offered = offered(await tr.machines())
            self.silent = False
        except (RemoteError, TimeoutError) as e:
            self.silent = True
            log.info("telerouter's machines: %s", e)

    def runners(self) -> list[dict]:
        """What an admin can choose from when giving a request to ADM. Call look() first."""
        c, out = self.ctx.cfg.adm, []
        if not self.problem(sandbox.RUNNER) or c.agent.default_runner == sandbox.RUNNER:
            out.append(dict(id=sandbox.RUNNER, name="Built-in", agent="Hermes", label="Hermes sandbox",
                            models=[sandbox.MODEL], default_model=sandbox.MODEL, agent_default=sandbox.MODEL,
                            problem=self.problem(sandbox.RUNNER)))
        if c.telerouter.url and c.telerouter.token:
            main = main_machine(c.telerouter, self.offered)
            many = Counter(m["agent"] for m in self.offered)
            some = self.offered if main else [{"id": "", "name": "", "kind": "claude", "agent": AGENTS["claude"], "models": [], "default_model": "",
                                               "problem": ""}, *self.offered]
            for m in sorted(some, key=lambda m: m is not main):
                rid = "telerouter" if m is main or not m["id"] else f"tr:{m['id']}"
                own = c.agent.telerouter_model if rid == c.agent.default_runner else ""
                out.append({"id": rid, "name": m["name"], "agent": m["agent"], "agent_default": m["default_model"], "default_model": own or m["default_model"],
                            "label": f"{m['agent']} ({m['name'] + ', ' if many[m['agent']] > 1 and m['name'] else ''}through telerouter)",
                            "models": m["models"] or (["opus", "sonnet", "haiku"] if m["kind"] == "claude" else []),
                            "problem": self.trouble(rid)})
        for m in c.machines:
            out.append({"id": m.id, "name": m.name, "agent": m.agent, "agent_default": m.agent_default, "default_model": m.default_model or m.agent_default,
                        "label": f"{m.agent} on {m.name}", "models": list(dict.fromkeys([*m.models, *m.available_models])), "problem": self.problem(m.id)})
        return out

    async def cancel(self, job_id: str) -> None:
        await self.jobs.finish(job_id, "cancelled")


def agent_routes(app: FastAPI, ctx: Ctx, adm: Adm) -> None:
    """/mcp and /upload/: no session, a bearer token per job and per file."""
    db, locks, ending = adm.db, adm.locks, adm.ending

    async def mcp(request: Request):
        return await adm.mcp.handle(request, ctx.client_ip(request), ctx.throttle)

    def auth(request: Request, uid: str) -> tuple[dict, dict]:
        tok = security.bearer(request.headers)
        u = db.upload(uid) if re.match(r"^u_[0-9a-f]{16}$", uid) else None
        j = db.request(u["request_id"]) if u else None
        if not (u and j and tok.startswith("adu_") and security.token_matches(tok, u["token_hash"]) and j["state"] in ACTIVE):
            ctx.charge(f"up:{ctx.client_ip(request)}")
            raise HTTPException(401, "unauthorized")
        return u, j

    async def put_or_wait(uid: str, request: Request):
        try:
            return await put(uid, request)
        except OSError as e:
            log.warning("upload %s: %s", uid, e)
            raise HTTPException(503, "ADM's disk does not answer or is full; try again, from received_bytes") from e

    async def status(uid: str, request: Request):
        u, _j = auth(request, uid)
        return {"upload_id": u["id"], "size": u["size"], "received_bytes": u["received"], "state": u["state"]}

    async def put(uid: str, request: Request):
        u, j = auth(request, uid)
        if u["state"] != "open":
            raise HTTPException(409, f"upload is {u['state']}")
        for k in [k for k, v in locks.items() if not v.locked()]:
            locks.pop(k)
        lock = locks.setdefault(uid, asyncio.Lock())
        if lock.locked():
            raise HTTPException(409, "this upload is already running")
        await lock.acquire()
        part = Part(ctx, adm.jobs.staged(uid))
        try:
            return await receive(uid, u, j, request, part)
        finally:
            async def let_go() -> None:
                try:
                    await part.end()
                    size = await asyncio.get_running_loop().run_in_executor(ctx.stream_pool, size_of, part.path)
                    now = db.upload(uid) or {}
                    if now.get("state") == "open" and now["received"] != size <= now["size"]:     # what landed after we gave up
                        db.set_upload(uid, received=size, state="complete" if size == now["size"] else "open")
                    if (db.upload(uid) or {}).get("state") not in ("open", "complete"):
                        ctx.fs_pool.submit(gone, part.path)          # cancelled meanwhile
                finally:
                    lock.release()
            end = asyncio.create_task(let_go())
            ending.add(end)
            end.add_done_callback(ending.discard)
            if not part.busy:
                await asyncio.shield(end)

    async def receive(uid: str, u: dict, j: dict, request: Request, part: Part):
        have = await part.do(size_of, part.path)
        start = 0
        cr = request.headers.get("content-range", "")
        if cr:
            m = re.match(r"^bytes (\d{1,18})-(\d{1,18})/(\d{1,18}|\*)$", cr.strip())
            if not m or (m.group(3) != "*" and int(m.group(3)) != u["size"]):
                raise HTTPException(400, "bad Content-Range")
            start = int(m.group(1))
            if start != have:
                return JSONResponse({"detail": "resume from received_bytes", "received_bytes": have}, 416)
        received = start
        await part.open(start)
        buf, saved = bytearray(), time.monotonic()
        try:
            async for chunk in request.stream():
                received += len(chunk)
                if received > u["size"]:
                    raise HTTPException(413, f"more data than the announced {u['size']} bytes")
                buf += chunk
                if len(buf) >= CHUNK:
                    await part.do(part.file.write, bytes(buf))
                    buf.clear()
                    if time.monotonic() - saved > 5:
                        db.set_upload(uid, received=received)
                        saved = time.monotonic()
                        if (db.request(j["id"]) or {}).get("state") not in ACTIVE:
                            raise HTTPException(409, "the request has ended")
        except ClientDisconnect:
            pass
        if buf:
            await part.do(part.file.write, bytes(buf))
        await part.do(part.file.flush)
        if (db.request(j["id"]) or {}).get("state") not in ACTIVE:
            raise HTTPException(409, "the request has ended")
        size = await part.do(size_of, part.path)
        done = size == u["size"]
        db.set_upload(uid, received=size, state="complete" if done else "open")
        if done:
            db.event(j["id"], "progress", f"received {u['filename']}")
        return {"upload_id": uid, "received_bytes": size, "size": u["size"], "state": "complete" if done else "open"}

    app.add_api_route("/mcp", mcp, methods=["GET", "POST", "DELETE"])
    app.add_api_route("/upload/{uid}", status, methods=["GET"])
    app.add_api_route("/upload/{uid}", put_or_wait, methods=["PUT"])


def internal_app(ctx: Ctx, adm: Adm) -> FastAPI:
    """What SSH tunnels lead to: agents' endpoints only, no UI and no admin API."""
    app = FastAPI(title="Kopyo agents", docs_url=None, redoc_url=None, openapi_url=None)
    agent_routes(app, ctx, adm)
    return app


def register(app: FastAPI, ctx: Ctx, adm: Adm) -> None:
    agent_routes(app, ctx, adm)
    ssh = adm.jobs.ssh

    def info(m: Machine) -> dict:
        return m.model_dump() | {"fingerprint": fingerprint(m.host_key) if m.host_key else "", "status": ssh.status(m)}

    def view(request: Request) -> dict:
        c = ctx.cfg.adm
        return {"telerouter": redact(c.telerouter), "agent": c.agent.model_dump(), "machines": [info(m) for m in c.machines],
                "runners": adm.runners(), "public_key": ssh.keys.public, "problem": adm.trouble(), "suggested_url": f"https://{request.headers.get('host', '')}"}

    def find(mid: str) -> Machine:
        m = next((m for m in ctx.cfg.adm.machines if m.id == mid), None)
        if not m:
            raise HTTPException(404, "No such machine.")
        return m

    def check(m: Machine) -> None:
        if any(o.id != m.id and o.host == m.host and o.tunnel_port == m.tunnel_port for o in ctx.cfg.adm.machines):
            raise HTTPException(422, "another machine entry uses this tunnel port on the same host")

    @app.get("/api/admin/adm")
    async def get_adm(request: Request):
        await adm.look()
        return view(request)

    @app.put("/api/admin/adm")
    async def put_adm(body: dict, request: Request):
        c = ctx.cfg.adm
        if set(body) - {"telerouter", "agent"} or not all(isinstance(v, dict) for v in body.values()):
            raise HTTPException(422, "telerouter and agent settings")
        new = {}
        if "telerouter" in body:
            old = c.telerouter.model_dump()
            given = {k: v for k, v in old.items() if k != "token"} | {k: v for k, v in body["telerouter"].items() if k in old and v is not None}
            new["telerouter"] = validate(Telerouter, merge_secrets(given, old))
        if "agent" in body:
            old = c.agent.model_dump()
            new["agent"] = validate(AgentSettings, old | {k: v for k, v in body["agent"].items() if k in old and v is not None})
            if new["agent"].default_runner != c.agent.default_runner:
                if new["agent"].default_runner != sandbox.RUNNER and not via_telerouter(new["agent"].default_runner):
                    find(new["agent"].default_runner)
                elif new["agent"].default_runner not in {x["id"] for x in adm.runners()}:
                    raise HTTPException(404, "That agent is unavailable.")
                if "telerouter_model" not in body["agent"]:
                    new["agent"].telerouter_model = ""          # it belonged to the other agent
        before = main_machine(c.telerouter, adm.offered)
        for k, v in new.items():
            setattr(c, k, v)
        if c.agent.default_runner != sandbox.RUNNER or "telerouter" in body:
            await adm.look()
        main = main_machine(c.telerouter, adm.offered)
        if main and c.agent.default_runner == f"tr:{main['id']}":
            c.agent.default_runner = "telerouter"               # the same machine, under the name it has now
        elif main and before and main["id"] != before["id"] and c.agent.default_runner == "telerouter" and "agent" not in new:
            c.agent.telerouter_model = ""                       # another agent does not know the old one's models
        ctx.store.save()
        adm.jobs.wake()
        return view(request)

    @app.post("/api/admin/adm/test")
    async def test_telerouter():
        adm._looked = 0.0                      # what is wrong now, not half a minute ago
        await adm.look()
        try:
            async with TelerouterClient(ctx.cfg.adm.telerouter, transport=ctx.transport) as tr:
                ms = await tr.machines()
        except RemoteError as e:
            return {"ok": False, "message": str(e)}
        if not ms:
            return {"ok": False, "message": "Connected, but no machine there accepts sessions."}
        return {"ok": True, "message": "Connected. Machines: " + ", ".join(str(m.get("name"))[:60] for m in ms[:10])}

    @app.post("/api/admin/adm/hostkey")
    async def host_key(body: HostKey):
        try:
            key = await fetch_host_key(body.host, body.port)
        except Exception as e:              # asyncssh raises many kinds
            raise HTTPException(502, f"The host key could not be read ({e.__class__.__name__}).") from e
        return {"host_key": key, "fingerprint": fingerprint(key)}

    @app.post("/api/admin/adm/machines")
    async def add_machine(body: dict, request: Request):
        body.pop("id", None)
        if not body.get("tunnel_port"):             # several agents can live on one host, each with its own port
            used = {o.tunnel_port for o in ctx.cfg.adm.machines if o.host == body.get("host")}
            body["tunnel_port"] = next(p for p in range(47910, 47999) if p not in used)
        m = validate(Machine, body)
        check(m)
        if len(ctx.cfg.adm.machines) >= 20:
            raise HTTPException(422, "20 machines at most")
        ctx.cfg.adm.machines.append(m)
        if adm.problem() == "no agent is set up yet":
            ctx.cfg.adm.agent.default_runner = m.id
        ctx.store.save()
        return view(request)

    @app.put("/api/admin/adm/machines/{mid}")
    async def put_machine(mid: str, body: dict, request: Request):
        old = find(mid)
        m = validate(Machine, old.model_dump() | body | {"id": mid})
        check(m)
        if (m.host, m.port) != (old.host, old.port) and m.host_key and m.host_key == old.host_key:
            raise HTTPException(422, "The address changed: read and confirm its host key again.")
        if m.kind != old.kind:
            m = m.model_copy(update={"available_models": [], "hermes_providers": [], "agent_default": "", "models_checked": 0})
        ctx.cfg.adm.machines[ctx.cfg.adm.machines.index(old)] = m
        ctx.store.save()
        await ssh._conn(m).close()
        return view(request)

    @app.delete("/api/admin/adm/machines/{mid}")
    async def delete_machine(mid: str, request: Request):
        m = find(mid)
        if adm.db.one("SELECT id FROM requests WHERE runner=? AND state IN ('queued','starting','working')", (mid,)):
            raise HTTPException(409, "A download is still using it.")
        ctx.cfg.adm.machines.remove(m)
        if ctx.cfg.adm.agent.default_runner == mid:
            ctx.cfg.adm.agent.default_runner = "telerouter"
        ctx.store.save()
        await ssh._conn(m).close()
        return view(request)

    @app.post("/api/admin/adm/machines/{mid}/test")
    async def test_machine(mid: str):
        m = find(mid)
        try:
            message = await ssh.test(m)
            with contextlib.suppress(SshError):
                found = await ssh.models(m)
                new = validate(Machine, find(mid).model_dump() | {
                    "available_models": [x for x in found["models"] if MODEL_RE.match(x)][:1500],
                    "hermes_providers": [x for x in found["providers"] if MODEL_RE.match(x)][:50],
                    "agent_default": found["agent_default"] if MODEL_RE.match(found["agent_default"]) else "", "models_checked": time.time()})
                ctx.cfg.adm.machines[ctx.cfg.adm.machines.index(find(mid))] = new
                ctx.store.save()
            return {"ok": True, "message": message, "machine": info(find(mid))}
        except SshError as e:
            return {"ok": False, "message": str(e)}

    @app.get("/api/admin/adm/jobs/{jid}")
    async def job(jid: str):
        """What the agent has been doing, for the admin."""
        j = adm.db.request(jid)
        if not j:
            raise HTTPException(404, "No such job.")
        return {k: j[k] for k in ("id", "title", "details", "state", "stage", "progress", "message", "summary", "error", "folder")} | {
            "agent": adm.jobs.agent_label(j), "screen": adm.jobs.screen(j),
            "events": [{"at": e["at"], "kind": e["kind"], "text": e["text"]} for e in adm.db.events(jid, limit=300)]}
