#!/usr/bin/env python3
"""Packs the TV app into a .wgt file. It still has to be signed with a certificate made for your TV: see README.md here.

    python3 tizen/build.py --server https://kopyo.example.com      # the TV opens this address and may go nowhere else
    python3 tizen/build.py                                         # the TV asks for the address once
"""
from __future__ import annotations

import argparse
import json
import re
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
VERSION = "1.0.0"


def origin(address: str) -> str:
    """https only: the TV sends the password there, and refuses certificates it does not know."""
    u = urlsplit(address if "://" in address else "https://" + address)
    if u.scheme != "https" or not re.fullmatch(r"[A-Za-z0-9.-]+", u.hostname or "") or u.username or u.path not in ("", "/") or u.query:
        raise ValueError("the address must look like https://kopyo.example.com")
    return f"https://{u.hostname}" + (f":{u.port}" if u.port else "")


def build(out: Path, server: str = "") -> Path:
    where = origin(server) if server else ""
    config = (HERE / "config.xml").read_text()
    for name, value in {"VERSION": VERSION, "ORIGIN": where or "*", "HOST": urlsplit(where).hostname if where else "*"}.items():
        config = config.replace(f"@{name}@", value)
    files = {p.name: p.read_bytes() for p in sorted((HERE / "app").iterdir())}
    files |= {"config.xml": config.encode(), "icon.png": (HERE.parent / "kopyo/static/icon-512.png").read_bytes()}
    if where:
        files["server.js"] = f"window.KOPYO_SERVER = {json.dumps(where)};\n".encode()
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--server", default="", help="address of your Kopyo")
    p.add_argument("--out", type=Path, default=HERE / "dist" / "Kopyo.wgt")
    a = p.parse_args()
    try:
        print(build(a.out, a.server))
    except ValueError as e:
        p.error(str(e))
