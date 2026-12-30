"""Playing a file: one session per player. HLS output grows in a folder of its own; ffmpeg is paused when it is far
ahead of the viewer, segments already watched are deleted, and a session nobody asks about any more is ended.

Seeking outside what the browser has buffered starts ffmpeg again at the new place (a new "generation"), so the
player's clock is `offset + video.currentTime`."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import shutil
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from . import languages, transcode
from .ctx import Ctx
from .db import loads
from .probe import ProbeError, run, source
from .transcode import Gpu, Plan

log = logging.getLogger("kopyo.play")
IDLE_S = 75                     # a player asks for something at least every 20 s, also while paused
AHEAD, RESUME = 30, 15          # segments: stop encoding this far ahead, go on at this distance
BEHIND = 15                     # segments kept behind the viewer; further back starts a new generation
PER_USER = 5
CAPS = {"h264", "hevc", "hevc10", "av1", "av110", "vp9", "vp910", "ac3", "eac3", "opus", "flac", "mp3", "hdr"}


@dataclass
class Session:
    id: str
    user: dict
    media: dict
    info: dict
    caps: set[str]
    max_height: int
    audio: int | None
    plan: Plan
    dir: Path
    gen: int = 0
    offset: float = 0
    proc: asyncio.subprocess.Process | None = None
    errors: bytearray = field(default_factory=bytearray)
    drain: asyncio.Task | None = None
    paused: bool = False
    wanted: int = 0               # the newest segment the player asked for
    purged: int = 0
    seen: float = field(default_factory=time.monotonic)
    started: float = field(default_factory=time.time)
    position: float = 0
    on: str = ""                  # what transcodes it: the GPU's name, "CPU", or "" when nothing does
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False
    turn: int = 0                 # counts seeks: a newer one makes the older give up


class Player:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.gpu = Gpu()
        self.sessions: dict[str, Session] = {}
        self.root = Path(ctx.settings.cache) / "play"
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)         # left over from a crash
        self.root.mkdir(parents=True, mode=0o700)
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        for s in list(self.sessions.values()):
            await self.end(s)

    def settings_changed(self, section: str) -> None:
        if section == "playback":
            self._detect = True

    async def _loop(self) -> None:
        self._detect = True
        while True:
            if self._detect:
                self._detect = False
                want = self.ctx.cfg.playback.gpu
                try:
                    self.gpu = await transcode.detect_gpu(self.ctx.settings.ffmpeg, want) if want != "off" else Gpu()
                except Exception:
                    log.exception("looking for a GPU")
                log.info("transcoding on: %s%s", self.gpu.name, f" ({'; '.join(self.gpu.tried)})" if self.gpu.tried else "")
            for s in list(self.sessions.values()):
                try:
                    if time.monotonic() - s.seen > IDLE_S:
                        await self.end(s)
                    else:
                        await self._pace(s)
                except Exception:
                    log.exception("play session")
            await asyncio.sleep(1)

    # -- one session's ffmpeg -----------------------------------------------------------------------
    def out(self, s: Session) -> Path:
        return s.dir / str(s.gen)

    async def _pace(self, s: Session) -> None:
        if s.plan.mode == "direct" or s.lock.locked():
            return
        d = self.out(s)
        for n in range(s.purged, s.wanted - BEHIND):
            (d / f"s{n:05d}.m4s").unlink(missing_ok=True)
            s.purged = n + 1
        if not s.proc or s.proc.returncode is not None:
            return
        proc = s.proc
        made = await asyncio.to_thread(newest, d)
        if s.proc is not proc or proc.returncode is not None or s.lock.locked():
            return                                           # replaced while we looked
        ahead = made - s.wanted
        if not s.paused and ahead > AHEAD:
            s.proc.send_signal(signal.SIGSTOP)
            s.paused = True
        elif s.paused and ahead < RESUME:
            s.proc.send_signal(signal.SIGCONT)
            s.paused = False

    async def _kill(self, s: Session) -> None:
        p, s.proc = s.proc, None
        if p and p.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                p.kill()                                     # also ends a stopped process
            await p.wait()
        if s.drain:
            s.drain.cancel()
            s.drain = None
        s.paused = False

    async def end(self, s: Session) -> None:
        self.sessions.pop(s.id, None)
        s.closed = True
        async with s.lock:
            await self._kill(s)
            await asyncio.to_thread(shutil.rmtree, s.dir, True)

    async def _keyframe(self, s: Session, at: float) -> float:
        """Copied video can only start at a keyframe: the last one at or before `at`."""
        if at <= 0:
            return 0
        base = s.info.get("start", 0.0)
        try:
            async with self.ctx.opened(s.media["path"]) as fd:
                raw = await run(self.ctx.settings.ffprobe, "-v", "error", "-select_streams", str(s.info["video"]["index"]), "-read_intervals",
                                f"{at + base:.3f}%+#1", "-show_entries", "packet=pts_time", "-of", "csv=p=0", *source(s.media["path"], fd), timeout=25, fd=fd)
            t = float(re.findall(rb"[\d.]+", raw)[0]) - base
            return max(0.0, t) if t <= at + 0.5 else at
        except (ProbeError, OSError, IndexError, ValueError):
            return at

    def room(self, plan: Plan, but: Session | None = None) -> None:
        others = sum(1 for s in self.sessions.values() if s is not but and s.plan.mode == "transcode")
        if plan.mode == "transcode" and others >= self.ctx.cfg.playback.max_transcodes:
            raise HTTPException(503, "The server is converting as many videos as it can. Try again when someone stops watching.")

    async def go(self, s: Session, position: float, height: int, audio: int | None) -> None:
        """Play from `position`, perhaps in another quality or language. One change at a time; the newest wins. When
        it fails the session is over: a half-changed one would keep its place and never play again."""
        s.turn += 1
        turn = s.turn
        async with s.lock:
            self._check(s, turn)
            plan = transcode.plan(s.info, s.caps, height, audio)
            self.room(plan, s)
            s.plan, s.max_height, s.audio, s.position = plan, height, audio, position
            try:
                if plan.mode == "direct":
                    await self._kill(s)
                else:
                    await self._launch(s, position, turn)
                s.seen = time.monotonic()
                return
            except HTTPException as e:
                if e.status_code == 409:
                    raise
                failed: BaseException = e
            except BaseException as e:  # noqa: BLE001 - also when cancelled
                failed = e
        await asyncio.shield(self.end(s))
        raise failed

    @staticmethod
    def _check(s: Session, turn: int) -> None:
        if s.closed:
            raise HTTPException(404, "This session has ended.")
        if s.turn != turn:
            raise HTTPException(409, "Another jump came after this one.")

    async def _launch(self, s: Session, position: float, turn: int) -> None:
        """(Re)start ffmpeg at `position` and wait until there is something to play."""
        await self._kill(s)
        position = max(0.0, min(position, max(0.0, s.info["duration"] - 2)))
        s.offset = await self._keyframe(s, position) if s.plan.mode == "copy" else position
        for gpu in ([self.gpu, Gpu()] if s.plan.mode == "transcode" and self.gpu.kind != "off" else [Gpu()]):
            self._check(s, turn)
            s.gen, s.wanted, s.purged = s.gen + 1, 0, 0
            d = self.out(s)
            d.mkdir(parents=True, mode=0o700)
            s.on = "" if s.plan.mode == "copy" else gpu.name
            # copied video: aim a little past the keyframe, because ffmpeg looks up to 0.13 s earlier for B-frames
            at = s.offset + 0.2 if s.plan.mode == "copy" and s.offset else s.offset
            s.errors = bytearray()
            try:
                async with contextlib.AsyncExitStack() as stack:
                    fd = await stack.enter_async_context(self.ctx.opened(s.media["path"]))
                    afd = await stack.enter_async_context(self.ctx.opened(s.plan.audio_path)) if s.plan.audio_path else None
                    pass_fds = (fd, afd) if afd is not None else (fd,)
                    cmd = transcode.command(self.ctx.settings.ffmpeg, s.media["path"], s.info, s.plan, at, str(d), gpu, fd, afd, video_offset=s.offset)
                    s.proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                                                                  stderr=asyncio.subprocess.PIPE, pass_fds=pass_fds)
            except OSError as e:
                raise HTTPException(404, "That file can't be read right now.") from e
            s.drain = asyncio.create_task(drain(s.proc.stderr, s.errors))
            if await self._ready(s, d, turn):
                await asyncio.to_thread(clear_but, s.dir, d.name)
                return
            log.warning("ffmpeg (%s) could not play media %d: %s", s.on or "copy", s.media["id"], s.errors.decode(errors="replace")[-400:].strip())
            await self._kill(s)
            await asyncio.to_thread(shutil.rmtree, d, True)
        raise HTTPException(500, "This file can't be played. The server log has the details.")

    async def _ready(self, s: Session, d: Path, turn: int) -> bool:
        until = time.monotonic() + 40
        while time.monotonic() < until:
            self._check(s, turn)
            if (d / "index.m3u8").exists() and (d / "s00000.m4s").exists():
                return True
            if s.proc.returncode is not None:
                return s.proc.returncode == 0 and (d / "index.m3u8").exists()
            await asyncio.sleep(0.1)
        return False



def clear_but(d: Path, keep: str) -> None:
    for old in d.iterdir():
        if old.name != keep:
            shutil.rmtree(old, True)


async def drain(stream, into: bytearray) -> None:
    while chunk := await stream.read(4096):
        into.extend(chunk)
        del into[:-4000]


def newest(d: Path) -> int:
    nums = [int(f[1:6]) for f in os.listdir(d) if f.endswith(".m4s")] if d.is_dir() else []
    return max(nums, default=-1)


class FileStream(StreamingResponse):
    """Lets go of the file whatever happens, also when the browser left before the first byte."""

    def __init__(self, *a, done, **kw):
        super().__init__(*a, **kw)
        self.done = done

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.done.__aexit__(None, None, None)


def part_of(rng: str, size: int) -> tuple[int, int, int]:
    """(first byte, last byte, status) for a Range header."""
    m = re.match(r"^bytes=(\d{0,18})-(\d{0,18})$", rng.strip())
    a, b = m.groups() if m else ("", "")
    if not (a or b):
        return 0, size - 1, 200
    first = int(a) if a else max(0, size - int(b))
    last = min(size - 1, int(b)) if a and b else size - 1
    if first > last:
        raise HTTPException(416, headers={"Content-Range": f"bytes */{size}"})
    return first, last, 206


class FileReplaced(Exception):
    """Another file is at this path now."""


async def stream_file(ctx: Ctx, path: str, rng: str, same: tuple[int, float] | None = None) -> StreamingResponse:
    """A media file with single byte ranges, read in the media threads: a share that hangs stalls this video only.
    With `same` (size, mtime) only that very file is sent, else FileReplaced."""
    try:
        keep = ctx.opened(path)
        fd = await keep.__aenter__()
    except OSError as e:
        raise HTTPException(404, "That file can't be read right now.") from e
    try:
        st = await ctx.fs(os.fstat, fd, wait=15)
        size = st.st_size
        if same and (size != same[0] or abs(st.st_mtime - same[1]) >= 2):            # shares round the time, like in library.py
            raise FileReplaced
        first, last, code = part_of(rng, size)
    except BaseException:
        await keep.__aexit__(None, None, None)
        raise

    async def body():
        at = first
        while at <= last:
            chunk = await ctx.stream(os.pread, fd, min(last + 1 - at, 1024 * 1024), at, wait=60)
            if not chunk:
                raise OSError(5, "the file became shorter")
            at += len(chunk)
            yield chunk
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(last - first + 1)}
    if code == 206:
        headers["Content-Range"] = f"bytes {first}-{last}/{size}"
    return FileStream(body(), code, headers, "video/mp4", done=keep)


class Play(BaseModel):
    media_id: int
    position: float = Field(default=0, ge=0, le=1_000_000, allow_inf_nan=False)
    caps: list[str] = Field(default_factory=list, max_length=40)
    max_height: int = Field(default=0, ge=0, le=4320)
    audio: int | None = Field(default=None, ge=-1_000_000, le=1_000_000)


class Seek(BaseModel):
    position: float = Field(ge=0, le=1_000_000, allow_inf_nan=False)
    max_height: int | None = Field(default=None, ge=0, le=4320)
    audio: int | None = Field(default=None, ge=-1_000_000, le=1_000_000)


class Ping(BaseModel):
    position: float = Field(ge=0, le=1_000_000, allow_inf_nan=False)


def register(app: FastAPI, ctx: Ctx, player: Player) -> None:
    db = ctx.db

    async def there(path: str) -> bool:
        try:
            async with ctx.opened(path):
                return True
        except OSError:
            return False

    def answer(s: Session) -> dict:
        direct = s.plan.mode == "direct"
        return {"id": s.id, "mode": s.plan.mode, "offset": 0 if direct else s.offset, "duration": s.info["duration"],
                "url": f"/api/play/{s.id}/file" if direct else f"/api/play/{s.id}/{s.gen}/index.m3u8", "height": s.plan.height, "on": s.on,
                "reason": s.plan.reason, "audio": s.plan.audio, "max_height": s.max_height,
                "audios": [{k: a[k] for k in ("index", "lang", "title", "channels", "codec")} | {"source": a.get("source", "video")} for a in languages.sound(ctx.cfg, s.info["audio"], s.plan.audio)],
                "source_height": transcode.source_height(s.info["video"])}

    def find(sid: str, request: Request) -> Session:
        s = player.sessions.get(sid)
        if not s or s.user["id"] != request.state.user["id"]:
            raise HTTPException(404, "This session has ended.")
        s.seen = time.monotonic()
        return s

    @app.post("/api/play")
    async def play(body: Play, request: Request):
        m = db.one("SELECT * FROM media WHERE id=?", (body.media_id,))
        info = loads(m["probe"], None) if m else None
        if not m or not info or m["gone"] or not await there(m["path"]):
            raise HTTPException(404, "That file is not there any more.")
        info = transcode.for_display(info, m["path"])
        if getattr(app.state, "dubs", None):
            info = app.state.dubs.with_dubs(m["id"], info)
        caps = set(body.caps) & CAPS
        audio = languages.start(ctx.cfg, info["audio"]) if body.audio is None else body.audio
        plan = transcode.plan(info, caps, body.max_height, audio)
        mine = sorted((s for s in player.sessions.values() if s.user["id"] == request.state.user["id"]), key=lambda s: s.seen)
        for old in mine[:max(0, len(mine) - PER_USER + 1)]:
            await player.end(old)
        player.room(plan)
        sid = secrets.token_hex(16)
        s = Session(sid, dict(request.state.user), m, info, caps, body.max_height, audio, plan, player.root / sid, position=body.position)
        player.sessions[sid] = s
        await player.go(s, body.position, body.max_height, audio)
        return answer(s)

    @app.post("/api/play/{sid}/seek")
    async def seek(sid: str, body: Seek, request: Request):
        """Another position, quality or sound track."""
        s = find(sid, request)
        if getattr(app.state, "dubs", None):
            base = loads(s.media["probe"], None)
            if base:
                s.info = app.state.dubs.with_dubs(s.media["id"], transcode.for_display(base, s.media["path"]))
        await player.go(s, body.position, s.max_height if body.max_height is None else body.max_height, s.audio if body.audio is None else body.audio)
        return answer(s)

    @app.post("/api/play/{sid}/ping")
    async def ping(sid: str, body: Ping, request: Request):
        find(sid, request).position = body.position
        return {"ok": True}

    @app.delete("/api/play/{sid}")
    async def stop(sid: str, request: Request):
        await player.end(find(sid, request))
        return {"ok": True}

    @app.get("/api/play/{sid}/file")
    async def direct(sid: str, request: Request):
        s = find(sid, request)
        if s.plan.mode != "direct":
            raise HTTPException(404)
        return await stream_file(ctx, s.media["path"], request.headers.get("range", ""))

    @app.get("/api/play/{sid}/{gen}/{name}")
    async def part(sid: str, gen: int, name: str, request: Request):
        s = find(sid, request)
        m = re.match(r"^(?:index\.m3u8|init\.mp4|s(\d{5})\.m4s)$", name)
        if not m or gen != s.gen:
            raise HTTPException(404)
        p = player.out(s) / name
        if not p.is_file():
            raise HTTPException(404)
        if name == "index.m3u8":
            # without a start hint Safari would jump to the end of a playlist that is still growing
            text = (await asyncio.to_thread(p.read_text)).replace("#EXTM3U\n", "#EXTM3U\n#EXT-X-START:TIME-OFFSET=0,PRECISE=YES\n", 1)
            return Response(text, media_type="application/vnd.apple.mpegurl")
        if m.group(1):
            s.wanted = max(s.wanted, int(m.group(1)))
        return FileResponse(p, media_type="video/mp4")

    @app.get("/api/admin/playing")
    async def playing():
        rows = []
        for s in player.sessions.values():
            t = db.one("SELECT title, kind FROM titles WHERE id=?", (s.media["title_id"],)) or {"title": "?", "kind": "movie"}
            rows.append({"user": s.user["username"], "title": t["title"], "season": s.media["season"], "episode": s.media["episode"], "kind": t["kind"],
                         "mode": s.plan.mode, "height": s.plan.height, "on": s.on, "reason": s.plan.reason, "position": s.position,
                         "duration": s.info["duration"], "started": s.started})
        return {"sessions": rows, "gpu": {"kind": player.gpu.kind, "name": player.gpu.name, "tried": player.gpu.tried}}
