"""What people watched stays the same in Kopyo and Jellyfin."""
import time

import pytest
from services import KEY, FakeJellyfin

from kopyo import jellyfin
from kopyo.jellyfin import Base, Seen, decide, seen_in

DONE, NONE = Seen(True, 0, 100), Seen()
AT = lambda p, at=100: Seen(False, p, at)


@pytest.mark.parametrize("base,theirs,ours,want", [
    # the first time: combined, nothing is taken away
    (None, NONE, NONE, ""), (None, DONE, NONE, "theirs"), (None, NONE, DONE, "ours"), (None, DONE, Seen(at=500), "theirs"),
    (None, AT(50, 200), DONE, "theirs"), (None, AT(50, 50), DONE, "ours"), (None, AT(50), AT(51), ""),
    # afterwards: whoever has news
    (Base(DONE, DONE, 150), DONE, DONE, ""), (Base(AT(50), AT(50), 150), AT(90), AT(50), "theirs"), (Base(AT(50), AT(50), 150), AT(50), AT(90, 200), "ours"),
    (Base(DONE, DONE, 150), NONE, DONE, "theirs"), (Base(DONE, DONE, 150), DONE, Seen(at=200), "ours"),
    (Base(AT(50), AT(50), 150), AT(90, 300), AT(70, 200), "theirs"), (Base(AT(50), AT(50), 150), AT(90, 160), AT(70, 200), "ours"),
    # ours is gone, but nobody marked it: Jellyfin gives it back
    (Base(DONE, DONE, 150), DONE, NONE, "theirs"), (Base(DONE, DONE, 150), DONE, Seen(at=120), "theirs"),
    # begun again in Jellyfin, nowhere yet
    (Base(DONE, DONE, 150), Seen(False, 0, 200, True), DONE, ""), (Base(DONE, DONE, 150), Seen(False, 30, 200), DONE, "theirs")])
def test_decide(base, theirs, ours, want):
    assert decide(base, theirs, ours) == want


def test_reading_jellyfins_words():
    s = seen_in({"Played": False, "PlaybackPositionTicks": 905_000_000, "LastPlayedDate": "2026-12-20T20:00:00.1234567Z", "PlayCount": 1})
    assert (s.watched, s.position, int(s.at), s.opened) == (False, 90.5, 1797796800, False)
    assert seen_in({"Played": False, "PlaybackPositionTicks": 0, "PlayCount": 2}).opened
    again = seen_in({"Played": True, "PlaybackPositionTicks": 3_000_000_000, "PlayCount": 2})       # 12.4: a second time, five minutes in
    assert (again.watched, again.position) == (False, 300)
    for bad in (None, [], {}, {"Played": "x", "PlaybackPositionTicks": 0}, {"Played": False}, {"Played": False, "PlaybackPositionTicks": None}):
        assert seen_in(bad) is None
    assert seen_in({"Played": False, "PlaybackPositionTicks": -5, "LastPlayedDate": "never"}) == Seen()


@pytest.fixture()
def jf(world, monkeypatch):
    monkeypatch.setattr(jellyfin, "CALM", 0)
    j = world.hosts["jellyfin.lan"] = FakeJellyfin()
    j.movie("m1", "/data/media/movies/The Long Test (2014)/movie.mkv")                     # no IMDb id: found by its file
    j.series = [{"Id": "s1", "ProviderIds": {"Imdb": "tt0000002"}}]
    j.episode("e1", "/elsewhere/a.mkv", "s1", 1, 1)                                       # other files: found by number
    j.episode("e2", "/elsewhere/b.mkv", "s1", 1, 2)
    j.movie("mx", "/data/media/movies/Not Here (2001)/movie.mkv", "tt0000099")
    return j


