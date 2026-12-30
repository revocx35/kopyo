"""Which languages the subtitle and sound menus show: English and those of the countries chosen for native titles."""

from __future__ import annotations

import re

from .config import LANGS, Config

# Main languages of each country, as far as Kopyo knows them (config.LANGS). Countries that speak another one add nothing.
SPOKEN = {
    "tr": "TR CY", "de": "DE AT CH LI LU BE", "fr": "FR BE CH CA LU MC SN CI CM ML BF NE TG BJ GA CG CD GN MG HT GP MQ GF RE YT NC PF PM BL MF WF",
    "es": "ES MX AR CO CL PE VE EC GT CU BO DO HN PY SV NI CR PA UY PR GQ", "it": "IT SM VA CH", "pt": "PT AO MZ CV GW ST TL", "pt-BR": "BR",
    "nl": "NL BE SR AW CW SX BQ", "pl": "PL", "ru": "RU BY KZ KG", "uk": "UA",
    "ar": "SA AE EG IQ JO KW LB LY MA MR OM PS QA SD SY TN YE BH DZ DJ KM SO TD EH", "he": "IL", "el": "GR CY", "ro": "RO MD", "hu": "HU",
    "cs": "CZ", "sk": "SK", "sv": "SE FI AX", "no": "NO SJ", "da": "DK GL FO", "fi": "FI", "bg": "BG", "hr": "HR BA", "sr": "RS BA ME",
    "sl": "SI", "fa": "IR AF TJ", "hi": "IN", "id": "ID", "vi": "VN", "th": "TH", "ja": "JP", "ko": "KR KP", "zh": "CN TW HK MO SG"}


def shown(cfg: Config) -> dict[str, str]:
    """Code and name. Without a country everything, as before. What the admin has fetched for every title stays visible too."""
    if not cfg.native.countries:
        return LANGS
    chosen = set(cfg.native.countries)
    codes = {"en", *cfg.subtitles.languages, *(code for code, where in SPOKEN.items() if chosen.intersection(where.split()))}
    return {code: name for code, name in LANGS.items() if code in codes}


def subtitles(cfg: Config, tracks: list[dict]) -> list[dict]:
    """Those without a language stay: nobody can tell what they are."""
    names = shown(cfg)
    return tracks if names is LANGS else [t for t in tracks if not t["lang"] or t["lang"] in names]


def sound(cfg: Config, tracks: list[dict], playing: int | None = None) -> list[dict]:
    """The track that is playing stays, and a film that has none of the languages keeps all it has."""
    names = shown(cfg)
    if names is LANGS or not any(t["lang"] in names for t in tracks):
        return tracks
    return [t for t in tracks if not t["lang"] or t["lang"] in names or t["index"] == playing]


def start(cfg: Config, tracks: list[dict]) -> int | None:
    """The track to begin with when the file's own first choice is in a language the menus hide. None: keep the file's choice."""
    names = shown(cfg)
    first = next((t for t in tracks if t.get("default")), tracks[0] if tracks else None)
    if names is LANGS or not first or not first["lang"] or first["lang"] in names:
        return None
    fits = [t for t in tracks if t["lang"] in names]
    talk = [t for t in fits if not re.search("comment|descri", t.get("title") or "", re.IGNORECASE)]        # not the director's remarks
    return (talk or fits)[0]["index"] if fits else None
