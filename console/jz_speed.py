"""Single-flight, cancellable Cloudflare speed test for the JZ07U."""

import math
import os
import subprocess
import threading
import time
from contextlib import ExitStack


_ENDPOINT = "https://speed.cloudflare.com"
_PAYLOAD_BYTES = 2_000_000
_PHASE_NAMES = {"latency": "延迟", "download": "下载", "upload": "上传"}
_MAX_SECONDS = {"latency": 8, "download": 20, "upload": 20}
_RATE_WINDOW = 0.22
_WRITE_OUT = (
    "%{http_code} %{time_pretransfer} %{time_starttransfer} "
    "%{time_total} %{size_download} %{size_upload}"
)


class SpeedTest:
    def __init__(self):
        self._lock = threading.Lock()
        self._process = None
        self._cancelled = False
        self._last_chunk_at = None
        self._state = {
            "status": "idle",
            "path": None,
            "phase": None,
            "latency_ms": None,
            "down_mb_s": None,
            "up_mb_s": None,
            "live_mb_s": None,
            "download_bytes": 0,
            "upload_bytes": 0,
            "error": None,
            "last_direct_latency_ms": None,
        }

    def read(self):
        with self._lock:
            snapshot = self._state.copy()
            byte_field = {"download": "download_bytes", "upload": "upload_bytes"}.get(snapshot["phase"])
            if (byte_field and self._last_chunk_at is not None
                    and snapshot[byte_field] < _PAYLOAD_BYTES
                    and time.monotonic() - self._last_chunk_at > 1):
                snapshot["live_mb_s"] = 0
            return snapshot

    def start(self, path):
        with self._lock:
            if path not in ("direct", "proxy"):
                return 400, {**self._state, "error": "请选择直连或代理"}
            if self._state["status"] == "running":
                return 409, {**self._state, "error": "已有测速正在进行"}

            self._cancelled = False
            self._state.update(
                status="running", path=path, phase="latency", latency_ms=None,
                down_mb_s=None, up_mb_s=None, live_mb_s=None, download_bytes=0, upload_bytes=0,
                error=None,
            )
            threading.Thread(target=self._run, args=(path,), daemon=True).start()
            return 202, self._state.copy()

    def cancel(self):
        with self._lock:
            if self._state["status"] != "running":
                return 409, {**self._state, "error": "当前没有正在进行的测速"}

            self._cancelled = True
            if self._process is not None:
                self._process.kill()
            return 202, self._state.copy()

    def _run(self, path):
        error = None
        phase = "latency"
        try:
            for phase in ("latency", "download", "upload"):
                stats = self._measure(path, phase)
                if stats is None:
                    break

                pretransfer, first_byte, total, downloaded, uploaded = stats
                with self._lock:
                    if phase == "latency":
                        latency = round(first_byte * 1000, 1)
                        self._state["latency_ms"] = latency
                        if path == "direct":
                            self._state["last_direct_latency_ms"] = latency
                    elif phase == "download":
                        if total > first_byte:
                            self._state["down_mb_s"] = round(downloaded / (total - first_byte) / 1_000_000, 3)
                    else:
                        # Debian's curl measures this interval through the server response.
                        if total > pretransfer:
                            self._state["up_mb_s"] = round(uploaded / (total - pretransfer) / 1_000_000, 3)
        except RuntimeError as exc:
            error = f"{_PHASE_NAMES[phase]}阶段：{exc}"
        except OSError:
            error = f"{_PHASE_NAMES[phase]}阶段：无法运行 curl"
        finally:
            with self._lock:
                status = "cancelled" if self._cancelled else "error" if error else "done"
                self._state.update(
                    status=status, phase=None, live_mb_s=None, error=error if status == "error" else None,
                )

    def _measure(self, path, phase):
        timeout = _MAX_SECONDS[phase]
        limit = 1 if phase == "latency" else _PAYLOAD_BYTES
        command = [
            "curl", "-q", "--silent", "--output", "/dev/null",
            "--write-out", _WRITE_OUT, "--connect-timeout", "5",
            "--max-time", str(timeout), "--max-filesize", str(limit),
        ]
        if path == "direct":
            command.extend(["-4", "--noproxy", "*", "--interface", "rmnet0"])
        else:
            command.extend(["--noproxy", "", "--proxy", "http://127.0.0.1:17890"])

        upload = phase == "upload"
        payload = bytes(_PAYLOAD_BYTES) if upload else None
        if upload:
            command.extend(["--header", "Content-Type: application/octet-stream", "--data-binary", "@-"])
            command.append(f"{_ENDPOINT}/__up")
        else:
            command.append(f"{_ENDPOINT}/__down?bytes={limit}")

        # Byte totals describe the two throughput requests.
        byte_field = {"download": "download_bytes", "upload": "upload_bytes"}.get(phase)
        result = self._curl(command, payload, phase, byte_field, timeout)
        if result is None:
            return None
        returncode, stdout, timed_out = result

        fields = stdout.split()
        counts = None
        if len(fields) == 6 and fields[4].isdigit() and fields[5].isdigit():
            counts = int(fields[4]), int(fields[5])
            if byte_field:
                with self._lock:
                    self._state[byte_field] = counts[1 if upload else 0]

        if timed_out:
            raise RuntimeError("测速请求超时")
        if returncode:
            raise RuntimeError(f"测速请求失败（curl {returncode}）")
        try:
            code, pretransfer, first_byte, total, _, _ = fields
            if code != b"200" and code.isdigit():
                raise RuntimeError(f"测速服务返回 HTTP {int(code)}")
            times = [float(value) for value in (pretransfer, first_byte, total)]
            if code != b"200" or not all(math.isfinite(value) and value >= 0 for value in times):
                raise ValueError
            if counts is None:
                raise ValueError
            downloaded, uploaded = counts
            if (uploaded if upload else downloaded) != limit:
                raise RuntimeError("测速服务返回的传输量与请求不符")
        except ValueError:
            raise RuntimeError("测速统计无效") from None
        return *times, downloaded, uploaded

    def _curl(self, command, payload, phase, byte_field, timeout):
        with ExitStack() as pipes:
            sink = subprocess.DEVNULL
            reader = None
            if byte_field:
                # The raw trace stays in an anonymous pipe. Only payload counts are retained.
                read_fd, write_fd = os.pipe()
                trace = pipes.enter_context(os.fdopen(read_fd, "rb"))
                sink = pipes.enter_context(os.fdopen(write_fd, "wb"))
                stderr_path = "/proc/self/fd/2" if os.path.isdir("/proc/self/fd") else "/dev/stderr"
                command[2:2] = ["--trace-ascii", stderr_path]
                prefix = b"=> Send data, " if phase == "upload" else b"<= Recv data, "
                reader = threading.Thread(target=self._read_payload_trace, args=(trace, prefix, byte_field))
            with self._lock:
                if self._cancelled:
                    return None
                self._state.update(phase=phase, live_mb_s=None)
                self._last_chunk_at = None
                if byte_field:
                    self._state[byte_field] = None
                process = subprocess.Popen(
                    command, stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=sink,
                )
                self._process = process
            if reader:
                sink.close()
                reader.start()
            try:
                try:
                    stdout, _ = process.communicate(input=payload, timeout=timeout + 2)
                    return process.returncode, stdout, False
                except subprocess.TimeoutExpired:
                    process.kill()
                    stdout, _ = process.communicate()
                    return process.returncode, stdout, True
            finally:
                if reader:
                    reader.join()
                with self._lock:
                    self._process = None

    def _read_payload_trace(self, trace, prefix, byte_field):
        count = 0
        previous_count = 0
        previous_time = None
        for line in trace:
            if not line.startswith(prefix):
                continue
            chunk = line[len(prefix):].partition(b" ")[0]
            if not chunk.isdigit():
                continue
            now = time.monotonic()
            count = min(_PAYLOAD_BYTES, count + int(chunk))
            if previous_time is None:
                previous_time, previous_count = now, count
            with self._lock:
                self._last_chunk_at = now
                self._state[byte_field] = count
                elapsed = now - previous_time
                if elapsed >= _RATE_WINDOW:
                    self._state["live_mb_s"] = round((count - previous_count) / elapsed / 1_000_000, 3)
                    previous_time, previous_count = now, count
