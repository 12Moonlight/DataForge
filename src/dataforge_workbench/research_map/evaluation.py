"""Phase 4 held-out evaluation guardrails: provenance, contamination, macro/micro & streaming."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..impact.eval_contract import check_split_contamination
from ..studio.eval_provenance import compare_inference_provenance
from .contracts import MetricContract
from .schema_v2 import canonical_bytes
from .store import ResearchMapStore

MAX_EVAL_BATCH_SIZE = 500


def verify_eval_readiness(
    base_lock: Mapping[str, Any] | None,
    candidate_lock: Mapping[str, Any] | None,
    samples: Sequence[Mapping[str, Any]],
    *,
    train_sample_digests: Sequence[str] | set[str] | None,
    dev_sample_ids: Sequence[str] | set[str] | None,
    base_tokenizer_ids: Sequence[int] | None,
    candidate_tokenizer_ids: Sequence[int] | None,
    metric_contract: MetricContract | Mapping[str, Any],
) -> dict[str, Any]:
    """Fail-closed preflight before accepting held-out eval comparisons."""
    provenance = compare_inference_provenance(base_lock, candidate_lock)
    contamination_status, contamination_reasons = check_split_contamination(
        samples,
        train_sample_digests=train_sample_digests,
        dev_sample_ids=dev_sample_ids,
    )
    tokenizer_parity_ok = (
        base_tokenizer_ids is not None
        and candidate_tokenizer_ids is not None
        and len(base_tokenizer_ids) > 0
        and list(base_tokenizer_ids) == list(candidate_tokenizer_ids)
    )
    mode = (
        metric_contract.aggregation_mode
        if isinstance(metric_contract, MetricContract)
        else metric_contract.get("aggregation_mode")
        if isinstance(metric_contract, Mapping)
        else None
    )
    mode_ok = mode in ("macro_benchmark", "micro_sample", "macro_source")

    blocking_reasons: list[str] = []
    if not provenance["comparable"]:
        blocking_reasons.append(f"provenance_not_comparable:{','.join(provenance['mismatched_fields'])}")
    if contamination_status != "CLEAN":
        blocking_reasons.append(f"contamination:{contamination_status}")
    if not tokenizer_parity_ok:
        blocking_reasons.append("tokenizer_id_mismatch")
    if not mode_ok:
        blocking_reasons.append("invalid_metric_aggregation_mode")

    return {
        "ready": not blocking_reasons,
        "provenance": provenance,
        "contamination_status": contamination_status,
        "contamination_reasons": contamination_reasons,
        "tokenizer_parity_ok": tokenizer_parity_ok,
        "weighting_mode": mode,
        "blocking_reasons": blocking_reasons,
    }


def evaluate_benchmark_aggregation(
    rows_by_benchmark: Mapping[str, Mapping[str, float]],
    benchmark_sample_counts: Mapping[str, int],
    *,
    metric_contract: MetricContract | Mapping[str, Any],
    baseline_method: str | None = None,
    candidate_method: str | None = None,
) -> dict[str, Any]:
    """Compute BOTH macro_benchmark and micro_sample aggregates and detect sign reversal."""
    if not rows_by_benchmark:
        raise ValueError("rows_by_benchmark must not be empty")
    mode = (
        metric_contract.aggregation_mode
        if isinstance(metric_contract, MetricContract)
        else metric_contract.get("aggregation_mode")
    )
    weights_cfg = (
        metric_contract.benchmark_weights
        if isinstance(metric_contract, MetricContract)
        else metric_contract.get("benchmark_weights") or {}
    )
    if mode not in ("macro_benchmark", "micro_sample", "macro_source"):
        raise ValueError(f"Unsupported aggregation_mode: {mode}")

    benchmarks = sorted(rows_by_benchmark)
    methods = sorted({m for b in benchmarks for m in rows_by_benchmark[b]})
    if not methods:
        raise ValueError("No methods supplied in rows_by_benchmark")
    for b in benchmarks:
        count = benchmark_sample_counts.get(b)
        if type(count) is not int or count <= 0:
            raise ValueError(f"Benchmark {b} requires a positive integer sample count")
        for m in methods:
            if m not in rows_by_benchmark[b]:
                raise ValueError(f"Missing score for method {m} on benchmark {b}")
            val = float(rows_by_benchmark[b][m])
            if not math.isfinite(val):
                raise ValueError(f"Non-finite score for method {m} on benchmark {b}")

    macro_weights = {
        b: float(weights_cfg.get(b, 1.0)) for b in benchmarks
    }
    total_macro_w = math.fsum(macro_weights.values())
    total_samples = sum(benchmark_sample_counts[b] for b in benchmarks)
    if total_macro_w <= 0:
        raise ValueError("Benchmark weights must sum to a positive value")

    macro_scores: dict[str, float] = {}
    micro_scores: dict[str, float] = {}
    for m in methods:
        macro_scores[m] = math.fsum(
            macro_weights[b] * float(rows_by_benchmark[b][m]) for b in benchmarks
        ) / total_macro_w
        micro_scores[m] = math.fsum(
            benchmark_sample_counts[b] * float(rows_by_benchmark[b][m]) for b in benchmarks
        ) / total_samples

    sign_reversal = False
    comparison: dict[str, Any] | None = None
    if len(methods) >= 2:
        base_m = baseline_method or methods[0]
        cand_m = candidate_method or methods[1]
        macro_delta = macro_scores[cand_m] - macro_scores[base_m]
        micro_delta = micro_scores[cand_m] - micro_scores[base_m]
        sign_reversal = (macro_delta > 0 and micro_delta < 0) or (macro_delta < 0 and micro_delta > 0)
        comparison = {
            "baseline_method": base_m,
            "candidate_method": cand_m,
            "macro_delta": round(macro_delta, 6),
            "micro_delta": round(micro_delta, 6),
            "sign_reversal_detected": sign_reversal,
        }

    selected = micro_scores if mode == "micro_sample" else macro_scores
    return {
        "weighting_mode": mode,
        "macro_benchmark_scores": {k: round(v, 6) for k, v in macro_scores.items()},
        "micro_sample_scores": {k: round(v, 6) for k, v in micro_scores.items()},
        "selected_scores": {k: round(v, 6) for k, v in selected.items()},
        "total_samples": total_samples,
        "sign_reversal_detected": sign_reversal,
        "comparison": comparison,
    }


def run_chunked_eval_batches(
    samples: Sequence[Mapping[str, Any]],
    batch_scorer: Callable[[list[Mapping[str, Any]]], Sequence[Mapping[str, Any]]],
    *,
    batch_size: int = MAX_EVAL_BATCH_SIZE,
) -> dict[str, Any]:
    """Deterministically evaluate >500 samples in <=500 batches with exact full-split aggregation."""
    if type(batch_size) is not int or not (1 <= batch_size <= MAX_EVAL_BATCH_SIZE):
        raise ValueError(f"batch_size must be between 1 and {MAX_EVAL_BATCH_SIZE}")
    total = len(samples)
    if total == 0:
        raise ValueError("samples must not be empty")

    all_scored: list[dict[str, Any]] = []
    batches = 0
    for offset in range(0, total, batch_size):
        batch = list(samples[offset : offset + batch_size])
        scored = list(batch_scorer(batch))
        if len(scored) != len(batch):
            raise ValueError("batch_scorer must return one scored record per input sample")
        all_scored.extend(dict(item) for item in scored)
        batches += 1

    scores = [float(item["score"]) for item in all_scored]
    if any(not math.isfinite(s) for s in scores):
        raise ValueError("Scored sample contains non-finite value")
    passed_count = sum(1 for item in all_scored if item.get("passed") is True)
    digest_input = [
        {"sample_id": item.get("sample_id"), "score": float(item["score"]), "passed": bool(item.get("passed"))}
        for item in all_scored
    ]
    return {
        "total_available_samples": total,
        "sample_count": len(all_scored),
        "partial_sample_capped": False,
        "batches_executed": batches,
        "batch_size": batch_size,
        "passed_count": passed_count,
        "pass_rate": passed_count / total,
        "overall_score": math.fsum(scores) / total,
        "suite_digest": hashlib.sha256(canonical_bytes(digest_input)).hexdigest(),
    }


def invalidate_on_split_change(
    workspace_root: str, project_id: str, new_split_sha256: str
) -> dict[str, Any]:
    """Invalidate linked claim evaluations whenever held-out dataset/split changes."""
    store = ResearchMapStore(workspace_root)
    return store.invalidate_claims(project_id, "source", new_split_sha256)
