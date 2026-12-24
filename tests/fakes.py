"""Stand-ins for the outside world, as one httpx transport."""
import json

import httpx

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 100


class World:
    def __init__(self):
        self.down = False
        self.calls = []
        self.hosts = {}                 # host -> handler(request) for Radarr & co.
        self.titles = {
            "tt0000001": {"type": "movie", "name": "The Long Test", "releaseInfo": "2014", "moviedb_id": 111, "imdbRating": "7.6",
                          "genres": ["Action"], "runtime": "134 min", "description": "<b>x</b>"},
            "tt0000002": {"type": "series", "name": "Test Show", "releaseInfo": "2021-", "tvdb_id": 222, "imdbRating": "8.0", "genres": ["Drama"],
                          "videos": [{"season": s, "episode": e, "name": f"Name {s}x{e}", "firstAired": "2021-01-01T00:00:00Z"}
                                     for s in (1, 2) for e in (1, 2, 3)] + [{"season": 0, "episode": 1, "name": "Special"}]}}

    def __call__(self, r: httpx.Request) -> httpx.Response:
        self.calls.append(str(r.url))
        if r.url.host in self.hosts:
            return self.hosts[r.url.host](r)
        if self.down:
            raise httpx.ConnectError("down")
        p = r.url.path
        if r.url.host == "v3-cinemeta.strem.io":
            if p.startswith("/meta/"):
                _, _, kind, f = p.split("/")
                t = self.titles.get(f.removesuffix(".json"))
                if t and t["type"] == "series" and kind == "movie":       # what the real one does
                    t = {"type": "movie", "name": "Mirror"}
                ok = t and t["type"] == kind
                return httpx.Response(200, json={"meta": {"id": f[:-5], "imdb_id": f[:-5]} | t} if ok else {})
            if "search=" in p:
                q = p.split("search=")[1].removesuffix(".json").lower()
                kind = p.split("/")[2]
                # like the real one: no genres, rating or text
                return httpx.Response(200, json={"metas": [{"id": k, "imdb_id": k} | {x: t[x] for x in ("type", "name", "releaseInfo") if x in t} for k, t in self.titles.items()
                                                           if t["type"] == kind and q in t["name"].lower()]})
            if p.startswith("/catalog/"):
                return httpx.Response(307, headers={"location": f"https://cinemeta-catalogs.strem.io{p}"})
        if r.url.host == "cinemeta-catalogs.strem.io":
            kind = p.split("/")[2]
            return httpx.Response(200, json={"metas": [{"id": k, "imdb_id": k} | t for k, t in self.titles.items() if t["type"] == kind]})
        if r.url.host == "images.metahub.space":
            if "evil" in p or "tt0000666" in p:
                return httpx.Response(302, headers={"location": "https://169.254.169.254/x"})
            if "tt0000002" in p:
                return httpx.Response(200, content=b"<html>not a picture</html>")
            return httpx.Response(200, content=JPEG)
        return httpx.Response(404)

    @property
    def transport(self):
        return httpx.MockTransport(self)


def body(r):
    return json.loads(r.content)
