import asyncio
import os
import random
import subprocess
import time

import httpx
import pytest

from kopyo.subfetch import align, drop_ours, fits, group_of, publish, score, source_of, to_srt
from kopyo.subs import Subs, cues

MOVIE, SHOW = "tt0000001", "tt0000002"


def make(starts, text="line"):
    return [[t, t + 1.5, f"{text} {i}"] for i, t in enumerate(starts)]


class Service:
    """opensubtitles-v3 and its download host."""

    def __init__(self):
        self.lists, self.files, self.calls, self.down = {}, {}, [], False

    def add(self, what, lang, cs, name="x.srt", **kw):
        n = len(self.files) + 1
        self.files[str(n)] = to_srt(cs).encode() if isinstance(cs, list) else cs
        self.lists.setdefault(what, []).append({"id": str(n), "lang": lang, "url": f"https://subs5.strem.io/file/{n}", "subtitleFileName": name,
                                                "movieReleaseName": name, "fpsMilli": 24000} | kw)

    def __call__(self, r):
        self.calls.append(r.url.path)
        if self.down:
            raise httpx.ConnectError("down")
        if r.url.host == "subs5.strem.io":
            return httpx.Response(200, content=self.files[r.url.path.rsplit("/", 1)[1]])
        return httpx.Response(200, json={"subtitles": self.lists.get(r.url.path.removeprefix("/subtitles/").removesuffix(".json"), [])})


@pytest.fixture()
def service(world):
    s = Service()
    world.hosts |= {"opensubtitles-v3.strem.io": s, "subs5.strem.io": s}
    return s


