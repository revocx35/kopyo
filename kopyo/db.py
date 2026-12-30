"""SQLite. One connection and a lock; every statement is short, so calls run on the event loop."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE, password_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('admin','member')), totp_secret TEXT NOT NULL DEFAULT '',
  totp_enabled INTEGER NOT NULL DEFAULT 0, disabled INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
  last_seen REAL, prefs TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS sessions (
  id_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, csrf TEXT NOT NULL,
  created REAL NOT NULL, last_seen REAL NOT NULL, pending_totp INTEGER NOT NULL DEFAULT 0,
  agent TEXT NOT NULL DEFAULT '', ip TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS titles (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL CHECK (kind IN ('movie','show')), folder TEXT NOT NULL,
  imdb TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, year INTEGER, info TEXT NOT NULL DEFAULT '{}',
  added REAL NOT NULL, checked REAL NOT NULL DEFAULT 0, UNIQUE (kind, folder));
CREATE INDEX IF NOT EXISTS titles_imdb ON titles(imdb);
CREATE TABLE IF NOT EXISTS media (
  id INTEGER PRIMARY KEY AUTOINCREMENT, title_id INTEGER NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
  season INTEGER NOT NULL DEFAULT 0, episode INTEGER NOT NULL DEFAULT 0, episode_end INTEGER NOT NULL DEFAULT 0,
  path TEXT NOT NULL UNIQUE, size INTEGER NOT NULL, mtime REAL NOT NULL, duration REAL NOT NULL DEFAULT 0,
  probe TEXT NOT NULL DEFAULT '', added REAL NOT NULL, markers_at REAL NOT NULL DEFAULT 0,
  gone REAL NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS media_title ON media(title_id, season, episode);
CREATE TABLE IF NOT EXISTS subtitle_extractions (
  media_id INTEGER PRIMARY KEY REFERENCES media(id) ON DELETE CASCADE, queued REAL NOT NULL);
CREATE TABLE IF NOT EXISTS markers (
  media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE, kind TEXT NOT NULL CHECK (kind IN ('intro','credits')),
  start REAL NOT NULL, "end" REAL NOT NULL, source TEXT NOT NULL, PRIMARY KEY (media_id, kind));
CREATE TABLE IF NOT EXISTS fingerprints (
  media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE, part TEXT NOT NULL, offset REAL NOT NULL,
  data BLOB NOT NULL, PRIMARY KEY (media_id, part));
CREATE TABLE IF NOT EXISTS progress (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, title_id INTEGER NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
  season INTEGER NOT NULL, episode INTEGER NOT NULL, position REAL NOT NULL, duration REAL NOT NULL,
  watched INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL, PRIMARY KEY (user_id, title_id, season, episode));
CREATE TABLE IF NOT EXISTS unwatched (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, title_id INTEGER NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
  season INTEGER NOT NULL, episode INTEGER NOT NULL, at REAL NOT NULL, PRIMARY KEY (user_id, title_id, season, episode));
-- jellyfin.py: who is who there, and per Jellyfin item what both sides said when they last agreed
CREATE TABLE IF NOT EXISTS jellyfin_links (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, jf_user TEXT NOT NULL UNIQUE, jf_name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jellyfin_state (
  user_id INTEGER NOT NULL REFERENCES jellyfin_links(user_id) ON DELETE CASCADE, item TEXT NOT NULL,
  jf_watched INTEGER NOT NULL, jf_position REAL NOT NULL, watched INTEGER NOT NULL, position REAL NOT NULL,
  at REAL NOT NULL, PRIMARY KEY (user_id, item));
CREATE TABLE IF NOT EXISTS subtitles (
  id INTEGER PRIMARY KEY AUTOINCREMENT, media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
  lang TEXT NOT NULL, path TEXT NOT NULL UNIQUE, source TEXT NOT NULL, release TEXT NOT NULL DEFAULT '',
  hi INTEGER NOT NULL DEFAULT 0, forced INTEGER NOT NULL DEFAULT 0, added REAL NOT NULL, mark TEXT NOT NULL DEFAULT '');
-- how many seconds later somebody wants to see them. season -1: the whole show, episode -1: the whole season
CREATE TABLE IF NOT EXISTS subtitle_delays (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, title_id INTEGER NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
  season INTEGER NOT NULL, episode INTEGER NOT NULL, lang TEXT NOT NULL, seconds REAL NOT NULL,
  PRIMARY KEY (user_id, title_id, season, episode, lang));
CREATE TABLE IF NOT EXISTS subtitle_jobs (
  media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE, lang TEXT NOT NULL, state TEXT NOT NULL,
  tries INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
  wanted INTEGER NOT NULL DEFAULT 0, skip TEXT NOT NULL DEFAULT '[]',
  replaces INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (media_id, lang));
CREATE TABLE IF NOT EXISTS dubs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
  lang TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', path TEXT NOT NULL UNIQUE,
  codec TEXT NOT NULL DEFAULT '', channels INTEGER NOT NULL DEFAULT 2,
  source TEXT NOT NULL DEFAULT 'file', sync_offset REAL NOT NULL DEFAULT 0,
  sync_ratio REAL NOT NULL DEFAULT 1, sync_confidence REAL NOT NULL DEFAULT 0,
  added REAL NOT NULL, mark TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS dubs_media ON dubs(media_id);
CREATE TABLE IF NOT EXISTS dub_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
  title_id INTEGER NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
  lang TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'episode', state TEXT NOT NULL,
  adm_id TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL, updated REAL NOT NULL, finished REAL);
CREATE INDEX IF NOT EXISTS dub_jobs_state ON dub_jobs(state);
CREATE TABLE IF NOT EXISTS requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  kind TEXT NOT NULL, imdb TEXT NOT NULL, title TEXT NOT NULL, year INTEGER, seasons TEXT NOT NULL DEFAULT '[]',
  state TEXT NOT NULL, arr_id INTEGER NOT NULL DEFAULT 0, progress REAL NOT NULL DEFAULT 0, speed REAL NOT NULL DEFAULT 0,
  eta REAL NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', data TEXT NOT NULL DEFAULT '{}',
  created REAL NOT NULL, updated REAL NOT NULL, finished REAL,
  hidden INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS requests_state ON requests(state);
CREATE TABLE IF NOT EXISTS request_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
  at REAL NOT NULL, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS offline (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE, height INTEGER NOT NULL, codec TEXT NOT NULL,
  audio INTEGER, state TEXT NOT NULL CHECK (state IN ('waiting','converting','ready','failed')),
  size INTEGER NOT NULL DEFAULT 0, mtime REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS facts (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS totp_used (key TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS meta_cache (key TEXT PRIMARY KEY, at REAL NOT NULL, body TEXT NOT NULL);
"""


class Db:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        os.chmod(path, 0o600)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.lock = threading.RLock()

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args: tuple = ()) -> int:
        """Run a write. Returns the number of rows it changed."""
        with self.lock:
            return self.conn.execute(sql, args).rowcount

    def insert(self, table: str, **kw) -> int:
        cols = ", ".join(f'"{k}"' for k in kw)
        with self.lock:
            return int(self.conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({','.join('?' * len(kw))})",
                                         tuple(kw.values())).lastrowid or 0)

    def update(self, table: str, row_id: int, **kw) -> int:
        return self.x(f"UPDATE {table} SET {', '.join(f'\"{k}\"=?' for k in kw)} WHERE id=?", (*kw.values(), row_id))

    @contextlib.contextmanager
    def tx(self):
        """Several writes as one. Holds the lock: no awaits inside."""
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    def close(self) -> None:
        with self.lock:
            self.conn.close()


def loads(s: str | None, default):
    try:
        return json.loads(s) if s else default
    except ValueError:
        return default
