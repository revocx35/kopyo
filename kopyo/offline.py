"""Files for keeping on a phone: the original, or a smaller copy made for it.

A copy is converted as a whole before it is fetched, so that the phone knows its size and can go on after a break. One
conversion runs at a time and gives way to people who are watching. Copies are temporary: the phone deletes the job when it
has the file, and what nobody fetches is removed after three days."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import shutil
import signal
import time
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import transcode
from .ctx import Ctx
from .db import loads
from .playback import Player, drain, stream_file
from .transcode import Gpu

log = logging.getLogger("kopyo.offline")
KEEP_S = 3 * 86400
PER_USER = 200                  # unfinished jobs: a long show, not a flood
SPARE = 1024 ** 3               # never fill the disk to the last byte
WORTH = 0.9                     # a copy that is hardly smaller than the original is no use


def choices(info: dict, size: int, gpu: Gpu, room: int) -> list[dict]:
    """The smaller copies worth offering, best first."""
    out = []
    for hevc in ([False, True] if gpu.hevc else [False]):
        for h in reversed(transcode.HEIGHTS):
            n = transcode.file_size(info, h, hevc)
            if h <= min(1080, max(360, transcode.source_height(info["video"]))) and n < min(size * WORTH, room):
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
        self.ctx.db.x("DELETE FROM offline WHERE updated < ? AND state IN ('ready','failed')", (time.time() - KEEP_S,))
        # listed before the question: a file that appears in between has a job we would not see
        there = list(self.root.iterdir())
        known = {f"{r['id']}.mp4" for r in self.ctx.db.q("SELECT id FROM offline WHERE state='ready' AND height>0")}
        for f in there:
            if f.name not in known:
                f.unlink(missing_ok=True)
        for lost in known - {f.name for f in there}:                                        # somebody emptied the cache
            self.ctx.db.x("DELETE FROM offline WHERE id=?", (lost.removesuffix(".mp4"),))

    def _fits(self, size: int) -> bool:
        used = sum(f.stat().st_size for f in self.root.iterdir())
        return used + size <= self.room and shutil.disk_usage(self.root).free > size + SPARE

    async def _one(self) -> bool:
        """Convert the oldest job there is room for. False when there is nothing to do right now."""
        db = self.ctx.db
        j = db.one("SELECT o.*, m.path, m.probe, m.gone FROM offline o JOIN media m ON m.id=o.media_id WHERE o.state='waiting' ORDER BY o.created, o.rowid LIMIT 1")
        if not j:
            return False
        info = loads(j["probe"], None)
        if not info or j["gone"]:
            self._end(j["id"], "failed", error="That file is not there any more.")
            return True
        if not await asyncio.to_thread(self._fits, transcode.file_size(info, j["height"], j["codec"] == "hevc")):
            return False                                    # until a phone has fetched something
        self.now, self.part = j["id"], 0.0
        db.x("UPDATE offline SET state='converting', updated=? WHERE id=?", (time.time(), j["id"]))
        part = self.root / f"{j['id']}.part"
        try:
            gpu = self.player.gpu
            for on in [gpu, Gpu()] if gpu.kind != "off" else [gpu]:
                why = await self._convert(j, info, on, part)
                if not why or not self._wanted(j["id"]):
                    break
                log.warning("converting media %d for a phone on %s: %s", j["media_id"], on.name, why)
            if not self._wanted(j["id"]):
                return True
            if why:
                self._end(j["id"], "failed", error="This file could not be converted.")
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

    def _give_way(self) -> bool:
        """People who watch come first: without a GPU always, with one when all its places are taken."""
        live = sum(1 for s in self.player.sessions.values() if s.plan.mode == "transcode")
        return live > 0 if self.player.gpu.kind == "off" else live >= self.ctx.cfg.playback.max_transcodes

    async def _convert(self, j: dict, info: dict, gpu: Gpu, part: Path) -> str:
        """'' when it worked, else why not."""
        try:
            async with self.ctx.opened(j["path"]) as fd:
                cmd = transcode.file_command(self.ctx.settings.ffmpeg, j["path"], info, j["height"], j["codec"] == "hevc", j["audio"], str(part), gpu, fd)
                nice = shutil.which("nice")
                self.proc = p = await asyncio.create_subprocess_exec(*([nice, "-n", "10"] if nice else []), *cmd, stdin=asyncio.subprocess.DEVNULL,
                                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, pass_fds=(fd,))
        except OSError as e:
            return str(e)
        errors, paused = bytearray(), False
        side = [asyncio.create_task(drain(p.stderr, errors)), asyncio.create_task(self._follow(p.stdout, info["duration"]))]
        try:
            while p.returncode is None:
                if not self._wanted(j["id"]):
                    return "cancelled"
                if self._give_way() != paused:
                    paused = not paused
                    p.send_signal(signal.SIGSTOP if paused else signal.SIGCONT)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(p.wait()), 1)
            await asyncio.gather(*side)
        finally:
            if p.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    p.kill()                                # also ends a stopped process
                await p.wait()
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
    audio: int | None = Field(default=None, ge=0, le=500)


def register(app: FastAPI, ctx: Ctx, off: Offline) -> None:
    db = ctx.db

    def media(mid: int) -> tuple[dict, dict]:
        m = db.one("SELECT * FROM media WHERE id=? AND gone=0", (mid,))
        info = loads(m["probe"], None) if m else None
        if not m or not info:
            raise HTTPException(404, "That file is not there any more.")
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
                "audios": [{k: a[k] for k in ("index", "lang", "title", "channels", "codec", "default")} for a in info["audio"]]}

    @app.get("/api/offline")
    async def mine(request: Request):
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
            pick = next((a for a in tracks if a["index"] == body.audio), None) or next((a for a in tracks if a["default"]), None) or (tracks[0] if tracks else None)
            audio = pick["index"] if pick else None
        # the phone may ask twice when it did not hear the answer
        same = db.one("SELECT * FROM offline WHERE user_id=? AND media_id=? AND height=? AND codec=? AND audio IS ? AND state<>'failed'",
                      (uid, m["id"], body.height, codec, audio))
        if same and (body.height or (same["size"], same["mtime"]) == (m["size"], m["mtime"])):
            return view(same)
        if db.one("SELECT COUNT(*) AS n FROM offline WHERE user_id=?", (uid,))["n"] >= PER_USER:
            raise HTTPException(429, "You have many downloads waiting. Fetch or remove some first.")
        jid, now = secrets.token_hex(16), time.time()
        db.insert("offline", id=jid, user_id=uid, media_id=m["id"], height=body.height, codec=codec, audio=audio, created=now, updated=now,
                  **({"state": "waiting"} if body.height else {"state": "ready", "size": m["size"], "mtime": m["mtime"]}))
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
            if (m["size"], m["mtime"]) != (j["size"], j["mtime"]):
                # half of the old file and half of the new one would play nowhere
                db.x("DELETE FROM offline WHERE id=?", (jid,))
                raise HTTPException(404, "The file was replaced by another one.")
            return await stream_file(ctx, m["path"], rng)
        return await stream_file(ctx, str(off.file(jid)), rng)

    @app.delete("/api/offline/{jid}")
    async def drop(jid: str, request: Request):
        j = find(jid, request)
        db.x("DELETE FROM offline WHERE id=?", (jid,))
        if j["height"] and j["state"] == "ready":
            off.file(jid).unlink(missing_ok=True)
        off.wake()
        return {"ok": True}
