"""Four fast local pre-GPU smoke-checks (<3 min budget, pure stdlib)."""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from typing import Any

SMOKE_BUDGET_SECONDS = 180.0
VALID_AGGREGATION_MODES = ("macro_benchmark", "micro_sample", "macro_source")


def check_tokenization_and_loss_mask(
    samples: Sequence[dict[str, Any]], golden_vectors: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    if not samples or not golden_vectors:
        return {"name": "tokenization_loss_mask", "status": "unavailable", "reason": "missing_samples_or_golden"}
    by_id = {str(item.get("id")): item for item in golden_vectors if isinstance(item, dict) and item.get("id") is not None}
    mismatches: list[str] = []
    for sample in samples:
        sid = str(sample.get("id"))
        if sid not in by_id:
            mismatches.append(f"missing_golden:{sid}")
            continue
        golden = by_id[sid]
        if sample.get("input_ids") != golden.get("input_ids"):
            mismatches.append(f"input_ids_mismatch:{sid}")
        mask = sample.get("loss_mask")
        if mask != golden.get("loss_mask") or not isinstance(mask, list) or not any(v == 1 for v in mask):
            mismatches.append(f"loss_mask_mismatch:{sid}")
    return {
        "name": "tokenization_loss_mask",
        "status": "passed" if not mismatches else "failed",
        "checked": len(samples),
        "mismatches": mismatches,
    }


def check_single_step_loss_and_grad(loss_val: float, grads: Sequence[float]) -> dict[str, Any]:
    if isinstance(loss_val, bool) or not isinstance(loss_val, (int, float)) or not math.isfinite(float(loss_val)):
        return {"name": "single_step_loss_and_grad", "status": "failed", "reason": "non_finite_loss"}
    if not grads:
        return {"name": "single_step_loss_and_grad", "status": "failed", "reason": "empty_grads"}
    parsed: list[float] = []
    for g in grads:
        if isinstance(g, bool) or not isinstance(g, (int, float)) or not math.isfinite(float(g)):
            return {"name": "single_step_loss_and_grad", "status": "failed", "reason": "non_finite_grad"}
        parsed.append(float(g))
    grad_norm = math.sqrt(math.fsum(g * g for g in parsed))
    if grad_norm == 0.0:
        return {"name": "single_step_loss_and_grad", "status": "failed", "reason": "zero_gradient_norm"}
    return {
        "name": "single_step_loss_and_grad",
        "status": "passed",
        "loss": float(loss_val),
        "grad_norm": grad_norm,
    }


def check_metric_aggregation_contract(
    metric_contract: dict[str, Any], scores_by_benchmark: dict[str, dict[str, float]]
) -> dict[str, Any]:
    if not isinstance(metric_contract, dict) or not isinstance(scores_by_benchmark, dict) or not scores_by_benchmark:
        return {"name": "metric_aggregation_contract", "status": "failed", "reason": "missing_contract_or_scores"}
    mode = metric_contract.get("aggregation_mode")
    if mode not in VALID_AGGREGATION_MODES:
        return {"name": "metric_aggregation_contract", "status": "failed", "reason": "invalid_aggregation_mode"}
    denominator = str(metric_contract.get("denominator") or "").strip()
    if not denominator:
        return {"name": "metric_aggregation_contract", "status": "failed", "reason": "missing_denominator"}
    for bench, values in scores_by_benchmark.items():
        if not isinstance(values, dict) or "score" not in values or "count" not in values:
            return {"name": "metric_aggregation_contract", "status": "failed", "reason": f"incomplete_benchmark:{bench}"}
        if not math.isfinite(float(values["score"])) or int(values["count"]) <= 0:
            return {"name": "metric_aggregation_contract", "status": "failed", "reason": f"invalid_benchmark_values:{bench}"}
    return {
        "name": "metric_aggregation_contract",
        "status": "passed",
        "aggregation_mode": mode,
        "denominator": denominator,
        "benchmarks": sorted(scores_by_benchmark),
    }


def check_seed_and_env_determinism(
    env_fingerprint: dict[str, Any], seed_manifest: dict[str, Any]
) -> dict[str, Any]:
    if not isinstance(env_fingerprint, dict) or not env_fingerprint.get("runtime_sha256"):
        return {"name": "seed_and_env_determinism", "status": "failed", "reason": "missing_env_fingerprint"}
    det_class = env_fingerprint.get("determinism_class")
    if det_class not in ("exact_deterministic", "seed_controlled_cpu", "gpu_nondeterministic"):
        return {"name": "seed_and_env_determinism", "status": "failed", "reason": "invalid_determinism_class"}
    seeds = seed_manifest.get("seeds") if isinstance(seed_manifest, dict) else None
    if not isinstance(seeds, list) or not seeds or any(type(s) is not int for s in seeds):
        return {"name": "seed_and_env_determinism", "status": "failed", "reason": "missing_or_invalid_seeds"}
    return {
        "name": "seed_and_env_determinism",
        "status": "passed",
        "determinism_class": det_class,
        "seed_count": len(seeds),
    }


def run_pre_gpu_smoke_checks(spec: dict[str, Any], *, budget_seconds: float = SMOKE_BUDGET_SECONDS) -> dict[str, Any]:
    """Run all 4 fast local pre-GPU smoke-checks fail-closed."""
    start = time.monotonic()
    if not isinstance(spec, dict):
        return {"all_passed": False, "checks": [], "elapsed_ms": 0.0, "blocking_reasons": ["invalid_spec"]}
    checks = [
        check_tokenization_and_loss_mask(spec.get("samples") or [], spec.get("golden_vectors") or []),
        check_single_step_loss_and_grad(spec.get("loss_val"), spec.get("grads") or []),
        check_metric_aggregation_contract(spec.get("metric_contract") or {}, spec.get("scores_by_benchmark") or {}),
        check_seed_and_env_determinism(spec.get("env_fingerprint") or {}, spec.get("seed_manifest") or {}),
    ]
    elapsed_s = time.monotonic() - start
    blocking = [
        f"{item['name']}:{item.get('reason') or item['status']}"
        for item in checks
        if item.get("status") != "passed"
    ]
    if elapsed_s > budget_seconds:
        blocking.append("smoke_check_budget_exceeded")
    return {
        "all_passed": not blocking,
        "checks": checks,
        "elapsed_ms": round(elapsed_s * 1000.0, 3),
        "blocking_reasons": blocking,
    }
