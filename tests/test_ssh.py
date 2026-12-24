"""ADM's SSH runner, taken over from the stand-alone project's tests."""
import json

import pytest

from kopyo.adm import sshrun
from kopyo.adm.config import Machine

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"


def test_render_both_stream_formats():
    claude = [{"type": "system", "subtype": "init", "session_id": "abc", "model": "claude-sonnet-5-5"},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "Looking for it."},
                                                            {"type": "tool_use", "name": "mcp__adm__list_library",
                                                             "input": {"path": ""}}]}},
              {"type": "result", "subtype": "success", "result": "Imported.", "session_id": "abc"}]
    hermes = [{"type": "text", "text": "Searching"}, {"type": "tool_use", "name": "terminal", "preview": "curl ..."},
              {"type": "result", "session_id": "h1", "text": "Done", "exit_code": 0}]
    lines = [x for ev in claude + hermes for x in sshrun.render(ev)]
    assert "Looking for it." in lines and any("mcp__adm__list_library" in x for x in lines)
    assert any(x.startswith("→ terminal") for x in lines) and "Done" in lines and "Imported." in lines
    assert sshrun.fingerprint(KEY).startswith("SHA256:")


def test_machine_model_validation():
    m = Machine(name="x", host="h", username="root", models=["a", "", "b"], folder="~/jobs/")
    assert m.models == ["a", "b"] and m.folder == "~/jobs"
    assert json.loads(m.model_dump_json())["kind"] == "claude"


def test_hermes_provider_model_split():
    m = Machine(name="x", host="h", username="root", kind="hermes", hermes_provider="deepseek",
                hermes_providers=["deepseek", "copilot"])
    assert m.split_model("copilot:gpt-5.4") == ("copilot", "gpt-5.4")
    assert m.split_model("gpt-5.4") == ("deepseek", "gpt-5.4")              # the machine's provider setting
    assert m.split_model("ollama:qwen3:8b") == ("deepseek", "ollama:qwen3:8b")   # unknown prefix: a model name
    assert m.split_model("") == ("deepseek", "")
    c = Machine(name="x", host="h", username="root", kind="claude", hermes_providers=["copilot"])
    assert c.split_model("copilot:x") == ("", "copilot:x")


def test_claude_model_order():
    names = ["claude-opus-4-20250514", "claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2",
             "claude-haiku-5-5", "claude-opus-4-8", "claude-sonnet-5-5[1m]"]
    out = sorted(names, key=sshrun.claude_model_key)
    assert out[:3] == ["claude-opus-5-5", "claude-sonnet-5-5", "claude-sonnet-5-5[1m]"]
    assert out.index("claude-opus-4-8") < out.index("claude-opus-4-20250514")


async def test_claude_discovery_parses_and_filters(tmp_path):
    r = sshrun.SshRunner(str(tmp_path), 1)
    m = Machine(name="x", host="h", username="root", kind="claude")

    async def sh(mm, cmd, input=None, timeout=30):
        return 0, "claude-opus-5-5\nclaude-haiku-3-55\nclaude-opus-4-20250514\nclaude-sonnet-5-5\nADM-DEFAULT sonnet\n", ""
    r.sh = sh
    d = await r.models(m)
    assert d["models"] == ["opus", "sonnet", "haiku", "claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-4-20250514"]
    assert d["agent_default"] == "sonnet"


async def test_hermes_discovery_parses_the_console_output(tmp_path):
    r = sshrun.SshRunner(str(tmp_path), 1)
    m = Machine(name="x", host="h", username="root", kind="hermes")
    payload = {"provider": "deepseek", "model": "deepseek-flash",
               "providers": [{"slug": "deepseek", "models": ["deepseek-flash"]}, {"slug": "copilot", "models": ["gpt-5.4"]}]}

    async def sh(mm, cmd, input=None, timeout=30):
        assert "--run-module code" in cmd and input.startswith("exec(")
        return 0, ">>> ADM-MODELS " + json.dumps(payload) + "\n>>> \n", ""
    r.sh = sh
    d = await r.models(m)
    assert d == {"models": ["deepseek:deepseek-flash", "copilot:gpt-5.4"], "providers": ["deepseek", "copilot"],
                 "agent_default": "deepseek:deepseek-flash"}


