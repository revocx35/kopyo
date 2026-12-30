import os
import shutil
import time
from pathlib import PurePosixPath

import pytest
from fakes import JPEG

from kopyo.names import episode_of, is_video, title_year


@pytest.mark.parametrize("name,want", [
    ("Fury (2014)", ("Fury", 2014)), ("Blade.Runner.2049.2017.1080p.BluRay", ("Blade Runner 2049", 2017)), ("1917 (2019)", ("1917", 2019)),
    ("2001 A Space Odyssey (1968)", ("2001 A Space Odyssey", 1968)), ("A.R.O.G (2008)", ("A R O G", 2008)), ("1883", ("1883", None)),
    ("Black Mirror", ("Black Mirror", None)), ("Dark.Winds.S01.1080p", ("Dark Winds S01", None)), ("2012", ("2012", None))])
def test_title_year(name, want):
    assert title_year(name) == want


@pytest.mark.parametrize("path,want", [
    ("Inside Job (2021) - S01E07 - Ghost Protocol (1080p x265).mkv", (1, 7, 7)), ("Season 1/Show.S01E02E03.mkv", (1, 2, 3)),
    ("Show - S01E01-E02 - Pilot.mkv", (1, 1, 2)), ("Show S01E01-02.mkv", (1, 1, 2)), ("Show.1x05.mkv", (1, 5, 5)),
    ("Season 02/05 - Name.mkv", (2, 5, 5)), ("Specials/Show S00E01.mkv", (0, 1, 1)), ("Show.S01E01-1080p.mkv", (1, 1, 1)),
    ("Show.S01E01E02E03.mkv", (1, 1, 3)), ("Show S01E01-E02-E03.mkv", (1, 1, 3)), ("Show 1920x1080.mkv", None), ("random.mkv", None), ("Show.S2024E101.mkv", None)])
def test_episode_of(path, want):
    assert episode_of(PurePosixPath(path)) == want


def test_is_video():
    assert is_video("a.mkv") and not is_video("a-sample.mkv") and not is_video("a.mkv.part") and not is_video(".a.mkv") and not is_video("a.srt")


def titles(c, kind):
    return [t for t in c.get("/api/library").json()["titles"] if t["kind"] == kind]


def test_scan_identify_home_and_progress(library, media, admin, member):
    media("movies/The Long Test (2014)/movie.mkv")
    media("movies/The Long Test (2014)/Extras/making of.mkv")
    for s, e in ((1, 1), (1, 2), (2, 1)):
        media(f"tv/Test Show/Season {s}/Test Show - S0{s}E0{e} - x.mkv")
    library.scan()
    assert [(t["key"], t["kind"]) for t in admin.get("/api/library").json()["titles"]] == [("tt0000001", "movie"), ("tt0000002", "show")]
    t = admin.get("/api/titles/tt0000002").json()
    have = [(e["season"], e["episode"]) for e in t["episodes"] if "media_id" in e]
    assert have == [(1, 1), (1, 2), (2, 1)] and len(t["episodes"]) == 6 and t["episodes"][0]["name"] == "Name 1x1"
    ids = {(e["season"], e["episode"]): e["media_id"] for e in t["episodes"] if "media_id" in e}
    assert t["next"]["episode"] == 1 and not t["next"]["started"]
    # watching: too short to count, then finished, so the next one is up, across the season break
    assert not admin.post("/api/progress", json={"media_id": ids[1, 1], "position": 3}).json()["watched"]
    assert admin.get("/api/home").json()["continue"] == []
    assert admin.post("/api/progress", json={"media_id": ids[1, 2], "position": 5.9}).json()["watched"]
    up = admin.get("/api/home").json()["continue"][0]["next"]
    assert (up["season"], up["episode"]) == (2, 1)
    assert member.get("/api/home").json()["continue"] == []          # everyone has their own progress
    admin.post("/api/watched", json={"key": "tt0000002", "watched": True})
    assert admin.get("/api/home").json()["continue"] == []
    assert admin.get("/api/titles/tt0000002").json()["next"]["finished"]
    admin.post("/api/watched", json={"key": "tt0000002", "season": 1, "watched": False})
    eps = admin.get("/api/titles/tt0000002").json()["episodes"]
    assert [e["watched"] for e in eps if "media_id" in e] == [False, False, True]