def wait(fn, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if v := fn():
            return v
        time.sleep(0.05)
    raise AssertionError("did not happen")


def langs(c, key):
    return {x["lang"]: x for x in c.get(f"/api/titles/{key}/subtitles").json()["languages"]}


def test_every_file_gets_the_chosen_languages(library, media, admin, service, ctx):
    good = make([1, 2, 3])
    for e in (1, 2):
        service.add(f"series/{SHOW}:1:{e}", "tur", good, "Test.Show.WEB.srt")
    service.add(f"movie/{MOVIE}", "tur", good)
    assert admin.put("/api/admin/settings/subtitles", json={"languages": ["en", "tr"]}).status_code == 200
    media("movies/The Long Test (2014)/movie.mkv")
    for e in (1, 2):
        media(f"tv/Test Show/Test Show S01E0{e}.mkv")
    library.scan()
    wait(lambda: langs(admin, SHOW)["tr"]["have"] == 2 and langs(admin, MOVIE)["tr"]["have"] == 1)
    assert langs(admin, SHOW)["en"]["have"] == 2                    # already inside the video: nothing fetched
    mid = admin.get(f"/api/titles/{MOVIE}").json()["next"]["media_id"]
    tr = next(s for s in admin.get(f"/api/media/{mid}").json()["subtitles"] if s["lang"] == "tr")
    assert admin.get(f"/api/media/{mid}/subtitles/{tr['ref']}").json()["cues"][0] == [1.0, 2.5, "line 0"]
    assert admin.get("/api/admin/subtitles").json()["languages"][1] == {"lang": "tr", "total": 3, "have": 3, "working": 0, "none": 0}
    assert not any("tt0000002:1:1" in str(c) for c in service.calls if "eng" in c)
    # the setting is about languages, not about who asks: a file that is replaced gets a fresh one
    before = len(service.calls)
    p = ctx.db.one("SELECT path FROM media WHERE id=?", (mid,))["path"]
    with open(p, "ab") as f:
        f.write(b"\0" * 100)
    os.utime(p, (time.time() - 50, time.time() - 50))
    library.scan()
    wait(lambda: len(service.calls) > before and langs(admin, MOVIE)["tr"]["have"] == 1)


def test_whole_show_on_request(library, media, admin, member, service):
    admin.put("/api/admin/settings/subtitles", json={"languages": [], "auto": False})
    for s, e in ((1, 1), (1, 2), (2, 1)):
        media(f"tv/Test Show/Test Show S0{s}E0{e}.mkv")
        if (s, e) != (1, 2):
            service.add(f"series/{SHOW}:{s}:{e}", "ger", make([1, 2]))
    library.scan()
    assert service.calls == []
    assert member.post(f"/api/titles/{SHOW}/subtitles", json={"languages": ["xx"]}).status_code == 422
    assert member.post("/api/titles/tt0000009/subtitles", json={"languages": ["de"]}).status_code == 404
    r = member.post(f"/api/titles/{SHOW}/subtitles", json={"languages": ["de"]})
    assert r.json()["queued"] == 3
    de = wait(lambda: (x := langs(member, SHOW).get("de")) and x["have"] == 2 and x["none"] == 1 and x)
    assert de["total"] == 3 and de["working"] == 0
    # always the whole show, also for an older app that names a season
    assert member.post(f"/api/titles/{SHOW}/subtitles", json={"languages": ["fr"], "season": 2}).json()["queued"] == 3


def test_wrong_one_is_replaced(library, media, admin, service):
    service.add(f"movie/{MOVIE}", "tur", make([1, 2], "first"))
    service.add(f"movie/{MOVIE}", "tur", make([1, 2], "second"))
    admin.put("/api/admin/settings/subtitles", json={"languages": ["tr"], "beside_media": True})
    p = media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    mid = admin.get(f"/api/titles/{MOVIE}").json()["next"]["media_id"]

    def shown(word):
        tr = [s for s in admin.get(f"/api/media/{mid}").json()["subtitles"] if s["lang"] == "tr"]
        return tr and word in admin.get(f"/api/media/{mid}/subtitles/{tr[0]['ref']}").text and tr[0]["ref"]
    ref = wait(lambda: shown("first"))
    assert os.path.exists(p[:-4] + ".tr.srt")                       # next to the video, as asked
    assert admin.post(f"/api/media/{mid}/subtitles/{ref}/another").status_code == 200
    wait(lambda: shown("second"))
    assert admin.post(f"/api/media/{mid}/subtitles/e2/another").status_code == 409


def test_service_down_is_not_the_end(library, media, admin, service, app):
    service.down = True
    admin.put("/api/admin/settings/subtitles", json={"languages": ["tr"]})
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    wait(lambda: admin.get("/api/admin/subtitles").json()["trouble"])
    assert langs(admin, MOVIE)["tr"]["working"] == 1
    service.down = False
    service.add(f"movie/{MOVIE}", "tur", make([1, 2]))
    assert admin.post("/api/admin/subtitles/fill").status_code == 200
    wait(lambda: langs(admin, MOVIE)["tr"]["have"] == 1)


def test_downloads_only_from_the_known_hosts(library, media, admin, service, world):
    service.add(f"movie/{MOVIE}", "tur", make([1]), url="https://169.254.169.254/latest")
    admin.put("/api/admin/settings/subtitles", json={"languages": ["tr"]})
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    wait(lambda: admin.get("/api/admin/subtitles").json()["trouble"] or langs(admin, MOVIE)["tr"]["none"])
    assert not any("169.254" in c for c in world.calls)


def test_timing_is_corrected_against_the_video(library, media, admin, service, tmp_path):
    """The video has an English track; the Turkish subtitle was made for a 25 fps version and starts 7 s late."""
    r = random.Random(4)
    t, starts = 5.0, []
    while t < 290:
        starts.append(round(t, 2))
        t += r.uniform(2.2, 9)
    (tmp_path / "en.srt").write_text(to_srt(make(starts)))
    f = tmp_path / "long.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=24:d=300", "-i", str(tmp_path / "en.srt"), "-map", "0", "-map", "1", "-c:v", "libx264",
                    "-preset", "ultrafast", "-c:s", "srt", "-metadata:s:s:0", "language=eng", str(f)], check=True)
    ratio = 23.976 / 25
    service.add(f"movie/{MOVIE}", "tur", make([s * ratio + 7 + r.uniform(-.1, .1) for s in starts]), "The.Long.Test.srt")
    admin.put("/api/admin/settings/subtitles", json={"languages": ["tr"]})
    media("movies/The Long Test (2014)/movie.mkv", f)
    library.scan()
    wait(lambda: langs(admin, MOVIE)["tr"]["have"] == 1)
    mid = admin.get(f"/api/titles/{MOVIE}").json()["next"]["media_id"]
    tr = next(s for s in admin.get(f"/api/media/{mid}").json()["subtitles"] if s["lang"] == "tr")
    got = admin.get(f"/api/media/{mid}/subtitles/{tr['ref']}").json()["cues"]
    assert len(got) == len(starts) and max(abs(c[0] - s) for c, s in zip(got, starts, strict=True)) < 0.45


