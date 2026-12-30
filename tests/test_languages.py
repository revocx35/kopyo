"""The subtitle and sound menus show English and the languages of the countries chosen for native titles."""

from __future__ import annotations

import json

from kopyo import languages
from kopyo.config import LANGS, Config
from kopyo.countries import COUNTRIES


def cfg(*countries, subs=("en",)):
    return Config(native={"countries": list(countries)}, subtitles={"languages": list(subs)})


def test_which_languages():
    assert languages.shown(cfg()) == LANGS                                       # no country: nothing is hidden
    assert set(languages.shown(cfg("TR"))) == {"en", "tr"}
    assert set(languages.shown(cfg("TR", "JP"))) == {"en", "tr", "ja"}
    assert set(languages.shown(cfg("GE"))) == {"en"}                             # Georgian is not one Kopyo knows
    assert set(languages.shown(cfg("TR", subs=["de"]))) == {"en", "tr", "de"}    # fetched for everything, so not hidden
    assert set(languages.SPOKEN) == set(LANGS) - {"en"}
    assert {c for where in languages.SPOKEN.values() for c in where.split()} <= set(COUNTRIES)


def test_sound_never_disappears():
    def t(*langs):
        return [{"index": i, "lang": x} for i, x in enumerate(langs)]

    def left(tracks, playing=None):
        return [x["lang"] for x in languages.sound(cfg("TR"), tracks, playing)]
    assert left(t("it", "en", "ru", "")) == ["en", ""]
    assert left(t("it", "en", "ru"), playing=0) == ["it", "en"]
    assert left(t("it", "ru")) == ["it", "ru"]                                   # none of them: the viewer still has to choose


def test_answers_follow_the_setting(admin, library, media, ctx):
    media("movies/Fury (2014)/Fury (2014).mkv")
    library.scan()
    m = ctx.db.one("SELECT id, probe FROM media WHERE gone=0")
    info, mid = json.loads(m["probe"]), m["id"]
    a = info["audio"][0]
    info["audio"] = [a | {"lang": "en", "default": True}, a | {"index": 90, "lang": "it", "default": False}]
    s = {"codec": "subrip", "text": True, "forced": False, "hi": False, "title": "", "default": False}
    info["subs"] = [s | {"index": 91 + i, "lang": x} for i, x in enumerate(["en", "it", "tr", ""])]
    ctx.db.x("UPDATE media SET probe=? WHERE id=?", (json.dumps(info), mid))

    def seen():
        extras = admin.get(f"/api/media/{mid}").json()
        play = admin.post("/api/play", json={"media_id": mid, "caps": ["h264"]}).json()
        out = [extras["names"], [x["lang"] for x in extras["subtitles"]], [x["lang"] for x in play["audios"]],
               [x["lang"] for x in admin.get(f"/api/media/{mid}/dubs").json()["audios"]],
               [x["lang"] for x in admin.get(f"/api/media/{mid}/offline").json()["audios"]]]
        assert admin.delete(f"/api/play/{play['id']}").status_code == 200
        return out
    assert seen() == [LANGS, ["en", "it", "tr", ""], ["en", "it"], ["en", "it"], ["en", "it"]]
    assert admin.put("/api/admin/settings/native", json={"countries": ["TR"]}).status_code == 200
    two = {"tr": "Turkish", "en": "English"}
    assert seen() == [two, ["en", "tr", ""], ["en"], ["en"], ["en"]]
    status = admin.get(f"/api/titles/{admin.get(f'/api/media/{mid}').json()['key']}/subtitles").json()
    assert status["names"] == two and {x["lang"] for x in status["languages"]} <= set(two)