@pytest.fixture()
def both(jf, library, media, admin, app, monkeypatch):
    """Connected, but only syncing when sync() is called."""
    monkeypatch.setattr(app.state.jelly, "wake", type("W", (), {"set": lambda s: None, "clear": lambda s: None, "wait": app.state.jelly.wake.wait})())
    media("movies/The Long Test (2014)/movie.mkv")
    media("tv/Test Show/Season 1/Test Show - S01E01 - x.mkv")
    media("tv/Test Show/Season 1/Test Show - S01E02 - x.mkv")
    library.scan()
    r = admin.put("/api/admin/settings/jellyfin", json={"url": "http://jellyfin.lan", "api_key": KEY})
    assert r.status_code == 200 and r.json()["jellyfin"] == {"url": "http://jellyfin.lan", "api_key_set": True}

    class B:
        @staticmethod
        def link(c=admin, uid=1, user="u1"):
            return c.put(f"/api/admin/jellyfin/links/{uid}", json={"jellyfin_user": user})

        @staticmethod
        def sync(full=True):
            if not full:
                app.state.jelly.next_full = float("inf")
            return admin.portal.call(app.state.jelly.run, full)

        @staticmethod
        def film(c=admin):
            t = c.get("/api/titles/tt0000001").json()
            return t["watched"], t["position"]

        @staticmethod
        def seen(c=admin):
            return [e["watched"] for e in c.get("/api/titles/tt0000002").json()["episodes"] if "media_id" in e]
    B.ids = {(e["season"], e["episode"]): e["media_id"] for e in admin.get("/api/titles/tt0000002").json()["episodes"] if "media_id" in e}
    assert B.link().status_code == 200
    return B


def mark(c, watched, key="tt0000001", **kw):
    assert c.post("/api/watched", json={"key": key, "watched": watched} | kw).status_code == 200


def test_first_time_combines_both(both, jf, admin):
    jf.play("u1", "m1", True)
    jf.play("u1", "e1", position=3)
    mark(admin, True, "tt0000002", season=1, episode=2)
    assert both.sync()
    assert both.film() == (True, 0) and both.seen() == [False, True]
    assert jf.data["u1", "e2"]["Played"] and not jf.data["u1", "e1"]["Played"]
    assert admin.get("/api/titles/tt0000002").json()["episodes"][0]["position"] == 3
    n = len(jf.writes)
    assert both.sync() and both.sync(False) and len(jf.writes) == n                  # nothing goes round in circles
    p = admin.get("/api/admin/jellyfin").json()
    assert p["people"][0]["matched"] == 3 and p["people"][0]["jellyfin_name"] == "Alex" and KEY not in str(p)


def test_news_travels_both_ways(both, jf, admin, ctx):
    both.sync()
    # half watched here, finished there
    ctx.db.x("UPDATE media SET duration=6000")
    admin.post("/api/progress", json={"media_id": both.ids[1, 1], "position": 1200})
    assert both.sync(False) and jf.data["u1", "e1"]["PlaybackPositionTicks"] == 1200 * 10**7
    jf.play("u1", "e1", True, date="2026-12-25T20:00:00Z")
    assert both.sync(False) and both.seen() == [True, False]
    # started again there: nothing happens until they get somewhere
    jf.play("u1", "e1", date="2026-12-26T20:00:00Z")
    assert both.sync() and both.seen() == [True, False] and not jf.data["u1", "e1"]["Played"]
    jf.play("u1", "e1", position=600, date="2026-12-26T20:00:00Z")
    assert both.sync(False) and both.seen() == [False, False]
    # marked as unwatched, once on each side
    mark(admin, True)
    assert both.sync(False) and jf.data["u1", "m1"]["Played"]
    mark(admin, False)
    assert both.sync(False) and not jf.data["u1", "m1"]["Played"] and jf.writes[-1][0] == "DELETE"
    jf.play("u1", "m1", True)
    assert both.sync() and both.film()[0]
    jf.data["u1", "m1"] = jf.BLANK
    assert both.sync(False) and both.film()[0]                   # only the full look decides about that
    assert both.sync() and both.film() == (False, 0)


