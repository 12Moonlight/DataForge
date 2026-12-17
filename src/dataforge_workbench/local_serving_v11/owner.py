"""Owner state, native cancellation and Linux host verification."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import socket
import stat
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from weakref import WeakSet, ref

# Owner
# Local API 1.1: injectable, fail-closed owner for one verified Linux CPU load.
#
# No runtime discovery, spawn, transport, key, file access or implicit fallback.
# Only the shared host may construct this object. Run on one serialized owner loop;
# call tick even during silence. Host methods must be bounded, nonblocking, and
# authenticate native identities before returning *the original* Python handles.
# An HTTP listener borrows this owner; shutdown is for explicit application quit.

class Busy(Exception):
    pass


class Unavailable(Exception):
    pass


class SubmissionUnconfirmed(Unavailable):
    """Native handoff may have started work. Drain this exact handle."""
    def __init__(self, handle):
        super().__init__()
        self.handle = handle


class UnknownModel(Exception):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class Plan:
    """Expected pins or independently observed facts, not caller-selected fields."""
    model_sha256: str
    model_bytes: int
    template_sha256: str
    template_bytes: int
    tokenizer_source: str
    revision: str
    quant: str
    runtime_build: str
    runtime_commit: str
    archive_sha256: str
    manifest_members: int
    manifest_sha256: str
    executable_sha256: str  # runtime member, not distribution archive
    config_sha256: str
    platform: str
    arch: str
    adapter: str
    backend: str
    context: int
    threads: int
    slots: int
    gpu_layers: int
    bind: str
    offline: bool


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class Binding:
    session: object
    worker: object
    process: object  # exact process incarnation, never a bare PID
    listener: object
    generation: int


@dataclass(frozen=True, slots=True, repr=False)
class Observation:
    binding: Binding
    facts: Plan
    receipt_sha256: str
    loaded_at: int
    process_live: bool
    worker_process: object
    listener_process: object
    mapped_source_verified: bool
    executable_verified: bool


@dataclass(frozen=True, slots=True, eq=False, repr=False, weakref_slot=True)
class Attempt:
    binding: Binding


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ToolHold:
    attempt: Attempt
    loop: asyncio.AbstractEventLoop
    cutoff: float
    task: asyncio.Task
    retired: asyncio.Future[None]


@dataclass(frozen=True, slots=True, repr=False)
class Frame:
    attempt: Attempt
    seq: int
    kind: str
    text: str = ""
    idle: bool = False  # positive only for a trusted terminal acknowledgement


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class Cancel:
    attempt: Attempt


@dataclass(frozen=True, slots=True, repr=False)
class Idle:
    cancellation: Cancel
    quiescent: bool


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class Stop:
    binding: Binding


@dataclass(frozen=True, slots=True, repr=False)
class Stopped:
    stop: Stop
    worker_exited: bool
    worker_port_closed: bool


@dataclass(frozen=True, slots=True)
class Event:
    handle: object = field(repr=False)
    kind: str
    text: str = field(default="", repr=False)


class Host(Protocol):
    """Private capability channel. Never deserialize these objects from HTTP."""
    def observe(self, binding: Binding) -> Observation | None: ...
    def submit(self, attempt: Attempt, messages: tuple[tuple[str, str], ...]) -> bool: ...
    def poll(self, attempt: Attempt) -> Frame | None: ...
    def cancel(self, ticket: Cancel) -> bool: ...
    def poll_cancel(self, ticket: Cancel) -> Idle | None: ...
    def stop(self, ticket: Stop) -> bool: ...
    def poll_stop(self, ticket: Stop) -> Stopped | None: ...


def _hex(x, length=64):
    return (type(x) is str and len(x) == length and x != "0"*length
            and re.fullmatch("[0-9a-f]+", x) is not None)


# The QA source archive and its inspected four-input runtime closure are
# distinct from the official 19-member binary distribution.
_NATIVE_R2 = (
    "b13171-88405c1a-df15qa-r2",
    "88405c1afe4557e6e90e078650d94d61a3a568aa",
    "6d0d668d61d3fd223a78890ed6685cd412f3c118df8092ec5f45b9fea9c11759",
    4,
    "d8137308206728f2584d3056ed7f46d8194ae7aeae7a61361f9521e18180c180",
    "e7fbe6688729beab3927c1570e0f624372cd46927da58942805616d2cdfbcf31",
)


def _native_plan(p):
    return type(p) is Plan and (
        p.runtime_build, p.runtime_commit, p.archive_sha256, p.manifest_members,
        p.manifest_sha256, p.executable_sha256,
    ) == _NATIVE_R2


def _plan(p):
    return (type(p) is Plan
            and all(_hex(x) for x in (p.model_sha256, p.template_sha256, p.manifest_sha256,
                                      p.executable_sha256, p.config_sha256, p.archive_sha256))
            and p.executable_sha256 not in (p.archive_sha256, p.manifest_sha256)
            and _hex(p.runtime_commit, 40)
            and type(p.manifest_members) is int
            and ((p.manifest_members == 19 and p.runtime_build != _NATIVE_R2[0])
                 or _native_plan(p))
            and type(p.platform) is str and p.platform == "linux"
            and type(p.arch) is str and p.arch == "x86_64"
            and type(p.adapter) is str and p.adapter == "none"
            and _hex(p.revision, 40) and _hex(p.tokenizer_source, 40)
            and all(type(x) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,79}", x)
                    and x.lower() not in ("unknown", "none", "auto", "null")
                    for x in (p.quant, p.runtime_build))
            and all(type(x) is int and x > 0 for x in (p.model_bytes, p.template_bytes))
            and type(p.backend) is str and p.backend == "cpu"
            and type(p.bind) is str and p.bind == "127.0.0.1" and p.offline is True
            and all(type(x) is int for x in (p.context, p.threads, p.slots, p.gpu_layers))
            and (p.context, p.threads, p.slots, p.gpu_layers) == (512, 2, 1, 0))


def _binding(b):
    if type(b) is not Binding or type(b.generation) is not int or not 0 < b.generation < 2**53:
        return False
    handles = (b.session, b.worker, b.process, b.listener)
    return all(type(h) is object for h in handles) and len(set(handles)) == 4


_FAILED = object()


class Owner:
    """One slot; on lost proof or unconfirmed cleanup construct a fresh owner.

    Timeout values below are conservative prototype policy, not server defaults.
    The host must also enforce the actual tokenizer/context budget at submit.
    """
    def __init__(self, binding=None, plan=None, host: Host | None = None, *, clock=time.monotonic):
        self._binding, self._plan, self._host, self._clock = binding, plan, host, clock
        self._enabled = bool(_binding(binding) and _plan(plan) and host is not None)
        self._failed = self._cleanup_failed = self._closing = self._inside = False
        self._proof = self._active = self._cancel = self._error = self._shutdown_task = None
        self._idle = WeakSet()
        self._tool_hold = None
        self._tool_attempts = WeakSet()
        self._requested_cancel = False
        self._accepted_idle: Idle | None = None

    def _call(self, method, *args):
        if self._inside:
            return _FAILED
        self._inside = True
        try:
            return getattr(self._host, method)(*args)
        except (Exception, asyncio.CancelledError):
            return _FAILED  # never propagate arbitrary host diagnostics
        finally:
            self._inside = False

    def _read(self):
        if not self._enabled or self._failed or self._closing or self._inside:
            return None
        b, p = self._binding, self._plan
        # Refuse a spent R2 host before observation or allocating an Attempt.
        # The admitted turn still revalidates its proof through WORKER_DONE.
        if (self._active is None and _native_plan(p)
                and self._call("native_available", b) is not True):
            return None
        obs = self._call("observe", b)
        if obs is None and self._proof is None:
            return None
        if (type(obs) is Observation and obs.binding is b and obs.process_live is True
                and obs.worker_process is b.process and obs.listener_process is b.process
                and obs.mapped_source_verified is True and obs.executable_verified is True
                and obs.facts is not p and _plan(obs.facts) and obs.facts == p
                and type(obs.loaded_at) is int and 0 < obs.loaded_at < 2**53
                and _hex(obs.receipt_sha256) and obs.receipt_sha256 not in
                (p.model_sha256, p.executable_sha256, p.manifest_sha256,
                 p.config_sha256, p.template_sha256, p.archive_sha256)):
            proof = (obs.receipt_sha256, obs.loaded_at)
            if self._proof is None or self._proof == proof:
                self._proof = proof
                return "df-" + p.model_sha256, obs.loaded_at
        self._failed = True
        self._abort()
        return None

    def discover(self):
        self.tick()
        return self._read()

    def _tool_context_current(self, host):
        return (self._host is host and self._enabled and not self._inside
                and not self._closing and not self._failed)

    def _claim_tool(self, host, attempt, *, loop, cutoff):
        """Local exclusivity only; no worker admission or cleanup receipt."""
        if (asyncio.get_running_loop() is not loop or type(cutoff) is not float
                or not math.isfinite(cutoff) or not loop.time() < cutoff
                or not self._tool_context_current(host) or self._active is not None
                or self._tool_hold is not None or type(attempt) is not Attempt
                or attempt.binding is not self._binding or attempt in self._idle
                or attempt in self._tool_attempts):
            return None
        task = asyncio.current_task()
        if task is None:
            return None
        hold = _ToolHold(attempt, loop, cutoff, task, loop.create_future())
        self._tool_attempts.add(attempt)
        self._tool_hold = hold
        return hold

    def _tool_hold_current(self, hold, *, host):
        return (hold is self._tool_hold and type(hold) is _ToolHold
                and asyncio.get_running_loop() is hold.loop and asyncio.current_task() is hold.task
                and hold.loop.time() < hold.cutoff and self._tool_context_current(host))

    def _release_tool(self, hold):
        if hold is self._tool_hold and asyncio.current_task() is hold.task:
            self._tool_hold = None
            if not hold.retired.done():
                hold.retired.set_result(None)

    def start(self, model: str, messages: tuple[tuple[str, str], ...]):
        current = self.discover()
        if current is None:
            raise Unavailable()
        if type(model) is not str or model != current[0]:
            raise UnknownModel()
        if self._active is not None or self._tool_hold is not None:
            raise Busy()
        if not (type(messages) is tuple and 0 < len(messages) <= 64 and
                all(type(m) is tuple and len(m) == 2 and type(m[0]) is str and
                    m[0] in ("user", "assistant", "developer", "system") and
                    type(m[1]) is str and m[1].strip() for m in messages)):
            raise Unavailable()
        if self._read() != current:  # revalidate immediately before same-turn handoff
            raise Unavailable()
        if self._tool_hold is not None:
            raise Busy()
        h = self._active = Attempt(self._binding)
        now = self._clock()
        self._deadline, self._total = now + 60, now + 180
        self._seq, self._bytes, self._nonblank, self._reason = 1, 0, False, None
        if self._call("submit", h, messages) is not True:
            self._abort()  # acceptance uncertain, even on exception
            raise SubmissionUnconfirmed(h)
        return h

    def drained(self, handle):
        return type(handle) is Attempt and handle in self._idle

    def _release(self):
        self._idle.add(self._active)
        self._active = self._cancel = None

    def _unconfirmed(self):
        self._failed = self._cleanup_failed = True

    def cancel(self, handle):
        self._cancel_active(handle, requested=True)

    def _cancel_active(self, handle, *, requested=False):
        if self._inside or handle is None or handle is not self._active or self._cancel:
            return
        self._cancel = Cancel(handle)
        now = self._clock()
        self._requested_cancel = requested and _native_plan(self._plan)
        # An expired turn needs cleanup even if tick() has not run yet.
        # Do not promote that cleanup to a caller-initiated R2 receipt.
        if self._requested_cancel and now >= min(self._deadline, self._total):
            self._requested_cancel = False
            self._error, self._error_kind = handle, "timeout"
        self._cancel_by = now + 3
        if self._call("cancel", self._cancel) is not True:
            self._unconfirmed()

    def _abort(self, kind="error"):
        if self._active is not None:
            self._error = self._active
            self._error_kind = kind
            self._cancel_active(self._active)

    def tick(self):
        if self._inside or self._active is None or self._cleanup_failed:
            return
        if self._cancel is None:
            if self._clock() >= min(self._deadline, self._total):
                self._abort("timeout")
            return
        if self._clock() >= self._cancel_by:
            self._unconfirmed()
            return
        ack = self._call("poll_cancel", self._cancel)
        if ack is None:
            return
        if (type(ack) is not Idle or ack.cancellation is not self._cancel or
                ack.quiescent is not True or self._clock() >= self._cancel_by):
            self._unconfirmed()
        else:
            if self._requested_cancel:
                self._accepted_idle = ack
            self._release()

    def _consume_cancel_idle(self, host, attempt: Attempt, ack: Idle) -> bool:
        """Only the exact host may match its original receipt after acceptance."""
        if (self._host is not host or self._inside or self._closing or self._failed
                or self._active is not None or self._accepted_idle is not ack
                or type(ack) is not Idle or ack.cancellation.attempt is not attempt
                or not self.drained(attempt)):
            return False
        self._accepted_idle = None
        return True

    def poll(self, handle):
        if self._inside or handle is None:
            return None
        self.tick()
        if handle is self._error:
            self._error = None
            return Event(handle, self._error_kind)
        if handle is not self._active or self._cancel is not None:
            return None
        if self._read() is not None:
            f = self._call("poll", handle)
            if f is None:
                return None
            if type(f) is Frame and f.attempt is not handle:
                return None  # late native callback from another request
            if self._read() is None:
                self._error = None
                return Event(handle, "error")
            now = self._clock()
            if now >= min(self._deadline, self._total):
                self._cancel_active(handle)
                return Event(handle, "timeout")
            if (type(f) is Frame and type(f.seq) is int and f.seq == self._seq
                    and type(f.kind) is str and type(f.text) is str and type(f.idle) is bool):
                self._seq += 1
                if f.kind == "TEXT" and self._reason is None and not f.idle:
                    if f.text and len(f.text) <= 262144 and f.seq <= 4096 and "\0" not in f.text:
                        try:
                            self._bytes += len(f.text.encode("utf-8"))
                        except UnicodeError:
                            self._bytes = 262145
                        if self._bytes <= 262144:
                            self._nonblank |= bool(f.text.strip())
                            self._deadline = now + 30
                            return Event(handle, "delta", f.text)
                elif (not f.text and self._nonblank and f.kind in ("STOP", "LENGTH")
                      and self._reason is None and not f.idle):
                    self._reason = f.kind.lower()
                    self._deadline = now + 5
                    return None
                elif f.kind == "WORKER_DONE" and not f.text and f.idle and self._reason:
                    self._release()
                    return Event(handle, self._reason)
        self._abort()
        self._error = None
        return Event(handle, "error")

    async def shutdown(self):
        """Application Quit only. Each waiter joins the same retained cleanup.

        Cancelling a waiter does not cancel or restart native work. Keep the
        owner loop alive until this task settles. HTTP stop is independent.
        """
        if not self._enabled or self._inside:
            return False
        if self._shutdown_task is None:
            loop = asyncio.get_running_loop()
            self._closing = True  # block admission before yielding to another task
            # Publish the exact Stop task before an eager coroutine may run it.
            # For a normal task the Future is already done when it first runs,
            # so this gate adds no scheduler turn to ordinary shutdown.
            published = loop.create_future()
            self._shutdown_task = loop.create_task(self._quit_once(published))
            published.set_result(None)
        task = self._shutdown_task
        if task.done():
            return not task.cancelled() and task.result() is True
        return await asyncio.shield(task)

    async def _quit_once(self, published: asyncio.Future[None]):
        try:
            await published
            self._cancel_active(self._active)
            hard_limit = time.monotonic() + 4
            held = self._tool_hold
            if held is not None:
                # Retire only the original local tool transport before asking
                # for worker Stop. Local cancellation is not native Idle.
                held.task.cancel()
                await asyncio.wait((held.retired,), timeout=max(0, hard_limit - time.monotonic()))
                if self._tool_hold is not None or time.monotonic() >= hard_limit:
                    self._unconfirmed()
            while self._cancel and not self._cleanup_failed:
                self.tick()
                if self._cancel and not self._cleanup_failed:
                    if time.monotonic() >= hard_limit:
                        self._unconfirmed()
                        break
                    await asyncio.sleep(0.01)

            stop = Stop(self._binding)
            deadline = self._clock() + 5
            hard_limit = time.monotonic() + 5

            def in_time():
                # The second bound covers a stalled injected clock.
                return self._clock() < deadline and time.monotonic() < hard_limit

            if self._call("stop", stop) is not True:
                return False
            while in_time():
                ack = self._call("poll_stop", stop)
                if not in_time():  # a callback can cross the deadline
                    return False
                if ack is not None:
                    return (type(ack) is Stopped and ack.stop is stop
                            and ack.worker_exited is True and ack.worker_port_closed is True
                            and not self._cleanup_failed and self._active is None
                            and self._tool_hold is None)
                await asyncio.sleep(0.01)
        except (Exception, asyncio.CancelledError):
            # Internal failure or loop teardown: never retry an uncertain Stop.
            return False
        return False


# Native cancel
# Private, one-shot receipt reader for the pinned Linux R2 QA worker.
#
# The native launcher must pass the unnamed channel it exclusively owns and
# revalidate the live incarnation, executable, listener and inherited endpoint.
# Neither HTTP data alone nor this reader authorizes a retry.

_ACTIVE = re.compile(rb"DF15/1 ACTIVE 0 (0|[1-9][0-9]{0,9}) (chatcmpl-[a-zA-Z0-9]{32})")
_CANCELLED = {"error": {"code": 500, "message": "QA request cancelled", "type": "server_error"}}


def _endpoint(channel):
    if (channel.family != socket.AF_UNIX or channel.gettimeout() != 0.0
            or channel.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_SEQPACKET
            or channel.getsockname() or channel.getpeername()):
        raise Unavailable()
    stat = os.fstat(channel.fileno())
    return stat.st_dev, stat.st_ino


class NativeCancel:
    """One active lease; no other request or FD may complete this receipt."""

    def __init__(self, channel, binding, observe, clock):
        self._channel, self._endpoint = channel, _endpoint(channel)
        self._binding, self._observe, self._clock = binding, observe, clock
        self._attempt = self._ticket = self._expected = self._lease = None
        self._completion = self._deadline = None
        self._applied = self._quiescent = self._retired = self._failed = False

    def fail(self):
        self._failed = True

    def _check(self, attempt):
        if (self._failed or type(attempt) is not Attempt or attempt.binding is not self._binding
                or (self._attempt is not None and attempt is not self._attempt)
                or (self._deadline is not None and self._clock() >= self._deadline)
                or _endpoint(self._channel) != self._endpoint
                or self._observe(self._binding) is not True
                # A live observation may outlast the original endpoint behind this fd.
                or _endpoint(self._channel) != self._endpoint
                # The observation itself must finish within the same budget.
                or (self._deadline is not None and self._clock() >= self._deadline)):
            self.fail()
            raise Unavailable()

    def _read(self):
        try:
            data, auxiliary, flags, _ = self._channel.recvmsg(160, 0, socket.MSG_DONTWAIT)
        except BlockingIOError:
            return None
        if not data or auxiliary or flags:
            self.fail()
            raise Unavailable()
        return data

    def bind_text(self, attempt, completion):
        """Call only for a nonblank delta on the independently bound stream."""
        self._check(attempt)
        if self._lease is not None:
            if completion != self._completion:
                self.fail()
                raise Unavailable()
            return True
        if self._attempt is None:
            self._attempt, self._completion = attempt, completion
            self._deadline = self._clock() + 2
        elif completion != self._completion:
            self.fail()
            raise Unavailable()
        data = self._read()
        if data is None:
            return False
        m = _ACTIVE.fullmatch(data)
        if (not m or int(m[1]) > 2147483647
                or type(completion) is not str or m[2].decode("ascii") != completion):
            self.fail()
            raise Unavailable()
        self._check(attempt)
        self._lease = data.removeprefix(b"DF15/1 ACTIVE ")
        self._deadline = None
        return True

    def request(self, ticket):
        if type(ticket) is not Cancel or ticket.attempt is not self._attempt or self._lease is None:
            self.fail()
            raise Unavailable()
        self._check(ticket.attempt)
        if self._ticket is not None or self._read() is not None:
            self.fail()
            raise Unavailable()
        self._ticket = ticket
        self._expected = self._lease + b" " + secrets.token_hex(16).encode("ascii")
        self._deadline = self._clock() + 2
        data = b"DF15/1 CANCEL " + self._expected
        if self._channel.send(data, socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL) != len(data):
            self.fail()
            raise Unavailable()
        self._check(ticket.attempt)

    def requested(self, attempt):
        return self._ticket is not None and self._ticket.attempt is attempt

    def retire(self, attempt):
        """Call only after exact cancellation error, complete framing and close."""
        self._check(attempt)
        if not self.requested(attempt) or self._retired:
            self.fail()
            raise Unavailable()
        self._retired = True

    def poll(self, ticket):
        if ticket is not self._ticket or self._expected is None:
            self.fail()
            raise Unavailable()
        self._check(ticket.attempt)
        data = self._read()
        if data is not None:
            prefix = b"DF15/1 QUIESCENT " if self._applied else b"DF15/1 CANCEL_APPLIED "
            if self._quiescent or not hmac.compare_digest(data, prefix + self._expected):
                self.fail()
                raise Unavailable()
            self._check(ticket.attempt)
            if self._applied:
                self._quiescent = True
            else:
                self._applied = True
        if self._quiescent and self._retired:
            if self._read() is not None:
                self.fail()
                raise Unavailable()
            self._check(ticket.attempt)
            self._expected = None
            return Idle(ticket, True)
        return None

    @property
    def audit(self):
        """Redacted metadata: no raw completion ID, packet, key or prompt."""
        return self._applied, self._quiescent, self._retired


# Linux host
# Opt-in Linux review connector. No discovery, download, spawn or retry.
#
# One previously verified dedicated b13171 worker, one event loop, one request
# per worker connection. The public listener aggregates the same worker SSE for
# JSON. Neither an alias, a TCP close nor [DONE] is native execution proof.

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
            offered = None if native_channel is None else _endpoint(native_channel)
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
                _require(_endpoint(native_channel) == offered)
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