def test_unmounted_share_keeps_the_library(library, media, admin, ctx):
    p = media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    root = os.path.dirname(os.path.dirname(p))
    shutil.move(root, root + "-gone")
    library.scan()
    assert len(titles(admin, "movie")) == 1
    os.mkdir(root)                                   # an empty mount point
    library.scan()
    assert len(titles(admin, "movie")) == 1
    assert "empty" in admin.get("/api/admin/library").json()["last"]["problems"][0]
    os.rmdir(root)
    shutil.move(root + "-gone", root)
    media("movies/Other Film (2001)/o.mkv")
    os.unlink(p)
    library.scan()                                   # really deleted
    assert [m["title"] for m in titles(admin, "movie")] == ["Other Film"]


def test_unmatched_titles_and_manual_match(library, media, admin):
    media("movies/Holiday 1998/tape.mkv")
    library.scan()
    un = admin.get("/api/admin/library").json()["unmatched"]
    assert un[0]["title"] == "Holiday" and admin.get(f"/api/titles/l{un[0]['id']}").json()["in_library"]
    assert admin.post("/api/admin/library/match", json={"title_id": un[0]["id"], "imdb": "tt0000002"}).status_code == 422
    assert admin.post("/api/admin/library/match", json={"title_id": un[0]["id"], "imdb": "tt0000001"}).status_code == 200
    assert admin.get("/api/titles/tt0000001").json()["in_library"]


def test_broken_and_half_copied_files(library, media, admin, tmp_path):
    bad = tmp_path / "bad.mkv"
    bad.write_bytes(b"nothing")
    media("movies/Broken (2000)/b.mkv", bad)
    os.utime(media("movies/Fresh (2000)/f.mkv"))
    library.scan()
    assert titles(admin, "movie") == []
    assert any("b.mkv" in p for p in admin.get("/api/admin/library").json()["last"]["problems"])


def test_catalogue_down_uses_the_stored_copy(admin, world, ctx):
    assert admin.get("/api/titles/tt0000001").json()["overview"] == "<b>x</b>"      # text, the UI escapes it
    ctx.db.x("UPDATE meta_cache SET at=at-1000000")
    world.down = True
    assert admin.get("/api/titles/tt0000001").status_code == 200
    assert admin.get("/api/titles/tt0000002").status_code == 502


def test_pictures(admin, world):
    r = admin.get("/api/img/tt0000001/poster")
    assert r.content == JPEG and r.headers["content-type"] == "image/jpeg"
    n = len(world.calls)
    admin.get("/api/img/tt0000001/poster")
    assert len(world.calls) == n                                   # from disk
    assert admin.get("/api/img/tt0000002/poster").status_code == 404      # HTML is not a picture
    assert admin.get("/api/img/tt0000666/poster").status_code == 502      # redirect to an internal address refused
    assert not any("169.254" in c for c in world.calls)
    for bad in ("tt1/poster", "tt0000001/../x", "tt0000001/evil", "tt0000001/0/1"):
        assert admin.get(f"/api/img/{bad}").status_code == 404


def test_library_settings(admin, ctx, media):
    root = ctx.settings.media_roots[0]
    put = lambda *paths: admin.put("/api/admin/libraries", json={"libraries": [{"kind": "movies", "path": p} for p in paths]}).status_code
    os.symlink("/etc", f"{root}/out")
    assert put("/etc") == 422 and put(f"{root}/out") == 422 and put(f"{root}/../..") == 422 and put(root, f"{root}/movies") == 422 and put("/") == 422
    assert put(f"{root}/movies") == 200
    assert f"{root}/movies" in admin.get("/api/admin/folders", params={"path": root}).json()["folders"]
    assert admin.get("/api/admin/folders", params={"path": "/etc"}).json()["folders"] == [root]


def test_settings_keep_secrets_write_only(admin, ctx):
    put = lambda **b: admin.put("/api/admin/settings/radarr", json=b)
    assert put(url="http://radarr:7878", api_key="k" * 32).status_code == 200
    r = put(url="http://radarr:7878", quality_profile=4)
    assert r.json()["radarr"]["api_key_set"] and "k" * 32 not in r.text and ctx.cfg.radarr.api_key == "k" * 32
    assert put(url="http://other:7878").json()["radarr"]["api_key_set"] is False
    r = put(url="http://radarr:7878", api_key="bad key with $ecret")
    assert r.status_code == 422 and "$ecret" not in r.text
    assert put(nonsense=1).status_code == 422
    assert admin.put("/api/admin/settings/libraries", json={}).status_code == 404


