"""Strict inert tool wire values. Nothing here grants runtime capability.

The current stock HTTP server recognizes declarations only to refuse them.
A future already-authenticated adapter must independently authorize the
exact runtime, Owner and attempt before it may use the result correlation.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hmac
import json
import re

from .owner import Attempt

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_CALL_ID = re.compile(r"call_[A-Za-z0-9_-]{1,48}")
_MIN, _MAX = -(2**31), 2**31 - 1


def _need(condition):
    if not condition:
        raise ValueError


def _unique(pairs):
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
        args = json.loads(encoded, object_pairs_hook=_unique)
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
