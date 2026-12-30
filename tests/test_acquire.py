import asyncio
import json
import os
import threading
import time

import httpx
import pytest
from conftest import PW, sign_in
from fakes import World
from services import KEY, FakeArr, FakeQbit, FakeTelerouter

from kopyo.acquire import Acquire
from kopyo.adm.jobs import Jobs
from kopyo.adm.library import LibraryError, place, take_back
from kopyo.library import Library

MOVIE, SHOW = "tt0000001", "tt0000002"


@pytest.fixture()
def rig(app, ctx, world: World, admin, media, monkeypatch):
    """Everything connected; the loops stand still and the test turns the handle."""
    root = ctx.settings.media_roots[0]
    radarr, sonarr, qbit, tele = FakeArr("movie", "/data/movies"), FakeArr("show", "/data/tv"), FakeQbit(), FakeTelerouter()
    world.hosts |= {"radarr": radarr, "sonarr": sonarr, "qbit": qbit, "tele.lan": tele}
    for name, folder in (("radarr", "movies"), ("sonarr", "tv")):
        r = admin.put(f"/api/admin/settings/{name}", json={"url": f"http://{name}:1", "api_key": KEY, "remote_path": f"/data/{folder}", "local_path": f"{root}/{folder}"})
        assert r.status_code == 200, r.text
    assert admin.put("/api/admin/settings/qbittorrent", json={"url": "http://qbit:1", "username": "me", "password": "pw"}).status_code == 200
    assert admin.put("/api/admin/settings/handoff", json={"min_kbps": 100, "slow_minutes": 30, "notfound_minutes": 60}).status_code == 200
    r = admin.put("/api/admin/adm", json={"telerouter": {"url": "https://tele.lan", "token": "trm_" + "x" * 30}, "agent": {"adm_url": "https://kopyo.lan:8460"}})
    assert r.status_code == 200 and r.json()["problem"] == "" and "trm_" not in r.text
    r = admin.put("/api/admin/libraries", json={"libraries": [{"kind": "movies", "path": f"{root}/movies"}, {"kind": "shows", "path": f"{root}/tv"}]})
    assert r.status_code == 200

    class Rig:
        acq: Acquire = app.state.acq
        jobs: Jobs = app.state.adm.jobs
        lib: Library = app.state.lib

        def __init__(self):
            self.radarr, self.sonarr, self.qbit, self.tele, self.root = radarr, sonarr, qbit, tele, root

        def turn(self, n=1):
            for _ in range(n):
                admin.portal.call(self.acq.tick)

        def work(self):
            admin.portal.call(self.jobs.tick)

        def ask(self, c=admin, key=MOVIE, **kw):
            r = c.post("/api/requests", json={"key": key} | kw)
            assert r.status_code == 200, r.text
            return r.json()

        def get(self, rid, c=admin):
            return next(r for r in c.get("/api/requests?all=1").json()["requests"] if r["id"] == rid)

        def later(self, rid, minutes):
            """Let time pass for one request."""
            row = ctx.db.one("SELECT data FROM requests WHERE id=?", (rid,))
            d = json.loads(row["data"])
            for k in ("slow_since", "empty_since", "stuck_since", "told", "next_try"):
                if k in d:
                    d[k] -= minutes * 60
            ctx.db.x("UPDATE requests SET data=? WHERE id=?", (json.dumps(d), rid))

        def mcp(self, tool, **args):
            """What the agent does with the token it was given."""
            token = tele.created[-1]["mcp_servers"][0]["token"]
            r = admin.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}},
                           headers={"Authorization": f"Bearer {token}"})
            if r.status_code != 200:
                return r.status_code
            res = r.json()["result"]
            return res["content"][0]["text"] if res["isError"] else res["structuredContent"]

        def bring(self, src, path):
            """start_upload, curl, import_media."""
            with open(src, "rb") as f:
                data = f.read()
            up = self.mcp("start_upload", filename="a.mkv", size_bytes=len(data))
            tok = up["command"].split("Bearer ")[1].split("'")[0]
            assert admin.put(f"/upload/{up['upload_id']}", content=data, headers={"Authorization": f"Bearer {tok}"}).json()["state"] == "complete"
            return self.mcp("import_media", upload_id=up["upload_id"], path=path)
    # stop the background loops: every step below is deliberate
    x = Rig()
    for svc in (x.acq, x.jobs):
        svc._task.cancel()
        monkeypatch.setattr(svc, "wake", lambda: None)
    return x


def torrent(**kw):
    return {"dlspeed": 5_000_000, "state": "downloading", "amount_left": 9_000_000_000, "size": 10_000_000_000, "eta": 100, "num_seeds": 5} | kw


def item(i=1, h="ABC", **kw):
    return {"id": i, "downloadId": h, "status": "downloading", "trackedDownloadState": "downloading", "size": 10e9, "sizeleft": 9e9} | kw


def test_normal_way(rig, admin, member):
    r = rig.ask(member)
    assert r["state"] == "new" and "user" not in r
    rig.turn()
    assert rig.get(r["id"])["state"] == "searching" and rig.radarr.items[1]["qualityProfileId"] == 4 and rig.radarr.items[1]["rootFolderPath"] == "/data/movies"
    assert rig.radarr.items[1]["addOptions"] == {"searchForMovie": True}
    rig.radarr.queue = [item()]
    rig.qbit.torrents = {"abc": torrent()}
    rig.turn()
    v = rig.get(r["id"])
    assert v["state"] == "downloading" and v["speed"] == 5_000_000 and v["progress"] == pytest.approx(0.1) and v["eta"] == 1800 and v["user"] == "deniz"
    assert rig.ask(admin)["id"] == r["id"]                          # asked twice: one request
    assert admin.get("/api/discover?kind=movie").json()["titles"][0]["request"]["state"] == "downloading"
    rig.radarr.queue = [item(status="completed", trackedDownloadState="importPending")]
    rig.turn()
    assert rig.get(r["id"])["state"] == "importing"
    rig.radarr.queue, rig.radarr.items[1]["hasFile"] = [], True
    rig.turn()
    v = rig.get(r["id"])
    assert v["state"] == "done" and not v["had_adm"] and rig.tele.created == []


