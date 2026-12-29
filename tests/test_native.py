import httpx
from fakes import JPEG

SETTINGS = "/api/admin/settings/native"


def provider(r):
    assert r.headers["Authorization"] == "Bearer example-token"
    if r.url.path.endswith("authentication"):
        return httpx.Response(200, json={"success": True})
    if "/find/" in r.url.path:
        group = "movie" if r.url.path.endswith("1") else "tv"
        return httpx.Response(200, json={group + "_results": [{"id": 42, "original_language": "tr"}]})
    images = {"posters": [{"iso_639_1": "en", "file_path": "/wrong.jpg"}, {"iso_639_1": "tr", "file_path": "/yerli.jpg"}],
              "logos": [{"iso_639_1": "tr", "file_path": "/logo.png"}]}
    if "/tv/" in r.url.path:
        images["logos"][0]["file_path"] = "/series.png"
    return httpx.Response(200, json={"origin_country": ["TR"], "original_title": "Organize İşler",
                                     "original_name": "Karun Hazinesi", "images": images})


def test_native_titles(admin, member, world, library, media):
    world.hosts["api.themoviedb.org"] = provider
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    assert member.put(SETTINGS, json={"countries": ["TR"]}).status_code == 403
    r = admin.put(SETTINGS, json={"countries": ["TR", "DE"], "token": "example-token"})
    assert r.json()["native"]["token_set"] and "example-token" not in r.text
    for url in ["/api/search?q=test", "/api/discover", "/api/library"]:
        card = member.get(url).json()["titles"][0]
        assert card["title"] == "Organize İşler" and card["art_variant"]
    assert member.get("/api/home").json()["recent"][0]["title"] == "Organize İşler"
    assert member.get("/api/titles/tt0000002").json()["title"] == "Karun Hazinesi"
    assert admin.put(SETTINGS, json={"countries": ["DE"]}).is_success
    assert member.get("/api/library").json()["titles"][0]["title"] == "The Long Test"
    assert not any("example-token" in url for url in world.calls)


def test_native_art(admin, world):
    world.hosts["api.themoviedb.org"] = provider

    def image(r):
        assert "authorization" not in r.headers
        return httpx.Response(200, content=JPEG + r.url.path.encode())

    world.hosts["image.tmdb.org"] = image
    assert admin.put(SETTINGS, json={"countries": ["TR"], "token": "example-token"}).is_success
    admin.get("/api/search?q=test")
    assert admin.get("/api/img/tt0000001/poster").content.endswith(b"/yerli.jpg")
    assert admin.get("/api/img/tt0000001/logo").content.endswith(b"/logo.png")
    world.hosts["image.tmdb.org"] = lambda r: httpx.Response(404)
    assert admin.get("/api/img/tt0000002/logo").status_code == 404
    assert admin.put(SETTINGS, json={"countries": []}).is_success
    assert admin.get("/api/img/tt0000001/poster").content == JPEG


def test_native_failure(admin, world):
    assert admin.put(SETTINGS, json={"token": "bad"}).status_code == 422
    world.hosts["api.themoviedb.org"] = provider
    assert admin.put(SETTINGS, json={"countries": ["TR"], "token": "example-token"}).is_success
    world.hosts["api.themoviedb.org"] = lambda r: httpx.Response(503)
    assert admin.get("/api/search?q=long").json()["titles"][0]["title"] == "The Long Test"


def test_keyless_movie(admin, world):
    world.titles["tt0000001"]["country"] = "Turkey"

    def wiki(r):
        assert "authorization" not in r.headers
        if r.url.params["action"] == "query":
            return httpx.Response(200, json={"query": {"search": [{"title": "Q1"}]}})
        claims = {k: [{"mainsnak": {"datavalue": {"value": v}}}] for k, v in
                  [("P345", "tt0000001"), ("P1476", {"text": "Organize İşler", "language": "tr"})]}
        return httpx.Response(200, json={"entities": {"Q1": {"claims": claims, "sitelinks": {"trwiki": {"title": "Film"}}}}})

    world.hosts["www.wikidata.org"] = wiki
    poster = {"width": 480, "height": 690, "source": "https://upload.wikimedia.org/wikipedia/tr/a/film.jpg"}
    world.hosts["tr.wikipedia.org"] = lambda r: httpx.Response(200, json={"wikibase_item": "Q1", "originalimage": poster})
    def poster_response(r):
        assert "github.com/revocx35/kopyo" in r.headers["user-agent"]
        return httpx.Response(200, content=JPEG + b"tr")

    world.hosts["upload.wikimedia.org"] = poster_response
    assert admin.put(SETTINGS, json={"countries": ["DE"]}).is_success
    assert admin.get("/api/search?q=long").json()["titles"][0]["title"] == "The Long Test"
    assert admin.put(SETTINGS, json={"countries": ["TR"]}).is_success
    assert admin.get("/api/search?q=long").json()["titles"][0]["title"] == "Organize İşler"
    assert admin.get("/api/img/tt0000001/poster").content == JPEG + b"tr"
    assert admin.get("/api/img/tt0000001/logo").status_code == 404
    assert not any("themoviedb.org" in url for url in world.calls)


def test_native_poster_outage(admin, world):
    world.hosts["api.themoviedb.org"] = provider
    world.hosts["image.tmdb.org"] = lambda r: httpx.Response(403)
    assert admin.put(SETTINGS, json={"countries": ["TR"], "token": "example-token"}).is_success
    admin.get("/api/search?q=long")
    fallback = admin.get("/api/img/tt0000001/poster")
    assert fallback.content == JPEG and fallback.headers["cache-control"] == "private, max-age=300"


def test_keyless_show_and_token_removal(admin, world):
    world.titles["tt0000002"]["country"] = "Germany, Türkiye"
    world.hosts["api.themoviedb.org"] = provider
    assert admin.put(SETTINGS, json={"countries": ["TR"], "token": "example-token"}).is_success
    assert admin.get("/api/titles/tt0000002").json()["title"] == "Karun Hazinesi"
    assert not admin.put(SETTINGS, json={"token": ""}).json()["native"]["token_set"]
    data = {"name": "Organize İşler: Karun Hazinesi", "externals": {"imdb": "tt0000002"},
            "image": {"original": "https://static.tvmaze.com/uploads/images/test.jpg"}}
    world.hosts["api.tvmaze.com"] = lambda r: httpx.Response(200, json=data)
    world.hosts["static.tvmaze.com"] = lambda r: httpx.Response(200, content=JPEG)
    assert admin.get("/api/titles/tt0000002").json()["title"] == data["name"]
    assert admin.get("/api/img/tt0000002/poster").content == JPEG
