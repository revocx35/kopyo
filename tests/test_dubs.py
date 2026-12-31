"""End-to-end tests for sidecar dubs: discovery, HLS playback, ADM dub request, MCP import_dub auto-sync, and offline."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
from test_dubsync import _encode_mka, _make_me_and_voice, _mux_video, _write_wav

from kopyo import dubsync, security


def _mcp(c, token: str, method: str, params: dict | None = None):
    r = c.post("/mcp", headers={"Authorization": f"Bearer {token}"},
               json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert r.status_code == 200, r.text
    return r.json()


def test_sidecar_dub_discovery_and_hls_playback(admin, library, media, tmp_path: Path):
    video = Path(media("movies/Fury (2014)/Fury (2014).mkv"))
    dub_path = video.with_name("Fury (2014).tr.mka")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=520:duration=6",
         "-c:a", "aac", "-b:a", "128k", "-metadata:s:a:0", "language=tur", "-f", "matroska", str(dub_path)],
        check=True,
    )
    library.scan()
    m = admin.app.state.ctx.db.one("SELECT id FROM media WHERE gone=0")
    assert m is not None

    # Play default track first -> should list embedded 'en' and sidecar 'tr'
    r = admin.post("/api/play", json={"media_id": m["id"], "position": 0, "caps": ["h264"]})
    assert r.status_code == 200, r.text
    data = r.json()
    audios = data["audios"]
    assert len(audios) == 2
    tr = next(a for a in audios if a["lang"] == "tr")
    assert tr["index"] < 0 and tr["source"] == "file"

    # Switch to the sidecar Turkish dub -> HLS copy mode (no video re-encode)
    r2 = admin.post(f"/api/play/{data['id']}/seek", json={"position": 0, "audio": tr["index"]})
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["mode"] == "copy"
    assert d2["audio"] == tr["index"]
    m3u8 = admin.get(d2["url"])
    assert m3u8.status_code == 200 and "#EXTM3U" in m3u8.text
    assert admin.delete(f"/api/play/{data['id']}").status_code == 200


def test_adm_dub_request_and_mcp_import_dub_autosync(admin, library, media, monkeypatch, tmp_path: Path):
    # Create a realistic 25s movie with shared M&E + distinct English dialogue
    sr, dur = 16000, 25.0
    orig = _make_me_and_voice(dur, sr, seed=55, voice_seed=10)
    dub_base = _make_me_and_voice(dur, sr, seed=55, voice_seed=20)
    # Dub has 1.65s extra intro
    dub_shifted = np.concatenate([np.zeros((int(1.65 * sr), 2), dtype=np.float32), dub_base], axis=0)
    orig_wav, dub_wav = tmp_path / "orig.wav", tmp_path / "dub.wav"
    src_mkv, dub_mka = tmp_path / "src.mkv", tmp_path / "tr_dub.mka"
    _write_wav(orig_wav, orig, sr)
    _write_wav(dub_wav, dub_shifted, sr)
    _mux_video(orig_wav, src_mkv, dur)
    _encode_mka(dub_wav, dub_mka)

    # Unrelated audio for rejection test
    bad_wav, bad_mka = tmp_path / "bad.wav", tmp_path / "bad.mka"
    _write_wav(bad_wav, _make_me_and_voice(dur, sr, seed=777, voice_seed=888), sr)
    _encode_mka(bad_wav, bad_mka)

    video = Path(media("movies/Fury (2014)/Fury (2014).mkv", src=src_mkv))
    library.scan()
    db = admin.app.state.ctx.db
    m = db.one("SELECT id, title_id FROM media WHERE gone=0")
    t = db.one("SELECT imdb FROM titles WHERE id=?", (m["title_id"],))
    key = t["imdb"] or f"l{m['title_id']}"

    # Without ADM configured, requesting a dub returns a clear 400
    r0 = admin.post(f"/api/titles/{key}/dubs", json={"lang": "tr", "first": m["id"]})
    assert r0.status_code == 400

    # Configure ADM (telerouter stub settings) so dub request can be queued
    cfg = admin.app.state.ctx.store
    cfg.config.adm.telerouter.url = "http://127.0.0.1:47800"
    cfg.config.adm.telerouter.token = "tr_test_token"
    cfg.config.adm.agent.adm_url = "https://127.0.0.1:8460"
    cfg.save()

    r = admin.post(f"/api/titles/{key}/dubs", json={"lang": "tr", "first": m["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["queued"] == 1

    # Simulate the ADM job becoming active with a bearer token
    dj = db.one("SELECT * FROM dub_jobs ORDER BY id DESC LIMIT 1")
    adm = admin.app.state.adm
    tok = security.new_token("adj_")
    adm.db.update(dj["adm_id"], state="starting", token_hash=security.token_hash(tok))

    # Agent calls get_request and sees the dub targets
    gr = _mcp(admin, tok, "tools/call", {"name": "get_request", "arguments": {}})
    req_data = gr["result"]["structuredContent"]
    assert req_data["dub"]["lang"] == "tr"
    assert req_data["dub"]["targets"][0]["media_id"] == m["id"]

    assert "Searching for Turkish dub" in admin.get("/api/adm/activity").json()[0]["text"]
    for stage, expected in [("searching", "Searching for Turkish dub"), ("downloading", "Downloading Turkish dub 47%")]:
        args = {"stage": stage, "message": "private source"}
        if stage == "downloading":
            args["percent"] = 47
        _mcp(admin, tok, "tools/call", {"name": "report_progress", "arguments": args})
        assert admin.get("/api/adm/activity").json()[0]["text"].startswith(f"ADM · {expected} · ")
        assert admin.get(f"/api/media/{m['id']}/dubs").json()["active"][0]["note"] == expected
    # A percentage the agent forgot about is not shown any more
    adm.db.x("UPDATE events SET at=at-600 WHERE request_id=?", (dj["adm_id"],))
    assert "Downloading Turkish dub · " in admin.get("/api/adm/activity").json()[0]["text"]
    assert admin.get(f"/api/media/{m['id']}/dubs").json()["active"][0]["note"] == "Downloading Turkish dub"

    # 1) Upload unrelated audio -> import_dub must reject it with isError=True
    bad_bytes = bad_mka.read_bytes()
    su_bad = _mcp(admin, tok, "tools/call", {"name": "start_upload", "arguments": {"filename": "bad.mka", "size_bytes": len(bad_bytes)}})
    bad_uid = su_bad["result"]["structuredContent"]["upload_id"]
    bad_tok = su_bad["result"]["structuredContent"]["command"].split("Bearer ")[1].split("'")[0]
    assert admin.put(f"/upload/{bad_uid}", headers={"Authorization": f"Bearer {bad_tok}"}, content=bad_bytes).status_code == 200
    imp_bad = _mcp(admin, tok, "tools/call", {"name": "import_dub", "arguments": {"upload_id": bad_uid, "media_id": m["id"]}})
    assert imp_bad["result"]["isError"] is True
    assert "Auto-sync failed" in imp_bad["result"]["content"][0]["text"]

    # 2) Upload shifted real dub -> import_dub auto-syncs (Option 1 copy) and writes Fury (2014).tr.mka
    dub_bytes = dub_mka.read_bytes()
    su = _mcp(admin, tok, "tools/call", {"name": "start_upload", "arguments": {"filename": "tr_dub.mka", "size_bytes": len(dub_bytes)}})
    uid = su["result"]["structuredContent"]["upload_id"]
    up_tok = su["result"]["structuredContent"]["command"].split("Bearer ")[1].split("'")[0]
    assert admin.put(f"/upload/{uid}", headers={"Authorization": f"Bearer {up_tok}"}, content=dub_bytes).status_code == 200
    call = {"name": "import_dub", "arguments": {"upload_id": uid, "media_id": m["id"]}}
    # A slow network share is not the dub's fault: the agent keeps the file and the same upload works later
    with monkeypatch.context() as slow:
        slow.setattr(dubsync, "ENVELOPE_MAX_S", 0.0)
        imp = _mcp(admin, tok, "tools/call", call)
        assert imp["result"]["isError"] is True
        assert "Nothing is wrong with this dub" in imp["result"]["content"][0]["text"]
    # The unrelated candidate already populated the cache. Exercise cold progress again.
    assert adm.mcp.sync_queue.cache
    adm.mcp.sync_queue.cache.clear()
    seen, update = [], adm.db.update
    monkeypatch.setattr(adm.db, "update", lambda rid, **kw: (seen.append(kw.get("progress")), update(rid, **kw)))
    imp = _mcp(admin, tok, "tools/call", call)
    assert imp["result"]["isError"] is False, imp
    steps = [p for p in seen if p is not None]
    assert steps == sorted(steps) and steps[-1] == 95 and any(0 < p < 85 for p in steps)
    res = imp["result"]["structuredContent"]
    assert res["sync"]["mode"] == "copy"
    assert abs(res["sync"]["offset_s"] - 1.65) < 0.04
    expected_sidecar = video.with_name("Fury (2014).tr.mka")
    assert expected_sidecar.is_file()

    # 3) Agent finishes with complete_request (accepts audio import for dub job)
    done = _mcp(admin, tok, "tools/call", {"name": "complete_request", "arguments": {"summary": "Imported Turkish dub"}})
    assert done["result"]["isError"] is False, done

    # 4) /api/media/{id}/dubs now lists the synced Turkish dub with source='adm' and no active jobs
    md = admin.get(f"/api/media/{m['id']}/dubs")
    assert md.status_code == 200
    body = md.json()
    assert body["active"] == []
    assert any(a["lang"] == "tr" and a["source"] == "adm" and a["index"] < 0 for a in body["audios"])


def test_dub_security_member_auth_sanitized_notes_and_import_media_blocked(admin, member, library, media, tmp_path: Path):
    """P0 security regression: handoff.enabled enforced for members, ADM messages sanitized, import_media blocked on dub jobs."""
    media("movies/Fury (2014)/Fury (2014).mkv")
    library.scan()
    db = admin.app.state.ctx.db
    m = db.one("SELECT id, title_id FROM media WHERE gone=0")
    t = db.one("SELECT imdb FROM titles WHERE id=?", (m["title_id"],))
    key = t["imdb"] or f"l{m['title_id']}"

    cfg = admin.app.state.ctx.store
    cfg.config.adm.telerouter.url = "http://127.0.0.1:47800"
    cfg.config.adm.telerouter.token = "tr_test_token"
    cfg.config.adm.agent.adm_url = "https://127.0.0.1:8460"
    cfg.config.handoff.enabled = False
    cfg.save()

    # Member is blocked when handoff.enabled is False, and media extras sets dubs_enabled=False
    assert member.get(f"/api/media/{m['id']}").json()["dubs_enabled"] is False
    assert member.post(f"/api/titles/{key}/dubs", json={"lang": "tr", "first": m["id"]}).status_code == 403

    # Admin can still start a dub job even when handoff.enabled is False
    assert admin.get(f"/api/media/{m['id']}").json()["dubs_enabled"] is True
    assert admin.post(f"/api/titles/{key}/dubs", json={"lang": "tr", "first": m["id"]}).status_code == 200

    assert "Turkish dub" in admin.get("/api/adm/activity").json()[0]["text"]
    assert member.get("/api/adm/activity").json() == []

    # Raw ADM message must NEVER leak to members
    dj = db.one("SELECT * FROM dub_jobs ORDER BY id DESC LIMIT 1")
    adm = admin.app.state.adm
    tok = security.new_token("adj_")
    adm.db.update(dj["adm_id"], state="working", token_hash=security.token_hash(tok),
                  message="SECRET_HOST_NAME /private/path/foo.mkv")
    mem_extras = member.get(f"/api/media/{m['id']}").json()
    assert mem_extras["dubs_active"]
    assert "SECRET_HOST_NAME" not in mem_extras["dubs_active"][0]["note"]
    assert "/private/path" not in mem_extras["dubs_active"][0]["note"]

    # Dub job cannot bypass import_dub via import_media or finish without import_dub
    bypass = _mcp(admin, tok, "tools/call", {"name": "import_media", "arguments": {"upload_id": "u_fake", "path": "Fury (2014)/Fury (2014).tr.mka"}})
    assert bypass["result"]["isError"] is True
    assert "import_dub" in bypass["result"]["content"][0]["text"]
    early_done = _mcp(admin, tok, "tools/call", {"name": "complete_request", "arguments": {"summary": "done"}})
    assert early_done["result"]["isError"] is True

    adm.db.update(dj["adm_id"], state="failed", error="hermes rejected session/set_model. private details")
    toast = admin.get("/api/adm/activity").json()[0]["text"]
    assert "Agent rejected the selected model" in toast and "Turkish dub" in toast and "private" not in toast


def test_show_dubs_available_individually_but_complete_together(admin, library, media, tmp_path):
    wav, video, audio = tmp_path / "test.wav", tmp_path / "test.mkv", tmp_path / "dub.mka"
    _write_wav(wav, _make_me_and_voice(25, 16000, seed=55, voice_seed=10), 16000)
    _mux_video(wav, video, 25)
    _encode_mka(wav, audio)
    for ep in (1, 2):
        media(f"tv/Test Show/Season 1/Test Show S01E0{ep}.mkv", src=video)
    library.scan()
    ctx = admin.app.state.ctx
    cfg = ctx.store.config.adm
    cfg.telerouter.url = "http://127.0.0.1:47800"
    cfg.telerouter.token = "tr_test_token"
    cfg.agent.adm_url = "https://127.0.0.1:8460"
    ctx.store.save()
    title = ctx.db.one("SELECT id, imdb FROM titles WHERE kind='show'")
    key = title["imdb"] or f"l{title['id']}"
    assert admin.post(f"/api/titles/{key}/dubs", json={"lang": "tr", "scope": "show"}).json()["queued"] == 2
    rid = ctx.db.one("SELECT adm_id FROM dub_jobs")["adm_id"]
    db = admin.app.state.adm.db
    token = security.new_token("adj_")
    db.update(rid, state="working", token_hash=security.token_hash(token))

    def call(name, **args):
        return _mcp(admin, token, "tools/call", {"name": name, "arguments": args})["result"]

    first, second = [t["media_id"] for t in call("get_request")["structuredContent"]["dub"]["targets"]]
    progress = call("report_progress", stage="downloading", message="in progress")["structuredContent"]
    assert "each ready episode" in progress["note"]
    assert call("start_upload", filename="manual.mka", size_bytes=123)["isError"]
    worker = security.new_token("adw_")
    call("dub_worker", digest=security.token_hash(worker))

    def via_worker(name, **args):
        return _mcp(admin, worker, "tools/call", {"name": name, "arguments": args})["result"]

    for mid in (second, first):
        upload = via_worker("start_upload", filename=f"{mid}.mka", size_bytes=audio.stat().st_size)["structuredContent"]
        bearer = upload["command"].split("Bearer ")[1].split("'")[0]
        uid = upload["upload_id"]
        assert admin.put(f"/upload/{uid}", headers={"Authorization": f"Bearer {bearer}"}, content=audio.read_bytes()).is_success
        assert not via_worker("import_dub", upload_id=uid, media_id=mid)["isError"]
        tracks = admin.get(f"/api/media/{mid}/dubs").json()["audios"]
        assert any(a["lang"] == "tr" for a in tracks)
        result = call("complete_request", summary="done")
        if mid == second:
            assert result["isError"] and f"media IDs: {first})" in result["content"][0]["text"]
            assert db.request(rid)["state"] == "working"
        else:
            assert not result["isError"]
            assert db.request(rid)["state"] == "done"


def test_worker_automatic_import_and_scoped_access(admin, library, media, tmp_path, monkeypatch):
    import json
    import shlex
    import socket
    import time

    import uvicorn

    from kopyo.adm.jobs import build_prompt
    from kopyo.adm.store import hide

    wav, video = tmp_path / "audio.wav", tmp_path / "video.mkv"
    _write_wav(wav, _make_me_and_voice(25), 16000)
    _mux_video(wav, video, 25)
    for ep in (1, 2, 3):
        media(f"tv/Test Show/Season 1/Test Show S01E0{ep}.mkv", src=video)
    library.scan()
    ctx, adm = admin.app.state.ctx, admin.app.state.adm
    cfg = ctx.store.config.adm
    cfg.telerouter.url = "http://127.0.0.1:47800"
    cfg.telerouter.token = "tr_test_token"
    cfg.agent.adm_url = "https://127.0.0.1:8460"
    ctx.store.save()
    title = ctx.db.one("SELECT id, imdb FROM titles WHERE kind='show'")
    key = title["imdb"] or f"l{title['id']}"
    mid = ctx.db.one("SELECT id FROM media WHERE episode=2")["id"]
    assert admin.post(f"/api/titles/{key}/dubs", json={"lang": "tr", "first": mid}).json()["queued"] == 3
    rid = ctx.db.one("SELECT adm_id FROM dub_jobs")["adm_id"]
    tok, worker = security.new_token("adj_"), security.new_token("adw_")
    assert worker not in hide(worker)
    adm.db.update(rid, state="working", token_hash=security.token_hash(tok))
    rt = adm.db.runtime(rid)
    assert [t["episode"] for t in rt["dub"]["targets"]] == [2, 3, 1]
    assert "dub_worker" in build_prompt(adm.db.request(rid), "TV", "", rt)
    (tmp_path / ".dub-key").write_text(worker)
    item = {"path": "video.mkv", "stream": 1, "ready": "finished"}
    (tmp_path / "downloads.json").write_text(json.dumps({str(mid): item}))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        monkeypatch.setattr(adm.mcp, "_base", lambda job: url)
        server = uvicorn.Server(uvicorn.Config(admin.app, lifespan="off", log_level="error", ws="none"))
        future = admin.portal.start_task_soon(server.serve, [sock])
        try:
            cmd = _mcp(admin, tok, "tools/call", {"name": "dub_worker", "arguments": {
                "digest": security.token_hash(worker)}})["result"]["structuredContent"]["command"]
            assert worker not in cmd
            assert "error" in _mcp(admin, worker, "tools/call", {"name": "fail_request", "arguments": {"reason": "bad"}})
            args = shlex.split(cmd)
            with subprocess.Popen(args[args.index("python3"):args.index("-c")+2], cwd=tmp_path) as proc:
                try:
                    time.sleep(1)
                    assert proc.poll() is None and not adm.db.uploads(rid)
                    (tmp_path / "finished").touch()
                    for _ in range(125):
                        if adm.db.imports(rid) or proc.poll() is not None:
                            break
                        time.sleep(.2)
                    assert adm.db.runtime(rid)["dub"]["imported_targets"] == [mid]
                    assert any(a["lang"] == "tr" for a in admin.get(f"/api/media/{mid}/dubs").json()["audios"])
                finally:
                    proc.terminate()
        finally:
            server.should_exit = True
            future.result(5)
    adm.db.update(rid, state="failed")
    assert admin.post("/mcp", headers={"Authorization": f"Bearer {worker}"}, json={}).status_code == 401


def test_silent_dub_search_retries_only_once_and_leaves_transfers_alone(admin):
    adm = admin.app.state.adm
    db = adm.db
    for runner in ("tr:remote", "ssh1"):
        rid = db.new_request("shows", "Test", "", "", "", "tv", runner=runner)["id"]
        db.set_runtime(rid, {"dub": {"targets": [{"media_id": 1}]}})
        db.update(rid, state="working", stage="searching", token_hash="old", started=10)
        db.event(rid, "progress", "searching")
        assert not adm.jobs._watch_dub(rid)
        db.x("UPDATE events SET at=at-901 WHERE request_id=?", (rid,))
        db.update(rid, stage="downloading")
        upload = db.new_upload(rid, "test.mka", 10, "hash")
        db.x("UPDATE uploads SET updated=updated-901 WHERE request_id=?", (rid,))
        assert not adm.jobs._watch_dub(rid)
        db.x("DELETE FROM uploads WHERE id=?", (upload["id"],))
        assert adm.jobs._watch_dub(rid)
        assert db.request(rid)["state"] == "queued" and not db.request(rid)["token_hash"]
        db.update(rid, state="working", stage="searching")
        assert not adm.jobs._watch_dub(rid)
        db.update(rid, state="failed")


def test_dub_worker_resumes_interrupted_transfer(tmp_path, monkeypatch):
    from kopyo.adm import dubworker

    monkeypatch.chdir(tmp_path)
    (tmp_path / "ready").touch()
    (tmp_path / "audio.mka").write_bytes(b"sample data")
    item = {"path": "audio.mka", "ready": "ready", "stream": 0}
    starts, offsets = [], []

    def extract(args, **kw):
        Path(args[-1]).write_bytes(b"extracted data")

    def call(name, **kw):
        if name == "start_upload":
            starts.append(kw["upload_digest"])
            return {"upload_id": "u_test"}
        if name == "upload_status":
            return {"state": "open", "received_bytes": 4}
        assert name == "import_dub" and kw["background"] and kw["media_id"] == 9
        return {"imported": "track.mka"}

    def upload(uid, token, f):
        assert uid == "u_test" and security.token_hash(token) == starts[0]
        offsets.append(f.tell())
        if len(offsets) == 1:
            f.read()
            return {"state": "open"}
        assert f.read() == b"acted data"
        return {"state": "complete"}

    monkeypatch.setattr(dubworker.subprocess, "run", extract)
    monkeypatch.setattr(dubworker, "repair_clock", lambda path: None)
    assert dubworker.process(9, item, call, upload, tmp_path)
    assert dubworker.process(9, item, call, upload, tmp_path)
    assert offsets == [0, 4] and len(starts) == 1


def test_worker_protects_pending_dub_and_releases_idle_agent(admin):
    import time

    adm = admin.app.state.adm
    db = adm.db
    rid = db.new_request("shows", "Test", "", "", "", "tv")["id"]
    tok = security.new_token("adj_")
    db.update(rid, state="working", token_hash=security.token_hash(tok), started=time.time())
    db.set_runtime(rid, {"dub": {"worker_seen": time.time(), "targets": [{"media_id": 1}]}})
    assert adm.jobs._wait_for_dubs(rid)
    db.set_runtime(rid, {"dub": {"worker_seen": 10, "targets": [{"media_id": 1}]}})
    assert not adm.jobs._wait_for_dubs(rid)
    adm.mcp.running_dubs[rid, 1] = object()
    assert adm.jobs._wait_for_dubs(rid)
    failure = {"name": "fail_request", "arguments": {"reason": "one missing"}}
    assert _mcp(admin, tok, "tools/call", failure)["result"]["isError"]
    assert db.request(rid)["state"] == "working"
    del adm.mcp.running_dubs[rid, 1]
    early = _mcp(admin, tok, "tools/call", failure)["result"]
    assert early["isError"] and "another independent source" in early["content"][0]["text"]
    assert db.request(rid)["state"] == "working"
    assert not _mcp(admin, tok, "tools/call", failure)["result"]["isError"]
    assert db.request(rid)["state"] == "failed"


def test_worker_mappings_are_retryable_and_keep_paths_local(tmp_path, monkeypatch):
    import pytest

    from kopyo.adm import dubworker

    monkeypatch.chdir(tmp_path)
    assert not dubworker.mappings()
    path = tmp_path / "downloads.json"
    for broken in ("{", "[]", "null"):
        path.write_text(broken)
        assert not dubworker.mappings()
    path.write_text('{"1":{"ready":"marker","path":"dub.mka"}}')
    item = dubworker.mappings()["1"]
    assert not dubworker.ready(item)
    for rel in ("../outside", ".adm/token"):
        with pytest.raises(ValueError):
            dubworker.ready(item | {"ready": rel})


def test_repeated_segment_timestamps():
    from kopyo.adm.dubworker import repeated_timestamps

    def packets(times):
        return [f"{t},32".encode() for t in times]

    times = [32 * (n - n // 40) for n in range(160)]
    assert repeated_timestamps(packets(times))
    assert not repeated_timestamps(packets([i * 32 for i in range(160)]))
    assert not repeated_timestamps(packets(times + [times[-1] + 1000]))
    assert not repeated_timestamps(packets(times) + [b"12,N/A"])


def test_two_bad_dubs_leave_other_episodes_available(admin, library, media, monkeypatch):
    from kopyo.adm.mcp import ToolError

    media("tv/Test Show/Season 1/Test Show S01E01.mkv")
    media("tv/Test Show/Season 1/Test Show S01E02.mkv")
    library.scan()
    app = admin.app.state
    db = app.adm.db
    runner = app.adm.mcp
    rid = db.new_request("shows", "Test", "", "", "", app.ctx.cfg.libraries[-1].path)["id"]
    worker = security.new_token("adw_")
    db.set_runtime(rid, {"dub": {"worker_hash": security.token_hash(worker), "targets": [{"media_id": 1}, {"media_id": 2}]}})
    db.update(rid, state="working")
    seen = []

    async def reject(rid, uid, lib, root, target, dub):
        seen.append(target["media_id"])
        raise ToolError("wrong episode")

    monkeypatch.setattr(runner, "_import_dub", reject)
    for mid in (1, 1, 1, 2):
        u = db.new_upload(rid, "source.mka", 123, "hash")
        db.set_upload(u["id"], state="complete")
        call = {"name": "import_dub", "arguments": {"upload_id": u["id"], "media_id": mid}}
        assert _mcp(admin, worker, "tools/call", call)["result"]["isError"]
    assert seen == [1, 1, 2]
    db.update(rid, state="cancelled")


def test_dub_fail_request_requires_independent_fallback_source(admin):
    adm = admin.app.state.adm
    db = adm.db

    # 1) Partial show with 1 missing episode and 0 rejections: first fail_request refused, second allowed
    rid = db.new_request("shows", "Test Show", "", "", "", "tv")["id"]
    tok = security.new_token("adj_")
    db.update(rid, state="working", token_hash=security.token_hash(tok))
    db.set_runtime(rid, {"dub": {"targets": [{"media_id": 1}, {"media_id": 2}], "imported_targets": [1]}})
    call = {"name": "fail_request", "arguments": {"reason": "source missing ep 2"}}
    first = _mcp(admin, tok, "tools/call", call)["result"]
    assert first["isError"] and "media IDs: 2" in first["content"][0]["text"]
    assert db.request(rid)["state"] == "working"
    assert db.runtime(rid)["dub"]["fallback_checked"] == [2]
    second = _mcp(admin, tok, "tools/call", call)["result"]
    assert not second["isError"] and db.request(rid)["state"] == "failed"

    # 2) Episode already has 2 rejections: fail_request succeeds immediately
    rid2 = db.new_request("shows", "Test Show 2", "", "", "", "tv")["id"]
    tok2 = security.new_token("adj_")
    db.update(rid2, state="working", token_hash=security.token_hash(tok2))
    db.set_runtime(rid2, {"dub": {"targets": [{"media_id": 1}], "imported_targets": [], "rejected": {"1": ["u1", "u2"]}}})
    res2 = _mcp(admin, tok2, "tools/call", call)["result"]
    assert not res2["isError"] and db.request(rid2)["state"] == "failed"

    # 3) All targets already imported: fail_request directs agent to complete_request
    rid3 = db.new_request("shows", "Test Show 3", "", "", "", "tv")["id"]
    tok3 = security.new_token("adj_")
    db.update(rid3, state="working", token_hash=security.token_hash(tok3))
    db.set_runtime(rid3, {"dub": {"targets": [{"media_id": 1}], "imported_targets": [1]}})
    res3 = _mcp(admin, tok3, "tools/call", call)["result"]
    assert res3["isError"] and "complete_request" in res3["content"][0]["text"]
    assert db.request(rid3)["state"] == "working"
    db.update(rid3, state="cancelled")
