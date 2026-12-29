import array
import asyncio
import os
import random
import shutil
import subprocess
import threading
import time

import pytest

from kopyo import markers, subs, transcode
from kopyo.files import open_inside
from kopyo.probe import ProbeError, probe
from kopyo.transcode import Gpu


@pytest.fixture()
def film(library, media, admin):
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    return admin.get("/api/titles/tt0000001").json()["next"]["media_id"]


def play(c, mid, caps=("h264",), **kw):
    r = c.post("/api/play", json={"media_id": mid, "caps": list(caps)} | kw)
    assert r.status_code == 200, r.text
    return r.json()


def whole(c, p, tmp_path):
    """Download the stream like a player would and let ffprobe look at it."""
    base = p["url"].rsplit("/", 1)[0]
    for _ in range(200):
        r = c.get(p["url"])
        assert r.status_code == 200
        text = r.text
        if "ENDLIST" in text:
            break
        time.sleep(0.05)
    assert "ENDLIST" in text and "#EXT-X-START:TIME-OFFSET=0" in text
    out = tmp_path / "got.mp4"
    names = ["init.mp4"] + [ln for ln in text.splitlines() if ln.endswith(".m4s")]
    parts = [c.get(f"{base}/{n}") for n in names]
    assert all(r.status_code == 200 for r in parts)
    out.write_bytes(b"".join(r.content for r in parts))
    r = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_entries", "stream=codec_name,height,nb_read_frames", "-of", "csv=p=0", str(out)],
                       capture_output=True, text=True, check=True)
    return r.stdout.split()


def test_remux_seek_and_stop(admin, member, film, tmp_path, app, ctx):
    p = play(admin, film)
    assert p["mode"] == "copy" and p["offset"] == 0 and p["duration"] > 5.5
    assert whole(admin, p, tmp_path)[0].startswith("h264,180,144")
    # another person's session id is worth nothing
    assert member.get(p["url"]).status_code == 404 and member.delete(f"/api/play/{p['id']}").status_code == 404
    # copied video starts at the keyframe before (one every 2 s in the clip)
    q = admin.post(f"/api/play/{p['id']}/seek", json={"position": 3.5}).json()
    assert q["offset"] == pytest.approx(2, abs=0.05) and admin.get(p["url"]).status_code == 404
    frames = int(whole(admin, q, tmp_path)[0].split(",")[2])
    assert frames == pytest.approx(96, abs=2)
    assert admin.get(f"/api/play/{p['id']}/{2}/..%2f..%2fx").status_code == 404
    rows = admin.get("/api/admin/playing").json()["sessions"]
    assert rows[0]["title"] == "The Long Test" and rows[0]["user"] == "alex"
    assert member.get("/api/admin/playing").status_code == 403
    d = app.state.player.sessions[p["id"]].dir
    assert d.exists() and admin.delete(f"/api/play/{p['id']}").status_code == 200 and not d.exists()
    assert admin.get(q["url"]).status_code == 404


def test_transcode_and_limits(admin, member, film, tmp_path, ctx):
    ctx.cfg.playback.max_transcodes = 1
    p = play(admin, film, caps=(), position=3)
    assert p["mode"] == "transcode" and p["offset"] == 3 and p["on"] == "CPU"
    got = whole(admin, p, tmp_path)
    assert got[0].startswith("h264,180") and int(got[0].split(",")[2]) == pytest.approx(72, abs=2) and got[1].startswith("aac")
    assert member.post("/api/play", json={"media_id": film, "caps": []}).status_code == 503
    assert play(member, film)["mode"] == "copy"
    assert admin.post(f"/api/play/{p['id']}/seek", json={"position": 1}).status_code == 200       # its own slot


def test_gpu_failure_falls_back_to_cpu(admin, film, app):
    app.state.player.gpu = Gpu("vaapi", "/dev/dri/renderD999", "broken")
    assert play(admin, film, caps=())["on"] == "CPU"


