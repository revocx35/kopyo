"""Keeping what people watched the same in Kopyo and in Jellyfin.

For every linked person and every Jellyfin item, `jellyfin_state` remembers what both sides said when they last agreed.
The side that differs from that has news, and the news goes to the other one. Without such a memory (the first time) the
two histories are combined: nothing is ever taken away then."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import NamedTuple

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .arr import num, request
from .ctx import Ctx
from .library import Library
from .net import RemoteError, client, shown

log = logging.getLogger("kopyo.jellyfin")
TICK = 20                   # seconds between looks at what was played last in Jellyfin
CALM = 2                    # several changes in a row: one look
AGAIN = 60                  # after a failure
FULL = (60, 1800)           # everything is compared this often: the longer that takes, the rarer
PAGE = 500
RECENT = 50
SECOND = 10_000_000         # Jellyfin counts in ticks of 100 ns
WIPED = (20, 0.9)           # this many known items blank at once, and this part of all: Jellyfin lost its data, nobody unmarked them


class Seen(NamedTuple):
    """How far somebody is with something. `at`: when, as far as that is known (0 = not)."""
    watched: bool = False
    position: float = 0.0
    at: float = 0.0
    opened: bool = False                # Jellyfin only: started and stopped at once, or just begun again

    @property
    def blank(self) -> bool:
        return not self.watched and self.position < 1

    def same(self, other: Seen) -> bool:
        return self.watched == other.watched and (self.watched or abs(self.position - other.position) <= 2)


class Base(NamedTuple):
    """What both sides said when they last agreed."""
    theirs: Seen
    ours: Seen
    at: float


def decide(base: Base | None, theirs: Seen, ours: Seen) -> str:
    """Whose word counts: 'theirs' (Jellyfin's), 'ours', or '' when there is nothing to do."""
    if theirs.same(ours):
        return ""
    if base and ours.blank and not base.ours.blank and ours.at <= base.at:
        base = None                     # gone, but nobody marked it as unwatched: a folder was renamed, for example
    if not base:
        if theirs.blank or ours.blank:
            return "ours" if theirs.blank else "theirs"
        return "theirs" if theirs.at > ours.at else "ours"
    # Older Jellyfins forget 'watched' when somebody starts a film again. That is no news until they get somewhere.
    news, own = not theirs.same(base.theirs) and not theirs.opened, not ours.same(base.ours)
    if news and own:
        return "theirs" if theirs.at > ours.at else "ours"
    return "theirs" if news else "ours" if own else ""


def seen_in(d) -> Seen | None:
    """Jellyfin's UserData. None when it does not say: that must never look like 'unwatched'."""
    if not isinstance(d, dict) or not isinstance(d.get("Played"), bool) or type(d.get("PlaybackPositionTicks")) not in (int, float):
        return None
    at = 0.0
    with contextlib.suppress(ValueError, OverflowError):
        when = datetime.fromisoformat(str(d.get("LastPlayedDate") or ""))
        at = (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()
    position = max(0.0, d["PlaybackPositionTicks"] / SECOND)
    watched = d["Played"] and position < 1              # with a position: being watched again, and that far
    # marking as unwatched by hand clears the date and the count, starting it does not
    return Seen(watched, 0.0 if watched else position, at, not watched and position < 1 and (at > 0 or num(d.get("PlayCount")) > 0))


@dataclass
class Unit:
    """A film or an episode in Kopyo's library."""
    kind: str
    season: int
    episode: int
    media: dict
    titles: list[int]                   # one title can lie in several folders


@dataclass
class Shelf:
    """The library, ready for finding Jellyfin's items in it."""
    numbers: dict[tuple[str, int, int], Unit] = field(default_factory=dict)
    files: dict[str, list[tuple[str, Unit]]] = field(default_factory=dict)      # file name -> path below the library folder

    def find(self, item: dict, series: dict[str, str]) -> Unit | None:
        """The same file wins. Else the same IMDb id, and for episodes the same numbers."""
        kind = {"Movie": "movie", "Episode": "show"}.get(str(item.get("Type")))
        path = str(item.get("Path") or "").replace("\\", "/")
        hits = {id(u): u for rel, u in self.files.get(path.rsplit("/", 1)[-1], []) if u.kind == kind and path.endswith("/" + rel)}
        if len(hits) == 1:
            return next(iter(hits.values()))
        if kind == "movie":
            ids = item.get("ProviderIds")
            unit = self.numbers.get((str(ids.get("Imdb")), 0, 0)) if isinstance(ids, dict) else None
        else:
            s, e = item.get("ParentIndexNumber"), item.get("IndexNumber")
            unit = self.numbers.get((series.get(str(item.get("SeriesId")), ""), s, e)) if isinstance(s, int) and isinstance(e, int) else None
        return unit if unit and unit.kind == kind else None


class Sync:
    def __init__(self, ctx: Ctx, lib: Library):
        self.ctx, self.lib = ctx, lib
        self.http = client(ctx)
        self.wake = asyncio.Event()
        self.era = 0                                                    # goes up with every change of the settings
        self.next_full = 0.0
        self.series: dict[str, str] = {}                                # Jellyfin's id of a show -> IMDb id
        self.places: dict[tuple[int, int, int], set[str]] = {}          # title, season, episode -> Jellyfin's items
        self.dirty: dict[int, set[str]] = {}                            # user -> items to look at because of news here
        self.state: dict[int, dict] = {}                                # user -> {at, matched, problem}, for the settings
        self._one = asyncio.Lock()
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self.http.aclose()

    async def _loop(self) -> None:
        while True:
            self.wake.clear()
            fine = False
            try:
                fine = await self.run()
            except Exception:
                log.exception("syncing with Jellyfin")
                self.next_full = 0
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), TICK if fine else AGAIN)
            await asyncio.sleep(CALM)

    def look_again(self) -> None:
        self.next_full = 0
        self.wake.set()

    def settings_changed(self) -> None:
        """Perhaps another server: what is under way stops, and what we know about its items is worth nothing."""
        self.era += 1
        self.series, self.places = {}, {}
        self.look_again()

    def watched(self, user_id: int, title_id: int, season: int, episode: int) -> None:
        """Somebody watched something in Kopyo."""
        if items := self.places.get((title_id, season, episode)):
            self.dirty.setdefault(user_id, set()).update(items)
            self.wake.set()

    # -- Jellyfin's API -----------------------------------------------------------------------------
    async def call(self, method: str, path: str, **kw):
        c = self.ctx.cfg.jellyfin
        if not c.ready:
            raise RemoteError("Jellyfin is not set up")
        code, body, _h = await request(self.http, "Jellyfin", method, c.url + path,
                                       headers={"Authorization": f'MediaBrowser Token="{c.api_key}"'}, **kw)
        if code in (401, 403):
            raise RemoteError("Jellyfin refused the API key", code)
        if code >= 300:
            raise RemoteError(f"Jellyfin: error {code}", code)
        try:
            return json.loads(body) if body.strip() else None
        except ValueError:
            raise RemoteError("Jellyfin did not answer like Jellyfin (is the address right?)") from None

    async def version(self) -> str:
        d = await self.call("GET", "/System/Info")
        if not isinstance(d, dict) or "jellyfin" not in str(d.get("ProductName")).lower():
            raise RemoteError("that address is not Jellyfin")
        return str(d.get("Version", ""))[:20]

    async def server(self) -> str:
        d = await self.call("GET", "/System/Info/Public")
        if not isinstance(d, dict) or not d.get("Id"):
            raise RemoteError("Jellyfin did not answer like Jellyfin (is the address right?)")
        return str(d["Id"])[:64]

    def linked_server(self) -> str:
        r = self.ctx.db.one("SELECT value FROM facts WHERE key='jellyfin'")
        return r["value"] if r else ""

    async def people(self) -> list[dict]:
        d = await self.call("GET", "/Users")
        return [{"id": str(u["Id"]), "name": str(u.get("Name"))[:100]} for u in d if isinstance(u, dict) and u.get("Id")] if isinstance(d, list) else []

    async def _items(self, user: str, **kw) -> list[dict]:
        d = await self.call("GET", "/Items", params={
            "userId": user, "recursive": "true", "includeItemTypes": "Movie,Episode", "fields": "ProviderIds,Path", "enableImages": "false",
            "excludeLocationTypes": "Virtual", "collapseBoxSetItems": "false", "enableTotalRecordCount": "false"} | kw)
        if not isinstance(d, dict) or not isinstance(d.get("Items"), list):
            raise RemoteError("Jellyfin gave an answer Kopyo does not understand")
        return [x for x in d["Items"] if isinstance(x, dict) and x.get("Id")]

    async def _all(self, user: str, **kw) -> list[dict]:
        out: list[dict] = []
        while True:
            part = await self._items(user, sortBy="DateCreated,SortName", startIndex=str(len(out)), limit=str(PAGE), **kw)
            out += part
            if len(part) < PAGE:
                return out

    async def _tell(self, user: str, item: str, s: Seen) -> Seen:
        """Write to Jellyfin. Returns what it made of it."""
        when = datetime.fromtimestamp(s.at or time.time(), UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        who = {"userId": user}
        if s.watched:
            d = await self.call("POST", f"/UserPlayedItems/{item}", params=who | {"datePlayed": when})
        elif s.blank:
            d = await self.call("DELETE", f"/UserPlayedItems/{item}", params=who)
        else:
            d = await self.call("POST", f"/UserItems/{item}/UserData", params=who,
                                json={"PlaybackPositionTicks": int(s.position * SECOND), "Played": False, "LastPlayedDate": when})
        return seen_in(d) or s

    async def _look(self, user: str, item: str) -> Seen | None:
        """How far they are now. None when the item is gone or the answer can't be read."""
        try:
            return seen_in(await self.call("GET", f"/UserItems/{item}/UserData", params={"userId": user}))
        except RemoteError as e:
            if e.code != 404:
                raise
            return None

    # -- our side -----------------------------------------------------------------------------------
    def shelf(self) -> Shelf:
        db, out, units = self.ctx.db, Shelf(), {}
        same: dict[str, list[int]] = {}
        for t in db.q("SELECT id, imdb FROM titles WHERE imdb<>''"):
            same.setdefault(t["imdb"], []).append(t["id"])
        roots = sorted((x.path for x in self.ctx.cfg.libraries), key=len, reverse=True)
        for m in db.q("SELECT m.title_id, m.season, m.episode, m.duration, m.path, t.imdb, t.kind FROM media m JOIN titles t ON t.id=m.title_id "
                      "WHERE m.gone=0 ORDER BY m.size DESC"):
            key = (m["imdb"] or f"l{m['title_id']}", m["season"], m["episode"])
            unit = units.get(key)
            if not unit:
                unit = units[key] = Unit(m["kind"], m["season"], m["episode"], m, same.get(m["imdb"], [m["title_id"]]))
                if m["imdb"]:
                    out.numbers[key] = unit
            root = next((r for r in roots if m["path"].startswith(r + "/")), None)
            rel = m["path"][len(root) + 1:] if root else ""
            if "/" in rel:                          # a bare file name says too little
                out.files.setdefault(os.path.basename(rel), []).append((rel, unit))
        return out

    def ours(self, user_id: int) -> dict[tuple[int, int, int], Seen]:
        """Everything this person watched here, by title, season and episode."""
        out = {(r["title_id"], r["season"], r["episode"]): Seen(at=r["at"])
               for r in self.ctx.db.q("SELECT * FROM unwatched WHERE user_id=?", (user_id,))}
        for r in self.ctx.db.q("SELECT * FROM progress WHERE user_id=?", (user_id,)):
            out[r["title_id"], r["season"], r["episode"]] = Seen(bool(r["watched"]), 0.0 if r["watched"] else r["position"], r["updated"])
        return out

    def ours_now(self, user_id: int, u: Unit) -> Seen:
        marks, args = ",".join("?" * len(u.titles)), (user_id, *u.titles, u.season, u.episode)
        where = f"WHERE user_id=? AND title_id IN ({marks}) AND season=? AND episode=?"
        r = self.ctx.db.one(f"SELECT * FROM progress {where} ORDER BY updated DESC LIMIT 1", args)
        if r:
            return Seen(bool(r["watched"]), 0.0 if r["watched"] else r["position"], r["updated"])
        r = self.ctx.db.one(f"SELECT MAX(at) AS at FROM unwatched {where}", args)
        return Seen(at=r["at"] or 0.0 if r else 0.0)

    @staticmethod
    def pick(have: dict[tuple[int, int, int], Seen], u: Unit) -> Seen:
        """The same as ours_now(), from ours()."""
        found = [have[k] for t in u.titles if (k := (t, u.season, u.episode)) in have]
        return max(found, key=lambda s: (not s.blank, s.at), default=Seen())

    @staticmethod
    def _base(r: dict | None) -> Base | None:
        return Base(Seen(bool(r["jf_watched"]), r["jf_position"]), Seen(bool(r["watched"]), r["position"]), r["at"]) if r else None

    def _remember(self, user_id: int, item: str, theirs: Seen, ours: Seen, at: float) -> None:
        if theirs.blank and ours.blank:
            self.ctx.db.x("DELETE FROM jellyfin_state WHERE user_id=? AND item=?", (user_id, item))
            return
        self.ctx.db.x("INSERT OR REPLACE INTO jellyfin_state (user_id, item, jf_watched, jf_position, watched, position, at) VALUES (?,?,?,?,?,?,?)",
                      (user_id, item, int(theirs.watched), theirs.position, int(ours.watched), ours.position, at))

    # -- comparing ----------------------------------------------------------------------------------
    def links(self) -> list[dict]:
        return self.ctx.db.q("SELECT l.* FROM jellyfin_links l JOIN users u ON u.id=l.user_id WHERE u.disabled=0 ORDER BY l.user_id")

    def _still(self, link: dict) -> bool:
        """An admin may have changed who is who, or the server, while we waited for Jellyfin."""
        return link["era"] == self.era and bool(self.ctx.db.one(
            "SELECT 1 FROM jellyfin_links l JOIN users u ON u.id=l.user_id WHERE l.user_id=? AND l.jf_user=? AND u.disabled=0",
            (link["user_id"], link["jf_user"])))

    async def run(self, full: bool = False) -> bool:
        """One round for everybody. False when something did not work."""
        async with self._one:
            links = [x | {"era": self.era} for x in self.links()]
            self.dirty = {k: v for k, v in self.dirty.items() if any(x["user_id"] == k for x in links)}
            if not self.ctx.cfg.jellyfin.ready or not links:
                return True
            began, fine = time.monotonic(), True
            full = full or began >= self.next_full or any(len(x) > 2 * RECENT for x in self.dirty.values())
            if full:
                self.next_full = float("inf")               # look_again() meanwhile sets it back to 0
                self.places = {}
            for link in links:
                state = self.state.setdefault(link["user_id"], {"at": 0, "matched": 0, "problem": ""})
                try:
                    if await self.server() != self.linked_server():
                        raise RemoteError("this is another Jellyfin than before. Choose again who is who")
                    await self._person(link, full, state)
                    state |= {"at": time.time(), "problem": ""}
                except (RemoteError, sqlite3.IntegrityError) as e:          # the second: a title or person went away meanwhile
                    log.info("syncing %s with Jellyfin: %s", link["jf_name"], e)
                    fine, state["problem"] = False, shown(str(e), True) if isinstance(e, RemoteError) else "Something changed meanwhile, trying again"
                    if isinstance(e, RemoteError) and e.code in (0, 401):
                        for other in links:                 # the same would happen to everybody
                            self.state.setdefault(other["user_id"], {"at": 0, "matched": 0})["problem"] = state["problem"]
                        break
            if not fine:
                self.next_full = 0                          # what was missed is found by comparing everything
            elif full and self.next_full:
                took = time.monotonic() - began
                self.next_full = time.monotonic() + min(max(FULL[0], 30 * took), FULL[1])
            return fine

    async def _person(self, link: dict, full: bool, state: dict) -> None:
        uid, user = link["user_id"], link["jf_user"]
        wanted = self.dirty.pop(uid, set())
        if full:
            for s in await self._all(user, includeItemTypes="Series", fields="ProviderIds"):
                ids = s.get("ProviderIds")
                self.series[str(s["Id"])] = str(ids.get("Imdb") or "") if isinstance(ids, dict) else ""
            items = await self._all(user)
        else:
            items = await self._items(user, sortBy="DatePlayed", sortOrder="Descending", limit=str(RECENT))
            rest = sorted(wanted - {str(i["Id"]) for i in items})
            for n in range(0, len(rest), RECENT):
                items += await self._items(user, ids=",".join(rest[n:n + RECENT]))
        shelf = await asyncio.to_thread(self.shelf)
        if not self._still(link):
            return
        db, have = self.ctx.db, self.ours(uid)
        known = {r["item"]: r for r in db.q("SELECT * FROM jellyfin_state WHERE user_id=?", (uid,))}
        now = {str(i["Id"]): s for i in items if (s := seen_in(i.get("UserData")))}
        if full:
            before = [now[k] for k, r in known.items() if k in now and not self._base(r).theirs.blank]
            lost = sum(s.blank and not s.opened for s in before)
            listed = {str(i["Id"]) for i in items}          # what can't be read may be lost, too
            unsure = sum(k in listed and k not in now and not self._base(r).theirs.blank for k, r in known.items())
            if lost and lost + unsure >= WIPED[0] and lost + unsure >= WIPED[1] * (len(before) + unsure):
                log.warning("Jellyfin has forgotten everything %s watched; giving it back", link["jf_name"])
                db.x("DELETE FROM jellyfin_state WHERE user_id=?", (uid,))
                known = {}
        groups: dict[int, tuple[Unit, dict[str, Seen]]] = {}         # several items there can be one title here
        for item in items:
            key = str(item["Id"])
            unit = shelf.find(item, self.series)
            if not unit or key not in now:
                continue
            groups.setdefault(id(unit), (unit, {}))[1][key] = now[key]
            if full:
                for t in unit.titles:
                    self.places.setdefault((t, unit.season, unit.episode), set()).add(key)
        for unit, copies in groups.values():
            ours, todo = self.pick(have, unit), {}
            for key, theirs in copies.items():
                base = self._base(known.get(key))
                if not full and theirs.blank and not theirs.opened and base and not base.theirs.blank:
                    if key in wanted:
                        self.next_full = 0
                    continue                                # unmarked there, or everything was lost: only the full look can tell
                if (base and theirs.same(base.theirs) and ours.same(base.ours)) or (not base and theirs.blank and ours.blank):
                    continue
                todo[key] = theirs
            # with several copies, those without news are needed too
            if todo and not await self._settle(link, unit, copies if full else todo):
                return
        if full:
            state["matched"] = sum(len(copies) for _u, copies in groups.values())

    async def _settle(self, link: dict, unit: Unit, copies: dict[str, Seen], fresh: bool = False) -> bool:
        """Bring one film or episode in line: `copies` are Jellyfin's items for it, usually one. False: stop."""
        if not self._still(link):
            return False
        # ours is read again here: earlier titles took their time
        uid, now, ours = link["user_id"], time.time(), self.ours_now(link["user_id"], unit)
        bases = {k: self._base(self.ctx.db.one("SELECT * FROM jellyfin_state WHERE user_id=? AND item=?", (uid, k))) for k in copies}
        words = {k: decide(bases[k], s, ours) for k, s in copies.items()}
        news = [copies[k] for k, w in words.items() if w == "theirs"]
        if not fresh and ("ours" in words.values() or news and len(copies) > 1):
            # Something will be written there. What we know of it is as old as this round, and somebody may be watching.
            copies = {k: s for k in copies if (s := await self._look(link["jf_user"], k))}
            return await self._settle(link, unit, copies, True) if copies else True
        if news:
            # somebody who watches one copy says more than a mark that was taken off another
            word = max(news, key=lambda s: (not s.blank, s.at))
            if word.blank:
                self.lib.clear_progress(uid, unit.titles, unit.season, unit.episode)
                ours = word
            else:
                at = min(now, max(word.at, ours.at))
                # their file can be a longer version than ours
                ours = Seen(word.watched, min(word.position, unit.media["duration"] or word.position), at)
                self.lib.save_progress(uid, unit.media, ours.position, ours.watched, at)
            now = time.time()
        elif "ours" in words.values():
            word = ours
        else:
            for k, s in copies.items():
                if s.same(ours):
                    self._remember(uid, k, s, ours, now)    # otherwise begun again in Jellyfin: wait for what comes of it
            return True
        for k, s in copies.items():
            if not s.same(word):
                if len(copies) > 1:                         # reading and writing the others took time
                    latest = await self._look(link["jf_user"], k)
                    if not latest or not latest.same(s):
                        self.next_full = 0                  # somebody is watching this one: it has news of its own
                        continue
                if not self._still(link):
                    return False
                s = await self._tell(link["jf_user"], k, word)
                if not self._still(link):
                    return False
            self._remember(uid, k, s, ours, now)
        return True


class Link(BaseModel):
    jellyfin_user: str = Field(max_length=64)               # "" = not synced


def register(app: FastAPI, ctx: Ctx, sync: Sync) -> None:
    db = ctx.db

    @app.post("/api/admin/test/jellyfin")
    async def test():
        try:
            return {"ok": True, "message": f"Connected, version {await sync.version()}"}
        except RemoteError as e:
            return {"ok": False, "message": shown(str(e), True)}

    def view(theirs: list[dict]) -> dict:
        linked = {x["user_id"]: x for x in db.q("SELECT * FROM jellyfin_links")}
        return {"jellyfin_users": theirs, "people": [
            {"id": u["id"], "username": u["username"], "jellyfin_user": linked[u["id"]]["jf_user"] if u["id"] in linked else "",
             "jellyfin_name": linked[u["id"]]["jf_name"] if u["id"] in linked else ""}
            | ({"at": 0, "matched": 0, "problem": ""} | (sync.state.get(u["id"], {}) if u["id"] in linked else {}))
            for u in db.q("SELECT id, username FROM users ORDER BY id")]}

    async def asked(question):
        try:
            return await question
        except RemoteError as e:
            raise HTTPException(502, shown(str(e), True)) from e

    @app.get("/api/admin/jellyfin")
    async def who():
        return view(await asked(sync.people()))

    @app.put("/api/admin/jellyfin/links/{uid}")
    async def link(uid: int, body: Link):
        era = sync.era
        theirs = await asked(sync.people()) if body.jellyfin_user else []
        server = await asked(sync.server()) if body.jellyfin_user else ""
        them = next((x for x in theirs if x["id"] == body.jellyfin_user), None)
        if era != sync.era:                                 # these people may belong to the former server
            raise HTTPException(409, "The connection to Jellyfin was changed meanwhile. Try again.")
        if body.jellyfin_user and not them:
            raise HTTPException(422, "Jellyfin has no such person.")
        if not db.one("SELECT 1 FROM users WHERE id=?", (uid,)):
            raise HTTPException(404, "No such account.")
        if them and server != sync.linked_server():                               # people of another server are other people
            db.x("DELETE FROM jellyfin_links")
            db.x("INSERT OR REPLACE INTO facts (key, value) VALUES ('jellyfin', ?)", (server,))
        old = db.one("SELECT jf_user FROM jellyfin_links WHERE user_id=?", (uid,))
        if (old["jf_user"] if old else "") != body.jellyfin_user:
            if them and db.one("SELECT 1 FROM jellyfin_links WHERE jf_user=?", (them["id"],)):
                raise HTTPException(409, f"{them['name']} is already linked to somebody else.")
            db.x("DELETE FROM jellyfin_links WHERE user_id=?", (uid,))              # and what was agreed with the former one
            sync.state.pop(uid, None)
            if them:
                db.insert("jellyfin_links", user_id=uid, jf_user=them["id"], jf_name=them["name"])
                sync.look_again()
        return {"ok": True}
