"""Optional display metadata. Keep the catalogue names used for matching and acquisition intact."""
import asyncio
import hashlib
import json
import re
import time
from contextlib import suppress
from urllib.parse import quote

from .countries import COUNTRIES
from .net import RemoteError, fetch

HOST = "api.themoviedb.org"


def items(data, key):
    values = data.get(key)
    return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []


def artwork(data, key, language):
    for pic in items(data, key):
        path = pic.get("file_path")
        if pic.get("iso_639_1") == language and isinstance(path, str) and re.fullmatch(r"/[a-zA-Z0-9_-]{1,100}\.(jpg|png|webp)", path):
            return path
    return ""


async def request(http, token, path):
    code, _, body = await fetch(http, f"https://{HOST}/3/{path}", {HOST}, 4_000_000, total=6,
                                headers={"Authorization": "Bearer " + token})
    if code != 200:
        raise RemoteError(f"TMDB answered {code}")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError
    return data


NAMES = {name.casefold(): code for code, name in COUNTRIES.items()}
NAMES.update({"türkiye": "TR", "usa": "US", "uk": "GB", "czechia": "CZ", "viet nam": "VN", "russian federation": "RU"})
WIKI = "www.wikidata.org"
PUBLIC_HEADERS = {"User-Agent": "Kopyo/0.1 (https://github.com/revocx35/kopyo)"}


def obj(value):
    return value if isinstance(value, dict) else {}


def name(value):
    return " ".join(value.split())[:200] if isinstance(value, str) else ""


async def public(http, host, path):
    code, _, body = await fetch(http, f"https://{host}{path}", {host}, 2_000_000, total=5,
                                headers=PUBLIC_HEADERS)
    if code == 404:
        return {}
    if code != 200:
        raise RemoteError(f"{host} answered {code}")
    return obj(json.loads(body))


async def wiki(http, imdb, result):
    # Join by IMDb ID, never just by a title shared by remakes or unrelated films.
    data = await public(http, WIKI, f"/w/api.php?action=query&list=search&srsearch=haswbstatement%3AP345%3D{imdb}&format=json")
    hits = items(obj(data.get("query")), "search")
    qid = name(hits[0].get("title")) if len(hits) == 1 else ""
    if not re.fullmatch(r"Q[0-9]+", qid):
        return
    data = await public(http, WIKI, f"/w/api.php?action=wbgetentities&ids={qid}&props=claims%7Csitelinks&format=json")
    entity = obj(obj(data.get("entities")).get(qid))
    claims = obj(entity.get("claims"))

    def values(prop):
        return [obj(obj(c.get("mainsnak")).get("datavalue")).get("value") for c in items(claims, prop)]

    if imdb not in values("P345"):
        return
    for original in values("P1476"):
        lang = name(obj(original).get("language"))
        title = name(obj(original).get("text"))
        if not title or not re.fullmatch("[a-z]{2,3}", lang):
            continue
        result["title"] = result["title"] or title
        site = obj(obj(entity.get("sitelinks")).get(lang + "wiki"))
        page = name(site.get("title"))
        if not page:
            continue
        summary = await public(http, lang + ".wikipedia.org", "/api/rest_v1/page/summary/" + quote(page, safe=""))
        image = obj(summary.get("originalimage"))
        url = str(image.get("source", "")).split("?")[0]
        width, height = image.get("width"), image.get("height")
        if (summary.get("wikibase_item") == qid and url.startswith("https://upload.wikimedia.org/wikipedia/")
                and url.lower().endswith((".jpeg", ".jpg", ".png", ".webp"))
                and isinstance(width, int) and isinstance(height, int) and 0 < height * .5 < width < height * .85):
            result["poster"] = url
        return


