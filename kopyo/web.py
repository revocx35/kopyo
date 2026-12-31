"""The FastAPI app: the guard in front of everything, static files, and the API modules."""

from __future__ import annotations

import hmac
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.datastructures import MutableHeaders

from . import accounts, acquire, admin, dubs, jellyfin, library, markers, meta, offline, playback, security, subfetch, subs, tls
from .adm.api import Adm, internal_app
from .adm.api import register as register_adm
from .config import ConfigStore
from .ctx import Ctx
from .db import Db
from .settings import Settings

log = logging.getLogger("kopyo.web")
STATIC = Path(__file__).parent / "static"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
       "connect-src 'self'; font-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
# Everything else needs a signed-in session. New routes are private unless listed here.
PUBLIC = {"/", "/tv", "/ca.pem", "/manifest.webmanifest", "/api/health", "/api/session", "/api/setup", "/api/login", "/api/login/totp", "/api/logout"}
MAX_JSON = 256 * 1024


class Guard:
    """Pure ASGI (video streams pass through untouched): default-deny sessions, CSRF on every change, the admin role
    for /api/admin/, a body size limit, and the security headers."""

    def __init__(self, app, ctx: Ctx):
        self.app, self.ctx = app, ctx

    def refuse(self, request: Request) -> JSONResponse | None:
        path, method = request.url.path, request.method
        change = method not in ("GET", "HEAD", "OPTIONS")
        if change:
            if request.headers.get("sec-fetch-site", "") in ("cross-site", "same-site"):
                return JSONResponse({"detail": "Cross-site request refused."}, 403)
            length = request.headers.get("content-length", "")
            if not length.isdigit() and "transfer-encoding" in request.headers or length.isdigit() and int(length) > MAX_JSON:
                return JSONResponse({"detail": "Request too large."}, 413)
        if path in PUBLIC or path.startswith("/static/"):
            return None
        s = self.ctx.sessions.get(request.cookies.get(security.COOKIE), touch=path != "/api/adm/activity")
        if not s or s.pending_totp:
            return JSONResponse({"detail": "Sign in first."}, 401)
        if change and not hmac.compare_digest(request.headers.get("x-csrf-token", "").encode(), s.csrf.encode()):
            return JSONResponse({"detail": "Reload the page and try again."}, 403)
        if path.startswith("/api/admin") and s.user["role"] != "admin":
            return JSONResponse({"detail": "Only an admin can do that."}, 403)
        request.state.session, request.state.user = s, s.user
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            if scope["type"] == "lifespan":
                await self.app(scope, receive, send)
            return
        path = scope["path"]

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                h["Content-Security-Policy"] = CSP
                h["X-Frame-Options"] = "DENY"
                h["X-Content-Type-Options"] = "nosniff"
                h["Referrer-Policy"] = "no-referrer"
                h["Strict-Transport-Security"] = "max-age=31536000"
                h["Cross-Origin-Opener-Policy"] = "same-origin"
                h.setdefault("Cross-Origin-Resource-Policy", "same-origin")
                h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
                if "cache-control" not in h:
                    h["Cache-Control"] = "no-cache" if path.startswith("/static/") else "no-store"
            await send(message)

        # /mcp and /upload/ (ADM's agents) are mounted separately and check their own bearer tokens
        if path == "/mcp" or path.startswith("/upload/"):
            await self.app(scope, receive, send_with_headers)
            return
        refused = self.refuse(Request(scope))
        await (refused or self.app)(scope, receive, send_with_headers)


