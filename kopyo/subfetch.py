"""Fetching subtitles: the languages the admin chose for everything in the library, and whole shows on request.

For every video the best candidate is picked by release (a BluRay file gets a BluRay subtitle), checked (long enough,
not a trailer's, not longer than the film) and, when the video carries a subtitle track of its own in any language,
its timing is compared with that track and corrected: shifted, or stretched for another frame rate."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from collections.abc import Collection

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator

from . import files
from .config import LANGS
from .ctx import Ctx
from .db import loads
from .library import KEY, Library
from .net import BadAnswer, RemoteError, client, fetch
from .probe import ProbeError, lang, source
from .subs import Subs, cues, decode

log = logging.getLogger("kopyo.subfetch")
API, API_HOSTS = "https://opensubtitles-v3.strem.io", {"opensubtitles-v3.strem.io"}
FILE_HOSTS = {f"subs{n}.strem.io" for n in range(1, 10)} | {"subs.strem.io"}
DAY = 86400.0
SOURCES = {"bluray": r"blu-?ray|b[dr]rip|bdremux|remux|bd(?:25|50)", "web": r"web(?:-?dl|-?rip)?|nf|amzn|dsnp|hmax|atvp|hulu|pcok|itunes",
           "hdtv": r"hdtv|pdtv|dsr|tvrip", "dvd": r"dvd(?:rip|scr)?|screener", "cam": r"cam|hdcam|ts|telesync"}
BAD = re.compile(r"\b(trailer|fragman|sample|teaser|forced|foreign[ ._-]?parts?|commentary)\b", re.IGNORECASE)
HI = re.compile(r"\b(sdh|hi|cc|hearing[ ._-]?impaired)\b", re.IGNORECASE)
SURE = 0.5                 # agreement above this is no coincidence (wrong pairs reach about 0.4)
RATIOS = (1.0, 25 / 23.976, 23.976 / 25, 24 / 23.976, 23.976 / 24, 25 / 24, 24 / 25)


def source_of(name: str) -> str:
    return next((k for k, p in SOURCES.items() if re.search(rf"(?<![a-z0-9])(?:{p})(?![a-z0-9])", name, re.IGNORECASE)), "")


def group_of(name: str) -> str:
    m = re.search(r"-([A-Za-z0-9]{2,20})(?:\[[^\]]*\])?(?:\.\w{2,4})?$", name)
    return m.group(1).lower() if m else ""


def other_episode(name: str, season: int, first: int, last: int) -> bool:
    """Does the name say it is for another episode?"""
    m = re.search(r"(?<![a-z0-9])(?:s(\d{1,4})[ ._-]?e(\d{1,4})(?:-?e?(\d{1,4}))?|(\d{1,2})x(\d{2,3}))(?![a-z0-9])", name, re.IGNORECASE)
    if not m:
        return False
    s, a = int(m[1] or m[4]), int(m[2] or m[5])
    b = int(m[3] or a)
    return s != season or max(a, b) < first or a > last


def score(c: dict, video: str, fps: float, want_hi: bool, unit: tuple[int, int, int] | None = None, year: int | None = None) -> float:
    """How well a candidate fits this file; below 0 = never. unit: (season, first episode, last episode)."""
    name = f"{c['file']} {c['release']}"
    if BAD.search(name) and not BAD.search(video):
        return -1
    if unit and any(other_episode(n, *unit) for n in (c["file"], c["release"])):
        return -1
    s = 50.0
    if year and not unit:
        years = [int(y) for y in re.findall(r"(?<!\d)(19\d\d|20\d\d)(?![\dp])", name)]
        if years and all(abs(y - year) > 1 for y in years):
            s -= 40                         # probably another film
    ours, theirs = source_of(video), source_of(name)
    if ours and theirs:
        s += 40 if ours == theirs else -25
    if group_of(video) and group_of(video) in (group_of(c["file"]), group_of(c["release"]), c["group"].lower()):
        s += 30
    for tok in ("2160p", "1080p", "720p", "extended", "unrated", "directors", "theatrical", "nf", "amzn"):
        if re.search(rf"(?<![a-z0-9]){tok}", video, re.IGNORECASE) and re.search(rf"(?<![a-z0-9]){tok}", name, re.IGNORECASE):
            s += 4
    if fps and c["fps"]:
        s += 10 if abs(fps - c["fps"]) < 0.1 else -15 if abs(fps - c["fps"]) > 0.6 else 0
    if bool(HI.search(name)) != want_hi:
        s -= 12
    return max(0.0, s)


def fits(cs: list[list], duration: float, episodes: int = 1) -> bool:
    """Is this a subtitle for the whole video (and not for a trailer, half of it, or two of them)? A file with several
    episodes needs talk in the part of each."""
    if duration < 120:
        return bool(cs)
    if len(cs) < duration / 60 * 1.5:
        return False
    late = sum(1 for c in cs if c[0] > duration + 20)
    part = duration / episodes
    if cs[0][0] > part * 0.35 or any(sum(1 for c in cs if n * part <= c[0] < (n + 1) * part) < part / 60 for n in range(episodes)):
        return False
    return cs[-1][1] >= duration - part * 0.35 and late <= max(3, len(cs) * 0.01)


def _agreement(marks: list[float], starts: list[float], shift: float) -> float:
    """The share of cues that find a partner of their own within a quarter of a second, 0 when that is only chance or
    only true for a part of the time."""
    hit, i = [], 0
    for m in marks:
        while i < len(starts) and starts[i] + shift < m - 0.25:
            i += 1
        if i < len(starts) and starts[i] + shift <= m + 0.25:
            hit.append(m)
            i += 1
    lo, hi = marks[0] - 5, marks[-1] + 5
    inside = [t + shift for t in starts if lo <= t + shift <= hi]
    share = len(hit) / max(15, min(len(marks), len(inside)))
    # where talk is dense, many cues match by accident
    chance = 1 - math.exp(-0.5 * max(len(inside), len(marks)) / (hi - lo))
    third = (hi - lo) / 3
    for n in range(3):
        part = lambda ts, a=lo + n * third: sum(1 for t in ts if a <= t < a + third)
        few = min(part(marks), part(inside))
        if few >= 6 and part(hit) < few * 0.35:
            return min(share, SURE - 0.1)
    return share if share > chance + 0.25 else min(share, SURE - 0.1)


def align(ref: list[list], cs: list[list]) -> tuple[float, float, float]:
    """(ratio, shift in seconds, agreement 0..1): how to move `cs` so that its cues start where the reference's do."""
    marks = [c[0] for c in ref][:600]
    if len(marks) < 15:
        return 1.0, 0.0, 0.0
    end = marks[-1]
    best = (1.0, 0.0, 0.0)
    for ratio in RATIOS:
        starts = [c[0] * ratio for c in cs if c[0] * ratio <= end + 90][:900]
        bins: dict[int, int] = {}
        for t in starts:
            for m in marks:
                d = m - t
                if -90 < d < 90:
                    k = round(d * 10)
                    bins[k] = bins.get(k, 0) + 1
        near = {k: sum(bins.get(k + i, 0) for i in (-2, -1, 0, 1, 2)) for k in bins}
        for k in sorted(near, key=lambda k: -near[k])[:12]:
            value = _agreement(marks, starts, k / 10)
            # prefer the plainer explanation when two are about as good
            if value > best[2] + (0.05 if ratio != 1.0 and best[0] == 1.0 else 0):
                best = (ratio, k / 10, value)
    return best


