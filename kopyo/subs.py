"""Subtitle tracks: files next to the video, downloaded ones, and text tracks inside the video. The player gets plain
cues as JSON (no markup), so a subtitle file can never put HTML into the page."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import html
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import languages
from .config import LANGS
from .ctx import Ctx
from .db import loads
from .files import Anchors, open_inside
from .names import SUBS
from .probe import ProbeError, lang, run, source

log = logging.getLogger("kopyo.subs")
MAX_FILE = 8 * 1024 * 1024
STAMP = re.compile(r"(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})\s*-->\s*(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})")
# single-byte fallbacks when a file is not UTF-8
CHARSET = {"tr": "cp1254", "ru": "cp1251", "uk": "cp1251", "bg": "cp1251", "sr": "cp1250", "pl": "cp1250", "cs": "cp1250", "sk": "cp1250",
           "hu": "cp1250", "hr": "cp1250", "sl": "cp1250", "ro": "cp1250", "el": "cp1253", "he": "cp1255", "ar": "cp1256", "fa": "cp1256",
           "th": "cp874", "ja": "cp932", "ko": "cp949", "zh": "gb18030", "vi": "cp1258"}

# several folders can hold one title
SAME_TITLE = "title_id IN (SELECT id FROM titles WHERE id=? OR imdb<>'' AND imdb=(SELECT imdb FROM titles WHERE id=?))"


def decode(b: bytes, language: str = "") -> str:
    for bom, enc in ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16")):
        if b.startswith(bom):
            return b.decode(enc, "replace")
    try:
        return b.decode()
    except UnicodeDecodeError:
        return b.decode(CHARSET.get(language, "cp1252"), "replace")


def plain(s: str) -> str:
    s = re.sub(r"\{\\[^{}]{0,300}\}", "", s[:4000])                      # {\an8} and other ASS overrides
    s = re.sub(r"</?[a-zA-Z][^<>]{0,200}>", "", s)
    return html.unescape(s).replace("\\N", "\n").replace("\\h", " ").replace("\x00", "").strip()


def cues(text: str) -> list[list]:
    """[[start, end, text], …] from SRT or WebVTT, tolerant of what is found in the wild."""
    out: list[list] = []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    i = 0
    while i < len(lines):
        m = STAMP.search(lines[i])
        i += 1
        if not m:
            continue
        g = [int(x or 0) for x in m.groups()]
        ms = [int(m.group(k).ljust(3, "0")) for k in (4, 8)]
        start, end = g[0] * 3600 + g[1] * 60 + g[2] + ms[0] / 1000, g[4] * 3600 + g[5] * 60 + g[6] + ms[1] / 1000
        body = []
        while i < len(lines) and lines[i].strip() and not STAMP.search(lines[i]):
            body.append(lines[i])
            i += 1
        t = plain("\n".join(body))
        if t and start < end < start + 600:
            out.append([round(start, 3), round(end, 3), t[:1000]])
        if len(out) >= 20_000:
            break
    return sorted(out, key=lambda c: c[0])


def sidecars(video: str, siblings: list[str]) -> list[dict]:
    """Subtitle files that belong to a video: '<video>.srt', '<video>.tr.srt', '<video>.en.forced.srt'…"""
    stem = os.path.basename(video).rsplit(".", 1)[0]
    out = []
    for f in siblings:
        base, dot, ext = f.rpartition(".")
        if not dot or ext.lower() not in ("srt", "vtt", "ass", "ssa") or not (base == stem or base.startswith(stem + ".")):
            continue
        tags = [t for t in base[len(stem):].split(".") if t]
        code = next((lang(t) or next((k for k, n in LANGS.items() if n.lower() == t.lower()), "") for t in tags
                     if lang(t) in LANGS or t.lower() in {n.lower() for n in LANGS.values()}), "")
        low = {t.lower() for t in tags}
        out.append({"path": os.path.join(os.path.dirname(video), f), "lang": code, "forced": "forced" in low, "hi": bool(low & {"sdh", "hi", "cc"} - {code})})
    return out


class Subs:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.cache = Path(ctx.settings.cache) / "subs"
        self.locks: dict[int, asyncio.Lock] = {}
        self.slots = asyncio.Semaphore(2)              # ffmpeg reading whole files
        self.waiting = 0
        self.wake = asyncio.Event()
        self.worker: asyncio.Task | None = None

    async def start(self) -> None:
        self.cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        for p in self.cache.glob("*.part.*"):
            p.unlink(missing_ok=True)                  # from a crash
        # Keep previously extracted tracks when upgrading to size-aware cache names.
        for path in self.cache.glob("*.vtt"):
            match = re.fullmatch(r"(\d+)-(\d+)-(\d+)\.vtt", path.name)
            if match:
                mid, stamp, index = match.groups()
                row = self.ctx.db.one("SELECT size FROM media WHERE id=? AND CAST(mtime AS INTEGER)=?", (mid, int(stamp)))
                if row:
                    dest = self.cache / f"{mid}-{stamp}-{row['size']}-{index}.vtt"
                    if not dest.exists():
                        path.rename(dest)
        await asyncio.to_thread(self.prune)
        self.worker = asyncio.create_task(self._prepare_tracks())

    async def stop(self) -> None:
        if self.worker:
            self.worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.worker

    def prepare(self, media_id: int) -> None:
        self.ctx.db.x("INSERT OR REPLACE INTO subtitle_extractions VALUES (?, ?)", (media_id, time.time()))
        self.wake.set()

    async def _prepare_tracks(self) -> None:
        db = self.ctx.db
        while True:
            self.wake.clear()
            job = db.one("SELECT * FROM subtitle_extractions ORDER BY queued LIMIT 1")
            if not job:
                await self.wake.wait()
                continue
            mid = job["media_id"]
            m = db.one("SELECT * FROM media WHERE id=? AND gone=0", (mid,))
            try:
                if m:
                    await self._embedded(m)
            except Exception:
                # Playback can still retry on demand. Cancellation leaves the job for the next start.
                log.exception("preparing embedded subtitles for media %d", mid)
            # A replacement can arrive while ffmpeg is reading the previous file.
            db.x("DELETE FROM subtitle_extractions WHERE media_id=? AND queued=?", (mid, job["queued"]))

    def prune(self, cap: int = 300 * 1024 ** 2) -> None:
        """Extracted tracks can always be made again: keep the newest."""
        total = 0
        for _t, size, f in sorted(((f.stat().st_mtime, f.stat().st_size, f) for f in self.cache.glob("*.vtt") if not f.name.endswith(".part.vtt")), reverse=True):
            total += size
            if total > cap:
                f.unlink(missing_ok=True)

    async def _ffmpeg(self, *args: str, timeout: float, limit: int = MAX_FILE, fd: int | None = None) -> bytes:
        if self.waiting >= 12:
            raise HTTPException(503, "Many subtitles are being prepared right now. Try again in a minute.")
        self.waiting += 1
        try:
            async with self.slots:
                return await run(self.ctx.settings.ffmpeg, "-v", "error", "-nostdin", *args, timeout=timeout, limit=limit, fd=fd)
        finally:
            self.waiting -= 1

    async def sync_sidecars(self) -> None:
        """Bring the subtitles table in line with the files next to the videos."""
        by_dir: dict[str, list[dict]] = {}
        for m in self.ctx.db.q("SELECT id, path FROM media WHERE gone=0"):
            by_dir.setdefault(os.path.dirname(m["path"]), []).append(m)
        for d, media in by_dir.items():
            since = time.time()
            try:
                names = await self.ctx.fs(plain_files, d, wait=60)
            except OSError:
                continue
            await asyncio.to_thread(self._sync, d, media, names, since)

    def _sync(self, d: str, media: list[dict], names: list[str], since: float) -> None:
        db = self.ctx.db
        near: dict[str, list[str]] = {os.path.basename(m["path"]).rsplit(".", 1)[0]: [] for m in media}     # a folder can hold thousands
        for n in names:
            if n.isprintable() and os.path.splitext(n)[1].lower() in SUBS:
                parts = n.split(".")
                for k in range(1, len(parts)):
                    if (stem := ".".join(parts[:k])) in near:
                        near[stem].append(n)
        for i in range(0, len(media), 200):
            some = media[i:i + 200]
            with db.tx():
                have: dict[int, dict[str, dict]] = {m["id"]: {} for m in some}
                for r in db.q(f"SELECT * FROM subtitles WHERE media_id IN ({','.join('?' * len(some))})", tuple(have)):
                    have[r["media_id"]][r["path"]] = r
                for m in some:
                    mine = have[m["id"]]
                    found = {s["path"]: s for s in sidecars(m["path"], near[os.path.basename(m["path"]).rsplit(".", 1)[0]])}
                    for path, s in found.items():
                        if path not in mine:                # the file may have left the library since the list was made
                            db.x("INSERT OR IGNORE INTO subtitles (media_id, lang, path, source, hi, forced, added) SELECT id,?,?,'file',?,?,? FROM media WHERE id=?",
                                 (s["lang"], path, int(s["hi"]), int(s["forced"]), time.time(), m["id"]))
                    for path, r in mine.items():
                        if os.path.dirname(path) == d and path not in found and r["added"] < since:
                            db.x("DELETE FROM subtitles WHERE id=?", (r["id"],))

    def tracks(self, media_id: int) -> list[dict]:
        m = self.ctx.db.one("SELECT probe FROM media WHERE id=?", (media_id,))
        info = loads(m["probe"], {}) if m else {}
        out = [{"ref": f"s{r['id']}", "lang": r["lang"], "forced": bool(r["forced"]), "hi": bool(r["hi"]), "title": "", "source": r["source"]}
               for r in self.ctx.db.q("SELECT * FROM subtitles WHERE media_id=? ORDER BY hi, id", (media_id,))]
        out += [{"ref": f"e{s['index']}", "lang": s["lang"], "forced": s["forced"], "hi": s["hi"], "title": s["title"], "source": "video"}
                for s in info.get("subs", []) if s["text"]]
        return out

    async def read(self, media_id: int, ref: str) -> list[list]:
        db = self.ctx.db
        m = db.one("SELECT * FROM media WHERE id=? AND gone=0", (media_id,))
        if not m:
            raise HTTPException(404)
        if ref.startswith("s"):
            r = db.one("SELECT * FROM subtitles WHERE id=? AND media_id=?", (int(ref[1:]), media_id))
            if not r:
                raise HTTPException(404)
            path, language = r["path"], r["lang"]
            if path.lower().endswith((".ass", ".ssa")):
                b = await self.ctx.fs(read_small, path, self.ctx.anchors, wait=30)
                copy = self.cache / f"{secrets.token_hex(8)}.part.ass"      # ffmpeg gets what was checked, not whatever is there by then
                try:
                    await asyncio.to_thread(copy.write_bytes, b)
                    raw = await self._ffmpeg("-protocol_whitelist", "file", "-f", "ass", "-i", f"file:{copy}", "-f", "webvtt", "-", timeout=30)
                finally:
                    copy.unlink(missing_ok=True)
            else:
                raw = await self.ctx.fs(read_small, path, self.ctx.anchors, wait=30)
            return await asyncio.to_thread(lambda: cues(decode(raw, language)))
        out = await self._embedded(m, int(ref[1:]))
        return await asyncio.to_thread(lambda: cues(read_small(str(out), [(str(self.cache), [str(self.cache)])]).decode(errors="replace")))

    async def _embedded(self, m: dict, index: int | None = None) -> Path:
        media_id = m["id"]
        info = loads(m["probe"], {})
        text = [s["index"] for s in info.get("subs", []) if s["text"]]
        if not text or (index is not None and index not in text):
            raise HTTPException(404)
        paths = {i: self.cache / f"{media_id}-{int(m['mtime'])}-{m['size']}-{i}.vtt" for i in text}
        out = paths[index if index is not None else text[0]]
        async with self.locks.setdefault(media_id, asyncio.Lock()):
            if not out.exists() or (index is None and not all(p.exists() for p in paths.values())):
                # reading a text track means reading the whole file once, so take all of them in that one pass
                tmp = {i: self.cache / f"{media_id}-{i}.part.vtt" for i in text}
                args = [x for i in text for x in ("-map", f"0:{i}", "-fs", str(MAX_FILE), "-f", "webvtt", str(tmp[i]))]
                try:
                    async with self.ctx.opened(m["path"]) as fd:
                        await self._ffmpeg("-y", *source(m["path"], fd), *args, timeout=900, fd=fd)
                    if not self.ctx.db.one("SELECT id FROM media WHERE id=? AND gone=0 AND mtime=? AND size=?",
                                           (media_id, m["mtime"], m["size"])):
                        raise HTTPException(404)
                    for i, p in tmp.items():
                        p.replace(paths[i])
                finally:
                    for p in tmp.values():
                        p.unlink(missing_ok=True)
                await asyncio.to_thread(self.prune)
        return out

    # -- delays: each person's own, per language ------------------------------------------------------
    def delays(self, uid: int, m: dict) -> dict[str, dict]:
        """What counts for this file: the episode's own delay, else the season's, else the show's."""
        out: dict[str, dict] = {}
        for r in self.ctx.db.q(f"SELECT season, episode, lang, seconds FROM subtitle_delays WHERE user_id=? AND {SAME_TITLE} "
                               "AND (season=-1 OR season=? AND episode IN (-1, ?)) ORDER BY season<>-1, episode<>-1",
                               (uid, m["title_id"], m["title_id"], m["season"], m["episode"])):
            out[r["lang"]] = {"seconds": r["seconds"], "scope": "show" if r["season"] == -1 else "season" if r["episode"] == -1 else "episode"}
        return out

    def set_delay(self, uid: int, m: dict, code: str, seconds: float, scope: str) -> None:
        """For a season or a show it counts for every episode, also those that had one of their own."""
        season, episode = -1 if scope == "show" else m["season"], m["episode"] if scope == "episode" else -1
        covered, args = {"episode": (" AND season=? AND episode=?", (season, episode)), "season": (" AND season=?", (season,)), "show": ("", ())}[scope]
        with self.ctx.db.tx() as db:
            db.x(f"DELETE FROM subtitle_delays WHERE user_id=? AND lang=? AND {SAME_TITLE}{covered}", (uid, code, m["title_id"], m["title_id"], *args))
            db.insert("subtitle_delays", user_id=uid, title_id=m["title_id"], season=season, episode=episode, lang=code, seconds=seconds)

    def forget_delay(self, media_id: int, code: str | None = None) -> None:
        """Another subtitle or another video took the old one's place: what was set for just that episode does not fit any more."""
        m = self.ctx.db.one("SELECT title_id, season, episode FROM media WHERE id=?", (media_id,))
        if m:
            self.ctx.db.x(f"DELETE FROM subtitle_delays WHERE {SAME_TITLE} AND season=? AND episode=?" + (" AND lang=?" if code is not None else ""),
                          (m["title_id"], m["title_id"], m["season"], m["episode"], *([code] if code is not None else [])))