async def test_hermes_launch_line_uses_provider_and_model(tmp_path):
    r = sshrun.SshRunner(str(tmp_path), 1)
    m = Machine(name="x", host="h", username="root", kind="hermes", hermes_provider="deepseek",
                hermes_providers=["deepseek", "copilot"])
    written = {}

    class C:
        home = "/root"

        async def get(self, mm):
            return None
    r.conns[m.id] = C()

    async def sh(mm, cmd, input=None, timeout=30):
        if cmd.startswith("umask 077; cat >"):
            written[cmd.split("> ")[1].split(".tmp")[0].strip("'")] = input
            return 0, "", ""
        if "kill -0" in cmd:
            return 0, "", ""                       # no turn of this job running yet
        if "setsid -f" in cmd:
            assert ">/dev/null 2>&1 < /dev/null" in cmd and "&" not in cmd.replace("2>&1", "").replace("&&", "")
            return 0, "4242\n", ""
        if "import yaml" in cmd:
            return 0, "python3\n", ""
        if "HERMES_HOME:-" in cmd:
            return 0, "/root/.hermes", ""
        if ".adm-home.py" in cmd and "rm -f" not in cmd:
            payload = json.loads(input)
            assert payload["src"] == "/root/.hermes" and payload["dst"].endswith("/.adm/hermes-home")
            assert payload["url"] == "http://127.0.0.1:47910/mcp" and payload["token"] == "adj_x"
            return 0, "ok\n", ""
        return 0, "", ""
    r.sh = sh
    rt = await r.start_turn(m, "r_0123456789", {}, "find it", "adj_x", "copilot:gpt-5.4")
    script = written["/root/kopyo-jobs/r_0123456789/.adm/run-1.sh"]
    assert "--model gpt-5.4 --provider copilot" in script and rt["pid"] == 4242
    rt["session"] = "h-1"                       # reported by Hermes' result event, read by poll()
    await r.start_turn(m, "r_0123456789", rt, "go on", "", "gpt-5.4")
    assert "--model gpt-5.4 --provider deepseek" in written["/root/kopyo-jobs/r_0123456789/.adm/run-2.sh"]
    assert "--resume h-1" in written["/root/kopyo-jobs/r_0123456789/.adm/run-2.sh"]


async def test_a_turn_that_is_already_running_is_adopted(tmp_path):
    r = sshrun.SshRunner(str(tmp_path), 1)
    m = Machine(name="x", host="h", username="root", kind="claude")
    cmds = []

    class C:
        home = "/root"

        async def get(self, mm):
            return None
    r.conns[m.id] = C()

    async def sh(mm, cmd, input=None, timeout=30):
        cmds.append(cmd)
        if "kill -0" in cmd:
            return 0, "777\n", ""                 # the previous start's agent is alive
        return 0, "", ""
    r.sh = sh
    rt = await r.start_turn(m, "r_0123456789", {"turn": 1, "dir": "/root/kopyo-jobs/r_0123456789", "session": "s"}, "go on", "", "")
    assert rt["pid"] == 777 and rt["turn"] == 2
    assert not any("setsid" in c for c in cmds)         # nothing new was started
    # a first turn from an earlier start holds a dead token: it is ended, not adopted
    with pytest.raises(sshrun.SshError):
        await r.start_turn(m, "r_0123456789", {}, "find it", "adj_x", "")
    assert any("kill" in c and "777" in c for c in cmds) and any("setsid" in c for c in cmds)


async def test_launch_lost_answer_reads_the_pid_file(tmp_path):
    r = sshrun.SshRunner(str(tmp_path), 1)
    m = Machine(name="x", host="h", username="root", kind="claude")

    class C:
        home = "/root"

        async def get(self, mm):
            return None
    r.conns[m.id] = C()

    async def sh(mm, cmd, input=None, timeout=30):
        if "kill -0" in cmd:
            return 0, "", ""
        if "setsid -f" in cmd:
            raise sshrun.SshError("x: a command took over 20 s")
        if cmd.startswith("cat ") and "pid-1" in cmd:
            return 0, "4343\n", ""
        return 0, "", ""
    r.sh = sh
    rt = await r.start_turn(m, "r_0123456789", {}, "find it", "adj_x", "")
    assert rt["pid"] == 4343