def create_app(settings: Settings, files: tls.TlsFiles, transport=None) -> FastAPI:
    store = ConfigStore(settings.data_dir)
    db = Db(Path(settings.data_dir) / "kopyo.db")
    sec = store.config.security
    ctx = Ctx(settings=settings, store=store, db=db, files=files, transport=transport,
              sessions=security.SessionStore(db, sec.session_idle_days * 86400, sec.session_absolute_days * 86400))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        os.makedirs(settings.cache, mode=0o700, exist_ok=True)
        for s in ctx.services:
            await s.start()
        log.info("Kopyo %s is running on port %d", settings.version, settings.https_port)
        yield
        for s in reversed(ctx.services):
            await s.stop()
        for pool in (ctx.fs_pool, ctx.stream_pool):
            pool.shutdown(wait=False, cancel_futures=True)
        db.close()

    app = FastAPI(title="Kopyo", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.ctx = ctx
    app.add_middleware(Guard, ctx=ctx)

    @app.exception_handler(RequestValidationError)
    async def invalid(_request: Request, e: RequestValidationError):
        # FastAPI's own answer repeats the rejected input, which can be a password
        what = "; ".join(f"{'.'.join(str(x) for x in err['loc'][1:]) or 'request'}: {err['msg']}" for err in e.errors()[:5])
        return JSONResponse({"detail": what}, 422)

    @app.get("/api/health")
    async def health(response: Response):
        # the TV app is a page of its own and asks here whether the address it was given is a Kopyo
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
        return {"ok": True, "app": "kopyo"}

    accounts.register(app, ctx)
    titles = meta.Meta(ctx)
    lib = library.Library(ctx, titles)
    player, tracks, marks = playback.Player(ctx), subs.Subs(ctx), markers.Markers(ctx)
    lib.on_embedded_text = tracks.prepare
    lib.on_scan.append(tracks.sync_sidecars)
    lib.after_scan.append(marks.poke)
    def sessions_changed(section: str) -> None:
        s = ctx.cfg.security
        ctx.sessions.idle_s, ctx.sessions.absolute_s = s.session_idle_days * 86400, s.session_absolute_days * 86400

    changed = [lambda section: lib.rescan() if section in ("libraries", "radarr", "sonarr") else None, player.settings_changed,
               sessions_changed, lambda section: marks.poke() if section == "playback" else None]
    meta.register(app, ctx, titles)
    library.register(app, ctx, lib)
    admin.register(app, ctx, changed)
    playback.register(app, ctx, player)
    subs.register(app, ctx, tracks)
    keep = offline.Offline(ctx, player)
    offline.register(app, ctx, keep)
    fetcher = subfetch.Fetcher(ctx, lib, tracks)
    lib.after_scan.append(fetcher.media_changed)
    lib.on_rematch.append(fetcher.media_changed)
    changed.append(lambda section: fetcher.wake() if section == "subtitles" else None)
    subfetch.register(app, ctx, fetcher)
    adm = Adm(ctx)
    dub = dubs.Dubs(ctx, lib)
    dub.adm = adm
    adm.mcp.dubs = dub
    adm.mcp.playing = lambda: bool(player.sessions)
    lib.on_scan.append(dub.sync_sidecars)
    lib.after_scan.append(dub.media_changed)
    dubs.register(app, ctx, dub)
    acq = acquire.Acquire(ctx, adm, lib, titles)
    _acq_finish = adm.jobs.on_finish
    def _on_adm_finish(jid: str) -> None:
        if _acq_finish:
            _acq_finish(jid)
        dub.on_adm_finish(jid)
    adm.jobs.on_finish = _on_adm_finish
    register_adm(app, ctx, adm)
    jelly = jellyfin.Sync(ctx, lib)
    jellyfin.register(app, ctx, jelly)          # before acquire's: its /api/admin/test/{what} takes every name
    acquire.register(app, ctx, acq)
    changed.append(lambda _section: acq.wake())
    changed.append(lambda section: jelly.settings_changed() if section == "jellyfin" else None)
    lib.on_progress.append(jelly.watched)
    ctx.services += [titles, tracks, dub, player, keep, marks, adm, acq, fetcher, jelly, lib]
    app.state.fetcher, app.state.jelly, app.state.dubs = fetcher, jelly, dub
    app.state.adm, app.state.acq, app.state.internal = adm, acq, internal_app(ctx, adm)
    app.state.lib, app.state.meta, app.state.player, app.state.marks, app.state.offline = lib, titles, player, marks, keep

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html", media_type="text/html")

    @app.get("/tv")
    async def tv():
        """The same screens for a television: remote control, big type, and nothing its older browser lacks."""
        return FileResponse(STATIC / "tv.html", media_type="text/html")

    @app.get("/manifest.webmanifest")
    async def manifest():
        return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")

    @app.get("/ca.pem")
    async def ca_pem():
        if settings.tls_cert:
            raise HTTPException(404)            # your own certificate: Kopyo's CA signed nothing here
        return Response(files.ca_pem, media_type="application/x-pem-file")

    @app.get("/static/{name}")
    async def static(name: str):
        if not re.match(r"^[a-z0-9_-]+(\.min)?\.(js|css|svg|png|woff2)$", name) or not (STATIC / name).is_file():
            raise HTTPException(404)
        return FileResponse(STATIC / name)

    return app