def test_slow_download_goes_to_adm_and_comes_back_as_a_file(rig, admin, clip, ctx):
    r = rig.ask()
    rig.turn()
    rig.radarr.queue = [item()]
    rig.qbit.torrents = {"abc": torrent(dlspeed=20_000)}
    rig.turn()
    assert "Slow" in rig.get(r["id"])["note"]
    rig.later(r["id"], 29)
    rig.turn()
    assert rig.get(r["id"])["state"] == "downloading"
    rig.later(r["id"], 2)
    rig.turn()
    assert rig.get(r["id"])["state"] == "adm"
    rig.work()
    body = rig.tele.created[0]
    assert "The Long Test (2014)/" in body["prompt"] and body["mcp_servers"][0]["url"] == "https://kopyo.lan:8460/mcp" and rig.qbit.calls == []
    rig.mcp("report_progress", stage="downloading", message="found one", percent=60)
    rig.turn()
    v = rig.get(r["id"])
    assert v["note"] == "ADM: found one" and v["progress"] == pytest.approx(0.6)
    # files only go where Radarr looks
    assert "belong in" in rig.bring(clip, "Elsewhere (2014)/a.mkv")
    assert rig.bring(clip, "The Long Test (2014)/The Long Test (2014).mkv")["imported"]
    assert "already exists" in rig.bring(clip, "The Long Test (2014)/The Long Test (2014).mkv")
    rig.mcp("complete_request", summary="1080p from somewhere")
    assert rig.mcp("get_request") == 401                             # the token died with the job
    rig.turn()
    assert rig.get(r["id"])["state"] == "importing" and rig.radarr.commands[-1] == "RescanMovie"
    rig.radarr.items[1]["hasFile"] = True
    rig.turn()
    assert rig.get(r["id"])["state"] == "done" and rig.radarr.dropped == [1]          # the slow torrent is gone
    assert os.path.getsize(f"{rig.root}/movies/The Long Test (2014)/The Long Test (2014).mkv") == clip.stat().st_size
    assert os.listdir(ctx.settings.staging) == []


def test_adm_finds_nothing_and_gives_back(rig, admin):
    admin.put("/api/admin/settings/handoff", json={"keep_slow": False})
    r = rig.ask()
    rig.turn()
    rig.radarr.queue, rig.qbit.torrents = [item()], {"abc": torrent(dlspeed=0, state="stalledDL")}
    rig.turn()
    rig.later(r["id"], 31)
    rig.turn()
    assert rig.get(r["id"])["state"] == "adm" and rig.qbit.calls == ["stop"]
    rig.work()
    rig.mcp("fail_request", reason="nothing better out there")
    rig.turn()
    v = rig.get(r["id"])
    assert v["state"] == "downloading" and "nothing better" in v["note"] and rig.qbit.calls == ["stop", "start"]
    rig.turn()
    rig.later(r["id"], 100)
    rig.turn()
    assert rig.get(r["id"])["state"] == "downloading" and len(rig.tele.created) == 1        # not again the same day


def test_nothing_found(rig, admin):
    r = rig.ask()
    rig.turn(2)
    assert "looking" in rig.get(r["id"])["note"]
    rig.later(r["id"], 61)
    rig.turn()
    assert rig.get(r["id"])["state"] == "adm"
    # the normal download finishes first: the agent is sent home
    rig.work()
    rig.radarr.items[1]["hasFile"] = True
    rig.turn()
    assert rig.get(r["id"])["state"] == "done" and rig.mcp("get_request") == 401
    rig.work()
    assert rig.tele.closed == ["s_1"]


def test_stuck_magnet_without_qbittorrent(rig, admin):
    """Only Radarr's own words to go by."""
    admin.put("/api/admin/settings/qbittorrent", json={"url": ""})
    r = rig.ask()
    rig.turn()
    rig.radarr.queue = [item(status="queued", size=0, sizeleft=0)]
    rig.turn()
    assert "Waiting for its turn" in rig.get(r["id"])["note"]
    rig.radarr.queue = [item(status="queued", size=0, sizeleft=0, errorMessage="qBittorrent is downloading metadata")]
    rig.turn()
    rig.later(r["id"], 31)
    rig.turn()
    assert rig.get(r["id"])["state"] == "adm"


def test_stuck_magnet_with_qbittorrent(rig, admin):
    r = rig.ask()
    rig.turn()
    rig.radarr.queue = [item(status="queued", size=0, sizeleft=0)]
    rig.qbit.torrents = {"abc": torrent(state="metaDL", dlspeed=0, amount_left=0, size=0)}
    rig.turn()
    assert rig.get(r["id"])["state"] == "downloading"
    rig.later(r["id"], 31)
    rig.turn()
    assert rig.get(r["id"])["state"] == "adm"


def test_adm_off_or_not_ready(rig, admin):
    admin.put("/api/admin/settings/handoff", json={"enabled": False})
    r = rig.ask()
    rig.turn(2)
    rig.later(r["id"], 1000)
    rig.turn()
    assert rig.get(r["id"])["state"] == "searching"
    admin.put("/api/admin/settings/handoff", json={"enabled": True})
    admin.put("/api/admin/adm", json={"agent": {"adm_url": ""}})
    rig.turn()
    assert "ADM would take over, but" in rig.get(r["id"])["note"]


def test_not_released_yet(rig, admin):
    r = rig.ask()
    rig.turn()
    rig.radarr.items[1]["isAvailable"] = False
    rig.turn()
    rig.later(r["id"], 10_000)
    rig.turn()
    v = rig.get(r["id"])
    assert v["state"] == "searching" and "Not out yet" in v["note"]


def test_show_seasons(rig, admin, member):
    assert admin.post("/api/requests", json={"key": SHOW, "seasons": [9]}).status_code == 422
    r = rig.ask(member, SHOW, seasons=[2])
    rig.turn()
    assert [s["monitored"] for s in rig.sonarr.items[1]["seasons"]] == [False, False, True]
    # a season pack: one torrent, two aired episodes (the third is not out)
    rig.sonarr.queue = [item(1, episodeId=201, seasonNumber=2), item(2, episodeId=202, seasonNumber=2), item(3, "OTHER", episodeId=101, seasonNumber=1)]
    rig.qbit.torrents = {"abc": torrent(amount_left=5e9, dlspeed=0, state="stalledDL"), "other": torrent()}
    rig.turn()
    v = rig.get(r["id"])
    assert v["progress"] == pytest.approx(0.5) and v["speed"] == 0
    rig.later(r["id"], 31)
    rig.sonarr.episodes[1][3]["hasFile"] = True
    rig.turn()
    rig.work()
    assert "season 2: episodes 2)" in rig.tele.created[0]["prompt"]
    more = rig.ask(member, SHOW, seasons=[1])
    assert more["id"] == r["id"] and more["seasons"] == [1, 2]
    rig.turn(2)
    assert rig.get(r["id"])["state"] == "adm" and rig.sonarr.items[1]["seasons"][1]["monitored"] and "SeasonSearch" in rig.sonarr.commands


