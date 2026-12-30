"""ffprobe: what is inside a file, reduced to what playback needs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from fractions import Fraction

CONTAINERS = "matroska,webm,mov,mp4,avi,mpegts,mpeg,asf,ogg"          # what names.VIDEO can hold
AUDIO_CONTAINERS = "matroska,webm,mov,mp4,ogg,aac,ac3,eac3,mp3,flac,wav,adts"
TEXT_SUBS = {"subrip", "ass", "ssa", "webvtt", "mov_text", "text"}
LANG3 = {"tur": "tr", "eng": "en", "ger": "de", "deu": "de", "spa": "es", "fre": "fr", "fra": "fr", "ita": "it", "por": "pt", "pob": "pt-BR",
         "dut": "nl", "nld": "nl", "pol": "pl", "rus": "ru", "ukr": "uk", "ara": "ar", "heb": "he", "gre": "el", "ell": "el", "rum": "ro",
         "ron": "ro", "hun": "hu", "cze": "cs", "ces": "cs", "slo": "sk", "slk": "sk", "swe": "sv", "nor": "no", "nob": "no", "dan": "da",
         "fin": "fi", "bul": "bg", "hrv": "hr", "srp": "sr", "slv": "sl", "per": "fa", "fas": "fa", "hin": "hi", "ind": "id", "vie": "vi",
         "tha": "th", "jpn": "ja", "kor": "ko", "chi": "zh", "zho": "zh", "zht": "zh", "zhe": "zh"}


class ProbeError(Exception):
    pass


def lang(code: str) -> str:
    code = (code or "").strip()
    if code.lower() in LANG3:
        return LANG3[code.lower()]
    base = code.replace("_", "-").split("-")
    if base[0].lower() == "pt" and len(base) > 1 and base[1].upper() == "BR":
        return "pt-BR"
    return base[0].lower() if len(base[0]) == 2 and base[0].isalpha() else ""


def source(path: str, fd: int | None = None) -> list[str]:
    """The input of an ffmpeg or ffprobe command: a local file (or an open one, passed on by run()), and only real video
    containers. Playlists, scripts and pictures could name other files or addresses to open."""
    return ["-protocol_whitelist", "file", "-format_whitelist", CONTAINERS, "-i", "file:" + (f"/proc/self/fd/{fd}" if fd is not None else path)]


def audio_source(path: str, fd: int | None = None) -> list[str]:
    """Like `source`, for standalone audio / Matroska audio sidecar files."""
    return ["-protocol_whitelist", "file", "-format_whitelist", AUDIO_CONTAINERS, "-i", "file:" + (f"/proc/self/fd/{fd}" if fd is not None else path)]


async def run(*cmd: str, timeout: float = 60, limit: int = 64 * 1024 * 1024, fd: int | None = None) -> bytes:
    """Run a tool and return its stdout. It is killed on timeout, on too much output, and when we are cancelled."""
    p = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.PIPE, pass_fds=(fd,) if fd is not None else ())
    err = bytearray()

    async def drain():
        while chunk := await p.stderr.read(4096):
            err.extend(chunk)
            del err[:-2000]
    side = asyncio.create_task(drain())
    try:
        async with asyncio.timeout(timeout):
            out = bytearray()
            while chunk := await p.stdout.read(65536):
                out += chunk
                if len(out) > limit:
                    raise ProbeError("too much output")
            await p.wait()
            await side
    except TimeoutError as e:
        raise ProbeError(f"{cmd[0].rsplit('/', 1)[-1]} took too long") from e
    finally:
        if p.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                p.kill()
            await p.wait()
        side.cancel()
    if p.returncode:
        raise ProbeError(err.decode(errors="replace").replace(f"file:/proc/self/fd/{fd}: ", "").strip().splitlines()[-1][:300] if err.strip() else f"exit {p.returncode}")
    return bytes(out)


def _f(v) -> float:
    try:
        return max(0.0, float(v))
    except (TypeError, ValueError):
        return 0.0


def reduce(d: dict) -> dict:
    fmt = d.get("format") or {}
    out: dict = {"container": str(fmt.get("format_name") or ""), "duration": _f(fmt.get("duration")), "start": _f(fmt.get("start_time")), "bitrate": int(_f(fmt.get("bit_rate"))),
                 "video": None, "audio": [], "subs": [], "chapters": []}
    for s in d.get("streams") or []:
        tags, disp = {k.lower(): v for k, v in (s.get("tags") or {}).items()}, s.get("disposition") or {}
        kind, codec = s.get("codec_type"), str(s.get("codec_name") or "")
        base = {"index": int(s.get("index", 0)), "codec": codec, "lang": lang(str(tags.get("language") or "")),
                "title": str(tags.get("title") or "")[:120], "default": bool(disp.get("default"))}
        if kind == "video" and not disp.get("attached_pic") and out["video"] is None:
            pix = str(s.get("pix_fmt") or "")
            try:
                fps = float(Fraction(s.get("avg_frame_rate") or "0/1"))
            except (ValueError, ZeroDivisionError):
                fps = 0.0
            rot = next((int(_abs(x.get("rotation"))) for x in s.get("side_data_list") or [] if "rotation" in x), 0)
            dovi = next((int(x.get("dv_profile") or 0) for x in s.get("side_data_list") or [] if "dv_profile" in x), 0)
            out["video"] = base | {"profile": str(s.get("profile") or ""), "level": int(_f(s.get("level"))), "width": int(s.get("width") or 0),
                                   "height": int(s.get("height") or 0), "bits": 10 if "10" in pix else 12 if "12" in pix else 8, "pix_fmt": pix,
                                   "fps": round(fps, 3), "hdr": s.get("color_transfer") in ("smpte2084", "arib-std-b67"), "rotation": rot, "dovi": dovi,
                                   "interlaced": str(s.get("field_order") or "progressive") not in ("progressive", "unknown")}
        elif kind == "audio":
            out["audio"].append(base | {"channels": int(s.get("channels") or 2), "profile": str(s.get("profile") or ""),
                                        "layout": str(s.get("channel_layout") or ""), "start": _f(s.get("start_time"))})
        elif kind == "subtitle":
            t = base["title"].lower()
            out["subs"].append(base | {"text": codec in TEXT_SUBS, "forced": bool(disp.get("forced")) or "forced" in t,
                                       "hi": bool(disp.get("hearing_impaired")) or "sdh" in t})
    for c in d.get("chapters") or []:
        out["chapters"].append({"start": _f(c.get("start_time")), "end": _f(c.get("end_time")),
                                "title": str((c.get("tags") or {}).get("title") or "")[:100]})
    return out


def _abs(v) -> float:
    try:
        return abs(float(v)) % 360
    except (TypeError, ValueError):
        return 0.0


async def probe(ffprobe: str, path: str, fd: int | None = None) -> dict:
    raw = await run(ffprobe, "-v", "error", "-show_format", "-show_streams", "-show_chapters", "-of", "json", *source(path, fd), timeout=90, fd=fd)
    try:
        out = reduce(json.loads(raw))
    except ValueError as e:
        raise ProbeError("unreadable ffprobe answer") from e
    if not out["video"] or re.search(r"image2|_pipe\b|\bgif\b", out["container"]):
        raise ProbeError("no video in this file")
    return out


async def probe_audio(ffprobe: str, path: str, fd: int | None = None) -> dict:
    """Probe a standalone audio file (or .mka sidecar). Returns duration, container, and the first audio stream."""
    raw = await run(ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", *audio_source(path, fd), timeout=60, fd=fd)
    try:
        out = reduce(json.loads(raw))
    except ValueError as e:
        raise ProbeError("unreadable ffprobe answer") from e
    if not out["audio"] or re.search(r"image2|_pipe\b|\bgif\b", out["container"]):
        raise ProbeError("no audio in this file")
    return out
