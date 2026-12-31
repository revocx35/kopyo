"""Tests for kopyo.dubsync: constant shift (lossless copy), PAL/NTSC drift, mid-movie cuts, and unrelated rejection."""

from __future__ import annotations

import asyncio
import math
import subprocess
from pathlib import Path

import numpy as np
import pytest

from kopyo import dubsync
from kopyo.probe import probe, probe_audio


def _write_wav(path: Path, stereo: np.ndarray, sr: int = 16000) -> None:
    """Write float32 stereo array (-1..1) to a WAV file via ffmpeg."""
    pcm = np.clip(stereo, -1.0, 1.0)
    raw = (pcm * 32767.0).astype("<i2").tobytes()
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "s16le", "-ar", str(sr), "-ac", "2", "-i", "pipe:0", str(path)],
        input=raw, check=True,
    )


def _make_me_and_voice(dur: float, sr: int = 16000, seed: int = 42, voice_seed: int = 100) -> np.ndarray:
    """Synthesize a realistic stereo soundtrack: shared stereo Music & Effects (M&E) bed + distinct center-panned dialogue."""
    rng_me = np.random.default_rng(seed)
    rng_v = np.random.default_rng(voice_seed)
    n = int(dur * sr)
    left = np.zeros(n, dtype=np.float32)
    right = np.zeros(n, dtype=np.float32)

    # Rich stereo M&E: irregular music hits, explosions, ambient stereo swells (distinct L vs R)
    for _ in range(int(dur * 3)):
        pos = int(rng_me.uniform(0.5, dur - 1.0) * sr)
        length = int(rng_me.uniform(0.08, 0.45) * sr)
        end = min(n, pos + length)
        seg_t = np.arange(end - pos, dtype=np.float32) / sr
        freq = float(rng_me.uniform(120, 1400))
        env = np.exp(-seg_t * rng_me.uniform(4.0, 12.0))
        sig = env * (0.4 * np.sin(2 * math.pi * freq * seg_t) + 0.25 * rng_me.standard_normal(end - pos))
        pan = float(rng_me.uniform(0.0, 1.0))
        left[pos:end] += sig * pan
        right[pos:end] += sig * (1.0 - pan)

    # Center-panned dialogue (different per language / voice_seed)
    for _ in range(int(dur * 1.2)):
        pos = int(rng_v.uniform(0.5, dur - 1.0) * sr)
        length = int(rng_v.uniform(0.2, 0.7) * sr)
        end = min(n, pos + length)
        seg_t = np.arange(end - pos, dtype=np.float32) / sr
        f0 = float(rng_v.uniform(110, 260))
        voice = 0.25 * np.sin(2 * math.pi * f0 * seg_t) * (0.5 + 0.5 * np.sin(2 * math.pi * 6.0 * seg_t))
        left[pos:end] += voice
        right[pos:end] += voice

    stereo = np.stack([left, right], axis=1)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return (stereo / peak * 0.85).astype(np.float32)


def _mux_video(wav: Path, mkv: Path, dur: float) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=black:s=320x180:r=24:d={dur}",
         "-i", str(wav), "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast",
         "-c:a", "aac", "-b:a", "128k", "-shortest", str(mkv)],
        check=True,
    )


def _encode_mka(wav: Path, mka: Path, extra_af: str = "") -> None:
    af = ["-af", extra_af] if extra_af else []
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(wav), *af, "-c:a", "aac", "-b:a", "128k", "-f", "matroska", str(mka)],
        check=True,
    )


