"""Host-side launcher. Only the ADM control socket can create a sandbox, with fixed Docker arguments."""
import asyncio
import contextlib
import ipaddress
import os
import secrets
import signal
import socket
import stat
import tempfile
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from workspace import clean_orphans, workspace

DATA = Path(os.environ.get("ADM_DATA", "/var/lib/kopyo-hermes"))
PRIVATE = DATA.parent / "kopyo-jobs"
MODEL = "deepseek-v4.1-flash-abliterated"
slots = asyncio.Semaphore(1)
connections = asyncio.Semaphore(96)


async def copy(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def relay(a, b, c, d):
    tasks = [asyncio.create_task(copy(a, d)), asyncio.create_task(copy(c, b))]
    try:
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if pending:
            await asyncio.wait(pending, timeout=3)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        b.close()
        d.close()


async def connect(reader, writer, adm=False):
    if connections.locked():
        writer.close()
        return
    async with connections:
        await tunnel(reader, writer, adm)


async def tunnel(reader, writer, adm):
    try:
        async with asyncio.timeout(15):
            if adm:
                # Never let a writable socket directory redirect a privileged connect via a symlink.
                fd = os.open(DATA / "agent/adm.sock", os.O_PATH | os.O_NOFOLLOW)
                try:
                    if not stat.S_ISSOCK(os.fstat(fd).st_mode):
                        return
                    upstream = await asyncio.open_unix_connection(f"/proc/self/fd/{fd}")
                finally:
                    os.close(fd)
            else:
                request = await reader.readuntil(b"\r\n\r\n")
                method, target, _ = request.split(b"\r\n")[0].decode("ascii").split()
                name, port = target.rsplit(":", 1)
                if method != "CONNECT" or port != "443" or not name or "\0" in name:
                    return
                # Pin a public IPv4 address through connect, including for numeric and rebinding hosts.
                records = await asyncio.get_running_loop().getaddrinfo(name, 443, family=socket.AF_INET,
                                                                       type=socket.SOCK_STREAM)
                host = records[0][4][0]
                ip = ipaddress.ip_address(host)
                if not ip.is_global or ip.is_multicast or ip.is_reserved:
                    return
                upstream = await asyncio.open_connection(host, int(port))
        if not adm:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await relay(reader, writer, *upstream)
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        writer.close()


async def completion(request):
    quota = request.app[QUOTA]
    if quota[0] <= 0 or quota[1] >= 3:
        raise web.HTTPTooManyRequests()
    quota[0] -= 1
    quota[1] += 1
    try:
        try:
            return await forward(request)
        except (ClientError, TimeoutError, ConnectionResetError):
            raise web.HTTPBadGateway() from None
    finally:
        quota[1] -= 1


QUOTA = web.AppKey("quota", list)
CLIENT = web.AppKey("client", ClientSession)


async def forward(request):
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest() from None
    if not isinstance(body, dict) or body.get("model") != MODEL:
        raise web.HTTPBadRequest()
    headers = {"Authorization": "Bearer " + os.environ["ABLITERATOR_API_KEY"]}
    async with request.app[CLIENT].post("https://abliterator.ai/v1/chat/completions", json=body, headers=headers,
                               allow_redirects=False) as result:
        out = web.StreamResponse(status=result.status, headers={"Content-Type": result.headers.get("Content-Type", "")})
        if "Retry-After" in result.headers:
            out.headers["Retry-After"] = result.headers["Retry-After"]
        await out.prepare(request)
        async for chunk in result.content.iter_any():
            await out.write(chunk)
        return out


async def launch(reader, writer):
    if slots.locked():
        writer.close()
        return
    name = "kopyo-job-" + secrets.token_hex(10)
    try:
        await run_job(reader, writer, name)
    finally:
        writer.close()


async def run_job(reader, writer, name):
    async with slots, contextlib.AsyncExitStack() as stack:
        work = stack.enter_context(workspace())
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=PRIVATE, prefix="adm-")))
        directory.chmod(0o711)
        for key, handler in (("adm", lambda r, w: connect(r, w, True)), ("web", connect)):
            await stack.enter_async_context(await asyncio.start_unix_server(handler, directory / key))
        app = web.Application(client_max_size=8 << 20)
        app[QUOTA] = [500, 0]
        timeout = ClientTimeout(total=None, sock_connect=15, sock_read=180)
        app[CLIENT] = await stack.enter_async_context(ClientSession(timeout=timeout))
        app.router.add_post("/v1/chat/completions", completion)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
        await runner.setup()
        stack.push_async_callback(runner.cleanup)
        await web.UnixSite(runner, str(directory / "provider")).start()
        for key in ("adm", "web", "provider"):
            (directory / key).chmod(0o666)
        proc = await asyncio.create_subprocess_exec(
            "docker", "run", "--rm", "--init", "--pull=never", "--name", name, "-i", "--network=none",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=11001:11001", "--label=kopyo.hermes=job", "--read-only",
            "--pids-limit=384", "--memory=5g", "--memory-swap=5g", "--cpus=3", "--shm-size=256m",
            "-v", f"{work}:/work:rw", "--env=HERMES_HOME=/state/.hermes",
            "--tmpfs=/state:uid=11001,gid=11001,size=512m", "--tmpfs=/tmp:size=512m",
            "-v", f"{directory}:/links:ro", "--log-driver=none", "kopyo-hermes:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            async with asyncio.timeout(86400):
                await relay(reader, writer, proc.stdout, proc.stdin)
        finally:
            if proc.returncode:
                print(f"Hermes container ended with status {proc.returncode}", flush=True)
            for _ in range(8):
                await remove_job(name)
                try:
                    await asyncio.wait_for(proc.wait(), 2)
                    break
                except TimeoutError:
                    continue
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
                await remove_job(name)


async def remove_job(name):
    proc = await asyncio.create_subprocess_exec("docker", "rm", "-f", name, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.DEVNULL)
    try:
        await asyncio.wait_for(proc.wait(), 10)
    except TimeoutError:
        proc.kill()
        await proc.wait()


async def main():
    if not os.environ.get("ABLITERATOR_API_KEY"):
        raise SystemExit("Missing provider key")
    PRIVATE.mkdir(mode=0o700, exist_ok=True)
    DATA.mkdir(mode=0o755, exist_ok=True)
    (DATA / "agent").mkdir(mode=0o700, exist_ok=True)
    os.chown(DATA / "agent", 1000, 1000)
    check = await asyncio.create_subprocess_exec("docker", "ps", "-aq", "--filter", "label=kopyo.hermes=job",
                                                 stdout=asyncio.subprocess.PIPE)
    ids, _ = await check.communicate()
    if check.returncode:
        raise SystemExit("Docker unavailable")
    for cid in ids.decode().split():
        await remove_job(cid)
    await asyncio.to_thread(clean_orphans)
    for directory in PRIVATE.glob("adm-*"):
        if directory.is_dir():
            for child in directory.iterdir():
                if child.is_socket() or child.name == "ca.pem":
                    child.unlink()
            directory.rmdir()
    path = DATA / "hermes.sock"
    path.unlink(missing_ok=True)
    async with await asyncio.start_unix_server(launch, path):
        path.chmod(0o600)
        os.chown(path, 1000, 1000)
        stop = asyncio.Event()
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
        await stop.wait()


if __name__ == "__main__":
    asyncio.run(main())
