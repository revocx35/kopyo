"""Which titles stand together on the home screen: rows by genre, what is featured, and what resembles a title.

Pure functions over library cards, so that they can be judged without a server. A title has up to four genres. Shown in
every one of them, a small library would repeat itself in each row, so a title stands on at most two genre rows."""

from __future__ import annotations

import zlib
from collections import Counter

# Neighbours share a shelf, as in a shop. The words are the catalogue's own and those of Radarr's and Sonarr's sources.
SHELVES = {
    "action": ("Action and adventure", {"action", "adventure", "action & adventure"}),
    "scifi": ("Sci-Fi and fantasy", {"sci-fi", "science fiction", "fantasy", "sci-fi & fantasy"}),
    "crime": ("Crime and mystery", {"crime", "mystery"}),
    "comedy": ("Comedy", {"comedy"}),
    "thriller": ("Thriller", {"thriller", "suspense"}),
    "drama": ("Drama", {"drama", "soap"}),
    "family": ("Animation and family", {"animation", "family", "children", "kids", "anime"}),
    "horror": ("Horror", {"horror"}),
    "romance": ("Romance", {"romance"}),
    "documentary": ("Documentary", {"documentary"}),
    "history": ("History and war", {"history", "war", "biography", "war & politics"}),
    "music": ("Music", {"music", "musical"}),
    "western": ("Western", {"western"}),
    "reality": ("Reality and talk", {"reality", "reality-tv", "talk", "talk-show", "talk show", "game-show", "game show", "news"}),
    "sport": ("Sport", {"sport", "sports"}),
}
_SHELF_OF = {word: key for key, (_name, words) in SHELVES.items() for word in words}
MIN_ROW = 5                     # fewer look like a mistake
FILL_TO = 8                     # about one screen: rows with fewer are filled with titles that stand on one other row
SPLIT_AT = 12                   # with this many films and this many shows, each gets a row
MAX_ROW = 24                    # the rest is behind "See all"


def shelves_of(card: dict) -> list[str]:
    return list(dict.fromkeys(_SHELF_OF[g.lower()] for g in card["genres"] if g.lower() in _SHELF_OF))


def _order(card: dict, day: int) -> float:
    """Good ones first, but not the same ones every day. Seen ones come last."""
    luck = zlib.crc32(f"{card['key']}/{day}".encode()) / 2 ** 32
    return bool(card.get("seen")) * 10 - float(card["rating"] or 6) - 2.5 * luck


def rows(cards: list[dict], day: int = 0) -> list[dict]:
    """Rows of {id, kind, name, count, titles}; kind is '' for films and shows together."""
    pools: list[tuple[str, str, list[dict]]] = []
    for key in SHELVES:
        pool = sorted((c for c in cards if key in shelves_of(c)), key=lambda c: _order(c, day))
        parts = {k: [c for c in pool if c["kind"] == k] for k in ("movie", "show")}
        if all(len(p) >= SPLIT_AT for p in parts.values()):
            pools += [(key, k, p) for k, p in parts.items()]
        elif len(pool) >= MIN_ROW:
            pools.append((key, "", pool))
    used: Counter[str] = Counter()
    out = []
    # The rare genres choose first. Otherwise everything would be drama.
    for key, kind, pool in sorted(pools, key=lambda p: len(p[2])):
        row = [c for c in pool if not used[c["key"]]]
        if len(row) < 3:
            continue                                # nothing but repetition
        row += [c for c in pool if used[c["key"]] == 1][:max(0, FILL_TO - len(row))]
        if len(row) < MIN_ROW:
            continue
        row = sorted(row, key=lambda c: _order(c, day))[:MAX_ROW]
        used.update(c["key"] for c in row)
        name = SHELVES[key][0] + {"movie": " movies", "show": " shows", "": ""}[kind]
        out.append({"id": key, "kind": kind, "name": name, "count": len(pool), "titles": row})
    return sorted(out, key=lambda r: -len(r["titles"]))


def recent_count(total: int) -> int:
    """How many of the newest to show: all of a tiny library, but not half of a small one again in one row."""
    return total if total <= 8 else min(20, max(8, total * 2 // 5))


def featured(newest: list[dict], skip: set[str], day: int = 0, n: int = 6) -> list[dict]:
    """For the top of the page: the newest unseen titles, then good ones that change daily. Only with artwork and a text."""
    good = [c for c in newest if c["imdb"] and c["overview"]]
    fresh = [c for c in good if not c.get("seen") and c["key"] not in skip]
    first = fresh[:3]
    rest = sorted((c for c in fresh[3:]), key=lambda c: _order(c, day))
    return (first + rest)[:n] or good[:n] or newest[:1]


def similar(card: dict, cards: list[dict], n: int = 14) -> list[dict]:
    """Others that share its genres, those that share the most first."""
    mine = {g.lower() for g in card["genres"]}

    def score(c: dict) -> float:
        theirs = {g.lower() for g in c["genres"]}
        return len(mine & theirs) / len(mine | theirs) + float(c["rating"] or 6) / 40 + (c["kind"] == card["kind"]) * 0.1
    near = [c for c in cards if c["key"] != card["key"] and mine & {g.lower() for g in c["genres"]}]
    return sorted(near, key=score, reverse=True)[:n]
