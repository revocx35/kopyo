"""Sidecar dubbed audio tracks: files next to videos, auto-synced imports from ADM, and dub requests."""

from __future__ import annotations

import contextlib
import logging
import os
import time
from pathlib import PurePosixPath
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import files, languages
from .config import LANGS
from .ctx import Ctx
from .db import loads
from .dubsync import SyncPlan
from .library import KEY, Library
from .names import AUDIO
from .probe import ProbeError, lang, probe_audio
from .subfetch import drop_ours, mark_of
from .subs import plain_files

log = logging.getLogger("kopyo.dubs")
ACTIVE_STATES = ("queued", "working")
MAX_OPEN_DUBS = 20


def dub_status(code: str, stage: str, progress: float | None = None) -> str:
    track = f"{LANGS.get(code, code)} dub"
    if stage == "done":
        return f"{track} ready"
    action = {"queued": "Queued", "starting": "Starting", "searching": "Searching for",
              "downloading": "Downloading", "uploading": "Uploading", "verifying": "Checking",
              "importing": "Importing", "failed": "Could not get", "cancelled": "Cancelled"}
    percent = f" {int(progress)}%" if progress is not None else ""
    return f"{action.get(stage, 'Working on')} {track}{percent}"


def sidecars(video: str, siblings: list[str]) -> list[dict]:
    """Audio sidecar files that belong to a video: '<video>.tr.mka', '<video>.tr.dub.mka', '<video>.de.ac3'…"""
    stem = os.path.basename(video).rsplit(".", 1)[0]
    out = []
    for f in siblings:
        base, dot, ext = f.rpartition(".")
        if not dot or ("." + ext.lower()) not in AUDIO or not base.startswith(stem + "."):
            continue
        tags = [t for t in base[len(stem):].split(".") if t]
        code = next((lang(t) or next((k for k, n in LANGS.items() if n.lower() == t.lower()), "") for t in tags
                     if lang(t) in LANGS or t.lower() in {n.lower() for n in LANGS.values()}), "")
        if not code:
            continue
        extra = [t for t in tags if lang(t) != code and t.lower() != LANGS.get(code, "").lower() and t.lower() != "dub"]
        out.append({"path": os.path.join(os.path.dirname(video), f), "lang": code, "title": " ".join(extra)[:80]})
    return out


