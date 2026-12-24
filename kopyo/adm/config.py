"""ADM's part of Kopyo's configuration: where agents run and how they are told to work."""

from __future__ import annotations

import re
import secrets
import ssl
from typing import Literal

from pydantic import BaseModel, Field, field_validator

AGENTS = {"claude": "Claude Code", "codex": "Codex", "hermes": "Hermes"}      # what can run a job
RUNNER_MAX = 40


def via_telerouter(runner: str) -> bool:
    """"telerouter" = the machine named in the settings (or the obvious one), "tr:<id>" = another of its machines."""
    return runner == "telerouter" or runner.startswith("tr:")


HTTPS_RE = re.compile(r"^https://[A-Za-z0-9.\-\[\]:]+(/[A-Za-z0-9._~/%-]*)?$")
NAME_RE = re.compile(r"^[^\x00-\x1f<>]{1,64}$")


def new_id() -> str:
    return secrets.token_hex(4)


def _https(v: str, allow_empty: bool = True) -> str:
    v = v.strip().rstrip("/")
    if not v and allow_empty:
        return ""
    if not HTTPS_RE.match(v):
        raise ValueError("must be an https:// URL")
    return v


def _ca(v: str) -> str:
    v = v.strip()
    if not v:
        return ""
    if len(v) > 8000 or v.count("-----BEGIN CERTIFICATE-----") != 1:
        raise ValueError("one PEM certificate")
    try:
        ssl.create_default_context(cadata=v)
    except (ValueError, ssl.SSLError) as e:
        raise ValueError("not a PEM certificate") from e
    return v + "\n"


class Telerouter(BaseModel):
    """Where agent sessions come from: telerouter's Sessions API (/v1) with a token that has the sessions scope."""
    url: str = ""                       # https://telerouter.lan:8443
    token: str = ""                     # trm_... (write-only)
    ca_pem: str = ""                    # telerouter's CA (its /ca.pem); "" = public CAs
    machine: str = ""                   # machine name; "" = the only one that allows API sessions
    folder: str = "~/kopyo-jobs"          # job folders are created below this on the agent machine

    _url = field_validator("url")(classmethod(lambda cls, v: _https(v)))
    _ca = field_validator("ca_pem")(classmethod(lambda cls, v: _ca(v)))

    @field_validator("token")
    @classmethod
    def _token(cls, v: str) -> str:
        v = v.strip()
        if v and not re.match(r"^trm_[A-Za-z0-9_-]{20,100}$", v):
            raise ValueError("a telerouter MCP token starts with trm_")
        return v

    @field_validator("machine")
    @classmethod
    def _machine(cls, v: str) -> str:
        v = " ".join(v.split())
        if v and not NAME_RE.match(v):
            raise ValueError("invalid machine name")
        return v

    @field_validator("folder")
    @classmethod
    def _folder(cls, v: str) -> str:
        v = " ".join(v.split()) or "~/kopyo-jobs"
        if not re.match(r"^~?[A-Za-z0-9_./ -]{0,150}$", v) or ".." in v.split("/"):
            raise ValueError("a plain path (letters, digits, _ . / - and spaces)")
        return v


class AgentSettings(BaseModel):
    adm_url: str = ""                   # how a telerouter agent's machine reaches Kopyo, e.g. https://192.168.1.30:8460
    guidance: str = Field(default="", max_length=4000)   # owner's notes for every job (sources, quality, language)
    max_concurrent: int = Field(default=2, ge=1, le=10)
    job_timeout_hours: float = Field(default=12, ge=0.25, le=72)
    max_nudges: int = Field(default=2, ge=0, le=5)        # "you stopped without finishing" reminders
    keep_sessions: bool = False         # leave finished jobs' tmux sessions / job folders (debugging)
    default_runner: str = Field(default="telerouter", max_length=RUNNER_MAX)   # "telerouter", "tr:<id>" or a machine id
    telerouter_model: str = ""          # the model when default_runner is one of telerouter's; "" = the agent's own default

    @field_validator("telerouter_model")
    @classmethod
    def _dm(cls, v: str) -> str:
        return _model(v)

    _url = field_validator("adm_url")(classmethod(lambda cls, v: _https(v)))


MODEL_RE = re.compile(r"^[A-Za-z0-9._:/\[\]@+-]{0,100}$")


