"""Phase 3 verification plans, broker-signed receipts, differential & gradient oracles."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any

from ..studio.models import atomic_write_text
from .receipt_broker import sign_broker_receipt, verify_broker_receipt
from .schema import workspace_path
from .schema_v2 import PROFILES, canonical_bytes, check_id, valid_hash

REJECTED_NON_PASS_STATUSES = frozenset(
    {
        "skipped",
        "unknown",
        "unavailable",
        "timed_out",
        "not_requested",
        "not_applicable_without_justification",
    }
)


@dataclass
class VerificationPlan:
    profile: str
    required_checks: tuple[str, ...]
    oracle_ids: tuple[str, ...] = ()
    tolerance_policy: dict[str, float] = field(default_factory=lambda: {"atol": 1e-9, "rtol": 1e-7})
    test_vector_manifest_sha256: str = ""
    schema: str = "dataforge.verification_plan.v1"

    def __post_init__(self) -> None:
        if self.profile not in PROFILES:
            raise ValueError(f"Unsupported profile: {self.profile}")
        self.required_checks = tuple(self.required_checks)
        self.oracle_ids = tuple(self.oracle_ids)
        if not self.required_checks or any(not isinstance(c, str) or not c.strip() for c in self.required_checks):
            raise ValueError("required_checks must be a non-empty sequence of names")
        if self.test_vector_manifest_sha256 and not valid_hash(self.test_vector_manifest_sha256):
            raise ValueError("Invalid test_vector_manifest_sha256")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["required_checks"] = list(self.required_checks)
        data["oracle_ids"] = list(self.oracle_ids)
        return data


@dataclass
class VerificationReceipt:
    id: str
    claim_ids: tuple[str, ...]
    contract_sha256: str
    evidence_manifest_sha256: str
    implementation_sha256: str
    verification_plan_sha256: str
    oracle_manifest_sha256: str
    runtime_sha256: str
    stdout_sha256: str
    checks: list[dict[str, Any]]
    audit_receipt_ids: tuple[str, ...] = ()
    verdict: str = "failed"
    schema: str = "dataforge.verification_receipt.v1"
    math_verification: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["claim_ids"] = list(self.claim_ids)
        if self.math_verification is None:
            data.pop("math_verification")
        data["audit_receipt_ids"] = list(self.audit_receipt_ids)
        return data


def required_checks_passed(
    required: tuple[str, ...] | list[str], results: dict[str, str]
) -> bool:
    """Fail-closed: empty required checks or any non-'passed' status returns False."""
    if not required or not isinstance(results, dict):
        return False
    for check_name in required:
        status = results.get(check_name)
        if not isinstance(status, str) or status in REJECTED_NON_PASS_STATUSES or status != "passed":
            return False
    return True


def check_finite_difference_gradient(
    loss_fn: Callable[[list[float]], float],
    params: Sequence[float],
    analytic_grad: Sequence[float],
    *,
    eps: float = 1e-6,
    rtol: float = 1e-4,
    atol: float = 1e-5,
) -> dict[str, Any]:
    """Central finite-difference gradient check catching sign flips and scaling bugs."""
    xs = [float(p) for p in params]
    gs = [float(g) for g in analytic_grad]
    if len(xs) != len(gs) or not xs:
        raise ValueError("params and analytic_grad must be non-empty and equal length")
    if eps <= 0 or not math.isfinite(eps):
        raise ValueError("eps must be positive and finite")
    numeric_grad: list[float] = []
    max_abs_error = 0.0
    max_rel_error = 0.0
    mismatches: list[dict[str, Any]] = []
    for idx in range(len(xs)):
        if not (math.isfinite(xs[idx]) and math.isfinite(gs[idx])):
            return {
                "passed": False,
                "reason": "non_finite_input_or_grad",
                "mismatches": [{"index": idx}],
                "max_abs_error": float("inf"),
                "max_rel_error": float("inf"),
                "numeric_grad": numeric_grad,
            }
        plus = list(xs)
        minus = list(xs)
        plus[idx] += eps
        minus[idx] -= eps
        f_plus = float(loss_fn(plus))
        f_minus = float(loss_fn(minus))
        if not (math.isfinite(f_plus) and math.isfinite(f_minus)):
            return {
                "passed": False,
                "reason": "non_finite_loss",
                "mismatches": [{"index": idx}],
                "max_abs_error": float("inf"),
                "max_rel_error": float("inf"),
                "numeric_grad": numeric_grad,
            }
        num_g = (f_plus - f_minus) / (2.0 * eps)
        numeric_grad.append(num_g)
        abs_err = abs(gs[idx] - num_g)
        denom = max(abs(gs[idx]), abs(num_g), 1e-12)
        rel_err = abs_err / denom
        max_abs_error = max(max_abs_error, abs_err)
        max_rel_error = max(max_rel_error, rel_err)
        if abs_err > atol + rtol * abs(num_g):
            mismatches.append(
                {
                    "index": idx,
                    "analytic": gs[idx],
                    "numeric": num_g,
                    "abs_error": abs_err,
                    "rel_error": rel_err,
                }
            )
    return {
        "passed": not mismatches,
        "reason": "ok" if not mismatches else "gradient_mismatch",
        "numeric_grad": numeric_grad,
        "max_abs_error": max_abs_error,
        "max_rel_error": max_rel_error,
        "mismatches": mismatches,
    }


def _compare_values(candidate: Any, reference: Any, atol: float, rtol: float, path: str, diffs: list[dict[str, Any]]) -> None:
    if isinstance(reference, bool) or isinstance(candidate, bool):
        if candidate is not reference:
            diffs.append({"path": path, "candidate": candidate, "reference": reference})
        return
    if isinstance(reference, (int, float)) and isinstance(candidate, (int, float)):
        if not (math.isfinite(float(candidate)) and math.isfinite(float(reference))):
            diffs.append({"path": path, "candidate": candidate, "reference": reference, "reason": "non_finite"})
            return
        if abs(float(candidate) - float(reference)) > atol + rtol * abs(float(reference)):
            diffs.append(
                {
                    "path": path,
                    "candidate": float(candidate),
                    "reference": float(reference),
                    "abs_error": abs(float(candidate) - float(reference)),
                }
            )
        return
    if isinstance(reference, dict) and isinstance(candidate, dict):
        if set(reference) != set(candidate):
            diffs.append({"path": path, "missing_keys": sorted(set(reference) - set(candidate)), "extra_keys": sorted(set(candidate) - set(reference))})
            return
        for key in sorted(reference):
            _compare_values(candidate[key], reference[key], atol, rtol, f"{path}.{key}", diffs)
        return
    if isinstance(reference, (list, tuple)) and isinstance(candidate, (list, tuple)):
        if len(reference) != len(candidate):
            diffs.append({"path": path, "candidate_len": len(candidate), "reference_len": len(reference)})
            return
        for i, (cv, rv) in enumerate(zip(candidate, reference, strict=True)):
            _compare_values(cv, rv, atol, rtol, f"{path}[{i}]", diffs)
        return
    if candidate != reference:
        diffs.append({"path": path, "candidate": candidate, "reference": reference})


def run_differential_check(
    candidate_fn: Callable[[Any], Any],
    reference_fn: Callable[[Any], Any],
    test_vectors: Sequence[Any],
    *,
    atol: float = 1e-9,
    rtol: float = 1e-7,
) -> dict[str, Any]:
    """Compare candidate against pinned reference across every output field/vector."""
    if not test_vectors:
        return {"passed": False, "reason": "empty_test_vectors", "case_count": 0, "mismatches": []}
    mismatches: list[dict[str, Any]] = []
    for idx, vec in enumerate(test_vectors):
        ref_out = reference_fn(vec)
        cand_out = candidate_fn(vec)
        diffs: list[dict[str, Any]] = []
        _compare_values(cand_out, ref_out, atol, rtol, "$", diffs)
        if diffs:
            mismatches.append({"case_index": idx, "diffs": diffs})
    return {
        "passed": not mismatches,
        "reason": "ok" if not mismatches else "differential_mismatch",
        "case_count": len(test_vectors),
        "mismatches": mismatches,
    }


def _receipt_path(workspace_root: Path | str, project_id: str, receipt_id: str) -> Path:
    pid = check_id(project_id)
    rid = check_id(receipt_id)
    root = Path(workspace_root).resolve()
    directory = workspace_path(Path("research_map") / f"{pid}.fidelity" / "receipts", root)
    path = workspace_path(directory / f"{rid}.json", root)
    if directory.is_symlink() or path.is_symlink():
        raise ValueError("Unsafe receipt path")
    return path


def sign_and_persist_verification_receipt(
    workspace_root: Path | str, project_id: str, receipt: VerificationReceipt
) -> tuple[dict[str, Any], Path]:
    signed = sign_broker_receipt(workspace_root, receipt.to_dict())
    path = _receipt_path(workspace_root, project_id, receipt.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        path,
        json.dumps(signed, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True),
    )
    return signed, path


def verify_persisted_receipt(workspace_root: Path | str, receipt_payload: dict[str, Any]) -> bool:
    if not isinstance(receipt_payload, dict):
        return False
    if receipt_payload.get("schema") != "dataforge.verification_receipt.v1":
        return False
    return verify_broker_receipt(workspace_root, receipt_payload)


def digest_payload(obj: Any) -> str:
    return sha256(canonical_bytes(obj)).hexdigest()