class Delay(BaseModel):
    lang: str = Field(max_length=16)
    seconds: float = Field(ge=-600, le=600, allow_inf_nan=False)
    scope: Literal["episode", "season", "show"] = "episode"


def plain_files(folder: str) -> list[str]:
    with os.scandir(folder) as it:
        return [e.name for e in it if e.is_file(follow_symlinks=False)]


def read_small(path: str, anchors: Anchors) -> bytes:
    """A regular file in its place only: a link could lead anywhere, and a pipe would never end."""
    with open(open_inside(path, anchors), "rb") as f:
        b = f.read(MAX_FILE + 1)
    if len(b) > MAX_FILE:
        raise ProbeError("the subtitle file is too large")
    return b


def register(app: FastAPI, ctx: Ctx, subs: Subs) -> None:
    @app.get("/api/media/{media_id}")
    async def media_extras(media_id: int, request: Request):
        """Everything the player shows around the video."""
        db = ctx.db
        m = db.one("SELECT m.*, t.title, t.imdb, t.kind FROM media m JOIN titles t ON t.id=m.title_id WHERE m.id=? AND m.gone=0", (media_id,))
        if not m:
            raise HTTPException(404, "That file is gone.")
        nxt = db.one("SELECT id, season, episode FROM media WHERE gone=0 AND title_id=? AND (season, episode) > (?, ?) ORDER BY season, episode, size DESC LIMIT 1",
                     (m["title_id"], m["season"], max(m["episode"], m["episode_end"]))) if m["kind"] == "show" else None
        dubs_svc = getattr(app.state, "dubs", None)
        dubs_ok = bool(dubs_svc and dubs_svc.can_request(request.state.user)[0])
        out = {"media_id": media_id, "now": time.time(), "key": m["imdb"] or f"l{m['title_id']}", "title": m["title"], "kind": m["kind"], "season": m["season"],
                "episode": m["episode"], "duration": m["duration"], "subtitles": languages.subtitles(ctx.cfg, subs.tracks(media_id)), "delays": subs.delays(request.state.user["id"], m),
                "markers": {r["kind"]: [r["start"], r["end"]] for r in db.q("SELECT * FROM markers WHERE media_id=?", (media_id,))},
                "next": {"media_id": nxt["id"], "season": nxt["season"], "episode": nxt["episode"]} if nxt else None,
                "skip_mode": ctx.cfg.playback.skip_mode, "languages": ctx.cfg.subtitles.languages, "names": languages.shown(ctx.cfg),
                "dubs_enabled": dubs_ok,
                "dubs_active": dubs_svc.active_jobs(media_id, m["title_id"]) if dubs_svc else []}

        app.state.meta.native.apply(out)
        return out

    @app.put("/api/media/{media_id}/delay")
    async def delay(media_id: int, body: Delay, request: Request):
        """Show subtitles of one language later (or earlier, below zero), for this episode, its season or the whole show."""
        m = ctx.db.one("SELECT m.title_id, m.season, m.episode, t.kind FROM media m JOIN titles t ON t.id=m.title_id WHERE m.id=? AND m.gone=0", (media_id,))
        if not m:
            raise HTTPException(404, "That file is gone.")
        subs.set_delay(request.state.user["id"], m, body.lang, round(body.seconds, 2), body.scope if m["kind"] == "show" else "episode")
        return {"delays": subs.delays(request.state.user["id"], m)}

    @app.get("/api/media/{media_id}/subtitles/{ref}")
    async def subtitle(media_id: int, ref: str):
        if not re.match(r"^[se]\d{1,9}$", ref):
            raise HTTPException(404)
        try:
            return {"cues": await subs.read(media_id, ref)}
        except (ProbeError, OSError) as e:
            log.warning("subtitle %s of media %d: %s", ref, media_id, e)
            raise HTTPException(502, "These subtitles can't be read.") from e
