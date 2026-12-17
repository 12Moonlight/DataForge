"""Tool provider, policy verification and execution."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
import secrets
import socket
from contextvars import Context
from dataclasses import dataclass

from . import owner as linux_host
from .owner import (
    Attempt,
    Binding,
    LinuxHost,
    Observation,
    Owner,
    Plan,
    Receipt,
    Unavailable,
    _binding,
    _hex,
    _plan,
)
from .server import (
    PendingToolResult,
    Request,
    Response,
    ToolDeclaration,
    _need,
    _unique,
)

# Tool provider
# Private buffered llama.cpp tool bridge, without a launcher or HTTP route.
#
# Only an already trusted native host may construct an exchange. The host still
# owns the single slot, tokenizer admission, authenticated socket and original
# Owner deadlines. Its separate load/idle observations must be independent of
# the HTTP response, `/props`, requested flags or a caller-supplied profile.
# The host also supplies live listener credential validation, not just a digest
# snapshot. This never sends requests to a worker or enables the stock listener.

_COMMIT = "88405c1afe4557e6e90e078650d94d61a3a568aa"
_BODY = 262144
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_NATIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True, slots=True, repr=False)
class ToolProfile:
    """Expected pins from the host, never descriptive claims from the worker."""
    binding: Binding
    plan: Plan
    loaded_at: int
    receipt_sha256: str
    tool_template_sha256: str
    upstream_model: str


@dataclass(frozen=True, slots=True, repr=False)
class ToolLoad:
    """Fresh independent observation of the already owned effective tool load."""
    load: Observation
    tool_template_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class ToolIdle:
    """Independently observed idle for one exact attempt and native reply."""
    attempt: Attempt
    native_completion: str
    quiescent: bool


def _text(s, limit):
    return (type(s) is str and 0 < len(s) <= limit and s.strip() and "\0" not in s
            and len(s.encode("utf-8")) <= limit)


def _dump(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    _need(len(data) <= _BODY)
    return data


def _shape(profile, body):
    _need(type(body) is bytes and 0 < len(body) <= _BODY)
    obj = json.loads(body.decode("utf-8"), object_pairs_hook=_unique,
                     parse_constant=lambda _: _need(False))
    required = {"id", "model", "object", "created", "choices"}
    _need(type(obj) is dict and required <= obj.keys() <= required | {
        "system_fingerprint", "usage", "timings",
    } and obj["object"] == "chat.completion" and obj["model"] == profile.upstream_model
          and type(obj["created"]) is int and 0 <= obj["created"] < 2**53
          and type(obj["id"]) is str and _NAME.fullmatch(obj["id"])
          and type(obj["choices"]) is list and len(obj["choices"]) == 1)
    item, = obj["choices"]
    fields = {"index", "finish_reason", "message"}
    _need(type(item) is dict and fields <= item.keys() <= fields | {"logprobs"}
          and item.get("logprobs") is None and type(item["index"]) is int and item["index"] == 0)
    return obj["id"], item["finish_reason"], item["message"]


def _tool_schema(decl):
    # Reconstruct only the validated schema; do not echo arbitrary prompt text
    # or descriptions into the worker template.
    props = {name: {"type": "integer", "minimum": lo, "maximum": hi}
             for name, lo, hi in decl.arguments}
    return [{"type": "function", "function": {"name": decl.name, "strict": True,
             "parameters": {"type": "object", "properties": props,
                            "required": list(props), "additionalProperties": False}}}]


class ToolExchange:
    """One tool call, one caller result, then a separate model attempt.

    No dispatch or credential extraction: requests are bytes for the existing
    authenticated bounded transport. The host must not send them unless it
    separately admits that exact attempt against its effective tokenizer/slot.
    While the client calculates, the first inference must already be idle.
    """
    __slots__ = ("_scope", "_observe", "_idle", "_authorized", "_loop", "_deadline", "_attempt",
                 "_credential", "_decl", "_rows", "_max_tokens", "_stage",
                 "_pending", "_native_id", "_completion", "_continuation",
                 "_public_request", "_public_response", "_writer")

    def __init__(self, *, profile, observation, idle, authorized, attempt, credential,
                 declaration, deadline):
        loop = asyncio.get_running_loop()
        _need(type(profile) is ToolProfile and _binding(profile.binding) and _plan(profile.plan)
              and profile.plan.runtime_build == "b13171" and profile.plan.runtime_commit == _COMMIT
              and type(profile.loaded_at) is int and 0 < profile.loaded_at < 2**53
              and _hex(profile.receipt_sha256) and _hex(profile.tool_template_sha256)
              and profile.receipt_sha256 not in (profile.plan.model_sha256, profile.plan.template_sha256,
                  profile.plan.executable_sha256, profile.plan.config_sha256,
                  profile.plan.manifest_sha256, profile.plan.archive_sha256,
                  profile.tool_template_sha256)
              and type(profile.upstream_model) is str and _NAME.fullmatch(profile.upstream_model)
              and type(attempt) is Attempt and attempt.binding is profile.binding
              and type(credential) is bytes and len(credential) == 32
              and type(declaration) is ToolDeclaration and callable(observation) and callable(idle)
              and callable(authorized)
              and type(deadline) is float and math.isfinite(deadline) and loop.time() < deadline)
        _need(ToolDeclaration.from_wire(_tool_schema(declaration)) == declaration)
        self._scope, self._observe, self._idle = profile, observation, idle
        self._authorized = authorized
        self._loop, self._deadline, self._attempt = loop, deadline, attempt
        self._credential, self._decl = credential, declaration
        self._stage, self._pending, self._continuation = "new", None, None
        self._check()

    def _in_time(self):
        try:
            return asyncio.get_running_loop() is self._loop and self._loop.time() < self._deadline
        except RuntimeError:
            return False

    def _caller_current(self):
        # The exact digest correlates this exchange but cannot prove the
        # credential remains enrolled after a trusted observer yields control.
        try:
            _need(self._in_time() and self._authorized(self._credential) is True and self._in_time())
        except asyncio.CancelledError:
            self._stage = "closed"
            raise
        except Exception:
            self._stage = "closed"
            raise ValueError from None

    def _check(self):
        try:
            self._caller_current()
            p = self._scope
            got = self._observe(p.binding)
            _need(type(got) is ToolLoad and _hex(got.tool_template_sha256)
                  and got.tool_template_sha256 == p.tool_template_sha256)
            obs = got.load
            _need(type(obs) is Observation and obs.binding is p.binding and obs.facts is not p.plan
                  and _plan(obs.facts) and obs.facts == p.plan and obs.process_live is True
                  and obs.worker_process is p.binding.process and obs.listener_process is p.binding.process
                  and obs.mapped_source_verified is True and obs.executable_verified is True
                  and type(obs.loaded_at) is int and obs.loaded_at == p.loaded_at
                  and _hex(obs.receipt_sha256) and obs.receipt_sha256 == p.receipt_sha256
                  and self._in_time())
            self._caller_current()
        except asyncio.CancelledError:
            self._stage = "closed"
            raise
        except Exception:
            self._stage = "closed"
            raise ValueError from None

    def _proof(self, attempt, native_completion):
        self._check()
        ack = self._idle(attempt, native_completion)
        _need(type(ack) is ToolIdle and ack.attempt is attempt
              and type(ack.native_completion) is str and ack.native_completion == native_completion
              and ack.quiescent is True)
        self._check()

    def _request(self, rows, choice):
        return _dump({"model": self._scope.upstream_model, "stream": False,
                      "max_tokens": self._max_tokens, "messages": rows,
                      "tools": _tool_schema(self._decl), "tool_choice": choice,
                      "parallel_tool_calls": False})

    def _same_public_exchange(self, request, response):
        return (request is self._public_request and response is self._public_response
                and response.writer is self._writer and not response.streaming)

    def request_call(self, *, request, response, max_tokens):
        _need(self._stage == "new")
        self._stage = "closed"
        _need(type(request) is Request and type(response) is Response and not response.streaming
              and request.stream is False and request.model == "df-" + self._scope.plan.model_sha256
              and type(request.credential) is bytes and len(request.credential) == 32
              and hmac.compare_digest(request.credential, self._credential))
        self._public_request, self._public_response, self._writer = request, response, response.writer
        self._check()
        messages = request.messages
        _need(type(max_tokens) is int and 0 < max_tokens < self._scope.plan.context
              and type(messages) is tuple and 1 <= len(messages) <= 62)
        for i, row in enumerate(messages):
            _need(type(row) is tuple and len(row) == 2 and type(row[0]) is str
                  and row[0] in ("system", "developer", "user", "assistant")
                  and (i == 0 or row[0] not in ("system", "developer")) and _text(row[1], 65536))
        _need(messages[-1][0] == "user")
        self._rows, self._max_tokens = messages, max_tokens
        payload = self._request([{"role": role, "content": text} for role, text in messages], "required")
        _need(self._in_time() and self._same_public_exchange(request, response))
        self._stage = "call"
        return payload

    async def publish_call(self, *, request, response, body):
        """Serialize a completed native call on the requesting HTTP exchange."""
        _need(self._stage == "call" and self._same_public_exchange(request, response))
        self._stage = "closed"
        self._check()
        completion, reason, message = _shape(self._scope, body)
        _need(reason == "tool_calls" and type(message) is dict
              and message.keys() == {"role", "content", "tool_calls"} and message["role"] == "assistant"
              and (message["content"] is None or message["content"] == ""))
        calls = message["tool_calls"]
        _need(type(calls) is list and len(calls) == 1 and type(calls[0]) is dict)
        native_id = calls[0].get("id")
        _need(type(native_id) is str and _NATIVE_ID.fullmatch(native_id))
        # Keep a worker's ID out of the public lookup domain. b13171 frequently
        # uses a bare alphanumeric ID, but the public contract uses call_… .
        public = {**calls[0], "id": "call_" + secrets.token_hex(16)}
        pending = PendingToolResult(self._decl, [public], attempt=self._attempt,
                                    credential=self._credential)
        self._proof(self._attempt, completion)
        completion_payload = {
            "id": response.request_id, "object": "chat.completion", "created": response.created,
            "model": request.model,
            "choices": [{"index": 0, "logprobs": None, "finish_reason": "tool_calls",
                         "message": {"role": "assistant", "content": None,
                                     "tool_calls": [pending.call.wire()]}}],
        }
        self._caller_current()
        _need(self._same_public_exchange(request, response) and self._in_time())
        async with asyncio.timeout_at(self._deadline):
            await response.send(200, completion_payload)
        # Committed bytes cannot be retracted. After loss or late drain do not
        # leave a usable continuation, even if a caller received those bytes.
        self._check()
        _need(self._same_public_exchange(request, response))
        self._pending, self._native_id, self._completion = pending, native_id, completion
        self._stage = "client"
        return pending.call

    def request_after_result(self, *, attempt, credential, result, continuation):
        # Wrong attempt/credential/loop do not consume the original client's
        # result. The body is still subject to fresh separate host admission.
        if (self._stage != "client" or attempt is not self._attempt
                or type(credential) is not bytes or len(credential) != 32
                or not hmac.compare_digest(credential, self._credential)
                or type(continuation) is not Attempt or continuation is self._attempt
                or continuation.binding is not self._scope.binding):
            return None
        try:
            if asyncio.get_running_loop() is not self._loop:
                return None
        except RuntimeError:
            return None
        # Reserve this one-shot result before a trusted observer can reenter.
        self._stage = "closed"
        self._check()
        content = self._pending.take(attempt=attempt, credential=credential, result=result)
        if content is None:
            return None
        call = self._pending.call.wire()
        call["id"] = self._native_id
        rows = [{"role": role, "content": text} for role, text in self._rows]
        rows.extend(({"role": "assistant", "content": None, "tool_calls": [call]},
                     {"role": "tool", "tool_call_id": self._native_id, "content": content}))
        payload = self._request(rows, "none")
        self._caller_current()
        self._continuation, self._stage = continuation, "final"
        return payload

    def accept_text(self, *, attempt, body):
        _need(self._stage == "final" and attempt is self._continuation)
        self._stage = "closed"
        self._check()
        completion, reason, message = _shape(self._scope, body)
        _need(completion != self._completion and reason in ("stop", "length") and type(message) is dict
              and message.keys() == {"role", "content"} and message["role"] == "assistant"
              and _text(message["content"], _BODY))
        self._proof(attempt, completion)
        return reason, message["content"]


# Tool policy manifest
# Private verification input for a separately signed selected-tool policy.
#
# This compares expected, canonical bytes before a trusted signature check.
# It does not check signatures, authenticate an installed Owner, approve a
# worker, or grant an attempt. Build and installed-file evidence is not policy.

_POLICY_DOMAIN = b"dataforge.desktop.selected-tool-policy.v1\0"
_LIMIT = 8192


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _PolicyScope:
    """Same-turn host expectations only, never signed or issued proof."""

    owner: Owner
    host: LinuxHost
    receipt: Receipt
    authority: object
    pins: object
    profile: ToolProfile
    attempt: Attempt
    declaration: ToolDeclaration
    distribution_build_sha: str
    loop: asyncio.AbstractEventLoop
    cutoff: float


def _live(expected, owner, attempt):
    p, h, loop = expected.profile, expected.host, expected.loop
    return (
        asyncio.get_running_loop() is loop and loop.time() < expected.cutoff
        and owner is expected.owner and attempt is expected.attempt
        and type(owner) is Owner and type(attempt) is Attempt and type(h) is LinuxHost
        and owner._enabled and not owner._closing and not owner._failed
        and h._ready and h._native is None and not h._native_used
        and h is owner._host and h._loop is loop and h._binding is owner._binding
        and type(expected.receipt) is Receipt and h._receipt is expected.receipt
        and h._authority is expected.authority and expected.authority is not None
        and h._pins is expected.pins and expected.pins is not None
        and p.binding is h._binding and attempt.binding is p.binding
        and h._plan is owner._plan and p.plan is h._plan
    )


def _declaration(decl):
    if (type(decl) is not ToolDeclaration or type(decl.name) is not str
            or type(decl.arguments) is not tuple or len(decl.arguments) > 8
            or not all(type(row) is tuple and len(row) == 3 and type(row[0]) is str
                       and type(row[1]) is int and type(row[2]) is int for row in decl.arguments)):
        raise ValueError
    wire = _tool_schema(decl)
    if ToolDeclaration.from_wire(wire) != decl:
        raise ValueError
    return wire


def _expected_bytes(scope):
    p, plan, receipt = scope.profile, scope.profile.plan, scope.host._receipt
    if (not _binding(p.binding) or not _plan(plan)
            or plan.runtime_build != "b13171" or plan.runtime_commit != _COMMIT
            or not _hex(scope.distribution_build_sha, 40)
            or not _hex(p.tool_template_sha256)
            or type(p.loaded_at) is not int or not 0 < p.loaded_at < 2**53
            or not _hex(p.receipt_sha256) or type(p.upstream_model) is not str
            or receipt.receipt_sha256 != p.receipt_sha256 or receipt.loaded_at != p.loaded_at
            or receipt.model_alias != p.upstream_model):
        raise ValueError
    # The stable installed build and measured load pins are different facts.
    # No ephemeral identity, key, receipt, deadline or request body is signed
    # by the offline policy. The live Owner gate below is still mandatory.
    fields = {
        "distribution_build_sha": scope.distribution_build_sha,
        "runtime": {
            "build": plan.runtime_build, "commit": plan.runtime_commit,
            "archive_sha256": plan.archive_sha256, "members_sha256": plan.manifest_sha256,
            "executable_sha256": plan.executable_sha256, "model_sha256": plan.model_sha256,
            "effective_config_sha256": plan.config_sha256,
            "chat_template_sha256": plan.template_sha256,
            "effective_tool_template_sha256": p.tool_template_sha256,
        },
        "policy": {"transport": "ipv4-loopback", "remote_fallback": False,
                   "execution": "client-only", "parallel": False},
        "tools": _declaration(scope.declaration),
    }
    return _POLICY_DOMAIN + json.dumps(fields, sort_keys=True, ensure_ascii=True,
                                     separators=(",", ":")).encode("ascii") + b"\n"


def _policy_signature_input(message, *, expected, owner, attempt):
    """Return these original bytes to a future trusted verifier, or None.

    No parser-shaped data can select a verification key, renew the request
    cutoff, replace its Owner, or admit it. Even matching bytes are not proof.
    The real verifier must recheck current scope and deadline after the
    signature check, then separately obtain actual native admission.
    """
    try:
        if (type(message) is not bytes or not 0 < len(message) <= _LIMIT
                or type(expected) is not _PolicyScope
                or type(expected.profile) is not ToolProfile
                or type(expected.cutoff) is not float or not math.isfinite(expected.cutoff)
                or not _live(expected, owner, attempt)):
            return None
        if message == _expected_bytes(expected) and _live(expected, owner, attempt):
            return message
    except (Exception, asyncio.CancelledError):
        pass
    return None


# Tool policy binding
# Correlate one signed tool-policy observation with the original Owner.
#
# Only an installed native authority already bound to the exact reviewed host
# can implement the private verifier facet. Stock does not provide it; there is
# no registration, worker attempt admission or renderer/HTTP/CLI route here.

_SIGNATURE_MAX = 16 << 10


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ToolPolicyCheck:
    message: bytes
    signature: bytes
    signer: object
    cutoff: float


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ToolPolicyVerification:
    """Response of the pre-enrolled verifier, not a request DTO or lease."""

    check: _ToolPolicyCheck
    signer: object


class _InstalledToolPolicyAuthority:
    """Optional nominal facet of a genuine, previously admitted authority.

    Implementations must supply their independently enrolled policy signer
    and verify the original signed message off the Owner loop, under the
    original cutoff. Signer identity is per enrollment and never reused
    after revocation or rotation. Caller-provided keys/results are not accepted.
    """

    def _tool_policy_signer(self) -> object | None:
        return None

    async def _verify_selected_tool_policy(
        self, check: _ToolPolicyCheck,
    ) -> _ToolPolicyVerification | None:
        return None


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ObservedToolPolicy:
    """Exact private observation; cannot admit a tool or create a route."""

    _scope: _PolicyScope
    _signer: object
    _message_sha256: str


class _ToolPolicyBinding:
    """One consumption per binding on its Owner loop, not an admission."""

    __slots__ = ("_scope", "_used", "_verifier_task")

    def __init__(self, scope: _PolicyScope | None = None):
        self._scope = scope
        self._used = False
        self._verifier_task: asyncio.Task | None = None

    @staticmethod
    async def _run_verifier(authority, check):
        return await authority._verify_selected_tool_policy(check)

    def _verifier_settled(self, child):
        if self._verifier_task is child:
            self._verifier_task = None
        try:
            child.exception()  # late failures cannot become unobserved tasks or results
        except asyncio.CancelledError:
            pass

    async def verify(self, message: bytes, signature: bytes, *, owner, attempt) -> _ObservedToolPolicy | None:
        scope = self._scope
        child = None
        try:
            if (type(scope) is not _PolicyScope or asyncio.get_running_loop() is not scope.loop
                    or owner is not scope.owner or attempt is not scope.attempt or self._used):
                return None
            self._used = True  # before any native callback/reentrant coroutine
            task = asyncio.current_task()
            if (task is None or task.cancelling() or type(message) is not bytes or type(signature) is not bytes
                    or not 0 < len(signature) <= _SIGNATURE_MAX
                    or _policy_signature_input(message, expected=scope, owner=owner, attempt=attempt) is not message):
                return None

            # No verifier callback/key comes from the requester. The exact
            # scope already pinned this same authority on the original host.
            authority = scope.authority
            if not isinstance(authority, _InstalledToolPolicyAuthority):
                return None
            signer = authority._tool_policy_signer()
            if (type(signer) is not object or task.cancelling()
                    or _policy_signature_input(message, expected=scope, owner=owner, attempt=attempt) is not message):
                return None
            check = _ToolPolicyCheck(message, signature, signer, scope.cutoff)
            digest = hashlib.sha256(message).hexdigest()
            async with asyncio.timeout_at(scope.cutoff) as bound:
                if scope.loop.time() >= scope.cutoff:
                    return None
                work = self._run_verifier(authority, check)
                try:
                    child = scope.loop.create_task(work, context=Context())
                except BaseException:
                    work.close()
                    raise
                self._verifier_task = child
                child.add_done_callback(self._verifier_settled, context=Context())
                # Cancel the Owner wait independently. An adapter that catches
                # cancellation or uncancels its own task cannot clear ours.
                seen = await asyncio.shield(child)
            if (bound.expired() or task.cancelling() or type(seen) is not _ToolPolicyVerification
                    or seen.check is not check or seen.signer is not signer
                    or authority._tool_policy_signer() is not signer or task.cancelling()
                    or _policy_signature_input(message, expected=scope, owner=owner, attempt=attempt) is not message):
                return None
            return _ObservedToolPolicy(scope, signer, digest)
        except Exception:
            return None
        finally:
            if child is not None and not child.done():
                child.cancel()  # never wait for an adapter that suppresses cancellation
                # The spent binding owns it until the cleanup-only callback.


# Tool runtime
# Private connector for a *pre-authorized* selected tool runtime.
#
# The outer native owner must supply independently observed effective tool
# capability and admit each exact body to its existing single inference slot.
# A normal text Authority implements neither optional tool method. This is
# not a launcher, a provider issuer, an HTTP route, or a tool executor.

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
