"""Opt-in MoE active-expert Eq. 4 import, evaluation, and llama.cpp gate.

Pure standard-library helpers scoped to consumer models (<= 70B parameters).
Importing SGLang experiment receipts is strictly non-mutating and never alters
active model pointers or default serving settings.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from typing import Any

MAX_CONSUMER_PARAMS_B = 70.0
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")
_VALID_RUN_STATES = frozenset({"cold", "warm"})
_REQUIRED_ARMS = ("trained_topk", "changed_topk_uncalibrated", "changed_topk_eq4")


def _canonical_json_sha256(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_params_b(params_b: Any, label: str = "params_b") -> float | None:
    if params_b is None:
        return None
    if isinstance(params_b, bool) or not isinstance(params_b, (int, float)):
        raise TypeError(f"{label} must be numeric")
    value = float(params_b)
    if value <= 0 or math.isnan(value):
        raise ValueError(f"{label} must be positive")
    if value > MAX_CONSUMER_PARAMS_B:
        raise ValueError(f"{label}={value} exceeds consumer scope cap ({MAX_CONSUMER_PARAMS_B}B)")
    return value


def _validate_revision(revision: Any) -> str:
    if not isinstance(revision, str) or not _HEX_SHA_RE.match(revision.strip()):
        raise ValueError("checkpoint_revision must be a 40-char git SHA or 64-char SHA-256 digest")
    return revision.strip().lower()


def _validate_positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


def import_sglang_result(
    payload: dict[str, Any],
    *,
    workspace_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and normalize a version-pinned SGLang receipt without mutation.

    Never mutates ``payload``, ``workspace_state``, active model selection, or
    default settings.
    """
    if not isinstance(payload, dict):
        raise TypeError("SGLang payload must be a JSON object")

    snapshot = copy.deepcopy(payload)
    ws_snapshot = copy.deepcopy(workspace_state) if workspace_state is not None else None

    checkpoint_id = snapshot.get("checkpoint_id")
    if not isinstance(checkpoint_id, str) or not checkpoint_id.strip():
        raise ValueError("checkpoint_id is required")
    checkpoint_revision = _validate_revision(snapshot.get("checkpoint_revision"))

    runtime_name = str(snapshot.get("runtime_name", "")).strip().lower()
    if runtime_name != "sglang":
        raise ValueError("runtime_name must be 'sglang'")
    runtime_version = snapshot.get("runtime_version")
    runtime_commit = snapshot.get("runtime_commit")
    if not isinstance(runtime_version, str) or not runtime_version.strip():
        raise ValueError("runtime_version is required")
    if not isinstance(runtime_commit, str) or not runtime_commit.strip():
        raise ValueError("runtime_commit is required")

    machine = snapshot.get("machine")
    if not isinstance(machine, dict) or not machine:
        raise ValueError("machine descriptor object is required")

    held_out_prompts = snapshot.get("held_out_prompts")
    if not isinstance(held_out_prompts, list) or not held_out_prompts:
        raise ValueError("held_out_prompts must be a non-empty list")

    config = snapshot.get("config")
    if not isinstance(config, dict):
        raise TypeError("config object is required")
    trained_top_k = _validate_positive_int(config.get("trained_top_k"), "config.trained_top_k")
    active_top_k = _validate_positive_int(config.get("active_top_k"), "config.active_top_k")

    params_b = _validate_params_b(snapshot.get("params_b"))
    raw_origin = str(snapshot.get("data_origin", "reference_simulation")).strip()
    if raw_origin not in {"reference_simulation", "live_sglang_cuda"}:
        raise ValueError("data_origin must be 'reference_simulation' or 'live_sglang_cuda'")

    normalized = {
        "schema_version": 1,
        "kind": "moe_eq4_sglang_import",
        "checkpoint_id": checkpoint_id.strip(),
        "checkpoint_revision": checkpoint_revision,
        "params_b": params_b,
        "runtime_name": "sglang",
        "runtime_version": runtime_version.strip(),
        "runtime_commit": runtime_commit.strip(),
        "machine": machine,
        "held_out_prompts": held_out_prompts,
        "held_out_prompt_hash": _canonical_json_sha256(held_out_prompts),
        "config": {
            **config,
            "trained_top_k": trained_top_k,
            "active_top_k": active_top_k,
        },
        "metrics": snapshot.get("metrics") if isinstance(snapshot.get("metrics"), dict) else {},
        "data_origin": raw_origin,
        "active_model_mutated": False,
        "default_settings_mutated": False,
        "mutates_defaults": False,
        "workspace_active_model_before": (
            ws_snapshot.get("active_model") if isinstance(ws_snapshot, dict) else None
        ),
        "workspace_active_model_after": (
            ws_snapshot.get("active_model") if isinstance(ws_snapshot, dict) else None
        ),
    }
    normalized["import_digest"] = _canonical_json_sha256(normalized)
    return normalized