def test_hermes_home_builder_isolates_the_job(tmp_path):
    """The script ADM runs on the machine: an allowlist of links, never the gateway lock, a private config."""
    import subprocess
    import sys

    import yaml
    src, dst = tmp_path / "hermes", tmp_path / "job" / "hermes-home"
    src.mkdir()
    for f in (".env", "auth.json", "gateway.lock", "gateway.sock", "state.db"):
        (src / f).write_text("x")
    for d in ("skills", "cron", "kanban", "memories", "sessions"):
        (src / d).mkdir()
    (src / "config.yaml").write_text(yaml.safe_dump({
        "model": {"default": "deepseek-flash", "provider": "deepseek"},
        "mcp_servers": {"telerouter": {"url": "http://127.0.0.1:47801/mcp"}},
        "hooks": {"post_llm_call": [{"command": "/x"}]}, "cron": {"catch_up_missed": True},
        "kanban": {"review_dispatch": True}, "gateway": {"unmanaged_idle_exit_seconds": 600}}))
    out = subprocess.run([sys.executable, "-c", sshrun.HERMES_CONFIG_PY], input=json.dumps(
        {"src": str(src), "dst": str(dst), "url": "http://127.0.0.1:47910/mcp", "token": "adj_T"}),
        capture_output=True, text=True, check=False)
    assert out.stdout.strip() == "ok", out.stderr
    names = sorted(p.name for p in dst.iterdir())
    assert names == [".env", "auth.json", "config.yaml", "skills"]          # no gateway.*, state, cron, kanban ...
    cfg = yaml.safe_load((dst / "config.yaml").read_text())
    assert cfg["mcp_servers"] == {"adm": {"url": "http://127.0.0.1:47910/mcp",
                                          "headers": {"Authorization": "Bearer adj_T"}, "timeout": 900}}
    assert "hooks" not in cfg and "cron" not in cfg and "kanban" not in cfg
    assert cfg["model"]["provider"] == "deepseek" and cfg["gateway"]["unmanaged_idle_exit_seconds"] == 60
    assert oct((dst / "config.yaml").stat().st_mode & 0o777) == "0o600"


async def test_stop_also_ends_the_job_gateway_and_leftovers(tmp_path):
    r = sshrun.SshRunner(str(tmp_path), 1)
    got = []

    async def sh(m, cmd, input=None, timeout=30):
        got.append(cmd)
        return 0, "", ""
    r.sh = sh
    await r.stop(Machine(name="x", host="h", username="root"), {"pid": 4242, "dir": "/root/kopyo-jobs/r_0123456789"})
    cmd = got[0]
    assert "kill -TERM -- -4242" in cmd
    assert "grep -qx HERMES_HOME=/root/kopyo-jobs/r_0123456789/.adm/hermes-home" in cmd    # only this job's gateway
    assert "/root/kopyo-jobs/r_0123456789/*" in cmd
    got.clear()
    await r.stop(Machine(name="x", host="h", username="root"), {"pid": 4242, "dir": "/etc"})    # never outside a job dir
    assert "HERMES_HOME" not in got[0] and "/etc" not in got[0]


async def test_a_taken_tunnel_port_is_an_ssh_error(tmp_path, monkeypatch):
    import asyncssh

    from kopyo.adm import sshrun

    class FakeConn:
        closed = False

        async def forward_remote_port(self, *a):
            raise asyncssh.ChannelListenError("Failed to create remote TCP listener")

        def close(self):
            self.closed = True
    fc = FakeConn()

    async def connect(*a, **kw):
        return fc
    monkeypatch.setattr(sshrun.asyncssh, "connect", connect)
    monkeypatch.setattr(sshrun.asyncssh, "import_known_hosts", lambda s: None)
    r = sshrun.SshRunner(str(tmp_path), 8451)
    m = type("M", (), {"id": "x", "name": "box", "host": "h", "port": 22, "username": "u", "host_key": KEY,
                       "tunnel_port": 47910})()
    with pytest.raises(sshrun.SshError, match="47910 on box is already in use"):
        await r._conn(m).get(m)
    assert fc.closed