def test_choosing_a_release():
    ours = "Fury.2014.2160p.BDRemux.x265-NAHOM.mkv"
    c = lambda n, fps=23.976: {"file": n, "release": n, "group": "", "fps": fps}
    names = ["Fury.2014.1080p.WEB-DL-RARBG.srt", "Fury.2014.720p.BluRay.x264-SPARKS.srt", "Fury.HDTV.srt", "Fury.srt"]
    assert max(names, key=lambda n: score(c(n), ours, 23.976, False)) == names[1]
    assert score(c("Fury Fragman.srt"), ours, 24, False) < 0 and score(c("Fury.BluRay.FORCED.srt"), ours, 24, False) < 0
    assert score(c("Fury.BluRay.SDH.srt"), ours, 24, True) > score(c("Fury.BluRay.srt"), ours, 24, True)
    assert source_of("Show (1080p NF WEB-DL x265 t3nzin)") == "web" and group_of("A.B-GRP.mkv") == "grp" and source_of("The Websters") == ""


def test_checks():
    whole = make(range(10, 2600, 4))
    assert fits(whole, 2700) and not fits(whole[:20], 2700) and not fits(make(range(10, 5400, 4)), 2700) and not fits(make(range(10, 600, 4)), 2700)
    r = random.Random(1)
    ref, other = sorted(r.uniform(0, 900) for _ in range(250)), sorted(r.uniform(0, 900) for _ in range(250))
    assert align(make(ref), make(other))[2] < 0.5
    ratio, shift, agree = align(make(ref), make([t - 3 for t in ref]))
    assert ratio == 1 and shift == pytest.approx(3, abs=0.11) and agree > 0.9
    assert cues(to_srt(whole)) == [[float(a), float(b), t] for a, b, t in whole]


def test_broken_candidates_do_not_hold_up_others(library, media, admin, service, ctx):
    service.add(f"movie/{MOVIE}", "tur", b"x" * 4_000_000)
    service.add(f"movie/{MOVIE}", "tur", make([1]), url="https://[bad")
    service.add(f"movie/{MOVIE}", "tur", "1\n00:00:01,000 --> 00:00:02,000\nışık ağır\n".encode("cp1254"))
    service.lists[f"series/{SHOW}:1:1"] = "nonsense"
    service.add(f"series/{SHOW}:1:2", "tur", make([1, 2]))
    media("movies/The Long Test (2014)/movie.mkv")
    for e in (1, 2):
        media(f"tv/Test Show/Test Show S01E0{e}.mkv")
    admin.put("/api/admin/settings/subtitles", json={"languages": ["tr"]})
    library.scan()
    wait(lambda: langs(admin, SHOW)["tr"]["have"] == 1 and langs(admin, MOVIE)["tr"]["have"] == 1)
    mid = admin.get(f"/api/titles/{MOVIE}").json()["next"]["media_id"]
    tr = next(s for s in admin.get(f"/api/media/{mid}").json()["subtitles"] if s["lang"] == "tr")
    assert "ışık ağır" in admin.get(f"/api/media/{mid}/subtitles/{tr['ref']}").json()["cues"][0][2]


def test_packed_bombs(library, media, admin, service):
    import gzip
    bomb = httpx.Response(200, content=b"")
    bomb.headers["content-encoding"] = "gzip"
    data = gzip.compress(b"\0" * 50_000_000)

    class Raw(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield data
    normal = Service.__call__
    service.__class__ = type("Packed", (Service,), {"__call__": lambda s, r: httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Raw())
                                                    if r.url.host == "subs5.strem.io" else normal(s, r)})
    service.add(f"movie/{MOVIE}", "tur", make([1]))
    admin.put("/api/admin/settings/subtitles", json={"languages": ["tr"]})
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    assert wait(lambda: langs(admin, MOVIE)["tr"]["none"]) == 1


