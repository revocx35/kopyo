"""Files for keeping on a phone."""
import os
import subprocess
import time

import pytest

from kopyo import offline, transcode
from kopyo.transcode import Gpu

BIG = {"index": 0, "codec": "hevc", "bits": 10, "pix_fmt": "yuv420p10le", "width": 3840, "height": 1600, "hdr": True, "interlaced": False, "rotation": 0}
SOUND = {"index": 1, "codec": "eac3", "channels": 6, "default": True, "lang": "en", "title": ""}


@pytest.fixture()
def film(library, media, admin, tmp_path):
    """Large for its length, so that smaller copies are worth it."""
    big = tmp_path / "big.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=24:d=6,noise=alls=60:allf=t", "-f", "lavfi", "-i", "sine=440:d=6",
                    "-f", "lavfi", "-i", "sine=880:d=6", "-map", "0", "-map", "1", "-map", "2", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(big)], check=True)
    media("movies/The Long Test (2014)/movie.mkv", big)
    library.scan()
    return admin.get("/api/titles/tt0000001").json()["next"]["media_id"]


def finish(c, jid):
    for _ in range(600):
        j = c.get(f"/api/offline/{jid}").json()
        if j["state"] in ("ready", "failed"):
            return j
        time.sleep(0.05)
    raise AssertionError("still not ready")


def test_smaller_copy(admin, member, film, tmp_path, app):
    o = member.get(f"/api/media/{film}/offline").json()
    assert [(c["height"], c["codec"]) for c in o["smaller"]] == [(720, "h264"), (480, "h264"), (360, "h264")]
    assert o["original"]["height"] == 720 and len(o["audios"]) == 2 and o["smaller"][1]["size"] < o["original"]["size"]
    second = o["audios"][1]["index"]
    j = member.post("/api/offline", json={"media_id": film, "height": 480, "audio": second}).json()
    assert j["state"] in ("waiting", "converting") and j["audio"] == second
    assert member.post("/api/offline", json={"media_id": film, "height": 480, "audio": second}).json()["id"] == j["id"]      # asked twice
    assert member.get(f"/api/offline/{j['id']}/file").status_code in (200, 409)
    done = finish(member, j["id"])
    assert done["state"] == "ready" and done["progress"] == 1
    url = f"/api/offline/{j['id']}/file"
    data = member.get(url).content
    assert len(data) == done["size"] and data.index(b"moov") < data.index(b"mdat")
    r = member.get(url, headers={"Range": "bytes=1000-"})
    assert r.status_code == 206 and r.content == data[1000:] and r.headers["content-range"] == f"bytes 1000-{len(data) - 1}/{len(data)}"
    out = tmp_path / "x.mp4"
    out.write_bytes(data)
    got = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,height", "-of", "csv=p=0", str(out)], capture_output=True, text=True, check=True)
    assert got.stdout.split() == ["h264,480", "aac"]
    # it belongs to one person
    assert admin.get(f"/api/offline/{j['id']}").status_code == 404 and admin.get(url).status_code == 404 and admin.delete(f"/api/offline/{j['id']}").status_code == 404
    assert admin.get("/api/offline").json() == {"jobs": []} and len(member.get("/api/offline").json()["jobs"]) == 1
    file = app.state.offline.file(j["id"])
    assert file.exists() and member.delete(f"/api/offline/{j['id']}").status_code == 200 and not file.exists()
    assert member.get(url).status_code == 404


def test_original(admin, film, ctx):
    path = ctx.db.one("SELECT path FROM media WHERE id=?", (film,))["path"]
    j = admin.post("/api/offline", json={"media_id": film}).json()
    with open(path, "rb") as f:
        data = f.read()
    assert j["state"] == "ready" and j["size"] == len(data)
    assert admin.get(f"/api/offline/{j['id']}/file", headers={"Range": "bytes=500-"}).content == data[500:]
    # another file took its place: the rest of it would not fit to what the phone has
    ctx.db.x("UPDATE media SET mtime=mtime+5 WHERE id=?", (film,))
    assert admin.get(f"/api/offline/{j['id']}/file", headers={"Range": "bytes=500-"}).status_code == 404
    k = admin.post("/api/offline", json={"media_id": film}).json()
    assert k["id"] != j["id"] and os.path.exists(path)
    assert admin.delete(f"/api/offline/{k['id']}").status_code == 200 and os.path.exists(path)      # never the library's file


