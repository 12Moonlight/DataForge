"""Run one trusted tool invocation at a time under enforced OS containment."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path

from ..security.sandbox import (
    SandboxPolicy,
    prepare_sandboxed_command,
    sanitized_subprocess_env,
    spawn_sandboxed_process,
)
from .audit import receipt
from .policy import (
    AgentTokenScope,
    ToolCapabilityRule,
    authorize_tool_call,
    valid_timeout,
)


def parse_strict_json_stdout(raw_bytes: bytes) -> object:
    """Read exactly one UTF-8 JSON value, with unique keys at every depth."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(f"Invalid JSON constant: {value}")

    text = raw_bytes.decode("utf-8", errors="strict").lstrip(" \t\r\n")
    decoder = json.JSONDecoder(object_pairs_hook=unique_object, parse_constant=reject_constant)
    value, end = decoder.raw_decode(text)
    if text[end:].strip(" \t\r\n"):
        raise ValueError("Trailing data after JSON value")
    return value


def _output_fields(stdout: bytes, stderr: bytes) -> dict:
    return {
        "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
        "stderr_sha256": hashlib.sha256(stderr).hexdigest(),
        "stdout_byte_len": len(stdout),
        "stderr_byte_len": len(stderr),
        "stdout": stdout.decode(errors="ignore"),
        "stderr": stderr.decode(errors="ignore"),
    }


def _capture(proc, limit, deadline, cancelled, external):
    # Drain both pipes even after the shared budget is exhausted to avoid deadlock.
    buffers = (bytearray(), bytearray())
    lock = threading.Lock()
    truncated = False
    finished = threading.Event()

    def drain(stream, buffer):
        nonlocal truncated
        with stream:
            if os.name == "posix":
                os.set_blocking(stream.fileno(), False)
            read_chunk = stream.read if os.name == "posix" else getattr(stream, "read1", stream.read)
            while True:
                block = read_chunk(16384)
                if block is None:
                    if finished.wait(0.005):
                        # One final drain after the process group was killed.
                        block = read_chunk(16384)
                    else:
                        continue
                if not block:
                    return
                with lock:
                    remaining = limit - len(buffers[0]) - len(buffers[1])
                    buffer.extend(block[:remaining])
                    truncated |= len(block) > remaining
                if finished.is_set() and time.monotonic() > deadline:
                    return

    readers = []
    decision = "allowed"
    try:
        for pipe, buffer in zip((proc.stdout, proc.stderr), buffers):
            thread = threading.Thread(target=drain, args=(pipe, buffer))
            thread.start()
            readers.append(thread)
        while proc.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                decision = "timed_out"
                break
            if cancelled.wait(min(remaining, 0.01)) or (external and external.is_set()):
                decision = "cancelled"
                break
    finally:
        # Kill descendants even when the group leader exited before its children.
        if os.name == "posix":
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()  # AppContainer terminates the entire Job Object.
        proc.wait()
        finished.set()
        for thread in readers:
            thread.join()
    return decision, buffers, truncated


class SandboxedToolRunner:
    def __init__(self, workspace: Path, rules: tuple[ToolCapabilityRule, ...]):
        self.workspace = Path(workspace).resolve(strict=True)
        self.rules = {rule.tool_name: rule for rule in rules}
        if len(self.rules) != len(rules) or not self.workspace.is_dir():
            raise ValueError("invalid_policy")
        self._cancel = threading.Event()
        self._busy = threading.Lock()
        self._last_launch_error: str | None = None

    def cancel(self):
        self._cancel.set()

    def run(
        self,
        tool_name: str,
        token: AgentTokenScope,
        args=(),
        *,
        timeout_s=None,
        network=False,
        cancel_event=None,
    ) -> dict:
        if not self._busy.acquire(blocking=False):
            raise RuntimeError("runner_busy")
        try:
            return self._run(
                tool_name, token, tuple(args), timeout_s, network, cancel_event
            )
        finally:
            self._cancel.clear()
            self._busy.release()

    def _run(self, name, token, args, timeout, network, event):
        self._last_launch_error = None
        start = time.monotonic()
        rule = self.rules.get(name)

        def stopped(decision, reason):
            return {
                "exit_code": None,
                **_output_fields(b"", b""),
                "truncated": False,
                "audit": receipt(name, token, decision, reason, start),
            }

        try:
            cmd = authorize_tool_call(rule, token, name, args, network=network)
        except PermissionError as exc:
            return stopped("denied", str(exc))
        if timeout is not None and not valid_timeout(timeout):
            return stopped("denied", "invalid_timeout")
        timeout_budget = min(rule.timeout_s, timeout or rule.timeout_s)
        if self._cancel.is_set() or (event and event.is_set()):
            return stopped("cancelled", "cancelled")
        policy = SandboxPolicy(
            workspace_dir=self.workspace,
            read_workspace=False,
            readable_dirs=rule.read_roots,
            writable_dirs=rule.write_roots,
            allow_network=rule.allow_network,
            mode="enforce",
        )
        win_base_env = {
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATHEXT",
            "PATH",
            "TEMP",
            "TMP",
            "APPDATA",
            "LOCALAPPDATA",
            "USERPROFILE",
        }
        env = {
            k: v
            for k, v in sanitized_subprocess_env().items()
            if k in rule.allowed_env_keys
            or (os.name == "nt" and k in win_base_env)
        }
        try:
            launch = prepare_sandboxed_command(cmd, policy)
            try:
                proc = spawn_sandboxed_process(
                    launch,
                    cwd=self.workspace,
                    env=env,
                    # AppContainer HANDLE_LIST requires anonymous pipe handles instead of NUL on Windows.
                    stdin=subprocess.PIPE if os.name == "nt" else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=-1 if os.name == "nt" else 0,
                    start_new_session=os.name == "posix",
                )
                if proc.stdin is not None:
                    with suppress(OSError, ValueError):
                        proc.stdin.close()
                deadline = time.monotonic() + timeout_budget
                decision, buffers, truncated = _capture(
                    proc,
                    rule.max_output_bytes,
                    deadline,
                    self._cancel,
                    event,
                )
            finally:
                launch.cleanup()
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            self._last_launch_error = f"{type(exc).__name__}: {exc}"
            return stopped("denied", "sandbox_launch_failed")
        if (
            launch.status.get("engine") == "macos_seatbelt"
            and proc.returncode == 71
            and buffers[1].startswith(b"sandbox-exec:"[: rule.max_output_bytes])
        ):
            return stopped("denied", "sandbox_launch_failed")
        reason = "exited" if decision == "allowed" else decision
        return {
            "exit_code": proc.returncode,
            **_output_fields(bytes(buffers[0]), bytes(buffers[1])),
            "truncated": truncated,
            "audit": receipt(
                name,
                token,
                decision,
                reason,
                start,
                sum(map(len, buffers)),
                rule.allow_network,
            ),
        }