def _model(v: str) -> str:
    v = v.strip()
    if not MODEL_RE.match(v):
        raise ValueError("model names: letters, digits and . _ : / [ ] @ + -")
    return v


class Machine(BaseModel):
    """A machine ADM reaches over SSH itself and runs a one-off agent process on for each job (no tmux)."""
    id: str = Field(default_factory=new_id)
    name: str
    host: str
    port: int = Field(default=22, ge=1, le=65535)
    username: str
    host_key: str = ""                  # pinned OpenSSH public host key (fetched, confirmed by the admin)
    kind: Literal["claude", "codex", "hermes"] = "claude"
    # ADM's own default for its jobs on this machine, passed as --model (Hermes: "provider:model" -> --provider/--model).
    # It never changes Claude Code's or Hermes' own default; "" = let the agent use its own default.
    default_model: str = ""
    models: list[str] = Field(default_factory=list, max_length=20)     # favourites, listed first in the request form
    # what the agent on the machine offers (Settings -> Load models), refreshed on demand
    available_models: list[str] = Field(default_factory=list, max_length=1500)
    hermes_providers: list[str] = Field(default_factory=list, max_length=50)  # Hermes provider slugs with credentials
    agent_default: str = ""            # the agent's own default model there (shown, never changed by ADM)
    models_checked: float = 0
    permission_mode: Literal["default", "acceptEdits", "auto", "bypassPermissions", "dontAsk"] = "auto"  # Claude
    hermes_provider: str = ""           # Hermes --provider ("" = its default)
    hermes_yolo: bool = True            # Hermes: run tools without asking (nobody can answer a prompt)
    # Codex: "workspace-write" lets it change only the job's folder (and use the network), the other one everything
    codex_sandbox: Literal["workspace-write", "danger-full-access"] = "workspace-write"
    folder: str = "~/kopyo-jobs"          # job folders are created below this
    tunnel_port: int = Field(default=47910, ge=1024, le=65535)   # loopback port on the machine -> ADM
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = " ".join(v.split())
        if not NAME_RE.match(v):
            raise ValueError("1-64 characters, no control characters or < >")
        return v

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip()
        if not re.match(r"^[A-Za-z0-9.\-:\[\]]{1,253}$", v):
            raise ValueError("a host name or IP address")
        return v

    @field_validator("username")
    @classmethod
    def _user(cls, v: str) -> str:
        v = v.strip()
        if not re.match(r"^[a-z_][a-z0-9_.-]{0,31}$", v):
            raise ValueError("a Unix user name")
        return v

    @field_validator("host_key")
    @classmethod
    def _hostkey(cls, v: str) -> str:
        v = v.strip()
        if v and not re.match(r"^(ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa) [A-Za-z0-9+/=]{40,1000}$", v):
            raise ValueError("an OpenSSH public host key")
        return v

    @field_validator("default_model", "hermes_provider")
    @classmethod
    def _m(cls, v: str) -> str:
        return _model(v)

    @field_validator("models", "available_models", "hermes_providers")
    @classmethod
    def _ms(cls, v: list[str]) -> list[str]:
        return [m for m in (_model(x) for x in v) if m]

    @field_validator("agent_default")
    @classmethod
    def _ad(cls, v: str) -> str:
        return _model(v)

    @property
    def agent(self) -> str:
        return AGENTS[self.kind]

    def split_model(self, model: str) -> tuple[str, str]:
        """Hermes: "provider:model" -> (provider, model) when the prefix is one of its providers, else
        (the machine's provider setting, model). Claude Code: ("", model)."""
        if self.kind == "hermes" and ":" in model:
            prov, _, rest = model.partition(":")
            if prov in self.hermes_providers and rest:
                return prov, rest
        return (self.hermes_provider if self.kind == "hermes" else ""), model

    @field_validator("folder")
    @classmethod
    def _folder(cls, v: str) -> str:
        v = " ".join(v.split()) or "~/kopyo-jobs"
        if not re.match(r"^~?[A-Za-z0-9_./-]{1,150}$", v) or ".." in v.split("/") or v in ("~", "/", "~/"):
            raise ValueError("a plain folder path without spaces, e.g. ~/kopyo-jobs")
        return v.rstrip("/")


class AdmConfig(BaseModel):
    telerouter: Telerouter = Field(default_factory=Telerouter)
    agent: AgentSettings = Field(default_factory=AgentSettings)
    machines: list[Machine] = Field(default_factory=list, max_length=20)
