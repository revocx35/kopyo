"""Titles from Cinemeta (the public, keyless catalogue keyed by IMDb id, with IMDb ratings) and their artwork.

Everything is cached: metadata in SQLite (stale copies are used when the service is down), pictures on disk. The
browser never talks to these services itself."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response

from .ctx import Ctx
from .native import PUBLIC_HEADERS, Native
from .net import RemoteError, client, fetch

log = logging.getLogger("kopyo.meta")
API = "https://v3-cinemeta.strem.io"
API_HOSTS = {"v3-cinemeta.strem.io", "cinemeta-catalogs.strem.io", "cinemeta-live.strem.io"}
IMG_HOSTS = {"upload.wikimedia.org", "static.tvmaze.com", "images.metahub.space", "episodes.metahub.space", "image.tmdb.org", "artworks.thetvdb.com", "live.metahub.space"}
IMDB = re.compile(r"^tt\d{5,10}$")
GENRES = ["Action", "Adventure", "Animation", "Comedy", "Crime", "Documentary", "Drama", "Family", "Fantasy", "History",
          "Horror", "Mystery", "Romance", "Sci-Fi", "Thriller", "War", "Western"]
KIND = {"movie": "movie", "show": "series"}
HOUR = 3600.0


def _year(v) -> int | None:
    m = re.match(r"\d{4}", str(v or ""))
    return int(m.group()) if m else None


def _int(v) -> int:
    try:
        n = int(v)
        return n if abs(n) < 2 ** 53 else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _text(v, n: int = 2000) -> str:
    return " ".join(html.unescape(str(v or "")).split())[:n]


def entries(v) -> list[dict]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def card(m: dict) -> dict | None:
    """A catalogue entry in Kopyo's own shape. Remote data: every field is forced to the type we expect."""
    imdb = str(m.get("imdb_id") or m.get("id") or "")
    kind = {"movie": "movie", "series": "show"}.get(str(m.get("type")))
    if not IMDB.match(imdb) or not kind or not _text(m.get("name")):
        return None
    lst = (lambda k, n: [_text(x, 80) for x in (m.get(k) or [])[:n]] if isinstance(m.get(k), list) else [])
    rating = str(m.get("imdbRating") or "")
    runtime = re.match(r"\d{1,4}", str(m.get("runtime") or ""))
    return {"key": imdb, "imdb": imdb, "kind": kind, "title": _text(m["name"], 200), "year": _year(m.get("releaseInfo") or m.get("year")),
            "rating": rating if re.match(r"^\d{1,2}(\.\d)?$", rating) else "", "genres": lst("genres", 4) or lst("genre", 4),
            "overview": _text(m.get("description")), "runtime": int(runtime.group()) if runtime else 0,
            "cast": lst("cast", 6), "director": lst("director", 2), "tmdb": _int(m.get("moviedb_id")), "tvdb": _int(m.get("tvdb_id")),
            "released": str(m.get("released") or "")[:10], "status": _text(m.get("status"), 30)}


def full(m: dict) -> dict | None:
    c = card(m)
    if not c:
        return None
    eps = []
    for v in entries(m.get("videos")) if c["kind"] == "show" else []:
        s, e = _int(v.get("season")), _int(v.get("episode") or v.get("number"))
        if 0 < s <= 3000 and 0 < e <= 10_000:
            eps.append({"season": s, "episode": e, "name": _text(v.get("name") or v.get("title"), 200) or f"Episode {e}",
                        "overview": _text(v.get("overview") or v.get("description"), 600),
                        "aired": str(v.get("firstAired") or v.get("released") or "")[:10]})
    c["episodes"] = sorted({(e["season"], e["episode"]): e for e in eps}.values(), key=lambda e: (e["season"], e["episode"]))
    return c


def norm(s: str) -> str:
    """For comparing titles: case, punctuation, accents and a leading article don't matter."""
    import unicodedata
    s = "".join(ch for ch in unicodedata.normalize("NFKD", s.casefold()) if not unicodedata.combining(ch))
    s = re.sub(r"[^\w]+", " ", s.replace("&", " and ")).strip()
    return re.sub(r"^(the|a|an) ", "", s)