def renormalize_topk_eq4(
    router_weights: list[float],
    *,
    trained_top_k: int,
    new_top_k: int,
) -> dict[str, Any]:
    """Apply per-token Eq. 4 active-expert weight renormalization.

    Computes ``alpha = sum(top trained_top_k weights) / sum(top new_top_k weights)``
    and scales the active ``new_top_k`` weights by ``alpha`` so total active
    probability mass matches the trained top-k mass.
    """
    if not isinstance(router_weights, list) or not router_weights:
        raise ValueError("router_weights must be a non-empty list")
    weights: list[float] = []
    for idx, val in enumerate(router_weights):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise TypeError(f"router_weights[{idx}] must be numeric")
        w = float(val)
        if w < 0 or math.isnan(w):
            raise ValueError(f"router_weights[{idx}] must be non-negative")
        weights.append(w)

    trained_k = _validate_positive_int(trained_top_k, "trained_top_k")
    new_k = _validate_positive_int(new_top_k, "new_top_k")
    if trained_k > len(weights):
        raise ValueError("trained_top_k exceeds number of experts")
    if new_k > len(weights):
        raise ValueError("new_top_k exceeds number of experts")

    ranked = sorted(enumerate(weights), key=lambda pair: (-pair[1], pair[0]))
    orig_indices = [idx for idx, _ in ranked[:trained_k]]
    active_indices = [idx for idx, _ in ranked[:new_k]]

    orig_mass = sum(weights[idx] for idx in orig_indices)
    uncalibrated_mass = sum(weights[idx] for idx in active_indices)
    if uncalibrated_mass <= 0.0:
        raise ValueError("sum of selected new_top_k weights must be > 0")

    scale_factor = orig_mass / uncalibrated_mass
    calibrated_weights = [0.0] * len(weights)
    for idx in active_indices:
        calibrated_weights[idx] = weights[idx] * scale_factor

    calibrated_mass = sum(calibrated_weights[idx] for idx in active_indices)
    mass_abs_err = abs(calibrated_mass - orig_mass)
    return {
        "trained_top_k": trained_k,
        "new_top_k": new_k,
        "orig_indices": orig_indices,
        "active_indices": active_indices,
        "orig_mass": orig_mass,
        "uncalibrated_mass": uncalibrated_mass,
        "scale_factor": scale_factor,
        "calibrated_weights": calibrated_weights,
        "calibrated_mass": calibrated_mass,
        "mass_abs_err": mass_abs_err,
    }


