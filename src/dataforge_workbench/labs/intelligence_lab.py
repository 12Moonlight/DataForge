"""Intelligence Lab 7-stage loop with evidence and approval checkpoints (DF-052)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

STAGES: tuple[str, ...] = (
    "observe",
    "diagnose",
    "hypothesize",
    "plan",
    "run",
    "verify",
    "propose",
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class StageRecord:
    stage: str
    summary: str
    evidence: dict[str, Any]
    recorded_at: str
    approved_by: str | None = None
    approved_at: str | None = None


@dataclass
class IntelligenceLabSession:
    """Enforces ordered progression through the 7-stage reasoning loop."""

    session_id: str
    objective: str
    approval_checkpoints: set[str] = field(default_factory=lambda: {"plan", "propose"})
    records: dict[str, StageRecord] = field(default_factory=dict)
    _history: list[dict[str, Any]] = field(default_factory=list)

    def current_stage(self) -> str | None:
        for stage in STAGES:
            if stage not in self.records:
                return stage
        return None

    def record_stage(
        self,
        stage: str,
        summary: str,
        evidence: dict[str, Any] | None = None,
    ) -> StageRecord:
        if stage not in STAGES:
            raise ValueError(f"Unknown stage '{stage}'; expected one of {STAGES}")
        idx = STAGES.index(stage)
        if idx > 0:
            prev_stage = STAGES[idx - 1]
            if prev_stage not in self.records:
                raise ValueError(f"Cannot record '{stage}' before '{prev_stage}'")
            if (
                prev_stage in self.approval_checkpoints
                and self.records[prev_stage].approved_by is None
            ):
                raise PermissionError(
                    f"Human approval required for checkpoint '{prev_stage}' before '{stage}'"
                )
        if not summary.strip():
            raise ValueError("Stage summary must be non-empty")

        now = _utc_now()
        rec = StageRecord(
            stage=stage,
            summary=summary.strip(),
            evidence=dict(evidence or {}),
            recorded_at=now,
        )
        self.records[stage] = rec
        self._history.append({"event": "record", "stage": stage, "at": now, "summary": rec.summary})
        return rec

    def approve(self, stage: str, actor: str) -> StageRecord:
        if stage not in self.records:
            raise ValueError(f"Stage '{stage}' has not been recorded yet")
        if not actor.strip():
            raise ValueError("Approver actor must be non-empty")
        rec = self.records[stage]
        now = _utc_now()
        rec.approved_by = actor.strip()
        rec.approved_at = now
        self._history.append({"event": "approve", "stage": stage, "actor": rec.approved_by, "at": now})
        return rec

    def is_complete(self) -> bool:
        if any(stage not in self.records for stage in STAGES):
            return False
        return all(
            self.records[stage].approved_by is not None
            for stage in self.approval_checkpoints
            if stage in STAGES
        )

    def export_trace(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "session_id": self.session_id,
            "objective": self.objective,
            "stages": list(STAGES),
            "approval_checkpoints": sorted(self.approval_checkpoints),
            "complete": self.is_complete(),
            "next_stage": self.current_stage(),
            "records": {
                stage: {
                    "summary": rec.summary,
                    "evidence": rec.evidence,
                    "recorded_at": rec.recorded_at,
                    "approved_by": rec.approved_by,
                    "approved_at": rec.approved_at,
                }
                for stage, rec in self.records.items()
            },
            "history": list(self._history),
        }
