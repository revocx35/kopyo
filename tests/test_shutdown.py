"""The real process: it must end even when a thread hangs in a share for ever."""
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

START = """
import asyncio, threading
import kopyo.__main__ as m
real = m.create_app
def create(settings, files):
    app = real(settings, files)
    class Hang:
        async def start(self):
            asyncio.get_running_loop().run_in_executor(None, threading.Event().wait)
            app.state.ctx.fs_pool.submit(threading.Event().wait)
            print("hanging", flush=True)
        async def stop(self):
            print("stopped", flush=True)
    app.state.ctx.services.append(Hang())
    return app
m.create_app = create
m.main()
"""


def answers(port: str) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", int(port))) == 0


def free_port() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return str(s.getsockname()[1])


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_the_process_ends_although_a_share_hangs(tmp_path, sig):
    (tmp_path / "media").mkdir()
    env = os.environ | {"KOPYO_DATA_DIR": str(tmp_path / "data"), "KOPYO_MEDIA_ROOTS": str(tmp_path / "media"), "KOPYO_BIND": "127.0.0.1",
                        "KOPYO_HTTPS_PORT": free_port(), "KOPYO_INTERNAL_PORT": free_port()}
    log = tmp_path / "log"
    with open(log, "wb") as out:
        p = subprocess.Popen([sys.executable, "-c", START], env=env, stdout=out, stderr=out)
    try:
        until = time.monotonic() + 20
        while not (answers(env["KOPYO_HTTPS_PORT"]) and answers(env["KOPYO_INTERNAL_PORT"])) and time.monotonic() < until and p.poll() is None:
            time.sleep(0.1)
        assert "hanging" in log.read_text() and p.poll() is None, log.read_text()
        p.send_signal(sig)
        p.wait(12)
        assert "stopped" in log.read_text() and "Traceback" not in log.read_text(), log.read_text()
    finally:
        p.kill()
        p.wait()