def test_part_of_the_library_disappearing_keeps_watch_history(library, media, admin, ctx):
    p = media("movies/The Long Test (2014)/movie.mkv")
    media("movies/Other Film (2001)/o.mkv")
    library.scan()
    mid = admin.get("/api/titles/tt0000001").json()["next"]["media_id"]
    assert admin.post("/api/progress", json={"media_id": mid, "position": 5.9}).json()["watched"]
    folder = os.path.dirname(p)
    shutil.move(folder, ctx.settings.media_roots[0] + "/away")
    library.scan()
    assert not admin.get("/api/titles/tt0000001").json()["in_library"] and len(titles(admin, "movie")) == 1
    ctx.db.x("UPDATE media SET gone=1 WHERE gone>0")          # long ago: the file is forgotten, the history is not
    library.scan()
    assert ctx.db.one("SELECT COUNT(*) AS n FROM media")["n"] == 1
    shutil.move(ctx.settings.media_roots[0] + "/away", folder)
    library.scan()
    assert admin.get("/api/titles/tt0000001").json()["watched"]


def test_library_kind_change_and_loose_episodes(library, media, admin, ctx):
    media("tv/Test.Show.S01E02.1080p.mkv")
    media("tv/Test Show/Season 1/Test Show S01E01.mkv")
    library.scan()
    eps = [e for e in admin.get("/api/titles/tt0000002").json()["episodes"] if "media_id" in e]
    assert [e["episode"] for e in eps] == [1, 2] and len(titles(admin, "show")) == 1
    root = ctx.settings.media_roots[0]
    for kind in ("movies", "shows"):
        assert admin.put("/api/admin/libraries", json={"libraries": [{"kind": kind, "path": f"{root}/tv"}]}).status_code == 200
        library.scan()
        assert bool(titles(admin, "show")) == (kind == "shows") and bool(titles(admin, "movie")) == (kind == "movies")


def test_combined_files_and_next_up(library, media, admin):
    for f in ("S01E01-E02", "S01E02", "S01E03"):
        media(f"tv/Test Show/Test Show {f}.mkv")
    library.scan()
    first = admin.get("/api/titles/tt0000002").json()["next"]
    admin.post("/api/progress", json={"media_id": first["media_id"], "position": 5.9})
    assert admin.get("/api/titles/tt0000002").json()["next"]["episode"] == 3


def test_malformed_catalogue(library, media, admin, world, app):
    world.titles["tt0000003"] = {"type": "series", "name": "Odd Show", "videos": [None, 5, {"season": "x"}, {"season": 1, "episode": 1e300}, {"season": 1, "episode": 2}],
                                 "genres": "no", "moviedb_id": 1e300}
    media("tv/Odd Show/Odd Show S01E02.mkv")
    media("tv/Test Show/Test Show S01E01.mkv")
    library.scan()
    assert {s["key"] for s in titles(admin, "show")} == {"tt0000002", "tt0000003"}
    app.state.meta.prune(0, 0)
    assert app.state.ctx.db.one("SELECT COUNT(*) AS n FROM meta_cache")["n"] == 0


def test_session_limits_apply_at_once(admin, ctx):
    assert admin.put("/api/admin/settings/security", json={"session_idle_days": 1, "session_absolute_days": 2}).status_code == 200
    assert (ctx.sessions.idle_s, ctx.sessions.absolute_s) == (86400, 2 * 86400)
    ctx.db.x("UPDATE sessions SET last_seen=last_seen-120")
    before = ctx.db.one("SELECT last_seen FROM sessions")
    assert admin.get("/api/adm/activity").status_code == 200
    assert ctx.db.one("SELECT last_seen FROM sessions") == before
    assert admin.get("/api/requests").status_code == 200
    assert ctx.db.one("SELECT last_seen FROM sessions") != before


def test_late_progress_does_not_undo_newer(library, media, admin, member):
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    mid = admin.get("/api/titles/tt0000001").json()["next"]["media_id"]
    now = admin.get(f"/api/media/{mid}").json()["now"]
    tell = lambda who, position, at: who.post("/api/progress", json={"media_id": mid, "position": position, "at": at}).json()["watched"]
    row = lambda: library.lib.ctx.db.one("SELECT * FROM progress")
    mark = lambda on: admin.post("/api/watched", json={"key": "tt0000001", "watched": on})
    assert not tell(member, 3, now)
    mark(True)
    library.lib.ctx.db.x("UPDATE media SET duration=600")
    assert tell(admin, 100, now - 5) and row()["watched"]                       # late: the mark stays
    mark(False)
    tell(admin, 100, now - 5)
    assert not row()
    assert not tell(admin, 100, time.time() + 9999) and row()["position"] == 100 and row()["updated"] <= time.time()
    tell(admin, 50, time.time() - 5)
    assert row()["position"] == 100
