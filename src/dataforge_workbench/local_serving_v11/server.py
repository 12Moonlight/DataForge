"""Tool declarations, HTTP framing and local server lifecycle."""
from __future__ import annotations

import asyncio
import hmac
import json
import math
import re
import secrets
import socket
import time
from dataclasses import dataclass, fields
from hashlib import sha256
from http import HTTPStatus
from threading import Event as ThreadEvent
from types import CoroutineType

from .owner import (
    Attempt,
    Busy,
    Event,
    Owner,
    SubmissionUnconfirmed,
    Unavailable,
    UnknownModel,
)

# Tool wire
# Strict inert tool wire values. Nothing here grants runtime capability.
#
# The current stock HTTP server recognizes declarations only to refuse them.
# A future already-authenticated adapter must independently authorize the
# exact runtime, Owner and attempt before it may use the result correlation.

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_CALL_ID = re.compile(r"call_[A-Za-z0-9_-]{1,48}")
_MIN, _MAX = -(2**31), 2**31 - 1


def _need(condition):
    if not condition:
        raise ValueError


def _unique_tool_fields(pairs):
    result = dict(pairs)
    _need(len(result) == len(pairs))
    return result


@dataclass(frozen=True, slots=True, repr=False)
class ToolDeclaration:
    name: str
    arguments: tuple[tuple[str, int, int], ...]

    @classmethod
    def from_wire(cls, tools):
        """Exactly one strict function; only bounded integer parameters."""
        _need(type(tools) is list and len(tools) == 1)
        tool = tools[0]
        _need(type(tool) is dict and tool.keys() == {"type", "function"}
              and tool["type"] == "function")
        function = tool["function"]
        _need(type(function) is dict and {"name", "parameters"} <= function.keys()
              <= {"name", "parameters", "description", "strict"})
        name = function["name"]
        description = function.get("description", "")
        _need(type(name) is str and _NAME.fullmatch(name) and function.get("strict", True) is True
              and type(description) is str and len(description) <= 256 and "\0" not in description)
        schema = function["parameters"]
        _need(type(schema) is dict and schema.keys() == {
            "type", "properties", "required", "additionalProperties",
        } and schema["type"] == "object" and schema["additionalProperties"] is False)
        props, required = schema["properties"], schema["required"]
        _need(type(props) is dict and len(props) <= 8 and type(required) is list
              and len(required) == len(props) and all(type(k) is str for k in required)
              and set(required) == props.keys())
        args = []
        for key, param in props.items():
            _need(type(key) is str and _NAME.fullmatch(key) and type(param) is dict and "type" in param
                  and param.keys() <= {"type", "minimum", "maximum"} and param["type"] == "integer")
            low, high = param.get("minimum", _MIN), param.get("maximum", _MAX)
            _need(type(low) is int and type(high) is int and _MIN <= low <= high <= _MAX)
            args.append((key, low, high))
        return cls(name, tuple(sorted(args)))

    def decode_call(self, calls):
        """Read a structured tool_calls value, never an assistant text field."""
        _need(type(calls) is list and len(calls) == 1)
        call = calls[0]
        _need(type(call) is dict and call.keys() == {"id", "type", "function"}
              and call["type"] == "function")
        ident, function = call["id"], call["function"]
        _need(type(ident) is str and _CALL_ID.fullmatch(ident)
              and type(function) is dict and function.keys() == {"name", "arguments"}
              and function["name"] == self.name)
        encoded = function["arguments"]
        _need(type(encoded) is str and encoded.isascii() and len(encoded) <= 1024)
        args = json.loads(encoded, object_pairs_hook=_unique_tool_fields)
        _need(type(args) is dict and args.keys() == {name for name, _, _ in self.arguments})
        values = []
        for name, low, high in self.arguments:
            value = args[name]
            _need(type(value) is int and low <= value <= high)
            values.append((name, value))
        return ToolCall(ident, self.name, tuple(values))


@dataclass(frozen=True, slots=True, repr=False)
class ToolCall:
    call_id: str
    name: str
    arguments: tuple[tuple[str, int], ...]

    def wire(self):
        """Inert OpenAI-compatible data for a caller-owned executor."""
        return {"id": self.call_id, "type": "function", "function": {
            "name": self.name, "arguments": json.dumps(dict(self.arguments), separators=(",", ":")),
        }}


