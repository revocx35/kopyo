"""What the admin sets in the web UI, kept in /data/config.json (0600). Secrets are write-only in the API."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator

from .adm.config import AdmConfig
from .countries import COUNTRIES

log = logging.getLogger("kopyo.config")
SECRET_FIELDS = {"api_key", "password", "token"}
LOCAL_SUFFIXES = (".local", ".lan", ".home", ".internal", ".home.arpa")
LANGS = {
    "tr": "Turkish", "en": "English", "de": "German", "es": "Spanish", "fr": "French", "it": "Italian", "pt": "Portuguese",
    "pt-BR": "Portuguese (Brazil)", "nl": "Dutch", "pl": "Polish", "ru": "Russian", "uk": "Ukrainian", "ar": "Arabic",
    "he": "Hebrew", "el": "Greek", "ro": "Romanian", "hu": "Hungarian", "cs": "Czech", "sk": "Slovak", "sv": "Swedish",
    "no": "Norwegian", "da": "Danish", "fi": "Finnish", "bg": "Bulgarian", "hr": "Croatian", "sr": "Serbian",
    "sl": "Slovenian", "fa": "Persian", "hi": "Hindi", "id": "Indonesian", "vi": "Vietnamese", "th": "Thai",
    "ja": "Japanese", "ko": "Korean", "zh": "Chinese"}


def is_local_host(host: str) -> bool:
    """A LAN address, loopback, or a name that can't be on the public internet (Docker service names included)."""
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
        return ip.is_private or ip.is_loopback
    except ValueError:
        return "." not in host or host.lower().endswith(LOCAL_SUFFIXES)


def service_url(v: str) -> str:
    """https:// anywhere; http:// only for services on the local network (the *arr apps have no TLS by default)."""
    v = v.strip().rstrip("/")
    if not v:
        return ""
    u = urlsplit(v)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.query or u.fragment or \
            not re.match(r"^https?://[A-Za-z0-9.\-_\[\]:]+(/[A-Za-z0-9._~/%-]*)?$", v):
        raise ValueError("a plain address like http://192.168.1.20:7878")
    _ = u.port                      # raises ValueError for a bad port
    if u.scheme == "http" and not is_local_host(u.hostname):
        raise ValueError("use https:// for services outside your own network")
    return v


def _path(v: str) -> str:
    v = v.strip().rstrip("/")
    if v and (not re.match(r"^/[^\x00-\x1f]{1,300}$", v) or ".." in v.split("/")):
        raise ValueError("an absolute path")
    return v


def _api_key(v: str) -> str:
    v = v.strip()
    if v and not re.match(r"^[A-Za-z0-9]{16,128}$", v):
        raise ValueError("an API key is letters and digits")
    return v


class Arr(BaseModel):
    url: str = ""
    api_key: str = ""
    quality_profile: int = 0            # 0 = the first one
    root_folder: str = ""               # as the service sees it; "" = its first one
    # where the service's library folder is inside Kopyo, when the two containers mount it differently
    remote_path: str = ""
    local_path: str = ""

    _u = field_validator("url")(classmethod(lambda cls, v: service_url(v)))
    _p = field_validator("root_folder", "remote_path", "local_path")(classmethod(lambda cls, v: _path(v)))
    _k = field_validator("api_key")(classmethod(lambda cls, v: _api_key(v)))

    @property
    def ready(self) -> bool:
        return bool(self.url and self.api_key)

    def to_remote(self, path: str) -> str:
        if self.remote_path and self.local_path and (path == self.local_path or path.startswith(self.local_path + "/")):
            return self.remote_path + path[len(self.local_path):]
        return path

    def to_local(self, path: str) -> str:
        if self.remote_path and self.local_path and (path == self.remote_path or path.startswith(self.remote_path + "/")):
            return self.local_path + path[len(self.remote_path):]
        return path


class Qbit(BaseModel):
    url: str = ""
    username: str = Field(default="", max_length=100)
    password: str = Field(default="", max_length=300)

    _u = field_validator("url")(classmethod(lambda cls, v: service_url(v)))

    @property
    def ready(self) -> bool:
        return bool(self.url)


class Jellyfin(BaseModel):
    """Another player for the same files: what people watched is kept the same in both."""
    url: str = ""
    api_key: str = ""

    _u = field_validator("url")(classmethod(lambda cls, v: service_url(v)))
    _k = field_validator("api_key")(classmethod(lambda cls, v: _api_key(v)))

    @property
    def ready(self) -> bool:
        return bool(self.url and self.api_key)


