"""ADM's own database (adm.db): jobs, their events, uploads and imports. Kopyo's requests point at a job by id."""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, year TEXT NOT NULL DEFAULT '',
  details TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '', library_id TEXT NOT NULL,
  folder TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL, stage TEXT NOT NULL DEFAULT '', progress REAL, message TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
  session_id TEXT NOT NULL DEFAULT '', session_name TEXT NOT NULL DEFAULT '', session_turns INTEGER NOT NULL DEFAULT 0,
  token_hash TEXT NOT NULL DEFAULT '', nudges INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
  runner TEXT NOT NULL DEFAULT 'telerouter', model TEXT NOT NULL DEFAULT '', runtime TEXT NOT NULL DEFAULT '{}',
  created REAL NOT NULL, updated REAL NOT NULL, started REAL, finished REAL);
CREATE INDEX IF NOT EXISTS requests_state ON requests(state);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_req ON events(request_id, id);
CREATE TABLE IF NOT EXISTS uploads (
  id TEXT PRIMARY KEY, request_id TEXT NOT NULL, filename TEXT NOT NULL, size INTEGER NOT NULL CHECK (size > 0),
  received INTEGER NOT NULL DEFAULT 0 CHECK (received BETWEEN 0 AND size), state TEXT NOT NULL,
  token_hash TEXT NOT NULL DEFAULT '', placed TEXT NOT NULL DEFAULT '', made TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS imports (
  id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL, library_id TEXT NOT NULL, path TEXT NOT NULL,
  size INTEGER NOT NULL, at REAL NOT NULL);
"""

ACTIVE = ("starting", "working")
FINISHED = ("done", "failed", "cancelled")
STALE_S = 300.0                # agents are asked for a percentage every two minutes


SECRET = re.compile(r"\b(ad[juw])_[A-Za-z0-9_-]{16,}")


def hide(text: str) -> str:
    """Job and upload tokens stand in the commands agents run and repeat: they must not end up in what is kept or shown."""
    return SECRET.sub(r"\1_[hidden]", text)


def _hidden(kw: dict) -> dict:
    return {k: hide(v) if isinstance(v, str) else v for k, v in kw.items()}


class Db:
    """SQLite with one connection and a lock: every call is short (a few rows), so it runs on the event loop."""

    def __init__(self, path: Path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        os.chmod(path, 0o600)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.lock = threading.Lock()

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args: tuple = ()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, args)
            return cur.lastrowid or cur.rowcount

    # -- requests ---------------------------------------------------------------------------------
    def new_request(self, kind: str, title: str, year: str, details: str, notes: str, library_id: str, folder: str = "",
                    runner: str = "telerouter", model: str = "") -> dict:
        rid = "r_" + secrets.token_hex(5)
        now = time.time()
        self.x("INSERT INTO requests (id, kind, title, year, details, notes, library_id, folder, state, created, updated, "
               "runner, model) VALUES (?,?,?,?,?,?,?,?,'queued',?,?,?,?)",
               (rid, kind, title, year, details, notes, library_id, folder, now, now, runner, model))
        self.event(rid, "state", "queued")
        return self.request(rid)

    def request(self, rid: str) -> dict | None:
        return self.one("SELECT * FROM requests WHERE id=?", (rid,))

    def requests(self, limit: int = 200, state: str = "") -> list[dict]:
        if state:
            return self.q("SELECT * FROM requests WHERE state=? ORDER BY created DESC LIMIT ?", (state, limit))
        return self.q("SELECT * FROM requests ORDER BY created DESC LIMIT ?", (limit,))

    def update(self, rid: str, **kw) -> None:
        if not kw:
            return
        kw = _hidden(kw) | {"updated": time.time()}
        cols = ", ".join(f"{k}=?" for k in kw)
        self.x(f"UPDATE requests SET {cols} WHERE id=?", (*kw.values(), rid))

    def move(self, rid: str, expect: tuple[str, ...], **kw) -> bool:
        """Change a job only while it is still in one of `expect`: someone may have cancelled it during an await."""
        kw = _hidden(kw) | {"updated": time.time()}
        with self.lock:
            return self.conn.execute(f"UPDATE requests SET {', '.join(f'{k}=?' for k in kw)} WHERE id=? AND state IN ({','.join('?' * len(expect))})",
                                     (*kw.values(), rid, *expect)).rowcount > 0

    def outstanding(self) -> list[dict]:
        return self.q("SELECT * FROM requests WHERE state IN ('queued','starting','working') ORDER BY created")

    def to_clean(self) -> list[dict]:
        return self.q("SELECT * FROM requests WHERE state IN ('done','failed','cancelled') AND runtime LIKE '%\"cleanup_after\"%'")

    def upload_backlog(self) -> int:
        """Bytes still to come for uploads that were announced."""
        return int(self.one("SELECT COALESCE(SUM(u.size - u.received), 0) AS n FROM uploads u JOIN requests r ON r.id=u.request_id "
                            "WHERE u.state='open' AND r.state IN ('starting','working')")["n"])

    def runtime(self, rid: str) -> dict:
        r = self.one("SELECT runtime FROM requests WHERE id=?", (rid,))
        try:
            return json.loads(r["runtime"]) if r else {}
        except ValueError:
            return {}

    def set_runtime(self, rid: str, rt: dict) -> None:
        self.update(rid, runtime=json.dumps(rt))

    def by_token(self, token_hash: str) -> dict | None:
        if not token_hash:
            return None
        return self.one("SELECT * FROM requests WHERE token_hash=?", (token_hash,))

    def delete_request(self, rid: str) -> None:
        for t in ("events", "uploads", "imports"):
            self.x(f"DELETE FROM {t} WHERE request_id=?", (rid,))
        self.x("DELETE FROM requests WHERE id=?", (rid,))

    # -- events -----------------------------------------------------------------------------------
    def event(self, rid: str, kind: str, text: str) -> None:
        self.x("INSERT INTO events (request_id, at, kind, text) VALUES (?,?,?,?)", (rid, time.time(), kind, hide(text)[:4000]))

    def percent(self, job: dict) -> float | None:
        """The job's progress worth showing. Agents tell a download's percentage and may then forget about it: an old one is
        worse than none. (`updated` won't do as its age, other things change it too.)"""
        if job["state"] != "working" or job["progress"] is None:
            return None
        if job["stage"] == "downloading":
            told = self.one("SELECT MAX(at) AS at FROM events WHERE request_id=? AND kind='progress'", (job["id"],))["at"]
            if not told or time.time() - told > STALE_S:
                return None
        return job["progress"]

    def events(self, rid: str, after: int = 0, limit: int = 500) -> list[dict]:
        return self.q("SELECT * FROM events WHERE request_id=? AND id>? ORDER BY id LIMIT ?", (rid, after, limit))

    # -- uploads / imports ------------------------------------------------------------------------
    def new_upload(self, rid: str, filename: str, size: int, token_hash: str) -> dict:
        uid = "u_" + secrets.token_hex(8)
        now = time.time()
        self.x("INSERT INTO uploads (id, request_id, filename, size, state, token_hash, created, updated) "
               "VALUES (?,?,?,?,?,?,?,?)", (uid, rid, filename, size, "open", token_hash, now, now))
        return self.upload(uid)

    def upload(self, uid: str) -> dict | None:
        return self.one("SELECT * FROM uploads WHERE id=?", (uid,))

    def uploads(self, rid: str) -> list[dict]:
        return self.q("SELECT * FROM uploads WHERE request_id=? ORDER BY created", (rid,))

    def set_upload(self, uid: str, **kw) -> None:
        kw["updated"] = time.time()
        cols = ", ".join(f"{k}=?" for k in kw)
        self.x(f"UPDATE uploads SET {cols} WHERE id=?", (*kw.values(), uid))

    def imported(self, uid: str, rid: str, lid: str, path: str, size: int) -> None:
        now = time.time()
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self.conn.execute("UPDATE uploads SET state='imported', placed=?, updated=? WHERE id=?", (path, now, uid))
                self.conn.execute("INSERT INTO imports (request_id, library_id, path, size, at) VALUES (?,?,?,?,?)", (rid, lid, path, size, now))
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    def imports(self, rid: str) -> list[dict]:
        return self.q("SELECT * FROM imports WHERE request_id=? ORDER BY id", (rid,))

    def close(self) -> None:
        with self.lock:
            self.conn.close()
