"""Requests: from "Download" to a file in the library.

    new -> searching -> downloading -> importing -> done          the normal way: Radarr/Sonarr, qBittorrent
                 \\            |  too slow / nothing found
                  \\-------> adm -> importing -> done             the built-in ADM takes over
                              |  found nothing better
                              \\-> searching / downloading         and hands it back

One loop looks at every open request in turn. Radarr/Sonarr stay in charge of what belongs in the library: ADM puts
its files into the folder they chose, and they are told to look again."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from .adm import sandbox
from .adm.api import Adm
from .adm.config import MODEL_RE, RUNNER_MAX
from .adm.library import LibraryError, clean_rel
from .adm.store import ACTIVE as JOB_ACTIVE
from .arr import Arr, Qbittorrent, Status
from .ctx import Ctx
from .db import loads
from .dubs import dub_status
from .library import Library
from .meta import GENRES, IMDB, Meta, norm
from .net import RemoteError, quote, shown

log = logging.getLogger("kopyo.requests")
TICK = 15.0
OPEN = ("new", "searching", "downloading", "adm", "importing")
MOVING = {"downloading", "forcedDL", "stalledDL", "metaDL", "forcedMetaDL", "error", "missingFiles"}     # should be getting data
COOLDOWN = 24 * 3600                # ADM found nothing: ask it again only after this
MAX_OPEN = 40                       # per member


class Acquire:
    def __init__(self, ctx: Ctx, adm: Adm, lib: Library, meta: Meta):
        self.ctx, self.adm, self.lib, self.meta = ctx, adm, lib, meta
        self.arrs = {"movie": Arr(ctx, "movie"), "show": Arr(ctx, "show")}
        self.qbit = Qbittorrent(ctx)
        self.locks: dict[int, asyncio.Lock] = {}   # per request: the loop and people's clicks never work on one at the same time
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        adm.jobs.on_finish = lambda _jid: self.wake()
        meta.native.radarr = self.arrs["movie"]
        lib.known, lib.by_name, meta.spare = self.known, self.by_name, self.details

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        for x in (*self.arrs.values(), self.qbit):
            await x.http.aclose()

    def wake(self) -> None:
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            self._wake.clear()
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("requests")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), TICK)

    async def known(self) -> dict[str, str]:
        """Folder -> IMDb id for everything Radarr and Sonarr manage."""
        out = {}
        for arr in self.arrs.values():
            if arr.cfg.ready:
                try:
                    out |= {arr.cfg.to_local(str(i.get("path") or "").rstrip("/")): str(i.get("imdbId") or "") for i in await arr.items()}
                except RemoteError as e:
                    log.info("asking about the library: %s", e)
        return out

    async def by_name(self, kind: str, wanted: list[str], year: int) -> str:
        """The IMDb id Radarr or Sonarr has for a title that the catalogue does not find."""
        arr = self.arrs[kind]
        return await arr.find(wanted, year, norm) if arr.cfg.ready else ""

    async def details(self, imdb: str, kind: str) -> dict | None:
        """Radarr and Sonarr get theirs from TMDB and TheTVDB, which know new titles sooner than the catalogue."""
        arr = self.arrs[kind]
        return await arr.details(imdb) if arr.cfg.ready else None

    # -- the loop's work --------------------------------------------------------------------------
    def open(self) -> list[dict]:
        return self.ctx.db.q(f"SELECT * FROM requests WHERE state IN ({','.join('?' * len(OPEN))}) ORDER BY id", OPEN)

    def lock(self, rid: int) -> asyncio.Lock:
        return self.locks.setdefault(rid, asyncio.Lock())

    async def tick(self) -> None:
        rows = self.open()
        ids = {r["id"] for r in rows}
        self.locks = {k: v for k, v in self.locks.items() if k in ids or v.locked()}
        for r in self.ctx.db.q("SELECT * FROM requests WHERE finished IS NOT NULL AND data LIKE '%\"stopped\"%'"):
            d = loads(r["data"], {})                        # it ended while qBittorrent was away
            await self._resume(r, d)
            self.ctx.db.update("requests", r["id"], data=json.dumps(d))
            if r["hidden"] and "stopped" not in d:
                self.ctx.db.x("DELETE FROM requests WHERE id=?", (r["id"],))
        for row in rows:
            async with self.lock(row["id"]):
                r = self.ctx.db.one("SELECT * FROM requests WHERE id=?", (row["id"],))
                if r and r["state"] in OPEN:
                    await self._one(r)

    async def _one(self, r: dict) -> None:
        d = loads(r["data"], {})
        try:
            await (self._direct(r, d) if d.get("direct") else self._step(r, d))
        except RemoteError as e:
            # only the note: what the step had already put into `d` belongs to work that did not happen
            self.save(r, loads(self.ctx.db.one("SELECT data FROM requests WHERE id=?", (r["id"],))["data"], {}), note=str(e))
        except Exception:
            log.exception("request %d", r["id"])

    def save(self, r: dict, d: dict, event: str = "", **kw) -> None:
        r.update(kw)
        self.ctx.db.update("requests", r["id"], data=json.dumps(d), updated=time.time(), **kw)
        if event:
            self.event(r["id"], event)

    def forget(self, r: dict) -> None:
        """Take a finished request off the list. While qBittorrent still has to be told to go on with a download, only its
        row stays."""
        if "stopped" in loads(r["data"], {}):
            self.ctx.db.update("requests", r["id"], hidden=1)
        else:
            self.ctx.db.x("DELETE FROM requests WHERE id=?", (r["id"],))

    def event(self, rid: int, text: str) -> None:
        self.ctx.db.insert("request_events", request_id=rid, at=time.time(), text=text[:500])

    def end(self, r: dict, d: dict, state: str, note: str = "") -> None:
        words = {"done": "Ready to watch", "failed": "Stopped", "cancelled": "Cancelled"}
        self.save(r, d, state=state, note=note, finished=time.time(), speed=0, eta=0, progress=1.0 if state == "done" else r["progress"],
                  event=words[state] + (f": {note}" if note else ""))
        if state == "done":
            self.lib.rescan()

    async def _step(self, r: dict, d: dict) -> None:
        arr, seasons, now = self.arrs[r["kind"]], loads(r["seasons"], []), time.time()
        if r["state"] == "new":
            if d.get("next_try", 0) > now:
                return

            def keep(before: dict) -> None:
                """Remember how things were, before the first change. When more seasons are asked for later, the first look counts."""
                arr_id = before.pop("id")               # known from here on, so that cancelling can undo what follows
                old = d.setdefault("before", before)
                old["episodes"] = sorted({*old.get("episodes", []), *before.get("episodes", [])})
                self.save(r, d, arr_id=arr_id)
            try:
                arr_id = await arr.add(r["imdb"], d.get("other", 0), seasons, keep)
            except RemoteError as e:
                d["tries"] = d.get("tries", 0) + 1
                # their catalogue sometimes answers with nothing for a moment: a "no" counts when it is repeated
                self.save(r, d)
                if e.refused and d["tries"] >= 4:
                    if not await self._hand(r, d, Status(), str(e)):
                        self.end(r, d, "failed", str(e))
                    return
                d["next_try"] = now + 60
                self.save(r, d)
                raise
            self.save(r, d, arr_id=arr_id, state="searching", note="", event=f"Sent to {arr.name}")
            return                                          # give it a moment to look

        job = self.adm.db.request(d["adm"]) if d.get("adm") else None
        if not r["arr_id"]:                                 # Radarr/Sonarr refused the title: only ADM works on it
            return self._watch_only(r, d, job)
        try:
            st = await arr.status(r["arr_id"], seasons)
        except RemoteError as e:
            if e.code == 404:
                await self._stop_job(d)
                return self.end(r, d, "failed", f"it was removed from {arr.name}")
            raise
        missing = st.missing
        if st.wanted and not missing:
            return await self._complete(r, d, st)

        live = [q for q in st.queue if q["unit"] in missing]
        hashes = list(dict.fromkeys(q["hash"] for q in live if q["hash"]))
        tors: dict[str, dict] = {}
        if hashes and self.qbit.cfg.ready:
            try:
                tors = await self.qbit.torrents(hashes)
            except RemoteError as e:
                log.info("request %d: %s", r["id"], e)
        speed, left = self._speed(d, live, tors, now)
        kw = {"speed": speed, "eta": left / speed if speed > 0 else 0, "progress": self._progress(st, live, tors)}

        if job and job["state"] not in ("done", "failed", "cancelled"):
            note = (f"ADM: {quote(job['message'])}" if job["message"] else "") or ("ADM: " + ("starting the agent" if job["state"] != "working" else "looking for a better copy"))
            self.save(r, d, state="adm", note=note, **kw | {"progress": max(kw["progress"], (job["progress"] or 0) / 100)})
            return
        if job:
            return await self._job_over(r, d, st, job, kw)
        if st.waiting and not live:
            d.pop("empty_since", None)
            self.save(r, d, state="searching", note=f"Not out yet. {arr.name} gets it when it is released.", **kw)
        elif not live:
            d.pop("slow_since", None)
            since = d.setdefault("empty_since", now)
            h = self.ctx.cfg.handoff
            note = f"{arr.name} is looking for a download"
            if now - since >= h.notfound_minutes * 60:
                if await self._hand(r, d, st, f"{arr.name} found nothing in {_span(now - since)}"):
                    return
                note = d.get("blocked") or f"{arr.name} found nothing yet and keeps looking"
            self.save(r, d, state="searching", note=note, **kw)
        elif all(q["status"] == "completed" or q["state"].startswith("import") or _whole(tors.get(q["hash"])) for q in live):
            d.pop("slow_since", None)
            msg = next((q["message"] for q in live if q["message"]), "")
            stuck = msg or any(q["state"] in ("importBlocked", "importFailed", "failedPending", "failed") for q in live)
            if stuck:
                since = d.setdefault("stuck_since", now)
                if now - since >= max(30, self.ctx.cfg.handoff.slow_minutes) * 60 and \
                        await self._hand(r, d, st, f"{arr.name} can't import the download: {quote(msg)}", [h for h in hashes if not _whole(tors.get(h))]):
                    return
            else:
                d.pop("stuck_since", None)
            self.save(r, d, state="importing", note=f"{arr.name} can't add it to the library yet: {quote(msg)}" if stuck else
                      f"{arr.name} is adding it to the library", **kw)
        else:
            d.pop("empty_since", None)
            note = self._slow(d, tors, live, speed, left, now)
            if "slow_since" in d and now - d["slow_since"] >= self.ctx.cfg.handoff.slow_minutes * 60:
                if await self._hand(r, d, st, f"only {round(speed / 1024)} KB/s for {_span(now - d['slow_since'])}", hashes):
                    return
                note = d.get("blocked") or note
            self.save(r, d, state="downloading", note=note, **kw)

    @staticmethod
    def _progress(st: Status, live: list[dict], tors: dict[str, dict]) -> float:
        if not st.wanted:
            return 0.0
        done: dict[tuple, float] = dict.fromkeys((u for u in st.wanted if u in st.have), 1.0)
        for q in live:
            t = tors.get(q["hash"]) or q
            if t["size"] > 0:
                done[q["unit"]] = max(done.get(q["unit"], 0), min(1.0, 1 - t["left"] / t["size"]))
        return min(1.0, sum(done.values()) / len(st.wanted))

    @staticmethod
    def _speed(d: dict, live: list[dict], tors: dict[str, dict], now: float) -> tuple[float, float]:
        """(bytes per second, bytes left). Without qBittorrent's own numbers: from how the amount left changes."""
        per: dict[str, dict] = {}
        for q in live:
            per[q["hash"] or str(q["id"])] = tors.get(q["hash"]) or q
        left = sum(t["left"] for t in per.values())
        if all("speed" in t for t in per.values()):
            d.pop("last", None)
            return sum(t["speed"] for t in per.values()), left
        at, before, speed = d.get("last") or (now, left, 0.0)
        if now - at >= 60 or not d.get("last"):
            speed = max(0.0, (before - left) / (now - at)) if now > at else speed
            d["last"] = [now, left, speed]
        return speed, left

    def _slow(self, d: dict, tors: dict[str, dict], live: list[dict], speed: float, left: float, now: float) -> str:
        """Keeps `slow_since` and returns a note while a download is too slow."""
        trying = any((tors[q["hash"]]["state"] in MOVING) if q["hash"] in tors else q["status"] in ("downloading", "warning") or
                     re.search(r"metadata|stalled", q["message"]) for q in live)
        limit = self.ctx.cfg.handoff.min_kbps * 1024
        if not trying or speed >= limit or (speed > 0 and left / speed < 900):
            d.pop("slow_since", None)
            return "" if trying else "Waiting for its turn in the download client"
        d.setdefault("slow_since", now)
        return "Slow: too few people are sharing it" if speed else "Nothing is coming in"

    # -- ADM ----------------------------------------------------------------------------------------
    def _target(self, r: dict, arr_folder: str) -> tuple[str, str]:
        """(library, folder in it) for ADM's files: where Radarr/Sonarr expect them, or our own choice without them."""
        libs = [x for x in self.ctx.cfg.libraries if x.kind == ("movies" if r["kind"] == "movie" else "shows")]
        if arr_folder:
            local = self.arrs[r["kind"]].cfg.to_local(arr_folder.rstrip("/"))
            lib = next((x for x in libs if local.startswith(x.path + "/")), None)
            if not lib:
                raise LibraryError(f"{self.arrs[r['kind']].name}'s folder is not inside one of Kopyo's libraries (check the path mapping)")
            return lib.path, str(clean_rel(local[len(lib.path) + 1:]))
        if not libs:
            raise LibraryError("there is no library for it yet")
        have = next((t["folder"] for t in self.lib.titles_of(r["imdb"]) for x in libs if t["folder"].startswith(x.path + "/")), "")
        lib = next((x for x in libs if have.startswith(x.path + "/")), libs[0])
        name = re.sub(r"\s+", " ", re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', " ", r["title"])).strip(" .") or r["imdb"]
        return lib.path, str(clean_rel(have[len(lib.path) + 1:] if have and os.path.splitext(have)[1].lower() not in (".mkv", ".mp4") else
                                       f"{name} ({r['year']})" if r["year"] else name))

    async def _hand(self, r: dict, d: dict, st: Status, why: str, hashes: list[str] | None = None, force: bool = False,
                    runner: str = "", model: str = "") -> bool:
        """Give the request to ADM. False (with d['blocked'] saying why) when that is not possible now."""
        h, arr = self.ctx.cfg.handoff, self.arrs[r["kind"]]
        d["blocked"] = ""
        if not force and (not h.enabled or d.get("adm_next", 0) > time.time()):
            return False
        if (runner or self.ctx.cfg.adm.agent.default_runner) != sandbox.RUNNER:
            await self.adm.look()
        problem = self.adm.trouble(runner)
        try:
            library, folder = self._target(r, st.folder)
        except LibraryError as e:
            problem = problem or f"it can't: {quote(str(e))}"
        if problem:
            d["blocked"] = f"ADM would take over, but {problem}"
            return False
        details = ""
        if r["kind"] == "show":
            seasons: dict[int, list[int]] = {}
            for s, e in st.missing:
                seasons.setdefault(s, []).append(e)
            details = "; ".join(f"season {s}: episodes {', '.join(map(str, es))}" for s, es in sorted(seasons.items())) or \
                "seasons " + ", ".join(map(str, loads(r["seasons"], [])))
        # never touch a download that was there before, or that others need too
        theirs = {q["hash"] for q in st.queue if q["shared"]} | set(d.get("before", {}).get("hashes", []))
        hashes = [x for x in hashes or [] if x not in theirs]
        if hashes and not h.keep_slow:
            try:
                await self.qbit.pause(hashes, True)
                d["stopped"] = hashes
            except RemoteError as e:
                log.info("request %d: %s", r["id"], e)
        d["adm"] = self.adm.new_job(r["kind"], r["title"], r["year"], details,
                                    f"IMDb {r['imdb']}." + (f" The normal way ({arr.name} and qBittorrent) did not work: {why}. Find another source." if why else ""), library, folder, runner, model)
        d["adm_jobs"] = [*d.get("adm_jobs", []), d["adm"]][-10:]
        d["hashes"] = hashes
        for k in ("slow_since", "empty_since", "stuck_since"):
            d.pop(k, None)
        self.save(r, d, state="adm", note="ADM is looking for a copy", event=f"ADM took over: {why}" if why else "ADM looks for it")
        return True

    async def _stop_job(self, d: dict) -> None:
        j = self.adm.db.request(d["adm"]) if d.get("adm") else None
        if j and j["state"] in ("queued", *JOB_ACTIVE):
            await self.adm.cancel(j["id"])

    async def _complete(self, r: dict, d: dict, st: Status) -> None:
        arr = self.arrs[r["kind"]]
        await self._stop_job(d)
        await self._drop(r, arr, [q for q in st.queue if q["hash"] in d.get("hashes", [])])      # what ADM replaced
        await self._resume(r, d)                            # and whatever stays because other episodes need it
        self.end(r, d, "done")

    async def _drop(self, r: dict, arr: Arr, items: list[dict]) -> None:
        """Remove unfinished downloads from the download client. Finished ones stay (they are being shared, or about to
        be imported), and so does a pack that also brings episodes outside this request."""
        going = [q for q in items if q["hash"] and not q["shared"] and q["status"] != "completed" and not q["state"].startswith("import")]
        try:
            tors = await self.qbit.torrents(sorted({q["hash"] for q in going})) if going and self.qbit.cfg.ready else {}
            await arr.drop([q["id"] for q in going if not _whole(tors.get(q["hash"]))])
        except RemoteError as e:
            log.info("request %d: %s", r["id"], e)

    async def _resume(self, r: dict, d: dict) -> None:
        if d.get("stopped"):
            try:
                await self.qbit.pause(d["stopped"], False)
                d.pop("stopped")
            except RemoteError as e:
                log.info("request %d: %s", r["id"], e)

    async def _job_over(self, r: dict, d: dict, st: Status, job: dict, kw: dict) -> None:
        """ADM finished: tell Radarr/Sonarr about its files, or give the request back to them."""
        arr, now = self.arrs[r["kind"]], time.time()
        if job["state"] == "done":
            at = d.get("told")
            if not at or (now - at > 120 and not d.get("told_twice")):
                await arr.rescan(r["arr_id"])
                self.lib.rescan()
                d["told_twice"], d["told"] = bool(at), at or now
                self.save(r, d, "" if at else f"ADM finished: {quote(job['summary'])}", state="importing", note=f"{arr.name} is adding it to the library", **kw)
                return
            if now - at < 600:
                return
            for k in ("told", "told_twice"):
                d.pop(k, None)
            if r["kind"] == "movie":
                await self._drop(r, arr, [q for q in st.queue if q["hash"] in d.get("hashes", [])])
                d["adm"] = ""
                return self.end(r, d, "done", f"{arr.name} does not recognise the file ADM brought")
            why = f"{len(st.missing)} episodes are still missing"
        else:
            why = f"ADM found nothing better: {quote(job['error'])}" if job["error"] else "ADM was stopped"
        # everything that can fail comes first: until it worked, ADM's result stands and the next round tries again
        if d.get("stopped"):
            await self.qbit.pause(d["stopped"], False)
        if self.ctx.cfg.handoff.give_back or d.get("back") or job["state"] == "done":
            if not st.queue:
                await arr.search(r["arr_id"], loads(r["seasons"], []))
            for k in ("stopped", "back"):
                d.pop(k, None)
            d["adm"], d["adm_next"] = "", now + COOLDOWN
            self.save(r, d, f"Back to {arr.name}. {why}", state="downloading" if st.queue else "searching", note=why, **kw)
        else:
            d.pop("stopped", None)
            self.end(r, d, "failed", why)

    async def _direct(self, r: dict, d: dict) -> None:
        """No Radarr/Sonarr at all: ADM does everything."""
        if not d.get("adm"):
            if not await self._hand(r, d, Status(), "", force=True):
                self.save(r, d, note=d["blocked"])
            return
        self._watch_only(r, d, self.adm.db.request(d["adm"]))

    def _watch_only(self, r: dict, d: dict, job: dict | None) -> None:
        if not job or job["state"] in ("failed", "cancelled"):
            self.end(r, d, "failed", (f"ADM found nothing: {quote(job['error'])}" if job["error"] else "ADM was stopped") if job else "the job is gone")
        elif job["state"] == "done":
            self.end(r, d, "done")
        else:
            self.save(r, d, state="adm", note=f"ADM: {quote(job['message'])}" if job["message"] else "ADM is looking for it", progress=(job["progress"] or 0) / 100)

    # -- what people do -----------------------------------------------------------------------------
    async def create(self, user: dict, key: str, seasons: list[int] | None) -> dict:
        try:
            t = await self.meta.title(key)
        except RemoteError as e:
            raise HTTPException(502, "The catalogue can't be reached right now.") from e
        if not t:
            raise HTTPException(404, "No such title.")
        db, arr = self.ctx.db, self.arrs[t["kind"]]
        known = sorted({e["season"] for e in t.get("episodes", [])})
        if t["kind"] == "show":
            seasons = sorted(set(known if seasons is None else seasons) & set(known))
            if not seasons:
                raise HTTPException(422, "Choose at least one season.")
        else:
            seasons = []
            if self.lib.media_of([x["id"] for x in self.lib.titles_of(key)]):
                raise HTTPException(409, "It is already in the library.")
        going = db.one(f"SELECT id FROM requests WHERE imdb=? AND state IN ({','.join('?' * len(OPEN))})", (key, *OPEN))
        async with self.lock(going["id"] if going else 0):
            r = db.one(f"SELECT * FROM requests WHERE imdb=? AND state IN ({','.join('?' * len(OPEN))})", (key, *OPEN))
            if r:
                more = sorted(set(loads(r["seasons"], [])) | set(seasons))
                if more != loads(r["seasons"], []):
                    d = loads(r["data"], {})
                    if d.get("direct") or (d.get("adm") and not r["arr_id"]):
                        raise HTTPException(409, "ADM is still working on the other seasons. Try again when it is done.")
                    # while ADM works, Radarr/Sonarr can be told right away; otherwise the request starts over with all seasons
                    self.save(r, d, seasons=json.dumps(more), state="new", event="More seasons: " + ", ".join(map(str, seasons)))
                self.wake()
                return r
            if user["role"] != "admin" and db.one(f"SELECT COUNT(*) AS n FROM requests WHERE user_id=? AND state IN ({','.join('?' * len(OPEN))})",
                                                  (user["id"], *OPEN))["n"] >= MAX_OPEN:
                raise HTTPException(429, "You already have many downloads on the way.")
            direct = not arr.cfg.ready
            if direct and (not self.ctx.cfg.handoff.enabled or self.adm.problem()):
                raise HTTPException(409, f"{arr.name} is not set up yet." + (" Add it under Admin." if user["role"] == "admin" else " Ask an admin."))
            now = time.time()
            rid = db.insert("requests", user_id=user["id"], kind=t["kind"], imdb=key, title=t["title"], year=t["year"], seasons=json.dumps(seasons),
                            state="new", data=json.dumps({"other": t["tmdb"] if t["kind"] == "movie" else t["tvdb"], "direct": direct}), created=now, updated=now)
            self.event(rid, "Requested")
        self.wake()
        return db.one("SELECT * FROM requests WHERE id=?", (rid,))

    async def cancel(self, r: dict) -> None:
        async with self.lock(r["id"]):
            r = self.ctx.db.one("SELECT * FROM requests WHERE id=?", (r["id"],)) or r
            if r["state"] not in OPEN:
                return
            d, note = loads(r["data"], {}), ""
            await self._stop_job(d)
            if r["arr_id"]:
                arr, seasons = self.arrs[r["kind"]], loads(r["seasons"], [])
                try:
                    before = d.get("before", {})
                    st = await arr.status(r["arr_id"], seasons)
                    # only what this request started: a download that was there before is someone else's
                    await self._drop(r, arr, [q for q in st.queue if q["hash"] not in before.get("hashes", []) and q["unit"] not in st.have])
                    await self._resume(r, d)
                    await arr.forget(r["arr_id"], before, seasons)
                except RemoteError as e:
                    note = f"{e}; look there too" if e.code != 404 else ""
            self.end(r, d, "cancelled", note)

    async def to_adm(self, r: dict, runner: str = "", model: str = "") -> None:
        async with self.lock(r["id"]):
            r = self.ctx.db.one("SELECT * FROM requests WHERE id=?", (r["id"],)) or r
            d = loads(r["data"], {})
            if r["state"] not in OPEN or r["state"] == "new" or d.get("adm"):
                raise HTTPException(409, "ADM can't take this one now.")
            try:
                st = await self.arrs[r["kind"]].status(r["arr_id"], loads(r["seasons"], []))
            except RemoteError as e:
                raise HTTPException(502, shown(str(e), True)) from e
            hashes = list(dict.fromkeys(q["hash"] for q in st.queue if q["hash"] and q["unit"] in st.missing))
            if not await self._hand(r, d, st, "an admin asked for it", hashes, force=True, runner=runner, model=model):
                raise HTTPException(409, shown(d["blocked"], True))

    async def give_back(self, r: dict) -> None:
        async with self.lock(r["id"]):
            r = self.ctx.db.one("SELECT * FROM requests WHERE id=?", (r["id"],)) or r
            d = loads(r["data"], {})
            if r["state"] != "adm" or not r["arr_id"]:
                raise HTTPException(409, "ADM is not working on this one.")
            d["back"] = True
            self.save(r, d)
            await self._stop_job(d)
        self.wake()

    def view(self, r: dict, user: dict) -> dict:
        d, admin = loads(r["data"], {}), user["role"] == "admin"
        out = {k: r[k] for k in ("id", "kind", "title", "year", "state", "progress", "speed", "eta", "note", "created", "finished")}
        out |= {"key": r["imdb"], "seasons": loads(r["seasons"], []), "mine": r["user_id"] == user["id"], "manager": self.arrs[r["kind"]].name,
                "direct": bool(d.get("direct")), "adm": bool(d.get("adm")), "had_adm": bool(d.get("adm_jobs")),
                "note": shown(r["note"], admin),
                "events": [{"at": e["at"], "text": shown(e["text"], admin)} for e in
                           self.ctx.db.q("SELECT at, text FROM request_events WHERE request_id=? ORDER BY id DESC LIMIT 12", (r["id"],))]}
        if admin:
            who = self.ctx.db.one("SELECT username FROM users WHERE id=?", (r["user_id"],)) if r["user_id"] else None
            out |= {"user": who["username"] if who else "", "jobs": d.get("adm_jobs", [])}
        self.meta.native.apply(out)
        return out


def _whole(t: dict | None) -> bool:
    """A magnet that still waits for its metadata also has 0 bytes left, of 0."""
    return bool(t) and t["left"] == 0 < t["size"]


def _span(s: float) -> str:
    return f"{round(s / 3600)} hours" if s >= 7200 else f"{max(1, round(s / 60))} minutes"


class New(BaseModel):
    key: str = Field(pattern=IMDB.pattern)
    seasons: list[int] | None = Field(default=None, max_length=200)


class Give(BaseModel):
    """Which agent and model an admin wants for this one; empty = what the settings say."""
    runner: str = Field(default="", max_length=RUNNER_MAX)
    model: str = Field(default="", pattern=MODEL_RE.pattern)


def register(app: FastAPI, ctx: Ctx, acq: Acquire) -> None:
    db, meta, lib = ctx.db, acq.meta, acq.lib

    def badges(cards: list[dict]) -> list[dict]:
        owned = lib.owned()
        going = {r["imdb"]: r for r in acq.open()}
        for c in cards:
            r = going.get(c["imdb"])
            c["in_library"] = c["imdb"] in owned
            c["request"] = {"state": r["state"], "progress": r["progress"]} if r else None
        return cards

    @app.get("/api/discover")
    async def discover(kind: str = "movie", sort: str = "popular", genre: str = "", skip: int = 0):
        if kind not in ("movie", "show") or sort not in ("popular", "rating", "new") or (genre and genre not in GENRES) or not 0 <= skip <= 5000:
            raise HTTPException(422, "Unknown filter.")
        try:
            if sort == "new":
                cards = await meta.catalog(kind, "year", str(time.gmtime().tm_year), skip)
                size = len(cards)
                cards = [c for c in cards if not genre or genre in c["genres"]]
            else:
                cards = await meta.catalog(kind, "top" if sort == "popular" else "imdbRating", genre, skip)
                size = len(cards)
        except RemoteError as e:
            raise HTTPException(502, "Discover can't be loaded right now.") from e
        await meta.native.display(cards)
        return {"titles": badges(cards), "next": skip + size if size else None, "genres": GENRES}

    @app.get("/api/search")
    async def search(q: str = ""):
        q = " ".join(q.split())[:100]
        if not q:
            return {"titles": []}
        found = await asyncio.gather(meta.search("movie", q), meta.search("show", q), return_exceptions=True)
        lists = [x for x in found if isinstance(x, list)]
        if not lists:
            raise HTTPException(502, "Search does not work right now.")
        mixed = [c for i in range(max(map(len, lists))) for x in lists for c in x[i:i + 1]]
        await meta.native.display(mixed[:60], timeout=4)
        return {"titles": badges(mixed[:60])}

    @app.get("/api/adm/activity")
    async def activity(request: Request):
        # Keep brief jobs visible between polls. Never put agent messages, paths or logs in a toast.
        cutoff = time.time() - 60
        jobs = acq.adm.db.q(
            "SELECT id,title,state,stage,progress,finished,updated,error FROM requests WHERE finished IS NULL OR finished>? "
            "ORDER BY finished IS NULL, updated DESC", (cutoff,))
        if not jobs:
            return []
        user = request.state.user
        scope = (int(user["role"] == "admin"), user["id"], cutoff)
        uploads = {r["request_id"]: r for r in acq.adm.db.q(
            "SELECT request_id, received, size, updated FROM uploads WHERE state='open' ORDER BY updated")}
        owned = set()
        if user["role"] != "admin":
            for row in db.q("SELECT data FROM requests WHERE hidden=0 AND user_id=? AND (finished IS NULL OR finished>?)",
                            scope[1:]):
                owned.update(loads(row["data"], {}).get("adm_jobs", []))
        dubs = {r["adm_id"]: r["lang"] for r in db.q(
            "SELECT adm_id,lang FROM dub_jobs WHERE (? OR user_id=?) AND (finished IS NULL OR finished>?)", scope)}
        result = []
        for job in jobs:
            jid = job["id"]
            if not scope[0] and jid not in owned and jid not in dubs:
                continue
            stage = job["stage"] if job["state"] == "working" else job["state"]
            upload = uploads.get(jid)
            progress = acq.adm.db.percent(job)
            if upload and not job["finished"] and upload["updated"] >= job["updated"]:
                stage = "uploading"
                progress = 100 * upload["received"] / upload["size"]
            label = {"queued": "Queued", "starting": "Starting", "searching": "Searching", "downloading": "Downloading",
                     "verifying": "Checking", "uploading": "Uploading", "importing": "Importing",
                     "done": "Finished", "failed": "Failed", "cancelled": "Cancelled"}.get(stage, "Working")
            if progress is not None:
                label += f" {int(progress)}%"
            title = job["title"][:65]
            if jid in dubs:
                label = dub_status(dubs[jid], stage, progress)
            if stage == "failed" and "rejected session/set_model" in job["error"]:
                if jid in dubs:
                    title = f"{label} · {title}"
                label = "Agent rejected the selected model"
            result.append({"id": jid, "text": f"ADM · {label} · {title}", "finished": job["finished"] is not None})
        return result

    @app.get("/api/requests")
    async def mine(request: Request, all: bool = False):
        u = request.state.user
        everyone = all and u["role"] == "admin"
        rows = db.q("SELECT * FROM requests WHERE hidden=0 AND (? OR user_id=?) ORDER BY (finished IS NOT NULL), COALESCE(finished, created) DESC LIMIT 100",
                    (int(everyone), u["id"]))
        return {"requests": [acq.view(r, u) for r in rows]}

    @app.post("/api/requests")
    async def create(body: New, request: Request):
        u = request.state.user
        return acq.view(await acq.create(u, body.key, body.seasons), u)

    def find(rid: int, request: Request) -> dict:
        r = db.one("SELECT * FROM requests WHERE id=? AND hidden=0", (rid,))
        if not r or (r["user_id"] != request.state.user["id"] and request.state.user["role"] != "admin"):
            raise HTTPException(404, "No such download.")
        return r

    @app.delete("/api/requests/{rid}")
    async def cancel(rid: int, request: Request):
        r = find(rid, request)
        if r["state"] in OPEN:
            await acq.cancel(r)
        else:
            acq.forget(r)
        return {"ok": True}

    @app.post("/api/requests/{rid}/retry")
    async def retry(rid: int, request: Request):
        r = find(rid, request)
        if r["state"] not in ("failed", "cancelled"):
            raise HTTPException(409, "It is still on the way.")
        made = await acq.create(request.state.user, r["imdb"], loads(r["seasons"], None) or None)
        if made["id"] != rid:
            acq.forget(r)
        return acq.view(made, request.state.user)

    @app.post("/api/admin/requests/{rid}/adm")
    async def to_adm(rid: int, request: Request, body: Give | None = None):
        body = body or Give()
        if body.runner:
            if body.runner != sandbox.RUNNER:
                await acq.adm.look()
            chosen = next((x for x in acq.adm.runners() if x["id"] == body.runner), None)
            if not chosen:
                raise HTTPException(422, "That agent is not set up.")
            if chosen["problem"]:
                raise HTTPException(409, f"{chosen['label']}: {chosen['problem']}")
        await acq.to_adm(find(rid, request), body.runner, body.model)
        return acq.view(find(rid, request), request.state.user)

    @app.post("/api/admin/requests/{rid}/back")
    async def back(rid: int, request: Request):
        await acq.give_back(find(rid, request))
        return acq.view(find(rid, request), request.state.user)

    @app.post("/api/admin/test/{what}")
    async def test(what: str):
        try:
            if what in ("radarr", "sonarr"):
                c = await acq.arrs["movie" if what == "radarr" else "show"].choices()
                return {"ok": True, "message": f"Connected, version {c['version']}"} | c
            if what == "qbittorrent":
                return {"ok": True, "message": f"Connected, {await acq.qbit.version()}"}
        except RemoteError as e:
            return {"ok": False, "message": shown(str(e), True)}
        raise HTTPException(404, "Unknown service.")
