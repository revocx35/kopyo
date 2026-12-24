"""Changing files in folders that other programs write to as well: never destroying one that is not ours.

A look at a file and the change after it are two steps, and somebody can put another file there in between. So a file is
first moved aside (one step, whatever it is), then looked at, and put back when it turns out to be somebody else's."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import secrets
import stat
from collections.abc import Callable, Iterator
from typing import BinaryIO

Ours = Callable[[os.stat_result], bool]
Anchors = list[tuple[str, list[str]]]           # folders, and for each the roots it must really lie in
AT_FDCWD, RENAME_NOREPLACE = -100, 1
_renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)


def open_inside(path: str, anchors: Anchors, folder: bool = False) -> int:
    """Open a file (or folder) that belongs to one of `anchors`. What counts is what was opened,
    not what the path looked like before: nothing below the anchor may be a link. Returns the descriptor."""
    around = [x for x in anchors if path == x[0] or path.startswith(x[0] + "/")]
    anchor, roots = max(around, key=lambda x: len(x[0]), default=("", []))
    if not anchor:
        raise OSError(errno.EXDEV, "outside the library folders")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | (os.O_DIRECTORY if folder else 0) | (0 if path == anchor else os.O_NOFOLLOW))
    try:
        base = os.path.realpath(anchor)
        if os.readlink(f"/proc/self/fd/{fd}") != base + path[len(anchor):] or \
                not any(base == r or base.startswith(r.rstrip("/") + "/") for r in map(os.path.realpath, roots)):
            raise OSError(errno.ELOOP, "a link leads somewhere else")
        if not folder and not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a file")
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextlib.contextmanager
def held(path: str, anchors: Anchors) -> Iterator[str]:
    """`path` again, but through its opened folder: stays in that folder even when the folder is swapped for a link."""
    fd = open_inside(os.path.dirname(path), anchors, folder=True)
    try:
        yield f"/proc/self/fd/{fd}/{os.path.basename(path)}"
    finally:
        os.close(fd)


def take(path: str, ours: Ours) -> str:
    """Move our file at `path` aside. Returns its temporary name, or "" when there is none of ours."""
    try:
        if not ours(os.lstat(path)):
            return ""
        aside = os.path.join(os.path.dirname(path), f".kopyo-{secrets.token_hex(6)}.old")
        os.rename(path, aside)
    except OSError:
        return ""
    if ours(os.lstat(aside)):
        return aside
    put_back(aside, path)
    return ""


def rename_new(a: str, b: str) -> None:
    """rename() that fails with FileExistsError instead of replacing."""
    if _renameat2 is None:
        raise OSError(errno.ENOSYS, "no renameat2")
    if _renameat2(AT_FDCWD, os.fsencode(a), AT_FDCWD, os.fsencode(b), RENAME_NOREPLACE):
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))


def put_back(aside: str, path: str) -> None:
    for move in (rename_new, _link_new):
        try:
            return move(aside, path)
        except OSError:                         # taken again, or this file system can't do it
            pass
    os.rename(aside, f"{path}.{secrets.token_hex(3)}.kept")        # keep it where people can see it


def _link_new(a: str, b: str) -> None:
    os.link(a, b, follow_symlinks=False)
    os.unlink(a)


def remove(path: str, ours: Ours) -> bool:
    aside = take(path, ours)
    if aside:
        os.unlink(aside)
    return bool(aside)


def same_as(st: os.stat_result) -> Ours:
    return lambda now: (now.st_dev, now.st_ino) == (st.st_dev, st.st_ino)


def write_new(path: str, fill: Callable[[BinaryIO], object], mode: int = 0o664) -> os.stat_result:
    """Create `path` and let `fill` write it. FileExistsError when it exists; nothing stays behind when it fails."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    st = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as f:
            fill(f)
            f.flush()
            st = os.fstat(fd)
    except BaseException:
        with contextlib.suppress(OSError):
            remove(path, same_as(st))
        raise
    return st
