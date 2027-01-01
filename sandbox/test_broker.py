"""Run with python -m unittest discover -s sandbox in the broker environment."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import broker


class BrokerTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_https_only(self):
        for target in ("127.0.0.1:443", "10.0.0.1:443", "169.254.169.254:443", "8.8.8.8:22", "224.0.0.1:443"):
            reader = asyncio.StreamReader()
            reader.feed_data(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
            with patch("asyncio.open_connection") as connect:
                await broker.tunnel(reader, Mock(), False)
                connect.assert_not_called()

    async def test_reject_other_models(self):
        request = Mock(json=AsyncMock(return_value={"model": "other"}))
        with self.assertRaises(broker.web.HTTPBadRequest):
            await broker.forward(request)

    async def test_agent_socket(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(broker, "DATA", Path(tmp)):
            path = Path(tmp) / "agent"
            path.mkdir()
            peer = asyncio.Event()

            async def accept(r, w):
                peer.set()
                w.close()

            async with await asyncio.start_unix_server(accept, path / "adm.sock"):
                await broker.tunnel(asyncio.StreamReader(), Mock(), True)
                self.assertTrue(peer.is_set())
                os.rename(path / "adm.sock", path / "other")
                (path / "adm.sock").symlink_to(path / "other")
                with patch("asyncio.open_unix_connection") as connect:
                    await broker.tunnel(asyncio.StreamReader(), Mock(), True)
                    connect.assert_not_called()

    async def test_busy(self):
        async with broker.slots:
            writer = Mock()
            await broker.launch(None, writer)
            writer.close.assert_called_once()
