"""Outbound HTTPS: telerouter's Sessions API. Certificates are always verified (a private CA is
pinned per service, never `verify=False`), redirects are not followed, secrets go in headers only."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import ssl

import httpx

from .. import __version__
from ..net import RemoteError, body_of
from .config import AGENTS, MODEL_RE, Telerouter

log = logging.getLogger("kopyo.adm.remote")
MODELS_MAX = 3000         # per agent, as in telerouter: Hermes offers hundreds, and one cut off here can't be found by searching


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


def offered(machines: object) -> list[dict]:
    """telerouter's list of machines, only what Kopyo uses and only in the expected form."""
    out = []
    for m in machines if isinstance(machines, list) else []:
        mid = str(m.get("id") or "") if isinstance(m, dict) else ""
        if not re.match(r"^[A-Za-z0-9_-]{1,32}$", mid):
            continue
        kind, models, default = str(m.get("agent_kind") or "claude"), m.get("models"), str(m.get("default_model") or "")
        # versions before 0.46 say nothing about tools and give them to Claude Code only
        problem = "" if m.get("supports_mcp_servers", kind == "claude") else "telerouter can't give it Kopyo's tools; update telerouter"
        if not problem and m.get("state", "ready") != "ready":
            problem = "telerouter can't reach it now"
        out.append({"id": mid, "name": " ".join(str(m.get("name") or mid).split())[:64], "kind": kind, "problem": problem,
                    "agent": AGENTS.get(kind, "") or " ".join(kind.split())[:32], "default_model": default if MODEL_RE.match(default) else "",
                    "models": [x for x in models if isinstance(x, str) and x and MODEL_RE.match(x)][:MODELS_MAX] if isinstance(models, list) else []})
    return out


def main_machine(cfg: Telerouter, machines: list[dict]) -> dict | None:
    """The machine that plain "telerouter" means: the one in the settings, else the only one, else a Claude Code one."""
    if cfg.machine:
        return next((m for m in machines if cfg.machine.lower() in (m["id"].lower(), m["name"].lower())), None)
    return next((m for m in machines if m["kind"] == "claude"), machines[0] if machines else None)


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

    async def named(self, name: str) -> dict | None:
        """This app's open session with that name."""
        found = (await self._call("GET", "/v1/sessions")).get("sessions")
        return next((s for s in found if isinstance(s, dict) and s.get("name") == name and s.get("state") not in ("closed", "failed")),
                    None) if isinstance(found, list) else None

    async def get(self, sid: str) -> dict:
        return await self._call("GET", f"/v1/sessions/{sid}")

    async def send(self, sid: str, text: str, timeout: int = 0) -> dict:
        return await self._call("POST", f"/v1/sessions/{sid}/messages", json={"text": text, "timeout": timeout})

    async def screen(self, sid: str, history: int = 0) -> str:
        return (await self._call("GET", f"/v1/sessions/{sid}/screen", params={"history": history})).get("screen", "")

    async def close(self, sid: str) -> dict:
        return await self._call("DELETE", f"/v1/sessions/{sid}")
