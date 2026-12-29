"""The library on disk: scanning folders into titles and media files, identifying them, and watching progress."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from pathlib import PurePosixPath

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import names, shelves
from .ctx import Ctx
from .db import loads
from .meta import IMDB, Meta
from .net import RemoteError
from .probe import ProbeError, probe

log = logging.getLogger("kopyo.library")
SCAN_EVERY = 30 * 60
KEY = re.compile(r"^(tt\d{5,10}|l\d{1,9})$")
WATCHED_AT = 0.92
FORGET_S = 14 * 86400           # a file that disappeared is hidden at once, but only forgotten after this long


def root_problem(path: str, roots: list[str]) -> str:
    """Why a library folder can't be used ('' = fine). Checked on the real path, so a symlink can't lead out."""
    real = os.path.realpath(path)
    if not any(real == r or real.startswith(r.rstrip("/") + "/") for r in map(os.path.realpath, roots)):
        return f"{path} is outside the folders Kopyo may read ({', '.join(roots)})"
    return "" if os.path.isdir(real) else f"{path} is not there (is the share mounted?)"


def walk(root: str, kind: str) -> list[tuple[str, str, int, float]]:
    """(title folder, file, size, mtime) for every video. Runs in a thread. Raises OSError when a folder can't be read:
    half a listing must never look like deleted films."""
    out = []

    def videos(top: str, folder: str) -> None:
        def fail(e: OSError):
            raise e
        for d, dirs, files in os.walk(top, onerror=fail):
            dirs[:] = sorted(x for x in dirs if not x.startswith(".") and x.lower() not in names.SKIP_DIRS)
            for f in files:
                add(os.path.join(d, f), f, folder)

    def add(path: str, f: str, folder: str) -> None:
        if not names.is_video(f) or os.path.islink(path):
            return
        try:
            path.encode()
        except UnicodeEncodeError:
            log.warning("skipping a file whose name is not UTF-8 in %r", os.path.dirname(path))
            return
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return
        if st.st_size:
            out.append((folder, path, st.st_size, st.st_mtime))

    for e in sorted(os.scandir(root), key=lambda e: e.name):
        if e.name.startswith(".") or e.is_symlink():
            continue
        if e.is_dir() and e.name.lower() not in names.SKIP_DIRS:
            videos(e.path, e.path)
        elif e.is_file():
            # lying directly in the library folder: a film is its own title, episodes are grouped by the show's name
            add(e.path, e.name, os.path.join(root, names.show_of(e.name)) if kind == "shows" else e.path)
    return out


class Library:
    def __init__(self, ctx: Ctx, meta: Meta):
        self.ctx, self.meta = ctx, meta
        self.wake = asyncio.Event()
        self.scanning = False
        self.fresh = False
        self._one_scan = asyncio.Lock()
        self._described: dict[int, float] = {}           # titles whose details were asked for, and when
        self.last: dict = {"at": 0, "problems": [], "files": 0}
        self.known: Callable[[], Awaitable[dict[str, str]]] | None = None      # folder -> IMDb id, from Radarr/Sonarr
        self.by_name: Callable[[str, list[str], int], Awaitable[str]] | None = None     # kind, names, year -> IMDb id, from the same
        self.on_embedded_text: Callable[[int], None] | None = None
        self.on_scan: list[Callable[[], Awaitable[None]]] = []           # run first, e.g. subtitle files
        self.on_rematch: list[Callable[[list[int]], None]] = []               # told about media that turned out to be another title
        self.on_progress: list[Callable[[int, int, int, int], None]] = []      # told when somebody watched: user, title, season, episode
        self.after_scan: list[Callable[[list[int]], None]] = []                # told about new or changed media ids
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def rescan(self) -> None:
        self.wake.set()

    async def _loop(self) -> None:
        while True:
            self.wake.clear()
            self.fresh = False
            try:
                await self.scan()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scan")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), 25 if self.fresh else SCAN_EVERY)
            await asyncio.sleep(1)               # several triggers in a row: one scan

    # -- scanning ---------------------------------------------------------------------------------
    async def scan(self) -> list[int]:
        async with self._one_scan:
            return await self._scan()

    async def _scan(self) -> list[int]:
        db, changed, problems, total = self.ctx.db, [], [], 0
        self.scanning = True
        try:
            libs = list(self.ctx.cfg.libraries)
            for lib in libs:
                try:
                    why = await self.ctx.fs(root_problem, lib.path, self.ctx.settings.media_roots, wait=60)
                    if why:
                        problems.append(why)
                        continue
                    found = await self.ctx.fs(walk, lib.path, lib.kind, wait=1800)
                except OSError as e:
                    problems.append(f"{lib.path} could not be read completely ({e.strerror})")
                    continue
                total += len(found)
                have = {r["path"]: r for r in db.q("SELECT m.id, m.path, m.size, m.mtime, m.gone, t.kind, t.folder FROM media m "
                                                   "JOIN titles t ON t.id=m.title_id WHERE substr(m.path,1,?)=?",
                                                   (len(lib.path) + 1, lib.path + "/"))}
                if have and not found:
                    problems.append(f"{lib.path} is empty; keeping what was there (is the share mounted?)")
                    continue
                if lib not in self.ctx.cfg.libraries:
                    continue                     # removed or changed while we looked
                changed += await self._sync(lib.kind, found, have, problems)
            # titles and files of a library that was removed from the settings
            keep = [lib.path + "/" for lib in libs]
            if libs != self.ctx.cfg.libraries:
                self.wake.set()                  # changed while we looked: the next scan decides what is gone
            else:
                for r in db.q("SELECT id, path FROM media WHERE gone=0"):
                    if not any(r["path"].startswith(k) for k in keep):
                        db.x("UPDATE media SET gone=? WHERE id=?", (time.time(), r["id"]))
                db.x("DELETE FROM media WHERE gone>0 AND gone<?", (time.time() - FORGET_S,))
            # what someone watched is never forgotten because a file went away
            db.x("DELETE FROM titles WHERE id NOT IN (SELECT title_id FROM media) AND id NOT IN (SELECT title_id FROM progress)")
            await self._identify()
            await self._describe()
            for step in self.on_scan:
                await step()
        finally:
            self.scanning = False
            self.last = {"at": time.time(), "problems": problems, "files": total}
        for i in changed:
            db.x("UPDATE media SET markers_at=0 WHERE id IN (SELECT b.id FROM media a JOIN media b ON b.title_id=a.title_id AND b.season=a.season "
                 "WHERE a.id=? AND NOT EXISTS (SELECT 1 FROM markers k WHERE k.media_id=b.id AND k.kind='intro'))", (i,))
        for fn in self.after_scan:
            fn(changed)
        return changed

    async def _sync(self, kind: str, found: list, have: dict, problems: list[str]) -> list[int]:
        db, changed = self.ctx.db, []
        for path in set(have) - {f[1] for f in found}:
            if not have[path]["gone"]:
                db.x("UPDATE media SET gone=? WHERE id=?", (time.time(), have[path]["id"]))
        want = "show" if kind == "shows" else "movie"
        slots = asyncio.Semaphore(2)

        async def one(folder: str, path: str, size: int, mtime: float) -> None:
            old = have.get(path)
            if old and old["gone"]:
                db.x("UPDATE media SET gone=0 WHERE id=?", (old["id"],))
            if old and old["size"] == size and abs(old["mtime"] - mtime) < 2 and (old["kind"], old["folder"]) == (want, folder):
                return
            if abs(time.time() - mtime) < 20:
                self.fresh = True
                return                           # perhaps still being copied: another scan follows soon
            where = (0, 0, 0)
            if kind == "shows":
                where = names.episode_of(PurePosixPath(os.path.relpath(path, folder)))
                if not where:
                    problems.append(f"no episode number in {os.path.basename(path)}")
                    return
            async with slots:
                try:
                    async with self.ctx.opened(path) as fd:
                        info = await probe(self.ctx.settings.ffprobe, path, fd)
                except (ProbeError, OSError) as e:
                    problems.append(f"{os.path.basename(path)} can't be read: {e}")
                    return
            row = dict(season=where[0], episode=where[1], episode_end=where[2], size=size, mtime=mtime,
                       duration=info["duration"], probe=json.dumps(info), markers_at=0)
            try:
                tid = self._title_for(want, folder)
                if old:
                    db.update("media", old["id"], title_id=tid, **row)
                    for t in ("markers", "fingerprints"):
                        db.x(f"DELETE FROM {t} WHERE media_id=?", (old["id"],))
                    mid = old["id"]
                else:
                    mid = db.insert("media", title_id=tid, path=path, added=time.time(), **row)
            except sqlite3.IntegrityError:
                log.warning("%s changed while it was being added", os.path.basename(path))
                return
            changed.append(mid)
            # Start before catalogue lookups, which may take longer than the scan itself.
            if self.on_embedded_text and any(s["text"] for s in info.get("subs", [])):
                self.on_embedded_text(mid)
        await asyncio.gather(*(one(*f) for f in found))
        return changed

    def _title_for(self, kind: str, folder: str) -> int:
        db = self.ctx.db
        row = db.one("SELECT id FROM titles WHERE kind=? AND folder=?", (kind, folder))
        if row:
            return row["id"]
        base = os.path.basename(folder)
        if kind == "movie" and names.PurePosixPath(base).suffix.lower() in names.VIDEO:
            base = base.rsplit(".", 1)[0]
        title, year = names.title_year(base)
        return db.insert("titles", kind=kind, folder=folder, title=title or base, year=year, added=time.time())

    async def _identify(self) -> None:
        """IMDb ids for new titles: Radarr and Sonarr know theirs, otherwise a confident catalogue match."""
        db = self.ctx.db
        rows = db.q("SELECT * FROM titles WHERE imdb='' AND checked < ?", (time.time() - 86400,))
        if not rows:
            return
        known: dict[str, str] = {}
        if self.known:
            try:
                known = await self.known()
            except RemoteError as e:
                log.info("asking Radarr/Sonarr about the library: %s", e)
        for r in rows:
            try:
                imdb = known.get(r["folder"], "")
                c = await self.meta.title(imdb, r["kind"]) if IMDB.match(imdb) else None
                c = c or await self.meta.match(r["kind"], r["title"], r["year"]) or await self._ask_services(r)
            except RemoteError as e:
                log.info("identifying %r: %s", r["title"], e)
                continue                          # not 'checked': try again at the next scan
            except Exception:
                log.exception("identifying %r", r["title"])
                continue
            self.set_match(r["id"], c)

    async def _describe(self) -> None:
        """Genres, rating and text for titles that lack them: a match by name comes from the catalogue's search, which
        only gives name and year. Titles the catalogue says nothing about are asked for again a day later."""
        db, slots = self.ctx.db, asyncio.Semaphore(4)
        rows = [r for r in db.q("SELECT id, imdb, kind, info FROM titles WHERE imdb<>''")
                if not loads(r["info"], {}).get("genres") and self._described.get(r["id"], 0) < time.time() - 86400]

        async def one(r: dict) -> None:
            async with slots:
                try:
                    c = await self.meta.title(r["imdb"], r["kind"])
                except RemoteError as e:
                    log.info("details of %s: %s", r["imdb"], e)
                    return                            # try again at the next scan
                except Exception:
                    log.exception("details of %s", r["imdb"])
                    c = None
            self._described[r["id"]] = time.time()
            if c:
                db.x("UPDATE titles SET info=? WHERE id=? AND imdb=?", (self._info(c), r["id"], r["imdb"]))
        await asyncio.gather(*(one(r) for r in rows))

    @staticmethod
    def _info(c: dict) -> str:
        return json.dumps({k: c[k] for k in ("rating", "genres", "overview", "runtime")})

    async def _ask_services(self, r: dict) -> dict | None:
        """The catalogue has no such title. Radarr or Sonarr may, under the folder's name or the fuller one of the file."""
        wanted, year = [r["title"]], r["year"]
        if r["kind"] == "movie":
            for m in self.ctx.db.q("SELECT path FROM media WHERE title_id=? AND gone=0 LIMIT 3", (r["id"],)):
                name, y = names.title_year(PurePosixPath(m["path"]).stem)
                if name and (not year or not y or abs(y - year) <= 1):
                    year = year or y
                    if name not in wanted:
                        wanted.append(name)
        imdb = await self.by_name(r["kind"], wanted, year) if self.by_name and year else ""
        return await self.meta.title(imdb, r["kind"]) if IMDB.match(imdb) else None

    def set_match(self, title_id: int, c: dict | None) -> None:
        kw = {"checked": time.time()}
        if c:
            kw |= {"imdb": c["imdb"], "title": c["title"], "year": c["year"],
                   "info": self._info(c)}
        old = self.ctx.db.one("SELECT imdb FROM titles WHERE id=?", (title_id,))
        self.ctx.db.update("titles", title_id, **kw)
        if c and old and old["imdb"] not in ("", c["imdb"]):
            ids = [m["id"] for m in self.ctx.db.q("SELECT id FROM media WHERE title_id=?", (title_id,))]
            for fn in self.on_rematch:
                fn(ids)

    # -- reading ----------------------------------------------------------------------------------
    def titles_of(self, key: str) -> list[dict]:
        """The library rows behind a key: 'tt…' (several folders can hold one title) or 'l<id>' (not identified)."""
        if key.startswith("l"):
            return self.ctx.db.q("SELECT * FROM titles WHERE id=?", (int(key[1:]),))
        return self.ctx.db.q("SELECT * FROM titles WHERE imdb=? ORDER BY id", (key,))

    @staticmethod
    def card(t: dict) -> dict:
        info = loads(t["info"], {})
        return {"key": t["imdb"] or f"l{t['id']}", "imdb": t["imdb"], "kind": t["kind"], "title": t["title"], "year": t["year"],
                "rating": info.get("rating", ""), "genres": info.get("genres", []), "overview": info.get("overview", ""),
                "runtime": info.get("runtime", 0), "in_library": True}

    def owned(self) -> set[str]:
        return {r["imdb"] for r in self.ctx.db.q("SELECT DISTINCT imdb FROM titles WHERE imdb<>'' "
                                                 "AND id IN (SELECT title_id FROM media WHERE gone=0)")}

    def media_of(self, title_ids: list[int]) -> list[dict]:
        if not title_ids:
            return []
        marks = ",".join("?" * len(title_ids))
        return self.ctx.db.q(f"SELECT id, title_id, season, episode, episode_end, path, size, duration, added FROM media "
                             f"WHERE gone=0 AND title_id IN ({marks}) ORDER BY season, episode, size DESC", tuple(title_ids))

    def progress_of(self, user_id: int, title_ids: list[int]) -> dict[tuple[int, int], dict]:
        if not title_ids:
            return {}
        marks = ",".join("?" * len(title_ids))
        rows = self.ctx.db.q(f"SELECT * FROM progress WHERE user_id=? AND title_id IN ({marks}) ORDER BY updated", (user_id, *title_ids))
        return {(r["season"], r["episode"]): r for r in rows}

    def save_progress(self, user_id: int, m: dict, position: float, watched: bool, at: float) -> None:
        """`m` is the media row that was watched."""
        self.ctx.db.x("INSERT INTO progress (user_id, title_id, season, episode, position, duration, watched, updated) VALUES (?,?,?,?,?,?,?,?) "
                      "ON CONFLICT (user_id, title_id, season, episode) DO UPDATE SET position=excluded.position, duration=excluded.duration, "
                      "watched=excluded.watched, updated=excluded.updated",
                      (user_id, m["title_id"], m["season"], m["episode"], position, m["duration"], int(watched), at))

    def clear_progress(self, user_id: int, title_ids: list[int], season: int, episode: int) -> None:
        """Mark as unwatched, and remember when: see `unwatched` in Progress saves."""
        for tid in title_ids:
            self.ctx.db.x("INSERT OR REPLACE INTO unwatched (user_id, title_id, season, episode, at) VALUES (?,?,?,?,?)",
                          (user_id, tid, season, episode, time.time()))
            self.ctx.db.x("DELETE FROM progress WHERE user_id=? AND title_id=? AND season=? AND episode=?", (user_id, tid, season, episode))

    def tell(self, user_id: int, m: dict) -> None:
        for fn in self.on_progress:
            fn(user_id, m["title_id"], m["season"], m["episode"])

    @staticmethod
    def covered(media: list[dict]) -> dict[tuple[int, int], dict]:
        """Which file plays each episode; one file can hold several (S01E01-E02)."""
        out: dict[tuple[int, int], dict] = {}
        for m in media:
            for n in range(m["episode"], max(m["episode"], m["episode_end"]) + 1):
                out.setdefault((m["season"], n), m)
        return out

    def next_up(self, user_id: int, key: str) -> dict | None:
        """What Play should start: the unfinished episode, else the one after the last watched, else the first."""
        ids = [t["id"] for t in self.titles_of(key)]
        media = {(m["season"], m["episode"]): m for m in self.covered(self.media_of(ids)).values()}      # progress is kept per file's first episode
        if not media:
            return None
        seen = self.progress_of(user_id, ids)
        order = sorted(media, key=lambda k: (k[0] == 0, k))          # specials last
        started = [k for k in seen if k in media]
        pick, pos = order[0], 0.0
        if started:
            last = max(started, key=lambda k: seen[k]["updated"])
            if not seen[last]["watched"]:
                pick, pos = last, seen[last]["position"]
            else:
                pick = next((k for k in order[order.index(last) + 1:] if not (seen.get(k) or {}).get("watched")), None)
                if pick is None:
                    return {"media_id": media[order[0]]["id"], "season": order[0][0], "episode": order[0][1], "position": 0,
                            "duration": media[order[0]]["duration"], "started": False, "finished": True, "updated": seen[last]["updated"]}
                pos = (seen.get(pick) or {}).get("position", 0.0)
        m = media[pick]
        return {"media_id": m["id"], "season": pick[0], "episode": pick[1], "position": pos, "duration": m["duration"],
                "started": bool(started), "finished": False, "updated": max((seen[k]["updated"] for k in started), default=0)}


