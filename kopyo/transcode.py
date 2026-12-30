"""ffmpeg command lines and the choice between playing a file as it is, repackaging it, and transcoding it (on the GPU
when there is one). Pure functions: no processes are started here except by detect_gpu()."""

from __future__ import annotations

import glob
import logging
import os
import re
from dataclasses import dataclass, field

from .probe import ProbeError, audio_source, run, source

log = logging.getLogger("kopyo.transcode")
SEGMENT = 4
BITRATE = {2160: 20_000, 1440: 12_000, 1080: 8_000, 720: 4_000, 480: 1_800, 360: 900}      # kbit/s ceilings
HEIGHTS = sorted(BITRATE)
SMALLER = 0.6                            # HEVC needs about this much of what H.264 needs


@dataclass
class Gpu:
    kind: str = "off"                    # off | vaapi | nvenc
    device: str = ""
    name: str = "CPU"
    tried: list[str] = field(default_factory=list)
    hevc: bool = False                   # it also encodes HEVC (for downloads)


@dataclass
class Plan:
    mode: str                            # direct | copy | transcode
    height: int = 0
    audio: int | None = None             # stream index (>=0 embedded, <0 external dub id)
    copy_audio: bool = False
    reason: str = ""
    audio_path: str = ""                 # sidecar dub file path when audio is external
    audio_delay: float = 0.0             # >0 delays external dub relative to video t=0; <0 trims dub


async def detect_gpu(ffmpeg: str, want: str) -> Gpu:
    """Try a real (tiny) encode: a device node that exists is no proof that it works."""
    tried = []
    sample = ["-f", "lavfi", "-i", "testsrc2=s=640x360:d=0.3"]

    async def works(*args: str) -> str:
        try:
            await run(ffmpeg, "-v", "error", *args, "-f", "null", "-", timeout=20)
            return ""
        except (ProbeError, OSError) as e:
            return str(e) or type(e).__name__
    if want in ("auto", "vaapi"):
        for dev in sorted(glob.glob("/dev/dri/renderD*")):
            args = ["-init_hw_device", f"vaapi=va:{dev}", "-filter_hw_device", "va", *sample, "-vf", "format=nv12,hwupload,scale_vaapi=w=320:h=-2", "-c:v"]
            why = await works(*args, "h264_vaapi")
            if not why:
                return Gpu("vaapi", dev, f"VAAPI on {os.path.basename(dev)}", tried, not await works(*args, "hevc_vaapi"))
            tried.append(f"{os.path.basename(dev)}: {why}")
    if want in ("auto", "nvenc") and (want == "nvenc" or os.path.exists("/dev/nvidiactl")):
        why = await works(*sample, "-c:v", "h264_nvenc")
        if not why:
            return Gpu("nvenc", "", "NVIDIA NVENC", tried, not await works(*sample, "-c:v", "hevc_nvenc"))
        tried.append(f"NVENC: {why}")
    return Gpu(tried=tried)


def video_ok(v: dict, caps: set[str]) -> str:
    """'' when the browser can show this video stream as it is, else why not."""
    if v["hdr"] and "hdr" not in caps:
        return "HDR on an SDR screen"
    if v.get("dovi") == 5:
        return "Dolby Vision profile 5"
    if v["interlaced"]:
        return "interlaced video"
    codec = {"h264": "h264", "hevc": "hevc", "av1": "av1", "vp9": "vp9"}.get(v["codec"], "")
    if codec == "h264" and (v["bits"] > 8 or "422" in v["pix_fmt"] or "444" in v["pix_fmt"]):
        return "10-bit H.264"
    if codec != "h264" and (v["bits"] > 10 or "422" in v["pix_fmt"] or "444" in v["pix_fmt"]):
        return f"{v['bits']}-bit {v['pix_fmt']} video"
    need = codec + "10" if v["bits"] > 8 and codec != "h264" else codec
    return "" if codec and need in caps else f"{v['codec'].upper()} is not supported by this browser"


