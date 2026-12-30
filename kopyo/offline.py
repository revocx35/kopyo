"""Files for keeping on a phone: the original, or a smaller copy made for it.

A copy is converted as a whole before it is fetched, so that the phone knows its size and can go on after a break. One
conversion runs at a time and gives way to people who are watching. Copies are temporary: the phone deletes the job when it
has the file, and what nobody asks for is removed after three days."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import shutil
import signal
import time
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import languages, transcode
from .ctx import Ctx
from .db import loads
from .playback import FileReplaced, Player, drain, stream_file
from .transcode import Gpu

log = logging.getLogger("kopyo.offline")
KEEP_S = 3 * 86400
PER_USER = 200                  # unfinished jobs: a long show, not a flood
SPARE = 1024 ** 3               # never fill the disk to the last byte
NO_ROOM = "The server ran out of room for this file. Try a smaller size, or later."
WORTH = 0.9                     # a copy that is hardly smaller than the original is no use


def reserve(size: int) -> int:
    """The estimate is an average: a restless film takes up to the full bitrate, a third more."""
    return size * 4 // 3


def choices(info: dict, size: int, gpu: Gpu, room: int) -> list[dict]:
    """The smaller copies worth offering, best first."""
    out = []
    if not info["duration"]:                    # nobody knows how large it would become
        return out
    for hevc in ([False, True] if gpu.hevc else [False]):
        for h in reversed(transcode.HEIGHTS):
            n = transcode.file_size(info, h, hevc)
            if h <= min(1080, max(360, transcode.source_height(info["video"]))) and n < size * WORTH and reserve(n) < room:
                out.append({"height": h, "codec": "hevc" if hevc else "h264", "size": n})
    return sorted(out, key=lambda c: (-c["height"], c["codec"]))


class Offline:
    def __init__(self, ctx: Ctx, player: Player):
        self.ctx, self.player = ctx, player
        self.root = Path(ctx.settings.cache) / "offline"
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self.now: str = ""                      # the job being converted
        self.part = 0.0                         # how much of it is done
        self.proc: asyncio.subprocess.Process | None = None

    async def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.ctx.db.x("UPDATE offline SET state='waiting' WHERE state='converting'")        # cut off by a restart
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def wake(self) -> None:
        self._wake.set()

    @property
    def room(self) -> int:
        return self.ctx.cfg.playback.offline_gb * 1024 ** 3

    def file(self, jid: str) -> Path:
        return self.root / f"{jid}.mp4"

    async def _loop(self) -> None:
        while True:
            self._wake.clear()
            busy = False
            try:
                await asyncio.to_thread(self.sweep)
                busy = await self._one()
            except Exception:
                log.exception("files for phones")
            if not busy:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), 30)

    def sweep(self) -> None:
        """Forget old jobs, and remove every file that belongs to none."""
        self.ctx.db.x("DELETE FROM offline WHERE updated < ? AND state<>'converting'", (time.time() - KEEP_S,))
        # listed before the question: a file that appears in between has a job we would not see
        there = list(self.root.iterdir())
        known = {f"{r['id']}.mp4" for r in self.ctx.db.q("SELECT id FROM offline WHERE state='ready' AND height>0")}
        for f in there:
            if f.name not in known:
                f.unlink(missing_ok=True)
        for lost in known - {f.name for f in there}:                                        # somebody emptied the cache
            self.ctx.db.x("DELETE FROM offline WHERE id=?", (lost.removesuffix(".mp4"),))

    def _used(self) -> int:
        n = 0
        for f in self.root.iterdir():
            with contextlib.suppress(FileNotFoundError):            # fetched and dropped this moment
                n += f.stat().st_size
        return n

    def _fits(self, size: int) -> bool:
        return self._used() + size <= self.room and shutil.disk_usage(self.root).free > size + SPARE

    def _overflows(self) -> bool:
        """The file being made takes more than was thought, or something else fills the disk."""
        return self._used() > self.room or shutil.disk_usage(self.root).free < SPARE // 2

    async def _one(self) -> bool:
        """Convert the oldest job there is room for. False when there is nothing to do right now."""
        db = self.ctx.db
        for j in db.q("SELECT o.*, m.path, m.probe, m.gone FROM offline o JOIN media m ON m.id=o.media_id WHERE o.state='waiting' ORDER BY o.created, o.rowid"):
            info = loads(j["probe"], None)
            if not info or j["gone"]:
                self._end(j["id"], "failed", error="That file is not there any more.")
                continue
            info = transcode.for_display(info, j["path"])
            need = reserve(transcode.file_size(info, j["height"], j["codec"] == "hevc"))
            if not need or need > self.room:                # the admin made the room smaller meanwhile
                self._end(j["id"], "failed", error="The server has too little room set aside for this size. Try a smaller one.")
                continue
            if await asyncio.to_thread(self._fits, need):
                break
        else:
            return False                                    # until a phone has fetched something
        self.now, self.part = j["id"], 0.0
        db.x("UPDATE offline SET state='converting', updated=? WHERE id=?", (time.time(), j["id"]))
        part = self.root / f"{j['id']}.part"
        try:
            gpu = self.player.gpu
            for on in [gpu, Gpu()] if gpu.kind != "off" else [gpu]:
                why = await self._convert(j, info, on, part)
                if not why or why == NO_ROOM or not self._wanted(j["id"]):
                    break
                log.warning("converting media %d for a phone on %s: %s", j["media_id"], on.name, why)
            if not self._wanted(j["id"]):
                return True
            if why:
                self._end(j["id"], "failed", error=NO_ROOM if why == NO_ROOM else "This file could not be converted.")
            else:
                size = part.stat().st_size
                part.replace(self.file(j["id"]))
                self._end(j["id"], "ready", size=size)
            return True
        except asyncio.CancelledError:
            db.x("UPDATE offline SET state='waiting' WHERE id=? AND state='converting'", (j["id"],))
            raise
        except Exception:
            self._end(j["id"], "failed", error="This file could not be converted.")
            raise
        finally:
            part.unlink(missing_ok=True)
            self.now = ""

    def _wanted(self, jid: str) -> bool:
        return self.ctx.db.one("SELECT 1 FROM offline WHERE id=?", (jid,)) is not None

    def _end(self, jid: str, state: str, **kw) -> None:
        sets = "".join(f", {k}=?" for k in kw)
        self.ctx.db.x(f"UPDATE offline SET state=?, updated=?{sets} WHERE id=?", (state, time.time(), *kw.values(), jid))

    def _give_way(self, gpu: Gpu) -> bool:
        """People who watch come first: on the processor always, on a GPU when all its places are taken."""
        live = sum(1 for s in self.player.sessions.values() if s.plan.mode == "transcode")
        return live > 0 if gpu.kind == "off" else live >= self.ctx.cfg.playback.max_transcodes

    async def _convert(self, j: dict, info: dict, gpu: Gpu, part: Path) -> str:
        """'' when it worked, else why not."""
        audio_path = ""
        audio_delay = 0.0
        if j["audio"] is not None and j["audio"] < 0:
            row = self.ctx.db.one("SELECT path, sync_offset FROM dubs WHERE id=? AND media_id=?", (-j["audio"], j["media_id"]))
            if not row:
                return "that dub track is gone"
            audio_path = row["path"]
            audio_delay = float(row["sync_offset"] or 0.0)
        try:
            async with contextlib.AsyncExitStack() as stack:
                fd = await stack.enter_async_context(self.ctx.opened(j["path"]))
                afd = await stack.enter_async_context(self.ctx.opened(audio_path)) if audio_path else None
                pass_fds = (fd, afd) if afd is not None else (fd,)
                cmd = transcode.file_command(self.ctx.settings.ffmpeg, j["path"], info, j["height"], j["codec"] == "hevc",
                                             j["audio"], str(part), gpu, fd, audio_path, afd, audio_delay=audio_delay)
                nice = shutil.which("nice")
                self.proc = p = await asyncio.create_subprocess_exec(*([nice, "-n", "10"] if nice else []), *cmd, stdin=asyncio.subprocess.DEVNULL,
                                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, pass_fds=pass_fds)
        except OSError as e:
            return str(e)
        errors, paused = bytearray(), False
        side = [asyncio.create_task(drain(p.stderr, errors)), asyncio.create_task(self._follow(p.stdout, info["duration"]))]
        over = asyncio.create_task(p.wait())
        try:
            while p.returncode is None:
                if not self._wanted(j["id"]):
                    return "cancelled"
                if await asyncio.to_thread(self._overflows):
                    return NO_ROOM
                if self._give_way(gpu) != paused:
                    paused = not paused
                    p.send_signal(signal.SIGSTOP if paused else signal.SIGCONT)
                await asyncio.wait({over}, timeout=1)
            await asyncio.gather(*side)
        finally:
            if p.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    p.kill()                                # also ends a stopped process
            await over
            for t in side:
                t.cancel()
            self.proc = None
        if p.returncode or not part.is_file():
            return errors.decode(errors="replace")[-400:].strip() or f"exit {p.returncode}"
        # a damaged source can end early without an error
        return "" if not info["duration"] or self.part > 0.9 else f"it stopped at {self.part:.0%}"

    async def _follow(self, stream, duration: float) -> None:
        while line := await stream.readline():
            k, _, v = line.decode(errors="replace").strip().partition("=")
            if k == "out_time_us" and v.isdigit() and duration:
                self.part = min(1.0, int(v) / 1e6 / duration)


class Want(BaseModel):
    media_id: int
    height: int = Field(default=0, ge=0, le=1080)            # 0 = the original file
    codec: Literal["h264", "hevc"] = "h264"
    audio: int | None = Field(default=None, ge=-1_000_000, le=1_000_000)


def register(app: FastAPI, ctx: Ctx, off: Offline) -> None:
    db = ctx.db

    def media(mid: int) -> tuple[dict, dict]:
        m = db.one("SELECT * FROM media WHERE id=? AND gone=0", (mid,))
        info = loads(m["probe"], None) if m else None
        if not m or not info:
            raise HTTPException(404, "That file is not there any more.")
        info = transcode.for_display(info, m["path"])
        if getattr(app.state, "dubs", None):
            info = app.state.dubs.with_dubs(m["id"], info)
        return m, info

    def view(j: dict) -> dict:
        now = j["id"] == off.now and j["state"] == "converting"
        return {k: j[k] for k in ("id", "media_id", "height", "codec", "audio", "state", "size", "error")} | {
            "progress": 1.0 if j["state"] == "ready" else round(off.part, 4) if now else 0.0}

    def find(jid: str, request: Request) -> dict:
        j = db.one("SELECT * FROM offline WHERE id=? AND user_id=?", (jid, request.state.user["id"]))
        if not j:
            raise HTTPException(404, "This download is not there any more.")
        return j

    @app.get("/api/media/{media_id}/offline")
    async def options(media_id: int):
        """What a phone can get of this file."""
        m, info = media(media_id)
        v = info["video"]
        return {"media_id": media_id, "duration": info["duration"], "smaller": choices(info, m["size"], off.player.gpu, off.room),
                "original": {"size": m["size"], "height": transcode.source_height(v), "codec": v["codec"], "bits": v["bits"], "hdr": v["hdr"],
                             "container": info["container"]},
                "audios": [{k: a[k] for k in ("index", "lang", "title", "channels", "codec", "default")} | {"source": a.get("source", "video")} for a in languages.sound(ctx.cfg, info["audio"])]}

    @app.get("/api/offline")
    async def mine(request: Request):
        now = time.time()                       # a phone that asks still wants them
        db.x("UPDATE offline SET updated=? WHERE user_id=? AND state='waiting' AND updated<?", (now, request.state.user["id"], now - 3600))
        return {"jobs": [view(j) for j in db.q("SELECT * FROM offline WHERE user_id=? ORDER BY created, rowid", (request.state.user["id"],))]}

    @app.post("/api/offline")
    async def create(body: Want, request: Request):
        uid = request.state.user["id"]
        m, info = media(body.media_id)
        codec, audio = body.codec if body.height else "", None
        if body.height:
            if not any(c["height"] == body.height and c["codec"] == codec for c in choices(info, m["size"], off.player.gpu, off.room)):
                raise HTTPException(409, "This size is not available for this file.")
            tracks = info["audio"]
            want = languages.start(ctx.cfg, tracks) if body.audio is None else body.audio
            pick = next((a for a in tracks if a["index"] == want), None) or next((a for a in tracks if a["default"]), None) or (tracks[0] if tracks else None)
            audio = pick["index"] if pick else None
        now_there = (0, 0.0)
        if not body.height:
            try:                                # not what the last scan saw: the file may be another one since
                st = await ctx.fs(os.stat, m["path"], wait=15)
            except OSError as e:
                raise HTTPException(404, "That file can't be read right now.") from e
            now_there = (st.st_size, st.st_mtime)
        # the phone may ask twice when it did not hear the answer
        same = db.one("SELECT * FROM offline WHERE user_id=? AND media_id=? AND height=? AND codec=? AND audio IS ? AND state<>'failed'",
                      (uid, m["id"], body.height, codec, audio))
        if same and (body.height or (same["size"], same["mtime"]) == now_there):
            return view(same)
        if db.one("SELECT COUNT(*) AS n FROM offline WHERE user_id=?", (uid,))["n"] >= PER_USER:
            raise HTTPException(429, "You have many downloads waiting. Fetch or remove some first.")
        jid, now = secrets.token_hex(16), time.time()
        db.insert("offline", id=jid, user_id=uid, media_id=m["id"], height=body.height, codec=codec, audio=audio, created=now, updated=now,
                  **({"state": "waiting"} if body.height else {"state": "ready", "size": now_there[0], "mtime": now_there[1]}))
        off.wake()
        return view(find(jid, request))

    @app.get("/api/offline/{jid}")
    async def one(jid: str, request: Request):
        return view(find(jid, request))

    @app.get("/api/offline/{jid}/file")
    async def fetch(jid: str, request: Request):
        j = find(jid, request)
        if j["state"] != "ready":
            raise HTTPException(409, "This download is not ready yet.")
        rng = request.headers.get("range", "")
        db.x("UPDATE offline SET updated=? WHERE id=?", (time.time(), jid))
        if not j["height"]:
            m, _info = media(j["media_id"])
            try:
                # the file itself is asked: the library may not have noticed yet
                return await stream_file(ctx, m["path"], rng, (j["size"], j["mtime"]))
            except FileReplaced:
                # half of the old file and half of the new one would play nowhere
                db.x("DELETE FROM offline WHERE id=?", (jid,))
                raise HTTPException(404, "The file was replaced by another one.") from None
        return await stream_file(ctx, str(off.file(jid)), rng)

    @app.delete("/api/offline/{jid}")
    async def drop(jid: str, request: Request):
        j = find(jid, request)
        db.x("DELETE FROM offline WHERE id=?", (jid,))
        if j["height"] and j["state"] == "ready":
            off.file(jid).unlink(missing_ok=True)
        off.wake()
        return {"ok": True}
