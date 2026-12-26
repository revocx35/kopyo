"""The page itself: everything it refers to exists, nothing is inline, and nobody needs an account to load the shell."""
import re
from pathlib import Path

import pytest

from kopyo.web import STATIC

FILES = sorted(p.name for p in STATIC.iterdir())
SCRIPTS = [f for f in FILES if f.endswith(".js") and f != "hls.min.js"]


def test_shell_and_files_are_served(client):
    c = client()
    page = c.get("/")
    assert page.status_code == 200 and "script-src 'self'" in page.headers["content-security-policy"]
    assert not re.search(r"<style|style=|<script(?![^>]*src=)|\son\w+=|https?://", page.text)
    for ref in set(re.findall(r'(?:src|href)="(/[^"]+)"', page.text)):
        assert c.get(ref).status_code == 200, ref
    assert c.get("/manifest.webmanifest").json()["name"] == "Kopyo"
    for bad in ("..%2fweb.py", "index.html", ".env", "x.js"):
        assert c.get(f"/static/{bad}").status_code == 404


@pytest.mark.parametrize("name", [*SCRIPTS, "app.css"])
def test_references_exist_and_nothing_comes_from_elsewhere(name):
    text = Path(STATIC / name).read_text()
    for ref in re.findall(r"/static/([\w.-]+)|from '\./([\w.-]+)'", text):
        assert (STATIC / (ref[0] or ref[1])).is_file(), ref
    outside = set(re.findall(r"https?://[\w.:-]+", text)) - {"http://www.w3.org", "https://telerouter.lan:8443", "http://192.168.1.20:7878",
                                                            "http://192.168.1.20:8989", "http://192.168.1.20:8080", "http://192.168.1.20:8096"}
    assert not outside
    assert not re.search(r"insertAdjacentHTML|outerHTML|document\.write|\beval\(|new Function", text)
    # the only innerHTML is the fixed table of icon shapes
    assert len(re.findall(r"innerHTML", text)) == (1 if name == "ui.js" else 0)


def test_names_from_the_catalogue_are_plain_text(admin, world):
    world.titles["tt0000001"]["cast"] = ["Lupita Nyong&apos;o"]
    assert admin.get("/api/titles/tt0000001").json()["cast"] == ["Lupita Nyong'o"]
