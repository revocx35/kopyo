"""Radarr, Sonarr, qBittorrent and telerouter as small in-memory services for the fake World."""
import json
import re
from urllib.parse import parse_qs

import httpx

J = lambda v, code=200: httpx.Response(code, json=v)
KEY = "k" * 32


class FakeArr:
    def __init__(self, kind, root):
        self.kind, self.root = kind, root            # root: the folder as this service sees it
        self.items, self.queue, self.commands, self.dropped, self.episodes = {}, [], [], [], {}
        self.refuse = self.down = False

    def __call__(self, r):
        if self.down:
            raise httpx.ConnectError("down")
        if r.headers.get("x-api-key") != KEY:
            return J({"message": "no"}, 401)
        p, q = r.url.path.removeprefix("/api/v3"), dict(r.url.params)
        body = json.loads(r.content) if r.content else None
        movie = self.kind == "movie"
        what = "/movie" if movie else "/series"
        if p == "/system/status":
            return J({"appName": "Radarr" if movie else "Sonarr", "version": "6.0"})
        if p == "/qualityprofile":
            return J([{"id": 4, "name": "HD-1080p"}])
        if p == "/rootfolder":
            return J([{"path": self.root + "/"}])
        if p.startswith(what + "/lookup"):
            if self.refuse:
                return J([])
            hit = {"title": "X", "imdbId": "tt0000001", "tmdbId": 111} if movie else \
                {"title": "Test Show", "imdbId": "tt0000002", "tvdbId": 222, "seasons": [{"seasonNumber": n, "monitored": True} for n in (0, 1, 2)]}
            return J(hit if p.endswith("/tmdb") else [hit])
        if p == what and r.method == "GET":
            return J(list(self.items.values()))
        if p == what:
            i = len(self.items) + 1
            name = "The Long Test (2014)" if movie else "Test Show"
            self.items[i] = body | {"id": i, "path": f"{self.root}/{name}", "hasFile": False, "isAvailable": True, "statistics": {"episodeFileCount": 0}}
            if not movie:
                self.episodes[i] = [{"id": 100 * s + e, "seasonNumber": s, "episodeNumber": e, "monitored": True, "hasFile": False,
                                     "airDateUtc": "2021-01-01T00:00:00Z" if (s, e) != (2, 3) else "2999-01-01T00:00:00Z"} for s in (1, 2) for e in (1, 2, 3)]
            return J(self.items[i], 201)
        if m := re.match(rf"^{what}/(\d+)$", p):
            i = int(m.group(1))
            if i not in self.items:
                return J({"message": "NotFound"}, 404)
            if r.method == "DELETE":
                return J(self.items.pop(i))
            if r.method == "PUT":
                self.items[i] = body
            return J(self.items[i])
        if p == "/episode":
            return J(self.episodes[int(q["seriesId"])])
        if p == "/episode/monitor":
            for e in (e for es in self.episodes.values() for e in es):
                if e["id"] in body["episodeIds"]:
                    e["monitored"] = body["monitored"]
            return J([])
        if p == "/queue/details":
            return J(self.queue)
        if m := re.match(r"^/queue/(\d+)$", p):
            hit = [x for x in self.queue if x["id"] == int(m.group(1))]
            if not hit:
                return J({"message": "NotFound"}, 404)
            self.queue = [x for x in self.queue if x not in hit]
            self.dropped.append(int(m.group(1)))
            return J({})
        if p == "/command":
            self.commands.append(body["name"])
            return J({"id": 1}, 201)
        return J({"message": "NotFound"}, 404)


class FakeQbit:
    def __init__(self):
        self.torrents, self.calls, self.sid, self.v4 = {}, [], "S1", False
        self.hashes, self.down = [], False

    def __call__(self, r):
        if self.down:
            raise httpx.ConnectError("down")
        p = r.url.path.removeprefix("/api/v2")
        if p == "/auth/login":
            ok = parse_qs(r.content.decode()) == {"username": ["me"], "password": ["pw"]}
            return httpx.Response(200, text="Ok." if ok else "Fails.", headers={"set-cookie": f"SID={self.sid}; path=/"} if ok else {})
        if f"SID={self.sid}" not in r.headers.get("cookie", ""):
            return httpx.Response(403)
        if p == "/app/version":
            return httpx.Response(200, text="v5.1.2")
        if p == "/torrents/info":
            return J([{"hash": h} | t for h, t in self.torrents.items() if h in r.url.params["hashes"].split("|")])
        verb = p.rsplit("/", 1)[1]
        if verb in (("stop", "start") if self.v4 else ("pause", "resume")):
            return httpx.Response(404)
        self.calls.append(verb)
        if verb in ("stop", "pause"):
            self.hashes.append(parse_qs(r.content.decode())["hashes"][0])
        return httpx.Response(200)


