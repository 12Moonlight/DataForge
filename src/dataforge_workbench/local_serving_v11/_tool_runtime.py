"""Private connector for a *pre-authorized* selected tool runtime.

The outer native owner must supply independently observed effective tool
capability and admit each exact body to its existing single inference slot.
A normal text Authority implements neither optional tool method. This is
not a launcher, a provider issuer, an HTTP route, or a tool executor.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import math
import re
import socket

from . import linux_host
from ._http import Request, Response
from ._tool_provider import ToolExchange, ToolIdle, ToolLoad, ToolProfile, _shape
from .owner import Attempt, Observation, Owner, Unavailable, _hex

_MAX_JSON = 262144
_LOCAL = "127.0.0.1"


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class ToolAdmission:
    """Trusted single-use admission to the owner slot, never wire metadata.

    admit_tool must atomically reserve this exact native attempt, check its
    original owner binding + live allowed effective profile, and enforce the
    actual tokenizer/template and output budget for this exact body.
    """
    attempt: Attempt
    profile: ToolProfile
    phase: str
    body: bytes
    deadline: float


class SelectedToolRuntime:
    """One scoped b13171 buffered call and at most one separately admitted follow-up."""
    __slots__ = ("_host", "_owner", "_profile", "_authority", "_observe_tools", "_admit_tool",
                 "_authorized", "_loop", "_deadline", "_receipt", "_pins",
                 "_started", "_exchange", "_idle_receipt")

    def __init__(self, host, profile, *, authorized, deadline):
        loop = asyncio.get_running_loop()
        if (type(host) is not linux_host.LinuxHost or type(profile) is not ToolProfile
                or getattr(host, "_loop", None) is not loop or not host._ready
                or host._native is not None or host._binding is not profile.binding
                or host._plan is not profile.plan or not callable(authorized)
                or type(deadline) is not float or not math.isfinite(deadline)
                or not loop.time() < deadline):
            raise Unavailable()
        owner = host._review_owner_ref() if host._review_owner_ref is not None else None
        if type(owner) is not Owner or not owner._tool_context_current(host):
            raise Unavailable()
        r = host._receipt
        if (r.model_alias != profile.upstream_model or r.loaded_at != profile.loaded_at
                or r.receipt_sha256 != profile.receipt_sha256):
            raise Unavailable()
        authority = host._authority
        task = asyncio.current_task()
        self._pending_cancel(task)
        try:
            observe = getattr(authority, "observe_tool", None)
        finally:
            self._pending_cancel(task)
        try:
            admit = getattr(authority, "admit_tool", None)
        finally:
            self._pending_cancel(task)
        if not callable(observe) or not callable(admit):
            raise Unavailable()  # stock text authority's default
        self._host, self._owner, self._authority, self._profile = host, owner, authority, profile
        self._receipt, self._pins = r, host._pins
        self._observe_tools, self._admit_tool = observe, admit
        self._authorized, self._loop, self._deadline = authorized, loop, deadline
        self._started = False
        self._exchange = self._idle_receipt = None

    def _timely(self):
        try:
            return asyncio.get_running_loop() is self._loop and self._loop.time() < self._deadline
        except RuntimeError:
            return False

    @staticmethod
    def _pending_cancel(task):
        if asyncio.current_task() is not task:
            raise Unavailable()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError

    def _checkpoint(self, task):
        self._pending_cancel(task)
        if not self._timely():
            raise Unavailable()
        self._pending_cancel(task)

    def _checked_call(self, task, call, /, *args, **kwargs):
        self._checkpoint(task)
        try:
            result = call(*args, **kwargs)
        finally:
            # A synchronous trusted callback may cancel its task and still
            # return a positive receipt, or fault before the next await.
            self._pending_cancel(task)
        self._checkpoint(task)
        return result

    def _current(self, binding):
        h = self._host
        return (self._timely() and h._ready and h._authority is self._authority
                and h._review_owner_ref is not None and h._review_owner_ref() is self._owner
                and self._owner._tool_context_current(h)
                and h._receipt is self._receipt and h._pins is self._pins
                and h._binding is binding and h._plan is self._profile.plan
                and h._native is None and not h._native_used and binding is self._profile.binding)

    def _credential_current(self, credential):
        binding = self._profile.binding
        if not self._current(binding):
            return False
        task = asyncio.current_task()
        allowed = self._checked_call(task, self._authorized, credential)
        return allowed is True and self._current(binding)

    def _load(self, binding):
        if not self._current(binding):
            return None
        task = asyncio.current_task()
        actual = self._checked_call(task, self._host.observe, binding)
        if type(actual) is not Observation or not self._current(binding):
            return None
        extra = self._checked_call(task, self._observe_tools, binding)
        if (type(extra) is ToolLoad and type(extra.load) is Observation and extra.load == actual
                and self._current(binding)):
            return extra
        return None

    def _check(self, credential, *, held=None):
        load = self._load(self._profile.binding)
        if (type(load) is not ToolLoad or not _hex(load.tool_template_sha256)
                or load.tool_template_sha256 != self._profile.tool_template_sha256
                or not self._credential_current(credential)
                or (held is not None and (self._host._active is not held.attempt
                    or not self._owner._tool_hold_current(held, host=self._host)))):
            raise Unavailable()

    def _idle(self, attempt, completion):
        self._checkpoint(asyncio.current_task())
        receipt = self._idle_receipt
        if (type(receipt) is ToolIdle and receipt.attempt is attempt
                and receipt.native_completion == completion):
            self._idle_receipt = None
            return receipt
        return None

    def _clear_idle_for(self, attempt):
        receipt = self._idle_receipt
        if type(receipt) is ToolIdle and receipt.attempt is attempt:
            self._idle_receipt = None

    async def first(self, *, request, response, attempt, declaration, max_tokens):
        task = asyncio.current_task()
        if task is None:
            raise Unavailable()
        self._checkpoint(task)
        if self._started or type(request) is not Request or type(response) is not Response:
            raise Unavailable()
        self._started = True  # before eager callback code can reenter this entry point
        try:
            # The caller supplies the already selected Owner Attempt; no API
            # payload or model metadata creates a worker-scoped admission.
            exchange = self._checked_call(
                task, ToolExchange, profile=self._profile, observation=self._load, idle=self._idle,
                authorized=self._credential_current, attempt=attempt, credential=request.credential,
                declaration=declaration, deadline=self._deadline,
            )
            self._exchange = exchange
            body = self._checked_call(task, exchange.request_call, request=request, response=response,
                                      max_tokens=max_tokens)
            reply = await self._exchange_native(attempt, body, "call", request.credential)
            self._checkpoint(task)
            published = await exchange.publish_call(request=request, response=response, body=reply)
            self._checkpoint(task)
            return published
        finally:
            self._clear_idle_for(attempt)  # never clear another phase's receipt

    async def next(self, *, attempt, credential, result, continuation):
        task = asyncio.current_task()
        if task is None:
            raise Unavailable()
        self._pending_cancel(task)
        exchange = self._exchange
        if exchange is None or not self._timely():
            return None
        body = self._checked_call(task, exchange.request_after_result, attempt=attempt,
                                  credential=credential, result=result, continuation=continuation)
        if body is None:
            return None  # rejected input owns no native receipt to clear
        try:
            reply = await self._exchange_native(continuation, body, "continuation", credential)
            self._checkpoint(task)
            return self._checked_call(task, exchange.accept_text, attempt=continuation, body=reply)
        finally:
            self._clear_idle_for(continuation)

    async def _exchange_native(self, attempt, body, phase, credential):
        task = asyncio.current_task()
        if task is None:
            raise Unavailable()
        self._checkpoint(task)
        h = self._host
        if (type(attempt) is not Attempt or not self._current(attempt.binding)
                or h._active is not None or h._task is not None or h._writer is not None or h._queue):
            raise Unavailable()
        # One original Owner sees the same hold as its ordinary text route.
        # Transfer to the concrete host slot without yielding. This hold is
        # not authorization: the native provider must still separately admit.
        self._checkpoint(task)
        hold = self._owner._claim_tool(h, attempt, loop=self._loop, cutoff=self._deadline)
        if hold is None:
            self._pending_cancel(task)
            raise Unavailable()
        r, p = self._receipt, self._profile.plan
        writer = None
        proven_idle = False
        try:
            self._checkpoint(task)  # even a cancelled claim still gets exact cleanup
            h._active, h._task = attempt, task
            async with asyncio.timeout_at(self._deadline):
                self._check(credential, held=hold)
                admission = self._checked_call(
                    task, self._admit_tool, attempt, self._profile, phase, body, self._deadline,
                )
                if (type(admission) is not ToolAdmission or admission.attempt is not attempt
                        or admission.profile is not self._profile or admission.body is not body
                        or type(admission.phase) is not str or admission.phase != phase
                        or type(admission.deadline) is not float or admission.deadline != self._deadline):
                    raise Unavailable()
                self._check(credential, held=hold)
                self._checkpoint(task)
                pins = await asyncio.to_thread(linux_host._probe, r, p, self._pins)
                self._checkpoint(task)
                if pins != self._pins:
                    raise Unavailable()
                self._check(credential, held=hold)
                self._checkpoint(task)
                reader, writer = await asyncio.open_connection(
                    _LOCAL, r.port, family=socket.AF_INET, flags=socket.AI_NUMERICHOST,
                    limit=linux_host._LINE)
                self._checkpoint(task)  # exact writer already held for finally
                self._check(credential, held=hold)
                if h._task is not task or h._writer is not None:
                    raise Unavailable()
                h._writer = writer
                if self._checked_call(task, writer.get_extra_info, "peername") != (_LOCAL, r.port):
                    raise Unavailable()
                ip, client_port = self._checked_call(task, writer.get_extra_info, "sockname")
                if ip != _LOCAL:
                    raise Unavailable()
                while True:
                    self._checkpoint(task)
                    pins = await asyncio.to_thread(linux_host._probe, r, p, self._pins, client_port)
                    self._checkpoint(task)
                    if pins is not None:
                        if pins != self._pins:
                            raise Unavailable()
                        break
                    await asyncio.sleep(.01)
                self._check(credential, held=hold)
                key = self._checked_call(task, self._authority.worker_key, self._profile.binding)
                if type(key) is not str or not re.fullmatch(r"[A-Za-z0-9._~-]{16,256}", key):
                    raise Unavailable()
                self._check(credential, held=hold)
                header = ("POST /v1/chat/completions HTTP/1.1\r\n"
                          f"Host: {_LOCAL}:{r.port}\r\nConnection: close\r\n"
                          "Accept: application/json\r\nContent-Type: application/json\r\n"
                          f"Content-Length: {len(body)}\r\nAuthorization: Bearer {key}\r\n\r\n")
                self._checked_call(task, writer.write, header.encode("ascii") + body)
                del key, header
                await writer.drain()
                self._checkpoint(task)
                chunks = bytearray()
                async for part in linux_host._body(reader, media_type="application/json", limit=_MAX_JSON):
                    chunks.extend(part)
                self._checkpoint(task)
                tail = await reader.read(1)
                self._checkpoint(task)
                if tail != b"":
                    raise Unavailable()
                exact = bytes(chunks)
                completion, _, _ = _shape(self._profile, exact)
                self._checked_call(task, writer.close)
                await writer.wait_closed()
                self._checkpoint(task)
                if h._writer is writer:
                    h._writer = None
                while True:
                    self._check(credential, held=hold)
                    idle = self._checked_call(task, self._authority.idle, attempt, completion)
                    if idle is not None:
                        if idle is not True:
                            raise Unavailable()
                        break
                    await asyncio.sleep(.01)
                self._checkpoint(task)
                pins = await asyncio.to_thread(linux_host._probe, r, p, self._pins)
                self._checkpoint(task)
                if pins != self._pins:
                    raise Unavailable()
                self._check(credential, held=hold)
                self._checkpoint(task)
                self._idle_receipt = ToolIdle(attempt, completion, True)
                proven_idle = True
                return exact
        except asyncio.CancelledError:
            raise
        except Exception:
            self._pending_cancel(task)
            raise Unavailable() from None  # no worker JSON, key, paths or diagnostics
        finally:
            try:
                if writer is not None and not proven_idle:
                    writer.transport.abort()
            finally:
                if h._writer is writer:
                    h._writer = None
                if h._active is attempt and h._task is task:
                    if not proven_idle:
                        h._ready = False  # no next admission or inferred cleanup
                    h._active = h._task = None
                self._owner._release_tool(hold)
