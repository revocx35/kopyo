"""Standalone Python helper run inside the agent's job folder. Only processes explicitly mapped downloads."""

import hashlib
import http.client
import json
import os
import secrets
import ssl
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit


class Backoff(Exception):
    pass


class Retry(Exception):
    pass


def request(base, ca, token, path, body):
    url = urlsplit(base)
    if url.scheme == "https":
        context = ssl.create_default_context()
        if ca:
            context.load_verify_locations(cadata=ca)
        conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=120, context=context)
    elif url.scheme == "http" and url.hostname == "127.0.0.1":
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=120)
    else:
        raise ValueError("Use HTTPS or the local tunnel")
    headers = {"Authorization": "Bearer " + token}
    method = "POST" if isinstance(body, dict) else "PUT"
    if method == "POST":
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    else:
        size = os.fstat(body.fileno()).st_size
        headers["Content-Length"] = str(size - body.tell())
        if body.tell():
            headers["Content-Range"] = f"bytes {body.tell()}-{size - 1}/{size}"
    try:
        conn.request(method, url.path.rstrip("/") + path, body, headers)
        response = conn.getresponse()
        if response.status == 401:
            raise PermissionError("job ended or worker replaced")
        if response.status != 200:
            raise Retry(f"HTTP {response.status}")
        return json.loads(response.read(2**20))
    finally:
        conn.close()


def ready(item):
    # A sparse/preallocated file can already have its final length. Require a completion
    # marker produced by the downloader or an atomic rename from a temporary filename.
    path = Path(item["path"]).resolve()
    marker = Path(item["ready"]).resolve()
    root = Path.cwd().resolve()
    if any(not p.is_relative_to(root) or ".adm" in p.relative_to(root).parts for p in (path, marker)):
        raise ValueError("use files in the job folder")
    if marker.is_file() and path.is_file() and path.stat().st_size > 0:
        return path


def fingerprint(src, item):
    st = src.stat()
    identity = (str(src), st.st_size, st.st_mtime_ns, item["stream"])
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def mappings():
    try:
        items = json.loads(Path("downloads.json").read_text())
    except (OSError, ValueError):
        return {}
    return items if isinstance(items, dict) else {}


def repeated_timestamps(lines):
    """Only rebuild a fixed packet clock with repeated timestamps and no other discontinuities."""
    previous = step = None
    repeats = count = 0
    for line in lines:
        try:
            pts, duration = map(int, line.strip().split(b","))
        except ValueError:
            return False
        if duration <= 0 or (step is not None and duration != step):
            return False
        if previous is not None:
            if pts - previous not in (0, step):
                return False
            repeats += pts == previous
        previous, step = pts, duration
        count += 1
    return 3 <= repeats < count * .05


def repair_clock(audio):
    # HLS concatenation can give two different audio packets the same presentation
    # timestamp. Keep every packet and the source codec, correcting only the clock.
    with tempfile.TemporaryFile() as packets:
        subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=pts,duration",
                        "-of", "csv=p=0", str(audio)], stdout=packets, check=True, timeout=120)
        packets.seek(0)
        if repeated_timestamps(packets):
            fixed = audio.with_suffix(".fixed.mka")
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(audio), "-map", "0:a:0", "-c:a", "copy",
                            "-bsf:a", "setts=ts=N*DURATION", str(fixed)], check=True, timeout=180)
            fixed.replace(audio)


def process(mid, item, call, upload, work):
    src = ready(item)
    if not src:
        return
    state = work / f"{mid}-{fingerprint(src, item)}.upload"
    if state.is_symlink():
        raise ValueError("invalid upload record")
    if state.exists():
        uid = state.read_text()
    else:
        stream = int(item["stream"])
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            audio = Path(tmp) / f"{mid}.mka"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
                            "-format_whitelist", "matroska,webm,mov,mp4,avi,mpegts,mpeg,asf,ogg,aac,ac3,eac3,dts,mp3,flac,wav,adts",
                            "-i", "file:" + str(src), "-map", f"0:{stream}", "-vn", "-sn", "-dn", "-c:a", "copy",
                            "-f", "matroska", str(audio)], check=True, timeout=1800, stderr=subprocess.DEVNULL)
            repair_clock(audio)
            key = "adu_" + secrets.token_urlsafe(32)
            u = call("start_upload", filename=audio.name, size_bytes=audio.stat().st_size,
                     upload_digest=hashlib.sha256(key.encode()).hexdigest())
            uid = u["upload_id"]
            with audio.open("rb") as f:
                for attempt in range(4):
                    try:
                        if upload(uid, key, f)["state"] == "complete":
                            break
                    except PermissionError:
                        raise
                    except (Retry, OSError, http.client.HTTPException):
                        time.sleep(2 ** attempt)
                    status = call("upload_status", upload_id=uid)
                    if status["state"] == "complete":
                        break
                    f.seek(status["received_bytes"])
                else:
                    raise ValueError("upload interrupted, resume manually")
            with state.open("x") as saved:
                saved.write(uid)
    return bool(call("import_dub", upload_id=uid, media_id=mid, background=True).get("imported"))