def test_sync_positive_offset_uses_lossless_copy(tmp_path: Path):
    sr = 16000
    dur = 30.0
    orig = _make_me_and_voice(dur, sr, seed=42, voice_seed=101)
    dub_base = _make_me_and_voice(dur, sr, seed=42, voice_seed=202)
    # Prepend 2.35s extra intro to the dub -> offset = +2.35s
    pad = np.zeros((int(2.35 * sr), 2), dtype=np.float32)
    dub_shifted = np.concatenate([pad, dub_base], axis=0)

    orig_wav, dub_wav = tmp_path / "orig.wav", tmp_path / "dub.wav"
    video, dub_mka, out_mka = tmp_path / "movie.mkv", tmp_path / "dub.mka", tmp_path / "movie.tr.mka"
    _write_wav(orig_wav, orig, sr)
    _write_wav(dub_wav, dub_shifted, sr)
    _mux_video(orig_wav, video, dur)
    _encode_mka(dub_wav, dub_mka)

    async def run_test():
        vinfo = await probe("ffprobe", str(video))
        dinfo = await probe_audio("ffprobe", str(dub_mka))
        plan = await dubsync.plan_sync("ffmpeg", "ffprobe", str(video), vinfo, str(dub_mka))
        assert plan.mode == "copy"
        assert abs(plan.offset - 2.35) < 0.03, f"expected ~2.35s, got {plan.offset}"
        assert abs(plan.ratio - 1.0) < 0.001
        assert plan.confidence >= 0.5
        await dubsync.render_synced("ffmpeg", str(dub_mka), dinfo, plan, out_mka, lang_code="tr", title="Turkish")
        # Re-checking the rendered file against the video should show ~0.00s offset
        plan2 = await dubsync.plan_sync("ffmpeg", "ffprobe", str(video), vinfo, str(out_mka))
        assert abs(plan2.offset) < 0.04, f"rendered dub still off by {plan2.offset}s"

    asyncio.run(run_test())


def test_sync_negative_offset_uses_lossless_copy(tmp_path: Path):
    sr = 16000
    dur = 30.0
    orig = _make_me_and_voice(dur, sr, seed=77, voice_seed=101)
    dub_base = _make_me_and_voice(dur, sr, seed=77, voice_seed=303)
    # Trim first 1.80s from the dub -> dub is 1.80s early -> offset = -1.80s
    dub_trimmed = dub_base[int(1.80 * sr):]

    orig_wav, dub_wav = tmp_path / "orig.wav", tmp_path / "dub.wav"
    video, dub_mka, out_mka = tmp_path / "movie.mkv", tmp_path / "dub.mka", tmp_path / "movie.tr.mka"
    _write_wav(orig_wav, orig, sr)
    _write_wav(dub_wav, dub_trimmed, sr)
    _mux_video(orig_wav, video, dur)
    _encode_mka(dub_wav, dub_mka)

    async def run_test():
        vinfo = await probe("ffprobe", str(video))
        dinfo = await probe_audio("ffprobe", str(dub_mka))
        plan = await dubsync.plan_sync("ffmpeg", "ffprobe", str(video), vinfo, str(dub_mka))
        assert plan.mode == "copy"
        assert abs(plan.offset - (-1.80)) < 0.03, f"expected ~-1.80s, got {plan.offset}"
        await dubsync.render_synced("ffmpeg", str(dub_mka), dinfo, plan, out_mka, lang_code="tr")
        out_info = await probe_audio("ffprobe", str(out_mka))
        assert out_info["audio"][0]["lang"] == "tr"
        assert abs(out_info["start"] - 1.80) < 0.05

    asyncio.run(run_test())