def test_disabled_language_does_not_block(library, media, admin, app, ctx):
    app.state.fetcher._task.cancel()
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    mid = ctx.db.one("SELECT id FROM media")["id"]
    ctx.cfg.subtitles.languages = ["tr"]
    for code in ("de", "fr", "tr"):
        app.state.fetcher.want(mid, code, 0)
    assert app.state.fetcher._next()["lang"] == "tr"


def test_replacing_never_touches_a_file_somebody_else_put_there(library, media, admin, service):
    for word in ("first", "second"):
        service.add(f"movie/{MOVIE}", "tur", make([1, 2], word))
    admin.put("/api/admin/settings/subtitles", json={"languages": ["tr"], "beside_media": True})
    srt = media("movies/The Long Test (2014)/movie.mkv")[:-4] + ".tr.srt"
    library.scan()
    wait(lambda: langs(admin, MOVIE)["tr"]["have"] == 1)
    os.unlink(srt)
    with open(srt, "w") as f:
        f.write("1\n00:00:01,000 --> 00:00:02,000\nmine\n")
    mid = admin.get(f"/api/titles/{MOVIE}").json()["next"]["media_id"]
    ref = next(s["ref"] for s in admin.get(f"/api/media/{mid}").json()["subtitles"] if s["lang"] == "tr")
    admin.post(f"/api/media/{mid}/subtitles/{ref}/another")
    wait(lambda: any("second" in admin.get(f"/api/media/{mid}/subtitles/{s['ref']}").text for s in admin.get(f"/api/media/{mid}").json()["subtitles"]))
    with open(srt) as f:
        assert "mine" in f.read()


def test_a_file_that_appears_in_between_survives(tmp_path, monkeypatch):
    import threading
    p, late = str(tmp_path / "a.srt"), threading.Event()
    mark = publish(p, b"first", "", late)
    real = os.rename

    def swap(a, b):                                     # right after the look, somebody saves their own
        if a == p:
            os.unlink(p)
            (tmp_path / "a.srt").write_bytes(b"theirs")
        real(a, b)
    monkeypatch.setattr(os, "rename", swap)
    with pytest.raises(OSError):
        publish(p, b"second", mark, late)
    drop_ours(p, mark)
    assert (tmp_path / "a.srt").read_bytes() == b"theirs" and os.listdir(tmp_path) == ["a.srt"]


@pytest.mark.parametrize("links", [True, False])
def test_failed_write_leaves_nothing(tmp_path, monkeypatch, links):
    import threading

    from kopyo import files
    p, late = str(tmp_path / "a.srt"), threading.Event()
    if not links:
        monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("no links")))
    mark = publish(p, b"first", "", late)
    mark = publish(p, b"second", mark, late)
    assert (tmp_path / "a.srt").read_bytes() == b"second" and os.listdir(tmp_path) == ["a.srt"]
    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("no links")))
    real = files.write_new

    def full(path, _fill, mode=0o664):
        def fill(f):
            f.write(b"par")
            raise OSError(28, "disk full")
        return real(path, fill, mode)
    monkeypatch.setattr(files, "write_new", full)
    with pytest.raises(OSError):
        publish(p, b"third", mark, late)
    assert (tmp_path / "a.srt").read_bytes() == b"second" and os.listdir(tmp_path) == ["a.srt"]      # the old one is back


def test_links_and_pipes_are_not_subtitles(library, media, admin, tmp_path):
    p = media("movies/The Long Test (2014)/movie.mkv")[:-4]
    (tmp_path / "secret").write_text("1\n00:00:01,000 --> 00:00:02,000\nsecret\n")
    os.symlink(tmp_path / "secret", p + ".tr.srt")
    os.mkfifo(p + ".de.srt")
    library.scan()
    mid = admin.get(f"/api/titles/{MOVIE}").json()["next"]["media_id"]
    assert {s["lang"] for s in admin.get(f"/api/media/{mid}").json()["subtitles"]} == {"en"}