class Native:
    def __init__(self, ctx, http, catalogue):
        self.catalogue = catalogue
        self.radarr = None
        self.ctx, self.http = ctx, http
        self.pending = {}
        self.waiting = set()
        self.foreground = asyncio.Semaphore(3)
        self.background = asyncio.Semaphore(2)
        self.retry = 0

    async def stop(self):
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def lookup(self, imdb, kind, token):
        group = "movie" if kind == "movie" else "tv"
        found = await request(self.http, token, f"find/{imdb}?external_source=imdb_id")
        hits = items(found, group + "_results")
        if not hits:
            return {}
        ident = hits[0].get("id")
        lang = hits[0].get("original_language")
        if not isinstance(ident, int) or not isinstance(lang, str) or not re.fullmatch("[a-z]{2}", lang):
            return {}
        data = await request(self.http, token, f"{group}/{ident}?append_to_response=images&include_image_language={lang}")
        countries = data.get("origin_country")
        if not isinstance(countries, list) or not countries:
            countries = [c.get("iso_3166_1") for c in items(data, "production_countries")]
        title = data.get("original_title" if kind == "movie" else "original_name")
        images = data.get("images")
        if not isinstance(images, dict):
            images = {}
        return {"countries": [c for c in countries if isinstance(c, str)],
                "title": " ".join(title.split())[:200] if isinstance(title, str) else "",
                "poster": artwork(images, "posters", lang), "logo": artwork(images, "logos", lang)}

    async def keyless(self, imdb, kind, countries):
        group = "movie" if kind == "movie" else "series"
        response = await self.catalogue(f"/meta/{group}/{imdb}.json", 86400)
        meta = obj(response.get("meta"))
        names = re.split(r"[,|;/]", name(meta.get("country")).casefold())
        codes = sorted({NAMES[n.strip()] for n in names if n.strip() in NAMES})
        if not set(countries).intersection(codes):
            return {}
        result = {"title": "", "countries": codes, "poster": "", "logo": ""}
        if kind == "show":
            with suppress(RemoteError, ValueError):
                show = await public(self.http, "api.tvmaze.com", "/lookup/shows?imdb=" + imdb)
                if obj(show.get("externals")).get("imdb") == imdb:
                    result["title"] = name(show.get("name"))
                    url = obj(show.get("image")).get("original")
                    if isinstance(url, str) and url.startswith("https://static.tvmaze.com/uploads/images/"):
                        result["poster"] = url
        if result["poster"] and result["title"]:
            return result

        async def movie_title():
            if kind == "movie" and self.radarr and self.radarr.cfg.ready:
                with suppress(RemoteError, ValueError, TimeoutError):
                    return name(await asyncio.wait_for(self.radarr.original(imdb), 4))
            return ""

        async def wikipedia():
            with suppress(RemoteError, ValueError):
                await wiki(self.http, imdb, result)

        original, _ = await asyncio.gather(movie_title(), wikipedia())
        result["title"] = original or result["title"]
        return result

    def key(self, imdb):
        cfg = self.ctx.cfg.native
        mode = "tmdb" if cfg.token else "free"
        return f"native:{mode}:{','.join(sorted(cfg.countries))}:{imdb}"

    async def refresh(self, imdb, kind, visible):
        try:
            async with self.foreground if visible else self.background:
                self.waiting.discard(imdb)
                cfg = self.ctx.cfg.native
                if not cfg.countries or time.time() < self.retry:
                    return
                key = self.key(imdb)
                try:
                    result = {}
                    if cfg.token:
                        with suppress(RemoteError, ValueError):
                            result = await self.lookup(imdb, kind, cfg.token)
                    if not result:
                        result = await self.keyless(imdb, kind, cfg.countries)
                except (RemoteError, ValueError):
                    self.retry = time.time() + 60
                    return
                self.ctx.db.x("INSERT OR REPLACE INTO meta_cache (key, at, body) VALUES (?,?,?)",
                              (key, time.time(), json.dumps(result)))
                await asyncio.sleep(.25)
        finally:
            if self.pending.get(imdb) is asyncio.current_task():
                self.pending.pop(imdb, None)
                self.waiting.discard(imdb)

    def cached(self, imdb, kind="", visible=False):
        cfg = self.ctx.cfg.native
        if not cfg.countries or not re.fullmatch(r"tt[0-9]{5,10}", imdb or ""):
            return {}
        row = self.ctx.db.one("SELECT at, body FROM meta_cache WHERE key=?", (self.key(imdb),))
        data = json.loads(row["body"]) if row else {}
        # An outage may leave a selected title with only a name. Retry it before the weekly refresh.
        ttl = 1800 if data and not (data.get("poster") and data.get("title")) else 7 * 86400
        stale = not row or time.time() - row["at"] > ttl
        if kind and stale and time.time() >= self.retry and len(self.pending) < (220 if visible else 200):
            task = self.pending.get(imdb)
            if visible and task and imdb in self.waiting:
                # Move a queued library lookup ahead when someone opens that title.
                self.waiting.discard(imdb)
                task.cancel()
                task = None
            if task is None:
                if not visible:
                    self.waiting.add(imdb)
                self.pending[imdb] = asyncio.create_task(self.refresh(imdb, kind, visible))
        return data if set(cfg.countries).intersection(data.get("countries", [])) else {}

    def apply(self, card, visible=False):
        data = self.cached(card["key"], card["kind"], visible)
        if data:
            card["title"] = data["title"] or card["title"]
            card["art_variant"] = hashlib.sha256((data["poster"] + data["logo"]).encode()).hexdigest()[:16]

    async def display(self, cards, *, timeout=1.5):
        if not self.ctx.cfg.native.countries:
            return
        # Start with the visible cards. Large libraries continue warming after the response.
        loading = []
        for index, c in enumerate(cards):
            self.apply(c, index < 8)
            if c["key"] in self.pending:
                loading.append(c)
        tasks = [self.pending[c["key"]] for c in cards[:8] if c["key"] in self.pending]
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
            for c in loading:
                self.apply(c)