def main(base, ca, targets, token):
    os.umask(0o077)
    work = Path(".dub-work")
    work.mkdir(exist_ok=True)
    if work.is_symlink():
        raise ValueError("invalid work folder")

    def call(name, **args):
        data = request(base, ca, token, "/mcp", {"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                                                "params": {"name": name, "arguments": args}})
        result = data["result"]
        if result["isError"]:
            note = result["content"][0]["text"]
            delay = result.get("_meta", {}).get("retry_after")
            if delay:
                raise Backoff(delay)
            raise ValueError(note)
        return result["structuredContent"]

    def upload(uid, key, f):
        return request(base, ca, key, "/upload/" + uid, f)

    active, attempts, failed, wake, syncing = {}, {}, {}, {}, set()
    failures = {}
    check_at = 0
    pending = list(targets)
    deadline = time.monotonic() + 86400
    with ThreadPoolExecutor(max_workers=3) as pool:
        while pending and time.monotonic() < deadline:
            for mid, (task, version) in list(active.items()):
                if not task.done():
                    continue
                del active[mid]
                syncing.discard(mid)
                try:
                    if task.result():
                        print(mid, "imported", flush=True)
                        pending.remove(mid)
                    else:
                        syncing.add(mid)
                    attempts[mid] = 0
                except PermissionError:
                    return
                except Backoff as exc:
                    delay = exc.args[0]
                    print(mid, "server requested retry in", delay, "seconds", flush=True)
                    wake[mid] = time.monotonic() + delay
                except (Retry, OSError, http.client.HTTPException) as exc:
                    attempts[mid] = attempts.get(mid, 0) + 1
                    delay = min(120, 2 ** min(attempts[mid], 7))
                    print(mid, type(exc).__name__, "retry in", delay, "seconds", flush=True)
                    wake[mid] = time.monotonic() + delay
                except (ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
                    print(mid, str(exc) if isinstance(exc, ValueError) else type(exc).__name__, flush=True)
                    failed[mid] = version
                    failures[mid] = failures.get(mid, 0) + 1
                    if failures[mid] >= 2:
                        print(mid, "two sources failed, continuing with the remaining targets", flush=True)
                        pending.remove(mid)
            if not pending:
                break
            if time.monotonic() >= check_at:
                try:
                    imported = call("worker_alive")["imported"]
                    pending = [mid for mid in pending if mid in active or mid not in imported]
                    syncing.intersection_update(pending)
                except PermissionError:
                    return
                except (Retry, OSError, http.client.HTTPException):
                    pass
                check_at = time.monotonic() + 30
            items = mappings()
            for mid in pending:
                if mid in active or time.monotonic() < wake.get(mid, 0):
                    continue
                if len(active) >= 3:
                    break
                if mid not in syncing and mid != pending[0] and len(active.keys() | syncing) >= 3:
                    continue
                item = items.get(str(mid))
                if not item:
                    syncing.discard(mid)
                    continue
                try:
                    src = ready(item)
                    if not src:
                        syncing.discard(mid)
                        continue
                    version = fingerprint(src, item)
                except (KeyError, TypeError, ValueError, OSError, RuntimeError):
                    continue
                if failed.get(mid) == version:
                    continue
                active[mid] = pool.submit(process, mid, item, call, upload, work), version
            time.sleep(3)


def bootstrap(base, ca, targets):
    """The agent registers only a digest. The local bearer never appears in a tool result."""
    digest = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    return f"""import hashlib, ssl, urllib.request, pathlib
base, ca = {base!r}, {ca!r}
ctx = ssl.create_default_context()
if ca: ctx.load_verify_locations(cadata=ca)
keyfile = pathlib.Path('.dub-key')
key = keyfile.read_text().strip()
keyfile.unlink()
req = urllib.request.Request(base+'/mcp', data=b'{{"jsonrpc":"2.0","method":"dub/worker","id":1}}',
    headers={{'Authorization':'Bearer '+key,'Content-Type':'application/json'}})
class Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*a): return None
with urllib.request.build_opener(urllib.request.ProxyHandler({{}}), Direct, urllib.request.HTTPSHandler(context=ctx)).open(req,timeout=20) as r:
    src = r.read(65536)
if hashlib.sha256(src).hexdigest() != {digest!r}: raise SystemExit('worker version changed')
exec(src)
main(base, ca, {targets!r}, key)"""