def test_another_title_drops_the_old_subtitles(library, media, admin, service, ctx, world):
    world.titles["tt0000003"] = {"type": "movie", "name": "Other", "releaseInfo": "2014"}
    service.add(f"movie/{MOVIE}", "tur", make([1, 2], "old"))
    service.add("movie/tt0000003", "tur", make([1, 2], "new"))
    admin.put("/api/admin/settings/subtitles", json={"languages": ["tr"]})
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    wait(lambda: langs(admin, MOVIE)["tr"]["have"] == 1)
    tid = ctx.db.one("SELECT id FROM titles")["id"]
    assert admin.post("/api/admin/library/match", json={"title_id": tid, "imdb": "tt0000003"}).status_code == 200
    wait(lambda: langs(admin, "tt0000003")["tr"]["have"] == 1)
    with open(ctx.db.one("SELECT path FROM subtitles WHERE lang='tr'")["path"]) as f:
        assert "new" in f.read()


def test_wrong_episodes_and_films():
    c = lambda n: {"file": n, "release": n, "group": "", "fps": 0}
    s = lambda n, unit: score(c(n), "Show.S01E01.mkv", 0, False, unit)
    assert s("Show.S01E02.srt", (1, 1, 1)) < 0 and s("Show 1x02.srt", (1, 1, 1)) < 0 and s("Show.S02E01.srt", (1, 1, 1)) < 0
    assert s("Show.S01E01.srt", (1, 1, 1)) > 0 and s("Show.S01E02.srt", (1, 1, 2)) > 0 and s("Show.S01E01E02.srt", (1, 2, 2)) > 0 and s("Show.S01.srt", (1, 1, 1)) > 0
    film = lambda n: score(c(n), "Heat.1995.mkv", 0, False, None, 1995)
    assert film("Heat.1995.1080p.srt") == film("Heat.srt") > film("Heat.2013.srt")
    assert not fits(make(range(10, 1800, 4)), 3600) and not fits(make(range(10, 2600, 4)), 3600, 2)
    assert not fits(make(range(1810, 3590, 4)), 3600, 2) and not fits(make(range(1810, 3590, 4)), 3600) and fits(make(range(10, 3590, 4)), 3600, 2)


def test_dense_talk_is_no_proof():
    r = random.Random(7)
    for _ in range(4):
        a, b = (sorted(r.uniform(0, 600) for _ in range(500)) for _ in range(2))
        assert align(make(a), make(b))[2] < 0.5
    # right for the first third only: two different cuts
    a = sorted(r.uniform(0, 900) for _ in range(240))
    assert align(make(a), make([t if t < 300 else t + 20 + (t % 7) for t in a]))[2] < 0.5


def test_the_mark_is_of_the_file_we_wrote(tmp_path, monkeypatch):
    import threading
    p, real = tmp_path / "a.srt", os.link

    def swap(a, b, **k):                                # published, and at once somebody saves their own
        real(a, b, **k)
        os.unlink(b)
        p.write_bytes(b"theirs")
    monkeypatch.setattr(os, "link", swap)
    mark = publish(str(p), b"ours", "", threading.Event())
    drop_ours(str(p), mark)
    assert p.read_bytes() == b"theirs"


def test_put_back_never_replaces(tmp_path, monkeypatch):
    from kopyo import files
    no = lambda *a, **k: (_ for _ in ()).throw(OSError(95, "not here"))
    a, p = tmp_path / ".kopyo-1.old", tmp_path / "a.srt"
    a.write_bytes(b"one")
    files.put_back(str(a), str(p))
    assert p.read_bytes() == b"one"
    for able in (True, False):
        if not able:
            monkeypatch.setattr(files, "_renameat2", None)
            monkeypatch.setattr(os, "link", no)
        a.write_bytes(b"two")
        files.put_back(str(a), str(p))
        assert p.read_bytes() == b"one" and not a.exists()
    assert len(list(tmp_path.glob("a.srt.*.kept"))) == 2