class PendingToolResult:
    """Private one-shot correlation, not evidence of a real provider or call.

    An externally authenticated adapter must reserve only one gate per
    exact Attempt on the Owner loop. This object cannot make that reservation.
    A malformed result from the original caller spends the receipt; another
    credential, attempt or loop cannot spend it. It never runs a tool.
    """
    __slots__ = ("_attempt", "_credential", "_loop", "_spent", "_call")

    def __init__(self, declaration, calls, *, attempt, credential):
        _need(type(declaration) is ToolDeclaration and type(attempt) is Attempt
              and type(credential) is bytes and len(credential) == 32)
        self._loop = asyncio.get_running_loop()
        self._attempt, self._credential = attempt, credential
        self._call = declaration.decode_call(calls)
        self._spent = False

    @property
    def call(self):
        return self._call

    def take(self, *, attempt, credential, result):
        try:
            same_loop = asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return None
        if (not same_loop or self._spent or attempt is not self._attempt
                or type(credential) is not bytes or len(credential) != 32
                or not hmac.compare_digest(credential, self._credential)):
            return None
        self._spent = True
        _need(type(result) is dict and result.keys() == {"role", "tool_call_id", "content"})
        role, ident, content = result["role"], result["tool_call_id"], result["content"]
        _need(type(role) is str and role == "tool" and type(ident) is str and ident == self._call.call_id)
        _need(type(content) is str and 0 < len(content) <= 4096 and content.strip()
              and "\0" not in content and len(content.encode("utf-8")) <= 4096)
        return content


# Http
# Bounded, single-request HTTP/1.1 dialect. No routing or credential storage.

HEAD_LIMIT = 16_384
BODY_LIMIT = 262_144
_MODELS = "GET /v1/models HTTP/1.1"
_CHAT = "POST /v1/chat/completions HTTP/1.1"
_ALLOWED = {"host", "authorization", "content-type", "content-length",
            "accept", "accept-encoding", "user-agent", "connection"}
# Inert client metadata from the pinned synchronous SDK only. No prefix rule.
_SDK = {"x-stainless-lang", "x-stainless-package-version", "x-stainless-arch",
        "x-stainless-os", "x-stainless-runtime", "x-stainless-runtime-version",
        "x-stainless-async", "x-stainless-retry-count", "x-stainless-read-timeout"}
_MEDIA = re.compile(r'application/json(?: *; *charset *= *(?:utf-8|"utf-8"))?', re.I | re.ASCII)


class Reject(Exception):
    """Only constant codes, never input or underlying exception text."""

    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


@dataclass(frozen=True, slots=True, repr=False)
class Request:
    credential: bytes
    model: str | None = None
    messages: tuple[tuple[str, str], ...] = ()
    stream: bool = False


def fingerprint(token):
    if type(token) is not str or not re.fullmatch("[0-9a-f]{64}", token):
        raise Reject(401, "invalid_api_key")
    return sha256(token.encode("ascii")).digest()


