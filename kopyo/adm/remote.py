"""Outbound HTTPS: telerouter's Sessions API. Certificates are always verified (a private CA is
pinned per service, never `verify=False`), redirects are not followed, secrets go in headers only."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl

import httpx

from .. import __version__
from ..net import RemoteError, body_of
from .config import Telerouter

log = logging.getLogger("kopyo.adm.remote")


def _ssl(ca_pem: str) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if ca_pem:
        ctx.load_verify_locations(cadata=ca_pem)
    return ctx


def _detail(code: int, body: bytes) -> str:
    with contextlib.suppress(ValueError, AttributeError):
        d = json.loads(body).get("detail")
        if isinstance(d, str):
            return d[:300]
    return f"HTTP {code}"


class TelerouterClient:
    def __init__(self, cfg: Telerouter, transport: httpx.AsyncBaseTransport | None = None):
        if not cfg.url or not cfg.token:
            raise RemoteError("telerouter is not set up (Admin, Built-in ADM)")
        self.cfg = cfg
        kw: dict = {"transport": transport} if transport else {"verify": _ssl(cfg.ca_pem)}
        self.http = httpx.AsyncClient(base_url=cfg.url, timeout=httpx.Timeout(30, connect=10),
                                      follow_redirects=False, headers={
                                          "Authorization": f"Bearer {cfg.token}",
                                          "User-Agent": f"kopyo/{__version__}", "Accept-Encoding": "gzip"}, **kw)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        await self.http.aclose()

    async def _call(self, method: str, path: str, **kw) -> dict:
        try:
            async with asyncio.timeout(60), self.http.stream(method, path, **kw) as r:
                body = await body_of(r, 5_000_000)
        except (httpx.HTTPError, TimeoutError) as e:
            raise RemoteError(f"telerouter unreachable ({e.__class__.__name__})") from e
        if r.status_code >= 400:
            raise RemoteError(f"telerouter: {_detail(r.status_code, body)}")
        try:
            return json.loads(body)
        except ValueError as e:
            raise RemoteError("telerouter sent no JSON (is the URL right?)") from e

    async def machines(self) -> list[dict]:
        return (await self._call("GET", "/v1/machines")).get("machines", [])

    async def create(self, **body) -> dict:
        return await self._call("POST", "/v1/sessions", json=body)

    async def get(self, sid: str) -> dict:
        return await self._call("GET", f"/v1/sessions/{sid}")

    async def send(self, sid: str, text: str, timeout: int = 0) -> dict:
        return await self._call("POST", f"/v1/sessions/{sid}/messages", json={"text": text, "timeout": timeout})

    async def screen(self, sid: str, history: int = 0) -> str:
        return (await self._call("GET", f"/v1/sessions/{sid}/screen", params={"history": history})).get("screen", "")

    async def close(self, sid: str) -> dict:
        return await self._call("DELETE", f"/v1/sessions/{sid}")