def test_what_somebody_watches_comes_first(library, media, admin, member, service):
    """From the player: the whole show is fetched, and the episode on screen before all others."""
    admin.put("/api/admin/settings/subtitles", json={"languages": [], "auto": False})
    for s, e in ((1, 1), (1, 2), (2, 1), (2, 2)):
        media(f"tv/Test Show/Test Show S0{s}E0{e}.mkv")
        service.add(f"series/{SHOW}:{s}:{e}", "ger", make([1, 2]))
    library.scan()
    first = next(e["media_id"] for e in admin.get(f"/api/titles/{SHOW}").json()["episodes"] if (e["season"], e["episode"]) == (2, 1))
    assert member.post(f"/api/titles/{SHOW}/subtitles", json={"languages": ["de"], "first": first}).json()["queued"] == 4
    wait(lambda: langs(member, SHOW)["de"]["have"] == 4)
    assert next(c for c in service.calls if c.startswith("/subtitles/")) == f"/subtitles/series/{SHOW}:2:1.json"


def test_a_replaced_subtitle_forgets_its_episodes_delay(library, media, admin, service):
    for word in ("first", "second"):
        service.add(f"movie/{MOVIE}", "tur", make([1, 2], word))
    admin.put("/api/admin/settings/subtitles", json={"languages": ["tr"]})
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    mid = admin.get(f"/api/titles/{MOVIE}").json()["next"]["media_id"]

    def tr():
        return next((s["ref"] for s in admin.get(f"/api/media/{mid}").json()["subtitles"] if s["lang"] == "tr"), None)
    ref = wait(tr)
    for code in ("tr", "en"):
        assert admin.put(f"/api/media/{mid}/delay", json={"lang": code, "seconds": 2}).status_code == 200
    assert admin.post(f"/api/media/{mid}/subtitles/{ref}/another").status_code == 200
    wait(lambda: tr() not in (None, ref))
    assert admin.get(f"/api/media/{mid}").json()["delays"] == {"en": {"seconds": 2, "scope": "episode"}}


@pytest.mark.parametrize("filename", ["movies/The Long Test (2014)/movie.mkv", "tv/The Test Show (2020)/S01E01.mkv"])
def test_extracts_before_playback(admin, library, ctx, media, monkeypatch, filename):
    tracks = next(s for s in ctx.services if isinstance(s, Subs))
    original = tracks._ffmpeg
    calls = []

    async def record(*args, **kwargs):
        calls.append(args)
        return await original(*args, **kwargs)

    monkeypatch.setattr(tracks, "_ffmpeg", record)
    path = media(filename)
    library.scan()
    mid = ctx.db.one("SELECT id FROM media WHERE path=?", (path,))["id"]
    wait(lambda: not ctx.db.one("SELECT * FROM subtitle_extractions"))
    cached = list(tracks.cache.glob(f"{mid}-*.vtt"))
    assert len(cached) == 1 and "Hello" in cached[0].read_text()
    library.scan()
    ref = next(t["ref"] for t in tracks.tracks(mid) if t["source"] == "video")
    assert admin.get(f"/api/media/{mid}/subtitles/{ref}").json()["cues"][0][2] == "Hello there"
    assert len(calls) == 1

    # A replacement can preserve the timestamp but have a different size.
    stamp = os.stat(path).st_mtime
    with open(path, "ab") as f:
        f.write(bytes(32))
    os.utime(path, (stamp, stamp))
    library.scan()
    wait(lambda: len(calls) == 2 and not ctx.db.one("SELECT * FROM subtitle_extractions"))
    assert len(list(tracks.cache.glob(f"{mid}-*.vtt"))) == 2


@pytest.mark.parametrize("filename", ["movies/The Long Test (2014)/movie.mkv", "tv/The Test Show (2020)/S01E01.mkv"])
def test_extraction_resumes_after_restart(admin, library, ctx, media, monkeypatch, filename):
    tracks = next(s for s in ctx.services if isinstance(s, Subs))
    started = []

    async def hold(*args, **kwargs):
        started.append(True)
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(tracks, "_ffmpeg", hold)
        media(filename)
        library.scan()
        wait(lambda: started)
        admin.portal.call(tracks.stop)
    assert ctx.db.one("SELECT * FROM subtitle_extractions")
    admin.portal.call(tracks.start)
    wait(lambda: not ctx.db.one("SELECT * FROM subtitle_extractions"))
    assert any("Hello" in p.read_text() for p in tracks.cache.glob("*.vtt"))