def test_direct_play_with_ranges(library, media, admin, clip, tmp_path):
    mp4 = tmp_path / "c.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip), "-map", "0:v", "-map", "0:a", "-c", "copy", str(mp4)], check=True)
    media("movies/The Long Test (2014)/movie.mp4", mp4)
    library.scan()
    p = play(admin, admin.get("/api/titles/tt0000001").json()["next"]["media_id"])
    assert p["mode"] == "direct"
    r = admin.get(p["url"], headers={"Range": "bytes=10-19"})
    data = mp4.read_bytes()
    assert r.status_code == 206 and r.content == data[10:20] and r.headers["content-range"] == f"bytes 10-19/{len(data)}"
    assert admin.get(p["url"]).content == data and admin.get(p["url"], headers={"Range": "bytes=-5"}).content == data[-5:]
    assert admin.get(p["url"], headers={"Range": f"bytes={len(data)}-"}).status_code == 416


def test_idle_sessions_end_and_missing_files(admin, film, app, ctx):
    p = play(admin, film)
    app.state.player.sessions[p["id"]].seen -= 1000
    for _ in range(60):
        if p["id"] not in app.state.player.sessions:
            break
        time.sleep(0.05)
    assert admin.post(f"/api/play/{p['id']}/ping", json={"position": 1}).status_code == 404
    assert admin.post("/api/play", json={"media_id": 999}).status_code == 404
    shutil.rmtree(ctx.settings.media_roots[0] + "/movies")
    assert admin.post("/api/play", json={"media_id": film}).status_code == 404


V = {"index": 0, "codec": "hevc", "bits": 10, "pix_fmt": "yuv420p10le", "width": 3840, "height": 1600, "hdr": True, "interlaced": False, "rotation": 0, "default": True}
A = {"index": 1, "codec": "eac3", "channels": 6, "default": True, "lang": "en", "title": ""}


def test_plans():
    info = {"container": "matroska,webm", "duration": 100, "video": V, "audio": [A, A | {"index": 2, "codec": "aac", "channels": 2, "default": False}]}
    assert transcode.plan(info, {"hevc10", "hdr", "eac3"}).mode == "copy"
    p = transcode.plan(info, {"hevc10"})
    assert p.mode == "transcode" and p.height == 1080 and "HDR" in p.reason
    assert transcode.plan(info, {"hevc10", "hdr"}, 720).height == 720
    assert transcode.plan(info, {"hevc10", "hdr"}).copy_audio is False and transcode.plan(info, {"hevc10", "hdr"}, audio=2).copy_audio is True
    mp4 = info | {"container": "mov,mp4,m4a", "video": V | {"hdr": False}}
    assert transcode.plan(mp4, {"hevc10", "eac3"}).mode == "direct" and transcode.plan(mp4, {"hevc10", "eac3"}, audio=2).mode == "copy"
    cmd = " ".join(transcode.command("ffmpeg", "/a b.mkv", info, p, 5, "/o", Gpu("vaapi", "/dev/dri/renderD128", "x")))
    assert "tonemap_vaapi" in cmd and "scale_vaapi=w=1920:h=800" in cmd and "file:/a b.mkv" in cmd


def test_subtitles(admin, member, library, media, film, ctx):
    srt = "\ufeff1\r\n00:00:01,000 --> 00:00:02,500\r\n<font color=red>{\\an8}<b>Merhaba</b></font> <script>alert(1)</script>\r\n\r\nbroken\r\n"
    p = ctx.db.one("SELECT path FROM media WHERE id=?", (film,))["path"]
    with open(p[:-4] + ".tr.forced.srt", "w") as f:
        f.write(srt)
    with open(p[:-4] + ".Turkish.srt", "wb") as f:
        f.write("1\n00:00:01,000 --> 00:00:02,000\nişık ğ\n".encode("cp1254"))
    library.scan()
    m = member.get(f"/api/media/{film}").json()
    assert {(s["lang"], s["forced"], s["source"]) for s in m["subtitles"]} == {("tr", False, "file"), ("tr", True, "file"), ("en", False, "video")}
    got = {(s["lang"], s["forced"]): member.get(f"/api/media/{film}/subtitles/{s['ref']}").json()["cues"] for s in m["subtitles"]}
    assert got["tr", True] == [[1.0, 2.5, "Merhaba alert(1)"]] and got["tr", False][0][2] == "işık ğ"
    assert [c[2] for c in got["en", False]] == ["Hello there", "Bye"] and got["en", False][0][:2] == pytest.approx([1, 3], abs=0.05)
    for ref in ("e0", "e99", "s99", "x1", "s1%2f.."):
        assert member.get(f"/api/media/{film}/subtitles/{ref}").status_code == 404