def _head(raw, authority):
    if len(raw) > HEAD_LIMIT:
        raise Reject(431, "headers_too_large")
    line, *items = raw[:-4].decode("ascii").split("\r\n")
    if len(items) > 32:
        raise Reject(431, "headers_too_large")
    fields = {}
    for item in items:
        name, value = item.split(":", 1)
        if (not re.fullmatch(r"[A-Za-z0-9-]+", name)
                or not re.fullmatch(r"[ -~]*", value) or name.lower() in fields):
            raise Reject(400, "invalid_headers")
        fields[name.lower()] = value.strip(" ")
    metadata = fields.keys() & _SDK
    if metadata:
        if (fields.get("x-stainless-lang") != "python"
                or fields.get("x-stainless-package-version") != "1.109.1"):
            raise Reject(400, "unknown_client_profile")
        for name in metadata:
            value = fields.pop(name)
            if not value or len(value) > 128 or "," in value:
                raise Reject(400, "invalid_metadata")
    if fields.keys() - _ALLOWED or fields.get("host") != authority:
        raise Reject(403, "unsupported_authority_or_headers")
    if fields.get("connection", "close").lower() not in ("close", "keep-alive"):
        raise Reject(400, "invalid_connection")
    auth = fields.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise Reject(401, "invalid_api_key")
    credential = fingerprint(auth[7:])
    if line not in (_CHAT, _MODELS):
        raise Reject(404, "unknown_route")
    length = fields.get("content-length", "0")
    if not re.fullmatch(r"0|[1-9][0-9]{0,5}", length):
        raise Reject(400, "invalid_content_length")
    if int(length) > BODY_LIMIT:
        raise Reject(413, "invalid_body_size")
    if line == _MODELS:
        if int(length):
            raise Reject(400, "unexpected_body")
    elif "content-length" not in fields:
        raise Reject(411, "length_required")
    elif not _MEDIA.fullmatch(fields.get("content-type", "")):
        raise Reject(415, "expected_json_utf8")
    return credential, line == _MODELS, int(length)


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def _chat(body, credential):
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
    if (type(data) is not dict or not {"model", "messages"} <= data.keys() <= {"model", "messages", "stream", "tools"}
            or type(data["model"]) is not str or type(data.get("stream", False)) is not bool
            or type(data["messages"]) is not list or not 1 <= len(data["messages"]) <= 64):
        raise ValueError
    rows = []
    for row in data["messages"]:
        if type(row) is not dict or row.keys() != {"role", "content"}:
            raise ValueError
        role, text = row["role"], row["content"]
        if (role not in ("user", "assistant", "system", "developer")
                or (rows and role in ("system", "developer"))
                or type(text) is not str or not text.strip() or "\x00" in text
                or len(text.encode("utf-8")) > 65536):
            raise ValueError
        rows.append((role, text))
    if rows[-1][0] != "user":
        raise ValueError
    if "tools" in data:
        ToolDeclaration.from_wire(data["tools"])
        # No independently verified tool-capable runtime is installed. A
        # well-formed declaration cannot activate the private transport.
        raise Reject(400, "tool_calls_unavailable")
    return Request(credential, data["model"], tuple(rows), data.get("stream", False))


async def receive(reader, authority, authorized):
    try:
        key, discovery, size = _head(await reader.readuntil(b"\r\n\r\n"), authority)
        if not authorized(key):
            raise Reject(401, "invalid_api_key")
        if discovery:
            return Request(key)
        return _chat(await reader.readexactly(size), key)
    except asyncio.LimitOverrunError:
        raise Reject(431, "headers_too_large") from None
    except (ValueError, RecursionError, asyncio.IncompleteReadError):
        raise Reject(400, "invalid_request") from None


class Response:
    """Commit streaming headers only with first text. Errors never emit DONE."""

    def __init__(self, writer, timeout):
        self.writer, self.timeout = writer, timeout
        self.streaming = False
        self.created = int(time.time())
        self.request_id = "chatcmpl-" + secrets.token_hex(16)

    async def send(self, status, payload, *, stream=False, done=False):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        if stream:
            body = b"data: " + body + b"\n\n"
            if done:
                body += b"data: [DONE]\n\n"
        if not self.streaming:
            header = (f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\n"
                      "Connection: close\r\nCache-Control: no-store\r\n"
                      "X-Content-Type-Options: nosniff\r\n")
            if stream:
                header += "Content-Type: text/event-stream\r\n"
            else:
                header += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            self.writer.write((header + "\r\n").encode("ascii"))
            self.streaming = stream
        self.writer.write(body)
        async with asyncio.timeout(self.timeout):
            await self.writer.drain()

    async def error(self, status, code):
        kind = {401: "authentication_error", 429: "rate_limit_error"}.get(
            status, "server_error" if status >= 500 else "invalid_request_error")
        await self.send(status, {"error": {"message": code, "type": kind, "param": None,
                                           "code": code}}, stream=self.streaming)

    async def completion(self, req, text, reason=None):
        message = {} if text is None else {"content": text}
        if not self.streaming:
            message["role"] = "assistant"
        choice = {"index": 0, "finish_reason": reason, "logprobs": None,
                  ("delta" if req.stream else "message"): message}
        payload = {"id": self.request_id, "created": self.created, "model": req.model,
                   "object": "chat.completion.chunk" if req.stream else "chat.completion",
                   "choices": [choice]}
        await self.send(200, payload, stream=req.stream, done=reason is not None)


