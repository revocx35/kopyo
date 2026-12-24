"""Where intros and credits are. Chapter names say so in some files; for the rest, the sound of episodes of one
season is compared: the theme song is the longest stretch two episodes share near their start (chromaprint
fingerprints, one 32-bit number per ~0.124 s), the credits music the one they share near their end."""

from __future__ import annotations

import array
import asyncio
import contextlib
import logging
import re
import shutil
import sys
import time
from collections import Counter

from .ctx import Ctx
from .db import loads
from .probe import ProbeError, run, source

log = logging.getLogger("kopyo.markers")
STEP = 1365 / 11025                      # seconds per fingerprint number (chromaprint algorithm 1)
INTRO = (10.0, 150.0)
CREDITS = (15.0, 480.0)
RETRY_S, FAILED = 6 * 3600, 1.0          # markers_at: 0 = to do, 1 = a file could not be read, else when it was done
CH_INTRO = re.compile(r"^\W*(intro(duction)?|opening( credits| theme| titles?)?|op|title sequence|main titles?|theme( song)?)\W*\d*$", re.IGNORECASE)
CH_CREDITS = re.compile(r"^\W*((end|closing|final)[ -]?(credits?|titles?)|credits|outro|ending|ed)\W*\d*$", re.IGNORECASE)


def from_chapters(chapters: list[dict], duration: float) -> dict[str, tuple[float, float]]:
    out: dict[str, tuple[float, float]] = {}
    for c in chapters:
        length = c["end"] - c["start"]
        if CH_INTRO.match(c["title"]) and "intro" not in out and 5 <= length <= 240 and c["start"] < duration * 0.5:
            out["intro"] = (c["start"], c["end"])
        elif CH_CREDITS.match(c["title"]) and c["start"] > duration * 0.5 and length >= 5:
            out["credits"] = (c["start"], c["end"])
    return out


def shared(a: array.array, b: array.array, shortest: float, longest: float) -> tuple[float, float, float, float] | None:
    """The longest stretch both recordings share: (start in a, end in a, start in b, end in b) in seconds."""
    at: dict[int, list[int]] = {}
    for i, v in enumerate(b):
        at.setdefault(v >> 4, []).append(i)
    # silence and hum give the same number everywhere and say nothing about alignment
    votes: Counter[int] = Counter()
    for i, v in enumerate(a):
        hits = at.get(v >> 4, ())
        if len(hits) <= 8:
            for j in hits:
                votes[j - i] += 1
    best: tuple[int, int, int] | None = None
    tried: set[int] = set()
    half = int(1.5 / STEP)
    for shift, n in votes.most_common(12):
        if n < 4 or any(abs(shift - t) < 2 for t in tried):
            continue
        tried.add(shift)
        first = max(0, -shift)
        same = [(a[i] ^ b[i + shift]).bit_count() <= 6 for i in range(first, min(len(a), len(b) - shift))]
        # a stretch counts while at least half of the three seconds around it agree: noise agrees now and then too
        total = [0]
        for x in same:
            total.append(total[-1] + x)
        start = -1
        for i in range(len(same) + 1):
            lo, hi = max(0, i - half), min(len(same), i + half + 1)
            if i < len(same) and (total[hi] - total[lo]) * 2 >= hi - lo:
                start = i if start < 0 else start
            elif start >= 0:
                if best is None or i - 1 - start > best[1] - best[0]:
                    best = (first + start, first + i - 1, shift)
                start = -1
    if not best:
        return None
    s, e, shift = best
    length = (e - s) * STEP
    if not shortest <= length <= longest:
        return None
    if len(set(a[s:e])) < (e - s) * 0.25:                # one long tone or silence, not music
        return None
    return s * STEP, e * STEP, (s + shift) * STEP, (e + shift) * STEP


def overlap(a: tuple[float, float], b: tuple[float, float]) -> float:
    """How much two stretches agree: 1 = the same, 0 = apart."""
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0])) / max(0.001, max(a[1], b[1]) - min(a[0], b[0]))