def test_everyone_has_their_own_history(both, jf, admin, member):
    assert both.link(uid=2, user="u1").status_code == 409            # two people would become one
    assert both.link(uid=2, user="nobody").status_code == 422 and both.link(uid=9, user="u2").status_code == 404
    assert both.link(member, 2, "u2").status_code == 403 and member.get("/api/admin/jellyfin").status_code == 403
    jf.play("u2", "m1", True)
    both.sync()
    assert both.film(member) == (False, 0)
    assert both.link(uid=2, user="u2").status_code == 200
    both.sync()
    assert both.film(member) == (True, 0) and both.film() == (False, 0)
    assert both.link(uid=2, user="").status_code == 200              # unlinked: both keep what they have
    mark(member, False)
    both.sync()
    assert jf.data["u2", "m1"]["Played"]


def test_outage_and_what_was_watched_meanwhile(both, jf, admin):
    both.sync()
    jf.down = True
    mark(admin, True)
    assert not both.sync(False)
    assert "can't be reached" in admin.app.state.jelly.state[1]["problem"]
    assert not admin.post("/api/admin/test/jellyfin").json()["ok"] and admin.get("/api/admin/jellyfin").status_code == 502
    jf.down = False
    assert both.sync(False) or both.sync()
    both.sync()
    assert jf.data["u1", "m1"]["Played"] and admin.app.state.jelly.state[1]["problem"] == ""


def test_one_missing_person_does_not_stop_the_others(both, jf, admin, member):
    both.link(uid=2, user="u2")
    del jf.users["u1"]
    jf.play("u2", "m1", True)
    assert not both.sync() and both.film(member) == (True, 0)


def test_relinked_while_waiting(both, jf, admin, ctx):
    jf.play("u1", "m1", True)
    jf.on_list = lambda q: ctx.db.x("DELETE FROM jellyfin_links")
    both.sync()
    assert both.film() == (False, 0) and not ctx.db.q("SELECT * FROM jellyfin_state")


def test_lost_histories_come_back(both, jf, admin, ctx, monkeypatch):
    monkeypatch.setattr(jellyfin, "WIPED", (2, 0.6))
    mark(admin, True)
    mark(admin, True, "tt0000002")
    both.sync()
    jf.data.clear()                                                  # Jellyfin's database was replaced
    admin.app.state.jelly.dirty[1] = {"m1"}
    mark(admin, False)
    mark(admin, True)                                                # and somebody goes on here before anyone looked
    both.sync(False)
    both.sync()
    assert both.film()[0] and both.seen() == [True, True] and jf.data["u1", "m1"]["Played"]
    ctx.db.x("DELETE FROM progress")                                 # gone here without anybody marking it
    both.sync()
    assert both.film()[0] and both.seen() == [True, True] and jf.data["u1", "m1"]["Played"]


def test_an_unreadable_answer_is_not_unwatched(both, jf, admin):
    jf.play("u1", "m1", True)
    both.sync()
    jf.data["u1", "m1"] = None
    assert both.sync() and both.film()[0]


def test_what_happens_there_during_a_round_is_not_overwritten(both, jf, admin, ctx):
    ctx.db.x("UPDATE media SET duration=6000")
    jf.play("u1", "e1", position=600)
    both.sync()
    admin.post("/api/progress", json={"media_id": both.ids[1, 1], "position": 1200})
    jf.on_list = lambda q: jf.play("u1", "e1", position=2400, date="2099-01-01T00:00:00Z")      # just after the list was read
    both.sync()
    jf.on_list = None
    assert jf.data["u1", "e1"]["PlaybackPositionTicks"] == 2400 * 10**7
    assert admin.get("/api/titles/tt0000002").json()["episodes"][0]["position"] == 2400


@pytest.mark.parametrize("first", ["m1", "m2"])
def test_two_copies_there_agree(both, jf, admin, ctx, first):
    ctx.db.x("UPDATE media SET duration=6000")
    jf.movie("m2", "/data/media/4k/The Long Test.mkv", "tt0000001")
    jf.items.sort(key=lambda i: i["Id"] != first)
    jf.play("u1", "m1", True)
    both.sync()
    assert jf.data["u1", "m2"]["Played"]
    jf.data["u1", "m1"] = jf.BLANK                                   # one is unmarked, then the other one is watched
    jf.play("u1", "m2", True, position=900, date="2026-12-26T10:00:00Z")
    both.sync()
    assert both.film() == (False, 900) and jf.data["u1", "m1"]["PlaybackPositionTicks"] == 900 * 10**7
    jf.data["u1", "m1"] = jf.BLANK
    both.sync()
    assert both.film() == (False, 0) and not jf.data["u1", "m2"]["PlaybackPositionTicks"]


