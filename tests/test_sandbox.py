import asyncio
import json

from kopyo.adm import sandbox


def test_acp_permissions_and_activity(tmp_path):
    async def run():
        agent = sandbox.Acp(tmp_path)
        replies = []

        async def peer(r, w):
            for method in ["initialize", "session/new", "session/prompt"]:
                msg = json.loads(await r.readline())
                assert msg["method"] == method
                if method == "session/new":
                    server = msg["params"]["mcpServers"][0]
                    assert server["url"] == sandbox.BASE + "/mcp"
                    assert server["headers"][0]["value"] == "Bearer test"
                if method == "session/prompt":
                    for kind in ("allow_once", "reject_once"):
                        ask = dict(method="session/request_permission", id=7,
                                   params=dict(options=[dict(kind=kind, optionId="x")]))
                        w.write(json.dumps(ask).encode() + b"\n")
                        replies.append(json.loads(await r.readline())["result"]["outcome"])
                    w.write(b'{"method":"session/update","params":{"update":{"sessionUpdate":"tool_call"}}}\n')
                w.write(json.dumps(dict(id=msg["id"], result=dict(sessionId="s"))).encode() + b"\n")
            w.close()

        async with await asyncio.start_unix_server(peer, agent.path), asyncio.timeout(3):
            await agent.prompt("hello", "test")
            await agent.close()
        assert replies == [{"outcome": "selected", "optionId": "x"}, {"outcome": "cancelled"}]
        assert agent.activity == 3

    asyncio.run(run())


def test_sandbox_is_opt_in(admin):
    adm = admin.app.state.adm
    assert adm.problem(sandbox.RUNNER)
    assert not any(r["id"] == sandbox.RUNNER for r in adm.runners())
    assert adm.mcp._base({"runner": sandbox.RUNNER}) == sandbox.BASE


def test_prepare_reference_when_idle(admin, library, media):
    media("movies/Fury (2014)/Fury (2014).mkv")
    library.scan()
    adm = admin.app.state.adm
    mid = adm.st.ctx.db.one("SELECT id FROM media WHERE gone=0")["id"]
    rid = adm.db.new_request("movies", "Test", "", "", "", "test", runner=sandbox.RUNNER)["id"]
    adm.db.update(rid, state="working")
    try:
        asyncio.run(adm.mcp._prepare_reference(rid, mid))
        assert next(iter(adm.mcp.sync_queue.cache))[0][0] == mid
    finally:
        adm.db.update(rid, state="cancelled")


def test_sandbox_restarts_without_worker_and_cancels(admin, library, monkeypatch, tmp_path):
    adm = admin.app.state.adm
    db, jobs = adm.db, adm.jobs
    monkeypatch.setenv("KOPYO_HERMES_DIR", str(tmp_path))
    monkeypatch.setattr(sandbox.Acp, "prompt", lambda *args: asyncio.sleep(300))
    monkeypatch.setattr(jobs, "client", lambda: (_ for _ in ()).throw(AssertionError("unexpected telerouter call")))

    async def run():
        async with await asyncio.start_unix_server(lambda r, w: w.close(), tmp_path / "hermes.sock"):
            path = adm.st.ctx.cfg.libraries[0].path
            rid = db.new_request("movies", "Test", "", "", "", path, runner=sandbox.RUNNER)["id"]
            db.set_runtime(rid, {"dub": {"lang": "tr", "targets": [], "worker_seen": 7, "worker_hash": "old",
                                          "imported_targets": [8]}})
            await jobs.tick()
            assert db.request(rid)["model"] == sandbox.MODEL
            assert db.runtime(rid)["dub"] == {"lang": "tr", "targets": [], "imported_targets": [8]}
            old = db.request(rid)
            await jobs.finish(rid, "cancelled")
            await jobs._check_sandbox(old)
            await jobs.tick()
            assert not jobs.sandboxes and not db.request(rid)["token_hash"]

    admin.portal.call(run)