def test_refused_title_goes_to_adm(rig, admin, clip):
    rig.radarr.refuse = True
    r = rig.ask()
    for _ in range(3):
        rig.turn()
        assert rig.get(r["id"])["state"] == "new" and "does not know" in rig.get(r["id"])["note"]
        rig.later(r["id"], 5)
    rig.turn()
    assert rig.get(r["id"])["state"] == "adm"
    rig.work()
    rig.bring(clip, "The Long Test (2014)/x.mkv")
    rig.mcp("complete_request", summary="ok")
    rig.turn()
    assert rig.get(r["id"])["state"] == "done"


def test_service_down_keeps_waiting(rig, admin):
    rig.radarr.down = True
    r = rig.ask()
    rig.turn()
    v = rig.get(r["id"])
    assert v["state"] == "new" and "can't be reached" in v["note"]


def test_cancel_retry_and_other_people(rig, admin, member, client):
    assert admin.post("/api/admin/users", json={"username": "ece", "password": PW}).status_code == 200
    other = sign_in(client(), "ece")
    r = rig.ask(member)
    rig.turn()
    rig.radarr.queue = [item()]
    rig.turn()
    assert other.delete(f"/api/requests/{r['id']}").status_code == 404 and other.get("/api/requests?all=1").json()["requests"] == []
    assert member.post(f"/api/admin/requests/{r['id']}/adm").status_code == 403
    assert member.delete(f"/api/requests/{r['id']}").status_code == 200
    assert rig.get(r["id"])["state"] == "cancelled" and rig.radarr.dropped == [1] and rig.radarr.items == {}
    again = member.post(f"/api/requests/{r['id']}/retry").json()
    assert again["state"] == "new" and again["id"] != r["id"]
    assert len(member.get("/api/requests").json()["requests"]) == 1


def test_admin_hands_over_and_takes_back(rig, admin):
    r = rig.ask()
    rig.turn()
    assert admin.post(f"/api/admin/requests/{r['id']}/adm").json()["state"] == "adm"
    assert admin.post(f"/api/admin/requests/{r['id']}/adm").status_code == 409
    rig.work()
    job = rig.get(r["id"])["jobs"][0]
    assert admin.get(f"/api/admin/adm/jobs/{job}").json()["state"] == "starting"
    admin.put("/api/admin/settings/handoff", json={"give_back": False})
    assert admin.post(f"/api/admin/requests/{r['id']}/back").status_code == 200
    rig.turn()
    assert rig.get(r["id"])["state"] == "searching"
    rig.work()
    assert rig.tele.closed == ["s_1"]


def test_without_radarr_adm_does_it_all(rig, admin, member, clip):
    admin.put("/api/admin/settings/radarr", json={"url": ""})
    r = rig.ask(member)
    rig.turn()
    rig.work()
    assert "The Long Test (2014)/" in rig.tele.created[0]["prompt"]
    assert member.get("/api/adm/activity").json() == admin.get("/api/adm/activity").json() != []
    rig.bring(clip, "The Long Test (2014)/x.mkv")
    rig.mcp("complete_request", summary="ok")
    rig.turn()
    assert rig.get(r["id"])["state"] == "done"
    admin.put("/api/admin/adm", json={"agent": {"adm_url": ""}})
    r = member.post("/api/requests", json={"key": MOVIE})
    assert r.status_code == 409 and "Ask an admin" in r.text


def test_admin_chooses_agent_and_model(rig, admin):
    r = rig.ask()
    rig.turn()
    give = lambda **b: admin.post(f"/api/admin/requests/{r['id']}/adm", json=b)
    assert give(runner="nope").status_code == 422 and give(model="a b; rm").status_code == 422
    assert admin.put("/api/admin/adm", json={"agent": {"telerouter_model": "sonnet"}}).status_code == 200
    box = {"name": "box", "host": "10.0.0.9", "username": "adm", "host_key": "ssh-ed25519 " + "A" * 68}
    admin.post("/api/admin/adm/machines", json=box | {"kind": "codex", "default_model": "gpt-6-sol"})
    view = admin.post("/api/admin/adm/machines", json=box | {"kind": "hermes", "host_key": ""}).json()
    assert [m["tunnel_port"] for m in view["machines"]] == [47910, 47911]              # one host, two agents
    tele, codex, hermes = view["runners"]
    assert (tele["agent"], tele["default_model"], tele["problem"]) == ("Claude Code", "sonnet", "")
    assert (codex["agent"], codex["default_model"], codex["problem"]) == ("Codex", "gpt-6-sol", "")
    assert hermes["agent"] == "Hermes" and "host key" in hermes["problem"]
    refused = give(runner=hermes["id"])
    assert refused.status_code == 409 and "host key" in refused.text and rig.get(r["id"])["state"] != "adm"
    assert give(runner=codex["id"], model="gpt-6-luna").json()["state"] == "adm"
    job = rig.acq.adm.db.request(rig.get(r["id"])["jobs"][0])
    assert (job["runner"], job["model"]) == (codex["id"], "gpt-6-luna")


def test_default_model_for_telerouter(rig, admin):
    admin.put("/api/admin/adm", json={"agent": {"telerouter_model": "sonnet"}})
    r = rig.ask()
    rig.turn()
    assert admin.post(f"/api/admin/requests/{r['id']}/adm").json()["state"] == "adm"
    rig.work()
    assert rig.tele.created[0]["model"] == "sonnet"


MANY = [f"explabs:m{n}" for n in range(400)]           # what Hermes offers can be hundreds: none may be cut off
FLEET = [{"id": "h1", "name": "hermes", "agent_kind": "hermes", "state": "ready", "supports_mcp_servers": True,
          "models": ["deepseek:flash", "bad name", *MANY], "default_model": "deepseek:flash"},
         {"id": "c1", "name": "claude", "agent_kind": "claude", "state": "ready", "supports_mcp_servers": True, "models": ["opus"], "default_model": ""},
         {"id": "x1", "name": "codex", "agent_kind": "codex", "state": "offline", "supports_mcp_servers": True, "models": [], "default_model": ""},
         {"id": "../x", "name": "odd"}, "nonsense"]