class Progress(BaseModel):
    media_id: int
    position: float = Field(ge=0, le=1_000_000, allow_inf_nan=False)
    at: float = Field(default=0, ge=0, allow_inf_nan=False)      # when it was there, by the server's clock: late news must not undo newer


class Watched(BaseModel):
    key: str = Field(pattern=KEY.pattern)
    season: int | None = Field(default=None, ge=0, le=1000)
    episode: int | None = Field(default=None, ge=0, le=10_000)
    watched: bool


class Match(BaseModel):
    title_id: int
    imdb: str = Field(pattern=IMDB.pattern)


def register(app: FastAPI, ctx: Ctx, lib: Library) -> None:
    db, meta = ctx.db, lib.meta

    async def newest_first(uid: int) -> dict[str, dict]:
        """Every title in the library once. `seen` is a film this person finished. For shows it would take a question for
        each of them, so shows never have it."""
        done = {r["title_id"] for r in db.q("SELECT p.title_id FROM progress p JOIN titles t ON t.id=p.title_id "
                                            "WHERE p.user_id=? AND p.watched=1 AND t.kind='movie'", (uid,))}
        cards: dict[str, dict] = {}
        for t in db.q("SELECT t.*, (SELECT MAX(added) FROM media WHERE title_id=t.id AND gone=0) AS newest FROM titles t "
                      "WHERE newest IS NOT NULL ORDER BY newest DESC, t.id DESC"):
            c = lib.card(t) | {"newest": t["newest"], "seen": t["id"] in done}
            cards.setdefault(c["key"], c)["seen"] |= c["seen"]
        await meta.native.display(list(cards.values()))
        return cards

    @app.get("/api/home")
    async def home(request: Request):
        uid = request.state.user["id"]
        cards = await newest_first(uid)
        keep = {r["key"]: r["at"] for r in db.q(
            "SELECT CASE WHEN t.imdb<>'' THEN t.imdb ELSE 'l'||t.id END AS key, MAX(p.updated) AS at FROM progress p JOIN titles t "
            "ON t.id=p.title_id WHERE p.user_id=? GROUP BY key ORDER BY at DESC LIMIT 60", (uid,))}
        cont = []
        for key in keep:
            up = lib.next_up(uid, key)
            if up and not up["finished"] and key in cards:
                cont.append(cards[key] | {"next": up})
        every, day = list(cards.values()), int(time.time() // 86400)
        top = shelves.featured(every, {c["key"] for c in cont}, day)
        return {"continue": cont[:30], "recent": every[:shelves.recent_count(len(every))], "rows": shelves.rows(every, day), "total": len(every),
                "featured": [c | {"next": lib.next_up(uid, c["key"])} for c in top]}

    @app.get("/api/library")
    async def everything(request: Request):
        """All titles by name, for the Movies and Shows pages. Without the long texts: a big library is a big answer."""
        cards = sorted((await newest_first(request.state.user["id"])).values(), key=lambda c: meta_sort(c["title"]))
        return {"titles": [{k: v for k, v in c.items() if k != "overview"} | {"shelves": shelves.shelves_of(c)} for c in cards],
                "shelves": {k: name for k, (name, _words) in shelves.SHELVES.items()}}

    @app.get("/api/titles/{key}/similar")
    async def similar(key: str, request: Request):
        if not KEY.match(key):
            raise HTTPException(404, "No such title.")
        cards, rows = await newest_first(request.state.user["id"]), lib.titles_of(key)
        own = cards.get(key) or (lib.card(rows[0]) if rows else None)
        if not own and key.startswith("tt"):
            with contextlib.suppress(RemoteError):
                own = await meta.title(key)
        return {"titles": shelves.similar(own, list(cards.values())) if own else []}

    @app.get("/api/titles/{key}")
    async def title(key: str, request: Request):
        if not KEY.match(key):
            raise HTTPException(404, "No such title.")
        rows = lib.titles_of(key)
        ids = [t["id"] for t in rows]
        media = lib.media_of(ids)
        rows = rows if media else []
        details = None
        if key.startswith("tt"):
            try:
                details = await meta.title(key, rows[0]["kind"] if rows else "")
            except RemoteError as e:
                if not rows:
                    raise HTTPException(502, "Movie and show details can't be loaded right now.") from e
        if not rows and not details:
            raise HTTPException(404, "No such title.")
        out = (lib.card(rows[0]) if rows else {}) | (details or {}) | {"in_library": bool(rows)}
        seen = lib.progress_of(request.state.user["id"], ids)
        eps = {(e["season"], e["episode"]): dict(e) for e in out.pop("episodes", [])}
        files = lib.covered(media)
        if out["kind"] == "show":
            for (s, e), m in files.items():
                eps.setdefault((s, e), {"season": s, "episode": e, "name": f"Episode {e}", "overview": "", "aired": ""})
                p = seen.get((m["season"], m["episode"])) or {}
                eps[(s, e)] |= {"media_id": m["id"], "duration": m["duration"], "position": p.get("position", 0), "watched": bool(p.get("watched"))}
            out["episodes"] = [eps[k] for k in sorted(eps)]
        out["next"] = lib.next_up(request.state.user["id"], key) if rows else None
        if out["kind"] == "movie":
            p = seen.get((0, 0)) or {}
            out |= {"watched": bool(p.get("watched")), "position": p.get("position", 0)}
        await meta.native.display([out], timeout=4)
        return out

    @app.post("/api/progress")
    async def progress(body: Progress, request: Request):
        m = db.one("SELECT * FROM media WHERE id=? AND gone=0", (body.media_id,))
        if not m:
            raise HTTPException(404, "That file is gone.")
        uid, now = request.state.user["id"], time.time()
        at, unit = min(body.at or now, now), (m["title_id"], m["season"], m["episode"])
        old = db.one("SELECT watched, updated FROM progress WHERE user_id=? AND title_id=? AND season=? AND episode=?", (uid, *unit))
        # marked as unwatched meanwhile: a phone that was offline for weeks must not bring the old place back
        cleared = db.one("SELECT at FROM unwatched WHERE user_id=? AND title_id=? AND season=? AND episode=?", (uid, *unit))
        if max(old["updated"] if old else 0, cleared["at"] if cleared else 0) > at:
            return {"watched": bool(old and old["watched"])}
        end = m["duration"] * WATCHED_AT if m["duration"] else float("inf")
        credits = db.one("SELECT start FROM markers WHERE media_id=? AND kind='credits'", (m["id"],))
        if credits and credits["start"] > m["duration"] * 0.5:
            end = min(end, credits["start"])
        watched = body.position >= end
        if body.position < 15 and not watched:
            return {"watched": False}               # opened and closed again
        lib.save_progress(uid, m, 0 if watched else min(body.position, m["duration"] or body.position), watched, at)
        lib.tell(uid, m)
        return {"watched": watched}

    @app.post("/api/watched")
    async def watched(body: Watched, request: Request):
        uid, ids = request.state.user["id"], [t["id"] for t in lib.titles_of(body.key)]
        for m in lib.media_of(ids):
            if (body.season is None or m["season"] == body.season) and \
                    (body.episode is None or m["episode"] <= body.episode <= max(m["episode"], m["episode_end"])):
                if body.watched:
                    lib.save_progress(uid, m, 0, True, time.time())
                else:
                    lib.clear_progress(uid, ids, m["season"], m["episode"])
                lib.tell(uid, m)
        return {"ok": True}

    # -- admin ------------------------------------------------------------------------------------
    @app.get("/api/admin/library")
    async def status():
        here = "id IN (SELECT title_id FROM media WHERE gone=0)"
        n = db.one(f"SELECT (SELECT COUNT(*) FROM titles WHERE kind='movie' AND {here}) AS movies, "
                   f"(SELECT COUNT(*) FROM titles WHERE kind='show' AND {here}) AS shows, "
                   "(SELECT COUNT(*) FROM media WHERE gone=0) AS files, (SELECT COALESCE(SUM(size),0) FROM media WHERE gone=0) AS bytes")
        return n | {"scanning": lib.scanning, "last": lib.last, "roots": ctx.settings.media_roots,
                    "unmatched": [{"id": t["id"], "title": t["title"], "year": t["year"], "kind": t["kind"], "folder": os.path.basename(t["folder"])}
                                  for t in db.q(f"SELECT * FROM titles WHERE imdb='' AND {here} ORDER BY title LIMIT 200")]}

    @app.post("/api/admin/library/scan")
    async def scan():
        lib.rescan()
        return {"ok": True}

    @app.post("/api/admin/library/match")
    async def set_match(body: Match):
        t = db.one("SELECT * FROM titles WHERE id=?", (body.title_id,))
        if not t:
            raise HTTPException(404, "No such title.")
        try:
            c = await meta.title(body.imdb)
        except RemoteError as e:
            raise HTTPException(502, "The catalogue can't be reached right now.") from e
        if not c or c["kind"] != t["kind"]:
            raise HTTPException(422, f"That IMDb id is not a {t['kind']}.")
        lib.set_match(t["id"], c)
        lib.rescan()
        return {"ok": True}

    @app.get("/api/admin/folders")
    async def folders(path: str = ""):
        """Folder names for the library picker, only below the media roots."""
        def listing() -> list[str]:
            if not path or root_problem(path, ctx.settings.media_roots):
                return [r for r in ctx.settings.media_roots if os.path.isdir(r)]
            return sorted(e.path for e in os.scandir(path) if e.is_dir(follow_symlinks=False) and not e.name.startswith("."))[:300]
        try:
            return {"path": path, "folders": await ctx.fs(listing, wait=15)}
        except OSError:
            return {"path": path, "folders": []}


def meta_sort(title: str) -> str:
    from .meta import norm
    return norm(title)