def to_srt(cs: list[list]) -> str:
    def t(s: float) -> str:
        ms = round(s * 1000)
        return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"
    return "".join(f"{i}\n{t(a)} --> {t(b)}\n{text}\n\n" for i, (a, b, text) in enumerate(cs, 1))


def mark_of(st: os.stat_result) -> str:
    """Tells our file from one that somebody put in its place. Taken from the file while we write it, never by its name."""
    return f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"


def ours(mark: str) -> files.Ours:
    return lambda st: bool(mark) and mark_of(st) == mark


def drop_ours(path: str, mark: str) -> None:
    with contextlib.suppress(OSError):
        files.remove(path, ours(mark))


def publish(path: str, text: bytes, replaces: str, late: threading.Event) -> str:
    """Put a complete file at `path`, never over one that is not ours. Returns its mark."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".kopyo-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text)
            f.flush()
            os.fchmod(fd, 0o664)
            st = os.fstat(fd)
        if late.is_set():
            raise OSError(5, "too late")
        old = files.take(path, ours(replaces)) if replaces else ""
        try:
            try:
                os.link(tmp, path)
            except FileExistsError:
                raise
            except OSError:                                 # a share without hard links
                st = files.write_new(path, lambda f: f.write(text))
        except BaseException:
            if old:
                files.put_back(old, path)
            raise
        if old:
            os.unlink(old)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    mark = mark_of(st)
    if late.is_set():
        drop_ours(path, mark)
    return mark


class Fetcher:
    def __init__(self, ctx: Ctx, lib: Library, subs: Subs):
        self.ctx, self.lib, self.subs = ctx, lib, subs
        self.http = client(ctx)
        self.dir = ctx.store.path.parent / "subtitles"
        self.now, self.trouble = "", ""
        self._last: tuple[str, float, list[dict]] = ("", 0.0, [])
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self.http.aclose()

    def wake(self) -> None:
        self._wake.set()

    def media_changed(self, ids: list[int]) -> None:
        """Another file took the old one's place: subtitles fetched for the old one may not fit."""
        for i in ids:
            for r in self.ctx.db.q("SELECT * FROM subtitles WHERE media_id=? AND source='net'", (i,)):
                self._remove(r)
            self.subs.forget_delay(i)
            self.ctx.db.x("DELETE FROM subtitle_jobs WHERE media_id=?", (i,))
        self.wake()

    def _drop(self, path: str, mark: str) -> None:
        anchors = self.ctx.anchors

        def go() -> None:
            with contextlib.suppress(OSError), files.held(path, anchors) as p:
                drop_ours(p, mark)
        self.ctx.fs_pool.submit(go)                         # it may be next to the video, on a share that may not answer

    def _remove(self, r: dict) -> None:
        self.ctx.db.x("DELETE FROM subtitles WHERE id=?", (r["id"],))
        self._drop(r["path"], r["mark"])

    async def _loop(self) -> None:
        while True:
            self._wake.clear()
            wait = 3600.0
            try:
                await asyncio.to_thread(self.plan)
                while job := self._next():
                    if not await self._one(job):
                        wait = 600.0                # the service is away: try again in ten minutes
                        break
                    await asyncio.sleep(0.2)        # be a polite guest
                await asyncio.to_thread(self._tidy)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("subtitles")
            self.now = ""
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), wait)
            await asyncio.sleep(0.5)

    # -- what is wanted -----------------------------------------------------------------------------
    def have(self, media: list[dict]) -> dict[int, set[str]]:
        """Languages that can be shown for each file: files next to it, fetched ones, text tracks in the video."""
        out: dict[int, set[str]] = {}
        for m in media:
            out[m["id"]] = {s["lang"] for s in loads(m["probe"], {}).get("subs", []) if s["text"] and not s["forced"] and s["lang"]}
        for r in self._of(out, "SELECT media_id, lang FROM subtitles WHERE forced=0"):
            out[r["media_id"]].add(r["lang"])
        return out

    def _of(self, ids: Collection[int], sql: str) -> list[dict]:
        """The rows of `sql` (which ends in a WHERE) that belong to these media files."""
        if len(ids) > 500:
            return [r for r in self.ctx.db.q(sql) if r["media_id"] in ids]
        return self.ctx.db.q(f"{sql} AND media_id IN ({','.join('?' * len(ids))})", tuple(ids))

    def plan(self) -> None:
        """A job for every file that misses one of the chosen languages."""
        c = self.ctx.cfg.subtitles
        if not (c.auto and c.languages):
            return
        media = self.ctx.db.q("SELECT m.id, m.probe FROM media m JOIN titles t ON t.id=m.title_id WHERE m.gone=0 AND t.imdb<>''")
        have = self.have(media)
        known = {(j["media_id"], j["lang"]) for j in self.ctx.db.q("SELECT media_id, lang FROM subtitle_jobs WHERE state<>'done'")}
        missing = [(m["id"], code) for m in media for code in c.languages if code not in have[m["id"]] and (m["id"], code) not in known]
        for i in range(0, len(missing), 500):
            with self.ctx.db.tx():
                for media_id, code in missing[i:i + 500]:
                    self.want(media_id, code, 0)

    def want(self, media_id: int, code: str, asked: int) -> None:
        """asked: 0 the settings want it, 1 somebody does, 2 somebody is watching this and waits."""
        self.ctx.db.x("INSERT INTO subtitle_jobs (media_id, lang, state, wanted) SELECT id,?,'todo',? FROM media WHERE id=? "
                      "ON CONFLICT (media_id, lang) DO UPDATE SET state='todo', next_try=0, error='', wanted=MAX(wanted, excluded.wanted)",
                      (code, asked, media_id))

    def _next(self) -> dict | None:
        c = self.ctx.cfg.subtitles
        auto = c.languages if c.auto else []
        return self.ctx.db.one(
            "SELECT j.*, m.path, m.season, m.episode, m.episode_end, m.duration, m.probe, m.mtime, t.imdb, t.kind, t.title, t.year FROM subtitle_jobs j "
            "JOIN media m ON m.id=j.media_id JOIN titles t ON t.id=m.title_id WHERE j.state IN ('todo','none') AND j.next_try<=? AND m.gone=0 "
            f"AND t.imdb<>'' AND (j.wanted>0 OR j.lang IN ({','.join('?' * len(auto))})) "
            "ORDER BY j.wanted DESC, j.tries, m.added DESC, m.season, m.episode LIMIT 1", (time.time(), *auto))

    # -- one subtitle ---------------------------------------------------------------------------------
    async def candidates(self, j: dict) -> list[dict]:
        what = f"movie/{j['imdb']}" if j["kind"] == "movie" else f"series/{j['imdb']}:{j['season']}:{j['episode']}"
        if self._last[0] == what and time.time() - self._last[1] < 300:
            return self._last[2]                    # the next language of the same video
        code, _h, body = await fetch(self.http, f"{API}/subtitles/{what}.json", API_HOSTS, 5_000_000)
        if code == 404:
            return []
        try:
            data = json.loads(body) if code == 200 else None
            items = data["subtitles"]
            out = []
            for x in items if isinstance(items, list) else []:
                if isinstance(x, dict) and isinstance(x.get("url"), str) and lang(str(x.get("lang") or "")) in LANGS:
                    fps = x.get("fpsMilli")
                    out.append({"id": str(x.get("id") or "")[:40], "url": x["url"], "lang": lang(str(x["lang"])), "file": str(x.get("subtitleFileName") or "")[:300],
                                "release": str(x.get("movieReleaseName") or "")[:300], "group": str(x.get("releaseGroup") or "")[:60],
                                "fps": fps / 1000 if isinstance(fps, int) and 0 < fps < 200_000 else 0})
            self._last = (what, time.time(), out)
            return out
        except (ValueError, KeyError, TypeError) as e:
            raise BadAnswer("the subtitle service sent something unreadable") from e

    async def _reference(self, j: dict) -> list[list]:
        """The first 15 minutes of a text track in the video itself: it knows the right timing."""
        tracks = [s for s in loads(j["probe"], {}).get("subs", []) if s["text"] and not s["forced"]]
        if not tracks:
            return []
        try:
            async with self.ctx.opened(j["path"]) as fd:
                raw = await self.subs._ffmpeg("-t", "900", *source(j["path"], fd), "-map", f"0:{tracks[0]['index']}", "-f", "webvtt", "-", timeout=300, fd=fd)
            return await asyncio.to_thread(lambda: cues(raw.decode(errors="replace")))
        except (ProbeError, OSError, HTTPException) as e:
            log.info("no reference timing for media %d: %s", j["media_id"], e)
            return []

    async def _one(self, j: dict) -> bool:
        """Work on one job. False when the service can't be reached."""
        db = self.ctx.db
        self.now = f"{j['title']}" + (f" S{j['season']:02}E{j['episode']:02}" if j["kind"] == "show" else "") + f", {LANGS[j['lang']]}"
        row = db.one("SELECT id, probe FROM media WHERE id=?", (j["media_id"],))
        if row and not j["replaces"] and j["lang"] in self.have([row])[row["id"]]:
            self._mark(j, "done")
            return True
        try:
            best = await self._best(j)
            self.trouble = ""
        except BadAnswer as e:                              # only this video's answer is broken: come back to it later
            log.info("subtitles for media %d: %s", j["media_id"], e)
            self._later(j, 6 * 3600, str(e))
            return True
        except RemoteError as e:
            self.trouble = str(e)
            log.info("subtitles: %s", e)
            self._later(j, 600, str(e))
            return False
        if not best:
            self._mark(j, "none", "nothing that fits this version")
            return True
        old = db.one("SELECT * FROM subtitles WHERE id=? AND media_id=?", (j["replaces"], j["media_id"])) if j["replaces"] else None
        path, mark = await self._write(j, best[1], old)
        # the file can be replaced, removed or turn out to be another title while we worked
        fresh = db.one("SELECT m.mtime, m.season, m.episode, t.imdb FROM media m JOIN titles t ON t.id=m.title_id WHERE m.id=? AND m.gone=0", (j["media_id"],))
        if not path or not fresh or any(fresh[k] != j[k] for k in fresh):
            if path:
                self._drop(path, mark)
            else:
                self._mark(j, "none", "it could not be saved")
            return True
        hi = int(bool(HI.search(best[2]["file"] + " " + best[2]["release"])))
        if old and old["path"] != path:
            self._remove(old)
        if old:
            self.subs.forget_delay(j["media_id"], j["lang"])
        with db.tx():
            db.x("DELETE FROM subtitles WHERE path=?", (path,))
            db.x("INSERT INTO subtitles (media_id, lang, path, source, release, hi, forced, added, mark) VALUES (?,?,?,'net',?,?,0,?,?)",
                 (j["media_id"], j["lang"], path, best[2]["id"], hi, time.time(), mark))
        self._mark(j, "done")
        return True

    async def _best(self, j: dict) -> tuple[float, list, dict] | None:
        """(how sure, cues, candidate). One broken candidate does not matter; RemoteError when none could be fetched."""
        video, skip = os.path.basename(j["path"]), loads(j["skip"], [])
        fps = (loads(j["probe"], {}).get("video") or {}).get("fps", 0)
        last = max(j["episode"], j["episode_end"])
        unit = (j["season"], j["episode"], last) if j["kind"] == "show" else None
        ranked = sorted(((score(c, video, fps, self.ctx.cfg.subtitles.hearing_impaired, unit, j["year"]), i, c) for i, c in enumerate(await self.candidates(j))
                         if c["lang"] == j["lang"] and c["id"] not in skip), key=lambda x: (-x[0], x[1]))
        best: tuple[float, list, dict] | None = None
        ref: list[list] | None = None
        away: RemoteError | None = None
        got = 0
        for s, _i, c in [x for x in ranked if x[0] >= 0][:5]:
            try:
                code, _h, body = await fetch(self.http, c["url"], FILE_HOSTS, 3_000_000)
            except BadAnswer as e:
                log.info("a subtitle for media %d: %s", j["media_id"], e)
                continue
            except RemoteError as e:
                away = e
                continue
            if code != 200:
                continue
            got += 1
            cs = await asyncio.to_thread(lambda b=body: cues(decode(b, j["lang"])))
            if not cs:
                continue
            if ref is None:
                ref = await self._reference(j)
            ratio, shift, agree = await asyncio.to_thread(align, ref, cs) if ref else (1.0, 0.0, 0.0)
            if agree >= SURE and (ratio != 1.0 or abs(shift) > 0.25):
                cs = [[max(0.0, a * ratio + shift), max(0.1, b * ratio + shift), t] for a, b, t in cs if b * ratio + shift > 0]
            if not fits(cs, j["duration"], last - j["episode"] + 1):
                continue
            if not ref:
                return s, cs, c
            if agree < SURE:                    # no telling: keep the best release, as it is
                best = best or (0.0, cs, c)
                continue
            if best is None or agree > best[0]:
                best = (agree, cs, c)
            if agree >= 0.7:
                break
        if not best and not got and away:
            raise away
        return best

    def _later(self, j: dict, wait: float, error: str) -> None:
        self.ctx.db.x("UPDATE subtitle_jobs SET error=?, tries=tries+1, next_try=? WHERE media_id=? AND lang=?", (error[:200], time.time() + wait, j["media_id"], j["lang"]))

    def _mark(self, j: dict, state: str, error: str = "") -> None:
        tries = j["tries"] + 1
        wait = min(30, 2 ** tries) * DAY if state == "none" else 0
        self.ctx.db.x("UPDATE subtitle_jobs SET state=?, error=?, tries=?, next_try=?, wanted=0, replaces=0 WHERE media_id=? AND lang=?",
                      (state, error, tries, time.time() + wait, j["media_id"], j["lang"]))

    async def _write(self, j: dict, cs: list[list], old: dict | None) -> tuple[str, str]:
        """(path, mark) of the new file; ("", "") when it can't be saved."""
        text = await asyncio.to_thread(lambda: to_srt(cs).encode())
        if self.ctx.cfg.subtitles.beside_media:
            beside, late = f"{os.path.splitext(j['path'])[0]}.{j['lang']}.srt", threading.Event()
            try:
                anchors = self.ctx.anchors

                def go() -> str:
                    with files.held(beside, anchors) as p:
                        return publish(p, text, old["mark"] if old and old["path"] == beside else "", late)
                return beside, await self.ctx.fs(go, wait=60)
            except OSError as e:
                late.set()                                  # the thread may still be at it: it takes its file away again
                log.info("saving next to the video failed (%s); keeping it in Kopyo", e.__class__.__name__)
        p = self.dir / str(j["media_id"]) / f"{j['lang']}.srt"

        def save() -> str:
            p.parent.mkdir(mode=0o700, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_bytes(text)
            mark = mark_of(tmp.stat())
            tmp.replace(p)
            return mark
        try:
            return str(p), await asyncio.to_thread(save)
        except OSError:
            log.exception("saving a subtitle")
            return "", ""

    def _tidy(self) -> None:
        keep = {r["path"] for r in self.ctx.db.q("SELECT path FROM subtitles WHERE source='net'")}
        for p in self.dir.glob("*/*"):
            if str(p) not in keep and time.time() - p.stat().st_mtime > 3600:
                p.unlink(missing_ok=True)
        for d in self.dir.iterdir():
            with contextlib.suppress(OSError):
                d.rmdir()                                    # only empty ones

    # -- how far it is ----------------------------------------------------------------------------------
    def progress(self, media: list[dict], codes: list[str]) -> list[dict]:
        have = self.have(media)
        jobs: dict[str, dict[int, dict]] = {}
        for x in self._of(have, "SELECT media_id, lang, state, wanted FROM subtitle_jobs WHERE 1"):
            jobs.setdefault(x["lang"], {})[x["media_id"]] = x
        out, auto = [], self.ctx.cfg.subtitles
        for code in codes:
            missing = [i for i in have if code not in have[i]]
            mine = jobs.get(code, {})
            working = sum(1 for i in missing if i in mine and mine[i]["state"] == "todo" and (mine[i]["wanted"] or (auto.auto and code in auto.languages)))
            out.append({"lang": code, "total": len(have), "have": len(have) - len(missing), "working": working,
                        "none": sum(1 for i in missing if i in mine and mine[i]["state"] == "none")})
        return out


class Want(BaseModel):
    languages: list[str] = Field(min_length=1, max_length=10)
    season: int | None = Field(default=None, ge=0, le=3000)
    episode: int | None = Field(default=None, ge=0, le=10_000)
    first: int = 0                      # the file somebody is watching: before all others

    @field_validator("languages")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        if any(x not in LANGS for x in v):
            raise ValueError("unknown language")
        return list(dict.fromkeys(v))


def register(app: FastAPI, ctx: Ctx, f: Fetcher) -> None:
    db = ctx.db

    def media_for(key: str) -> list[dict]:
        if not KEY.match(key):
            raise HTTPException(404, "No such title.")
        ids = [t["id"] for t in f.lib.titles_of(key)]
        rows = db.q(f"SELECT id, season, episode, episode_end, probe FROM media WHERE gone=0 AND title_id IN ({','.join('?' * len(ids))})", tuple(ids)) if ids else []
        if not rows:
            raise HTTPException(404, "It is not in the library.")
        return rows

    def status(media: list[dict]) -> dict:
        have = f.have(media)
        asked = {r["lang"] for r in f._of(have, "SELECT media_id, lang FROM subtitle_jobs WHERE wanted>0")}
        codes = list(dict.fromkeys(ctx.cfg.subtitles.languages + sorted((set().union(*have.values()) | asked) & set(LANGS))))
        return {"languages": f.progress(media, codes), "names": LANGS, "trouble": f.trouble}

    @app.get("/api/titles/{key}/subtitles")
    async def title_status(key: str):
        return await asyncio.to_thread(lambda: status(media_for(key)))

    @app.post("/api/titles/{key}/subtitles")
    async def fetch_for(key: str, body: Want):
        """Whole show, one season, or one episode; films too."""
        def ask() -> dict:
            every, n = media_for(key), 0
            if not key.startswith("tt"):
                raise HTTPException(409, "Kopyo does not know which title this is yet. An admin can match it.")
            media = [m for m in every if (body.season is None or m["season"] == body.season) and
                     (body.episode is None or m["episode"] <= body.episode <= max(m["episode"], m["episode_end"]))]
            have = f.have(media)
            with db.tx():
                for m in media:
                    for code in body.languages:
                        if code not in have[m["id"]]:
                            f.want(m["id"], code, 2 if m["id"] == body.first else 1)
                            n += 1
            return {"queued": n} | status(every)
        out = await asyncio.to_thread(ask)
        f.wake()
        return out

    @app.post("/api/media/{media_id}/subtitles/{ref}/another")
    async def another(media_id: int, ref: str):
        """This one is wrong or out of time: take the next best instead."""
        r = db.one("SELECT * FROM subtitles WHERE id=? AND media_id=? AND source='net'", (int(ref[1:]), media_id)) if re.match(r"^s\d{1,9}$", ref) else None
        if not r:
            raise HTTPException(409, "Only subtitles that Kopyo fetched can be replaced.")
        j = db.one("SELECT skip FROM subtitle_jobs WHERE media_id=? AND lang=?", (media_id, r["lang"]))
        skip = [*loads(j["skip"], []), r["release"]][-50:] if j else [r["release"]]
        f.want(media_id, r["lang"], 2)                      # the old one stays until there is something better
        db.x("UPDATE subtitle_jobs SET skip=?, replaces=? WHERE media_id=? AND lang=?", (json.dumps(skip), r["id"], media_id, r["lang"]))
        f.wake()
        return {"ok": True}

    def everything() -> dict:
        media = db.q("SELECT m.id, m.probe FROM media m JOIN titles t ON t.id=m.title_id WHERE m.gone=0 AND t.imdb<>''")
        return {"languages": f.progress(media, ctx.cfg.subtitles.languages), "now": f.now, "trouble": f.trouble}

    @app.get("/api/admin/subtitles")
    async def overall():
        return await asyncio.to_thread(everything)              # a large library means reading thousands of file reports

    @app.post("/api/admin/subtitles/fill")
    async def fill():
        """Look again for everything that is still missing, now."""
        db.x("UPDATE subtitle_jobs SET state='todo', next_try=0 WHERE state IN ('none','todo')")
        f.wake()
        return await overall()