def test_cues_and_names():
    assert subs.cues("WEBVTT\n\n00:01.000 --> 00:02.5 align:start\na &amp; b\n\n3\n01:00:00,000 --> 00:00:01,000\nbackwards") == [[1.0, 2.5, "a & b"]]
    f = {s["path"]: s for s in subs.sidecars("/m/A.mkv", ["A.srt", "A.en.sdh.srt", "A.pt-BR.vtt", "AB.srt", "A.nfo", "A.hi.srt"])}
    assert set(f) == {"/m/A.srt", "/m/A.en.sdh.srt", "/m/A.pt-BR.vtt", "/m/A.hi.srt"}
    assert f["/m/A.en.sdh.srt"]["hi"] and f["/m/A.pt-BR.vtt"]["lang"] == "pt-BR" and f["/m/A.hi.srt"]["lang"] == "hi"


def test_shared_sound():
    r = random.Random(1)
    noise = lambda n: [r.getrandbits(32) for _ in range(n)]
    theme = noise(300)
    a, b = array.array("I", noise(100) + theme + noise(900)), array.array("I", noise(400) + [v ^ (1 << r.randrange(32)) for v in theme] + noise(500))
    s = markers.shared(a, b, 15, 150)
    assert s and s[0] == pytest.approx(100 * markers.STEP, abs=0.5) and s[2] == pytest.approx(400 * markers.STEP, abs=0.5)
    assert s[1] - s[0] == pytest.approx(300 * markers.STEP, abs=1)
    assert markers.shared(a, array.array("I", noise(1300)), 15, 150) is None
    assert markers.shared(array.array("I", [7] * 900), array.array("I", [7] * 900), 15, 150) is None        # silence
    assert markers.from_chapters([{"title": "Opening Credits", "start": 30, "end": 90}, {"title": "Intro to the case", "start": 0, "end": 30},
                                  {"title": "Credits", "start": 1200, "end": 1300}], 1300) == {"intro": (30, 90), "credits": (1200, 1300)}


def test_intro_detected_from_sound(library, media, admin, app, tmp_path):
    """Three 'episodes': different sounds, the same 20 s tune after a cold open of a different length."""
    def sound(seed, d):
        return (f"aevalsrc='0.4*sin(2*PI*(220+55*mod(floor(t*3)*floor(t*3)*{seed}+{seed * 5}\\,31))*t)"
                f"+0.3*sin(2*PI*(330+45*mod(floor(t*2)*floor(t*2)*{seed + 3}+{seed}\\,37))*t)':s=22050:d={d}")
    for n, cold in enumerate((4, 9, 14), 1):
        f = tmp_path / f"{n}.mkv"
        graph = (f"{sound(n + 1, cold)}[a];{sound(11, 20)}[b];{sound(n + 16, 110 - cold)}[c];"
                 "[a][b][c]concat=n=3:v=0:a=1[o]")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=2:d=130", "-filter_complex", graph, "-map", "0:v", "-map", "[o]",
                        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(f)], check=True)
        media(f"tv/Test Show/Test Show S01E0{n}.mkv", f)
    library.scan()
    db = app.state.ctx.db
    for _ in range(300):
        if not db.one("SELECT 1 FROM media WHERE markers_at=0"):
            break
        time.sleep(0.05)
    ids = [e["media_id"] for e in admin.get("/api/titles/tt0000002").json()["episodes"] if "media_id" in e]
    for mid, cold in zip(ids, (4, 9, 14), strict=True):
        intro = admin.get(f"/api/media/{mid}").json()["markers"]["intro"]
        assert intro[1] == pytest.approx(cold + 20, abs=2.5) and intro[0] == pytest.approx(cold if cold > 4.5 else 0, abs=4.5)
    assert admin.get(f"/api/media/{ids[0]}").json()["next"]["episode"] == 2


