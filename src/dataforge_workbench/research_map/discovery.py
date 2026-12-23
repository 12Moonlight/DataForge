"""Phase 4 discovery ledger: hypotheses, pre-registered stats, seeds, negative results (R08)."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..state.locks import LocalFileLock
from ..studio.models import atomic_write_text
from .schema import workspace_path
from .schema_v2 import check_id

REPRODUCTION_STATUSES = (
    "not_started",
    "partial",
    "reproduced",
    "failed",
    "contradicted",
)
SCIENTIFIC_OUTCOMES = (
    "inconclusive",
    "supported",
    "refuted",
    "null_result",
)
VALID_WEIGHTING_MODES = ("macro_benchmark", "micro_sample", "macro_source")


@dataclass
class StatisticalAnalysisPlan:
    primary_metric: str
    weighting_mode: str
    alpha: float = 0.05
    min_seeds: int = 2
    correction_method: str = "holm_bonferroni"
    failed_seed_policy: str = "fail_closed_report_all"

    def __post_init__(self) -> None:
        if not isinstance(self.primary_metric, str) or not self.primary_metric.strip():
            raise ValueError("primary_metric must be non-empty")
        if self.weighting_mode not in VALID_WEIGHTING_MODES:
            raise ValueError(f"Invalid weighting_mode: {self.weighting_mode}")
        if not (0.0 < float(self.alpha) < 1.0) or not math.isfinite(float(self.alpha)):
            raise ValueError("alpha must be finite in (0, 1)")
        if type(self.min_seeds) is not int or self.min_seeds < 2:
            raise ValueError("min_seeds must be an integer >= 2 for statistical claims")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SeedManifest:
    seeds: list[int]
    completed_seeds: list[int] = field(default_factory=list)
    failed_seeds: list[int] = field(default_factory=list)

    def __post_init__(self) -> None:
        for name in ("seeds", "completed_seeds", "failed_seeds"):
            values = getattr(self, name)
            if not isinstance(values, list) or any(type(v) is not int for v in values):
                raise ValueError(f"{name} must be a list of integers")
        declared = set(self.seeds)
        if not set(self.completed_seeds).issubset(declared) or not set(self.failed_seeds).issubset(declared):
            raise ValueError("completed_seeds and failed_seeds must be subsets of seeds")
        if set(self.completed_seeds) & set(self.failed_seeds):
            raise ValueError("A seed cannot be both completed and failed")

    def meets_statistical_minimum(self, min_seeds: int = 2) -> bool:
        return len(set(self.completed_seeds)) >= max(2, int(min_seeds))

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "completed_count": len(set(self.completed_seeds)),
            "failed_count": len(set(self.failed_seeds)),
        }


@dataclass
class Hypothesis:
    id: str
    claim_id: str
    statement: str
    metric_contract: dict[str, Any]
    statistical_plan: StatisticalAnalysisPlan
    status: str = "proposed"
    reproduction_status: str = "not_started"
    scientific_outcome: str = "inconclusive"

    def __post_init__(self) -> None:
        check_id(self.id)
        check_id(self.claim_id)
        if not isinstance(self.statement, str) or not self.statement.strip():
            raise ValueError("statement must be non-empty")
        if not isinstance(self.metric_contract, dict) or self.metric_contract.get("aggregation_mode") not in VALID_WEIGHTING_MODES:
            raise ValueError("metric_contract with explicit aggregation_mode is required")
        if self.reproduction_status not in REPRODUCTION_STATUSES:
            raise ValueError(f"Invalid reproduction_status: {self.reproduction_status}")
        if self.scientific_outcome not in SCIENTIFIC_OUTCOMES:
            raise ValueError(f"Invalid scientific_outcome: {self.scientific_outcome}")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["statistical_plan"] = self.statistical_plan.to_dict()
        return data


@dataclass
class NegativeResultRecord:
    id: str
    claim_id: str
    hypothesis_id: str
    summary: str
    reason_code: str
    metrics: dict[str, Any] = field(default_factory=dict)
    reproduction_status: str = "failed"
    scientific_outcome: str = "null_result"

    def __post_init__(self) -> None:
        check_id(self.id)
        check_id(self.claim_id)
        if not isinstance(self.summary, str) or not self.summary.strip():
            raise ValueError("summary must be non-empty")
        if self.reproduction_status not in REPRODUCTION_STATUSES:
            raise ValueError(f"Invalid reproduction_status: {self.reproduction_status}")
        if self.scientific_outcome not in SCIENTIFIC_OUTCOMES:
            raise ValueError(f"Invalid scientific_outcome: {self.scientific_outcome}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def holm_bonferroni_adjust(p_values: list[float]) -> list[float]:
    """Pure-stdlib Holm-Bonferroni step-down adjusted p-values (clamped to [0, 1])."""
    if not p_values:
        return []
    m = len(p_values)
    validated: list[float] = []
    for p in p_values:
        if isinstance(p, bool) or not isinstance(p, (int, float)) or not (0.0 <= float(p) <= 1.0) or not math.isfinite(float(p)):
            raise ValueError("p-values must be finite numbers in [0, 1]")
        validated.append(float(p))
    order = sorted(range(m), key=lambda i: validated[i])
    adjusted = [0.0] * m
    running_max = 0.0
    for rank, idx in enumerate(order):
        scaled = min(1.0, (m - rank) * validated[idx])
        running_max = max(running_max, scaled)
        adjusted[idx] = running_max
    return adjusted


def evaluate_statistical_claim(
    *, seed_manifest: SeedManifest, p_values: list[float], plan: StatisticalAnalysisPlan
) -> dict[str, Any]:
    """Reject statistical improvement claims with < min_seeds completed seeds."""
    if not seed_manifest.meets_statistical_minimum(plan.min_seeds):
        return {
            "statistically_verified": False,
            "scientific_outcome": "inconclusive",
            "reason_code": "insufficient_seeds",
            "completed_seeds": len(set(seed_manifest.completed_seeds)),
            "required_seeds": plan.min_seeds,
            "adjusted_p_values": [],
        }
    if not p_values:
        return {
            "statistically_verified": False,
            "scientific_outcome": "inconclusive",
            "reason_code": "missing_p_values",
            "adjusted_p_values": [],
        }
    adjusted = holm_bonferroni_adjust(p_values)
    significant = any(p <= plan.alpha for p in adjusted)
    return {
        "statistically_verified": significant,
        "scientific_outcome": "supported" if significant else "null_result",
        "reason_code": "holm_bonferroni_significant" if significant else "null_after_correction",
        "adjusted_p_values": adjusted,
        "alpha": plan.alpha,
        "completed_seeds": len(set(seed_manifest.completed_seeds)),
        "failed_seeds": list(seed_manifest.failed_seeds),
    }


def _fidelity_dir(workspace_root: Path | str, project_id: str) -> Path:
    pid = check_id(project_id)
    root = Path(workspace_root).resolve()
    directory = workspace_path(Path("research_map") / f"{pid}.fidelity", root)
    if directory.is_symlink():
        raise ValueError("Unsafe fidelity directory")
    return directory


def _jsonl_path(workspace_root: Path | str, project_id: str, filename: str) -> Path:
    root = Path(workspace_root).resolve()
    path = workspace_path(_fidelity_dir(root, project_id) / filename, root)
    if path.is_symlink():
        raise ValueError(f"Unsafe ledger path: {filename}")
    return path


def _append_jsonl(workspace_root: Path | str, project_id: str, filename: str, record: dict[str, Any]) -> dict[str, Any]:
    path = _jsonl_path(workspace_root, project_id, filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with LocalFileLock(lock_path, timeout=10):
        existing = path.read_text(encoding="utf-8") if path.is_file() else ""
        line = json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True) + "\n"
        atomic_write_text(path, existing + line)
    return record


def _read_jsonl(workspace_root: Path | str, project_id: str, filename: str) -> list[dict[str, Any]]:
    path = _jsonl_path(workspace_root, project_id, filename)
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if isinstance(item, dict):
            records.append(item)
    return records


def record_hypothesis(workspace_root: Path | str, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    plan_raw = payload.get("statistical_plan") or {}
    plan = StatisticalAnalysisPlan(
        primary_metric=str(plan_raw.get("primary_metric") or "score"),
        weighting_mode=str(plan_raw.get("weighting_mode") or ""),
        alpha=float(plan_raw.get("alpha", 0.05)),
        min_seeds=int(plan_raw.get("min_seeds", 2)),
    )
    hyp = Hypothesis(
        id=str(payload["id"]),
        claim_id=str(payload["claim_id"]),
        statement=str(payload["statement"]),
        metric_contract=dict(payload.get("metric_contract") or {}),
        statistical_plan=plan,
        status=str(payload.get("status") or "proposed"),
        reproduction_status=str(payload.get("reproduction_status") or "not_started"),
        scientific_outcome=str(payload.get("scientific_outcome") or "inconclusive"),
    )
    return _append_jsonl(workspace_root, project_id, "hypotheses.jsonl", hyp.to_dict())


def list_hypotheses(workspace_root: Path | str, project_id: str) -> list[dict[str, Any]]:
    return _read_jsonl(workspace_root, project_id, "hypotheses.jsonl")


def append_negative_result(
    workspace_root: Path | str, project_id: str, payload: dict[str, Any] | NegativeResultRecord
) -> dict[str, Any]:
    record = (
        payload
        if isinstance(payload, NegativeResultRecord)
        else NegativeResultRecord(
            id=str(payload["id"]),
            claim_id=str(payload["claim_id"]),
            hypothesis_id=str(payload.get("hypothesis_id") or ""),
            summary=str(payload["summary"]),
            reason_code=str(payload.get("reason_code") or "negative_or_null_result"),
            metrics=dict(payload.get("metrics") or {}),
            reproduction_status=str(payload.get("reproduction_status") or "failed"),
            scientific_outcome=str(payload.get("scientific_outcome") or "null_result"),
        )
    )
    return _append_jsonl(workspace_root, project_id, "negative_results.jsonl", record.to_dict())


def list_negative_results(workspace_root: Path | str, project_id: str) -> list[dict[str, Any]]:
    return _read_jsonl(workspace_root, project_id, "negative_results.jsonl")