def test_telerouters_agents_can_be_chosen(rig, admin):
    rig.tele.machines = FLEET
    rig.acq.adm._looked = -1e9
    runners = {x["id"]: x for x in admin.get("/api/admin/adm").json()["runners"]}
    assert list(runners) == ["telerouter", "tr:h1", "tr:x1"]               # the plain one stays Claude Code, as before
    assert runners["telerouter"]["label"] == "Claude Code (through telerouter)" and runners["telerouter"]["models"] == ["opus"]
    assert runners["tr:h1"]["models"] == ["deepseek:flash", *MANY] and "reach" in runners["tr:x1"]["problem"]
    r = rig.ask()
    rig.turn()
    give = lambda **b: admin.post(f"/api/admin/requests/{r['id']}/adm", json=b)
    assert give(runner="tr:x1").status_code == 409 and give(runner="tr:zz").status_code == 422
    assert give(runner="tr:h1", model="deepseek:pro").json()["state"] == "adm"
    rig.work()
    assert (rig.tele.created[0]["machine"], rig.tele.created[0]["model"]) == ("h1", "deepseek:pro")
    job = rig.get(r["id"])["jobs"][0]
    assert rig.acq.adm.db.request(job)["session_id"] == "s_1"
    rig.tele.state = "lost"                                                # telerouter restarted: wait, but not for ever
    rig.work()
    assert rig.acq.adm.db.request(job)["state"] in ("starting", "working")
    rig.acq.adm.db.x("UPDATE requests SET updated=updated-2000 WHERE id=?", (job,))
    rig.work()
    assert rig.acq.adm.db.request(job)["state"] == "failed"


def test_a_start_cut_off_by_a_restart(rig, admin):
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    db, job = rig.acq.adm.db, rig.get(r["id"])["jobs"][0]
    db.x("UPDATE requests SET session_id='', state='starting' WHERE id=?", (job,))         # telerouter made it, Kopyo never heard
    rig.work()
    assert db.request(job)["session_id"] == "s_1" and len(rig.tele.created) == 1
    db.x("UPDATE requests SET session_id='', state='starting' WHERE id=?", (job,))
    rig.tele.closed.append("s_1")                                                          # it was never made
    rig.work()
    rig.jobs._next_try.clear()
    rig.work()
    assert db.request(job)["session_id"] == "s_2" and len(rig.tele.created) == 2
    db.x("UPDATE requests SET session_id='', state='queued' WHERE id=?", (job,))           # made, but the answer got lost
    rig.work()
    assert "s_2" in rig.tele.closed and db.request(job)["session_id"] == "s_3"


def test_automatic_takeover_waits_for_a_ready_agent(rig, admin):
    rig.tele.machines = [FLEET[1] | {"state": "offline"}, FLEET[0]]
    rig.acq.adm._looked = -1e9
    r = rig.ask()
    rig.turn()
    assert "can't reach it" in admin.get("/api/admin/adm").json()["problem"]
    assert admin.post(f"/api/admin/requests/{r['id']}/adm").status_code == 409 and rig.tele.created == []
    assert rig.get(r["id"])["state"] == "searching"


def test_changing_the_usual_machine(rig, admin):
    rig.tele.machines = [FLEET[1], FLEET[0]]
    rig.acq.adm._looked = -1e9
    save = lambda **b: admin.put("/api/admin/adm", json=b).json()
    admin.get("/api/admin/adm")
    save(agent={"default_runner": "tr:h1"})
    save(agent={"telerouter_model": "deepseek:pro"})
    a = save(telerouter={"machine": "hermes"})["agent"]
    assert (a["default_runner"], a["telerouter_model"]) == ("telerouter", "deepseek:pro")         # the same agent, renamed
    assert save(telerouter={"machine": "claude"})["agent"]["telerouter_model"] == ""              # another agent


def test_tokens_are_not_kept(rig, admin):
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    db, job, token = rig.acq.adm.db, rig.get(r["id"])["jobs"][0], "adu_" + "x" * 43
    db.event(job, "agent", f"curl -H 'Authorization: Bearer {token}'")
    db.update(job, error=f"failed: {token}")
    db.set_runtime(job, {"screen": [f"→ shell curl {token}"]})
    assert token not in str(db.events(job)) + str(db.request(job)) and "adu_[hidden]" in db.request(job)["error"]


def test_default_agent_of_telerouter(rig, admin):
    rig.tele.machines = FLEET
    rig.acq.adm._looked = -1e9
    save = lambda **a: admin.put("/api/admin/adm", json={"agent": a})
    admin.get("/api/admin/adm")
    save(telerouter_model="sonnet")
    assert save(default_runner="tr:zz").status_code == 404
    assert save(default_runner="tr:h1").json()["agent"]["telerouter_model"] == ""      # "sonnet" is no Hermes model
    save(default_runner="telerouter", telerouter_model="sonnet")
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    assert (rig.tele.created[0]["machine"], rig.tele.created[0]["model"]) == ("c1", "sonnet")


def test_connection_tests(rig, admin, world):
    t = lambda w: admin.post(f"/api/admin/test/{w}").json()
    assert t("radarr") == {"ok": True, "message": "Connected, version 6.0", "version": "6.0", "profiles": [{"id": 4, "name": "HD-1080p"}], "roots": ["/data/movies"]}
    assert t("sonarr")["ok"] and t("qbittorrent")["message"] == "Connected, v5.1.2" and admin.post("/api/admin/adm/test").json()["ok"]
    rig.qbit.sid = "S2"                                               # the cookie expired: signs in again
    assert t("qbittorrent")["ok"]
    admin.put("/api/admin/settings/qbittorrent", json={"password": "wrong"})
    assert "refused" in t("qbittorrent")["message"]
    admin.put("/api/admin/settings/sonarr", json={"url": "http://radarr:1", "api_key": KEY})
    assert t("sonarr")["message"] == "that address is Radarr, not Sonarr"
    admin.put("/api/admin/settings/radarr", json={"api_key": "x" * 32})
    assert "API key" in t("radarr")["message"]


def test_folders_known_to_radarr_identify_titles(rig, admin, media):
    rig.radarr.items[1] = {"id": 1, "imdbId": MOVIE, "path": "/data/movies/Strange Name"}
    media("movies/Strange Name/x.mkv")
    admin.portal.call(rig.lib.scan)
    assert admin.get(f"/api/titles/{MOVIE}").json()["in_library"]