class FakeTelerouter:
    def __init__(self):
        self.created, self.closed, self.state, self.turns = [], [], "working", 0
        self.machines = [{"id": "a1", "name": "agents"}]

    def __call__(self, r):
        p = r.url.path
        if r.headers.get("authorization") != "Bearer trm_" + "x" * 30:
            return J({"detail": "no"}, 401)
        if p == "/v1/machines":
            return J({"machines": self.machines})
        if p == "/v1/sessions" and r.method == "GET":
            return J({"sessions": [{"id": f"s_{i}", "name": b["name"], "state": self.state} for i, b in enumerate(self.created, 1) if f"s_{i}" not in self.closed]})
        if p == "/v1/sessions":
            self.created.append(json.loads(r.content))
            return J({"id": f"s_{len(self.created)}", "name": "x", "machine": "agents", "folder": "f", "state": "working", "turns": 0})
        if r.method == "DELETE":
            self.closed.append(p.rsplit("/", 1)[1])
        return J({"id": p.split("/")[3], "state": self.state, "turns": self.turns, "reply": "hm"})


class FakeJellyfin:
    """People and items; what each person watched is data[(user, item)] in Jellyfin's own words."""

    def __init__(self):
        self.BLANK = {"PlaybackPositionTicks": 0, "PlayCount": 0, "Played": False}
        self.server = "srv1"
        self.users = {"u1": "Alex", "u2": "Deniz"}
        self.items, self.series, self.data, self.writes, self.asked = [], [], {}, [], []
        self.down, self.on_list, self.on_look, self.on_people = False, None, None, None

    def movie(self, iid, path, imdb=""):
        self.items.append({"Id": iid, "Type": "Movie", "Path": path, "ProviderIds": {"Imdb": imdb} if imdb else {}})

    def episode(self, iid, path, series, s, e):
        self.items.append({"Id": iid, "Type": "Episode", "Path": path, "SeriesId": series, "ParentIndexNumber": s, "IndexNumber": e})

    def play(self, user, item, played=False, position=0, date="2026-12-20T20:00:00.0000000Z", count=1):
        self.data[user, item] = {"PlaybackPositionTicks": int(position * 1e7), "PlayCount": count, "Played": played} | ({"LastPlayedDate": date} if date else {})

    def __call__(self, r):
        if self.down:
            raise httpx.ConnectError("down")
        if r.headers.get("authorization") != f'MediaBrowser Token="{KEY}"':
            return httpx.Response(401)
        p, q = r.url.path, dict(r.url.params)
        if p == "/System/Info/Public":
            return J({"Id": self.server})
        if p == "/System/Info":
            return J({"ProductName": "Jellyfin Server", "Version": "12.4.0"})
        if p == "/Users" and self.on_people:
            self.on_people()
        if p == "/Users":
            return J([{"Id": i, "Name": n} for i, n in self.users.items()])
        user = q["userId"]
        if user not in self.users:
            return J({}, 404)
        if p == "/Items":
            self.asked.append(q)
            if q["includeItemTypes"] == "Series":
                rows = self.series
            else:
                rows = [i | {"UserData": self.data.get((user, i["Id"]), self.BLANK)} for i in self.items]
                if "ids" in q:
                    rows = [i for i in rows if i["Id"] in q["ids"].split(",")]
                if q.get("sortBy") == "DatePlayed":
                    rows.sort(key=lambda i: i["UserData"].get("LastPlayedDate", ""), reverse=True)
            at = int(q.get("startIndex", 0))
            out = J({"Items": rows[at:at + int(q.get("limit", 10**6))]})
            if self.on_list:
                self.on_list(q)
            return out
        item = p.split("/")[2]
        if not any(i["Id"] == item for i in self.items):
            return J({}, 404)
        if r.method == "GET":
            out = J(self.data.get((user, item), self.BLANK))
            if self.on_look:
                self.on_look(item)
            return out
        self.writes.append((r.method, p, user))
        if p.startswith("/UserPlayedItems/"):
            if r.method == "DELETE":
                self.data[user, item] = self.BLANK
            else:
                self.play(user, item, True, date=q["datePlayed"])
        else:
            self.data[user, item] = self.data.get((user, item), self.BLANK) | json.loads(r.content)
        return J(self.data[user, item])