def evaluate_moe_topk_variants(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare trained, uncalibrated, and Eq. 4 calibrated MoE top-k variants.

    Strictly separates groups by ``(batch_size, run_state)`` and verifies that
    checkpoint, runtime version, machine, and held-out prompt hash match inside
    every compared group.
    """
    if not isinstance(records, list) or not records:
        raise ValueError("records must be a non-empty list")

    groups: dict[tuple[int, str], dict[str, dict[str, Any]]] = {}
    live_cuda_present = False

    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            raise TypeError(f"records[{idx}] must be a dict")
        batch_size = _validate_positive_int(rec.get("batch_size"), f"records[{idx}].batch_size")
        run_state = str(rec.get("run_state", "")).strip().lower()
        if run_state not in _VALID_RUN_STATES:
            raise ValueError(f"records[{idx}].run_state must be 'cold' or 'warm'")
        arm = str(rec.get("arm", "")).strip()
        if arm not in _REQUIRED_ARMS:
            raise ValueError(f"records[{idx}].arm must be one of {_REQUIRED_ARMS}")
        if rec.get("data_origin") == "live_sglang_cuda":
            live_cuda_present = True
        _validate_params_b(rec.get("params_b"), f"records[{idx}].params_b")

        key = (batch_size, run_state)
        bucket = groups.setdefault(key, {})
        if arm in bucket:
            raise ValueError(f"duplicate arm '{arm}' for batch_size={batch_size}, run_state={run_state}")
        bucket[arm] = rec

    metric_fields = (
        "vi_quality",
        "json_valid_rate",
        "tool_call_valid_rate",
        "total_output_tokens",
        "ttft_ms",
        "total_latency_ms",
        "peak_memory_gb",
    )
    match_fields = ("checkpoint_id", "runtime_version", "machine_id", "held_out_prompt_hash")

    evaluated_groups: list[dict[str, Any]] = []
    for (batch_size, run_state), bucket in sorted(groups.items()):
        missing = [arm for arm in _REQUIRED_ARMS if arm not in bucket]
        if missing:
            raise ValueError(
                f"group (batch_size={batch_size}, run_state={run_state}) missing arms: {missing}"
            )
        ref = bucket[_REQUIRED_ARMS[0]]
        for field in match_fields:
            ref_val = ref.get(field)
            if not ref_val:
                raise ValueError(f"missing '{field}' in matched arm '{_REQUIRED_ARMS[0]}'")
            for arm in _REQUIRED_ARMS[1:]:
                if bucket[arm].get(field) != ref_val:
                    raise ValueError(
                        f"mismatched '{field}' in group (batch_size={batch_size}, run_state={run_state})"
                    )

        arm_metrics: dict[str, dict[str, Any]] = {}
        group_origins: set[str] = set()
        for arm in _REQUIRED_ARMS:
            src = bucket[arm]
            origin = str(src.get("data_origin", "reference_simulation"))
            group_origins.add(origin)
            arm_metrics[arm] = {
                **{m: src.get(m) for m in metric_fields},
                "data_origin": origin,
            }

        eq4 = arm_metrics["changed_topk_eq4"]
        uncal = arm_metrics["changed_topk_uncalibrated"]
        base = arm_metrics["trained_topk"]
        evaluated_groups.append(
            {
                "batch_size": batch_size,
                "run_state": run_state,
                "checkpoint_id": ref["checkpoint_id"],
                "runtime_version": ref["runtime_version"],
                "machine_id": ref["machine_id"],
                "held_out_prompt_hash": ref["held_out_prompt_hash"],
                "arms": arm_metrics,
                "delta_eq4_vs_uncalibrated": {
                    "vi_quality": _safe_diff(eq4["vi_quality"], uncal["vi_quality"]),
                    "json_valid_rate": _safe_diff(eq4["json_valid_rate"], uncal["json_valid_rate"]),
                    "tool_call_valid_rate": _safe_diff(
                        eq4["tool_call_valid_rate"], uncal["tool_call_valid_rate"]
                    ),
                    "ttft_ms": _safe_diff(eq4["ttft_ms"], uncal["ttft_ms"]),
                    "total_latency_ms": _safe_diff(eq4["total_latency_ms"], uncal["total_latency_ms"]),
                    "peak_memory_gb": _safe_diff(eq4["peak_memory_gb"], uncal["peak_memory_gb"]),
                },
                "delta_eq4_vs_trained": {
                    "vi_quality": _safe_diff(eq4["vi_quality"], base["vi_quality"]),
                    "json_valid_rate": _safe_diff(eq4["json_valid_rate"], base["json_valid_rate"]),
                    "tool_call_valid_rate": _safe_diff(
                        eq4["tool_call_valid_rate"], base["tool_call_valid_rate"]
                    ),
                },
                "data_origins": sorted(group_origins),
            }
        )

    return {
        "schema_version": 1,
        "group_count": len(evaluated_groups),
        "groups": evaluated_groups,
        "live_sglang_cuda_status": "measured" if live_cuda_present else "not_measured",
        "mixed_batch_or_state": False,
    }


def _safe_diff(a: Any, b: Any) -> float | None:
    if isinstance(a, (int, float)) and not isinstance(a, bool) and isinstance(b, (int, float)) and not isinstance(b, bool):
        return round(float(a) - float(b), 6)
    return None


def evaluate_llamacpp_eq4_gate(
    *,
    checkpoint_verified: bool,
    metadata_override_only: bool,
    eq4_numeric_max_abs_err: float | None,
    target_host_measured: bool,
    tolerance: float = 1e-5,
) -> dict[str, Any]:
    """Fail-closed gate for deciding whether to pursue a llama.cpp Eq. 4 path.

    Metadata-only overrides are explicitly insufficient. Stock llama.cpp
    fallback is always retained.
    """
    reasons: list[str] = []
    if metadata_override_only:
        reasons.append("metadata_override_only_is_not_eq4")
    if not checkpoint_verified:
        reasons.append("checkpoint_not_verified")
    if eq4_numeric_max_abs_err is None:
        reasons.append("eq4_numeric_reference_missing")
    elif (
        isinstance(eq4_numeric_max_abs_err, bool)
        or not isinstance(eq4_numeric_max_abs_err, (int, float))
        or float(eq4_numeric_max_abs_err) != float(eq4_numeric_max_abs_err)
        or float(eq4_numeric_max_abs_err) < 0
        or float(eq4_numeric_max_abs_err) > tolerance
    ):
        reasons.append(f"eq4_numeric_error_exceeds_tolerance({eq4_numeric_max_abs_err}>{tolerance})")
    if not target_host_measured:
        reasons.append("target_host_not_measured")

    decision = "PROCEED" if not reasons else "STOP"
    return {
        "decision": decision,
        "keep_stock_llamacpp_fallback": True,
        "metadata_override_sufficient": False,
        "tolerance": tolerance,
        "eq4_numeric_max_abs_err": eq4_numeric_max_abs_err,
        "reasons": reasons,
    }


__all__ = [
    "MAX_CONSUMER_PARAMS_B",
    "evaluate_llamacpp_eq4_gate",
    "evaluate_moe_topk_variants",
    "import_sglang_result",
    "renormalize_topk_eq4",
]