def test_a_copy_watched_while_the_other_is_written(both, jf, admin, ctx):
    ctx.db.x("UPDATE media SET duration=6000")
    jf.movie("m2", "/data/media/4k/The Long Test.mkv", "tt0000001")
    jf.play("u1", "m1", position=600)
    both.sync()
    admin.post("/api/progress", json={"media_id": admin.get("/api/titles/tt0000001").json()["next"]["media_id"], "position": 1200})
    jf.on_look = lambda item: item == "m2" and jf.play("u1", "m1", position=2400, date="2099-01-01T00:00:00Z")     # after m1 was read
    both.sync()
    jf.on_look = None
    assert jf.data["u1", "m1"]["PlaybackPositionTicks"] == 2400 * 10**7
    both.sync()
    both.sync()
    assert both.film() == (False, 2400) and jf.data["u1", "m2"]["PlaybackPositionTicks"] == 2400 * 10**7


def test_lost_and_partly_unreadable(both, jf, admin, monkeypatch):
    monkeypatch.setattr(jellyfin, "WIPED", (3, 0.9))
    mark(admin, True)
    mark(admin, True, "tt0000002")
    both.sync()
    jf.data.clear()
    jf.data["u1", "m1"] = None
    both.sync()
    assert both.film()[0] and both.seen() == [True, True] and jf.data["u1", "e1"]["Played"]


def test_server_changed_while_linking(both, jf, admin, ctx, app):
    jf.on_people = lambda: app.state.jelly.settings_changed()
    assert both.link(user="u2").status_code == 409
    assert ctx.db.one("SELECT jf_user FROM jellyfin_links")["jf_user"] == "u1"


def test_a_longer_version_there(both, jf, admin, ctx):
    ctx.db.x("UPDATE media SET duration=5400")
    jf.play("u1", "m1", position=6000)
    both.sync()
    both.sync()
    assert both.film() == (False, 5400) and not jf.writes


def test_another_server(both, jf, admin, ctx, app):
    both.sync()
    jf.server = "srv2"
    jf.play("u1", "m1", True)
    assert not both.sync() and both.film() == (False, 0)
    assert "another Jellyfin" in app.state.jelly.state[1]["problem"]
    assert both.link(user="u2").status_code == 200 and both.link().status_code == 200
    assert both.sync() and both.film()[0]
    # changed in the middle of a round: it stops
    jf.play("u1", "e1", True)
    jf.on_list = lambda q: app.state.jelly.settings_changed()
    both.sync()
    assert both.seen() == [False, False]


def test_unlinked_people_cause_no_work(both, jf, admin, member, app):
    both.sync()
    app.state.jelly.dirty[2] = {str(i) for i in range(500)}
    jf.asked.clear()
    both.sync(False)
    assert len(jf.asked) == 1 and 2 not in app.state.jelly.dirty


def test_many_items_come_in_pages(both, jf, monkeypatch):
    monkeypatch.setattr(jellyfin, "PAGE", 2)
    jf.play("u1", "e2", True)
    both.sync()
    assert both.seen() == [False, True]


def test_the_loop_does_it_by_itself(jf, library, media, admin):
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    admin.put("/api/admin/settings/jellyfin", json={"url": "http://jellyfin.lan", "api_key": KEY})
    admin.put("/api/admin/jellyfin/links/1", json={"jellyfin_user": "u1"})

    def until(fn):
        end = time.time() + 8
        while not fn() and time.time() < end:
            time.sleep(0.05)
        assert fn()
    until(lambda: admin.app.state.jelly.places)
    mark(admin, True)
    until(lambda: jf.data.get(("u1", "m1"), {}).get("Played"))
    moved = admin.put("/api/admin/settings/jellyfin", json={"url": "http://other.lan"}).json()
    assert not moved["jellyfin"]["api_key_set"]                      # the key does not go to another address
