"""python -m kopyo"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import traceback

import uvicorn

from . import tls
from .settings import Settings
from .web import create_app


async def serve() -> None:
    settings = Settings.from_env()
    files = tls.ensure(settings.data_dir, settings.tls_names, settings.tls_cert, settings.tls_key)
    app = create_app(settings, files)
    public = uvicorn.Server(uvicorn.Config(
        app, host=settings.bind, port=settings.https_port, ssl_certfile=files.cert, ssl_keyfile=files.key,
        proxy_headers=False, server_header=False, log_level="info", timeout_keep_alive=30, timeout_graceful_shutdown=5, limit_concurrency=400,
        h11_max_incomplete_event_size=64 * 1024))
    # 127.0.0.1 only: reached through Kopyo's own SSH tunnels, by agents that carry a job token
    internal = uvicorn.Server(uvicorn.Config(
        app.state.internal, host="127.0.0.1", port=settings.internal_port, proxy_headers=False, server_header=False, log_level="warning",
        timeout_keep_alive=30, timeout_graceful_shutdown=5, lifespan="off", limit_concurrency=100))
    servers = [public, internal]
    if directory := os.getenv("KOPYO_HERMES_DIR"):
        servers.append(uvicorn.Server(uvicorn.Config(
            app.state.internal, uds=os.path.join(directory, "agent", "adm.sock"), proxy_headers=False,
            server_header=False, log_level="warning", lifespan="off", timeout_keep_alive=30, timeout_graceful_shutdown=5, limit_concurrency=100)))
    await asyncio.gather(*(server.serve() for server in servers))


async def run() -> None:
    """Serve, then leave at once. Everything is stopped and written down by then; what may be left is a thread stuck in a
    share that does not answer, and Python would wait for that for ever."""
    code = 0
    try:
        await serve()
    except (asyncio.CancelledError, KeyboardInterrupt):         # Ctrl+C
        pass
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    except Exception:  # noqa: BLE001 - whatever it was, it is shown and the process ends
        traceback.print_exc()
        code = 1
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    for noisy in ("httpx", "uvicorn.access", "asyncssh"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    asyncio.run(run())


if __name__ == "__main__":
    main()