class Dubs:
    def __init__(self, ctx: Ctx, lib: Library):
        self.ctx = ctx
        self.lib = lib
        self.adm = None

    async def start(self) -> None:
        """Reconcile any dub_jobs left open across a restart whose ADM job already finished."""
        if not self.adm:
            return
        for row in self.ctx.db.q("SELECT id, adm_id FROM dub_jobs WHERE state IN ('queued','working')"):
            if not row["adm_id"]:
                self.ctx.db.update("dub_jobs", row["id"], state="failed", note="Stopped", updated=time.time(), finished=time.time())
                continue
            job = self.adm.db.request(row["adm_id"])
            if not job or job["state"] in ("done", "failed", "cancelled"):
                self.on_adm_finish(row["adm_id"])

    async def stop(self) -> None:
        pass

    def media_changed(self, ids: list[int]) -> None:
        """A video file was replaced: ADM-synced dubs for the old copy may no longer align."""
        for mid in ids:
            for r in self.ctx.db.q("SELECT * FROM dubs WHERE media_id=? AND source='adm'", (mid,)):
                self.ctx.db.x("DELETE FROM dubs WHERE id=?", (r["id"],))
                if r["mark"]:
                    self._drop_async(r["path"], r["mark"])

    def _drop_async(self, path: str, mark: str) -> None:
        anchors = self.ctx.anchors

        def go() -> None:
            with contextlib.suppress(OSError), files.held(path, anchors) as p:
                drop_ours(p, mark)

        self.ctx.fs_pool.submit(go)

    async def sync_sidecars(self) -> None:
        """Keep the dubs table in line with audio sidecar files next to videos."""
        by_dir: dict[str, list[dict]] = {}
        for m in self.ctx.db.q("SELECT id, path FROM media WHERE gone=0"):
            by_dir.setdefault(os.path.dirname(m["path"]), []).append(m)
        for d, media in by_dir.items():
            since = time.time()
            try:
                names = await self.ctx.fs(plain_files, d, wait=60)
            except OSError:
                continue
            await self._sync_dir(d, media, names, since)

    async def _sync_dir(self, d: str, media: list[dict], names: list[str], since: float) -> None:
        db = self.ctx.db
        near: dict[str, list[str]] = {os.path.basename(m["path"]).rsplit(".", 1)[0]: [] for m in media}
        for n in names:
            if n.isprintable() and os.path.splitext(n)[1].lower() in AUDIO:
                parts = n.split(".")
                for k in range(1, len(parts)):
                    if (stem := ".".join(parts[:k])) in near:
                        near[stem].append(n)
        to_probe: list[tuple[int, dict, dict | None]] = []
        for i in range(0, len(media), 200):
            some = media[i:i + 200]
            with db.tx():
                have: dict[int, dict[str, dict]] = {m["id"]: {} for m in some}
                for r in db.q(f"SELECT * FROM dubs WHERE media_id IN ({','.join('?' * len(some))})", tuple(have)):
                    have[r["media_id"]][r["path"]] = r
                for m in some:
                    mine = have[m["id"]]
                    found = {s["path"]: s for s in sidecars(m["path"], near[os.path.basename(m["path"]).rsplit(".", 1)[0]])}
                    for path, s in found.items():
                        if path not in mine:
                            to_probe.append((m["id"], s, None))
                        elif mine[path]["source"] == "file":
                            to_probe.append((m["id"], s, mine[path]))
                    for path, r in mine.items():
                        if os.path.dirname(path) == d and path not in found and r["added"] < since:
                            db.x("DELETE FROM dubs WHERE id=?", (r["id"],))
        for mid, s, existing in to_probe:
            try:
                async with self.ctx.opened(s["path"]) as fd:
                    st = await self.ctx.fs(os.fstat, fd, wait=15)
                    cur_mark = mark_of(st)
                    if existing and existing["mark"] == cur_mark:
                        continue
                    info = await probe_audio(self.ctx.settings.ffprobe, s["path"], fd=fd)
                a = info["audio"][0]
                code = s["lang"] or a["lang"]
                title = s["title"] or a["title"]
                start_delay = float(info.get("start") or a.get("start") or 0.0)
                if existing:
                    db.x("UPDATE dubs SET lang=?, title=?, codec=?, channels=?, sync_offset=?, mark=?, added=? WHERE id=?",
                         (code, title, a["codec"], a["channels"], start_delay, cur_mark, time.time(), existing["id"]))
                else:
                    db.x("INSERT OR IGNORE INTO dubs (media_id, lang, title, path, codec, channels, source, sync_offset, added, mark) "
                         "SELECT id,?,?,?,?,?,'file',?,?,? FROM media WHERE id=? AND gone=0",
                         (code, title, s["path"], a["codec"], a["channels"], start_delay, time.time(), cur_mark, mid))
            except (ProbeError, OSError) as e:
                log.debug("skipping sidecar audio %s: %s", s["path"], e)

    def tracks(self, media_id: int, embedded: list[dict] | None = None) -> list[dict]:
        """Embedded tracks (index >= 0) followed by sidecar dubs (index = -dub_id)."""
        if embedded is None:
            m = self.ctx.db.one("SELECT probe FROM media WHERE id=?", (media_id,))
            embedded = (loads(m["probe"], {}) if m else {}).get("audio") or []
        out = [dict(a) | {"source": "video", "external_path": "", "audio_delay": 0.0} for a in embedded]
        for r in self.ctx.db.q("SELECT * FROM dubs WHERE media_id=? ORDER BY id", (media_id,)):
            out.append({
                "index": -int(r["id"]),
                "lang": r["lang"],
                "title": r["title"],
                "channels": int(r["channels"] or 2),
                "codec": r["codec"] or "aac",
                "default": False,
                "source": r["source"],
                "external_path": r["path"],
                "audio_delay": float(r["sync_offset"] or 0.0),
            })
        return out

    def public_tracks(self, media_id: int, playing: int | None = None) -> list[dict]:
        return [{k: a[k] for k in ("index", "lang", "title", "channels", "codec", "source")}
                for a in languages.sound(self.ctx.cfg, self.tracks(media_id), playing)]

    def with_dubs(self, media_id: int, info: dict) -> dict:
        return info | {"audio": self.tracks(media_id, info.get("audio") or [])}

    def attach(self, media_id: int, lang_code: str, path: str, audio_info: dict, plan: SyncPlan,
               title: str = "", mark: str = "", source: str = "adm") -> int:
        """Record a synced sidecar dub in the database. `sync_offset` stores the residual playback_delay."""
        a = audio_info["audio"][0]
        now = time.time()
        pb_delay = float(plan.playback_delay)
        with self.ctx.db.tx() as db:
            old = db.one("SELECT id FROM dubs WHERE path=?", (path,))
            if old:
                db.x("UPDATE dubs SET media_id=?, lang=?, title=?, codec=?, channels=?, source=?, "
                     "sync_offset=?, sync_ratio=?, sync_confidence=?, added=?, mark=? WHERE id=?",
                     (media_id, lang_code, title, a["codec"], a["channels"], source,
                      pb_delay, plan.ratio, plan.confidence, now, mark, old["id"]))
                return int(old["id"])
            return db.insert("dubs", media_id=media_id, lang=lang_code, title=title, path=path,
                             codec=a["codec"], channels=a["channels"], source=source,
                             sync_offset=pb_delay, sync_ratio=plan.ratio, sync_confidence=plan.confidence,
                             added=now, mark=mark)

    def active_jobs(self, media_id: int, title_id: int) -> list[dict]:
        """Sanitized public status for active dub jobs (never exposes raw agent messages or paths)."""
        rows = self.ctx.db.q(
            "SELECT id, lang, scope, state, adm_id FROM dub_jobs "
            "WHERE state IN ('queued','working') AND (media_id=? OR (title_id=? AND scope='show')) ORDER BY id",
            (media_id, title_id),
        )
        out = []
        for r in rows:
            job = self.adm.db.request(r["adm_id"]) if self.adm else None
            working = job and job["state"] == "working"
            stage = job["stage"] if working else job["state"] if job else r["state"]
            note = dub_status(r["lang"], stage, self.adm.db.percent(job) if working else None)
            out.append({"id": r["id"], "lang": r["lang"], "scope": r["scope"], "state": r["state"], "note": note})
        return out

    def can_request(self, user: dict) -> tuple[bool, str]:
        if not self.adm:
            return False, "Built-in ADM is not available."
        if user.get("role") != "admin" and not self.ctx.cfg.handoff.enabled:
            return False, "Only an admin can start ADM jobs right now."
        problem = self.adm.problem()
        if problem:
            return False, f"Built-in ADM is not ready: {problem}."
        return True, ""

    def _resolve_targets(self, kind: str, media: list[dict], lang_code: str) -> list[dict]:
        """Resolve library roots and relative paths off the event loop."""
        want_kind = "movies" if kind == "movie" else "shows"
        libs = [(lib.path, lib.kind, os.path.realpath(lib.path).rstrip("/")) for lib in self.ctx.cfg.libraries]
        # Prefer matching kind first, then any configured library
        ordered = [x for x in libs if x[1] == want_kind] + [x for x in libs if x[1] != want_kind]
        targets: list[dict] = []
        for m in media:
            rp = os.path.realpath(m["path"])
            hit = next(((lid, os.path.relpath(os.path.dirname(rp), root)) for lid, _k, root in ordered if rp.startswith(root + "/")), None)
            if not hit:
                continue
            lib_id, rel_dir = hit
            rel_dir = "" if rel_dir == "." else rel_dir.replace("\\", "/")
            stem = PurePosixPath(os.path.basename(m["path"])).stem
            dub_name = f"{stem}.{lang_code}.mka"
            video_rel = f"{rel_dir}/{os.path.basename(m['path'])}" if rel_dir else os.path.basename(m["path"])
            dub_rel = f"{rel_dir}/{dub_name}" if rel_dir else dub_name
            targets.append({
                "media_id": m["id"],
                "season": m["season"],
                "episode": m["episode"],
                "video_rel": video_rel,
                "dub_rel": dub_rel,
                "library_id": lib_id,
                "folder": rel_dir,
            })
        return targets

    async def request_dub(self, user: dict, key: str, lang_code: str, first: int | None = None,
                          scope: str = "") -> dict:
        """Dispatch ADM job(s) to find and auto-sync a real dub for a movie or show."""
        if lang_code not in LANGS:
            raise HTTPException(422, "Unknown language.")
        ok, why = self.can_request(user)
        if not ok:
            raise HTTPException(403 if "Only an admin" in why else 400, why)
        if user.get("role") != "admin":
            open_count = self.ctx.db.one(
                "SELECT COUNT(*) AS n FROM dub_jobs WHERE user_id=? AND state IN ('queued','working')",
                (user["id"],),
            )["n"]
            if open_count >= MAX_OPEN_DUBS:
                raise HTTPException(429, "You already have many dub requests running. Wait for some to finish.")
        rows = self.lib.titles_of(key)
        if not rows:
            raise HTTPException(404, "That title is not in the library.")
        t = rows[0]
        media = self.lib.media_of([r["id"] for r in rows])
        if not media:
            raise HTTPException(404, "No video files found for this title.")
        use_scope = scope or ("show" if t["kind"] == "show" else "episode")
        if t["kind"] != "show":
            use_scope = "episode"
        if use_scope == "episode" and first:
            media = [m for m in media if m["id"] == first] or media[:1]
        elif first:
            pivot = next(((m["season"], m["episode"]) for m in media if m["id"] == first), (0, 0))
            media.sort(key=lambda m: (m["id"] != first, (m["season"], m["episode"]) < pivot, m["season"], m["episode"]))

        missing = [m for m in media if not any(a["lang"] == lang_code for a in self.tracks(m["id"]))]
        if not missing:
            return {"queued": 0, "state": "done", "id": 0}
        targets = await self.ctx.fs(self._resolve_targets, t["kind"], missing, lang_code, wait=30)
        if not targets:
            return {"queued": 0, "state": "done", "id": 0}

        lead = targets[0]
        existing_job = self.ctx.db.one(
            "SELECT * FROM dub_jobs WHERE state IN ('queued','working') AND lang=? "
            "AND (media_id=? OR (title_id=? AND scope='show')) ORDER BY id DESC LIMIT 1",
            (lang_code, lead["media_id"], t["id"]),
        )
        if existing_job:
            return {"queued": len(targets), "state": existing_job["state"], "id": existing_job["id"]}

        # Partition by library_id so every target in an ADM job strictly belongs to that job's library root
        by_lib: dict[str, list[dict]] = {}
        for x in targets:
            by_lib.setdefault(x["library_id"], []).append(x)

        cfg = self.ctx.cfg.adm
        runner = cfg.agent.default_runner or "telerouter"
        lang_name = LANGS[lang_code]
        kind_adm = "movies" if t["kind"] == "movie" else "shows"
        first_jid = 0
        now = time.time()
        for lib_id, group in by_lib.items():
            g_lead = group[0]
            folder = os.path.commonpath([x["folder"] for x in group if x["folder"]]) if all(x["folder"] for x in group) else g_lead["folder"]
            details = f"{lang_name} dub" + (f" ({len(group)} episodes)" if t["kind"] == "show" else "")
            notes = f"Find a real {lang_name} ({lang_code}) dubbed audio track for {t['title']}"
            if t["kind"] == "show" and len(group) == 1:
                notes += f" S{g_lead['season']:02d}E{g_lead['episode']:02d}"
            adm_job = self.adm.db.new_request(
                kind=kind_adm, title=t["title"], year=str(t["year"] or ""), details=details,
                notes=notes, library_id=lib_id, folder=folder, runner=runner,
            )
            self.adm.db.set_runtime(adm_job["id"], {
                "dub": {
                    "lang": lang_code,
                    "lang_name": lang_name,
                    "title_id": t["id"],
                    "imported_targets": [],
                    "targets": [{k: x[k] for k in ("media_id", "season", "episode", "video_rel", "dub_rel")} for x in group],
                }
            })
            jid = self.ctx.db.insert(
                "dub_jobs", user_id=user["id"], media_id=g_lead["media_id"], title_id=t["id"],
                lang=lang_code, scope=use_scope, state="working", adm_id=adm_job["id"],
                note=f"Looking for {lang_name} dub", created=now, updated=now,
            )
            if not first_jid:
                first_jid = jid
        self.adm.jobs.wake()
        return {"queued": len(targets), "state": "working", "id": first_jid}

    def on_adm_finish(self, adm_id: str) -> None:
        """Called when an ADM job ends: update matching dub_jobs row."""
        row = self.ctx.db.one("SELECT * FROM dub_jobs WHERE adm_id=?", (adm_id,))
        if not row or not self.adm:
            return
        job = self.adm.db.request(adm_id)
        if not job:
            return
        state = job["state"] if job["state"] in ("done", "failed", "cancelled") else "failed"
        name = LANGS.get(row["lang"], row["lang"])
        note = f"{name} dub ready" if state == "done" else f"Could not get {name} dub"
        now = time.time()
        self.ctx.db.update("dub_jobs", row["id"], state=state, note=note, updated=now, finished=now)


