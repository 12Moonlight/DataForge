"""Claim-level contracts. Independent outcome fields never grant verification."""

from dataclasses import asdict, dataclass, field
from hashlib import sha256
from typing import Any

from .evidence import EvidenceSpan, MathAnchor, SymbolBinding
from .schema_v2 import (
    PROFILES,
    InvalidationHashes,
    canonical_bytes,
    check_id,
    valid_hash,
)


@dataclass
class HyperparameterEntry:
    name: str
    value: Any
    provenance: str
    material: bool = True
    source_evidence_ids: list[str] = field(default_factory=list)
    notes: str = ""

    def __post_init__(self):
        if self.provenance not in (
            "paper_explicit",
            "repo_verified",
            "inferred_default",
            "missing_unreported",
        ):
            raise ValueError("Invalid hyperparameter provenance")


@dataclass
class HyperparameterMatrix:
    entries: list[HyperparameterEntry] = field(default_factory=list)

    def has_missing_material(self):
        return any(
            e.material and e.provenance == "missing_unreported" for e in self.entries
        )

    def inferred_names(self):
        return [e.name for e in self.entries if e.provenance == "inferred_default"]


@dataclass
class AssumptionEntry:
    id: str
    statement: str
    status: str = "unverified"
    material: bool = True
    evidence_ids: list[str] = field(default_factory=list)
    notes: str = ""

    def __post_init__(self):
        if self.status not in ("supported", "agent_inferred", "violated", "unverified"):
            raise ValueError("Invalid assumption status")


@dataclass
class AssumptionLedger:
    entries: list[AssumptionEntry] = field(default_factory=list)


@dataclass
class MetricContract:
    metric_name: str
    aggregation_mode: str
    benchmark_weights: dict = field(default_factory=dict)
    denominator: str = ""
    unit: str = ""
    scorer_version: str = ""
    higher_is_better: bool = True

    def __post_init__(self):
        if self.aggregation_mode not in (
            "macro_benchmark",
            "micro_sample",
            "macro_source",
        ):
            raise ValueError("Invalid aggregation mode")


@dataclass
class DiscrepancyEntry:
    id: str
    topic: str
    paper_claim: str
    repo_behavior: str
    resolution: str = "unresolved"
    material: bool = True
    evidence_ids: list[str] = field(default_factory=list)
    rationale: str = ""

    def __post_init__(self):
        if self.resolution not in ("unresolved", "paper_literal", "repo_canonical"):
            raise ValueError("Invalid discrepancy resolution")


@dataclass
class DiscrepancyLedger:
    entries: list[DiscrepancyEntry] = field(default_factory=list)

    def has_unresolved_material(self):
        return any(e.material and e.resolution == "unresolved" for e in self.entries)


@dataclass
class ClaimFidelityRecord:
    claim_id: str
    profile: str = PROFILES[0]
    math_anchors: list[MathAnchor] = field(default_factory=list)
    symbol_bindings: list[SymbolBinding] = field(default_factory=list)
    hyperparameters: HyperparameterMatrix = field(default_factory=HyperparameterMatrix)
    assumptions: AssumptionLedger = field(default_factory=AssumptionLedger)
    metric_contract: MetricContract | None = None
    discrepancies: DiscrepancyLedger = field(default_factory=DiscrepancyLedger)
    evidence_spans: list[EvidenceSpan] = field(default_factory=list)
    invalidation: InvalidationHashes = field(default_factory=InvalidationHashes)
    expected_hashes: InvalidationHashes = field(default_factory=InvalidationHashes)
    broker_receipt: dict | None = None
    execution_status: str = "unverified"
    source_fidelity: str = "source_missing"
    specification_status: str = "unverified"
    implementation_status: str = "unverified"
    formal_status: str = "unverified"
    evaluation_status: str = "unverified"
    reproduction_status: str = "unverified"
    scientific_outcome: str = "unknown"

    def __post_init__(self):
        check_id(self.claim_id)
        if self.profile not in PROFILES:
            raise ValueError("Invalid profile")

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise TypeError("Expected claim object")
        values = data.copy()
        try:
            for key, item in (
                ("math_anchors", MathAnchor),
                ("symbol_bindings", SymbolBinding),
                ("evidence_spans", EvidenceSpan),
            ):
                values[key] = _entries(item, values.get(key, []))
            for key, ledger, item in (
                ("hyperparameters", HyperparameterMatrix, HyperparameterEntry),
                ("assumptions", AssumptionLedger, AssumptionEntry),
                ("discrepancies", DiscrepancyLedger, DiscrepancyEntry),
            ):
                group = values.get(key, [])
                if isinstance(group, dict) and set(group) <= {"entries"}:
                    group = group.get("entries", [])
                values[key] = ledger(_entries(item, group))
            for key in ("invalidation", "expected_hashes"):
                values[key] = InvalidationHashes(**values.get(key, {}))
            if values.get("metric_contract") is not None:
                values["metric_contract"] = MetricContract(**values["metric_contract"])
            if values.get("broker_receipt") is not None and not isinstance(
                values["broker_receipt"], dict
            ):
                raise ValueError("Invalid receipt")
            return cls(**values)
        except TypeError as exc:
            raise ValueError("Malformed claim") from exc


