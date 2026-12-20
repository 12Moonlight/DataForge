"""Workspace-local Behavior Lab records. No changes to public Eval Lab schemas."""

from dataclasses import asdict, dataclass, field
from typing import Any
from uuid import uuid4

from dataforge_workbench.studio.models import utc_now_iso

SOURCES = ("manual", "local_chat", "hermes_import")
SPLITS = ("train", "holdout")
STATUSES = ("pending", "approved", "rejected")


@dataclass(frozen=True)
class BehaviorCase:
    prompt: str
    bad_output: str
    expected_rule: dict[str, Any] | None = None
    model_id: str = ""
    model_sha256: str = ""
    runtime_attestation: dict[str, Any] = field(default_factory=dict)
    source: str = "manual"
    split: str = "train"
    status: str = "pending"
    corrected_output: str | None = None
    case_id: str = field(default_factory=lambda: uuid4().hex)
    created_at: str = field(default_factory=utc_now_iso)
    redaction_count: int = 0
    context_messages: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    task: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.task, str):
            raise TypeError("Invalid task")
        if self.source not in SOURCES or self.split not in SPLITS or self.status not in STATUSES:
            raise ValueError("Invalid behavior source, split or status")
        if not isinstance(self.prompt, str) or not self.prompt.strip() or not isinstance(self.bad_output, str):
            raise ValueError("Expected a nonempty prompt and a text response")
        if not isinstance(self.model_id, str) or not isinstance(self.model_sha256, str):
            raise TypeError("Invalid model metadata")
        if not isinstance(self.runtime_attestation, dict) or (
            self.expected_rule is not None and not isinstance(self.expected_rule, dict)
        ):
            raise ValueError("Expected JSON objects for attestation and rubric")
        for items in (self.context_messages, self.tool_calls, self.tool_results):
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise ValueError("Expected JSON object lists for context_messages, tool_calls, and tool_results")
        if self.corrected_output is not None and (
            not isinstance(self.corrected_output, str) or not self.corrected_output.strip()
        ):
            raise ValueError("Correction must be nonempty text")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
