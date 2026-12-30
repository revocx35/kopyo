"""Media libraries on disk: browse their structure (for the agent) and place finished downloads into them.

Every path the agent names is relative to the library root and checked here: no absolute paths, no `..`, no
hidden or control-character components, no symlinks on the way, and the final file must not exist yet. Only
media file types of the library's kind are accepted (an agent can't drop a script or an .exe into a library
other software reads).
"""

from __future__ import annotations

import contextlib
import os
import stat
import tempfile
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from .. import files

VIDEO = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".ogv"}
SUBS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup"}
AUDIO = {".mka", ".aac", ".ac3", ".eac3", ".opus", ".mp3", ".flac", ".ogg", ".wav"}
ART = {".jpg", ".jpeg", ".png", ".webp", ".nfo"}
ALLOWED = {"movies": VIDEO | SUBS | AUDIO | ART, "shows": VIDEO | SUBS | AUDIO | ART}
MAX_COMPONENT = 200
MAX_PATH = 900


class LibraryError(Exception):
    pass


def clean_rel(rel: str) -> PurePosixPath:
    """A safe relative path inside a library, or LibraryError."""
    rel = unicodedata.normalize("NFC", (rel or "").strip()).replace("\\", "/")
    if not rel or rel.startswith("/") or len(rel.encode()) > MAX_PATH:
        raise LibraryError("give a path relative to the library root, e.g. 'Movie Title (2024)/Movie Title (2024).mkv'")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts:
        raise LibraryError("empty path")
    for p in parts:
        if p == ".." or p.startswith(".") or any(ord(ch) < 32 or ch in '\x7f<>:"|?*' for ch in p):
            raise LibraryError(f"invalid path component {p!r} (no '..', hidden names or < > : \" | ? *)")
        if len(p.encode()) > MAX_COMPONENT or p != p.strip() or p.endswith("."):
            raise LibraryError(f"invalid path component {p!r} (too long, or spaces/dot at the end)")
    return PurePosixPath(*parts)


def check_ext(kind: str, rel: PurePosixPath) -> None:
    ext = rel.suffix.lower()
    if ext not in ALLOWED[kind]:
        raise LibraryError(f"'{ext or rel.name}' files can't go into a {kind} library "
                           f"(allowed: {', '.join(sorted(ALLOWED[kind]))})")


def _inside(root: Path, rel: PurePosixPath, create: bool = False) -> Path:
    """root/rel with every existing component checked: directories only, never a symlink."""
    cur = root
    for i, part in enumerate(rel.parts):
        cur = cur / part
        last = i == len(rel.parts) - 1
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if create and not last:
                os.mkdir(cur, 0o775)
                continue
            if last:
                return cur
            raise LibraryError(f"{'/'.join(rel.parts[:i + 1])} does not exist") from None
        if stat.S_ISLNK(st.st_mode):
            raise LibraryError(f"{'/'.join(rel.parts[:i + 1])} is a symbolic link")
        if not last and not stat.S_ISDIR(st.st_mode):
            raise LibraryError(f"{'/'.join(rel.parts[:i + 1])} is a file, not a folder")
    return cur


def root_of(path: str, allowed_roots: list[str]) -> Path:
    p = Path(path)
    real = os.path.realpath(p)
    if not any(real == os.path.realpath(r) or real.startswith(os.path.realpath(r).rstrip("/") + "/")
               for r in allowed_roots):
        raise LibraryError(f"{path} is outside the allowed library roots ({', '.join(allowed_roots)})")
    if not p.is_dir():
        raise LibraryError(f"{path} is not a folder (is the share mounted?)")
    return p


def tree(root: Path, rel: str = "", depth: int = 1, limit: int = 400) -> dict:
    """The folder structure below root/rel: folders (with their entries down to `depth`) and files with sizes."""
    base = _inside(root, clean_rel(rel)) if rel.strip(" /") else root
    if not base.is_dir():
        raise LibraryError(f"{rel} is not a folder")
    count = 0
    truncated = False

    def walk(d: Path, level: int) -> list[dict]:
        nonlocal count, truncated
        out: list[dict] = []
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name.lower())
        except OSError as e:
            return [{"error": e.__class__.__name__}]
        for e in entries:
            if e.name.startswith("."):
                continue
            if count >= limit:
                truncated = True
                break
            count += 1
            if e.is_symlink():
                continue
            if e.is_dir():
                item: dict = {"name": e.name + "/"}
                if level < depth:
                    item["entries"] = walk(Path(e.path), level + 1)
                out.append(item)
            elif e.is_file():
                out.append({"name": e.name, "size": e.stat().st_size})
        return out

    entries = walk(base, 1)
    return {"path": rel.strip("/") or ".", "entries": entries, "truncated": truncated,
            **({"note": f"only the first {limit} entries; narrow it down with a path"} if truncated else {})}


