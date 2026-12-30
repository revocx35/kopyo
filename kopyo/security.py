"""Passwords (argon2id), random tokens (stored as hashes), TOTP, login throttling, server-side sessions.

Adapted from ADM / telerouter (MIT, same author): keep them in step when fixing a security bug."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

if TYPE_CHECKING:
    from .db import Db

MIN_PASSWORD_LENGTH = 10
_hasher = PasswordHasher(time_cost=3, memory_cost=64 * 1024, parallelism=2)   # argon2id
# Verifying against this keeps the timing of "no such user" equal to "wrong password".
_DUMMY_HASH = _hasher.hash(secrets.token_hex(16))


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, stored: str | None) -> bool:
    try:
        return _hasher.verify(stored or _DUMMY_HASH, password) and bool(stored)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_problem(password: str, username: str = "") -> str | None:
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"use at least {MIN_PASSWORD_LENGTH} characters"
    if len(password) > 256:
        return "too long"
    if username and username.lower() in password.lower():
        return "the password must not contain the user name"
    if len(set(password)) < 5:
        return "too repetitive"
    return None


# -- tokens -----------------------------------------------------------------------------------
def new_token(prefix: str) -> str:
    """256-bit random token with a readable prefix (e.g. "adj_" job token)."""
    return prefix + secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def token_matches(token: str, stored_hash: str) -> bool:
    return bool(stored_hash) and hmac.compare_digest(token_hash(token), stored_hash)


def bearer(headers) -> str:
    h = headers.get("authorization") or ""
    return h[7:].strip() if h[:7].lower() == "bearer " else ""


# -- TOTP -------------------------------------------------------------------------------------
def new_totp_secret() -> str:
    return pyotp.random_base32()


def totp_uri(secret: str, username: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name="Kopyo")


class TotpReplay:
    """Remembers used (secret, step) pairs so a code works once, also across a restart."""

    def __init__(self, db: Db) -> None:
        self.db = db

    def verify(self, secret: str, code: str, now: float | None = None) -> bool:
        code = "".join(code.split())
        if not secret or not re.fullmatch(r"[0-9]{6}", code):
            return False
        now = now or time.time()
        totp = pyotp.TOTP(secret)
        for drift in (-1, 0, 1):
            t = now + drift * 30
            if hmac.compare_digest(totp.at(t), code):
                key = f"{token_hash(secret)}:{int(t // 30)}"
                self.db.x("DELETE FROM totp_used WHERE at < ?", (now - 300,))
                return self.db.x("INSERT OR IGNORE INTO totp_used (key, at) VALUES (?,?)", (key, now)) == 1
        return False


# -- login throttle -----------------------------------------------------------------------------
class Locked(Exception):
    def __init__(self, retry_after: float):
        super().__init__(f"locked for {retry_after:.0f} s")
        self.retry_after = retry_after


class LoginThrottle:
    """Brute-force protection for logins, setup codes and enrollment codes (in memory).

    Per key (client IP, and separately the account name): after THRESHOLD failures every further
    attempt is locked for a time that doubles (30 s ... 1 h). Global: after GLOBAL_THRESHOLD
    failures from everywhere together, one attempt per lock period. `begin()` charges the attempt
    *before* the secret is checked; `success()` refunds it, so parallel requests can't race a lock.
    """

    THRESHOLD = 5
    BASE, CAP = 30.0, 3600.0
    GLOBAL_THRESHOLD = 50
    GLOBAL_BASE, GLOBAL_CAP = 30.0, 900.0
    IDLE_RESET = 24 * 3600.0

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._keys: dict[str, list[float]] = {}    # key -> [failures, locked_until, last_attempt]
        self._global_fails = 0
        self._global_locked_until = 0.0
        self._global_last = 0.0

    @staticmethod
    def _backoff(n: int, threshold: int, base: float, cap: float) -> float:
        return min(base * 2 ** min(20, max(0, n - threshold - 1)), cap)

    def _state(self, key: str, now: float) -> list[float] | None:
        st = self._keys.get(key)
        if st and st[1] <= now and now - st[2] > self.IDLE_RESET:
            del self._keys[key]
            return None
        return st

    def check(self, *keys: str) -> None:
        now = self._clock()
        for key in keys:
            st = self._state(key, now)
            if st and st[1] > now:
                raise Locked(st[1] - now)
        if self._global_locked_until > now:
            raise Locked(self._global_locked_until - now)

    def begin(self, *keys: str) -> None:
        """Charge one attempt for every key. Raises Locked when any of them is locked."""
        now = self._clock()
        if len(self._keys) > 20_000:
            self._keys = {k: v for k, v in self._keys.items() if v[1] > now or now - v[2] < self.IDLE_RESET}
        self.check(*keys)
        if now - self._global_last > self.GLOBAL_CAP * 2:
            self._global_fails = 0
        self._global_fails, self._global_last = self._global_fails + 1, now
        if self._global_fails > self.GLOBAL_THRESHOLD:
            self._global_locked_until = now + self._backoff(
                self._global_fails, self.GLOBAL_THRESHOLD, self.GLOBAL_BASE, self.GLOBAL_CAP)
        for key in keys:
            st = self._state(key, now) or [0, 0.0, now]
            st[0] += 1
            st[2] = now
            if st[0] > self.THRESHOLD:
                st[1] = now + self._backoff(int(st[0]), self.THRESHOLD, self.BASE, self.CAP)
            self._keys[key] = st

    def success(self, *keys: str) -> None:
        for key in keys:
            self._keys.pop(key, None)
        self._global_fails = 0
        self._global_locked_until = 0.0


# -- sessions -------------------------------------------------------------------------------------
COOKIE = "__Host-kopyo"
TOTP_PENDING_S = 600


@dataclass
class Session:
    id_hash: str
    user: dict                      # the user's current row, read fresh on every request (role changes apply at once)
    csrf: str
    pending_totp: bool


class SessionStore:
    """Server-side sessions in SQLite: the cookie holds a random id, the database only its hash.

    A TV app must survive a restart without logging everyone out, so sessions are stored. Logout, password
    changes, disabling and deleting a user delete the rows. Idle and absolute timeouts apply.
    """

    MAX_PER_USER = 40

    def __init__(self, db: Db, idle_s: float, absolute_s: float, clock=time.time):
        self.db, self.idle_s, self.absolute_s, self._clock = db, idle_s, absolute_s, clock

    def create(self, user_id: int, pending_totp: bool = False, agent: str = "", ip: str = "") -> tuple[str, str]:
        now = self._clock()
        self.db.x("DELETE FROM sessions WHERE last_seen < ? OR created < ?", (now - self.idle_s, now - self.absolute_s))
        sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        self.db.x("INSERT INTO sessions (id_hash, user_id, csrf, created, last_seen, pending_totp, agent, ip) "
                  "VALUES (?,?,?,?,?,?,?,?)", (token_hash(sid), user_id, csrf, now, now, int(pending_totp), agent[:200], ip))
        self.db.x("DELETE FROM sessions WHERE user_id=? AND id_hash NOT IN (SELECT id_hash FROM sessions WHERE user_id=? "
                  "ORDER BY last_seen DESC LIMIT ?)", (user_id, user_id, self.MAX_PER_USER))
        return sid, csrf

    def get(self, sid: str | None, *, touch: bool = True) -> Session | None:
        if not sid or len(sid) > 100:
            return None
        h = token_hash(sid)
        row = self.db.one("SELECT * FROM sessions WHERE id_hash=?", (h,))
        if not row:
            return None
        now = self._clock()
        ttl = min(self.absolute_s, TOTP_PENDING_S) if row["pending_totp"] else self.absolute_s
        user = self.db.one("SELECT * FROM users WHERE id=? AND disabled=0", (row["user_id"],))
        if not user or now - row["last_seen"] > self.idle_s or now - row["created"] > ttl:
            self.db.x("DELETE FROM sessions WHERE id_hash=?", (h,))
            return None
        if touch and now - row["last_seen"] > 60:
            self.db.x("UPDATE sessions SET last_seen=? WHERE id_hash=?", (now, h))
        return Session(h, user, row["csrf"], bool(row["pending_totp"]))

    def delete(self, sid: str | None) -> None:
        if sid:
            self.db.x("DELETE FROM sessions WHERE id_hash=?", (token_hash(sid),))

    def delete_user(self, user_id: int, keep: str = "") -> None:
        self.db.x("DELETE FROM sessions WHERE user_id=? AND id_hash<>?", (user_id, keep))