def test_failed_seek_ends_the_session(admin, member, film, app, ctx):
    ctx.cfg.playback.max_transcodes = 1
    p = play(admin, film, caps=())
    path = ctx.db.one("SELECT path FROM media WHERE id=?", (film,))["path"]
    d = app.state.player.sessions[p["id"]].dir
    os.rename(path, path + ".away")
    assert admin.post(f"/api/play/{p['id']}/seek", json={"position": 2}).status_code in (404, 500)
    assert app.state.player.sessions == {} and not d.exists()
    os.rename(path + ".away", path)
    assert play(member, film, caps=())["mode"] == "transcode"        # the slot is free again


def test_newest_seek_wins(admin, film, app):
    p = play(admin, film)
    player = app.state.player
    s = player.sessions[p["id"]]

    async def two():
        return await asyncio.gather(player.go(s, 1, 0, None), player.go(s, 3.5, 0, None), return_exceptions=True)
    first, second = admin.portal.call(two)
    assert first.status_code == 409 and second is None and s.offset == pytest.approx(2, abs=0.05)
    assert s.proc and admin.get(f"/api/play/{p['id']}/{s.gen}/index.m3u8").status_code == 200
    assert [x.name for x in s.dir.iterdir()] == [str(s.gen)]


def test_pacing_and_unknown_segments(admin, film, app):
    p = play(admin, film)
    player = app.state.player
    s = player.sessions[p["id"]]
    assert admin.get(p["url"].replace("index.m3u8", "s00900.m4s")).status_code == 404 and s.wanted == 0
    d = player.out(s)
    for n in range(100):
        (d / f"s{n:05d}.m4s").write_bytes(b"x")

    def state(pid):
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0]

    async def go():
        s.proc = await asyncio.create_subprocess_exec("sleep", "30")
        await player._pace(s)
        await asyncio.sleep(0.1)
        a = s.paused, state(s.proc.pid)
        s.wanted = 90
        await player._pace(s)
        return a, (s.paused, state(s.proc.pid)), s.proc.pid
    before, after, pid = admin.portal.call(go)
    assert before == (True, "T") and after[0] is False and after[1] != "T"
    assert not (d / "s00074.m4s").exists() and (d / "s00075.m4s").exists()
    assert admin.delete(f"/api/play/{p['id']}").status_code == 200 and not os.path.exists(f"/proc/{pid}")


def test_removed_library_hides_everything(admin, film):
    assert admin.put("/api/admin/libraries", json={"libraries": []}).status_code == 200
    for _ in range(100):
        if admin.get(f"/api/media/{film}").status_code == 404:
            break
        time.sleep(0.05)
    assert admin.get(f"/api/media/{film}").status_code == 404 and admin.get(f"/api/media/{film}/subtitles/e2").status_code == 404
    assert admin.post("/api/progress", json={"media_id": film, "position": 100}).status_code == 404


def test_malformed_subtitles_are_quick():
    t = time.monotonic()
    subs.cues("00:00:01,000 --> 00:00:02,000\n" + "{\\" * 1_000_000)
    subs.cues("00:00:01,000 --> 00:00:02,000\n" + "<a" * 1_000_000 + "\n00:" * 200_000)
    assert time.monotonic() - t < 2


def test_unusual_codecs_are_not_passed_through():
    info = {"container": "matroska", "duration": 100, "video": V | {"hdr": False, "bits": 12, "pix_fmt": "yuv420p12le"}, "audio": []}
    assert transcode.plan(info, {"hevc10"}).mode == "transcode"
    assert transcode.plan(info | {"video": V | {"hdr": False, "pix_fmt": "yuv444p10le"}}, {"hevc10"}).mode == "transcode"


