"""Auto-sync a dubbed audio track to an existing video's audio track.

Studio dubs share the same Music & Effects (M&E) bed as the original audio even when dialogue changes.
Pipeline:
  1. Extract a lightweight 100 Hz M&E-isolated feature envelope (drop Center on 5.1+, L-R side channel on stereo,
     mono fallback) by streaming 8 kHz PCM from ffmpeg in small chunks (low RAM, bounded timeout/duration).
  2. Coarse global + symmetric windowed FFT cross-correlation across standard film FPS ratios (23.976 / 24 / 25)
     plus RANSAC line fitting to find exact offset, continuous speed drift, and mid-movie cuts (with boundary
     refinement and strict full-timeline coverage checks so truncated/wrong-episode dubs are rejected).
  3. Fine millisecond refinement via GCC-PHAT on raw 8 kHz PCM snippets around high-SNR anchors.
  4. Render the synced .mka sidecar: lossless stream-copy when only a shift is needed and total drift over the
     full duration stays under 40 ms (Option 1), or pitch-preserving re-encode (atempo / exact-duration segment
     stitching) when there is speed drift or mid-movie cuts.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .probe import ProbeError, audio_source, probe_audio, run, source

log = logging.getLogger("kopyo.dubsync")

SR = 8000                           # PCM sample rate for analysis
HOP = 80                            # 80 samples @ 8 kHz = 100 Hz (10 ms per envelope frame)
ENV_HZ = SR / HOP                   # 100.0 Hz
RATIOS = (1.0, 25 / 23.976, 23.976 / 25, 24 / 23.976, 23.976 / 24, 25 / 24, 24 / 25)
MIN_CONFIDENCE = 0.40
MAX_COPY_DRIFT_S = 0.04             # max allowed accumulated drift over the whole file for lossless copy
CUT_JUMP_S = 0.18                   # minimum offset jump to treat as a mid-movie cut
MAX_DURATION_S = 6 * 3600           # safety ceiling (6 hours)
STALL_S = 120.0                     # give up when ffmpeg delivers nothing for this long, however far it got
ENVELOPE_MAX_S = 3600.0             # the whole file is read, often over a network: 80 GB at 25 MB/s still fits


class SyncQueue:
    """Bound the whole sync including rendering. Never interrupt an admitted job for playback."""
    def __init__(self):
        self.changed = asyncio.Condition()
        self.waiting = []
        self.running = 0
        self.cache = OrderedDict()

    @contextlib.asynccontextmanager
    async def slot(self, priority, playing, check=lambda: None):
        ticket = (priority, object())
        async with self.changed:
            self.waiting.append(ticket)
            try:
                while self.running >= (1 if playing() else 2) or min(self.waiting, key=lambda t: t[0]) != ticket:
                    check()
                    try:
                        await asyncio.wait_for(self.changed.wait(), 2)
                    except TimeoutError:
                        pass
                check()
                self.running += 1
            finally:
                self.waiting.remove(ticket)
                self.changed.notify_all()
        try:
            yield
        finally:
            async with self.changed:
                self.running -= 1
                self.changed.notify_all()

    def remember(self, key, result):
        self.cache[key] = result
        self.cache.move_to_end(key)
        while len(self.cache) > 64 or sum(v[0].nbytes for v in self.cache.values()) > 64 * 1024**2:
            self.cache.popitem(last=False)


class SyncError(Exception):
    """The dub could not be reliably synced to the video."""


class SyncSlow(SyncError):
    """Reading took too long. That says nothing about the dub."""


@dataclass
class Segment:
    """One contiguous aligned stretch: t_dub = t_ref * ratio + offset for t_ref in [ref_start, ref_end]."""
    ref_start: float
    ref_end: float
    offset: float
    ratio: float = 1.0


@dataclass
class SyncPlan:
    offset: float                   # global offset (seconds): t_dub = t_ref * ratio + offset
    ratio: float                    # global speed ratio (e.g. 23.976/25 ≈ 0.95904 for PAL dub on NTSC video)
    confidence: float               # 0.0 .. 1.0
    mode: str                       # "copy" | "reencode"
    segments: list[Segment] = field(default_factory=list)
    anchors: int = 0
    fine_std_ms: float = 0.0
    playback_delay: float = 0.0     # residual delay (s) applied at playback: >0 delays dub, <0 trims dub


def _me_filter(channels: int, front_pair: bool = False) -> tuple[list[str], int]:
    """ffmpeg audio filter + output channel count to isolate M&E (Music & Effects) from dialogue."""
    if front_pair and channels >= 5:
        return ["-af", "pan=stereo|c0=c0|c1=c1", "-ac", "2"], 2
    if channels >= 5:
        # In 5.1/7.1 layouts c0=FL, c1=FR (dialogue is predominantly in c2=FC).
        return ["-af", "pan=mono|c0=0.5*c0+0.5*c1", "-ac", "1"], 1
    if channels == 2:
        # Keep stereo so we can adaptively pick L-R (side) vs L+R (mono) per signal.
        return ["-ac", "2"], 2
    return ["-ac", "1"], 1


async def _stream_envelope(ffmpeg: str, path: str, stream_idx: int, channels: int,
                           is_video: bool, fd: int | None = None,
                           on_seconds: Callable[[float], None] | None = None, front_pair: bool = False) -> tuple[np.ndarray, bool]:
    """Stream 8 kHz s16le PCM from ffmpeg and compute a 100 Hz M&E energy+onset feature vector.
    `on_seconds` hears how many seconds of sound are done; when it raises, the work stops.
    Returns (envelope, used_side_channel)."""
    af, out_ch = _me_filter(channels, front_pair)
    inp = source(path, fd) if is_video else audio_source(path, fd)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", *inp,
           "-t", str(MAX_DURATION_S), "-map", f"0:{stream_idx}", "-vn", "-sn", "-dn",
           *af, "-ar", str(SR), "-f", "s16le", "pipe:1"]
    p = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, pass_fds=(fd,) if fd is not None else (),
    )
    err = bytearray()

    async def drain_err():
        assert p.stderr is not None
        while chunk := await p.stderr.read(4096):
            err.extend(chunk)
            del err[:-2000]

    side_task = asyncio.create_task(drain_err())
    frame_bytes = HOP * out_ch * 2
    chunk_bytes = frame_bytes * 500                     # 5 seconds per read
    env_mono: list[np.ndarray] = []
    env_side: list[np.ndarray] = []
    rms_mono_sq = 0.0
    rms_side_sq = 0.0
    n_samples = 0
    frames = 0
    leftover = b""
    try:
        assert p.stdout is not None
        async with asyncio.timeout(ENVELOPE_MAX_S):
            while True:
                async with asyncio.timeout(STALL_S):
                    data = await p.stdout.read(chunk_bytes)
                if not data:
                    break
                buf = leftover + data
                usable = (len(buf) // frame_bytes) * frame_bytes
                leftover = buf[usable:]
                if not usable:
                    continue
                pcm = np.frombuffer(buf[:usable], dtype="<i2").astype(np.float32) / 32768.0
                if out_ch == 2:
                    L, R = pcm[0::2], pcm[1::2]
                    m = 0.5 * (L + R)
                    s = 0.5 * (L - R)
                    rms_mono_sq += float(np.dot(m, m))
                    rms_side_sq += float(np.dot(s, s))
                    n_samples += len(m)
                    mf = m.reshape(-1, HOP)
                    sf = s.reshape(-1, HOP)
                    env_mono.append(np.sqrt(np.mean(mf * mf, axis=1)))
                    env_side.append(np.sqrt(np.mean(sf * sf, axis=1)))
                else:
                    mf = pcm.reshape(-1, HOP)
                    env_mono.append(np.sqrt(np.mean(mf * mf, axis=1)))
                frames += len(mf)
                if on_seconds:
                    on_seconds(frames / ENV_HZ)
            await p.wait()
            await side_task
    except TimeoutError as e:
        raise SyncSlow("Audio analysis timed out.") from e
    finally:
        if p.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                p.kill()
            await p.wait()
        side_task.cancel()
    if p.returncode:
        msg = err.decode(errors="replace").strip().splitlines()[-1][:200] if err.strip() else f"exit {p.returncode}"
        raise SyncError(f"Could not decode audio for syncing: {msg}")
    if not env_mono:
        raise SyncError("Audio stream is empty.")
    use_side = out_ch == 2 and n_samples > 0 and rms_mono_sq > 0 and math.sqrt(rms_side_sq / rms_mono_sq) > 0.08
    raw = np.concatenate(env_side if use_side else env_mono)
    log_e = np.log1p(raw * 25.0)
    flux = np.maximum(0.0, np.diff(log_e, prepend=log_e[0]))
    feat = (log_e + 2.0 * flux).astype(np.float32)
    return feat, use_side


async def _read_pcm_snippet(ffmpeg: str, path: str, stream_idx: int, channels: int,
                            start: float, length: float, use_side: bool,
                            is_video: bool, fd: int | None = None, base_start: float = 0.0) -> np.ndarray:
    """Read a short 8 kHz mono float32 PCM snippet (M&E-isolated) for GCC-PHAT refinement."""
    if channels >= 5 and not use_side:
        af = ["-af", "pan=mono|c0=0.5*c0+0.5*c1", "-ac", "1"]
    elif channels >= 2 and use_side:
        af = ["-af", "pan=mono|c0=0.5*c0-0.5*c1", "-ac", "1"]
    else:
        af = ["-ac", "1"]
    inp = source(path, fd) if is_video else audio_source(path, fd)
    seek_at = max(0.0, start + base_start)
    pre = ["-ss", f"{seek_at:.3f}"] if seek_at > 0 else []
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", *pre, *inp,
           "-t", f"{length:.3f}", "-map", f"0:{stream_idx}", "-vn", "-sn", "-dn",
           *af, "-ar", str(SR), "-f", "s16le", "pipe:1"]
    raw = await run(*cmd, timeout=45, limit=8 * 1024 * 1024, fd=fd)
    if len(raw) < 2 * SR:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw[: (len(raw) // 2) * 2], dtype="<i2").astype(np.float32) / 32768.0


def _norm(x: np.ndarray) -> np.ndarray:
    x = x - float(np.mean(x))
    std = float(np.std(x))
    return x / std if std > 1e-6 else np.zeros_like(x)


def _xcorr_peak(ref: np.ndarray, dub: np.ndarray, max_lag: int, min_lag: int | None = None) -> tuple[float, float]:
    """Normalized FFT cross-correlation of `ref` and `dub`.
    Returns (lag_samples, z_score) where positive lag means event at i in ref occurs at i + lag in dub."""
    n = len(ref) + len(dub) - 1
    nfft = 1 << (n - 1).bit_length()
    r = _norm(ref)
    d = _norm(dub)
    if not np.any(r) or not np.any(d):
        return 0.0, 0.0
    cc = np.fft.irfft(np.conj(np.fft.rfft(r, nfft)) * np.fft.rfft(d, nfft), nfft)
    lo = -min(max_lag, len(ref) - 1) if min_lag is None else max(-(len(ref) - 1), min_lag)
    hi = min(max_lag, len(dub) - 1)
    if hi <= lo:
        return 0.0, 0.0
    lags = np.arange(lo, hi + 1, dtype=np.int64)
    vals = cc[lags % nfft]
    idx = int(np.argmax(vals))
    peak = float(vals[idx])
    mask = np.ones(len(vals), dtype=bool)
    mask[max(0, idx - 5) : min(len(vals), idx + 6)] = False
    bg = vals[mask]
    med = float(np.median(bg)) if len(bg) else 0.0
    mad = float(np.median(np.abs(bg - med))) * 1.4826 if len(bg) else 1.0
    z = (peak - med) / max(mad, 1e-6)
    lag = float(lags[idx])
    if 0 < idx < len(vals) - 1:
        y0, y1, y2 = float(vals[idx - 1]), float(vals[idx]), float(vals[idx + 1])
        denom = (y0 - 2.0 * y1 + y2)
        if abs(denom) > 1e-9:
            lag += 0.5 * (y0 - y2) / denom
    return lag, z


def gcc_phat(ref: np.ndarray, dub: np.ndarray, max_lag: int) -> tuple[float, float]:
    """GCC-PHAT (phase-whitened cross-correlation) for sub-5ms audio alignment.
    Returns (lag_samples, z_score) where event at i in ref occurs at i + lag in dub."""
    n = len(ref) + len(dub) - 1
    nfft = 1 << (n - 1).bit_length()
    r = ref - float(np.mean(ref))
    d = dub - float(np.mean(dub))
    if float(np.std(r)) < 1e-5 or float(np.std(d)) < 1e-5:
        return 0.0, 0.0
    R = np.conj(np.fft.rfft(r, nfft)) * np.fft.rfft(d, nfft)
    mag = np.abs(R)
    floor = float(np.percentile(mag, 25)) + 1e-8
    R /= (mag + floor * 0.1)
    cc = np.fft.irfft(R, nfft)
    max_lag = min(max_lag, len(ref) - 1, len(dub) - 1)
    if max_lag < 1:
        return 0.0, 0.0
    vals = np.concatenate([cc[nfft - max_lag :], cc[: max_lag + 1]])
    idx = int(np.argmax(vals))
    peak = float(vals[idx])
    mask = np.ones(len(vals), dtype=bool)
    mask[max(0, idx - 8) : min(len(vals), idx + 9)] = False
    bg = vals[mask]
    med = float(np.median(bg)) if len(bg) else 0.0
    mad = float(np.median(np.abs(bg - med))) * 1.4826 if len(bg) else 1.0
    z = (peak - med) / max(mad, 1e-6)
    lag = float(idx - max_lag)
    if 0 < idx < len(vals) - 1:
        y0, y1, y2 = float(vals[idx - 1]), float(vals[idx]), float(vals[idx + 1])
        denom = (y0 - 2.0 * y1 + y2)
        if abs(denom) > 1e-9:
            lag += 0.5 * (y0 - y2) / denom
    return lag, z


def _resample_env(env: np.ndarray, ratio: float) -> np.ndarray:
    """Resample dub envelope so that index k corresponds to time k * ratio in the dub."""
    if abs(ratio - 1.0) < 1e-9:
        return env
    n_out = max(1, int(len(env) / ratio))
    xs = np.arange(n_out, dtype=np.float64) * ratio
    xs = np.clip(xs, 0.0, len(env) - 1.0)
    return np.interp(xs, np.arange(len(env), dtype=np.float64), env).astype(np.float32)


def _ransac_line(ts: np.ndarray, ys: np.ndarray, ws: np.ndarray, tol: float = 0.08) -> tuple[float, float, np.ndarray]:
    """Weighted RANSAC fit y = a + b * t. Returns (a, b, inlier_mask)."""
    n = len(ts)
    if n == 0:
        return 0.0, 0.0, np.zeros(0, dtype=bool)
    if n == 1:
        return float(ys[0]), 0.0, np.ones(1, dtype=bool)
    best_score = -1.0
    best_mask = np.zeros(n, dtype=bool)
    for i in range(n):
        a = float(ys[i])
        mask = np.abs(ys - a) <= tol
        sc = float(np.sum(ws[mask])) + 1e-3
        if sc > best_score:
            best_score, best_mask = sc, mask
    for i in range(n):
        for j in range(i + 1, n):
            dt = float(ts[j] - ts[i])
            if abs(dt) < 5.0:
                continue
            b = float(ys[j] - ys[i]) / dt
            if abs(b) > 0.08:
                continue
            a = float(ys[i]) - b * float(ts[i])
            mask = np.abs(ys - (a + b * ts)) <= tol
            sc = float(np.sum(ws[mask]))
            if sc > best_score:
                best_score, best_mask = sc, mask
    ti, yi, wi = ts[best_mask], ys[best_mask], ws[best_mask]
    if len(ti) >= 2 and float(np.ptp(ti)) >= 5.0:
        W = wi / np.sum(wi)
        mt, my = float(np.sum(W * ti)), float(np.sum(W * yi))
        vt = float(np.sum(W * (ti - mt) ** 2))
        b = float(np.sum(W * (ti - mt) * (yi - my))) / vt if vt > 1e-9 else 0.0
        a = my - b * mt
    else:
        a, b = float(np.median(yi)), 0.0
    return a, b, best_mask


def _refine_cut_boundary(ref_env: np.ndarray, dub_scaled: np.ndarray, best_r: float,
                         t_lo: float, t_hi: float, off_left: float, off_right: float) -> float:
    """Narrow down the exact cut timestamp between t_lo and t_hi using 4-second windows."""
    win_n = int(4.0 * ENV_HZ)
    if t_hi - t_lo <= 2.0 or win_n >= len(ref_env):
        return 0.5 * (t_lo + t_hi)
    lag_l = round((off_left / best_r) * ENV_HZ)
    lag_r = round((off_right / best_r) * ENV_HZ)
    step_s = max(0.5, (t_hi - t_lo) / 30.0)
    t = t_lo
    best_split = 0.5 * (t_lo + t_hi)
    votes: list[tuple[float, int]] = []
    while t <= t_hi:
        rs = max(0, min(len(ref_env) - win_n, round((t - 2.0) * ENV_HZ)))
        rw = _norm(ref_env[rs : rs + win_n])
        if np.any(rw):
            dl, dr = rs + lag_l, rs + lag_r
            sl = float(np.dot(rw, _norm(dub_scaled[dl : dl + win_n]))) if 0 <= dl and dl + win_n <= len(dub_scaled) else -1e9
            sr_val = float(np.dot(rw, _norm(dub_scaled[dr : dr + win_n]))) if 0 <= dr and dr + win_n <= len(dub_scaled) else -1e9
            votes.append((t, 0 if sl >= sr_val else 1))
        t += step_s
    if len(votes) >= 2:
        # Find split point maximizing left==0 and right==1 agreement
        best_acc = -1
        for i in range(len(votes) + 1):
            acc = sum(1 for _, v in votes[:i] if v == 0) + sum(1 for _, v in votes[i:] if v == 1)
            if acc > best_acc:
                best_acc = acc
                if i == 0:
                    best_split = votes[0][0]
                elif i == len(votes):
                    best_split = votes[-1][0]
                else:
                    best_split = 0.5 * (votes[i - 1][0] + votes[i][0])
    return best_split


def _detect_cuts(ts: np.ndarray, ys: np.ndarray, ws: np.ndarray, duration: float,
                 ratio: float, ref_env: np.ndarray, dub_scaled: np.ndarray) -> list[Segment]:
    """Detect whether high-confidence window offsets split into piecewise segments (mid-movie cuts)."""
    if len(ts) < 4:
        med = float(np.median(ys)) if len(ys) else 0.0
        return [Segment(0.0, duration, med, ratio)]
    order = np.argsort(ts)
    ts, ys, ws = ts[order], ys[order], ws[order]
    groups: list[list[int]] = [[0]]
    for k in range(1, len(ts)):
        cur_med = float(np.median([ys[i] for i in groups[-1]]))
        if abs(float(ys[k]) - cur_med) > CUT_JUMP_S:
            groups.append([k])
        else:
            groups[-1].append(k)
    solid = [g for g in groups if len(g) >= 2]
    if len(solid) < 2:
        med = float(np.median(ys))
        return [Segment(0.0, duration, med, ratio)]
    merged: list[list[int]] = [solid[0]]
    for g in solid[1:]:
        if abs(float(np.median(ys[g])) - float(np.median(ys[merged[-1]]))) <= CUT_JUMP_S:
            merged[-1].extend(g)
        else:
            merged.append(g)
    if len(merged) < 2:
        return [Segment(0.0, duration, float(np.median(ys[merged[0]])), ratio)]
    segs: list[Segment] = []
    splits: list[float] = [0.0]
    for idx in range(len(merged) - 1):
        g_l, g_r = merged[idx], merged[idx + 1]
        off_l, off_r = float(np.median(ys[g_l])), float(np.median(ys[g_r]))
        t_lo, t_hi = float(ts[g_l[-1]]), float(ts[g_r[0]])
        splits.append(_refine_cut_boundary(ref_env, dub_scaled, ratio, t_lo, t_hi, off_l, off_r))
    splits.append(duration)
    for idx, g in enumerate(merged):
        segs.append(Segment(splits[idx], splits[idx + 1], float(np.median(ys[g])), ratio))
    return segs


def _drift_needs_reencode(ratio: float, duration: float) -> bool:
    return abs(ratio - 1.0) * max(duration, 1.0) >= MAX_COPY_DRIFT_S


def analyze_envelopes(ref_env: np.ndarray, dub_env: np.ndarray, ref_dur: float) -> tuple[float, float, float, list[tuple[float, float, float]], list[Segment]]:
    """Coarse global + symmetric windowed alignment purely on 100 Hz envelopes.
    Returns (offset, ratio, coarse_conf, good_windows[(t_ref, t_dub_minus_t_ref_ratio, z)], segments)."""
    if len(ref_env) < int(3 * ENV_HZ) or len(dub_env) < int(3 * ENV_HZ):
        raise SyncError("Audio is too short to sync.")
    dur = len(ref_env) / ENV_HZ
    dub_dur = len(dub_env) / ENV_HZ
    max_lag = min(int(900 * ENV_HZ), max(len(ref_env), len(dub_env)) // 2)
    best_r, best_off, best_z = 1.0, 0.0, -1.0
    for r in RATIOS:
        scaled = _resample_env(dub_env, r)
        lag, z = _xcorr_peak(ref_env, scaled, min(max_lag, len(scaled) - 1, len(ref_env) - 1))
        score = z + (0.8 if r == 1.0 else 0.0)
        if score > best_z:
            best_z, best_r, best_off = score, r, (lag / ENV_HZ) * r
    if best_z < 6.0:
        raise SyncError("Could not find a reliable alignment between the dub and the video.")

    # Duration plausibility: aligned dub must cover at least 75% of the reference video
    aligned_dub_dur = dub_dur / best_r
    min_ratio = 0.75 if dur >= 60.0 else 0.65
    if aligned_dub_dur < dur * min_ratio:
        raise SyncError(f"Dub audio is too short ({dub_dur:.0f}s vs {dur:.0f}s video).")

    # Symmetric windowed local correlation across the full duration
    win_s = min(45.0, max(6.0, dur / 12.0))
    n_win = max(3, min(24, int(dur / max(win_s * 0.85, 1.0))))
    win_n = int(win_s * ENV_HZ)
    search_s = min(25.0, max(6.0, win_s * 0.75))
    search_n = int(search_s * ENV_HZ)
    dub_scaled = _resample_env(dub_env, best_r)
    pred_lag_frames = (best_off / best_r) * ENV_HZ

    pts: list[tuple[float, float, float]] = []
    non_silent = 0
    step = (len(ref_env) - win_n) / max(1, n_win - 1) if len(ref_env) > win_n else 0.0
    for k in range(n_win):
        rs = int(k * step)
        re = min(len(ref_env), rs + win_n)
        rw = ref_env[rs:re]
        if float(np.std(rw)) < 0.05:
            continue
        non_silent += 1
        ds_center = round(rs + pred_lag_frames)
        ds = max(0, ds_center - search_n)
        de = min(len(dub_scaled), ds_center + (re - rs) + search_n)
        if de - ds < len(rw):
            continue
        # Search symmetrically across all valid positions of rw inside dub_scaled[ds:de]
        lag_local, z = _xcorr_peak(rw, dub_scaled[ds:de], de - ds - len(rw), min_lag=0)
        if z >= 5.5:
            t_ref = (rs + (re - rs) * 0.5) / ENV_HZ
            dub_t_minus_scaled = ((ds + lag_local) - rs) / ENV_HZ * best_r
            pts.append((t_ref, dub_t_minus_scaled, z))

    if len(pts) < 2:
        raise SyncError("Not enough matching audio windows across the video to sync reliably.")

    ts = np.array([p[0] for p in pts], dtype=np.float64)
    y_total = np.array([p[1] + p[0] * (best_r - 1.0) for p in pts], dtype=np.float64)
    ws = np.array([p[2] for p in pts], dtype=np.float64)

    a, b, inliers = _ransac_line(ts, y_total, ws, tol=0.10)
    final_ratio = 1.0 + b
    if not _drift_needs_reencode(final_ratio, dur):
        final_ratio = 1.0
        a = float(np.median(y_total[inliers])) if np.any(inliers) else a

    inlier_frac = float(np.mean(inliers))
    if inlier_frac < 0.85 and len(pts) >= 4:
        y_detrend = y_total - ts * (final_ratio - 1.0)
        segs = _detect_cuts(ts, y_detrend, ws, ref_dur or dur, final_ratio, ref_env, dub_scaled)
    else:
        segs = [Segment(0.0, ref_dur or dur, a, final_ratio)]

    # Strict temporal coverage: require matches across the timeline (prevents shared-intro / truncated dubs)
    active_ts = ts if len(segs) > 1 else ts[inliers]
    active_ws = ws if len(segs) > 1 else ws[inliers]
    if len(active_ts) < 2:
        raise SyncError("Matching audio windows did not agree on a consistent sync.")
    span = float(np.ptp(active_ts)) / max(dur, 1.0)
    coverage = len(active_ts) / max(1, non_silent)
    if dur >= 60.0:
        has_start = bool(np.any(active_ts < dur * 0.40))
        has_end = bool(np.any(active_ts > dur * 0.65))
        if not (has_start and has_end) or span < 0.50 or coverage < 0.45:
            raise SyncError("Dub does not match consistently across the full video (truncated or wrong episode).")
    else:
        if span < 0.35 or coverage < 0.45:
            raise SyncError("Dub does not match consistently across the video.")

    med_z = float(np.median(active_ws))
    conf = min(1.0, (0.40 * min(1.0, med_z / 12.0) + 0.35 * min(1.0, coverage / 0.75) + 0.25 * min(1.0, span / 0.70)))
    return a, final_ratio, conf, pts, segs


async def _sample_shift(ffmpeg, video, dub, ref_audio, dub_audio, duration, video_fd, dub_fd, on_progress=None):
    """Only accept a strong constant match across the timeline. Ambiguity gets full analysis."""
    use_side = ref_audio["channels"] == dub_audio["channels"] == 2
    shifts = []
    for fraction in (0.5, 0.06, 0.94, 0.25, 0.75, 0.375, 0.625):
        if on_progress:
            on_progress(0)
        start = duration * fraction - 5
        samples = []
        for path, audio, is_video, fd in ((video, ref_audio, True, video_fd), (dub, dub_audio, False, dub_fd)):
            try:
                pcm = await _read_pcm_snippet(ffmpeg, path, audio["index"], audio["channels"],
                                              start, 10, use_side, is_video, fd=fd)
            except (ProbeError, OSError):
                return None
            if len(pcm) < 9.9 * SR:
                return None
            samples.append(pcm)
        lag, score = await asyncio.to_thread(gcc_phat, *samples, SR * 2)
        if not math.isfinite(score) or score < 15 or not math.isfinite(lag):
            return None
        shifts.append(lag / SR)
        if max(shifts) - min(shifts) > 0.008:
            return None
    offset = round(float(np.median(shifts)), 4)
    return SyncPlan(offset, 1., 0.95, "copy", [Segment(0, duration, offset)], len(shifts),
                    round(float(np.std(shifts)) * 1000, 2), -offset if offset < -0.005 else 0.)


async def plan_sync(ffmpeg: str, ffprobe: str, video_path: str, video_info: dict, dub_path: str,
                    video_fd: int | None = None, dub_fd: int | None = None,
                    on_progress: Callable[[float], None] | None = None, *,
                    cache_key=None, queue: SyncQueue | None = None) -> SyncPlan:
    """Compute a high-precision SyncPlan aligning `dub_path` to `video_path`. `on_progress` gets 0 to 95 percent:
    nearly all the time goes into reading the video (to 85), the last steps are short."""
    if not video_info.get("audio"):
        raise SyncError("The video file has no audio track to sync against.")
    ref_audio = next((a for a in video_info["audio"] if a.get("default")), video_info["audio"][0])
    dub_info = await probe_audio(ffprobe, dub_path, fd=dub_fd)
    dub_audio = dub_info["audio"][0]
    ref_dur = float(video_info.get("duration") or 0.0)
    ref_base = float(ref_audio.get("start") or video_info.get("start") or 0.0)
    dub_base = float(dub_audio.get("start") or dub_info.get("start") or 0.0)

    def report(base: float, share: float, total: float) -> Callable[[float], None] | None:
        if not on_progress or total <= 0:
            return None
        return lambda done: on_progress(base + share * min(1.0, done / total))

    mixed = min(ref_audio["channels"], dub_audio["channels"]) == 2 and max(ref_audio["channels"], dub_audio["channels"]) >= 5
    key = (cache_key, mixed, video_path, ref_audio["index"], ref_audio["channels"], ref_dur)
    cache = queue.cache if queue is not None and cache_key is not None else None
    if cache is not None and key in cache:
        cache.move_to_end(key)
        ref_env, ref_side = cache[key]
    else:
        indexed = {"matroska", "webm", "mov", "mp4", "flac", "wav"}
        if (all(indexed.intersection(i.get("container", "").split(",")) for i in (video_info, dub_info))
                and 300 <= ref_dur <= MAX_DURATION_S and abs(ref_dur - dub_info["duration"]) <= 2
                and abs(ref_base) < 0.005 and abs(dub_base) < 0.005):
            quick = await _sample_shift(ffmpeg, video_path, dub_path, ref_audio, dub_audio, ref_dur, video_fd, dub_fd, on_progress)
            if quick:
                if on_progress:
                    on_progress(95)
                return quick
        ref_env, ref_side = await _stream_envelope(ffmpeg, video_path, ref_audio["index"], ref_audio["channels"], True, fd=video_fd,
                                                   on_seconds=report(0, 85, ref_dur), front_pair=mixed)
        if cache is not None:
            queue.remember(key, (ref_env, ref_side))
    dub_env, dub_side = await _stream_envelope(ffmpeg, dub_path, dub_audio["index"], dub_audio["channels"], False, fd=dub_fd,
                                               on_seconds=report(85, 10, float(dub_info["duration"] or 0)), front_pair=mixed)
    def analyze():
        if mixed and ref_dur >= 60:
            # Different downmixes have different sustained levels. Match short transients
            # against a one-second local baseline, preserving the full coverage requirements.
            kernel = np.ones(101, dtype=np.float32) / 101
            def highpass(x):
                return x - np.convolve(x, kernel, mode="same") if len(x) >= len(kernel) else x
            try:
                return analyze_envelopes(highpass(ref_env), highpass(dub_env), ref_dur)
            except SyncError:
                pass
        return analyze_envelopes(ref_env, dub_env, ref_dur)

    _offset, _ratio, coarse_conf, pts, segs = await asyncio.to_thread(analyze)
    if coarse_conf < MIN_CONFIDENCE:
        raise SyncError(f"Auto-sync confidence too low ({coarse_conf:.2f}); this dub may not match the video.")

    # Stage 3: GCC-PHAT millisecond refinement on up to 6 spread-out anchors per segment
    refined_segs: list[Segment] = []
    all_residuals: list[float] = []
    fine_hits = 0
    for seg in segs:
        seg_pts = [p for p in pts if seg.ref_start <= p[0] <= seg.ref_end]
        if not seg_pts:
            seg_pts = [(0.5 * (seg.ref_start + seg.ref_end), seg.offset, 5.0)]
        seg_pts.sort(key=lambda p: p[0])
        picks = [seg_pts[round(i * (len(seg_pts) - 1) / 5)] for i in range(6)] if len(seg_pts) > 6 else seg_pts
        fine_offsets: list[tuple[float, float, float]] = []
        snip_len = min(12.0, max(4.0, (seg.ref_end - seg.ref_start) * 0.4))
        for t_ref, _y, _z in picks:
            r_start = max(0.0, t_ref - snip_len * 0.5)
            d_center = r_start * seg.ratio + seg.offset
            margin = 1.5
            d_start = max(0.0, d_center - margin)
            d_len = snip_len * seg.ratio + 2 * margin
            try:
                r_pcm = await _read_pcm_snippet(ffmpeg, video_path, ref_audio["index"], ref_audio["channels"],
                                                r_start, snip_len, ref_side, True, fd=video_fd, base_start=ref_base)
                d_pcm = await _read_pcm_snippet(ffmpeg, dub_path, dub_audio["index"], dub_audio["channels"],
                                                d_start, d_len, dub_side, False, fd=dub_fd, base_start=dub_base)
            except (ProbeError, OSError):
                continue
            if len(r_pcm) < SR * 2 or len(d_pcm) < SR * 2:
                continue
            if _drift_needs_reencode(seg.ratio, ref_dur):
                n_out = max(1, int(len(d_pcm) / seg.ratio))
                xs = np.clip(np.arange(n_out, dtype=np.float64) * seg.ratio, 0.0, len(d_pcm) - 1.0)
                d_pcm = np.interp(xs, np.arange(len(d_pcm), dtype=np.float64), d_pcm).astype(np.float32)
            lag_samp, z = await asyncio.to_thread(gcc_phat, r_pcm, d_pcm, int((margin + 0.5) * SR))
            if z >= 5.5:
                fine_off = d_start + (lag_samp / SR) * seg.ratio - r_start * seg.ratio
                fine_offsets.append((r_start + snip_len * 0.5, fine_off, z))
                fine_hits += 1
        if fine_offsets:
            vals = np.array([f[1] for f in fine_offsets], dtype=np.float64)
            med = float(np.median(vals))
            if len(segs) == 1 and len(fine_offsets) >= 3:
                ft = np.array([f[0] for f in fine_offsets], dtype=np.float64)
                fy = np.array([f[1] + f[0] * (seg.ratio - 1.0) for f in fine_offsets], dtype=np.float64)
                fw = np.array([f[2] for f in fine_offsets], dtype=np.float64)
                fa, fb, fin = _ransac_line(ft, fy, fw, tol=0.025)
                if np.sum(fin) >= 2:
                    new_ratio = 1.0 + fb
                    if not _drift_needs_reencode(new_ratio, ref_dur):
                        new_ratio = 1.0
                        fa = float(np.median(fy[fin]))
                    seg = Segment(seg.ref_start, seg.ref_end, fa, new_ratio)
                    all_residuals.extend(np.abs(fy[fin] - (fa + (new_ratio - 1.0) * ft[fin])).tolist())
                else:
                    seg = Segment(seg.ref_start, seg.ref_end, med, seg.ratio)
                    all_residuals.extend(np.abs(vals - med).tolist())
            else:
                seg = Segment(seg.ref_start, seg.ref_end, med, seg.ratio)
                all_residuals.extend(np.abs(vals - med).tolist())
        refined_segs.append(seg)

    final_offset = refined_segs[0].offset
    final_ratio = refined_segs[0].ratio
    fine_std_ms = round(float(np.std(all_residuals)) * 1000.0, 2) if all_residuals else 0.0
    conf = min(1.0, coarse_conf + (0.15 if fine_hits >= 2 and fine_std_ms < 25.0 else 0.0))
    if conf < MIN_CONFIDENCE:
        raise SyncError(f"Auto-sync confidence too low ({conf:.2f}); this dub may not match the video.")

    mode = "copy" if len(refined_segs) == 1 and not _drift_needs_reencode(final_ratio, ref_dur) else "reencode"
    # playback_delay: positive delays the dub relative to video t=0; negative trims the dub.
    pb_delay = round(-final_offset, 4) if mode == "copy" and final_offset < -0.005 else 0.0
    return SyncPlan(offset=round(final_offset, 4), ratio=round(final_ratio, 7), confidence=round(conf, 3),
                    mode=mode, segments=refined_segs, anchors=fine_hits, fine_std_ms=fine_std_ms,
                    playback_delay=pb_delay)


def _atempo_chain(ratio: float) -> str:
    """Build an ffmpeg atempo filter chain for any positive ratio."""
    parts = []
    r = ratio
    while r > 2.0:
        parts.append("atempo=2.0")
        r /= 2.0
    while r < 0.5:
        parts.append("atempo=0.5")
        r /= 0.5
    parts.append(f"atempo={r:.8f}")
    return ",".join(parts)


async def render_synced(ffmpeg: str, dub_path: str, dub_info: dict, plan: SyncPlan,
                        out_path: str | Path, lang_code: str = "", title: str = "",
                        dub_fd: int | None = None, ffprobe: str = "") -> float:
    """Render the aligned dub to `out_path` (.mka).
    Option 1: lossless stream-copy for simple shifts; pitch-preserving re-encode only for drift or cuts.
    Returns the exact residual playback_delay (seconds) to apply during playback so stream-copy packet
    boundaries and negative offsets stay frame-accurate."""
    dub_audio = dub_info["audio"][0]
    channels = int(dub_audio.get("channels") or 2)
    layout = str(dub_audio.get("layout") or "")
    meta = []
    if lang_code:
        meta += ["-metadata:s:a:0", f"language={lang_code}"]
    if title:
        meta += ["-metadata:s:a:0", f"title={title}"]
    inp = audio_source(dub_path, dub_fd)

    if plan.mode == "copy":
        off = plan.offset
        pre: list[str] = []
        post: list[str] = []
        if off > 0.005:
            post = ["-ss", f"{off:.4f}", "-avoid_negative_ts", "make_zero"]
        elif off < -0.005:
            pre = ["-itsoffset", f"{-off:.4f}"]
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
               *pre, *inp, *post, "-map", f"0:{dub_audio['index']}", "-vn", "-sn", "-dn",
               "-c:a", "copy", *meta, "-f", "matroska", str(out_path)]
        await run(*cmd, timeout=300, fd=dub_fd)
        if off < -0.005:
            plan.playback_delay = round(-off, 4)
            return plan.playback_delay
        # For positive packet-boundary trim, measure actual retained packet shift if ffprobe is provided
        if off > 0.005 and ffprobe:
            try:
                raw_dur = float(dub_info.get("duration") or 0.0)
                out_info = await probe_audio(ffprobe, str(out_path))
                out_dur = float(out_info.get("duration") or 0.0)
                if raw_dur > 0 and out_dur > 0:
                    actual_trim = raw_dur - out_dur
                    # residual > 0 means ffmpeg trimmed more than requested -> delay playback by residual
                    residual = actual_trim - off
                    if abs(residual) <= 0.12:
                        plan.playback_delay = round(residual, 4)
                        return plan.playback_delay
            except (ProbeError, OSError):
                pass
        plan.playback_delay = 0.0
        return 0.0

    # Re-encode path: drift and/or multi-segment cuts (aligned cleanly to t=0.000)
    bitrate = "448k" if channels >= 5 else "256k" if channels == 2 else "128k"
    layout_opt = ["-channel_layout", layout] if layout and layout != "unknown" else []
    if len(plan.segments) == 1:
        seg = plan.segments[0]
        filters: list[str] = []
        if seg.offset > 0.005:
            filters.append(f"atrim=start={seg.offset:.4f}")
            filters.append("asetpts=PTS-STARTPTS")
        if _drift_needs_reencode(seg.ratio, seg.ref_end - seg.ref_start):
            filters.append(_atempo_chain(seg.ratio))
        if seg.offset < -0.005:
            delay_ms = round((-seg.offset / seg.ratio) * 1000)
            filters.append(f"adelay={delay_ms}:all=1")
        af = ["-af", ",".join(filters)] if filters else []
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
               *inp, "-map", f"0:{dub_audio['index']}", "-vn", "-sn", "-dn",
               *af, "-c:a", "aac", "-ac", str(channels), *layout_opt, "-b:a", bitrate,
               *meta, "-f", "matroska", str(out_path)]
        await run(*cmd, timeout=600, fd=dub_fd)
        plan.playback_delay = 0.0
        return 0.0

    # Multi-segment stitching: preserve exact cumulative output duration with short edge fades (no overlap drift)
    chains: list[str] = []
    labels: list[str] = []
    dub_dur = float(dub_info.get("duration") or 0.0)
    for i, seg in enumerate(plan.segments):
        seg_dur = max(0.05, seg.ref_end - seg.ref_start)
        d_start = seg.ref_start * seg.ratio + seg.offset
        d_end = seg.ref_end * seg.ratio + seg.offset
        lbl = f"s{i}"
        ops: list[str] = []
        if d_end <= 0 or (dub_dur > 0 and d_start >= dub_dur):
            # Entire segment missing in dub -> pure silence of exact duration
            chains.append(f"anullsrc=r=48000:cl={layout or ('5.1' if channels >= 6 else 'stereo')},atrim=0:{seg_dur:.4f}[{lbl}]")
            labels.append(f"[{lbl}]")
            continue
        if d_start < 0:
            pad_ms = round((-d_start / seg.ratio) * 1000)
            ops.append(f"atrim=start=0:end={max(0.05, d_end):.4f}")
            ops.append("asetpts=PTS-STARTPTS")
            if _drift_needs_reencode(seg.ratio, seg_dur):
                ops.append(_atempo_chain(seg.ratio))
            ops.append(f"adelay={pad_ms}:all=1")
        else:
            ops.append(f"atrim=start={d_start:.4f}:end={max(d_start + 0.05, d_end):.4f}")
            ops.append("asetpts=PTS-STARTPTS")
            if _drift_needs_reencode(seg.ratio, seg_dur):
                ops.append(_atempo_chain(seg.ratio))
        # Pad/trim to exact target segment duration and apply 10 ms anti-click fades at cut boundaries
        ops.append(f"apad=whole_dur={seg_dur:.4f}")
        ops.append(f"atrim=0:{seg_dur:.4f}")
        ops.append("asetpts=PTS-STARTPTS")
        if i > 0 and seg_dur > 0.04:
            ops.append("afade=t=in:st=0:d=0.01")
        if i < len(plan.segments) - 1 and seg_dur > 0.04:
            ops.append(f"afade=t=out:st={seg_dur - 0.01:.4f}:d=0.01")
        chains.append(f"[0:{dub_audio['index']}]{','.join(ops)}[{lbl}]")
        labels.append(f"[{lbl}]")
    chains.append(f"{''.join(labels)}concat=n={len(labels)}:v=0:a=1[outa]")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
           *inp, "-filter_complex", ";".join(chains), "-map", "[outa]", "-vn", "-sn", "-dn",
           "-c:a", "aac", "-ac", str(channels), *layout_opt, "-b:a", bitrate,
           *meta, "-f", "matroska", str(out_path)]
    await run(*cmd, timeout=600, fd=dub_fd)
    plan.playback_delay = 0.0
    return 0.0
