"""Best-effort process memory and one direct, loopback-only chat request."""

from __future__ import annotations

import http.client
import json
import math
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

_ENDPOINT = re.compile(
    r"http://(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?(?:/v1(?:/chat/completions)?)?/?",
    re.IGNORECASE | re.ASCII,
)
_MAX_BODY = 64 * 1024


def _linux_memory(pid: int) -> tuple[float | None, float | None]:
    root = Path("/proc") / str(pid)
    for filename, rss_key in (("smaps_rollup", "Rss"), ("status", "VmRSS")):
        try:
            text = (root / filename).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fields = dict(re.findall(r"^(Pss|Rss|VmRSS):[ \t]+([0-9]+)[ \t]+kB$", text, re.MULTILINE))
        if rss_key in fields:
            return (int(fields["Pss"]) / 1024 if "Pss" in fields else None, int(fields[rss_key]) / 1024)
    return None, None


def _memory(pid: int | None, timeout: float) -> dict[str, Any]:
    pss = rss = None
    try:
        if type(pid) is int and pid > 0:
            if sys.platform == "linux":
                pss, rss = _linux_memory(pid)
            elif sys.platform in ("darwin", "win32"):
                if sys.platform == "darwin":
                    cmd = ["ps", "-o", "rss=", "-p", str(pid)]
                    divisor = 1024
                else:
                    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                           f"(Get-Process -Id {pid} -ErrorAction Stop).WorkingSet64"]
                    divisor = 1024 ** 2
                value = subprocess.check_output(cmd, timeout=timeout, stderr=subprocess.DEVNULL).strip()
                if value.isdigit():
                    rss = int(value) / divisor
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        pss = rss = None
    return {"memory_status": "measured" if rss is not None else "unknown", "pss_mb": pss, "rss_mb": rss}


def _fallback(data: dict[str, Any]) -> bool:
    flags = ("fallback", "fallback_used", "fallback_triggered", "gpu_fallback_used", "silent_fallback_detected", "silent_fallback")
    if any(data.get(key) is True for key in flags):
        return True
    return any(isinstance(data.get(key), dict) and _fallback(data[key])
               for key in ("runtime", "metadata", "runtime_metadata", "dataforge", "colab_fallback"))


def _probe(endpoint: str | None, timeout: float) -> dict[str, Any]:
    result = {"first_post_ok": None, "http_status": None, "latency_ms": None, "silent_fallback_detected": None}
    if endpoint is None:
        return result
    match = _ENDPOINT.fullmatch(endpoint)
    if not match or not 1 <= int(match[2] or 80) <= 65535:
        raise ValueError("Expected a loopback HTTP endpoint on 127.0.0.1, [::1] or localhost")
    host = "::1" if match[1] == "[::1]" else "127.0.0.1"
    conn = http.client.HTTPConnection(host, int(match[2] or 80), timeout=timeout)
    body = json.dumps({"model": "local", "messages": [{"role": "user", "content": "Hi"}],
                       "max_tokens": 1, "stream": False})
    result["first_post_ok"] = False

    def post() -> None:
        try:
            conn.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
            with conn.getresponse() as response:
                result["http_status"] = response.status
                if not 200 <= response.status < 300:
                    return
                raw = response.read(_MAX_BODY + 1)
                if len(raw) > _MAX_BODY:
                    return
                data = json.loads(raw)
                if isinstance(data, dict) and not data.get("error"):
                    result["silent_fallback_detected"] = _fallback(data)
                    choices = data.get("choices")
                    result["first_post_ok"] = isinstance(choices, list) and any(
                        isinstance(choice, dict) and isinstance(choice.get("message"), dict) for choice in choices
                    )
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            pass
        finally:
            conn.close()

    # A socket timeout alone can be extended indefinitely by a slow trickle of bytes.
    start = time.monotonic()
    worker = threading.Thread(target=post, daemon=True)
    worker.start()
    worker.join(timeout)
    elapsed = round((time.monotonic() - start) * 1000, 3)
    if worker.is_alive():
        conn.close()
        return {**result, "first_post_ok": False, "latency_ms": elapsed}
    return {**result, "latency_ms": elapsed}


def run_hardware_gate(*, pid: int | None = None, endpoint: str | None = None,
                      timeout_s: float = 15.0) -> dict[str, Any]:
    """Fail closed if no target is supplied or any requested check fails."""
    if not math.isfinite(timeout_s) or not 0 < timeout_s <= threading.TIMEOUT_MAX:
        raise ValueError("Expected a finite positive timeout within the platform limit")
    probe = _probe(endpoint, timeout_s)
    memory = _memory(pid, timeout_s)
    if pid is None and endpoint is None:
        return {
            "schema": "dataforge.diagnose.hardware_gate.v1",
            "platform": sys.platform,
            "memory": memory,
            "probe": probe,
            "passed": False,
            "reason": "no_target_supplied",
        }
    mem_ok = pid is None or memory["memory_status"] == "measured"
    probe_ok = endpoint is None or bool(probe["first_post_ok"] and not probe["silent_fallback_detected"])
    passed = mem_ok and probe_ok
    reason = None
    if not passed:
        if not mem_ok:
            reason = "memory_unavailable"
        elif probe["silent_fallback_detected"]:
            reason = "silent_fallback_detected"
        else:
            reason = "probe_failed"
    return {
        "schema": "dataforge.diagnose.hardware_gate.v1",
        "platform": sys.platform,
        "memory": memory,
        "probe": probe,
        "passed": passed,
        "reason": reason,
    }
