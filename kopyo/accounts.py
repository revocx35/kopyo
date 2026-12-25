"""Sign-in, the first-run admin account, and the admin's user management. No pairing or setup codes."""

from __future__ import annotations

import base64
import io
import ipaddress
import logging
import secrets
import sqlite3
import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import security
from .ctx import Ctx

log = logging.getLogger("kopyo.accounts")
NAME = r"^[A-Za-z0-9_.@-]+$"


class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(max_length=256)


class NewAccount(BaseModel):
    username: str = Field(min_length=1, max_length=64, pattern=NAME)
    password: str = Field(max_length=256)


class NewUser(NewAccount):
    role: Literal["admin", "member"] = "member"


class EditUser(BaseModel):
    role: Literal["admin", "member"] | None = None
    disabled: bool | None = None
    password: str | None = Field(default=None, max_length=256)


class Code(BaseModel):
    code: str = Field(max_length=12)


class Password(BaseModel):
    password: str = Field(max_length=256)


class PasswordChange(BaseModel):
    current: str = Field(max_length=256)
    new: str = Field(max_length=256)


def public_user(u: dict) -> dict:
    return {k: u[k] for k in ("id", "username", "role", "created", "last_seen")} | {
        "disabled": bool(u["disabled"]), "totp_enabled": bool(u["totp_enabled"])}