# Server
# Opt-in API 1.1 transport. Use on the same asyncio loop as the injected Owner.
#
# Call await LocalServer(owner).start(), issue_key() once per trusted client and
# await stop() on disable. stop() never stops the shared worker or Desktop. Its
# result covers this listener and its own HTTP turns only. A False result needs
# owner attention, not an automatic retry or a synthetic cancellation ACK.

_LOOPBACK = "127.0.0.1"
_POLL = 0.01


@dataclass(frozen=True, slots=True)
class Deadlines:
    """Host-only seconds; clients cannot increase budgets or request retries."""

    read: float = 5
    first_token: float = 60
    idle: float = 30
    total: float = 180
    write: float = 5
    cleanup: float = 5

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) not in (int, float) or not (0 < value <= 3600 and math.isfinite(value)):
                raise ValueError("invalid deadline")


@dataclass(slots=True, eq=False, repr=False)
class _Turn:
    credential: bytes
    handle: object


# Fingerprints only; never evict a once-disclosed native bearer on this listener.
_NATIVE_PROFILE_BUDGET = 64


class _ProfileTicket:
    __slots__ = ()


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ProfileGrant:
    ticket: _ProfileTicket
    source: Owner
    model: tuple[str, int]
    source_lost: ThreadEvent | None = None


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ProfileCopyScope:
    loop: asyncio.AbstractEventLoop
    listener: asyncio.Server
    source: Owner
    base: str


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _PendingNativeProfile:
    scope: _ProfileCopyScope
    model: tuple[str, int]
    key: bytes


