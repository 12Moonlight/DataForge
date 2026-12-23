"""Bounded R10 + R11 evolutionary merge search reusing labs/budget_optimizer."""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from typing import Any

from ..labs.budget_optimizer import BudgetCap, BudgetOptimizer
from .discovery import append_negative_result

VALID_MERGE_METHODS = ("slerp", "ties", "dare", "linear", "task_arithmetic")
_TIES_KEYS = frozenset({"density", "trim_ratio", "sign_consensus", "ties_density"})
_DARE_KEYS = frozenset({"drop_rate", "rescale", "dare_drop_rate"})


def validate_merge_method_provenance(method_name: str, recipe: dict[str, Any]) -> None:
    """Forbid mislabeling TIES or DARE parameters as SLERP."""
    if not isinstance(method_name, str) or method_name not in VALID_MERGE_METHODS:
        raise ValueError(f"Unsupported merge method: {method_name}")
    if not isinstance(recipe, dict):
        raise TypeError("recipe must be a dict")
    keys = {str(k).strip().lower() for k in recipe}
    declared = str(recipe.get("algorithm") or "").strip().lower()
    if method_name == "slerp":
        if declared in ("ties", "dare") or (keys & _TIES_KEYS) or (keys & _DARE_KEYS):
            raise ValueError("Cannot label TIES/DARE recipe as SLERP")
    if method_name == "ties" and declared == "dare":
        raise ValueError("Declared algorithm 'dare' conflicts with merge_method 'ties'")
    if method_name == "dare" and declared == "ties":
        raise ValueError("Declared algorithm 'ties' conflicts with merge_method 'dare'")


def check_merge_numerical_parity(
    base_outputs: Sequence[float],
    merged_outputs: Sequence[float],
    *,
    atol: float = 1e-5,
    rtol: float = 1e-4,
) -> dict[str, Any]:
    """Ensure finite outputs and bounded numeric drift before/after merge."""
    if not base_outputs or len(base_outputs) != len(merged_outputs):
        raise ValueError("base_outputs and merged_outputs must be non-empty and equal length")
    max_abs = 0.0
    max_rel = 0.0
    failed = 0
    for b, m in zip(base_outputs, merged_outputs, strict=True):
        bf, mf = float(b), float(m)
        if not (math.isfinite(bf) and math.isfinite(mf)):
            return {
                "parity_ok": False,
                "reason": "non_finite_output",
                "max_abs_error": float("inf"),
                "max_rel_error": float("inf"),
                "failed_count": 1,
            }
        abs_e = abs(mf - bf)
        rel_e = abs_e / max(abs(bf), 1e-12)
        max_abs = max(max_abs, abs_e)
        max_rel = max(max_rel, rel_e)
        if abs_e > atol + rtol * abs(bf):
            failed += 1
    return {
        "parity_ok": failed == 0,
        "reason": "ok" if failed == 0 else "parity_threshold_exceeded",
        "max_abs_error": max_abs,
        "max_rel_error": max_rel,
        "failed_count": failed,
    }


def run_bounded_merge_search(
    initial_candidates: Sequence[dict[str, Any]],
    evaluate_fn: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    merge_method: str,
    max_trials: int = 8,
    max_wall_seconds: float = 60.0,
    max_memory_mb: float = 8192.0,
    param_ranges: dict[str, tuple[float, float]] | None = None,
    seed: int = 0,
    workspace_root: str | None = None,
    project_id: str | None = None,
    claim_id: str = "merge-search",
) -> dict[str, Any]:
    """Bounded evolutionary merge search reusing BudgetOptimizer + logging dominated trials."""
    if not initial_candidates:
        raise ValueError("initial_candidates must not be empty")
    for cand in initial_candidates:
        validate_merge_method_provenance(merge_method, cand)

    cap = BudgetCap(
        max_wall_seconds=max_wall_seconds,
        max_memory_mb=max_memory_mb,
        max_trials=max_trials,
    )
    rng = random.Random(seed)
    candidates: list[dict[str, Any]] = [dict(c) for c in initial_candidates]
    if param_ranges and len(candidates) < max_trials:
        while len(candidates) < max_trials:
            parent_a = rng.choice(initial_candidates)
            parent_b = rng.choice(initial_candidates)
            child: dict[str, Any] = {}
            for key in sorted(set(parent_a) | set(parent_b)):
                if key in param_ranges:
                    lo, hi = param_ranges[key]
                    base_val = 0.5 * (float(parent_a.get(key, lo)) + float(parent_b.get(key, hi)))
                    span = (hi - lo) * 0.1
                    mutated = max(lo, min(hi, base_val + rng.uniform(-span, span)))
                    child[key] = round(mutated, 6)
                else:
                    child[key] = parent_a.get(key, parent_b.get(key))
            validate_merge_method_provenance(merge_method, child)
            candidates.append(child)

    optimizer = BudgetOptimizer(cap)
    result = optimizer.run(candidates, evaluate_fn)
    best_score = result["best_trial"]["score"] if result["best_trial"] else None

    dominated_logged = 0
    if workspace_root and project_id:
        for record in result["history"]:
            is_dominated = (not record["accepted"]) or (
                best_score is not None and record["score"] < best_score
            )
            if is_dominated:
                append_negative_result(
                    workspace_root,
                    project_id,
                    {
                        "id": f"neg-merge-{record['trial_index']}",
                        "claim_id": claim_id,
                        "hypothesis_id": f"{merge_method}-search",
                        "summary": f"Merge trial {record['trial_index']} dominated or over budget",
                        "reason_code": "memory_cap_exceeded" if not record["accepted"] else "dominated_candidate",
                        "metrics": {
                            "score": record["score"],
                            "peak_memory_mb": record["peak_memory_mb"],
                            "candidate": record["candidate"],
                        },
                        "reproduction_status": "reproduced",
                        "scientific_outcome": "null_result",
                    },
                )
                dominated_logged += 1

    return {
        **result,
        "merge_method": merge_method,
        "dominated_logged": dominated_logged,
    }