def _entries(item, rows):
    if not isinstance(rows, list):
        raise TypeError("Expected list")
    entries = [item(**row) for row in rows]
    for entry in entries:
        if (
            type(getattr(entry, "material", True)) is not bool
            or type(getattr(entry, "unparsed_manual", False)) is not bool
        ):
            raise ValueError("Expected boolean flag")
    return entries


def compute_spec_hash(record: ClaimFidelityRecord) -> str:
    data = record.to_dict()
    return sha256(
        canonical_bytes(
            {
                k: data[k]
                for k in (
                    "math_anchors",
                    "symbol_bindings",
                    "hyperparameters",
                    "assumptions",
                    "metric_contract",
                    "discrepancies",
                )
            }
        )
    ).hexdigest()


HASH_FIELDS = {
    "source": "source_hash",
    "spec": "spec_hash",
    "code": "function_ast_hash",
}


def evaluate_claim_ui_state(
    record: ClaimFidelityRecord, *, receipt_verified: bool = False
) -> tuple[str, str]:
    """receipt_verified is a trusted broker verdict, never a field read from JSON."""
    for level, key in HASH_FIELDS.items():
        expected = getattr(record.expected_hashes, key)
        if expected and (
            not valid_hash(expected) or expected != getattr(record.invalidation, key)
        ):
            return "STALE_OR_FAILED", "stale_" + level
    assumptions = [e for e in record.assumptions.entries if e.material]
    if any(e.status == "violated" for e in assumptions):
        return "STALE_OR_FAILED", "assumption_violated"
    if not record.math_anchors or any(
        a.unparsed_manual
        or a.math_fidelity == "source_missing"
        or not any(
            isinstance(s, str) and s.strip() for s in (a.raw_tex, a.normalized_text)
        )
        for a in record.math_anchors
    ):
        return "UNVERIFIED", "unparsed_math_anchor"
    if record.hyperparameters.has_missing_material():
        return "UNVERIFIED", "missing_hyperparameter"
    for b in record.symbol_bindings:
        if b.material and (
            not all(
                isinstance(s, str) and s.strip() for s in (b.file_path, b.function_name)
            )
            or not valid_hash(b.function_ast_hash)
        ):
            return "UNVERIFIED", "unbound_symbol"
    if any(e.status != "supported" for e in assumptions):
        return "UNVERIFIED", "unsupported_assumption"
    if record.discrepancies.has_unresolved_material():
        return "UNVERIFIED", "unresolved_discrepancy"
    if record.profile == "eval.benchmark" and record.metric_contract is None:
        return "UNVERIFIED", "missing_metric_contract"
    if receipt_verified is True:
        return "VERIFIED", "verified_with_broker_receipt"
    return "SPEC_LOCKED", "awaiting_broker_receipt"