CODEX = [{"type": "thread.started", "thread_id": "01a2-x"}, {"type": "turn.started"},
         {"type": "item.completed", "item": {"type": "agent_message", "text": "Looking."}},
         {"type": "item.started", "item": {"type": "mcp_tool_call", "server": "adm", "tool": "list_library", "arguments": {"path": ""}}},
         {"type": "item.started", "item": {"type": "command_execution", "command": "curl x -H adu_" + "s" * 43}},
         {"type": "item.completed", "item": {"type": "command_execution", "status": "failed", "exit_code": 1}},
         {"type": "error", "message": "Reconnecting"},
         {"type": "item.completed", "item": {"type": "agent_message", "text": "Imported."}}, {"type": "turn.completed", "usage": {}}]


async def test_codex_turns(tmp_path):
    r = sshrun.SshRunner(str(tmp_path), 1)
    m = Machine(name="x", host="h", username="root", kind="codex", agent_default="gpt-own")
    written, output = {}, []

    async def job_dir(mm, rid):
        return "/root/kopyo-jobs/r_0123456789"

    async def sh(mm, cmd, input=None, timeout=30):
        if cmd.startswith("umask 077; cat >"):
            written[cmd.split("> ")[1].split(".tmp")[0].strip("'").split("/")[-1]] = input
        if "wc -c" in cmd:
            data = output.pop(0)
            return 0, f"ALIVE\n-\n{len(data)}\n{data}", ""
        return 0, "4242\n" if "setsid -f" in cmd else "", ""
    r.sh, r.job_dir = sh, job_dir
    rt = await r.start_turn(m, "r_0123456789", {}, "find it", "adj_secret", "")
    run = written["run-1.sh"]
    assert "codex exec --json --ignore-user-config" in run and "-m gpt-own" in run and "< .adm/prompt-1.txt" in run
    assert 'sandbox_mode="workspace-write"' in run and "adj_secret" not in run and written["token"] == "adj_secret"

    lines = [json.dumps(x) + "\n" for x in CODEX]
    output += ["".join(lines[:8]), lines[8]]                    # the end arrives in a later poll than the answer
    rt, result = await r.poll(m, rt)
    assert result is None and rt["session"] == "01a2-x"
    rt, result = await r.poll(m, rt)
    assert result == {"text": "Imported.", "session": "01a2-x", "error": "", "exit": 0}
    screen = "\n".join(rt["screen"])
    assert "turn 1 (Codex)" in screen and "→ adm.list_library" in screen and "→ shell curl x -H adu_[hidden]" in screen and "✗ Reconnecting" in screen

    rt = await r.start_turn(m, "r_0123456789", rt, "go on", "", "gpt-6-sol")
    assert "codex exec resume 01a2-x --json" in written["run-2.sh"] and "-m gpt-6-sol" in written["run-2.sh"]
    output.append(json.dumps({"type": "turn.failed", "error": {"message": "usage limit"}}) + "\n")
    rt, result = await r.poll(m, rt)
    assert result["error"] == "usage limit" and result["text"] == "" and result["exit"] == 1


async def test_codex_models(tmp_path):
    r = sshrun.SshRunner(str(tmp_path), 1)
    m = Machine(name="x", host="h", username="root", kind="codex")
    answer = ['model = "gpt-a"\n{"models":[{"slug":"gpt-a","visibility":"list"},{"slug":"gpt-hidden","visibility":"hide"}]}']

    async def sh(mm, cmd, input=None, timeout=30):
        return 0, answer[0], ""
    r.sh = sh
    assert await r.models(m) == {"models": ["gpt-a"], "providers": [], "agent_default": "gpt-a"}
    answer[0] = "\nnot json"
    with pytest.raises(sshrun.SshError, match="model list"):
        await r.models(m)