def test_sync_pal_ntsc_drift_reencodes(tmp_path: Path):
    sr = 16000
    dur = 45.0
    orig = _make_me_and_voice(dur, sr, seed=99, voice_seed=11)
    dub_base = _make_me_and_voice(dur, sr, seed=99, voice_seed=22)

    orig_wav, dub_wav = tmp_path / "orig.wav", tmp_path / "dub.wav"
    video, dub_mka, out_mka = tmp_path / "movie.mkv", tmp_path / "dub.mka", tmp_path / "movie.tr.mka"
    _write_wav(orig_wav, orig, sr)
    _write_wav(dub_wav, dub_base, sr)
    _mux_video(orig_wav, video, dur)
    # Speed up dub to 25/23.976 (PAL dub for an NTSC 23.976 video)
    pal_speed = 25.0 / 23.976
    _encode_mka(dub_wav, dub_mka, extra_af=f"atempo={pal_speed:.6f}")

    async def run_test():
        vinfo = await probe("ffprobe", str(video))
        dinfo = await probe_audio("ffprobe", str(dub_mka))
        plan = await dubsync.plan_sync("ffmpeg", "ffprobe", str(video), vinfo, str(dub_mka))
        assert plan.mode == "reencode"
        expected_ratio = 23.976 / 25.0
        assert abs(plan.ratio - expected_ratio) < 0.002, f"expected ratio ~{expected_ratio:.5f}, got {plan.ratio}"
        await dubsync.render_synced("ffmpeg", str(dub_mka), dinfo, plan, out_mka, lang_code="tr")
        plan2 = await dubsync.plan_sync("ffmpeg", "ffprobe", str(video), vinfo, str(out_mka))
        assert abs(plan2.ratio - 1.0) < 0.002
        assert abs(plan2.offset) < 0.05

    asyncio.run(run_test())


def test_sync_rejects_unrelated_audio(tmp_path: Path):
    sr = 16000
    dur = 25.0
    orig = _make_me_and_voice(dur, sr, seed=1, voice_seed=2)
    other = _make_me_and_voice(dur, sr, seed=999, voice_seed=888)

    orig_wav, dub_wav = tmp_path / "orig.wav", tmp_path / "dub.wav"
    video, dub_mka = tmp_path / "movie.mkv", tmp_path / "other.mka"
    _write_wav(orig_wav, orig, sr)
    _write_wav(dub_wav, other, sr)
    _mux_video(orig_wav, video, dur)
    _encode_mka(dub_wav, dub_mka)

    async def run_test():
        vinfo = await probe("ffprobe", str(video))
        with pytest.raises(dubsync.SyncError):
            await dubsync.plan_sync("ffmpeg", "ffprobe", str(video), vinfo, str(dub_mka))

    asyncio.run(run_test())


def test_sync_rejects_truncated_and_shared_intro_wrong_episode():
    """P0 regression: 60s of matching intro on a 5-minute video must NOT pass coverage checks."""
    sr_env = int(dubsync.ENV_HZ)
    rng = np.random.default_rng(123)
    ref_env = np.abs(rng.standard_normal(300 * sr_env)).astype(np.float32)
    # 1) Truncated: only first 60s
    with pytest.raises(dubsync.SyncError):
        dubsync.analyze_envelopes(ref_env, ref_env[: 60 * sr_env], 300.0)
    # 2) Shared opening theme (60s) followed by 240s of a different episode
    wrong_ep = np.concatenate([ref_env[: 60 * sr_env], np.abs(rng.standard_normal(240 * sr_env)).astype(np.float32)])
    with pytest.raises(dubsync.SyncError):
        dubsync.analyze_envelopes(ref_env, wrong_ep, 300.0)


def test_sync_mid_movie_cut_detected_and_stitched(tmp_path: Path):
    """P0 regression: a 5s mid-movie cut must produce 2 segments and exact cumulative duration."""
    sr = 16000
    dur = 80.0
    orig = _make_me_and_voice(dur, sr, seed=314, voice_seed=1)
    dub_base = _make_me_and_voice(dur, sr, seed=314, voice_seed=2)
    # Remove 5.0 seconds from the middle of the dub (at t=40s)
    cut_a, cut_b = int(40.0 * sr), int(45.0 * sr)
    dub_cut = np.concatenate([dub_base[:cut_a], dub_base[cut_b:]], axis=0)

    orig_wav, dub_wav = tmp_path / "orig.wav", tmp_path / "dub_cut.wav"
    video, dub_mka, out_mka = tmp_path / "movie.mkv", tmp_path / "dub_cut.mka", tmp_path / "movie.tr.mka"
    _write_wav(orig_wav, orig, sr)
    _write_wav(dub_wav, dub_cut, sr)
    _mux_video(orig_wav, video, dur)
    _encode_mka(dub_wav, dub_mka)

    async def run_test():
        vinfo = await probe("ffprobe", str(video))
        dinfo = await probe_audio("ffprobe", str(dub_mka))
        plan = await dubsync.plan_sync("ffmpeg", "ffprobe", str(video), vinfo, str(dub_mka))
        assert plan.mode == "reencode"
        assert len(plan.segments) == 2
        await dubsync.render_synced("ffmpeg", str(dub_mka), dinfo, plan, out_mka, lang_code="tr")
        out_info = await probe_audio("ffprobe", str(out_mka))
        # Exact cumulative duration preserved (no 20ms crossfade loss)
        assert abs(out_info["duration"] - dur) < 0.25

    asyncio.run(run_test())


