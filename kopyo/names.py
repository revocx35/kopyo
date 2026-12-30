"""Reading titles, years and episode numbers out of folder and file names."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

VIDEO = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".ogv"}
SUBS = {".srt", ".vtt", ".ass", ".ssa"}
AUDIO = {".mka", ".aac", ".ac3", ".eac3", ".opus", ".mp3", ".flac"}
SKIP_DIRS = {"extras", "featurettes", "behind the scenes", "deleted scenes", "interviews", "trailers", "samples", "sample",
             "shorts", "scenes", "other", "subs", "subtitles", "@eadir", "#recycle", "lost+found"}
SKIP_FILE = re.compile(r"(^|[ ._-])(sample|trailer|featurette|behindthescenes|deleted|interview)$", re.IGNORECASE)
YEAR = re.compile(r"[(\[. _](19\d\d|20\d\d)(?=[)\]. _]|$)")
SXE = re.compile(r"(?<![a-z0-9])s(\d{1,3})[ ._-]*e(\d{1,4})((?:[ ._-]*e\d{1,4})*)(?:-(\d{1,3})(?![0-9a-z]))?", re.IGNORECASE)
NXN = re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?!\d)", re.IGNORECASE)
SEASON_DIR = re.compile(r"^(?:season|series|sezon|staffel|saison|s)[ ._-]*(\d{1,3})\b", re.IGNORECASE)
PLAIN = re.compile(r"^(?:e|ep|episode|bölüm)?[ ._-]*(\d{1,3})(?=[ ._-]|$)", re.IGNORECASE)


def title_year(name: str) -> tuple[str, int | None]:
    """'Fury (2014)' -> ('Fury', 2014); 'Blade.Runner.2049.2017.1080p' -> ('Blade Runner 2049', 2017)."""
    years = [m for m in YEAR.finditer(name) if m.start() > 0]
    if years:
        bracketed = [m for m in years if name[m.start()] in "(["]
        m = (bracketed or years)[-1]
        name, year = name[:m.start()], int(m.group(1))
    else:
        year = None
        name = re.split(r"[. _\[(](?:480p|576p|720p|1080p|2160p|4k|web-?dl|webrip|blu-?ray|hdtv|x26[45]|h\.?26[45])\b", name, maxsplit=1, flags=re.IGNORECASE)[0]
    if " " not in name.strip():
        name = re.sub(r"[._]+", " ", name)
    return " ".join(name.replace("[", " ").replace("(", " ").split()).strip(" -"), year


def episode_of(rel: PurePosixPath) -> tuple[int, int, int] | None:
    """(season, first episode, last episode) of a file inside a show's folder."""
    stem = rel.stem
    m = SXE.search(stem)
    if m:
        s, e = int(m.group(1)), int(m.group(2))
        last = int(m.group(4) or (re.findall(r"\d+", m.group(3)) or [e])[-1])
        return s, e, last if e <= last <= e + 30 else e
    m = NXN.search(stem)
    if m:
        return int(m.group(1)), int(m.group(2)), int(m.group(2))
    for part in reversed(rel.parts[:-1]):       # Season 2/05 - Name.mkv
        d = SEASON_DIR.match(part)
        n = PLAIN.match(stem) if d else None
        if d and n:
            return int(d.group(1)), int(n.group(1)), int(n.group(1))
    return None


def show_of(file: str) -> str:
    """The show a loose episode file belongs to: 'Dark.Winds.S01E02.1080p.mkv' -> 'Dark Winds'."""
    stem = PurePosixPath(file).stem
    m = SXE.search(stem) or NXN.search(stem)
    title, year = title_year(stem[:m.start()]) if m else (stem, None)
    return (f"{title} ({year})" if year else title) or stem


def is_video(name: str) -> bool:
    p = PurePosixPath(name)
    return p.suffix.lower() in VIDEO and not name.startswith(".") and not SKIP_FILE.search(p.stem)