class Meta:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.http = client(ctx)
        self.native = Native(ctx, self.http, self._json)
        self.slots = asyncio.Semaphore(8)
        self.locks: dict[str, asyncio.Lock] = {}
        self.img_dir = Path(ctx.settings.cache) / "img"
        self.missing: dict[str, float] = {}
        self.spare: Callable[[str, str], Awaitable[dict | None]] | None = None        # Radarr's and Sonarr's details
        self.nothing: dict[str, float] = {}               # what they don't know either, for an hour

    async def start(self) -> None:
        self.img_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._task = asyncio.create_task(self._tidy())

    async def _tidy(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.prune)
            except Exception:
                log.exception("tidying the caches")
            await asyncio.sleep(HOUR)

    async def stop(self) -> None:
        self._task.cancel()
        await self.native.stop()
        await self.http.aclose()

    def _lock(self, key: str) -> asyncio.Lock:
        if len(self.locks) > 5000:
            self.locks = {k: v for k, v in self.locks.items() if v.locked()}
        return self.locks.setdefault(key, asyncio.Lock())

    async def _json(self, path: str, ttl: float):
        """The cached answer while it is fresh; otherwise ask, falling back to the old copy."""
        db = self.ctx.db
        async with self._lock(path):
            row = db.one("SELECT at, body FROM meta_cache WHERE key=?", (path,))
            if row and time.time() - row["at"] < ttl:
                return json.loads(row["body"])
            try:
                async with self.slots:
                    code, _h, body = await fetch(self.http, API + path, API_HOSTS, 12_000_000)
                if code != 200:
                    raise RemoteError(f"the catalogue answered {code}")
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError
            except (RemoteError, ValueError) as e:
                if row:
                    log.info("using the stored copy of %s: %s", path, e)
                    return json.loads(row["body"])
                raise RemoteError(str(e) if isinstance(e, RemoteError) else "the catalogue sent something unreadable") from e
            db.x("INSERT OR REPLACE INTO meta_cache (key, at, body) VALUES (?,?,?)", (path, time.time(), json.dumps(data)))
            db.x("DELETE FROM meta_cache WHERE at < ?", (time.time() - 90 * 86400,))
            return data

    async def title(self, imdb: str, kind: str = "") -> dict | None:
        """Full details. Without a kind it is found out: asked for a series as a "movie", the catalogue answers with a
        half-empty movie, but not the other way round, so a series with episodes wins."""
        if not IMDB.match(imdb):
            return None
        spare = None
        for k in ([kind] if kind else ["show", "movie"]):
            data = (await self._json(f"/meta/{KIND[k]}/{imdb}.json", 24 * HOUR)).get("meta")
            c = full(data) if isinstance(data, dict) and data else None
            if c and c["imdb"] == imdb and c["kind"] == k:
                if kind or k == "movie" or c["episodes"]:
                    return c
                spare = c
        return spare or await self._from_services(imdb, kind)

    async def _from_services(self, imdb: str, kind: str) -> dict | None:
        """For titles the catalogue knows nothing about, mostly new ones."""
        if not self.spare:
            return None
        for k in ([kind] if kind else ["movie", "show"]):
            key = f"spare:{k}:{imdb}"
            async with self._lock(key):
                row = self.ctx.db.one("SELECT at, body FROM meta_cache WHERE key=?", (key,))
                data = json.loads(row["body"]) if row else None
                if (not row or time.time() - row["at"] > 24 * HOUR) and self.nothing.get(key, 0) < time.time():
                    try:
                        data = await self.spare(imdb, k) or data
                    except RemoteError as e:
                        log.info("asking about %s: %s", imdb, e)
                    else:
                        if data:
                            self.ctx.db.x("INSERT OR REPLACE INTO meta_cache (key, at, body) VALUES (?,?,?)", (key, time.time(), json.dumps(data)))
                        else:
                            if len(self.nothing) > 5000:
                                self.nothing.clear()
                            self.nothing[key] = time.time() + HOUR
            c = full(data) if data else None
            if c:
                return c
        return None

    async def catalog(self, kind: str, which: str = "top", genre: str = "", skip: int = 0) -> list[dict]:
        extra = "&".join(x for x in (f"genre={quote(genre)}" if genre else "", f"skip={skip}" if skip else "") if x)
        data = await self._json(f"/catalog/{KIND[kind]}/{which}{'/' + extra if extra else ''}.json", 6 * HOUR)
        return [c for c in map(card, entries(data.get("metas"))) if c]

    async def search(self, kind: str, text: str) -> list[dict]:
        text = _text(text.replace("/", " "), 100)
        if not text:
            return []
        data = await self._json(f"/catalog/{KIND[kind]}/top/search={quote(text, safe='')}.json", 12 * HOUR)
        return [c for c in map(card, entries(data.get("metas"))) if c]

    async def match(self, kind: str, title: str, year: int | None) -> dict | None:
        """The catalogue entry for a folder name. Only a confident match: same title, and the year within one."""
        want = norm(title)
        hits = [c for c in await self.search(kind, title) if norm(c["title"]) == want]
        if year:
            hits = sorted((c for c in hits if c["year"] and abs(c["year"] - year) <= 1), key=lambda c: abs(c["year"] - year))
        return hits[0] if hits else None

    # -- pictures ---------------------------------------------------------------------------------
    async def image(self, name: str, url: str) -> tuple[bytes, str]:
        p = self.img_dir / name
        if self.missing.get(name, 0) > time.time():
            raise HTTPException(404, headers={"Cache-Control": "private, max-age=3600"})
        async with self._lock("img:" + name):
            try:
                body = await asyncio.to_thread(p.read_bytes)
            except OSError:
                try:
                    async with self.slots:
                        headers = PUBLIC_HEADERS if url.startswith("https://upload.wikimedia.org/") else None
                        code, _h, body = await fetch(self.http, url, IMG_HOSTS, 15_000_000, headers=headers)
                except RemoteError as e:
                    raise HTTPException(502, "The picture can't be loaded right now.") from e
                if code != 200 or not sniff(body):
                    if len(self.missing) > 20_000:
                        self.missing.clear()
                    self.missing[name] = time.time() + (24 * HOUR if code in (200, 404) else 300)
                    raise HTTPException(404)
                await asyncio.to_thread(self._store, p, body)
        return body, sniff(body)

    def _store(self, p: Path, body: bytes) -> None:
        self.img_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(body)
        tmp.replace(p)

    def prune(self, cap: int = 3 * 1024 ** 3, meta_cap: int = 200 * 1024 ** 2) -> None:
        self.ctx.db.x("DELETE FROM meta_cache WHERE key IN (SELECT key FROM (SELECT key, SUM(LENGTH(body)) OVER (ORDER BY at DESC, key) AS n "
                      "FROM meta_cache) WHERE n > ?)", (meta_cap,))
        files = sorted(((f.stat().st_mtime, f.stat().st_size, f) for f in self.img_dir.glob("*") if f.is_file()), reverse=True)
        total = 0
        for _t, size, f in files:
            total += size
            if total > cap:
                f.unlink(missing_ok=True)