class Handoff(BaseModel):
    """When the built-in ADM takes a download over, and when it hands it back."""
    enabled: bool = True
    min_kbps: int = Field(default=500, ge=1, le=1_000_000)           # KB/s
    slow_minutes: int = Field(default=30, ge=1, le=10_080)
    notfound_minutes: int = Field(default=120, ge=1, le=43_200)
    give_back: bool = True              # ADM found nothing better: continue in qBittorrent / search again
    keep_slow: bool = True              # leave the slow torrent running while ADM looks


class Subtitles(BaseModel):
    languages: list[str] = Field(default_factory=lambda: ["en"], max_length=10)
    auto: bool = True                   # fetch these for every title in the library
    beside_media: bool = False          # save next to the video (other players see them) instead of in /data
    hearing_impaired: bool = False      # prefer subtitles for the deaf and hard of hearing

    @field_validator("languages")
    @classmethod
    def _langs(cls, v: list[str]) -> list[str]:
        bad = [x for x in v if x not in LANGS]
        if bad:
            raise ValueError(f"unknown language {bad[0][:20]}")
        return list(dict.fromkeys(v))


class Playback(BaseModel):
    gpu: Literal["auto", "vaapi", "nvenc", "off"] = "auto"
    max_transcodes: int = Field(default=4, ge=1, le=32)
    offline_gb: int = Field(default=10, ge=0, le=2000)      # room for files converted for phones; 0 = originals only
    detect_intros: bool = True
    skip_mode: Literal["button", "auto", "off"] = "button"


class Library(BaseModel):
    kind: Literal["movies", "shows"]
    path: str

    @field_validator("path")
    @classmethod
    def _needed(cls, v: str) -> str:
        if not _path(v):
            raise ValueError("choose a folder")
        return _path(v)


class Security(BaseModel):
    session_idle_days: int = Field(default=14, ge=1, le=90)
    session_absolute_days: int = Field(default=60, ge=1, le=365)


class Native(BaseModel):
    countries: list[str] = Field(default_factory=list, max_length=249)
    token: str = Field(default="", max_length=2048, pattern=r"^[A-Za-z0-9._-]*$")

    @field_validator("countries")
    @classmethod
    def codes(cls, countries):
        if any(c not in COUNTRIES for c in countries):
            raise ValueError("Choose two-letter country codes")
        return list(dict.fromkeys(countries))


class Config(BaseModel):
    native: Native = Field(default_factory=Native)
    version: int = 1
    libraries: list[Library] = Field(default_factory=list, max_length=20)
    radarr: Arr = Field(default_factory=Arr)
    sonarr: Arr = Field(default_factory=Arr)
    qbittorrent: Qbit = Field(default_factory=Qbit)
    jellyfin: Jellyfin = Field(default_factory=Jellyfin)
    handoff: Handoff = Field(default_factory=Handoff)
    subtitles: Subtitles = Field(default_factory=Subtitles)
    playback: Playback = Field(default_factory=Playback)
    adm: AdmConfig = Field(default_factory=AdmConfig)
    security: Security = Field(default_factory=Security)


def redact(obj):
    """For the API: every secret becomes `<name>_set: bool`."""
    if isinstance(obj, BaseModel):
        obj = obj.model_dump()
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    if not isinstance(obj, dict):
        return obj
    return {(f"{k}_set" if k in SECRET_FIELDS else k): (bool(v) if k in SECRET_FIELDS else redact(v)) for k, v in obj.items()}


def merge_secrets(new: dict, old: dict) -> dict:
    """An empty secret in an update keeps the stored one, unless the address it belongs to changed: a stored key must
    never be sent to a new address just because someone edited the URL."""
    out = {k: v for k, v in new.items() if not k.endswith("_set")}
    moved = "url" in old and str(out.get("url", old["url"])).strip().rstrip("/") != old["url"]
    for k, v in old.items():
        if k in SECRET_FIELDS and out.get(k) in ("", None):
            out[k] = "" if moved else v
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge_secrets(out[k], v)
    return out


def write_private(path: Path, data: str | bytes) -> None:
    """Atomically write `data` to `path` with mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode() if isinstance(data, str) else data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class ConfigStore:
    def __init__(self, data_dir: str):
        self.path = Path(data_dir) / "config.json"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.config = self._load()

    def _load(self) -> Config:
        if not self.path.exists():
            return Config()
        try:
            return Config.model_validate_json(self.path.read_text())
        except ValueError:
            backup = self.path.with_suffix(f".broken-{int(time.time())}")
            os.replace(self.path, backup)
            log.error("config.json could not be read; moved to %s and starting with defaults", backup.name)
            return Config()

    def save(self) -> None:
        write_private(self.path, self.config.model_dump_json(indent=1))