NEW = {"id": 1, "imdbId": "tt0000077", "tmdbId": 77, "title": "Strange Film 8 - Part 1: On Tab", "originalTitle": "Garip Film 8", "year": 2026,
       "overview": "About <b>debts</b>.", "genres": ["Comedy"], "runtime": 88, "ratings": {"imdb": {"value": 6.25}}, "path": "/data/movies/Elsewhere"}


def test_radarr_knows_a_film_the_catalogue_does_not(rig, admin, media):
    """New films: the catalogue has an empty page, and Radarr expects another folder. The file's name settles it."""
    rig.radarr.items[1] = NEW
    media("movies/Strange Film 8 (2026)/Strange.Film.8.Part.1.On.Tab.2026.1080p.WEB-DL.mkv")
    admin.portal.call(rig.lib.scan)
    t = admin.get("/api/titles/tt0000077").json()
    assert t["in_library"] and t["title"] == NEW["title"] and t["overview"] == NEW["overview"] and t["runtime"] == 88 and t["rating"] in ("6.2", "6.3")
    rig.radarr.down = True                                           # remembered
    rig.lib.meta.nothing.clear()
    assert admin.get("/api/titles/tt0000077").json()["title"] == NEW["title"]


@pytest.mark.parametrize("folder", ["Strange Film 8 (2020)", "Strange Film (2026)", "Strange Film 8 Part 2 (2026)"])
def test_a_similar_name_is_not_enough(rig, admin, media, folder):
    rig.radarr.items[1] = NEW | {"originalTitle": ""}
    media(f"movies/{folder}/x.mkv")
    admin.portal.call(rig.lib.scan)
    assert not rig.lib.ctx.db.one("SELECT imdb FROM titles")["imdb"]


def test_match_by_hand_uses_radarrs_details(rig, admin, media):
    rig.radarr.items[1] = NEW
    media("movies/abc/x.mkv")
    admin.portal.call(rig.lib.scan)
    tid = rig.lib.ctx.db.one("SELECT id FROM titles")["id"]
    assert admin.post("/api/admin/library/match", json={"title_id": tid, "imdb": "tt0000078"}).status_code == 422
    assert admin.post("/api/admin/library/match", json={"title_id": tid, "imdb": "tt0000077"}).status_code == 200


def test_sonarr_brings_the_episodes(rig, admin):
    rig.sonarr.items[1] = {"id": 1, "imdbId": "tt0000088", "tvdbId": 88, "title": "New Show", "year": 2026, "overview": "x", "path": "/data/tv/New Show"}
    rig.sonarr.episodes[1] = [{"id": 1, "seasonNumber": 1, "episodeNumber": 1, "title": "Pilot", "airDateUtc": "2026-01-01T00:00:00Z", "monitored": True, "hasFile": False}]
    t = admin.get("/api/titles/tt0000088").json()
    assert t["title"] == "New Show" and "Pilot" in json.dumps(t)


def test_agent_endpoints_reject_strangers(rig, admin, client):
    c = client()
    assert c.post("/mcp", json={}).status_code == 401
    assert c.post("/mcp", json={}, headers={"Authorization": "Bearer adj_" + "x" * 43}).status_code == 401
    assert c.put("/upload/u_0123456789abcdef", content=b"x").status_code == 401
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    token = rig.tele.created[0]["mcp_servers"][0]["token"]
    h = {"Authorization": f"Bearer {token}"}
    assert c.post("/mcp", json={}, headers=h | {"Origin": "https://evil.example"}).status_code == 403
    assert c.post("/mcp", content=b"x" * 200_000, headers=h).status_code == 413
    assert c.get("/api/home", headers=h).status_code == 401              # a job token opens nothing else
    for bad in ("../x.mkv", "/etc/x.mkv", "The Long Test (2014)/x.sh", "The Long Test (2014)/../../x.mkv"):
        assert not isinstance(rig.mcp("import_media", upload_id="u_0123456789abcdef", path=bad), dict)
    assert "files" in rig.mcp("start_upload", filename="evil.sh", size_bytes=5)


def test_discover_and_search(admin, world):
    d = admin.get("/api/discover?kind=show").json()
    assert d["titles"][0]["key"] == SHOW and d["titles"][0]["in_library"] is False and d["next"] == 1
    for bad in ("kind=x", "sort=x", "genre=x", "skip=-1"):
        assert admin.get(f"/api/discover?{bad}").status_code == 422
    assert {t["key"] for t in admin.get("/api/search?q=test").json()["titles"]} == {MOVIE, SHOW}
    world.down = True
    assert admin.get("/api/search?q=other").status_code == 502


def test_cancel_while_the_agent_is_being_started(rig, admin):
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    job_id = rig.get(r["id"])["jobs"][0]
    normal = rig.tele.__class__.__call__

    class Slow(FakeTelerouter):
        def __call__(self, q):
            if q.url.path == "/v1/sessions":            # the click lands while telerouter is still answering
                rig.acq.adm.db.move(job_id, ("starting",), state="cancelled")
            return normal(self, q)
    rig.tele.__class__ = Slow
    rig.work()
    rig.work()
    job = rig.acq.adm.db.request(job_id)
    assert job["state"] == "cancelled" and rig.tele.closed == ["s_1"]           # and not alive again


def test_agent_that_never_starts_gives_the_request_back(rig, admin, world):
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    world.hosts["tele.lan"] = lambda q: httpx.Response(500)
    for _ in range(40):
        rig.jobs._next_try.clear()
        rig.work()
    rig.turn()
    assert rig.get(r["id"])["state"] == "searching" and "could not be started" in rig.get(r["id"])["note"]


def test_give_back_waits_for_qbittorrent(rig, admin, world):
    admin.put("/api/admin/settings/handoff", json={"keep_slow": False})
    r = rig.ask()
    rig.turn()
    rig.radarr.queue, rig.qbit.torrents = [item()], {"abc": torrent(dlspeed=0, state="stalledDL")}
    rig.turn()
    rig.later(r["id"], 31)
    rig.turn()
    rig.work()
    rig.mcp("fail_request", reason="no")
    world.hosts["qbit"] = lambda q: httpx.Response(500)
    rig.turn()
    assert rig.get(r["id"])["state"] == "adm" and rig.qbit.calls == ["stop"]
    world.hosts["qbit"] = rig.qbit
    rig.turn()
    assert rig.get(r["id"])["state"] == "downloading" and rig.qbit.calls == ["stop", "start"]