def for_display(info: dict, path: str) -> dict:
    """Full SBS packs two full-resolution views together. Keep the stored probe intact."""
    v = info["video"]
    if (v["width"] >= 3 * v["height"] and not v["rotation"]
            and re.search(r"(?i)(?<![a-z0-9])(?:full[ ._-]?sbs|fsbs)(?![a-z0-9])", os.path.basename(path))):
        return info | {"video": v | {"width": v["width"] // 2, "full_sbs": True}}
    return info


def plan(info: dict, caps: set[str], max_height: int = 0, audio: int | None = None) -> Plan:
    v = info["video"]
    tracks = info["audio"]
    a = next((t for t in tracks if t["index"] == audio), None) or next((t for t in tracks if t.get("default")), None) or (tracks[0] if tracks else None)
    aidx = a["index"] if a else None
    ext = str(a.get("external_path") or "") if a else ""
    adelay = float(a.get("audio_delay") or 0.0) if a else 0.0
    src_h = source_height(v)
    why = "Side by side 3D" if v.get("full_sbs") else video_ok(v, caps)
    if not why and max_height and src_h > max_height:
        why = f"quality set to {max_height}p"
    aac_ok = not a or a["codec"] == "aac" and a["channels"] <= 6 and a.get("profile", "") in ("", "LC", "HE-AAC", "HE-AACv2") or a["codec"] in ("ac3", "eac3", "opus", "flac", "mp3") and a["codec"] in caps
    if why:
        cap = min(max_height or 1080, 1080 if v["hdr"] or src_h > 1080 else src_h)
        return Plan("transcode", next((h for h in reversed(HEIGHTS) if h <= max(cap, 360)), 360), aidx, bool(a and not ext and a["codec"] == "aac" and a["channels"] <= 2), why, ext, adelay)
    is_first = not a or (a is tracks[0] and not ext)
    if not ext and aac_ok and is_first and any(c in info["container"].split(",") for c in ("mp4", "mov")) and v["codec"] in ("h264", "hevc", "av1"):
        return Plan("direct", src_h, aidx, True)
    # External sidecar dubs are always decoded/re-timed during HLS muxing so seeking & delays are sample-accurate with zero cluster preroll
    return Plan("copy", src_h, aidx, bool(a and not ext and aac_ok and a["codec"] != "mp3"), "" if aac_ok or ext else f"{a['codec'].upper()} sound", ext, adelay)


def _scale(w: int, h: int, height: int) -> tuple[int, int]:
    """Fit into the 16:9 box of `height`, never larger than the source, even numbers."""
    f = min(1.0, height / h, (height * 16 / 9) / w) if w and h else 1.0
    return max(2, round(w * f / 2) * 2), max(2, round(h * f / 2) * 2)


def _convert(v: dict, height: int, kbit: int, gpu: Gpu, hevc: bool = False, steady: bool = False) -> tuple[list[str], list[str]]:
    """(options before the input, video options) for converting to H.264 or HEVC at most `kbit` strong. `steady` aims for
    the same average on the processor as on a GPU, so that the size of the file is known beforehand."""
    w, h = _scale(v["width"], v["height"], height)
    # Some files signal half-width pixels for the pair. Each individual view has square pixels.
    crop = ["crop=iw/2:ih:0:0", "setsar=1"] if v.get("full_sbs") else []
    limit = ["-maxrate", f"{kbit}k", "-bufsize", f"{kbit * 2}k"]
    mean = ["-b:v", f"{kbit * 3 // 4}k"]
    keys = ["-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT})"]
    name, profile = ("hevc", ["-profile:v", "main", "-tag:v", "hvc1"]) if hevc else ("h264", ["-profile:v", "high"])
    if gpu.kind == "vaapi" and not v["rotation"]:
        # what the GPU can't decode arrives as normal frames: hwupload takes those, GPU frames pass through
        vf = [*crop, "format=nv12|p010|vaapi", "hwupload", *(["deinterlace_vaapi"] if v["interlaced"] else []),
              *(["tonemap_vaapi=format=nv12:t=bt709:m=bt709:p=bt709"] if v["hdr"] else []), f"scale_vaapi=w={w}:h={h}:format=nv12"]
        # Crop decoded frames before upload. Hardware frames can ignore the crop rectangle.
        decode = [] if crop else ["-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi"]
        return (["-init_hw_device", f"vaapi=va:{gpu.device}", *decode,
                 "-filter_hw_device", "va"], ["-c:v", f"{name}_vaapi", *profile, *mean, *limit, *keys, "-vf", ",".join(vf)])
    vf = crop + (["bwdif"] if v["interlaced"] else [])
    if v["hdr"]:
        vf += ["zscale=t=linear:npl=100", "format=gbrpf32le", "zscale=p=bt709", "tonemap=hable:desat=0", "zscale=t=bt709:m=bt709:r=tv"]
    vf += [f"scale={w}:{h}", "format=yuv420p"]
    if gpu.kind == "nvenc":
        enc = ["-c:v", f"{name}_nvenc", "-preset", "p4", *profile, *mean, *limit, *keys, "-forced-idr", "1"]
    else:
        enc = ["-c:v", "libx265" if hevc else "libx264", "-preset", "veryfast", *(mean if steady else ["-crf", "22"]), *limit, *profile, *keys,
               *(["-x265-params", "log-level=error"] if hevc else [])]
    return [], [*enc, "-vf", ",".join(vf)]


def _ext_audio_args(audio_path: str, audio_fd: int | None, target: float) -> tuple[list[str], list[str]]:
    """Input options and audio filter to align an external sidecar audio track accurately to `target` seconds
    (zero Matroska cluster preroll, preserves negative/positive delays)."""
    if target < -0.002:
        delay_ms = round(-target * 1000)
        return [*audio_source(audio_path, audio_fd)], [f"adelay={delay_ms}:all=1", "asetpts=PTS-STARTPTS"]
    fast = max(0.0, target - 2.0)
    fine = max(0.0, target - fast)
    pre = ["-ss", f"{fast:.3f}"] if fast > 0 else []
    af = [f"atrim=start={fine:.4f}", "asetpts=PTS-STARTPTS"] if fine > 0.002 else ["asetpts=PTS-STARTPTS"]
    return [*pre, *audio_source(audio_path, audio_fd)], af


def command(ffmpeg: str, path: str, info: dict, p: Plan, start: float, out_dir: str, gpu: Gpu,
            fd: int | None = None, audio_fd: int | None = None, video_offset: float | None = None) -> list[str]:
    v = info["video"]
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    if p.mode == "transcode":
        before, enc = _convert(v, p.height, BITRATE[p.height], gpu)
        cmd += before
    else:
        enc = ["-c:v", "copy", *(["-tag:v", "hvc1"] if v["codec"] == "hevc" else [])]
        cmd += ["-noaccurate_seek"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += [*source(path, fd)]
    ext_af: list[str] = []
    if p.audio_path:
        # Align external audio to the actual video keyframe (video_offset) minus the dub's playback delay
        actual_start = start if video_offset is None else video_offset
        inp_a, ext_af = _ext_audio_args(p.audio_path, audio_fd, actual_start - p.audio_delay)
        cmd += inp_a
    cmd += ["-map", f"0:{v['index']}"]
    if p.audio_path:
        cmd += ["-map", "1:a:0"]
    elif p.audio is not None:
        cmd += ["-map", f"0:{p.audio}"]
    cmd += ["-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1", *enc]
    if p.audio_path:
        af_str = ",".join([*ext_af, "aresample=async=1000"])
        cmd += ["-c:a", "aac", "-ac", "2", "-b:a", "192k", "-af", af_str]
    elif p.audio is not None:
        cmd += ["-c:a", "copy"] if p.copy_audio else ["-c:a", "aac", "-ac", "2", "-b:a", "192k", "-af", "aresample=async=1000"]
    return cmd + ["-max_muxing_queue_size", "2048", "-avoid_negative_ts", "make_zero", "-f", "hls", "-hls_time", str(SEGMENT),
                  "-hls_playlist_type", "event", "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4", "-hls_flags",
                  "independent_segments+temp_file", "-hls_segment_filename", f"{out_dir}/s%05d.m4s", f"{out_dir}/index.m3u8"]


# -- one whole file, for keeping on a phone -------------------------------------------------------
def source_height(v: dict) -> int:
    """1920x800 is still "1080p"."""
    return max(v["height"], round(v["width"] * 9 / 16))


def file_rates(height: int, hevc: bool) -> tuple[int, int]:
    """(the most the video may take, sound) in kbit/s."""
    return round(BITRATE[height] * (SMALLER if hevc else 1)), 128 if height <= 480 else 160


def file_size(info: dict, height: int, hevc: bool) -> int:
    """About how many bytes the converted file will have."""
    video, sound = file_rates(height, hevc)
    return round((video * 3 / 4 + (sound if info["audio"] else 0)) * 1000 / 8 * info["duration"])


def file_command(ffmpeg: str, path: str, info: dict, height: int, hevc: bool, audio: int | None, out: str, gpu: Gpu,
                 fd: int | None = None, audio_path: str = "", audio_fd: int | None = None, audio_delay: float = 0.0) -> list[str]:
    """An MP4 with one picture and one sound track, its index in front. Progress goes to stdout."""
    v = info["video"]
    kbit, sound = file_rates(height, hevc)
    before, enc = _convert(v, height, kbit, gpu, hevc, steady=True)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-progress", "pipe:1", "-stats_period", "1", *before,
           *source(path, fd)]
    ext_af: list[str] = []
    if audio_path:
        inp_a, ext_af = _ext_audio_args(audio_path, audio_fd, -audio_delay)
        cmd += inp_a
    cmd += ["-map", f"0:{v['index']}"]
    if audio_path:
        af_str = ",".join([*ext_af, "aresample=async=1000"])
        cmd += ["-map", "1:a:0", "-c:a", "aac", "-ac", "2", "-b:a", f"{sound}k", "-af", af_str]
    elif audio is not None:
        cmd += ["-map", f"0:{audio}", "-c:a", "aac", "-ac", "2", "-b:a", f"{sound}k", "-af", "aresample=async=1000"]
    return cmd + ["-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1", *enc, "-max_muxing_queue_size", "2048",
                  "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", "-f", "mp4", out]