class LocalServer:
    """One listener epoch. No implicit backend, environment or shared token."""

    def __init__(self, owner: Owner, *, deadlines: Deadlines = Deadlines()):
        if owner is None or type(deadlines) is not Deadlines:
            raise ValueError("owner and deadlines required")
        self._owner, self._limits = owner, deadlines
        self._server = self._maintenance = self._loop = None
        self._lock = asyncio.Lock()
        self._connections = {}
        self._keys = set()
        self._profile_grants: dict[bytes, _ProfileGrant] = {}
        self._native_pending: _PendingNativeProfile | None = None
        self._native_fingerprints: set[bytes] = set()
        self._copying_profile = False
        self._active = self._draining = None
        self._enabled = self._fault = False
        self._stop_task = self._stopped = None
        self.base_url = None

    async def start(self):
        async with self._lock:
            if self._server is not None or self._stop_task is not None:
                raise RuntimeError("new listener required")
            self._loop = asyncio.get_running_loop()
            self._server = await asyncio.start_server(
                self._accept, _LOOPBACK, 0, family=socket.AF_INET, start_serving=False,
                backlog=8, limit=HEAD_LIMIT, reuse_address=False)
            try:
                sock, = self._server.sockets
                ip, port = sock.getsockname()
                if ip != _LOOPBACK or not 1 <= port <= 65535:
                    raise RuntimeError("unexpected binding")
                self._authority = f"{ip}:{port}"
                if self._stop_task is not None:
                    raise RuntimeError("listener disabled during start")
                await self._server.start_serving()
                if self._stop_task is not None:
                    raise RuntimeError("listener disabled during start")
                self.base_url = f"http://{self._authority}/v1"
                self._enabled = True
                self._maintenance = asyncio.create_task(self._maintain())
                return self
            except BaseException:
                self._server.close()
                await self._server.wait_closed()
                raise

    def _can_issue(self):
        return (self._enabled and self._loop is asyncio.get_running_loop()
                and len(self._keys) < 16)

    def _new_credential(self):
        if not self._can_issue():
            raise RuntimeError("credential issuance unavailable")
        token = secrets.token_hex(32)
        key = fingerprint(token)
        if key in self._keys or key in self._native_fingerprints:
            raise RuntimeError("credential collision")
        return token, key

    def issue_key(self):
        if self._copying_profile:
            raise RuntimeError("credential issuance unavailable")
        token, key = self._new_credential()
        self._keys.add(key)
        return token

    def copy_connection_profile(self, write_text):
        """Give one transient profile only to an explicit trusted host sink.

        The synchronous sink must return exactly True to acknowledge the copy.
        The key is unusable on refusal, error, or changed listener/model. The
        return value is only this listener's revocation handle, not the text.
        """
        if not self._copying_profile and callable(write_text):
            self._copying_profile = True
            try:
                ticket = self._copy_profile(write_text)
                if ticket is not None:
                    return ticket
            except (Exception, asyncio.CancelledError):
                pass  # do not expose the sink's exception or its payload
            finally:
                self._copying_profile = False
        raise RuntimeError("connection profile unavailable")

    def _profile_copy_current(self, scope: _ProfileCopyScope) -> bool:
        return (self._loop is scope.loop and self._server is scope.listener
                and self._owner is scope.source and self._can_issue()
                and self.base_url == scope.base == f"http://{self._authority}/v1"
                and scope.listener.is_serving())

    def _prepare_profile(self):
        # Exact Owner latches the original Binding and receipt; the original
        # asyncio.Server, not its port/URL alone, must still be serving.
        source, listener, loop = self._owner, self._server, self._loop
        if type(source) is not Owner or listener is None or loop is None:
            return None
        scope = _ProfileCopyScope(loop, listener, source, f"http://{self._authority}/v1")
        if not self._profile_copy_current(scope):
            return None
        model = self._current_model()
        if not self._profile_copy_current(scope):
            return None
        token, key = self._new_credential()
        profile = json.dumps(
            {"base_url": scope.base, "model": model[0], "api_key": token},
            separators=(",", ":"), ensure_ascii=True,
        )
        return scope, model, key, profile

    def _profile_observation_current(self, scope, model):
        return (self._profile_copy_current(scope) and self._current_model() == model
                and self._profile_copy_current(scope))

    def _commit_observed_profile(self, scope, model, key, *, source_lost=None):
        # Caller must first re-observe the exact loaded model. No observer,
        # native provider or sink callback may run inside this transition.
        if (not self._profile_copy_current(scope) or key in self._keys
                or (source_lost is not None and source_lost.is_set())):
            return None
        ticket = _ProfileTicket()
        self._profile_grants[key] = _ProfileGrant(ticket, scope.source, model, source_lost)
        try:
            self._keys.add(key)
        except BaseException:
            self._profile_grants.pop(key, None)
            raise
        return ticket

    def _has_native_profile_budget(self):
        return (self._native_pending is None and not self._copying_profile
                and len(self._native_fingerprints) < _NATIVE_PROFILE_BUDGET)

    def _prepare_native_profile(self):
        if not self._has_native_profile_budget():
            return None
        material = self._prepare_profile()
        if material is None or not self._has_native_profile_budget():
            return None
        scope, model, key, profile = material
        pending = _PendingNativeProfile(scope, model, key)
        # Burn the fingerprint before disclosing the pending profile. Even if
        # the write succeeded but its acknowledgement failed, it may already
        # be held by the clipboard. Revocation and abandonment never unburn it.
        self._native_fingerprints.add(key)
        self._native_pending = pending
        return pending, profile

    def _commit_native_profile(self, pending, *, source_lost):
        if self._native_pending is not pending:
            return None
        self._native_pending = None
        return self._commit_observed_profile(
            pending.scope, pending.model, pending.key, source_lost=source_lost,
        )

    def _discard_native_profile(self, pending):
        if self._loop is asyncio.get_running_loop() and self._native_pending is pending:
            self._native_pending = None

    def _copy_profile(self, write_text):
        prepared = self._prepare_profile()
        if prepared is None:
            return None
        scope, model, key, profile = prepared
        copied = write_text(profile)
        if type(copied) is CoroutineType:
            copied.close()  # a synchronous-only sink must not leave an unawaited coroutine
        if copied is not True or not self._profile_observation_current(scope, model):
            return None
        return self._commit_observed_profile(scope, model, key)

    def _profile_ticket_enrolled(self, ticket):
        return (self._loop is asyncio.get_running_loop() and type(ticket) is _ProfileTicket
                and any(grant.ticket is ticket for grant in self._profile_grants.values()))

    def revoke_connection_profile(self, ticket):
        if self._loop is not asyncio.get_running_loop():
            raise RuntimeError("use the listener loop")
        if type(ticket) is _ProfileTicket:
            key = next((key for key, grant in self._profile_grants.items()
                        if grant.ticket is ticket), None)
            if key is not None:
                return self._revoke_key(key)
        return False

    def revoke(self, token):
        if self._loop is not asyncio.get_running_loop():
            raise RuntimeError("use the listener loop")
        try:
            key = fingerprint(token)
        except Reject:
            return False
        return self._revoke_key(key)

    def _revoke_key(self, key):
        if key not in self._keys:
            return False
        self._keys.remove(key)
        self._profile_grants.pop(key, None)
        if self._active is not None and self._active.credential == key:
            self._cancel(self._active)
        return True

    def _authorized(self, key):
        if not self._enabled or key not in self._keys:
            return False
        grant = self._profile_grants.get(key)
        return grant is None or grant.source_lost is None or not grant.source_lost.is_set()

    def _fail_closed(self):
        self._enabled, self._fault = False, True
        self._keys.clear()
        self._profile_grants.clear()
        self._native_pending = None
        self._server.close()

    def _cancel(self, turn):
        if self._active is not turn:
            return
        self._active = None
        self._draining = turn.handle
        try:
            self._owner.cancel(turn.handle)
        except Exception:
            self._fail_closed()

    def _tick(self):
        if self._active is not None or self._draining is not None:
            self._owner.tick()
        if self._draining is not None and self._owner.drained(self._draining) is True:
            self._draining = None

    async def _maintain(self):
        try:
            while self._enabled:
                self._tick()
                await asyncio.sleep(_POLL)
        except Exception:
            self._fail_closed()
            if self._active is not None:
                self._cancel(self._active)

    async def stop(self) -> bool:
        """Join HTTP-only cleanup. Keep the listener loop alive until it settles.

        A cancelled caller leaves the same bounded operation running. Disabling
        this listener never calls Owner.shutdown() or stops Desktop work.
        """
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("use the listener loop")
        if self._stop_task is None:
            # Seal admission and retain the job before *any* cancellable wait,
            # including a concurrent start() holding the lifecycle lock.
            self._loop = loop
            self._enabled = False
            self.base_url = None
            self._keys.clear()
            self._profile_grants.clear()
            self._native_pending = None
            deadline = loop.time() + self._limits.cleanup
            # Publish the exact cleanup task before eager Stop can call Owner.
            published = loop.create_future()
            self._stop_task = loop.create_task(self._stop_once(deadline, published))
            published.set_result(None)
        return await asyncio.shield(self._stop_task)

    async def _stop_once(self, deadline, published):
        try:
            await published
            if self._server is not None:
                self._server.close()
            async with asyncio.timeout_at(deadline):
                async with self._lock:
                    if self._active is not None:
                        self._cancel(self._active)
                    pending = list(self._connections)
                    if self._maintenance is not None:
                        pending.append(self._maintenance)
                    for writer in self._connections.values():
                        writer.transport.abort()
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    if self._server is not None:
                        await self._server.wait_closed()
                    while self._draining is not None:
                        self._tick()
                        if self._draining is not None:
                            await asyncio.sleep(_POLL)
            # A synchronous host callback may itself have crossed the bound.
            self._stopped = (self._loop.time() < deadline and not self._fault
                             and (self._server is None or not self._server.sockets)
                             and not self._connections)
        except (Exception, asyncio.CancelledError):
            # Latch an unconfirmed outcome even when no caller remains.
            self._stopped = False
        return self._stopped

    def _accept(self, reader, writer):
        if (not self._enabled or len(self._connections) >= 8
                or (writer.get_extra_info("peername") or (None,))[0] != _LOOPBACK):
            writer.transport.abort()
            return
        task = asyncio.create_task(self._handle(reader, writer))
        self._connections[task] = writer
        task.add_done_callback(self._retire)

    def _retire(self, task):
        writer = self._connections.pop(task)
        if not writer.is_closing():
            writer.transport.abort()
        if not task.cancelled() and task.exception() is not None:
            self._fail_closed()

    async def _handle(self, reader, writer):
        response = Response(writer, self._limits.write)
        try:
            try:
                async with asyncio.timeout(self._limits.read):
                    request = await receive(reader, self._authority, self._authorized)
            except TimeoutError:
                return await response.error(408, "request_timeout")
            except Reject as exc:
                return await response.error(exc.status, exc.code)

            # One request per socket. Watch disconnects even before first text.
            gone = asyncio.create_task(reader.read(1))
            try:
                await asyncio.sleep(0)
                if not gone.done() and self._authorized(request.credential):
                    await self._route(request, response, gone)
            except Reject as exc:
                await response.error(exc.status, exc.code)
            finally:
                gone.cancel()
                await asyncio.gather(gone, return_exceptions=True)
        except (OSError, TimeoutError):
            pass  # peer gone or write stalled; never retry a partial response
        finally:
            writer.close()
            try:
                async with asyncio.timeout(self._limits.write):
                    await writer.wait_closed()
            except (OSError, TimeoutError):
                writer.transport.abort()

    def _current_model(self):
        observed = self._owner.discover()
        if observed is None:
            raise Unavailable
        model, created = observed
        if (type(model) is not str or not re.fullmatch(r"df-[0-9a-f]{64}", model)
                or model == "df-" + "0" * 64 or type(created) is not int
                or not 0 <= created < 2**53):
            raise Unavailable
        return model, created

    async def _route(self, req, response, gone):
        grant = self._profile_grants.get(req.credential)
        try:
            model, created = self._current_model()
        except Exception:
            if grant is not None:
                self._revoke_key(req.credential)
                raise Reject(401, "invalid_api_key") from None
            raise Reject(503, "model_not_ready") from None
        if not self._authorized(req.credential):
            raise Reject(401, "invalid_api_key")
        if grant is not None and (grant.source is not self._owner or grant.model != (model, created)):
            self._revoke_key(req.credential)
            raise Reject(401, "invalid_api_key")
        if req.model is None:
            return await response.send(200, {"object": "list", "data": [
                {"id": model, "object": "model", "created": created, "owned_by": "local"}]})
        try:
            if req.model != model:
                raise UnknownModel
            if self._draining is not None:
                self._tick()
            if self._active is not None or self._draining is not None:
                raise Busy
            handle = self._owner.start(model, req.messages)
            if handle is None:
                raise RuntimeError
        except Busy:
            raise Reject(429, "busy") from None
        except UnknownModel:
            raise Reject(404, "model_not_found") from None
        except SubmissionUnconfirmed as exc:
            # Dispatch may have reached the backend; never guess or retry it.
            self._draining = exc.handle
            raise Reject(503, "dispatch_unconfirmed") from None
        except Unavailable:
            raise Reject(503, "model_not_ready") from None
        except Exception:
            self._fail_closed()
            raise Reject(503, "host_unavailable") from None

        turn = self._active = _Turn(req.credential, handle)
        try:
            await self._produce(turn, req, response, gone)
        finally:
            self._cancel(turn)  # exact identity; no-op on terminal or prior revoke

    async def _produce(self, turn, req, response, gone):
        start = self._loop.time()
        deadline = start + self._limits.first_token
        end = start + self._limits.total
        pieces, size, nonblank = [], 0, False
        while self._active is turn and self._authorized(turn.credential) and not gone.done():
            if self._loop.time() >= min(deadline, end):
                raise Reject(504, "timeout")
            try:
                event = self._owner.poll(turn.handle)
            except Exception:
                raise Reject(502, "incomplete_response") from None
            if self._active is not turn or not self._authorized(turn.credential):
                return
            if self._loop.time() >= min(deadline, end):
                raise Reject(504, "timeout")
            if event is None:
                await asyncio.wait([gone], timeout=_POLL)
                continue
            if (type(event) is not Event or event.handle is not turn.handle
                    or type(event.text) is not str or type(event.kind) is not str):
                raise Reject(502, "incomplete_response")
            if event.kind == "timeout":
                raise Reject(504, "timeout")
            if event.kind in ("stop", "length") and not event.text and nonblank:
                # A reason without this exact turn's confirmed idle is not terminal.
                if self._owner.drained(turn.handle) is not True:
                    raise Reject(502, "incomplete_response")
                self._active = None
                text = None if req.stream else "".join(pieces)
                return await response.completion(req, text, event.kind)
            text = event.text
            if (event.kind != "delta" or not text or len(text) > BODY_LIMIT
                    or "\x00" in text or len(pieces) >= 4096):
                raise Reject(502, "incomplete_response")
            try:
                size += len(text.encode("utf-8"))
            except UnicodeError:
                raise Reject(502, "incomplete_response") from None
            if size > BODY_LIMIT:
                raise Reject(502, "incomplete_response")
            pieces.append(text)
            nonblank |= bool(text.strip())
            deadline = self._loop.time() + self._limits.idle
            if req.stream:
                await response.completion(req, text)
            await asyncio.sleep(0)
