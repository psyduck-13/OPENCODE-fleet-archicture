"""Clocked, content-free event capture for standalone workers."""
import json
import contextlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import socket
import threading
import time
import urllib.request
from urllib.parse import urlsplit
import uuid

_lock = threading.Lock()
_path = None
_policy = None


def connect(path, policy):
    global _path, _policy
    _path, _policy = path, policy
    # Preserve a torn record as evidence, but do not join the next record onto it.
    if path.exists() and path.stat().st_size:
        with path.open("rb+") as stream:
            stream.seek(-1, 2)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
                stream.flush()
                emit("journal_gap", reason="partial record before reconnect")


def emit(kind, **data):
    if _path is None:
        return
    with _lock:
        event = dict(version=1, ts=time.time(), mono_ns=time.monotonic_ns(),
                     policy=_policy, type=kind, **data)
        with _path.open("a", encoding="utf8") as stream:
            stream.write(json.dumps(event, separators=(",", ":")) + "\n")


ENDPOINTS = {"i7": "http://10.206.180.162:8000/v1", "i9": "http://10.206.180.49:8000/v1",
             "gpu2": "http://10.206.180.58:8000/v1",
             "asus": "http://127.0.0.1:11434/v1"}


def streamed_bytes(frame):
    """Count only generated text, reasoning and tool arguments; never retain their values."""
    size = 0
    for choice in frame.get("choices", []):
        delta = choice.get("delta") or {}
        parts = [delta.get(key) for key in ("content", "reasoning_content", "reasoning")]
        for call in delta.get("tool_calls") or []:
            parts.extend((call.get("function") or {}).get(key) for key in ("name", "arguments"))
        size += sum(len(part.encode()) for part in parts if isinstance(part, str))
    return size


@contextlib.contextmanager
def relay(worker, tags, timeout):
    """One private loopback URL and credential per worker attempt; fixed upstream and route."""
    base = worker.config["settings"]["baseURL"].rstrip("/")
    if base != ENDPOINTS[worker.slot]:
        raise ValueError("worker URL does not match its physical slot")
    target = urlsplit(base)
    key = secrets.token_hex(24)
    open_sockets = set()
    guard = threading.Lock()
    # OpenCode can submit an auxiliary request while its main turn is active.
    # Enforce the ASUS limit even if Ollama's service parallelism changes.
    admission = threading.Lock() if worker.slot == "asus" else contextlib.nullcontext()
    closing = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(timeout)

        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions" or not secrets.compare_digest(
                    self.headers.get("Authorization", ""), "Bearer " + key):
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                self.send_error(400)
                return
            if not 0 < length <= 8_000_000:
                self.send_error(413)
                return
            body = self.rfile.read(length)
            try:
                request = json.loads(body)
            except ValueError:
                self.send_error(400)
                return
            if not isinstance(request, dict) or request.get("model") != worker.model:
                self.send_error(400)
                return
            ids = dict(tags, request=uuid.uuid4().hex)
            arrived = time.monotonic()
            tools_offered = bool(request.get("tools"))
            emit("relay_received", **ids, tools_offered=tools_offered, bytes=len(body),
                 message_bytes=len(json.dumps(request.get("messages", []), ensure_ascii=False).encode()),
                 messages=len(request.get("messages", [])))
            with admission:
                if closing.is_set():
                    self.send_error(503)
                    return
                self.forward(ids, body, tools_offered, time.monotonic()-arrived)

        def forward(self, ids, body, tools_offered, relay_wait_s):
            conn = http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
            status = None
            frames = 0
            complete = False
            sock = None
            emit("request_start", **ids, tools_offered=tools_offered, relay_wait_s=relay_wait_s)
            try:
                conn.connect()
                # http.client may detach and close its socket object while a
                # close-delimited response still owns the fd through makefile().
                # Keep a shutdown handle so cancellation can interrupt that read.
                sock = conn.sock.dup()
                with guard:
                    if closing.is_set():
                        return
                    open_sockets.add(sock)
                conn.request("POST", target.path + "/chat/completions", body, headers={
                    "Content-Type": "application/json", "Authorization": "Bearer " + worker.key,
                    "Accept-Encoding": "identity"})
                with conn.getresponse() as res:
                    status = res.status
                    content_type = res.getheader("Content-Type", "")
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.end_headers()
                    if "text/event-stream" in content_type:
                        for line in res:
                            if line.startswith(b"data:"):
                                payload = line[5:].strip()
                                if payload == b"[DONE]":
                                    complete = True
                                else:
                                    try:
                                        frame = json.loads(payload)
                                        size = streamed_bytes(frame)
                                        if size:
                                            if not frames:
                                                emit("first_output", **ids)
                                            frames += 1
                                            deltas = [c.get("delta") or {} for c in frame.get("choices", [])]
                                            reasoning = sum(len(d[k].encode()) for d in deltas for k in
                                                            ("reasoning", "reasoning_content") if isinstance(d.get(k),str))
                                            emit("output", **ids, bytes=size, reasoning_bytes=reasoning)
                                        usage = frame.get("usage") or {}
                                        if isinstance(usage.get("completion_tokens"), int):
                                            emit("usage", **ids, tokens=usage["completion_tokens"],
                                                 prompt_tokens=usage.get("prompt_tokens"))
                                        timings = frame.get("timings") or {}
                                        measured = {dest:timings[k]/1000 for k,dest in
                                                    (("prompt_ms","prompt_s"),("predicted_ms","generation_s"))
                                                    if isinstance(timings.get(k),(int,float))}
                                        if measured:
                                            emit("backend_timing", **ids, **measured)
                                    except (ValueError, AttributeError, TypeError):
                                        pass
                            self.wfile.write(line)
                    else:
                        self.wfile.write(res.read())
                        complete = True
            except (OSError, http.client.HTTPException):
                if status is None:
                    with contextlib.suppress(OSError):
                        self.send_error(502)
            finally:
                conn.close()
                with guard:
                    open_sockets.discard(sock)
                if sock is not None:
                    sock.close()
                emit("request_end", **ids, http=status, frames=frames, complete=complete)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    listener = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    listener.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", key
    finally:
        closing.set()
        server.shutdown()
        with guard:
            for sock in open_sockets:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
        server.server_close()
        listener.join()