def sniff(b: bytes) -> str:
    """The image type from its first bytes; '' for anything that is not a JPEG, PNG or WebP."""
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "image/webp" if b[:4] == b"RIFF" and b[8:12] == b"WEBP" else ""


def register(app: FastAPI, ctx: Ctx, meta: Meta) -> None:
    keep = {"Cache-Control": "private, max-age=2592000"}

    @app.get("/api/img/{imdb}/{what}")
    async def picture(imdb: str, what: str):
        sizes = {"poster": "poster/medium", "backdrop": "background/medium", "logo": "logo/medium"}
        if not IMDB.match(imdb) or what not in sizes:
            raise HTTPException(404)
        native = meta.native.cached(imdb)
        path = native.get(what)
        if path:
            try:
                url = f"https://image.tmdb.org/t/p/w500{path}" if path.startswith("/") else path
                body, kind = await meta.image("native-" + hashlib.sha256(url.encode()).hexdigest(), url)
                return Response(body, media_type=kind, headers=keep)
            except HTTPException:
                pass
        if native and native.get("title") and what == "logo":
            # Let the clients render the original name instead of an English wordmark.
            raise HTTPException(404, headers={"Cache-Control": "private, max-age=300"})
        body, kind = await meta.image(f"{imdb}-{what}", f"https://images.metahub.space/{sizes[what]}/{imdb}/img")
        # A transient error must not pin a fallback cover to the native URL for a month.
        headers = {"Cache-Control": "private, max-age=300"} if path else keep
        return Response(body, media_type=kind, headers=headers)

    @app.get("/api/img/{imdb}/{season}/{episode}")
    async def still(imdb: str, season: int, episode: int):
        if not IMDB.match(imdb) or not (0 < season < 1000 and 0 < episode < 10_000):
            raise HTTPException(404)
        body, kind = await meta.image(f"{imdb}-{season}-{episode}", f"https://episodes.metahub.space/{imdb}/{season}/{episode}/w780.jpg")
        return Response(body, media_type=kind, headers=keep)
