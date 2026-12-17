"""Bounded, single-request HTTP/1.1 dialect. No routing or credential storage."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
from http import HTTPStatus
import json
import re
import secrets
import time

from ._tool_wire import ToolDeclaration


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
