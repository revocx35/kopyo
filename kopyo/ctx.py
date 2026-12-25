"""What every part of the app shares, plus helpers for the API modules."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import ipaddress
import os
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException, Request
from pydantic import ValidationError

from . import security, tls
from .config import Config, ConfigStore
from .db import Db
from .files import Anchors, open_inside
from .settings import Settings


@dataclass
class Ctx:
    settings: Settings
    store: ConfigStore
    db: Db
    files: tls.TlsFiles
    sessions: security.SessionStore
    throttle: security.LoginThrottle = field(default_factory=security.LoginThrottle)
    hash_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))
    transport: Any = None               # tests: an httpx transport for every outbound call
    totp_replay: security.TotpReplay = field(init=False)
    # media folders can sit on a network share that hangs: their own few threads, so nothing else waits for them
    fs_pool: concurrent.futures.ThreadPoolExecutor = field(
        default_factory=lambda: concurrent.futures.ThreadPoolExecutor(6, thread_name_prefix="media"))
    stream_pool: concurrent.futures.ThreadPoolExecutor = field(
        default_factory=lambda: concurrent.futures.ThreadPoolExecutor(16, thread_name_prefix="stream"))
    services: list = field(default_factory=list)      # things with start()/stop(), run by the app's lifespan

    def __post_init__(self) -> None:
        self.totp_replay = security.TotpReplay(self.db)

    @property
    def cfg(self) -> Config:
        return self.store.config

    async def fs(self, fn, *args, wait: float | None = None):
        """Run something that touches the media folders. Raises OSError when it takes longer than `wait` seconds.
        The thread itself can stay stuck in the kernel; the pools are small, so that costs a few threads at most."""
        return await self._in(self.fs_pool, fn, args, wait)

    async def stream(self, fn, *args, wait: float):
        """The same for reading a video that is being watched."""
        return await self._in(self.stream_pool, fn, args, wait)

    @staticmethod
    async def _in(pool, fn, args, wait: float | None):
        job = asyncio.get_running_loop().run_in_executor(pool, fn, *args)
        try:
            return await asyncio.wait_for(job, wait)
        except TimeoutError as e:
            raise OSError(5, "the media folder does not answer") from e

    @property
    def anchors(self) -> Anchors:
        """The folders media and subtitles may be in: the libraries, where fetched subtitles are kept, and copies for phones."""
        own = [str(self.store.path.parent / "subtitles"), os.path.join(self.settings.cache, "offline")]
        return [(x.path, self.settings.media_roots) for x in self.cfg.libraries] + [(o, [o]) for o in own]

    @contextlib.asynccontextmanager
    async def opened(self, path: str):
        """A media file as an open descriptor. Players and ffmpeg read from it, so they get what was checked."""
        job = asyncio.get_running_loop().run_in_executor(self.fs_pool, open_inside, path, self.anchors)
        try:
            await asyncio.wait({job}, timeout=15)
            if not job.done():
                raise OSError(5, "the media folder does not answer")
        except BaseException:                       # nobody waits for it any more: close it whenever it does open
            job.add_done_callback(lambda f: None if f.cancelled() or f.exception() else os.close(f.result()))
            raise
        fd = job.result()
        try:
            yield fd
        finally:
            self.fs_pool.submit(os.close, fd)

    # -- who is asking ----------------------------------------------------------------------------
    def _trusted(self, ip) -> bool:
        for p in self.settings.trusted_proxies:
            try:
                if ip in ipaddress.ip_network(p, strict=False):
                    return True
            except ValueError:
                continue
        return False

    def client_ip(self, request: Request) -> str:
        """The peer, or the last untrusted X-Forwarded-For hop when the peer is a trusted proxy."""
        peer = request.client.host if request.client else "unknown"
        try:
            if not self._trusted(ipaddress.ip_address(peer)):
                return peer
            for hop in reversed([h.strip() for h in ",".join(request.headers.getlist("x-forwarded-for")).split(",") if h.strip()]):
                if not self._trusted(ipaddress.ip_address(hop)):
                    return hop
        except ValueError:
            pass
        return peer

    def client_known(self, request: Request) -> bool:
        """False when a trusted proxy did not say who it speaks for (client_ip() is then only the proxy itself)."""
        try:
            return not self._trusted(ipaddress.ip_address(self.client_ip(request)))
        except ValueError:
            return False

    def came_through_proxy(self, request: Request) -> bool:
        """A proxy we were not told about sits in front: the peer address says nothing about the real client."""
        peer = request.client.host if request.client else ""
        try:
            if self._trusted(ipaddress.ip_address(peer)):
                return False
        except ValueError:
            pass
        return any(h in request.headers for h in ("x-forwarded-for", "forwarded", "x-real-ip", "via", "cf-connecting-ip"))

    def charge(self, *keys: str) -> None:
        try:
            self.throttle.begin(*keys)
        except security.Locked as e:
            raise HTTPException(429, "Too many attempts. Try again later.",
                                headers={"Retry-After": str(int(e.retry_after) + 1)}) from e

    async def check_password(self, password: str, stored: str | None) -> bool:
        async with self.hash_slots:
            return await asyncio.to_thread(security.verify_password, password, stored)

    async def hash_password(self, password: str) -> str:
        async with self.hash_slots:
            return await asyncio.to_thread(security.hash_password, password)


def validate(model_cls, data: dict):
    """Validate into a config model; the message names the field, never echoes the value (it may be a secret)."""
    try:
        return model_cls.model_validate(data)
    except ValidationError as e:
        raise HTTPException(422, "; ".join(
            f"{'.'.join(str(x) for x in err['loc'])}: {err['msg'].removeprefix('Value error, ')}" for err in e.errors())) from e
