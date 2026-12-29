"""Outbound HTTP. Certificates are always verified; redirects are followed only to hosts on an allow-list; every
response is size-limited. Nothing about the owner is sent: the User-Agent is just the app name."""

from __future__ import annotations

import asyncio
import re
import zlib
from urllib.parse import urljoin, urlsplit

import httpx

from . import __version__

UA = f"kopyo/{__version__}"


def quote(s: str, n: int = 300) -> str:
    """Mark words that come from another program or an agent: they may name paths or addresses, so only admins see them."""
    s = " ".join(str(s).replace("\x1e", "").replace("\x1f", "").split())[:n]
    return f"\x1e{s}\x1f" if s else ""


def shown(s: str, admin: bool) -> str:
    """A note as an admin (everything) or a member (without quoted words) may read it."""
    if not admin:
        s = re.sub(r":? ?\(?\x1e[^\x1f]*\x1f\)?", "", s)
    return s.replace("\x1e", "").replace("\x1f", "").strip()


class RemoteError(Exception):
    """The message is shown to people: never put a URL with a key, or a response body, in it."""

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code                        # the HTTP status, when the service answered

    @property
    def refused(self) -> bool:
        """The service understood and said no: asking again will not help."""
        return 400 <= self.code < 500 and self.code not in (401, 403, 408, 429)


class BadAnswer(RemoteError):
    """The service is there, but this one answer is no use: other questions may still work."""


async def body_of(r: httpx.Response, limit: int) -> bytes:
    """The body, unpacked here so that a few packed kilobytes can't become gigabytes before anyone counts them."""
    packed = r.headers.get("content-encoding", "identity").strip().lower()
    if packed not in ("", "identity", "gzip", "x-gzip"):
        raise BadAnswer("the answer has an unknown encoding")
    z = zlib.decompressobj(31) if "gzip" in packed else None
    out = bytearray()
    async for chunk in r.stream:
        while chunk:
            if z:
                try:
                    out += z.decompress(chunk, limit + 1 - len(out))
                except zlib.error as e:
                    raise BadAnswer("the answer is damaged") from e
                chunk = z.unconsumed_tail
            else:
                out += chunk
                chunk = b""
            if len(out) > limit:
                raise BadAnswer("the answer was too large")
    return bytes(out)


def client(ctx, **kw) -> httpx.AsyncClient:
    if ctx.transport:
        kw["transport"] = ctx.transport
    return httpx.AsyncClient(timeout=httpx.Timeout(kw.pop("timeout", 25), connect=8), follow_redirects=False,
                             headers={"User-Agent": UA, "Accept-Encoding": "gzip"} | kw.pop("headers", {}), trust_env=False, **kw)


async def fetch(http: httpx.AsyncClient, url: str, hosts: set[str], limit: int, total: float = 60,
                *, headers: dict | None = None) -> tuple[int, httpx.Headers, bytes]:
    """GET an https URL whose host, and every redirect's host, is in `hosts`."""
    async def go() -> tuple[int, httpx.Headers, bytes]:
        at = url
        for _ in range(4):
            u = urlsplit(at)
            if u.scheme != "https" or u.hostname not in hosts or u.port not in (None, 443):
                raise BadAnswer("it points to an unexpected address")
            async with http.stream("GET", at, headers=headers if at == url else None) as r:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                    at = urljoin(at, r.headers["location"])
                    continue
                return r.status_code, r.headers, await body_of(r, limit)
        raise BadAnswer("too many redirects")
    try:
        return await asyncio.wait_for(go(), total)
    except (httpx.InvalidURL, ValueError) as e:
        raise BadAnswer("it points to an unreadable address") from e
    except httpx.HTTPError as e:
        raise RemoteError(f"{urlsplit(url).hostname} can't be reached ({e.__class__.__name__})") from e
    except TimeoutError as e:
        raise RemoteError(f"{urlsplit(url).hostname} took too long") from e