def test_cancel_puts_back_what_was_there(rig, admin):
    """Radarr already had the title monitored, with a download running."""
    rig.radarr.items[1] = {"id": 1, "imdbId": MOVIE, "tmdbId": 111, "path": "/data/movies/The Long Test (2014)", "monitored": True, "hasFile": False, "isAvailable": True}
    rig.radarr.queue, rig.qbit.torrents = [item(7)], {"abc": torrent()}
    r = rig.ask()
    rig.turn(2)
    rig.radarr.queue.append(item(8, "NEW"))
    rig.qbit.torrents["new"] = torrent()
    admin.delete(f"/api/requests/{r['id']}")
    assert rig.radarr.dropped == [8] and rig.radarr.items[1]["monitored"] is True


def test_cancel_keeps_packs_others_need_and_finished_downloads(rig, admin):
    admin.put("/api/admin/settings/handoff", json={"keep_slow": False})
    r = rig.ask(key=SHOW, seasons=[2])
    rig.turn()
    rig.sonarr.queue = [item(1, "PACK", episodeId=201, seasonNumber=2), item(2, "PACK", episodeId=101, seasonNumber=1),
                        item(3, "OWN", episodeId=202, seasonNumber=2), item(4, "FULL", episodeId=202, seasonNumber=2)]
    rig.qbit.torrents = {"pack": torrent(), "own": torrent(), "full": torrent(state="uploading", amount_left=0)}
    # ADM taking over may only pause what belongs to this request alone, and a cancel while qBittorrent is away is caught up later
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    assert rig.qbit.hashes == ["own|full"]
    rig.qbit.down = True
    admin.delete(f"/api/requests/{r['id']}")
    assert rig.get(r["id"])["state"] == "cancelled" and rig.qbit.calls == ["stop"]
    rig.qbit.down = False
    rig.turn()
    assert rig.qbit.calls == ["stop", "start"]
    rig.turn()
    assert rig.qbit.calls == ["stop", "start"]


def test_cancel_drops_only_its_own(rig, admin):
    r = rig.ask(key=SHOW, seasons=[2])
    rig.turn()
    rig.sonarr.queue = [item(1, "PACK", episodeId=201, seasonNumber=2), item(2, "PACK", episodeId=101, seasonNumber=1),
                        item(3, "OWN", episodeId=202, seasonNumber=2), item(4, "FULL", episodeId=202, seasonNumber=2)]
    rig.qbit.torrents = {"pack": torrent(), "own": torrent(), "full": torrent(state="uploading", amount_left=0)}
    admin.delete(f"/api/requests/{r['id']}")
    assert rig.sonarr.dropped == [3]


def test_cancel_restores_episode_monitoring(rig, admin):
    first = rig.ask(key=SHOW, seasons=[1])
    rig.turn()
    for e in rig.sonarr.episodes[1]:
        e["monitored"] = e["id"] in (101, 102)              # the owner does not want 1x03 or season 2
    rig.sonarr.items[1]["statistics"] = {"episodeFileCount": 1}
    admin.portal.call(rig.acq.cancel, first)
    r = rig.ask(key=SHOW, seasons=[1])
    rig.turn()
    assert [e["id"] for e in rig.sonarr.episodes[1] if e["monitored"]] == [101, 102, 103]
    admin.delete(f"/api/requests/{r['id']}")
    assert [e["id"] for e in rig.sonarr.episodes[1] if e["monitored"]] == [101, 102]


def test_a_picture_is_not_a_film(rig, admin, tmp_path, clip):
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    junk = tmp_path / "junk"
    junk.write_bytes(b"not a film" * 5000)
    assert "not a video" in rig.bring(junk, "The Long Test (2014)/x.mkv")
    junk.write_bytes(b"P6 2 2 255\n" + b"x" * 12)
    assert "not a video" in rig.bring(junk, "The Long Test (2014)/x.mkv")
    assert rig.bring(junk, "The Long Test (2014)/poster.jpg")["imported"]
    assert "no video" in rig.mcp("complete_request", summary="ok")
    rig.bring(clip, "The Long Test (2014)/x.mkv")
    assert "no video" not in str(rig.mcp("complete_request", summary="ok"))


def test_import_that_stays_blocked_goes_to_adm(rig, member, admin):
    r = rig.ask(member)
    rig.turn()
    rig.radarr.queue = [item(status="completed", trackedDownloadState="importBlocked", statusMessages=[{"title": "a", "messages": ["No files in /srv/secret"]}])]
    rig.turn()
    seen = next(x for x in member.get("/api/requests").json()["requests"])
    assert rig.get(r["id"])["state"] == "importing" and "/srv/secret" in rig.get(r["id"])["note"]
    assert "can't add it" in seen["note"] and "secret" not in json.dumps(seen)
    rig.later(r["id"], 31)
    rig.turn()
    assert rig.get(r["id"])["state"] == "adm" and "secret" not in member.get("/api/requests").text