def health(worker):
    url = ENDPOINTS[worker.slot].removesuffix("/v1")
    req = urllib.request.Request(url + ("/api/ps" if worker.slot == "asus" else "/health"),
                                 headers={"Authorization": "Bearer " + worker.key})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(req, timeout=1.5) as res:
        return json.load(res)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep endpoint credentials at the pinned host even for a malformed server response."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def cpu_ticks():
    fields = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
    return sum(fields), fields[3] + fields[4]


def hardware(worker, stop):
    prev = None
    while not stop.is_set():
        values = {}
        try:
            if worker.slot == "asus":
                total, idle = cpu_ticks()
                if prev and total > prev[0]:
                    values["host_cpu_pct"] = round(100*(1-(idle-prev[1])/(total-prev[0])), 1)
                prev = total, idle
                memory = dict(line.split(":") for line in Path("/proc/meminfo").read_text().splitlines())
                for src, dest in (("MemTotal", "ram_total_gb"), ("MemAvailable", "ram_avail_gb")):
                    values[dest] = round(int(memory[src].split()[0])/1024**2, 2)
                for device in sorted(Path("/sys/class/drm").glob("card*/device/gpu_busy_percent")):
                    values["gpu_pct"] = int(device.read_text())
                    for src, dest in (("mem_info_vram_used", "vram_used_gb"),
                                      ("mem_info_vram_total", "vram_total_gb")):
                        if device.with_name(src).is_file():
                            values[dest] = round(int(device.with_name(src).read_text())/1024**3, 2)
                    break
                values["resident_models"] = len(health(worker)["models"])
            else:
                info = health(worker)
                system = info.get("system", {})
                gpu = next(iter(system.get("gpus") or []), {})
                values.update({k: system.get(k) for k in ("ram_total_gb", "ram_avail_gb", "engine_cpu_pct")})
                values.update(gpu_pct=gpu.get("util"), vram_used_gb=gpu.get("mem_used_gb"),
                              vram_total_gb=gpu.get("mem_total_gb"))
                values.update({k: info["scheduler"].get(k) for k in ("active", "queued", "capacity")})
                # Live request gauges differ between engine versions. Only numeric counters are retained.
                for item in info.get("live") or []:
                    for k in ("tokens", "forwards", "tok_s_now"):
                        if isinstance(item.get(k), (int, float)):
                            values[k] = item[k]
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            pass
        emit("hardware", slot=worker.slot, **values)
        stop.wait(1)


@contextlib.contextmanager
def monitor(workers, directory=None):
    stop = threading.Event()
    unique = {worker.slot: worker for worker in workers.values()}
    threads = [threading.Thread(target=hardware, args=(w, stop), daemon=True) for w in unique.values()]
    if directory is not None:
        from engine_monitor import collect
        threads.append(threading.Thread(target=collect, args=(workers, directory/"engine-samples.jsonl", stop),
                                        daemon=True))
    for thread in threads:
        thread.start()
    try:
        yield
    finally:
        stop.set()
        for thread in threads:
            thread.join()