class DubRequest(BaseModel):
    lang: str = Field(max_length=16)
    first: int | None = Field(default=None, ge=1)
    scope: Literal["", "episode", "show"] = ""


def register(app: FastAPI, ctx: Ctx, dubs: Dubs) -> None:
    @app.post("/api/titles/{key}/dubs")
    async def request_dub(key: str, body: DubRequest, request: Request):
        if not KEY.match(key):
            raise HTTPException(404, "No such title.")
        return await dubs.request_dub(request.state.user, key, body.lang, body.first, body.scope)

    @app.get("/api/media/{media_id}/dubs")
    async def media_dubs(media_id: int, request: Request):
        m = ctx.db.one("SELECT id, title_id FROM media WHERE id=? AND gone=0", (media_id,))
        if not m:
            raise HTTPException(404, "That file is gone.")
        mine = [s for s in app.state.player.sessions.values() if s.user["id"] == request.state.user["id"] and s.media["id"] == media_id]
        playing = max(mine, key=lambda s: s.seen).plan.audio if mine else None
        return {"audios": dubs.public_tracks(media_id, playing), "active": dubs.active_jobs(media_id, m["title_id"])}

    @app.delete("/api/admin/dubs/{dub_id}")
    async def delete_dub(dub_id: int):
        r = ctx.db.one("SELECT * FROM dubs WHERE id=?", (dub_id,))
        if not r:
            raise HTTPException(404, "No such dub.")
        ctx.db.x("DELETE FROM dubs WHERE id=?", (dub_id,))
        if r["mark"]:
            anchors = ctx.anchors

            def remove_file() -> None:
                with contextlib.suppress(OSError), files.held(r["path"], anchors) as p:
                    drop_ours(p, r["mark"])

            await ctx.fs(remove_file, wait=15)
        return {"ok": True}