def test_refusals(admin, client, film, ctx):
    assert client().get(f"/api/media/{film}/offline").status_code == 401
    token = admin.headers.pop("X-CSRF-Token")
    assert admin.post("/api/offline", json={"media_id": film}).status_code == 403
    admin.headers["X-CSRF-Token"] = token
    assert admin.post("/api/offline", json={"media_id": 999}).status_code == 404
    assert admin.post("/api/offline", json={"media_id": film, "height": 1080}).status_code == 409           # larger than the film
    assert admin.post("/api/offline", json={"media_id": film, "height": 480, "codec": "hevc"}).status_code == 409      # no GPU for it
    assert admin.post("/api/offline", json={"media_id": film, "height": 480, "codec": "x"}).status_code == 422
    ctx.cfg.playback.offline_gb = 0
    assert admin.get(f"/api/media/{film}/offline").json()["smaller"] == []
    assert admin.post("/api/offline", json={"media_id": film, "height": 480}).status_code == 409
    assert admin.post("/api/offline", json={"media_id": film}).status_code == 200


def test_no_room_waits_and_old_copies_go(admin, film, app, ctx, monkeypatch):
    off = app.state.offline
    monkeypatch.setattr(off, "_fits", lambda size: False)
    j = admin.post("/api/offline", json={"media_id": film, "height": 360}).json()
    time.sleep(0.4)
    assert admin.get(f"/api/offline/{j['id']}").json()["state"] == "waiting"
    monkeypatch.setattr(off, "_fits", lambda size: True)
    admin.portal.call(off._wake.set)
    assert finish(admin, j["id"])["state"] == "ready"
    stray = off.root / "stray.mp4"
    stray.write_bytes(b"x")
    ctx.db.x("UPDATE offline SET updated=? WHERE id=?", (time.time() - offline.KEEP_S - 5, j["id"]))
    off.sweep()
    assert not stray.exists() and not off.file(j["id"]).exists() and admin.get(f"/api/offline/{j['id']}").status_code == 404


def test_cancel_and_failure(admin, film, app, ctx, monkeypatch):
    off = app.state.offline
    monkeypatch.setattr(off, "_give_way", lambda: True)              # it stands still, so there is time to cancel
    j = admin.post("/api/offline", json={"media_id": film, "height": 360}).json()
    for _ in range(200):
        if off.proc:
            break
        time.sleep(0.02)
    pid = off.proc.pid
    assert admin.delete(f"/api/offline/{j['id']}").status_code == 200
    for _ in range(200):
        if not os.path.exists(f"/proc/{pid}") and not off.now:
            break
        time.sleep(0.02)
    assert not os.path.exists(f"/proc/{pid}") and list(off.root.iterdir()) == []
    monkeypatch.undo()
    path = ctx.db.one("SELECT path FROM media WHERE id=?", (film,))["path"]
    with open(path, "r+b") as f:
        f.write(b"\0" * 4000)
    k = admin.post("/api/offline", json={"media_id": film, "height": 360}).json()
    done = finish(admin, k["id"])
    assert done["state"] == "failed" and path not in done["error"]
    assert admin.post("/api/offline", json={"media_id": film, "height": 360}).json()["id"] != k["id"]       # another try


def test_gpu_failure_falls_back_to_cpu(admin, film, app):
    app.state.player.gpu = Gpu("vaapi", "/dev/dri/renderD999", "broken")
    j = admin.post("/api/offline", json={"media_id": film, "height": 360}).json()
    assert finish(admin, j["id"])["state"] == "ready"


def test_live_viewers_come_first(admin, film, app, ctx):
    off = app.state.offline
    assert not off._give_way()
    p = admin.post("/api/play", json={"media_id": film, "caps": []}).json()
    assert p["mode"] == "transcode" and off._give_way()              # no GPU: always
    app.state.player.gpu = Gpu("vaapi", "", "x")
    assert not off._give_way()
    ctx.cfg.playback.max_transcodes = 1
    assert off._give_way()


def test_choices_and_command():
    info = {"container": "matroska,webm", "duration": 7200, "video": BIG, "audio": [SOUND]}
    c = offline.choices(info, 60 * 10 ** 9, Gpu("vaapi", "/dev/dri/renderD128", "x", hevc=True), 10 ** 12)
    assert [(x["height"], x["codec"]) for x in c][:3] == [(1080, "h264"), (1080, "hevc"), (720, "h264")]
    sizes = {(x["height"], x["codec"]): x["size"] for x in c}
    assert sizes[720, "hevc"] < sizes[720, "h264"] < 3 * 10 ** 9
    assert [x["height"] for x in offline.choices(info, 2 * 10 ** 9, Gpu(), 10 ** 12)] == [480, 360]       # small enough already
    assert offline.choices(info, 60 * 10 ** 9, Gpu(), 10 ** 9) == [{"height": 360, "codec": "h264", "size": transcode.file_size(info, 360, False)}]
    cmd = " ".join(transcode.file_command("ffmpeg", "/a.mkv", info, 720, True, 1, "/o.mp4", Gpu("vaapi", "/dev/dri/renderD128", "x")))
    assert "hevc_vaapi -profile:v main -tag:v hvc1" in cmd and "tonemap_vaapi" in cmd and "w=1280:h=534" in cmd and "+faststart" in cmd
