"""Explicit, all-or-nothing import of JSON or JSONL failures and chat turns."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dataforge_workbench.impact.report_export import redact_provenance
from dataforge_workbench.security.secrets import redact_secret_text

if TYPE_CHECKING:
    from .store import BehaviorStore

_PRIVATE = re.compile(
    r"""(?i)(?:[a-z]:)?[/\\]+(?:users|home)[/\\]+[^"'\r\n<>]*"""
    r"""|\b[a-z][a-z0-9+.-]*://[^/\s"'<>]+@"""
    r"""|(?<![\w.%+\-])[\w.%+\-]+@[\w.\-]+"""
    r"""|\b(?:api[-_ ]?key|(?:api[-_ ]?|auth[-_ ]?)?token)["']?\s*[:=]\s*"""
    r"""(?:"(?:[^"\\]|\\.)*(?:"|\Z)|'(?:[^'\\]|\\.)*(?:'|\Z)|[^\s,"'&}]+)"""
)
_SECRET_FIELD = re.compile(
    r"(?i)(?:.*[-_])?(?:token|secret|api[-_]?key|password|authorization|apiToken|authToken)$"
)


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_provenance(_PRIVATE.sub("[REDACTED]", redact_secret_text(value)))
    if isinstance(value, dict):
        return {
            redact(key): "[REDACTED]" if _SECRET_FIELD.fullmatch(key) else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def _extract_list_of_dicts(value: Any, field_name: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"Invalid {field_name}")
    return [dict(item) for item in value]


def _failures(data: Any):
    rows = data if isinstance(data, list) else [data]
    if rows and isinstance(rows[0], dict) and "role" in rows[0]:
        rows = [{"messages": rows}]
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError("Expected transcript objects")
        metadata = {key: row[key] for key in ("model_id", "model_sha256", "runtime_attestation") if key in row}
        metadata["expected_rule"] = row.get("expected_rule", row.get("rubric"))
        row_tool_calls = _extract_list_of_dicts(row.get("tool_calls"), "tool_calls")
        row_tool_results = _extract_list_of_dicts(row.get("tool_results"), "tool_results")
        if "messages" not in row:
            yield dict(
                metadata,
                prompt=row.get("prompt"),
                bad_output=row.get("bad_output", row.get("output")),
                context_messages=_extract_list_of_dicts(row.get("context_messages"), "context_messages"),
                tool_calls=row_tool_calls,
                tool_results=row_tool_results,
            )
            continue
        messages = row["messages"]
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            raise ValueError("Invalid messages")
        user_indices = [idx for idx, msg in enumerate(messages) if msg.get("role") == "user"]
        found = False
        for pos, user_idx in enumerate(user_indices):
            next_user_idx = user_indices[pos + 1] if pos + 1 < len(user_indices) else len(messages)
            turn = messages[user_idx + 1 : next_user_idx]
            assistant_indices = [i for i, m in enumerate(turn) if m.get("role") == "assistant"]
            if not assistant_indices:
                continue
            final_assistant_rel = assistant_indices[-1]
            turn_tool_calls = list(row_tool_calls)
            turn_tool_results = list(row_tool_results)
            for msg in turn[: final_assistant_rel + 1]:
                role = msg.get("role")
                if role == "assistant" and msg.get("tool_calls") is not None:
                    turn_tool_calls.extend(_extract_list_of_dicts(msg.get("tool_calls"), "tool_calls"))
                elif role in ("tool", "tool_result"):
                    turn_tool_results.append(dict(msg))
                if msg.get("tool_results") is not None:
                    turn_tool_results.extend(_extract_list_of_dicts(msg.get("tool_results"), "tool_results"))
            reply = turn[final_assistant_rel]
            bad_output = reply.get("content")
            if bad_output is None and turn_tool_calls:
                bad_output = ""
            prior_context = [dict(m) for m in messages[:user_idx]]
            yield dict(
                metadata,
                prompt=messages[user_idx].get("content"),
                bad_output=bad_output,
                context_messages=prior_context,
                tool_calls=turn_tool_calls,
                tool_results=turn_tool_results,
            )
            found = True
        if not found:
            raise ValueError("No user/assistant pair in transcript")


def import_transcript(store: BehaviorStore, path: str | Path, *, split: str = "train"):
    text = Path(path).read_text(encoding="utf-8-sig")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = [json.loads(line) for line in text.splitlines() if line.strip()]
    return store.capture_many(dict(row, split=split, source="hermes_import") for row in _failures(data))