def test_place_never_overwrites(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    (lib / "A").mkdir(parents=True)

    def no_link(*a, **k):
        raise OSError("no hard links here")
    monkeypatch.setattr(os.path, "lexists", lambda p: False)         # as if the file appeared right after the first look
    for links in (True, False):
        if not links:
            monkeypatch.setattr(os, "link", no_link)
        (lib / "A/a.mkv").write_bytes(b"old")
        src = tmp_path / f"s{links}"                                  # its own file: a linked one is the library's file too
        src.write_bytes(b"new")
        with pytest.raises(LibraryError):
            place(src, lib, "movies", "A/a.mkv")
        assert (lib / "A/a.mkv").read_bytes() == b"old" and src.exists()
        (lib / "A/a.mkv").unlink()
        place(src, lib, "movies", "A/a.mkv")
        assert (lib / "A/a.mkv").read_bytes() == b"new" and os.listdir(lib / "A") == ["a.mkv"]


def test_place_asks_first_and_can_be_taken_back(tmp_path):
    lib, src = tmp_path / "lib", tmp_path / "s"
    lib.mkdir()
    src.write_bytes(b"new")
    with pytest.raises(LibraryError):
        place(src, lib, "movies", "A/a.mkv", lambda: False)
    assert os.listdir(lib / "A") == [] and src.exists()
    rel, _size, st = place(src, lib, "movies", "A/a.mkv")
    (lib / "A/b.mkv").write_bytes(b"other")
    take_back(lib, "A/b.mkv", st)                       # not that file: stays
    assert sorted(os.listdir(lib / "A")) == ["a.mkv", "b.mkv"]
    take_back(lib, rel, st)
    assert os.listdir(lib / "A") == ["b.mkv"]


def test_asking_again_after_the_import(rig, admin, clip):
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    done = rig.bring(clip, "The Long Test (2014)/x.mkv")
    uid = rig.acq.adm.db.one("SELECT id FROM uploads")["id"]
    assert done["imported"] == "The Long Test (2014)/x.mkv"
    assert rig.mcp("import_media", upload_id=uid, path="The Long Test (2014)/x.mkv") == done and not rig.acq.adm.mcp.imports


def test_removed_from_the_list_while_qbittorrent_is_away(rig, admin, ctx):
    admin.put("/api/admin/settings/handoff", json={"keep_slow": False})
    r = rig.ask()
    rig.turn()
    rig.radarr.queue, rig.qbit.torrents = [item()], {"abc": torrent()}
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.qbit.down = True
    admin.delete(f"/api/requests/{r['id']}")
    admin.delete(f"/api/requests/{r['id']}")
    assert admin.get("/api/requests?all=1").json()["requests"] == [] and rig.qbit.calls == ["stop"]
    rig.qbit.down = False
    rig.turn()
    assert rig.qbit.calls == ["stop", "start"] and not ctx.db.one("SELECT id FROM requests")


def test_cancel_after_a_failed_search_restores_monitoring(rig, admin, monkeypatch):
    from kopyo.net import RemoteError
    first = rig.ask(key=SHOW, seasons=[1])
    rig.turn()
    for e in rig.sonarr.episodes[1]:
        e["monitored"] = e["id"] == 101
    rig.sonarr.items[1]["statistics"] = {"episodeFileCount": 1}
    admin.portal.call(rig.acq.cancel, first)

    async def no(*a):
        raise RemoteError("Sonarr is busy", 503)
    monkeypatch.setattr(rig.acq.arrs["show"], "search", no)
    r = rig.ask(key=SHOW, seasons=[1])
    rig.turn()
    on = lambda: [e["id"] for e in rig.sonarr.episodes[1] if e["monitored"]]
    assert on() == [101, 102, 103] and rig.get(r["id"])["state"] == "new"
    admin.delete(f"/api/requests/{r['id']}")
    assert on() == [101]


def test_slow_copy_goes_on_by_itself_and_stops_with_the_job(rig, admin, clip, monkeypatch):
    from kopyo.adm import library as lib
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    go, real = threading.Event(), lib.place

    def slow(*a):
        go.wait(20)
        monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("no links")))
        return real(*a)
    monkeypatch.setattr(lib, "place", slow)
    wait = asyncio.wait
    monkeypatch.setattr(asyncio, "wait", lambda t, timeout=None, **k: wait(t, timeout=0.1 if timeout == 45 else timeout, **k))
    assert rig.bring(clip, "The Long Test (2014)/x.mkv")["state"] == "importing"
    assert "still being copied" in rig.mcp("complete_request", summary="ok")
    admin.delete(f"/api/requests/{r['id']}")
    go.set()
    task = next(iter(rig.acq.adm.mcp.imports.values()))
    for _ in range(100):
        if task.done():
            break
        time.sleep(0.05)
    folder = f"{rig.root}/movies/The Long Test (2014)"
    assert task.done() and task.exception() and (not os.path.exists(folder) or os.listdir(folder) == [])


def test_cancel_during_a_poll_still_cleans_up(rig, admin):
    """The poll's answer must not overwrite the clean-up that a cancel asked for."""
    from kopyo.adm.config import Machine
    m = Machine(name="box", host="h", username="root", host_key="ssh-ed25519 " + "A" * 68)
    db, jobs = rig.acq.adm.db, rig.jobs
    jobs.st.store.config.machines.append(m)
    jobs.st.store.config.agent.default_runner = m.id
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    jid = rig.get(r["id"])["jobs"][0]
    db.update(jid, state="working", runner=m.id, started=time.time())
    db.set_runtime(jid, {"pid": 5, "turn": 1, "dir": "/x"})

    async def poll(_m, rt):
        await jobs.finish(jid, "cancelled")
        return dict(rt) | {"offset": 9}, None
    jobs.ssh.poll = poll
    admin.portal.call(jobs._check_ssh, db.request(jid))
    assert "cleanup_after" in db.runtime(jid) and db.runtime(jid)["offset"] == 9


def test_agents_arguments_are_checked(rig, admin):
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    token = rig.tele.created[-1]["mcp_servers"][0]["token"]
    for size in (-5, 0, "7", True, 1.5):
        q = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "start_upload", "arguments": {"filename": "a.mkv", "size_bytes": size}}}
        assert "size_bytes" in admin.post("/mcp", json=q, headers={"Authorization": f"Bearer {token}"}).json()["error"]["message"]
    assert not rig.acq.adm.db.q("SELECT * FROM uploads")


def test_import_cut_off_by_a_crash_is_recognised(rig, admin, clip, monkeypatch):
    from kopyo.adm import library as lib
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    db, real, path = rig.acq.adm.db, lib.place, "The Long Test (2014)/x.mkv"

    def crash(src, root, *a):
        real(src, root, *a)
        raise lib.LibraryError("power cut")
    monkeypatch.setattr(lib, "place", crash)
    assert rig.bring(clip, path) == "power cut" and not db.imports(rig.get(r["id"])["jobs"][0])
    monkeypatch.setattr(lib, "place", real)
    uid = db.one("SELECT id FROM uploads")["id"]
    assert rig.mcp("import_media", upload_id=uid, path=path)["imported"] == path
    assert len(db.imports(rig.get(r["id"])["jobs"][0])) == 1


def test_import_removes_only_its_own_cut_off_copy(tmp_path):
    from kopyo.adm.library import was_placed, which
    lib, src = tmp_path / "lib", tmp_path / "s"
    (lib / "A").mkdir(parents=True)
    src.write_bytes(b"x" * 3_000_000 + b"end")
    dest = lib / "A/a.mkv"
    for there, ours, whole, stays in ((b"x" * 3_000_000 + b"end", False, True, True), (b"x" * 2_000_000, True, False, False),
                                      (b"x" * 2_000_000, False, False, True), (b"y" * 2_000_000, True, False, True),
                                      (b"x" * 3_000_009, True, False, True)):
        dest.write_bytes(there)
        assert was_placed(src, lib, "A/a.mkv", which(os.stat(dest)) if ours else "") is whole and dest.exists() is stays


