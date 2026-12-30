"""What ADM's parts share, seen through Kopyo: its settings, libraries, TLS files and media-folder threads."""

from __future__ import annotations

from types import SimpleNamespace

from ..ctx import Ctx
from .store import Db

NAMES = {"movies": "Movies", "shows": "TV shows"}


class Store:
    """Kopyo's configuration in the shape ADM's code expects."""

    def __init__(self, ctx: Ctx):
        self.ctx = ctx

    @property
    def config(self):
        return self.ctx.cfg.adm

    def library(self, lid: str):
        lib = next((x for x in self.ctx.cfg.libraries if x.path == lid), None)
        return SimpleNamespace(id=lib.path, name=NAMES[lib.kind], kind=lib.kind, path=lib.path, enabled=True) if lib else None


class State:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.settings, self.store, self.fs, self.stream = ctx.settings, Store(ctx), ctx.fs, ctx.stream
        self.db = Db(ctx.store.path.parent / "adm.db")
        self.own_cert = bool(ctx.settings.tls_cert)
        self.tls_ca_pem = "" if self.own_cert else ctx.files.ca_pem.decode()
        self.spki_pin = ctx.files.server_spki
        self.pool = ctx.fs_pool
        self.jobs = None