class Markers:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.wake = asyncio.Event()
        self.now = ""
        self.failed: set[int] = set()
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def poke(self, *_a) -> None:
        self.wake.set()

    def _again(self) -> None:
        """Seasons with a file that could not be read (share away?) are looked at again."""
        self.ctx.db.x("UPDATE media SET markers_at=0 WHERE markers_at=?", (FAILED,))

    async def _loop(self) -> None:
        self._again()
        while True:
            self.wake.clear()
            try:
                if self.ctx.cfg.playback.detect_intros:
                    await self.work()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("looking for intros")
            self.now = ""
            try:
                await asyncio.wait_for(self.wake.wait(), RETRY_S)
            except TimeoutError:
                self._again()

    async def work(self) -> None:
        db = self.ctx.db
        while self.ctx.cfg.playback.detect_intros:
            m = db.one("SELECT m.*, t.kind, t.title FROM media m JOIN titles t ON t.id=m.title_id WHERE m.markers_at=0 AND m.gone=0 ORDER BY m.added DESC LIMIT 1")
            if not m:
                return
            self.now = m["title"] + (f", season {m['season']}" if m["kind"] == "show" else "")
            if m["kind"] == "movie":
                self.save(m["id"], from_chapters(loads(m["probe"], {}).get("chapters", []), m["duration"]), "chapters")
                self.done([m["id"]])
            else:
                await self.season(m["title_id"], m["season"])

    def save(self, media_id: int, found: dict[str, tuple[float, float]], source: str) -> None:
        for kind, (s, e) in found.items():
            self.ctx.db.x('INSERT OR REPLACE INTO markers (media_id, kind, start, "end", source) SELECT id,?,?,?,? FROM media WHERE id=?',
                          (kind, round(s, 2), round(e, 2), source, media_id))

    def done(self, ids: list[int], at: float = 0) -> None:
        for i in ids:
            self.ctx.db.x("UPDATE media SET markers_at=? WHERE id=?", (at or time.time(), i))

    async def fingerprint(self, m: dict, part: str) -> tuple[float, array.array]:
        db = self.ctx.db
        row = db.one("SELECT * FROM fingerprints WHERE media_id=? AND part=?", (m["id"], part))
        out = array.array("I")
        if row:
            out.frombytes(row["data"])
            return row["offset"], out
        dur = m["duration"]
        length = min(600.0, dur * 0.35) if part == "start" else min(540.0, dur * 0.25)
        offset = 0.0 if part == "start" else dur - length
        audio = loads(m["probe"], {}).get("audio") or []
        if audio and length >= 20:
            nice = [shutil.which("nice"), "-n", "15"] if shutil.which("nice") else []
            try:
                async with self.ctx.opened(m["path"]) as fd:
                    raw = await run(*nice, self.ctx.settings.ffmpeg, "-v", "error", "-nostdin", "-ss", f"{offset:.2f}", "-t", f"{length:.2f}",
                                    *source(m["path"], fd), "-map", f"0:{audio[0]['index']}", "-ac", "2", "-f", "chromaprint", "-fp_format", "raw", "-", timeout=300, fd=fd)
                out.frombytes(raw[:len(raw) // 4 * 4])
                if sys.byteorder == "big":
                    out.byteswap()
            except (ProbeError, OSError) as e:
                log.info("no fingerprint of media %d: %s", m["id"], e)
                self.failed.add(m["id"])
                return offset, out                       # not stored: tried again later
        with contextlib.suppress(Exception):             # deleted meanwhile
            db.x("INSERT OR REPLACE INTO fingerprints (media_id, part, offset, data) VALUES (?,?,?,?)", (m["id"], part, offset, out.tobytes()))
        return offset, out

    async def season(self, title_id: int, season: int) -> None:
        db = self.ctx.db
        self.failed.clear()
        rows = db.q("SELECT * FROM media WHERE gone=0 AND title_id=? AND season=? ORDER BY episode, size DESC", (title_id, season))
        eps = list({m["episode"]: m for m in reversed(rows)}.values())
        eps.sort(key=lambda m: m["episode"])
        found: dict[int, dict[str, tuple[float, float]]] = {}
        for m in rows:
            found[m["id"]] = from_chapters(loads(m["probe"], {}).get("chapters", []), m["duration"])
            self.save(m["id"], found[m["id"]], "chapters")
        for part, kind, (lo, hi) in (("start", "intro", INTRO), ("end", "credits", CREDITS)):
            hits: dict[int, list[tuple[float, float]]] = {}
            compared: set[frozenset[int]] = set()
            for i, m in enumerate(eps):
                if kind in found[m["id"]]:
                    continue
                near = sorted((x for x in eps if x is not m), key=lambda x: abs(eps.index(x) - i))[:5]
                for other in near:
                    if len(hits.get(m["id"], [])) >= 3:
                        break
                    pair = frozenset((m["id"], other["id"]))
                    if pair in compared or self.failed & pair:
                        continue
                    compared.add(pair)
                    oa, fa = await self.fingerprint(m, part)
                    ob, fb = await self.fingerprint(other, part)
                    r = await asyncio.to_thread(shared, fa, fb, lo, hi)
                    if r:
                        hits.setdefault(m["id"], []).append((oa + r[0], oa + r[1]))
                        hits.setdefault(other["id"], []).append((ob + r[2], ob + r[3]))
            for m in eps:
                spans = hits.get(m["id"])
                if not spans or kind in found[m["id"]]:
                    continue
                # the stretch most comparisons agree on. In a longer season one pair alone proves nothing: two episodes
                # can also share a recap or a scene
                votes = [sum(overlap(a, b) >= 0.6 for b in spans) for a in spans]
                if len(eps) >= 4 and max(votes) < 2:
                    continue
                s, e = spans[votes.index(max(votes))]
                if kind == "intro" and s < 4:
                    s = 0.0
                if kind == "credits" and m["duration"] - e < 20:
                    e = m["duration"]
                self.save(m["id"], {kind: (s, e)}, "sound")
        self.done([m["id"] for m in rows], FAILED if self.failed else 0)
        log.info("season %d of title %d: looked at %d episodes", season, title_id, len(rows))
