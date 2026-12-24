import os
import subprocess
import time

import pytest
from fakes import World
from fastapi.testclient import TestClient

from kopyo import tls
from kopyo.settings import Settings
from kopyo.web import create_app

PW = "correct horse battery"


@pytest.fixture(scope="session")
def files(tmp_path_factory):
    return tls.ensure(str(tmp_path_factory.mktemp("tls")), [])


@pytest.fixture()
def settings(tmp_path):
    (tmp_path / "media").mkdir()
    return Settings(data_dir=str(tmp_path / "data"), media_roots=[str(tmp_path / "media")])


@pytest.fixture()
def world():
    return World()


@pytest.fixture()
def app(settings, files, world):
    return create_app(settings, files, world.transport)


@pytest.fixture()
def ctx(app):
    return app.state.ctx


@pytest.fixture()
def client(app):
    """A factory: every call is another browser. Peer address 192.168.1.50 unless given."""
    opened = []

    def make(peer="192.168.1.50"):
        c = TestClient(app, base_url="https://testserver", client=(peer, 5000))
        if not opened:
            c.__enter__()               # runs the lifespan once
        else:
            c.portal = opened[0].portal      # one event loop for everyone, like the real server
        opened.append(c)
        return c
    yield make
    if opened:
        opened[0].__exit__(None, None, None)


def sign_in(c, name="alex", pw=PW):
    r = c.post("/api/login", json={"username": name, "password": pw})
    assert r.status_code == 200, r.text
    c.headers["X-CSRF-Token"] = c.get("/api/session").json().get("csrf", "")
    return c


@pytest.fixture()
def admin(client):
    c = client()
    r = c.post("/api/setup", json={"username": "alex", "password": PW})
    assert r.status_code == 200, r.text
    c.headers["X-CSRF-Token"] = c.get("/api/session").json()["csrf"]
    return c


@pytest.fixture()
def member(admin, client):
    assert admin.post("/api/admin/users", json={"username": "deniz", "password": PW}).status_code == 200
    return sign_in(client(), "deniz")


@pytest.fixture(scope="session")
def clip(tmp_path_factory):
    """Six seconds of real video: h264 + aac + an English text subtitle + chapters."""
    d = tmp_path_factory.mktemp("clip")
    (d / "s.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\nHello <i>there</i>\n\n2\n00:00:04,000 --> 00:00:05,500\nBye\n")
    out = d / "clip.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=6", "-f", "lavfi", "-i", "sine=440:d=6",
                    "-i", str(d / "s.srt"), "-map", "0", "-map", "1", "-map", "2", "-c:v", "libx264", "-preset", "ultrafast", "-g", "48",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-c:s", "srt", "-metadata:s:a:0", "language=eng", "-metadata:s:s:0", "language=eng",
                    str(out)], check=True)
    return out


@pytest.fixture()
def media(settings, clip):
    """put('movies/X (2014)/x.mkv') links the clip into the library, old enough not to look like a running copy."""
    root = settings.media_roots[0]

    def put(rel, src=clip):
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(src, "rb") as a, open(p, "wb") as b:
            b.write(a.read())
        os.utime(p, (time.time() - 100, time.time() - 100))
        return p
    os.makedirs(os.path.join(root, "movies"))
    os.makedirs(os.path.join(root, "tv"))
    return put


@pytest.fixture()
def library(app, ctx, media, admin):
    """Two libraries; scan() runs one scan on the app's loop."""
    root = ctx.settings.media_roots[0]
    r = admin.put("/api/admin/libraries", json={"libraries": [{"kind": "movies", "path": f"{root}/movies"}, {"kind": "shows", "path": f"{root}/tv"}]})
    assert r.status_code == 200, r.text

    class L:
        lib = app.state.lib

        @staticmethod
        def scan():
            while app.state.lib.scanning:
                time.sleep(0.02)
            return admin.portal.call(app.state.lib.scan)
    return L