def find(root: Path, query: str, limit: int = 50, max_depth: int = 3) -> list[str]:
    """Folders and files whose name contains every word of `query` (case-insensitive), up to 3 levels deep."""
    words = [w for w in unicodedata.normalize("NFC", query).lower().split() if w]
    if not words:
        return []
    hits: list[str] = []
    seen = 0
    stack = [(root, 0)]
    while stack and len(hits) < limit and seen < 50_000:
        d, level = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            seen += 1
            if e.name.startswith(".") or e.is_symlink():
                continue
            name = e.name.lower()
            rel = os.path.relpath(e.path, root)
            if all(w in name for w in words):
                hits.append(rel + ("/" if e.is_dir() else ""))
            if e.is_dir() and level + 1 < max_depth:
                stack.append((Path(e.path), level + 1))
    return sorted(hits)[:limit]


def _copy(src: Path, o: BinaryIO, ok: Callable[[], bool]) -> None:
    checked = time.monotonic()
    with open(src, "rb") as f:
        while chunk := f.read(4 * 1024 * 1024):
            o.write(chunk)
            if time.monotonic() - checked > 1:
                checked = time.monotonic()
                if not ok():
                    raise LibraryError("the request has ended")
        o.flush()
        os.fsync(o.fileno())


def which(st: os.stat_result) -> str:
    return f"{st.st_dev}:{st.st_ino}"


def place(src: Path, root: Path, kind: str, rel: str, ok: Callable[[], bool] = lambda: True,
          made: Callable[[str], object] = lambda which: None) -> tuple[str, int, os.stat_result]:
    """Put the finished upload `src` at root/rel (folders created), never over another file. `src` stays: it goes when the
    import is written down. `ok` is asked during a long copy and right before the file appears: a cancelled request leaves
    nothing behind. `made` is told which file is ours before a copy under the real name begins. Returns (rel path, size, what the new file is, for take_back())."""
    r = clean_rel(rel)
    check_ext(kind, r)
    dest = _inside(root, r, create=True)
    taken = LibraryError(f"{r} already exists in the library; pick another name or skip it")
    if os.path.lexists(dest):
        raise taken
    size = src.stat().st_size
    os.chmod(src, 0o664)
    if not ok():
        raise LibraryError("the request has ended")
    st = os.lstat(src)
    try:
        os.link(src, dest, follow_symlinks=False)       # same file system: no copy, and never over an existing file
    except FileExistsError:
        raise taken from None
    except OSError:                                     # staging on local disk, library on NFS
        st = _across(src, dest, taken, ok, made)
    return str(r), size, st


def was_placed(src: Path, root: Path, rel: str, made: str) -> bool:
    """After a crash: is root/rel the whole upload `src` already? Judged by content, as others write there too. A
    copy of ours that was cut off is removed: only the very file `made` names, never one that just looks like it."""
    try:
        dest = _inside(root, clean_rel(rel))
        a, b = os.lstat(dest), os.stat(src)
        if (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino):
            return True
        if not stat.S_ISREG(a.st_mode) or a.st_size > b.st_size:
            return False
        with open(src, "rb") as f, open(dest, "rb") as g:
            while chunk := g.read(1024 * 1024):
                if f.read(len(chunk)) != chunk:
                    return False
        if a.st_size < b.st_size and made == which(a):
            files.remove(str(dest), files.same_as(a))
        return a.st_size == b.st_size
    except (OSError, LibraryError):
        return False


def take_back(root: Path, rel: str, st: os.stat_result) -> None:
    """The request ended at the very moment its file appeared."""
    files.remove(str(_inside(root, clean_rel(rel), create=False)), files.same_as(st))


def _across(src: Path, dest: Path, taken: LibraryError, ok: Callable[[], bool], made: Callable[[str], object]) -> os.stat_result:
    """Copy next to the target under a name of our own, then give it the real name if that is still free."""
    for old in dest.parent.glob(".kopyo-*.part"):                       # from a crash
        with contextlib.suppress(OSError):
            if time.time() - old.lstat().st_mtime > 86400:
                old.unlink()
    fd, name = tempfile.mkstemp(dir=dest.parent, prefix=".kopyo-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as part:
            _copy(src, part, ok)
        os.chmod(name, 0o664)
        if not ok():
            raise LibraryError("the request has ended")
        try:
            os.link(name, dest)
            return os.lstat(name)
        except FileExistsError:
            raise taken from None
        except OSError:
            pass
        try:
            st = os.lstat(name)
            files.rename_new(name, str(dest))
            return st
        except FileExistsError:
            raise taken from None
        except OSError:
            pass
        # neither works here: write into a file that only we can have created
        def fill(out: BinaryIO) -> None:
            made(which(os.fstat(out.fileno())))
            _copy(Path(name), out, ok)
        try:
            return files.write_new(str(dest), fill)
        except FileExistsError:
            raise taken from None
    finally:
        Path(name).unlink(missing_ok=True)
