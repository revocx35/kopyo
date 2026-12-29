"""Clients for Radarr, Sonarr and qBittorrent. Radarr and Sonarr share most of their v3 API; `Arr` hides the rest."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from .config import Arr as ArrConfig
from .config import Qbit
from .ctx import Ctx
from .net import BadAnswer, RemoteError, body_of, client, quote

MAX = 40 * 1024 * 1024


async def request(http: httpx.AsyncClient, name: str, method: str, url: str, **kw) -> tuple[int, bytes, httpx.Headers]:
    """Errors name the service, never the address or the key."""
    try:
        async with asyncio.timeout(60), http.stream(method, url, **kw) as r:
            return r.status_code, await body_of(r, MAX), r.headers
    except BadAnswer as e:
        raise RemoteError(f"{name}: {e}") from e
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as e:
        raise RemoteError(f"{name} can't be reached ({e.__class__.__name__})") from e


def rows(v) -> list[dict]:
    if isinstance(v, dict):
        v = v.get("records")
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


@dataclass
class Status:
    """How a title is doing in Radarr/Sonarr. Movies use the single unit (0, 0)."""
    wanted: list[tuple[int, int]] = field(default_factory=list)      # what should be there by now (aired / released)
    have: set[tuple[int, int]] = field(default_factory=set)
    waiting: bool = False                                            # nothing is out yet
    queue: list[dict] = field(default_factory=list)                  # {id, hash, unit, left, size, state, message}
    folder: str = ""                                                 # as the service sees it

    @property
    def missing(self) -> list[tuple[int, int]]:
        return [u for u in self.wanted if u not in self.have]


class Arr:
    def __init__(self, ctx: Ctx, kind: str):
        self.ctx, self.kind = ctx, kind                              # kind: movie | show
        self.name = "Radarr" if kind == "movie" else "Sonarr"
        self.http = client(ctx)
        self._list: tuple[float, tuple, list[dict]] = (0.0, (), [])
        self._listing = asyncio.Lock()

    @property
    def cfg(self) -> ArrConfig:
        return self.ctx.cfg.radarr if self.kind == "movie" else self.ctx.cfg.sonarr

    async def call(self, method: str, path: str, **kw):
        c = self.cfg
        if not c.ready:
            raise RemoteError(f"{self.name} is not set up")
        code, body, _h = await request(self.http, self.name, method, f"{c.url}/api/v3{path}", headers={"X-Api-Key": c.api_key}, **kw)
        try:
            data = json.loads(body) if body.strip() else None
        except ValueError:
            data = None
            if code < 400:
                raise RemoteError(f"{self.name} did not answer like {self.name} (is the address right?)") from None
        if code == 401:
            raise RemoteError(f"{self.name} refused the API key", 401)
        if code >= 400 or 300 <= code:
            first = (data[0] if isinstance(data, list) and data else data) if code < 500 else None
            why = str(first.get("errorMessage") or first.get("message") or "")[:200] if isinstance(first, dict) else ""
            raise RemoteError(f"{self.name}: {quote(why) or f'error {code}'}", code)
        return data

    async def choices(self) -> dict:
        """For the settings page, and as a connection test."""
        st = await self.call("GET", "/system/status")
        if not isinstance(st, dict) or str(st.get("appName", self.name)) != self.name:
            raise RemoteError(f"that address is {quote(st.get('appName'), 20) if isinstance(st, dict) else 'something else'}, not {self.name}")
        return {"version": str(st.get("version", ""))[:20],
                "profiles": [{"id": p.get("id"), "name": str(p.get("name"))[:80]} for p in rows(await self.call("GET", "/qualityprofile"))],
                "roots": [str(r.get("path", "")).rstrip("/") for r in rows(await self.call("GET", "/rootfolder"))]}

    async def _defaults(self) -> tuple[int, str]:
        c, ch = self.cfg, None
        if not c.quality_profile or not c.root_folder:
            ch = await self.choices()
            if not ch["profiles"] or not ch["roots"]:
                raise RemoteError(f"{self.name} has no quality profile or root folder yet")
        return c.quality_profile or ch["profiles"][0]["id"], c.root_folder or ch["roots"][0]

    async def items(self) -> list[dict]:
        return rows(await self.call("GET", "/movie" if self.kind == "movie" else "/series"))

    async def _recent_items(self) -> list[dict]:
        """items(), at most a minute old: a scan asks once for every title it can't place."""
        async with self._listing:
            at, whose, items = self._list
            if whose != (self.cfg.url, self.cfg.api_key) or time.monotonic() - at > 60:
                whose, items = (self.cfg.url, self.cfg.api_key), await self.items()
                self._list = (time.monotonic(), whose, items)
            return items

    async def original(self, imdb: str) -> str:
        hit = next((i for i in await self._recent_items() if i.get("imdbId") == imdb), None)
        if not hit:
            hit = await self._lookup(imdb, 0)
        return str(hit.get("originalTitle") or "") if hit.get("imdbId") == imdb else ""

    async def details(self, imdb: str) -> dict | None:
        """A title in the catalogue's shape (see meta.card), from what the service knows about it."""
        hit = next((i for i in await self._recent_items() if i.get("imdbId") == imdb), None)
        if not hit:
            try:
                hit = await self._lookup(imdb, 0)
            except RemoteError as e:
                if e.code == 404:
                    return None
                raise
        if hit.get("imdbId") != imdb:
            return None
        rating = (hit.get("ratings") or {}).get("imdb") if self.kind == "movie" and isinstance(hit.get("ratings"), dict) else None
        episodes = rows(await self.call("GET", "/episode", params={"seriesId": int(hit["id"])})) if self.kind == "show" and hit.get("id") else []
        return {"imdb_id": imdb, "type": "movie" if self.kind == "movie" else "series", "name": hit.get("title"), "releaseInfo": hit.get("year"),
                "imdbRating": f"{num(rating.get('value')):.1f}" if isinstance(rating, dict) and num(rating.get("value")) > 0 else "",
                "genres": hit.get("genres"), "description": hit.get("overview"), "runtime": hit.get("runtime"), "status": hit.get("status"),
                "released": hit.get("inCinemas") or hit.get("digitalRelease") or hit.get("firstAired"),
                "moviedb_id": hit.get("tmdbId"), "tvdb_id": hit.get("tvdbId"),
                "videos": [{"season": e.get("seasonNumber"), "episode": e.get("episodeNumber"), "name": e.get("title"),
                            "overview": e.get("overview"), "released": e.get("airDateUtc")} for e in episodes]}

    async def find(self, wanted: list[str], year: int, norm: Callable[[str], str]) -> str:
        """The IMDb id of the title with exactly one of these names, from about that year. "" when there is none."""
        names = {norm(w) for w in wanted} - {""}

        def pick(hits: list[dict]) -> str:
            ids = {str(h.get("imdbId") or "") for h in hits if abs(num(h.get("year")) - year) <= 1 and
                   names & {norm(str(h.get("title") or "")), norm(str(h.get("originalTitle") or ""))}} - {""}
            return ids.pop() if len(ids) == 1 else ""
        found = pick(await self._recent_items())
        for w in wanted if not found else []:
            found = found or pick(rows(await self.call("GET", "/movie/lookup" if self.kind == "movie" else "/series/lookup", params={"term": w})))
        return found

    async def _lookup(self, imdb: str, other: int) -> dict:
        """The title as the service's own catalogue knows it."""
        if self.kind == "movie" and other:
            hit = await self.call("GET", "/movie/lookup/tmdb", params={"tmdbId": other})
            if isinstance(hit, dict) and hit.get("tmdbId"):
                return hit
        what = "/movie/lookup" if self.kind == "movie" else "/series/lookup"
        for term in ([f"tvdb:{other}"] if other and self.kind == "show" else []) + [f"imdb:{imdb}"]:
            for hit in rows(await self.call("GET", what, params={"term": term})):
                if hit.get("imdbId") == imdb or (other and num(hit.get("tvdbId" if self.kind == "show" else "tmdbId")) == other):
                    return hit
        raise RemoteError(f"{self.name} does not know this title", 404)

    async def add(self, imdb: str, other: int, seasons: list[int], keep: Callable[[dict], None]) -> int:
        """Make sure the title is there, monitored, and being searched for. Returns its id. `keep` is
        told how it was before anything is changed: {"id": …, "added": True} or {"id": …, "monitored": …, "seasons": [monitored ones],
        "episodes": [ids we switch on], "hashes": [downloads already there]}."""
        key = "tvdbId" if self.kind == "show" else "tmdbId"
        have = next((i for i in await self.items() if i.get("imdbId") == imdb or (other and num(i.get(key)) == other)), None)
        if have:
            i = int(have["id"])
            queue = await self.call("GET", "/queue/details", params={"movieId" if self.kind == "movie" else "seriesId": i})
            before = {"id": i, "monitored": bool(have.get("monitored")), "hashes": sorted({str(q.get("downloadId") or "").lower() for q in rows(queue)}),
                      "seasons": [s.get("seasonNumber") for s in rows(have.get("seasons")) if s.get("monitored")]}
            await self._want(have, seasons, before, keep)
            return i
        hit = await self._lookup(imdb, other)
        profile, root = await self._defaults()
        body = hit | {"qualityProfileId": profile, "rootFolderPath": root, "monitored": True}
        body.pop("id", None)
        if self.kind == "movie":
            body |= {"minimumAvailability": "released", "addOptions": {"searchForMovie": True}}
            made = await self.call("POST", "/movie", json=body)
        else:
            body["seasons"] = [s | {"monitored": s.get("seasonNumber") in seasons} for s in rows(hit.get("seasons"))]
            body |= {"seasonFolder": True, "monitorNewItems": "all", "addOptions": {"ignoreEpisodesWithFiles": True, "searchForMissingEpisodes": True}}
            made = await self.call("POST", "/series", json=body)
        if not isinstance(made, dict) or not made.get("id"):
            raise RemoteError(f"{self.name} did not add the title")
        keep({"id": int(made["id"]), "added": True})
        return int(made["id"])

    async def _want(self, item: dict, seasons: list[int], before: dict, keep: Callable[[dict], None]) -> None:
        i = int(item["id"])
        if self.kind == "movie":
            keep(before)
            if not item.get("monitored"):
                await self.call("PUT", f"/movie/{i}", json=item | {"monitored": True})
        else:
            ids = [e["id"] for e in rows(await self.call("GET", "/episode", params={"seriesId": i}))
                   if e.get("seasonNumber") in seasons and not e.get("monitored") and e.get("id")]
            keep(before | {"episodes": ids})
            new = [s | {"monitored": bool(s.get("monitored")) or s.get("seasonNumber") in seasons} for s in rows(item.get("seasons"))]
            if not item.get("monitored") or new != item.get("seasons"):
                await self.call("PUT", f"/series/{i}", json=item | {"monitored": True, "seasons": new})
            if ids:
                await self.call("PUT", "/episode/monitor", json={"episodeIds": ids, "monitored": True})
        await self.search(i, seasons)

    async def search(self, i: int, seasons: list[int]) -> None:
        if self.kind == "movie":
            await self.call("POST", "/command", json={"name": "MoviesSearch", "movieIds": [i]})
        else:
            for s in seasons:
                await self.call("POST", "/command", json={"name": "SeasonSearch", "seriesId": i, "seasonNumber": s})

    async def rescan(self, i: int) -> None:
        await self.call("POST", "/command", json={"name": "RescanMovie", "movieId": i} if self.kind == "movie" else {"name": "RescanSeries", "seriesId": i})

    async def status(self, i: int, seasons: list[int]) -> Status:
        st = Status()
        if self.kind == "movie":
            m = await self.call("GET", f"/movie/{i}")
            if not isinstance(m, dict):
                raise RemoteError("Radarr sent something unreadable")
            st.folder, st.wanted = str(m.get("path") or ""), [(0, 0)]
            if m.get("hasFile"):
                st.have.add((0, 0))
            st.waiting = not m.get("hasFile") and m.get("isAvailable") is False
            units: dict[int, tuple[int, int]] = {}
            queue = await self.call("GET", "/queue/details", params={"movieId": i})
        else:
            s = await self.call("GET", f"/series/{i}")
            st.folder = str(s.get("path") or "") if isinstance(s, dict) else ""
            now, units = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), {}
            for e in rows(await self.call("GET", "/episode", params={"seriesId": i})):
                u = (int(num(e.get("seasonNumber"))), int(num(e.get("episodeNumber"))))
                units[int(num(e.get("id")))] = u
                if u[0] in seasons and (e.get("hasFile") or "" < str(e.get("airDateUtc") or "") <= now):
                    st.wanted.append(u)
                    if e.get("hasFile"):
                        st.have.add(u)
            st.wanted.sort()
            st.waiting = not st.wanted
            queue = await self.call("GET", "/queue/details", params={"seriesId": i})
        elsewhere = set()                       # downloads that also carry episodes nobody asked about here
        if self.kind == "show":
            elsewhere = {str(r.get("downloadId") or "").lower() for r in rows(queue)
                         if (units.get(int(num(r.get("episodeId")))) or (None,))[0] not in seasons}
        for r in rows(queue):
            unit = (0, 0) if self.kind == "movie" else units.get(int(num(r.get("episodeId"))))
            if unit is None or (self.kind == "show" and unit[0] not in seasons):
                continue
            msgs = [str(m) for s in rows(r.get("statusMessages")) for m in (s.get("messages") or [])]
            st.queue.append({"id": int(num(r.get("id"))), "hash": str(r.get("downloadId") or "").lower(), "unit": unit, "size": num(r.get("size")),
                             "left": num(r.get("sizeleft")), "status": str(r.get("status") or "").lower(), "shared": str(r.get("downloadId") or "").lower() in elsewhere,
                             "state": str(r.get("trackedDownloadState") or ""), "message": (msgs[0] if msgs else str(r.get("errorMessage") or ""))[:200]})
        return st

    async def drop(self, queue_ids: list[int]) -> None:
        """Remove downloads, also from the download client (with their partial files)."""
        for q in dict.fromkeys(queue_ids):
            try:
                await self.call("DELETE", f"/queue/{q}", params={"removeFromClient": "true", "blocklist": "false"})
            except RemoteError as e:
                if e.code != 404:
                    raise                       # already gone with another episode of the same pack

    async def forget(self, i: int, before: dict, seasons: list[int]) -> None:
        """After a cancelled request: remove what it added, or put the monitoring back as it was."""
        added = before.get("added")
        if self.kind == "movie":
            m = await self.call("GET", f"/movie/{i}")
            if added and not m.get("hasFile"):
                await self.call("DELETE", f"/movie/{i}", params={"deleteFiles": "false"})
            elif not m.get("hasFile") and not before.get("monitored") and m.get("monitored"):
                await self.call("PUT", f"/movie/{i}", json=m | {"monitored": False})
            return
        s = await self.call("GET", f"/series/{i}")
        if added and not (s.get("statistics") or {}).get("episodeFileCount"):
            await self.call("DELETE", f"/series/{i}", params={"deleteFiles": "false"})
        else:
            off = set(seasons) - set(before.get("seasons", []))
            await self.call("PUT", f"/series/{i}", json=s | {
                "monitored": bool(s.get("monitored")) and bool(added or before.get("monitored")),
                "seasons": [x | {"monitored": bool(x.get("monitored")) and x.get("seasonNumber") not in off} for x in rows(s.get("seasons"))]})
            if before.get("episodes"):
                await self.call("PUT", "/episode/monitor", json={"episodeIds": before["episodes"], "monitored": False})