def test_negative_offset_and_seek_stay_aligned_in_hls(tmp_path: Path):
    """P0 regression: negative offset (.mka with playback_delay) and non-zero seek stay aligned in final HLS."""
    from kopyo import transcode

    sr, dur = 16000, 24.0
    orig = _make_me_and_voice(dur, sr, seed=88, voice_seed=1)
    dub_base = _make_me_and_voice(dur, sr, seed=88, voice_seed=2)
    # Trim first 1.80s from dub -> negative offset (-1.80s) -> playback_delay = +1.80s
    dub_trimmed = dub_base[int(1.80 * sr):]
    orig_wav, dub_wav = tmp_path / "orig.wav", tmp_path / "dub.wav"
    video, dub_mka, out_mka = tmp_path / "movie.mkv", tmp_path / "dub.mka", tmp_path / "movie.tr.mka"
    _write_wav(orig_wav, orig, sr)
    _write_wav(dub_wav, dub_trimmed, sr)
    _mux_video(orig_wav, video, dur)
    _encode_mka(dub_wav, dub_mka)

    async def run_test():
        vinfo = await probe("ffprobe", str(video))
        dinfo = await probe_audio("ffprobe", str(dub_mka))
        plan = await dubsync.plan_sync("ffmpeg", "ffprobe", str(video), vinfo, str(dub_mka))
        delay = await dubsync.render_synced("ffmpeg", str(dub_mka), dinfo, plan, out_mka, lang_code="tr", ffprobe="ffprobe")
        assert abs(delay - 1.80) < 0.04

        # Render HLS from t=0 with playback_delay=delay and verify decoded HLS audio aligns with original video!
        hls0 = tmp_path / "hls0"
        hls0.mkdir()
        info_with_dub = vinfo | {"audio": [vinfo["audio"][0], {"index": -1, "lang": "tr", "title": "Turkish", "channels": 2,
                                                                "codec": "aac", "default": False, "source": "adm",
                                                                "external_path": str(out_mka), "audio_delay": delay}]}
        p0 = transcode.plan(info_with_dub, {"h264"}, 0, -1)
        assert p0.mode == "copy" and abs(p0.audio_delay - delay) < 0.01
        cmd0 = transcode.command("ffmpeg", str(video), info_with_dub, p0, 0.0, str(hls0), transcode.Gpu(), video_offset=0.0)
        await dubsync.run(*cmd0, timeout=60)
        # Concatenate init.mp4 + segments into a readable MP4 and check alignment against original video
        mp4_0 = tmp_path / "out0.mp4"
        mp4_0.write_bytes((hls0 / "init.mp4").read_bytes() + b"".join(seg.read_bytes() for seg in sorted(hls0.glob("s*.m4s"))))
        hls_info = await probe("ffprobe", str(mp4_0))
        assert hls_info["start"] < 0.1
        # Sync check between original video and final HLS output should show ~0.00s offset (within 1 AAC frame @ 16 kHz = 64 ms)!
        check_plan = await dubsync.plan_sync("ffmpeg", "ffprobe", str(video), vinfo, str(mp4_0))
        assert abs(check_plan.offset) < 0.08, f"HLS audio drifted by {check_plan.offset}s"

    asyncio.run(run_test())


