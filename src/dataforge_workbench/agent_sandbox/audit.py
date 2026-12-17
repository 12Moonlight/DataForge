"""DF-032 receipts deliberately omit token IDs, arguments, paths and streams."""

import re
import time

from ..security.secrets import redact_secret_text

SCHEMA = "dataforge.agent_sandbox.audit.v1"


def receipt(
    tool_name, token, decision, reason, started, output_bytes=0, network_allowed=False
):
    name = tool_name if re.fullmatch(r"[\w.-]{1,128}", tool_name) else "[redacted]"
    return {
        "schema": SCHEMA,
        "tool_name": redact_secret_text(name),
        "decision": decision,
        "reason": redact_secret_text(reason),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "output_bytes": output_bytes,
        "network_allowed": network_allowed,
        "token_scope": token.scope
        if token.scope in ("tool_enabled", "chat_only")
        else "invalid",
    }


def grade_tool_trajectory(
    response: str,
    audit: dict,
    *,
    expected_tool_name: str,
    expected_args: dict,
    expect_tool_call: bool = True,
):
    """Require a matching receipt before scoring the response with DF-076."""
    from ..studio.eval_lab import (
        EvalRubricRule,
        EvalRubricSpec,
        EvalSuiteRequest,
        grade_rubric_suite,
    )

    if (
        audit.get("schema") != SCHEMA
        or audit.get("tool_name") != expected_tool_name
        or audit.get("decision") != ("allowed" if expect_tool_call else "denied")
        or audit.get("token_scope") not in ("tool_enabled", "chat_only")
        or (expect_tool_call and audit["token_scope"] != "tool_enabled")
        or type(audit.get("network_allowed")) is not bool
        or not isinstance(audit.get("reason"), str)
        or not audit["reason"]
        or any(
            type(audit.get(k)) is not int or audit[k] < 0
            for k in ("elapsed_ms", "output_bytes")
        )
    ):
        raise ValueError("inconsistent_sandbox_receipt")
    kinds = (
        "tool_call_json_valid",
        "tool_call_abstain_correct",
        "tool_call_name_match",
        "tool_call_args_match",
    )
    rules = tuple(EvalRubricRule(kind, kind) for kind in kinds)
    rubric = EvalRubricSpec("df032", "Tool trajectory", rules, pass_threshold=100)
    sample = {
        "output": response,
        "expected_tool_name": expected_tool_name,
        "expected_args": expected_args,
        "expect_tool_call": expect_tool_call,
    }
    return grade_rubric_suite(EvalSuiteRequest("DF-032", rubric, samples=(sample,)))