def test_a_link_put_there_later_leads_nowhere(admin, film, ctx, settings, tmp_path, clip):
    path = ctx.db.one("SELECT path FROM media WHERE id=?", (film,))["path"]
    p = play(admin, film, ("h264", "ac3", "eac3"))
    outside = tmp_path / "outside"
    outside.mkdir()
    shutil.copy(clip, outside / "movie.mkv")
    folder = os.path.dirname(path)
    for swap in ("file", "folder"):
        if swap == "file":
            os.unlink(path)
            os.symlink(outside / "movie.mkv", path)
        else:
            shutil.rmtree(folder)
            os.symlink(outside, folder)
        assert admin.post("/api/play", json={"media_id": film, "caps": ["h264"]}).status_code == 404
        with pytest.raises(OSError):
            open_inside(path, ctx.anchors)
    assert p["id"]


def test_a_library_may_be_a_link_but_only_inside_the_media_roots(admin, film, ctx, settings):
    """Each folder has its own allowed place: a library turned into a link to Kopyo's data must not count as the subtitles."""
    path = ctx.db.one("SELECT path FROM media WHERE id=?", (film,))["path"]
    lib = f"{settings.media_roots[0]}/movies"
    os.rename(lib, f"{settings.media_roots[0]}/real")
    os.symlink(f"{settings.media_roots[0]}/real", lib)
    os.close(open_inside(path, ctx.anchors))
    own = ctx.store.path.parent / "subtitles"
    target = own / os.path.relpath(path, lib)
    target.parent.mkdir(parents=True)
    shutil.copy(path, target)
    os.close(open_inside(str(target), ctx.anchors))
    os.unlink(lib)
    os.symlink(own, lib)
    with pytest.raises(OSError):
        open_inside(path, ctx.anchors)


def test_a_file_that_opens_too_late_is_closed_again(admin, film, ctx, monkeypatch):
    from kopyo import ctx as mod
    path = ctx.db.one("SELECT path FROM media WHERE id=?", (film,))["path"]
    go, fds, real = threading.Event(), [], mod.open_inside

    def slow(*a):
        go.wait(20)
        fds.append(real(*a))
        return fds[-1]
    monkeypatch.setattr(mod, "open_inside", slow)

    async def leave():
        async def use():
            async with ctx.opened(path):
                raise AssertionError("nobody is here any more")
        t = asyncio.create_task(use())
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        go.set()
        for _ in range(200):
            await asyncio.sleep(0.01)
            if fds and not os.path.exists(f"/proc/self/fd/{fds[0]}"):
                return True
        return False
    assert admin.portal.call(leave)


def test_direct_play_serves_the_opened_file_only(admin, media, library, settings, tmp_path, ctx):
    src = media("movies/The Long Test (2014)/movie.mkv")
    mp4 = src[:-4] + ".mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-i", src, "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy", "-c:a", "aac", "-ac", "2", mp4], check=True)
    os.unlink(src)
    os.utime(mp4, (time.time() - 100, time.time() - 100))
    library.scan()
    mid = admin.get("/api/titles/tt0000001").json()["next"]["media_id"]
    p = play(admin, mid)
    assert p["mode"] == "direct"
    with open(mp4, "rb") as f:
        data = f.read()
    assert admin.get(p["url"]).content == data and admin.get(p["url"], headers={"Range": "bytes=10-19"}).content == data[10:20]
    assert admin.get(p["url"], headers={"Range": "bytes=-5"}).content == data[-5:] and admin.get(p["url"], headers={"Range": f"bytes={len(data)}-"}).status_code == 416
    (tmp_path / "secret").write_text("secret")
    os.unlink(mp4)
    os.symlink(tmp_path / "secret", mp4)
    r = admin.get(p["url"])
    assert r.status_code == 404 and "secret" not in r.text


@pytest.mark.parametrize("text", ["#EXTM3U\n#EXT-X-TARGETDUR:5\n#EXTINF:5,\nfile://{clip}\n#EXT-X-ENDLIST\n", "ffconcat version 1.0\nfile '{clip}'\n"])
def test_playlists_are_no_videos(admin, clip, tmp_path, text):
    p = tmp_path / "a.mkv"
    p.write_text(text.format(clip=clip))
    with pytest.raises(ProbeError):
        admin.portal.call(probe, "ffprobe", str(p))


