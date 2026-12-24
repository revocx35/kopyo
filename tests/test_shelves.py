"""The home screen's rows: no lonely titles, no endless repetition, whatever the size of the library."""
from collections import Counter

import pytest

from kopyo.shelves import MAX_ROW, MIN_ROW, SHELVES, featured, recent_count, rows, shelves_of, similar

GENRES = ["Action", "Adventure", "Animation", "Comedy", "Crime", "Drama", "Horror", "Sci-Fi", "Thriller", "Western", "Unheard of"]


def card(i, genres, kind="movie", rating="7.0", **kw):
    return {"key": f"tt{i:07}", "imdb": f"tt{i:07}", "kind": kind, "title": f"T{i}", "rating": rating, "genres": genres, "overview": "x", "seen": False} | kw


def some(n):
    return [card(i, [GENRES[i % 11], GENRES[i * 7 % 11], "Drama"], "show" if i % 5 < 2 else "movie", f"{5 + i % 5}.1") for i in range(n)]


@pytest.mark.parametrize("n", [0, 1, 4, 12, 25, 80, 1000])
def test_rows_at_every_size(n):
    out = rows(some(n), day=3)
    shown = Counter(c["key"] for r in out for c in r["titles"])
    assert all(MIN_ROW <= len(r["titles"]) <= MAX_ROW and r["count"] >= len(r["titles"]) for r in out)
    assert max(shown.values(), default=0) <= 2
    assert len({r["name"] for r in out}) == len(out)
    assert bool(out) == (n >= 12)
    if n == 1000:
        assert {"Drama movies", "Drama shows"} <= {r["name"] for r in out}
        assert all(c["kind"] == r["kind"] for r in out if r["kind"] for c in r["titles"])


def test_neighbours_share_a_shelf():
    assert shelves_of(card(1, ["Action", "Adventure", "Science Fiction", "Nonsense"])) == ["action", "scifi"]
    words = [w for _n, ws in SHELVES.values() for w in ws]
    assert len(words) == len(set(words)) and all(w == w.lower() for w in words)


def test_order_changes_daily_and_seen_ones_come_last():
    films = [card(i, ["Horror"]) for i in range(20)]
    a, b, again = ([c["key"] for c in rows(films, d)[0]["titles"]] for d in (1, 2, 1))
    assert a == again != b
    films[3]["seen"] = True
    assert rows(films, 1)[0]["titles"][-1]["key"] == films[3]["key"]


def test_featured_and_recent():
    films = [card(i, ["Drama"]) for i in range(10)]
    films[0]["overview"], films[1]["seen"], films[2]["imdb"] = "", True, ""
    top = [c["key"] for c in featured(films, {films[3]["key"]})]
    assert top[:3] == [films[i]["key"] for i in (4, 5, 6)] and len(top) == 6
    assert featured(films[:1], set()) == films[:1] and featured([], set()) == []
    assert [recent_count(n) for n in (0, 5, 12, 25, 1000)] == [0, 5, 8, 10, 20]


def test_similar_shares_genres():
    a, near, far, other = card(1, ["Crime", "Drama"]), card(2, ["Crime", "Drama"]), card(3, ["Drama", "Romance", "War"]), card(4, ["Comedy"])
    assert [c["key"] for c in similar(a, [other, far, near, a])] == [near["key"], far["key"]]


def test_home_library_and_similar(library, media, admin, member, client):
    media("movies/The Long Test (2014)/movie.mkv")
    media("movies/Holiday 1998/tape.mkv")
    media("tv/Test Show/Season 1/Test Show - S01E01 - x.mkv")
    library.scan()
    h = admin.get("/api/home").json()
    assert h["total"] == len(h["recent"]) == 3 and h["rows"] == [] and h["featured"][0]["key"] == "tt0000001" and h["featured"][0]["next"]["media_id"]
    lib = admin.get("/api/library").json()
    assert [t["shelves"] for t in lib["titles"]] == [[], ["action"], ["drama"]] and lib["shelves"]["action"] == "Action and adventure"
    assert not any("overview" in t or "folder" in t for t in lib["titles"])
    admin.post("/api/watched", json={"key": "tt0000001", "watched": True})
    seen = lambda c: [t["key"] for t in c.get("/api/library").json()["titles"] if t["seen"]]
    assert seen(admin) == ["tt0000001"] and seen(member) == []           # everyone has their own
    assert member.get("/api/titles/tt0000001/similar").json() == {"titles": []}
    assert member.get("/api/titles/evil/similar").status_code == 404
    assert client().get("/api/library").status_code == 401 and client().get("/api/titles/tt0000001/similar").status_code == 401


def test_missing_details_are_fetched(library, media, admin, world, ctx):
    full = world.titles["tt0000001"]
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    genres = lambda: admin.get("/api/library").json()["titles"][0]["genres"]
    assert genres() == full["genres"]
    # a title stored without them, as older versions did, gets them at the next scan, unless the catalogue is away
    ctx.db.x("UPDATE titles SET info='{}'")
    ctx.db.x("DELETE FROM meta_cache")
    library.lib._described.clear()
    world.down = True
    library.scan()
    assert genres() == []
    world.down = False
    library.scan()
    assert genres() == full["genres"] and admin.get("/api/home").json()["recent"][0]["rating"] == "7.6"
    # nothing to be had: asked once, not at every scan
    ctx.db.x("UPDATE titles SET info='{}'")
    ctx.db.x("DELETE FROM meta_cache")
    library.lib._described.clear()
    full["genres"] = []
    library.scan()
    n = len(world.calls)
    library.scan()
    assert len(world.calls) == n