def test_place_says_which_file_it_made_before_it_copies(tmp_path, monkeypatch):
    from kopyo.adm import library as mod
    lib, src, seen = tmp_path / "lib", tmp_path / "s", []
    (lib / "A").mkdir(parents=True)
    src.write_bytes(b"new")

    def cannot(*a, **k):
        raise OSError("not here")
    monkeypatch.setattr(os, "link", cannot)
    monkeypatch.setattr(mod.files, "rename_new", cannot)
    dest = lib / "A/a.mkv"
    place(src, lib, "movies", "A/a.mkv", made=lambda w: seen.append((w, dest.stat().st_size)))
    assert seen == [(mod.which(dest.stat()), 0)] and dest.read_bytes() == b"new"


def test_a_file_that_was_there_first_survives_every_retry(rig, admin):
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    folder = f"{rig.root}/movies/The Long Test (2014)"
    os.makedirs(folder)
    line = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n\n"
    with open(f"{folder}/x.en.srt", "wb") as f:
        f.write(line)
    up = rig.mcp("start_upload", filename="x.en.srt", size_bytes=len(line) * 2)
    tok = up["command"].split("Bearer ")[1].split("'")[0]
    assert admin.put(f"/upload/{up['upload_id']}", content=line * 2, headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    for _ in range(3):
        assert "already exists" in rig.mcp("import_media", upload_id=up["upload_id"], path="The Long Test (2014)/x.en.srt")
        with open(f"{folder}/x.en.srt", "rb") as f:
            assert f.read() == line


def test_upload_stays_locked_while_the_disk_hangs(rig, admin, monkeypatch):
    """A retry must not open the file again while the old write can still land in it."""
    from kopyo.adm import api
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    up = rig.mcp("start_upload", filename="a.mkv", size_bytes=6)
    url, auth = f"/upload/{up['upload_id']}", {"Authorization": "Bearer " + up["command"].split("Bearer ")[1].split("'")[0]}
    go, real = threading.Event(), api.start_at

    class Stuck:
        def __init__(self, f):
            self.f = f

        def __getattr__(self, name):
            return getattr(self.f, name)

        def write(self, data):
            go.wait(20)
            return self.f.write(data)
    monkeypatch.setattr(api, "start_at", lambda *a: Stuck(real(*a)))
    monkeypatch.setattr(api, "DISK_S", 0.2)
    assert admin.put(url, content=b"abc", headers=auth).status_code == 503
    monkeypatch.setattr(api, "start_at", real)
    monkeypatch.setattr(api, "DISK_S", 60)
    assert admin.put(url, content=b"abcdef", headers=auth).status_code == 409
    go.set()
    for _ in range(100):
        if not rig.acq.adm.ending:
            break
        time.sleep(0.02)
    assert rig.jobs.staged(up["upload_id"]).read_bytes() == b"abc"
    have = admin.get(url, headers=auth).json()["received_bytes"]
    assert have == 3 == rig.mcp("upload_status", upload_id=up["upload_id"])["received_bytes"]
    r = admin.put(url, content=b"abcdef"[have:], headers=auth | {"Content-Range": f"bytes {have}-5/6"})
    assert r.json()["state"] == "complete" and rig.jobs.staged(up["upload_id"]).read_bytes() == b"abcdef"


def test_shutdown_gives_up_on_a_copy_that_hangs(rig, admin, clip, monkeypatch):
    from kopyo.adm import library as lib
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    go, mcp, wait = threading.Event(), rig.acq.adm.mcp, asyncio.wait
    monkeypatch.setattr(lib, "place", lambda *a: go.wait(20) and None)
    monkeypatch.setattr(asyncio, "wait", lambda t, timeout=None, **k: wait(t, timeout=0.1 if timeout in (45, 15) else timeout, **k))
    assert rig.bring(clip, "The Long Test (2014)/x.mkv")["state"] == "importing"
    began = time.monotonic()
    admin.portal.call(mcp.stop)
    assert time.monotonic() - began < 5 and all(t.cancelled() for t in mcp.imports.values())
    go.set()
    u = rig.acq.adm.db.one("SELECT * FROM uploads")
    assert u["state"] == "complete" and rig.jobs.staged(u["id"]).exists()


def test_shutdown_waits_for_copies(rig, admin, clip, monkeypatch):
    from kopyo.adm import library as lib
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    real, mcp = lib.place, rig.acq.adm.mcp

    def slow(*a):
        time.sleep(1)
        return real(*a)
    monkeypatch.setattr(lib, "place", slow)
    wait = asyncio.wait
    monkeypatch.setattr(asyncio, "wait", lambda t, timeout=None, **k: wait(t, timeout=0.1 if timeout == 45 else timeout, **k))
    assert rig.bring(clip, "The Long Test (2014)/x.mkv")["state"] == "importing"
    admin.portal.call(mcp.stop)
    u = rig.acq.adm.db.one("SELECT * FROM uploads")
    folder = f"{rig.root}/movies/The Long Test (2014)"
    assert all(t.done() for t in mcp.imports.values()) and u["state"] == "complete" and rig.jobs.staged(u["id"]).exists()
    assert not os.path.exists(folder) or os.listdir(folder) == []


def test_huge_answer_from_telerouter(rig, admin, world):
    world.hosts["tele.lan"] = lambda q: httpx.Response(200, content=b"[" + b"1," * 3_000_000)
    r = admin.post("/api/admin/adm/test").json()
    assert not r["ok"] and "too large" in r["message"]


def test_adm_activity(rig, admin, member):
    r = rig.ask()
    rig.turn()
    admin.post(f"/api/admin/requests/{r['id']}/adm")
    rig.work()
    rig.mcp("report_progress", stage="downloading", percent=43, message="private agent details")
    path = "/api/adm/activity"
    assert member.get(path).json() == []
    assert admin.get(path).json() == [{"id": rig.get(r["id"])["jobs"][0], "finished": False,
                                      "text": "ADM · Downloading 40% · The Long Test"}]
    up = rig.mcp("start_upload", filename="private.mkv", size_bytes=1000)
    rig.acq.adm.db.set_upload(up["upload_id"], received=543)
    assert admin.get(path).json()[0]["text"] == "ADM · Uploading 50% · The Long Test"
    rig.mcp("fail_request", reason="private reason")
    assert admin.get(path).json()[0]["finished"]