class Qbittorrent:
    """Speeds and states by torrent hash. Logs in again when its cookie has expired."""

    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.http = client(ctx)
        self.signed_in: tuple = ()

    @property
    def cfg(self) -> Qbit:
        return self.ctx.cfg.qbittorrent

    async def _login(self) -> None:
        c = self.cfg
        self.http.cookies.clear()
        code, body, _h = await request(self.http, "qBittorrent", "POST", f"{c.url}/api/v2/auth/login",
                                       data={"username": c.username, "password": c.password}, headers={"Referer": c.url})
        if code == 403:
            raise RemoteError("qBittorrent blocks this address after too many wrong logins")
        if code == 401:
            raise RemoteError("qBittorrent refused the username or password (it also refuses an address with another port than its own)")
        if code not in (200, 204) or body.strip() == b"Fails.":
            raise RemoteError("qBittorrent refused the username or password")
        self.signed_in = (c.url, c.username, c.password)

    async def call(self, method: str, path: str, **kw) -> tuple[int, bytes]:
        c = self.cfg
        if not c.ready:
            raise RemoteError("qBittorrent is not set up")
        who = (c.url, c.username, c.password)
        if c.username and self.signed_in != who:
            await self._login()
        elif not c.username and self.signed_in:
            self.http.cookies.clear()
            self.signed_in = ()
        for again in (False, True):
            code, body, _h = await request(self.http, "qBittorrent", method, f"{c.url}/api/v2{path}", headers={"Referer": c.url}, **kw)
            if code in (401, 403) and c.username and not again:
                await self._login()
                continue
            break
        if code in (401, 403):
            raise RemoteError("qBittorrent wants a username and password")
        return code, body

    async def version(self) -> str:
        code, body = await self.call("GET", "/app/version")
        text = body.decode(errors="replace").strip()
        if code != 200 or not text.startswith("v") or len(text) > 30:
            raise RemoteError("that address does not answer like qBittorrent")
        return text

    async def torrents(self, hashes: list[str]) -> dict[str, dict]:
        if not hashes:
            return {}
        code, body = await self.call("GET", "/torrents/info", params={"hashes": "|".join(hashes)})
        try:
            data = json.loads(body) if code == 200 else None
        except ValueError:
            data = None
        if not isinstance(data, list):
            raise RemoteError("qBittorrent sent something unreadable")
        return {str(t.get("hash") or "").lower(): {"speed": num(t.get("dlspeed")), "state": str(t.get("state") or ""), "left": num(t.get("amount_left")),
                                                   "size": num(t.get("size")), "eta": num(t.get("eta")), "seeds": int(num(t.get("num_seeds")))}
                for t in rows(data)}

    async def pause(self, hashes: list[str], stop: bool) -> None:
        """qBittorrent 5 calls it stop/start, 4 pause/resume."""
        for verb in (("stop", "pause") if stop else ("start", "resume")):
            code, _b = await self.call("POST", f"/torrents/{verb}", data={"hashes": "|".join(hashes)})
            if code < 300:
                return
            if code != 404:
                break
        raise RemoteError(f"qBittorrent did not {'stop' if stop else 'start'} the download (error {code})")
