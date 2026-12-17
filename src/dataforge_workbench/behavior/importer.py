"""Explicit, all-or-nothing import of JSON or JSONL failures and chat turns."""

from __future__ import annotations

import json
import re
from itertools import pairwise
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


def _failures(data: Any):
    rows = data if isinstance(data, list) else [data]
    if rows and isinstance(rows[0], dict) and "role" in rows[0]:
        rows = [{"messages": rows}]
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError("Expected transcript objects")
        metadata = {key: row[key] for key in ("model_id", "model_sha256", "runtime_attestation") if key in row}
        metadata["expected_rule"] = row.get("expected_rule", row.get("rubric"))
        if "messages" not in row:
            yield dict(metadata, prompt=row.get("prompt"), bad_output=row.get("bad_output", row.get("output")))
            continue
        messages = row["messages"]
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            raise ValueError("Invalid messages")
        found = False
        for user, reply in pairwise(messages):
            if user.get("role") == "user" and reply.get("role") == "assistant":
                yield dict(metadata, prompt=user.get("content"), bad_output=reply.get("content"))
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
