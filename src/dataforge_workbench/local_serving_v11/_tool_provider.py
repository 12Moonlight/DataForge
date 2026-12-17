"""Private buffered llama.cpp tool bridge, without a launcher or HTTP route.

Only an already trusted native host may construct an exchange. The host still
owns the single slot, tokenizer admission, authenticated socket and original
Owner deadlines. Its separate load/idle observations must be independent of
the HTTP response, `/props`, requested flags or a caller-supplied profile.
The host also supplies live listener credential validation, not just a digest
snapshot. This never sends requests to a worker or enables the stock listener.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hmac
import json
import math
import re
import secrets

from ._http import Request, Response
from ._tool_wire import PendingToolResult, ToolDeclaration, _need, _unique
from .owner import Attempt, Binding, Observation, Plan, _binding, _hex, _plan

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