def register(app: FastAPI, ctx: Ctx) -> None:
    db, sessions = ctx.db, ctx.sessions
    candidates: dict[str, str] = {}         # session hash -> TOTP secret being set up

    def set_cookie(request: Request, response: Response, user_id: int, pending: bool = False) -> None:
        sessions.delete(request.cookies.get(security.COOKIE))
        sid, _csrf = sessions.create(user_id, pending, request.headers.get("user-agent", ""), ctx.client_ip(request))
        response.set_cookie(security.COOKIE, sid, httponly=True, secure=True, samesite="strict", path="/",
                            max_age=int(sessions.absolute_s))

    def good_password(password: str, username: str) -> None:
        problem = security.password_problem(password, username)
        if problem:
            raise HTTPException(422, f"Password: {problem}")

    def setup_problem(request: Request) -> str:
        """The first account runs the server, and there is no code to prove who is asking: only the home network may."""
        if ctx.came_through_proxy(request) or not ctx.client_known(request):
            return ("Open Kopyo at its own address on your home network to create the first account "
                    "(or list your reverse proxy in KOPYO_TRUSTED_PROXIES).")
        try:
            ip = ipaddress.ip_address(ctx.client_ip(request))
            ip = getattr(ip, "ipv4_mapped", None) or ip
            if ip.is_private or ip.is_loopback or ip.is_link_local:
                return ""
        except ValueError:
            pass
        return "The first account can only be created from your home network."

    def user_count() -> int:
        return int(db.one("SELECT COUNT(*) AS n FROM users")["n"])

    # who this server is, whatever address it is reached at: apps keep what belongs to it apart from other servers' things
    db.x("INSERT OR IGNORE INTO facts (key, value) VALUES ('server', ?)", (secrets.token_hex(16),))
    server_id = db.one("SELECT value FROM facts WHERE key='server'")["value"]

    @app.get("/api/session")
    async def session(request: Request):
        s = sessions.get(request.cookies.get(security.COOKIE))
        out = {"setup_needed": user_count() == 0, "logged_in": bool(s and not s.pending_totp),
               "totp_needed": bool(s and s.pending_totp)}
        if out["setup_needed"]:
            out["setup_problem"] = setup_problem(request)
        if s and not s.pending_totp:
            db.x("UPDATE users SET last_seen=? WHERE id=?", (time.time(), s.user["id"]))
            out |= {"csrf": s.csrf, "user": public_user(s.user), "version": ctx.settings.version, "server": server_id}
        return out

    @app.post("/api/setup")
    async def setup(body: NewAccount, request: Request, response: Response):
        if user_count():
            raise HTTPException(409, "Kopyo is already set up.")
        problem = setup_problem(request)
        if problem:
            raise HTTPException(403, problem)
        good_password(body.password, body.username)
        hashed = await ctx.hash_password(body.password)
        with db.tx():                       # two people at once: only the first one becomes the admin
            if user_count():
                raise HTTPException(409, "Kopyo is already set up.")
            uid = db.insert("users", username=body.username, password_hash=hashed, role="admin", created=time.time())
        log.info("first account '%s' (admin) created from %s", body.username, ctx.client_ip(request))
        set_cookie(request, response, uid)
        return {"ok": True}

    @app.post("/api/login")
    async def login(body: Credentials, request: Request, response: Response):
        ip, name = ctx.client_ip(request), body.username.strip().lower()
        keys = (f"ip:{ip}", f"user:{name}")
        ctx.charge(*keys)
        u = db.one("SELECT * FROM users WHERE username=? AND disabled=0", (name,))
        ok = await ctx.check_password(body.password, u["password_hash"] if u else None)
        # checking takes a moment: the account may have been reset, disabled or given two-step sign-in meanwhile
        now = db.one("SELECT * FROM users WHERE id=? AND disabled=0", (u["id"],)) if u else None
        if not ok or not u or not now or now["password_hash"] != u["password_hash"]:
            log.warning("failed login for %r from %s", name[:64], ip)
            raise HTTPException(401, "Wrong username or password.")
        ctx.throttle.success(*keys)
        set_cookie(request, response, u["id"], pending=bool(now["totp_enabled"]))
        return {"ok": True, "totp_needed": bool(now["totp_enabled"])}

    @app.post("/api/login/totp")
    async def login_totp(body: Code, request: Request, response: Response):
        s = sessions.get(request.cookies.get(security.COOKIE))
        if not s or not s.pending_totp:
            raise HTTPException(401, "Sign in first.")
        keys = (f"ip:{ctx.client_ip(request)}", f"totp:{s.user['id']}")
        ctx.charge(*keys)
        if not ctx.totp_replay.verify(s.user["totp_secret"], body.code):
            raise HTTPException(401, "Wrong code.")
        ctx.throttle.success(*keys)
        set_cookie(request, response, s.user["id"])
        return {"ok": True}

    @app.post("/api/logout")
    async def logout(request: Request, response: Response):
        sessions.delete(request.cookies.get(security.COOKIE))
        response.delete_cookie(security.COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return {"ok": True}

    # -- my account ---------------------------------------------------------------------------------
    async def confirm_password(request: Request, password: str) -> dict:
        u = request.state.user
        keys = (f"ip:{ctx.client_ip(request)}", f"user:{u['username'].lower()}")
        ctx.charge(*keys)
        if not await ctx.check_password(password, u["password_hash"]):
            raise HTTPException(401, "Wrong password.")
        ctx.throttle.success(*keys)
        return unchanged(request)

    def unchanged(request: Request) -> dict:
        """After an await: the session must still be valid and the password still the one that was checked."""
        s = sessions.get(request.cookies.get(security.COOKIE))
        if not s or s.pending_totp or s.user["password_hash"] != request.state.user["password_hash"]:
            raise HTTPException(401, "Your account changed. Sign in again.")
        return s.user

    @app.post("/api/account/password")
    async def change_password(body: PasswordChange, request: Request, response: Response):
        u = await confirm_password(request, body.current)
        good_password(body.new, u["username"])
        hashed = await ctx.hash_password(body.new)
        unchanged(request)
        db.update("users", u["id"], password_hash=hashed)
        sessions.delete_user(u["id"])
        set_cookie(request, response, u["id"])
        return {"ok": True}

    @app.post("/api/account/totp/setup")
    async def totp_setup(body: Password, request: Request):
        u = await confirm_password(request, body.password)
        if u["totp_enabled"]:
            raise HTTPException(409, "Two-step sign-in is already on.")
        if len(candidates) > 200:
            candidates.clear()
        secret = candidates[request.state.session.id_hash] = security.new_totp_secret()
        uri = security.totp_uri(secret, u["username"])
        import qrcode
        import qrcode.image.svg
        buf = io.BytesIO()
        qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=8).save(buf)
        return {"secret": secret, "qr": "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()}

    @app.post("/api/account/totp/enable")
    async def totp_enable(body: Code, request: Request):
        u, h = request.state.user, request.state.session.id_hash
        ctx.charge(f"totp:{u['id']}")
        if h not in candidates or not ctx.totp_replay.verify(candidates[h], body.code):
            raise HTTPException(401, "Wrong code. Check the time on your phone.")
        ctx.throttle.success(f"totp:{u['id']}")
        db.update("users", u["id"], totp_secret=candidates.pop(h), totp_enabled=1)
        sessions.delete_user(u["id"], keep=h)
        return {"ok": True}

    @app.post("/api/account/totp/disable")
    async def totp_disable(body: Password, request: Request):
        u = await confirm_password(request, body.password)
        db.update("users", u["id"], totp_secret="", totp_enabled=0)
        return {"ok": True}

    # -- people (admin: the guard checks the role for everything below /api/admin/) -------------------
    @app.get("/api/admin/users")
    async def users():
        return {"users": [public_user(u) for u in db.q("SELECT * FROM users ORDER BY id")]}

    @app.post("/api/admin/users")
    async def add_user(body: NewUser, request: Request):
        good_password(body.password, body.username)
        hashed = await ctx.hash_password(body.password)
        still_admin(request)
        try:
            uid = db.insert("users", username=body.username, password_hash=hashed,
                            role=body.role, created=time.time())
        except sqlite3.IntegrityError as e:
            raise HTTPException(409, "That username is taken.") from e
        return public_user(db.one("SELECT * FROM users WHERE id=?", (uid,)))

    def still_admin(request: Request) -> None:
        if unchanged(request)["role"] != "admin":
            raise HTTPException(403, "Only an admin can do that.")

    def other_admins(uid: int) -> int:
        return int(db.one("SELECT COUNT(*) AS n FROM users WHERE role='admin' AND disabled=0 AND id<>?", (uid,))["n"])

    @app.patch("/api/admin/users/{uid}")
    async def edit_user(uid: int, body: EditUser, request: Request):
        u = db.one("SELECT * FROM users WHERE id=?", (uid,))
        if not u:
            raise HTTPException(404, "No such account.")
        change: dict = {}
        if body.password is not None:
            if uid == request.state.user["id"]:
                raise HTTPException(409, "Change your own password under Account.")
            good_password(body.password, u["username"])
            # a reset is how the admin helps someone who lost their phone, so it also turns two-step sign-in off
            change |= {"password_hash": await ctx.hash_password(body.password), "totp_enabled": 0, "totp_secret": ""}
        if body.role is not None:
            change["role"] = body.role
        if body.disabled is not None:
            change["disabled"] = int(body.disabled)
        with db.tx():
            still_admin(request)
            u = db.one("SELECT * FROM users WHERE id=?", (uid,))       # hashing took a moment: look again
            if not u:
                raise HTTPException(404, "No such account.")
            if (change.get("role") == "member" or change.get("disabled")) and u["role"] == "admin" and not other_admins(uid):
                raise HTTPException(409, "Kopyo needs at least one admin.")
            if change:
                db.update("users", uid, **change)
            if "password_hash" in change or change.get("disabled"):
                sessions.delete_user(uid)
        return public_user(db.one("SELECT * FROM users WHERE id=?", (uid,)))

    @app.delete("/api/admin/users/{uid}")
    async def delete_user(uid: int, request: Request):
        if uid == request.state.user["id"]:
            raise HTTPException(409, "You can't delete the account you are using.")
        with db.tx():
            u = db.one("SELECT * FROM users WHERE id=?", (uid,))
            if not u:
                raise HTTPException(404, "No such account.")
            if u["role"] == "admin" and not other_admins(uid):
                raise HTTPException(409, "Kopyo needs at least one admin.")
            db.x("DELETE FROM users WHERE id=?", (uid,))
        return {"ok": True}
