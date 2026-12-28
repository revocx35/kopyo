"""The television version: its page, its stylesheet's limits, and the package for Samsung TVs."""
import importlib.util
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest

from kopyo.web import STATIC

TIZEN = Path(__file__).parent.parent / "tizen"
spec = importlib.util.spec_from_file_location("tizen_build", TIZEN / "build.py")
tizen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tizen)


def test_page_is_public_and_has_nothing_inline(client):
    c = client()
    page = c.get("/tv?hdr=1")
    assert page.status_code == 200 and "script-src 'self'" in page.headers["content-security-policy"]
    assert not re.search(r"<style|style=|<script(?![^>]*src=)|\son\w+=|https?://", page.text)
    for ref in set(re.findall(r'(?:src|href)="(/[^"]+)"', page.text)):
        assert c.get(ref).status_code == 200, ref
    assert c.get("/api/home").status_code == 401


def test_only_the_health_check_answers_other_sites(client):
    c = client()
    r = c.get("/api/health")
    assert r.json() == {"ok": True, "app": "kopyo"}
    assert r.headers["access-control-allow-origin"] == "*" and r.headers["cross-origin-resource-policy"] == "cross-origin"
    for path in ("/api/session", "/tv", "/api/home"):
        h = c.get(path).headers
        assert "access-control-allow-origin" not in h and h["cross-origin-resource-policy"] == "same-origin"


def test_stylesheet_uses_only_what_the_tv_knows():
    """Chromium 85, for ever: one unknown selector there drops the whole rule, silently."""
    css = re.sub(r"/\*.*?\*/", "", (STATIC / "tv.css").read_text(), flags=re.DOTALL)
    for new in ("color-mix(", "aspect-ratio", ":has(", ":focus-visible", ":is(", ":where(", "dvh", "svh", "@layer", "@container"):
        assert new not in css, new
    assert not re.search(r"[{;](inset|translate|rotate|scale|accent-color)\s*:", css)


def test_nothing_large_is_repainted_while_it_moves():
    """The TV's chip is slow: masks, moving colours and moving shadows made every step of the remote control stutter."""
    css = re.sub(r"/\*.*?\*/", "", (STATIC / "tv.css").read_text(), flags=re.DOTALL)
    assert "mask" not in css and "filter:" not in css
    rules = {name.strip(): body for name, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)}
    assert "transition" not in rules["body"]
    assert not re.search(r"transition:[^;}]*box-shadow", css)
    for moving in ("#room", ".hero", ".strip"):
        assert "will-change:transform" in rules[moving], moving


def test_package_for_one_server(tmp_path):
    with zipfile.ZipFile(tizen.build(tmp_path / "k.wgt", "https://kopyo.example.com/")) as z:
        assert {"config.xml", "index.html", "start.js", "start.css", "server.js", "icon.png"} == set(z.namelist())
        root, server = ElementTree.fromstring(z.read("config.xml")), z.read("server.js").decode()
        page = z.read("index.html").decode()
    assert root.find("{*}access").get("origin") == "https://kopyo.example.com"
    assert root.find("{http://tizen.org/ns/widgets}allow-navigation").text == "kopyo.example.com"
    assert re.fullmatch(r"[A-Za-z0-9]{10}", root.find("{http://tizen.org/ns/widgets}application").get("package"))
    assert '"https://kopyo.example.com"' in server
    for ref in re.findall(r'(?:src|href)="([\w.-]+)"', page):
        assert (TIZEN / "app" / ref).is_file(), ref


@pytest.mark.parametrize("bad", ["http://kopyo.example.com", "https://a:b@kopyo.example.com", "https://kopyo.example.com/x", 'https://a"b', "ftp://x"])
def test_package_refuses_unsafe_addresses(bad, tmp_path):
    with pytest.raises(ValueError):
        tizen.build(tmp_path / "k.wgt", bad)
