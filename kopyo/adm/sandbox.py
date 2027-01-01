"""One ACP connection owns one disposable Hermes process. Closing it releases the sandbox."""
import asyncio
import contextlib
import json
import os
from pathlib import Path

RUNNER = "builtin-hermes"
MODEL = "abliterator:deepseek-v4.1-flash-abliterated"
BASE = "http://127.0.0.1:8460"


class Acp:
    def __init__(self, data_dir):
        self.path = Path(os.getenv("KOPYO_HERMES_DIR") or data_dir) / "hermes.sock"
        self.seq = 0
        self.writer = None
        self.turn = None
        self.activity = 0
        self.session = None

    async def write(self, **msg):
        self.writer.write(json.dumps({"jsonrpc": "2.0", **msg}).encode() + b"\n")
        await self.writer.drain()

    async def call(self, method, **params):
        self.seq += 1
        await self.write(id=self.seq, method=method, params=params)
        while line := await self.reader.readline():
            try:
                msg = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(msg, dict):
                continue
            if "method" not in msg:
                if msg.get("id") != self.seq or "error" in msg:
                    raise RuntimeError(f"Hermes rejected {method}")
                return msg["result"]
            if msg["method"] == "session/update":
                update = msg.get("params", {}).get("update", {})
                if update.get("sessionUpdate") in ("tool_call", "tool_call_update", "agent_message_chunk", "agent_thought_chunk"):
                    self.activity += 1
            elif msg["method"] == "session/request_permission":
                options = msg.get("params", {}).get("options", [])
                option = next((o.get("optionId") for kind in ("allow_once", "allow_always")
                               for o in options if o.get("kind") == kind), None)
                outcome = {"outcome": "selected", "optionId": option} if option else {"outcome": "cancelled"}
                await self.write(id=msg["id"], result={"outcome": outcome})
                self.activity += 1
            elif "id" in msg:
                await self.write(id=msg["id"], error={"code": -32601, "message": "Unsupported client operation"})
        raise ConnectionError("Hermes disconnected")

    async def prompt(self, text, token=None):
        if token:
            async with asyncio.timeout(100):
                self.reader, self.writer = await asyncio.open_unix_connection(self.path, limit=8 << 20)
                await self.call("initialize", protocolVersion=1, clientCapabilities={})
                server = {"name": "adm", "type": "http", "url": BASE + "/mcp",
                          "headers": [{"name": "Authorization", "value": "Bearer " + token}]}
                result = await self.call("session/new", cwd="/work", mcpServers=[server])
                self.session = result["sessionId"]
        return await self.call("session/prompt", sessionId=self.session, prompt=[{"type": "text", "text": text}])

    def send(self, text, token=None):
        self.turn = asyncio.create_task(self.prompt(text, token))

    async def close(self):
        if self.turn:
            self.turn.cancel()
            await asyncio.gather(self.turn, return_exceptions=True)
        if self.writer:
            self.writer.close()
            with contextlib.suppress(OSError, TimeoutError):
                await asyncio.wait_for(self.writer.wait_closed(), 1)
            self.writer = None
        self.turn = None


HINT = """
You are running in a disposable sandbox. Work in /work. Public HTTPS via HTTPS_PROXY only.
Use the installed Chromium (agent-browser), ffmpeg, requests, yt-dlp and faster_whisper with
WhisperModel('/opt/whisper', device='cpu', compute_type='int8'). No installations needed.
Aim for ten minutes total. Switch unproductive searches after two minutes. For dubs prefer audio-only transfers and bounded
parallel segment downloads in original order. Verify every segment. Report meaningful progress.
"""