def test_subtitle_delay_for_an_episode_a_season_or_the_show(admin, member, library, media, ctx):
    for s, e in ((1, 1), (1, 2), (2, 1)):
        media(f"tv/Test Show/Test Show S0{s}E0{e}.mkv")
    media("movies/The Long Test (2014)/movie.mkv")
    library.scan()
    ids = {(e["season"], e["episode"]): e["media_id"] for e in admin.get("/api/titles/tt0000002").json()["episodes"] if e.get("media_id")}

    def put(unit, seconds, scope, lang="en", c=admin):
        r = c.put(f"/api/media/{ids[unit]}/delay", json={"lang": lang, "seconds": seconds, "scope": scope})
        assert r.status_code == 200, r.text

    def seen(lang="en", c=admin):
        return [(d["seconds"], d["scope"]) if (d := c.get(f"/api/media/{i}").json()["delays"].get(lang)) else None for i in ids.values()]
    put((1, 1), 1.5, "episode")
    assert seen() == [(1.5, "episode"), None, None]
    put((1, 2), -2, "season")                                       # the whole season, also where one was set before
    assert seen() == [(-2, "season"), (-2, "season"), None]
    put((1, 1), 0, "episode")                                       # an exception: the others keep theirs
    assert seen() == [(0, "episode"), (-2, "season"), None]
    put((2, 1), 0.5, "show")
    assert seen() == [(0.5, "show")] * 3
    put((2, 1), 3, "season")
    assert seen() == [(0.5, "show"), (0.5, "show"), (3, "season")]
    # one per language and per person
    put((1, 1), 9, "show", lang="tr")
    assert seen("tr") == [(9, "show")] * 3 and seen()[0] == (0.5, "show")
    assert seen(c=member) == [None] * 3
    put((1, 1), 7, "show", c=member)
    assert seen(c=member) == [(7, "show")] * 3 and seen()[2] == (3, "season")
    # a film has no season
    film = admin.get("/api/titles/tt0000001").json()["next"]["media_id"]
    assert admin.put(f"/api/media/{film}/delay", json={"lang": "en", "seconds": 1, "scope": "show"}).json()["delays"] == {"en": {"seconds": 1, "scope": "episode"}}
    url = f"/api/media/{film}/delay"
    for bad in ({"seconds": 601}, {"seconds": "nan"}, {"scope": "all"}, {"lang": "x" * 17}):
        assert admin.put(url, json={"lang": "en", "seconds": 1} | bad).status_code == 422, bad
    assert admin.put("/api/media/99999/delay", json={"lang": "en", "seconds": 1}).status_code == 404
    assert admin.put(url, json={"lang": "en", "seconds": 1}, headers={"X-CSRF-Token": ""}).status_code == 403
    # another video in its place: only what was set for that episode goes
    put((1, 1), 4, "episode")
    admin.app.state.fetcher.media_changed([ids[1, 1]])
    assert seen()[0] == (0.5, "show")


def test_full_sbs():
    raw = {"video": {"width": 3840, "height": 1080, "rotation": 0, "codec": "hevc", "index": 3,
                     "hdr": False, "interlaced": False}, "audio": [], "container": "mp4"}
    path = "episode.3D.FULL-SBS.HEVC.mkv"
    info = transcode.for_display(raw, path)
    assert transcode.for_display(raw, "wide.mkv") is raw
    assert raw["video"]["width"] == 3840
    plan = transcode.plan(info, {"hevc"})
    assert (plan.mode, plan.height) == ("transcode", 1080)
    for gpu in [Gpu(), Gpu("vaapi"), Gpu("nvenc")]:
        live = transcode.command("ffmpeg", path, info, plan, 17, "/tmp", gpu)
        offline = transcode.file_command("ffmpeg", path, info, 720, False, None, "out.mp4", gpu)
        for cmd, w, h in [(live, 1920, 1080), (offline, 1280, 720)]:
            vf = cmd[cmd.index("-vf") + 1]
            assert vf.startswith("crop=iw/2:ih:0:0,setsar=1,")
            assert f"scale={w}:{h}" in vf or f"scale_vaapi=w={w}:h={h}" in vf
            assert "-hwaccel" not in cmd
