"""Opt-in Linux review connector. No discovery, download, spawn or retry.

One previously verified dedicated b13171 worker, one event loop, one request
per worker connection. The public listener aggregates the same worker SSE for
JSON. Neither an alias, a TCP close nor [DONE] is native execution proof.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys
from typing import Protocol
from weakref import ref

from ._native_cancel import NativeCancel, _CANCELLED, _endpoint as _native_endpoint
from .owner import (Attempt, Binding, Cancel, Frame, Idle, Observation, Owner, Plan, Stop,
                    Stopped, Unavailable, _binding, _hex, _native_plan, _plan)


@dataclass(frozen=True, slots=True, repr=False)
class Receipt:
    """Private runner input. Never load from client fields or return to HTTP."""
    pid: int
    start_ticks: int  # Linux /proc/<pid>/stat field 22, not wall time
    port: int
    listener_inode: int
    model_path: str  # absolute regular file, no final symlink
    model_alias: str
    receipt_sha256: str
    loaded_at: int
    max_tokens: int


class Authority(Protocol):
    """Trusted, nonblocking capabilities of the exclusive native worker owner.

    observe must revalidate this exact live load, PID incarnation, listener,
    generation, executable, libraries, effective settings and receipt. A copy
    of expected facts, a historical digest or a GET by alias is insufficient.
    worker_key must supply only this live worker's private upstream credential;
    never use a public listener key, environment variable or file fallback.
    admit must atomically reserve the sole slot for this exact attempt and
    enforce authorization, effective template/tokenizer and output budget.
    idle returns True ONLY after independently matching this exact attempt,
    native task, terminal completion ID and slot lease to a quiescent worker;
    None pending, False on mismatch. A generic idle sample is insufficient.
    """
    def observe(self, binding: Binding) -> Observation | None: ...
    def worker_key(self, binding: Binding) -> str: ...
    def admit(self, attempt: Attempt, messages: tuple[tuple[str, str], ...]) -> bool: ...
    def idle(self, attempt: Attempt, completion_id: str) -> bool | None: ...
    def stop(self, ticket: Stop) -> bool: ...
    def poll_stop(self, ticket: Stop) -> Stopped | None: ...


_LOCAL = "127.0.0.1"
_WIRE = 2_097_152
_LINE = 16_384


def _require(ok):
    if not ok:
        raise Unavailable()


def _stamp(s):
    _require(stat.S_ISREG(s.st_mode))
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _hash(path, expected, size=None):
    flags = os.O_RDONLY | os.O_NONBLOCK
    if size is not None:
        flags |= os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags), "rb") as stream:
        ident = _stamp(os.fstat(stream.fileno()))
        _require(ident[2] == size if size is not None else 0 < ident[2] <= 512 * 1024**2)
        _require(hashlib.file_digest(stream, "sha256").hexdigest() == expected)
        _require(_stamp(os.fstat(stream.fileno())) == ident)
        return ident


def _tcp(row, port, remote, state):
    return (len(row) > 9 and row[1] == f"0100007F:{port:04X}"
            and row[2] == remote and row[3] == state)


def _probe(r, plan, pins=None, client_port=None):
    """Off-loop. Bind opened file identities and kernel-side TCP ownership."""
    base = Path("/proc") / str(r.pid)

    def birth():
        _require((base / "ns/net").stat().st_ino == os.stat("/proc/self/ns/net").st_ino)
        tail = (base / "stat").read_bytes().rsplit(b") ", 1)[1].split()
        _require(tail[0] not in (b"Z", b"X") and int(tail[19]) == r.start_ticks)

    birth()
    if pins is None:
        pins = (_hash(base / "exe", plan.executable_sha256),
                _hash(r.model_path, plan.model_sha256, plan.model_bytes))
    exe, model = pins
    _require(_stamp((base / "exe").stat()) == exe and _stamp(os.lstat(r.model_path)) == model)
    with (base / "maps").open("rb") as stream:
        for line in stream:
            row = line.split(None, 5)
            if (len(row) >= 5 and row[1].startswith(b"r") and int(row[4]) == model[1]
                    and tuple(int(x, 16) for x in row[3].split(b":")) ==
                    (os.major(model[0]), os.minor(model[0]))):
                break
        else:
            raise Unavailable()
    # An established client-side socket alone cannot identify the server.
    # Require the accepted, reverse four-tuple to belong to this same process.
    listening, peer = False, client_port is None
    sockets = set()
    for fd in (base / "fd").iterdir():
        try:
            link = os.readlink(fd)
        except FileNotFoundError:
            continue
        if link.startswith("socket:["):
            sockets.add(link[8:-1])
    with (base / "net/tcp").open("rt", encoding="ascii") as stream:
        for line in stream:
            row = line.split()
            if len(row) <= 9 or row[9] not in sockets:
                continue
            if _tcp(row, r.port, "00000000:0000", "0A") and row[9] == str(r.listener_inode):
                listening = True
            if client_port is not None and _tcp(row, r.port, f"0100007F:{client_port:04X}", "01"):
                peer = True
    birth()
    _require(listening)
    return pins if peer else None


async def _body(reader, *, media_type="text/event-stream", limit=_WIRE):
    """Require a bounded HTTP message with explicit completion framing."""
    raw = await reader.readuntil(b"\r\n\r\n")
    _require(len(raw) <= _LINE)
    status, *headers = raw[:-4].decode("ascii").split("\r\n")
    _require(re.fullmatch(r"HTTP/1\.1 200(?: [ -~]*)?", status))
    fields = {}
    for header in headers:
        name, value = header.split(":", 1)
        key = name.lower()
        _require(re.fullmatch("[a-z0-9-]+", key) and key not in fields)
        fields[key] = value.strip().lower()
    _require(re.fullmatch(re.escape(media_type) + r"(?: *; *charset *= *utf-8)?",
                          fields.get("content-type", "")))
    _require("content-encoding" not in fields and "trailer" not in fields)
    if "transfer-encoding" not in fields:
        value = fields.get("content-length", "")
        _require(re.fullmatch("[0-9]{1,7}", value) and 0 < int(value) <= limit)
        left = int(value)
        while left:
            data = await reader.read(min(left, _LINE))
            _require(data)
            left -= len(data)
            yield data
        return
    _require(fields["transfer-encoding"] == "chunked" and "content-length" not in fields)
    size = 0
    for _ in range(16384):
        line = await reader.readuntil(b"\r\n")
        _require(re.fullmatch(rb"[0-9a-fA-F]{1,8}\r\n", line))
        left = int(line, 16)
        if not left:
            _require(await reader.readexactly(2) == b"\r\n")
            return
        size += left
        _require(size <= limit)
        while left:
            # A chunk may contain many events. Forward available bytes without
            # waiting for the rest of this bounded slice; validate framing below.
            data = await reader.read(min(left, _LINE))
            _require(data)
            left -= len(data)
            yield data
        _require(await reader.readexactly(2) == b"\r\n")
    raise Unavailable()


def _unique(pairs):
    data = dict(pairs)
    _require(len(data) == len(pairs))
    return data


async def _events(reader):
    buf = b""
    pending = None
    ping = False
    async for chunk in _body(reader):
        *lines, buf = (buf + chunk).split(b"\n")
        _require(len(buf) <= _LINE)
        for line in lines:
            line = line.removesuffix(b"\r")
            _require(len(line) <= _LINE and b"\r" not in line)
            if ping:
                _require(not line)
                ping = False
                yield None  # exact b13171 idle comment; not a text or terminal event
            elif line == b":" and pending is None:
                ping = True
            elif line:
                _require(pending is None and line.startswith(b"data:"))
                pending = line[5:].lstrip(b" ")
            elif pending is not None:
                yield pending
                pending = None
    _require(not buf and pending is None and not ping)


def _choice(data, alias, *, first):
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique,
                     parse_constant=lambda _: _require(False))
    _require(type(obj) is dict and "error" not in obj and obj.get("model") == alias
             and obj.get("object") == "chat.completion.chunk"
             and type(obj.get("choices")) is list and len(obj["choices"]) == 1)
    ident = obj["id"]
    _require(type(ident) is str and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", ident))
    item, = obj["choices"]
    delta, reason = item["delta"], item["finish_reason"]
    _require(type(item["index"]) is int and item["index"] == 0
             and type(delta) is dict and delta.keys() <= {"role", "content"}
             and delta.get("role", "assistant") == "assistant"
             and reason in (None, "stop", "length"))
    text = delta.get("content", "")
    if text is None:
        # b13171 emits this role-only update before its first text delta.
        # Progress, payloads and duplicate or terminal nulls are not supported.
        _require(first and reason is None and delta == {"role": "assistant", "content": None}
                 and item.keys() == {"index", "delta", "finish_reason"}
                 and obj.keys() <= {"id", "model", "object", "choices", "created",
                                    "system_fingerprint", "timings"})
        text = ""
    _require(type(text) is str and "\0" not in text)
    return ident, text, reason

class LinuxHost:
    """Prepare with the runner's current receipt before constructing Owner."""

    def __init__(self):
        self._ready = False
        self._active = self._task = self._writer = None
        self._queue = deque()
        self._native = None
        self._native_used = False
        self._native_idle: Idle | None = None
        self._review_owner_ref = None

    def _bind_review_owner(self, owner):
        """Exclusive original Owner association, not tool authority."""
        _require(type(self) is LinuxHost and type(owner) is Owner
                 and self._review_owner_ref is None and self._ready and self._native is None
                 and owner._host is self and owner._binding is self._binding
                 and owner._plan is self._plan and asyncio.get_running_loop() is self._loop)
        self._review_owner_ref = ref(owner)

    @classmethod
    async def prepare(cls, binding: Binding, plan: Plan, receipt: Receipt, authority: Authority,
                      *, native_channel: socket.socket | None = None):
        r = receipt
        try:
            _require(sys.platform == "linux" and os.uname().machine == "x86_64")
            _require(_binding(binding) and _plan(plan)
                     and plan.runtime_commit == "88405c1afe4557e6e90e078650d94d61a3a568aa"
                     and ((native_channel is None and plan.runtime_build == "b13171")
                          or (type(native_channel) is socket.socket and _native_plan(plan))))
            # Pin the offered R2 endpoint before yielding or consulting the runner.
            # A socket object and its fd number can outlive the original endpoint.
            offered = None if native_channel is None else _native_endpoint(native_channel)
            _require(type(r) is Receipt and all(type(x) is int and x > 0 for x in
                     (r.pid, r.start_ticks, r.port, r.listener_inode, r.loaded_at, r.max_tokens)))
            _require(r.port <= 65535 and r.max_tokens < plan.context and r.loaded_at < 2**53
                     and type(r.model_path) is str and os.path.isabs(r.model_path)
                     and type(r.model_alias) is str
                     and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", r.model_alias)
                     and _hex(r.receipt_sha256))
            _require(all(callable(getattr(authority, key, None))
                         for key in ("observe", "worker_key", "admit", "idle", "stop", "poll_stop")))
            self = cls()
            self._loop = asyncio.get_running_loop()
            self._binding, self._plan = binding, plan
            self._receipt, self._authority = r, authority
            self._pins = await asyncio.to_thread(_probe, r, plan)
            if native_channel is not None:
                _require(_native_endpoint(native_channel) == offered)
            self._ready = self._pins is not None
            _require(self.observe(binding) is not None)
            if native_channel is not None:
                # The runner must authenticate the inherited peer as part of
                # every observation. Only trusted host code constructs this.
                self._native = NativeCancel(native_channel, binding,
                                            lambda b: self.observe(b) is not None,
                                            self._loop.time)
                _require(self._native._endpoint == offered)
            return self
        except Exception:
            raise Unavailable() from None

    def observe(self, binding):
        if not self._ready or binding is not self._binding:
            return None
        try:
            _require(asyncio.get_running_loop() is self._loop)
            obs = self._authority.observe(binding)
            r, p = self._receipt, self._plan
            _require(type(obs) is Observation and obs.binding is binding
                     and obs.worker_process is binding.process
                     and obs.listener_process is binding.process and obs.process_live is True
                     and obs.mapped_source_verified is True and obs.executable_verified is True
                     and type(obs.loaded_at) is int and obs.loaded_at == r.loaded_at
                     and _hex(obs.receipt_sha256) and obs.receipt_sha256 == r.receipt_sha256
                     and obs.receipt_sha256 not in (p.model_sha256, p.executable_sha256,
                         p.manifest_sha256, p.config_sha256, p.template_sha256, p.archive_sha256)
                     and obs.facts is not p and _plan(obs.facts) and obs.facts == p)
            return obs
        except Exception:
            self._ready = False
            return None

    def native_available(self, binding):
        """Local eligibility only. A new Owner cannot reset this worker's latch."""
        return (self._ready and binding is self._binding and self._native is not None
                and not self._native_used and self._active is None)

    def submit(self, attempt, messages):
        if (self._active is not None or self._native_used or type(attempt) is not Attempt
                or self.observe(attempt.binding) is None):
            return False
        # Spend R2 synchronously, before scheduling probes, connect or POST.
        # A failed dispatch also consumes this dedicated worker.
        if self._native is not None:
            self._native_used = True
        self._active = attempt
        self._task = self._loop.create_task(self._run(attempt, messages))
        return True

    def poll(self, attempt):
        if attempt is not self._active or not self._queue or not self._ready:
            return None
        frame = self._queue.popleft()
        if frame.kind == "WORKER_DONE":
            self._active = self._task = None
        return frame

    def cancel(self, ticket):
        if type(ticket) is Cancel and ticket.attempt is self._active:
            self._queue.clear()
            if self._native is not None:
                try:
                    self._native.request(ticket)
                    return True  # Sent only; never an Idle acknowledgment.
                except Exception:
                    pass  # Failed send and an unconfirmed receipt share teardown.
            self._close_failed_cancel_reader()
        # b13171 has no supported causal cancellation receipt. Fail closed.
        return False

    def _close_failed_cancel_reader(self):
        # Retire our stream, without claiming Idle or stopping the worker.
        self._native_idle = None
        if self._native is not None:
            self._native.fail()
        self._ready = False
        if self._writer is not None:
            self._writer.transport.abort()
        if self._task is not None:
            self._task.cancel()

    def poll_cancel(self, ticket):
        if (self._native is not None and self._ready and type(ticket) is Cancel
                and ticket.attempt is self._active and ticket is self._native._ticket):
            # _run must have retired the original framed reader before Idle.
            try:
                ack = self._native.poll(ticket)
            except Exception:
                self._close_failed_cancel_reader()
                return None
            if ack is not None:
                self._native_idle = ack
                self._active = self._task = None
            return ack
        return None

    def take_cancel_idle(self, owner: Owner, attempt: Attempt, *, enabled: bool = False) -> Idle | None:
        """Consume historical R2 cleanup once, on the original loop only.

        No I/O or new polling budget. A caller-requested cancellation can include
        HTTP disconnect. This is not a UI grant, Stop, retry, or current liveness.
        Keep the receipt private to the trusted host; never send it over IPC.
        """
        if (enabled is not True or type(self) is not LinuxHost or not self._ready
                or type(self._native) is not NativeCancel or not self._native_used
                or type(owner) is not Owner or type(attempt) is not Attempt
                or attempt.binding is not self._binding or self._native_idle is None):
            return None
        try:
            if asyncio.get_running_loop() is not self._loop:
                return None
        except RuntimeError:
            return None
        ack = self._native_idle
        if not owner._consume_cancel_idle(self, attempt, ack):
            return None
        self._native_idle = None
        return ack

    def stop(self, ticket):
        if type(ticket) is not Stop or ticket.binding is not self._binding:
            return False
        self._ready = False
        if self._native is not None:
            self._native.fail()
        return self._authority.stop(ticket) is True

    def poll_stop(self, ticket):
        if type(ticket) is Stop and ticket.binding is self._binding:
            return self._authority.poll_stop(ticket)
        return None

    async def _run(self, attempt, messages):
        try:
            async with asyncio.timeout(180):
                await self._exchange(attempt, messages)
        except (Exception, asyncio.CancelledError):
            if self._ready:
                self._queue.clear()
                # Not a valid terminal frame. Owner will abort and latch HOLD.
                self._queue.append(Frame(attempt, 0, "ERROR"))
        finally:
            if self._writer is not None:
                self._writer.transport.abort()
                self._writer = None

    async def _exchange(self, attempt, messages):
        r, p = self._receipt, self._plan
        data = json.dumps({"model": r.model_alias, "stream": True, "max_tokens": r.max_tokens,
                           "messages": [{"role": role, "content": text} for role, text in messages]},
                          ensure_ascii=False, separators=(",", ":")).encode()
        _require(len(data) <= 262144)
        head = ("POST /v1/chat/completions HTTP/1.1\r\n"
                   f"Host: {_LOCAL}:{r.port}\r\nConnection: close\r\n"
                   "Accept: text/event-stream\r\nContent-Type: application/json\r\n"
                   f"Content-Length: {len(data)}\r\n").encode("ascii")

        # No inherited credentials, proxy, DNS, redirects, fallback or retry.
        connect_deadline = self._loop.time() + 5
        async with asyncio.timeout_at(connect_deadline):
            _require(await asyncio.to_thread(_probe, r, p, self._pins) == self._pins)
            reader, writer = await asyncio.open_connection(
                _LOCAL, r.port, family=socket.AF_INET, flags=socket.AI_NUMERICHOST, limit=_LINE)
            self._writer = writer
            _require(writer.get_extra_info("peername") == (_LOCAL, r.port))
            ip, client_port = writer.get_extra_info("sockname")
            _require(ip == _LOCAL)
            while await asyncio.to_thread(_probe, r, p, self._pins, client_port) is None:
                await asyncio.sleep(0.01)  # wait for the accepted FD, never reconnect
            _require(self.observe(attempt.binding) is not None)
            credential = self._authority.worker_key(attempt.binding)
            _require(type(credential) is str and re.fullmatch(r"[A-Za-z0-9._~-]{16,256}", credential))
            _require(self._authority.admit(attempt, messages) is True)
            _require(self.observe(attempt.binding) is not None and self._loop.time() < connect_deadline)
            writer.write(head + b"Authorization: Bearer " + credential.encode("ascii")
                         + b"\r\n\r\n" + data)
            del credential
            await writer.drain()

        ident = reason = None
        done = nonblank = cancelled = False
        size = count = seq = 0
        async for event in _events(reader):
            count += 1
            _require(not done and not cancelled and count <= 4096)
            if self._native is not None and self._native.requested(attempt) and event is not None:
                _require(event != b"[DONE]" and reason is None)
                obj = json.loads(event, object_pairs_hook=_unique,
                                 parse_constant=lambda _: _require(False))
                if obj == _CANCELLED:
                    _require(type(obj["error"]["code"]) is int)
                    cancelled = True
                    continue
                current, text, end = _choice(event, r.model_alias, first=False)
                _require(current == ident and end is None)
                continue  # fence all output after cancellation
            if event is None:
                _require(reason is None)
                continue
            if event == b"[DONE]":
                _require(reason is not None and nonblank)
                done = True
                continue
            _require(reason is None)
            current, text, reason = _choice(event, r.model_alias, first=ident is None)
            _require(ident is None or ident == current)
            ident = current
            if text:
                size += len(text.encode("utf-8"))
                _require(size <= 262144)
                if self._native is not None and text.strip() and not nonblank:
                    while not self._native.bind_text(attempt, ident):
                        await asyncio.sleep(0.01)
                nonblank |= bool(text.strip())
                seq += 1
                self._queue.append(Frame(attempt, seq, "TEXT", text))
        if cancelled:
            _require(await reader.read(1) == b"")
        else:
            _require(done)
        writer.close()
        await writer.wait_closed()
        self._writer = None
        if cancelled:
            self._native.retire(attempt)
            return
        self._queue.append(Frame(attempt, seq + 1, reason.upper()))
        # Normal completion requires a separate, exact, native idle observation.
        idle_deadline = self._loop.time() + 5
        async with asyncio.timeout_at(idle_deadline):
            while True:
                _require(self.observe(attempt.binding) is not None)
                ack = self._authority.idle(attempt, ident)
                if ack is not None:
                    _require(ack is True)
                    break
                await asyncio.sleep(0.01)
            _require(await asyncio.to_thread(_probe, r, p, self._pins) == self._pins)
            _require(self.observe(attempt.binding) is not None and self._loop.time() < idle_deadline)
        self._queue.append(Frame(attempt, seq + 2, "WORKER_DONE", idle=True))
