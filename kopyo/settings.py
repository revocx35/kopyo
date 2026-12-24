"""KOPYO_* environment: deployment knobs only. Everything else is set in the web UI (config.json)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from . import __version__


def _list(v: str) -> list[str]:
    return [x.strip() for x in v.replace(";", ",").split(",") if x.strip()]


@dataclass
class Settings:
    data_dir: str = "/data"
    cache_dir: str = ""                                       # images and transcodes ("" = <data>/cache)
    https_port: int = 8460
    internal_port: int = 8461                                 # plain HTTP on 127.0.0.1: ADM agents behind SSH tunnels
    bind: str = "0.0.0.0"
    tls_names: list[str] = field(default_factory=list)        # extra names/IPs for the self-signed certificate
    tls_cert: str = ""
    tls_key: str = ""
    trusted_proxies: list[str] = field(default_factory=list)  # reverse proxies whose X-Forwarded-For counts
    media_roots: list[str] = field(default_factory=lambda: ["/media"])   # libraries must live below one of these
    staging_dir: str = ""                                     # ADM uploads in progress ("" = <data>/staging)
    max_upload_gb: int = 200
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    version: str = __version__

    @classmethod
    def from_env(cls) -> Settings:
        e = os.environ.get
        return cls(
            data_dir=e("KOPYO_DATA_DIR", "/data"), cache_dir=e("KOPYO_CACHE_DIR", ""),
            https_port=int(e("KOPYO_HTTPS_PORT", "8460")), internal_port=int(e("KOPYO_INTERNAL_PORT", "8461")),
            bind=e("KOPYO_BIND", "0.0.0.0"), tls_names=_list(e("KOPYO_TLS_NAMES", "")),
            tls_cert=e("KOPYO_TLS_CERT", ""), tls_key=e("KOPYO_TLS_KEY", ""),
            trusted_proxies=_list(e("KOPYO_TRUSTED_PROXIES", "")),
            media_roots=_list(e("KOPYO_MEDIA_ROOTS", "/media")) or ["/media"],
            staging_dir=e("KOPYO_STAGING_DIR", ""), max_upload_gb=int(e("KOPYO_MAX_UPLOAD_GB", "200")),
            ffmpeg=e("KOPYO_FFMPEG", "ffmpeg"), ffprobe=e("KOPYO_FFPROBE", "ffprobe"))

    @property
    def cache(self) -> str:
        return self.cache_dir or os.path.join(self.data_dir, "cache")

    @property
    def staging(self) -> str:
        return self.staging_dir or os.path.join(self.data_dir, "staging")