def test_stalled_and_stopped_analysis(tmp_path: Path, monkeypatch):
    """Silence from ffmpeg counts as too slow, and a cancelled job stops the reading. Neither leaves ffmpeg behind."""
    fake = tmp_path / "ffmpeg"
    fake.write_text("#!/bin/sh\nhead -c 80000 /dev/zero\nexec sleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setattr(dubsync, "STALL_S", 0.3)

    def stop(_seconds: float) -> None:
        raise RuntimeError("cancelled")

    async def run_test():
        with pytest.raises(dubsync.SyncSlow):
            await asyncio.wait_for(dubsync._stream_envelope(str(fake), "x", 1, 6, False), 10)
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(dubsync._stream_envelope(str(fake), "x", 1, 6, False, on_seconds=stop), 10)

    asyncio.run(run_test())


def test_sample_shift_demands_consistency(monkeypatch):
    audio = {"index": 0, "channels": 2}
    noise = np.random.default_rng(1).standard_normal(10 * dubsync.SR).astype(np.float32)
    offsets = {}

    async def snippet(ffmpeg, path, index, channels, start, length, side, video, fd):
        assert not side  # 5.1 and stereo must both use the front mix
        return noise if video else np.roll(noise, offsets.get(start, 1600))

    monkeypatch.setattr(dubsync, "_read_pcm_snippet", snippet)

    def sample():
        return asyncio.run(dubsync._sample_shift("ffmpeg", "video", "dub", audio | {"channels": 6}, audio, 1000, None, None))

    plan = sample()
    assert plan.mode == "copy" and plan.offset == pytest.approx(.2, abs=.001)
    offsets[245] = 2000
    assert sample() is None


def test_sync_queue_limits_playback_and_favors_next_episode():
    async def run():
        queue = dubsync.SyncQueue()
        seen = []
        playing = False

        async def task(i):
            async with queue.slot(i, lambda: playing):
                seen.append(i)

        async with queue.slot(0, lambda: playing):
            await task(1)
            playing = True
            waiting = [asyncio.create_task(task(i)) for i in (4, 2, 3)]
            await asyncio.sleep(.05)
            assert seen == [1]
        await asyncio.wait_for(asyncio.gather(*waiting), 3)
        assert seen == [1, 2, 3, 4]

    asyncio.run(run())


def test_reference_cache_reuses_only_same_version(monkeypatch):
    queue = dubsync.SyncQueue()
    reads = []
    info = {"audio": [{"index": 0, "channels": 2}], "duration": 40}

    async def probe_track(*args, **kwargs):
        return info

    async def extract(ffmpeg, path, *args, **kwargs):
        reads.append(path)
        return np.zeros(1), False  # A failed candidate still leaves the reference available.

    monkeypatch.setattr(dubsync, "probe_audio", probe_track)
    monkeypatch.setattr(dubsync, "_stream_envelope", extract)
    for version in (1, 1, 2):
        with pytest.raises(dubsync.SyncError):
            asyncio.run(dubsync.plan_sync("ffmpeg", "ffprobe", "ref", info, "dub", cache_key=version, queue=queue))
    assert reads == ["ref", "dub", "dub", "ref", "dub"]


def test_sync_queue_rechecks_cancellation_before_admission():
    async def run():
        queue = dubsync.SyncQueue()
        cancelled = False

        def check():
            if cancelled:
                raise RuntimeError("cancelled")

        async def wait():
            async with queue.slot(0, lambda: True, check):
                pytest.fail("A cancelled job was admitted")

        async with queue.slot(1, lambda: True):
            task = asyncio.create_task(wait())
            await asyncio.sleep(0)
            cancelled = True
        with pytest.raises(RuntimeError, match="cancelled"):
            await task
        assert not queue.waiting and queue.running == 0

    asyncio.run(run())
