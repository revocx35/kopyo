"""The admin's settings: one GET, one PUT per section. Secrets go in and never come out."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import FastAPI, HTTPException

from . import config
from .ctx import Ctx, validate
from .library import root_problem

SECTIONS = {"radarr": config.Arr, "sonarr": config.Arr, "qbittorrent": config.Qbit, "jellyfin": config.Jellyfin,
            "handoff": config.Handoff,
            "subtitles": config.Subtitles, "playback": config.Playback, "security": config.Security}


def register(app: FastAPI, ctx: Ctx, changed: list[Callable[[str], None]]) -> None:
    def view() -> dict:
        return config.redact(ctx.cfg) | {"languages": config.LANGS, "media_roots": ctx.settings.media_roots}

    def saved(section: str) -> dict:
        ctx.store.save()
        for fn in changed:
            fn(section)
        return view()

    @app.get("/api/admin/settings")
    async def get_settings():
        return view()

    @app.put("/api/admin/settings/{section}")
    async def put_settings(section: str, body: dict):
        if section not in SECTIONS:
            raise HTTPException(404, "No such setting.")
        old = getattr(ctx.cfg, section).model_dump()
        unknown = {k.removesuffix("_set") for k in body} - set(old)
        if unknown:
            raise HTTPException(422, f"unknown setting {sorted(unknown)[0][:40]}")
        # secrets are left out here, so that merge_secrets decides whether a stored one may be kept
        new = {k: v for k, v in old.items() if k not in config.SECRET_FIELDS} | {k: v for k, v in body.items() if v is not None}
        new = config.merge_secrets(new, old)
        setattr(ctx.cfg, section, validate(SECTIONS[section], new))
        return saved(section)

    @app.put("/api/admin/libraries")
    async def put_libraries(body: dict):
        items = body.get("libraries")
        if not isinstance(items, list) or len(items) > 20:
            raise HTTPException(422, "a list of libraries")
        libs = [validate(config.Library, x if isinstance(x, dict) else {}) for x in items]
        for i, lib in enumerate(libs):
            try:
                problem = await ctx.fs(root_problem, lib.path, ctx.settings.media_roots, wait=15)
            except OSError:
                problem = f"{lib.path} does not answer (is the share mounted?)"
            if problem:
                raise HTTPException(422, problem)
            for other in libs[:i]:
                a, b = lib.path + "/", other.path + "/"
                if a.startswith(b) or b.startswith(a):
                    raise HTTPException(422, f"{lib.path} and {other.path} overlap")
        ctx.cfg.libraries = libs
        return saved("libraries")
