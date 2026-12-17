"""Local API 1.1: injectable, fail-closed owner for one verified Linux CPU load.

No runtime discovery, spawn, transport, key, file access or implicit fallback.
Only the shared host may construct this object. Run on one serialized owner loop;
call tick even during silence. Host methods must be bounded, nonblocking, and
authenticate native identities before returning *the original* Python handles.
An HTTP listener borrows this owner; shutdown is for explicit application quit.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import math
import re
import time
from typing import Protocol
from weakref import WeakSet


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
