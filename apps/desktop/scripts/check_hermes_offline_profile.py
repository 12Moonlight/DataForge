"""Check a strict JSON subset of a proposed Hermes config.yaml, without I/O.

Reviewed source: NousResearch/hermes-agent tag v1.0.4, commit below. This
does not parse deserialized live settings, resolve secrets, inspect overrides,
launch Hermes, or claim that the client can speak the installed server's wire
contract. A valid declaration still requires separately authorized QA.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Literal, NamedTuple

UPSTREAM_TAG = "v1.0.4"
UPSTREAM_SHA = "3158e0779add50282a6fa69e16e4eb2a26a9a623"
KEY_REFERENCE = "\u0024{DATAFORGE_LOCAL_QA_KEY}"
MAX_PROFILE_BYTES = 8192
_MODEL_FIELDS = frozenset({"provider", "default", "base_url", "api_mode", "api_key", "streaming"})


class _InvalidArguments(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, _message):
        # argparse's default errors may display raw argument values.
        raise _InvalidArguments


class Result(NamedTuple):
    status: Literal["PROFILE_PASS", "REJECT"]
    reason: str


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def _reject_constant(_value):
    raise ValueError("non-JSON constant")


def check_profile(raw: bytes, *, upstream_tag: str, upstream_commit: str,
                  port: int, model_sha256: str) -> Result:
    """Compare the declaration to separate pins; do not print raw values."""
    if (type(upstream_tag) is not str or type(upstream_commit) is not str
            or (upstream_tag, upstream_commit) != (UPSTREAM_TAG, UPSTREAM_SHA)):
        return Result("REJECT", "unreviewed_upstream_pin")
    if (type(port) is not int or not 1 <= port <= 65535
            or type(model_sha256) is not str or len(model_sha256) != 64
            or re.fullmatch(r"[0-9a-f]+", model_sha256) is None or model_sha256 == "0" * 64):
        return Result("REJECT", "invalid_independent_pin")
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_PROFILE_BYTES:
        return Result("REJECT", "invalid_profile_size")
    try:
        data = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_object,
                          parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return Result("REJECT", "invalid_profile_json")
    if type(data) is not dict or set(data) != {"model", "fallback_providers"}:
        return Result("REJECT", "unsupported_profile_sections")
    fallback = data["fallback_providers"]
    if type(fallback) is not list or fallback:
        return Result("REJECT", "fallback_not_explicitly_empty")
    model = data["model"]
    if type(model) is not dict or set(model) != _MODEL_FIELDS:
        return Result("REJECT", "unsupported_model_fields")
    if model["provider"] != "custom" or model["api_mode"] != "chat_completions" or model["streaming"] is not False:
        return Result("REJECT", "unexpected_transport")
    if model["base_url"] != f"http://127.0.0.1:{port}/v1":
        return Result("REJECT", "endpoint_pin_mismatch")
    if model["default"] != "df-" + model_sha256:
        return Result("REJECT", "model_pin_mismatch")
    if model["api_key"] != KEY_REFERENCE:
        return Result("REJECT", "use_credential_reference_only")
    return Result("PROFILE_PASS", "declaration_only")


def main(argv=None, *, input_stream=None, output_stream=None) -> int:
    parser = _Parser(
        description="Check only a proposed JSON-subset Hermes profile from stdin."
    )
    parser.add_argument("--upstream-tag", required=True)
    parser.add_argument("--upstream-commit", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--model-sha256", required=True)
    destination = sys.stdout if output_stream is None else output_stream
    try:
        pins = parser.parse_args(argv)
    except _InvalidArguments:
        result = Result("REJECT", "invalid_cli_arguments")
    else:
        source = sys.stdin.buffer if input_stream is None else input_stream
        try:
            raw = source.read(MAX_PROFILE_BYTES + 1)
        except (OSError, ValueError):
            result = Result("REJECT", "profile_unreadable")
        else:
            result = check_profile(raw, **vars(pins))
    print(json.dumps({"status": result.status, "reason": result.reason,
                      "live_hermes": "NOT_RUN"}, sort_keys=True), file=destination)
    return 0 if result.status == "PROFILE_PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
