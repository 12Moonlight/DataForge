"""Tests for DF-049, DF-050, and DF-051 (MoE Eq. 4 import, evaluation, gate)."""

from __future__ import annotations

import copy
import math

import pytest

from dataforge_workbench.impact.moe_eq4 import (
    evaluate_llamacpp_eq4_gate,
    evaluate_moe_topk_variants,
    import_sglang_result,
    renormalize_topk_eq4,
)


def _sample_sglang_payload(*, params_b: float = 30.0) -> dict:
    return {
        "checkpoint_id": "example/consumer-moe-30b",
        "checkpoint_revision": "a" * 40,
        "params_b": params_b,
        "runtime_name": "sglang",
        "runtime_version": "0.4.6.post1",
        "runtime_commit": "0123456789abcdef0123456789abcdef01234567",
        "machine": {"machine_id": "lab-ref", "device": "cuda_ref"},
        "held_out_prompts": ["p1", "p2"],
        "config": {"trained_top_k": 2, "active_top_k": 4},
        "metrics": {"ttft_ms": 42.5, "peak_memory_gb": 19.2},
        "data_origin": "reference_simulation",
    }


def test_import_sglang_result_is_non_mutating_and_deterministic() -> None:
    payload = _sample_sglang_payload(params_b=30.0)
    workspace = {"active_model": "base-model-a", "default_top_k": 2}
    payload_before = copy.deepcopy(payload)
    ws_before = copy.deepcopy(workspace)

    imported_1 = import_sglang_result(payload, workspace_state=workspace)
    imported_2 = import_sglang_result(payload, workspace_state=workspace)

    assert payload == payload_before
    assert workspace == ws_before
    assert imported_1["active_model_mutated"] is False
    assert imported_1["default_settings_mutated"] is False
    assert imported_1["mutates_defaults"] is False
    assert imported_1["workspace_active_model_before"] == "base-model-a"
    assert imported_1["workspace_active_model_after"] == "base-model-a"
    assert imported_1["import_digest"] == imported_2["import_digest"]

    # Mutating returned record must not affect input payload.
    imported_1["held_out_prompts"].append("injected")
    assert payload["held_out_prompts"] == ["p1", "p2"]


def test_import_sglang_result_rejects_above_70b_and_invalid_runtime() -> None:
    with pytest.raises(ValueError, match="70.0B"):
        import_sglang_result(_sample_sglang_payload(params_b=72.0))

    bad_runtime = _sample_sglang_payload()
    bad_runtime["runtime_name"] = "other"
    with pytest.raises(ValueError, match="sglang"):
        import_sglang_result(bad_runtime)

    bad_rev = _sample_sglang_payload()
    bad_rev["checkpoint_revision"] = "not-a-sha"
    with pytest.raises(ValueError, match="checkpoint_revision"):
        import_sglang_result(bad_rev)


def test_renormalize_topk_eq4_preserves_trained_probability_mass() -> None:
    weights = [0.40, 0.30, 0.15, 0.10, 0.05]
    result = renormalize_topk_eq4(weights, trained_top_k=2, new_top_k=4)

    assert result["orig_indices"] == [0, 1]
    assert result["active_indices"] == [0, 1, 2, 3]
    assert math.isclose(result["orig_mass"], 0.70, abs_tol=1e-12)
    assert math.isclose(result["uncalibrated_mass"], 0.95, abs_tol=1e-12)
    assert math.isclose(result["scale_factor"], 0.70 / 0.95, rel_tol=1e-12)
    assert math.isclose(result["calibrated_mass"], result["orig_mass"], abs_tol=1e-9)
    assert result["mass_abs_err"] <= 1e-9
    assert result["calibrated_weights"][4] == 0.0

    # Expansion/contraction reverse direction (trained top-4 -> active top-2)
    contracted = renormalize_topk_eq4(weights, trained_top_k=4, new_top_k=2)
    assert math.isclose(contracted["scale_factor"], 0.95 / 0.70, rel_tol=1e-12)
    assert math.isclose(contracted["calibrated_mass"], 0.95, abs_tol=1e-9)

    with pytest.raises(ValueError, match="> 0"):
        renormalize_topk_eq4([0.0, 0.0, 0.0], trained_top_k=1, new_top_k=2)


def _make_group(batch_size: int, run_state: str, *, origin: str = "reference_simulation") -> list[dict]:
    base = {
        "batch_size": batch_size,
        "run_state": run_state,
        "checkpoint_id": "example/consumer-moe-30b",
        "runtime_version": "0.4.6.post1",
        "machine_id": "lab-ref",
        "held_out_prompt_hash": "b" * 64,
        "params_b": 30.0,
        "data_origin": origin,
    }
    return [
        {
            **base,
            "arm": "trained_topk",
            "vi_quality": 0.80,
            "json_valid_rate": 0.92,
            "tool_call_valid_rate": 0.88,
            "total_output_tokens": 512,
            "ttft_ms": 50.0,
            "total_latency_ms": 1000.0,
            "peak_memory_gb": 18.0,
        },
        {
            **base,
            "arm": "changed_topk_uncalibrated",
            "vi_quality": 0.74,
            "json_valid_rate": 0.81,
            "tool_call_valid_rate": 0.77,
            "total_output_tokens": 512,
            "ttft_ms": 54.0,
            "total_latency_ms": 1080.0,
            "peak_memory_gb": 18.4,
        },
        {
            **base,
            "arm": "changed_topk_eq4",
            "vi_quality": 0.82,
            "json_valid_rate": 0.94,
            "tool_call_valid_rate": 0.90,
            "total_output_tokens": 512,
            "ttft_ms": 55.0,
            "total_latency_ms": 1090.0,
            "peak_memory_gb": 18.4,
        },
    ]


def test_evaluate_moe_topk_variants_separates_batches_and_cold_warm() -> None:
    records = _make_group(1, "cold") + _make_group(1, "warm") + _make_group(4, "warm")
    report = evaluate_moe_topk_variants(records)

    assert report["group_count"] == 3
    assert report["mixed_batch_or_state"] is False
    assert report["live_sglang_cuda_status"] == "not_measured"
    keys = [(g["batch_size"], g["run_state"]) for g in report["groups"]]
    assert keys == [(1, "cold"), (1, "warm"), (4, "warm")]
    assert math.isclose(report["groups"][0]["delta_eq4_vs_uncalibrated"]["vi_quality"], 0.08, abs_tol=1e-6)


def test_evaluate_moe_topk_variants_rejects_mismatch_and_missing_arm() -> None:
    records = _make_group(1, "warm")
    records[1]["runtime_version"] = "0.4.5"
    with pytest.raises(ValueError, match="mismatched 'runtime_version'"):
        evaluate_moe_topk_variants(records)

    incomplete = _make_group(1, "warm")[:2]
    with pytest.raises(ValueError, match="missing arms"):
        evaluate_moe_topk_variants(incomplete)


def test_evaluate_llamacpp_eq4_gate_fails_closed() -> None:
    stop_meta = evaluate_llamacpp_eq4_gate(
        checkpoint_verified=True,
        metadata_override_only=True,
        eq4_numeric_max_abs_err=0.0,
        target_host_measured=True,
    )
    assert stop_meta["decision"] == "STOP"
    assert stop_meta["keep_stock_llamacpp_fallback"] is True
    assert stop_meta["metadata_override_sufficient"] is False
    assert "metadata_override_only_is_not_eq4" in stop_meta["reasons"]

    stop_unmeasured = evaluate_llamacpp_eq4_gate(
        checkpoint_verified=False,
        metadata_override_only=False,
        eq4_numeric_max_abs_err=None,
        target_host_measured=False,
    )
    assert stop_unmeasured["decision"] == "STOP"
    assert stop_unmeasured["keep_stock_llamacpp_fallback"] is True
    assert "checkpoint_not_verified" in stop_unmeasured["reasons"]
    assert "eq4_numeric_reference_missing" in stop_unmeasured["reasons"]
    assert "target_host_not_measured" in stop_unmeasured["reasons"]

    proceed = evaluate_llamacpp_eq4_gate(
        checkpoint_verified=True,
        metadata_override_only=False,
        eq4_numeric_max_abs_err=1e-7,
        target_host_measured=True,
    )
    assert proceed["decision"] == "PROCEED"
    assert proceed["keep_stock_llamacpp_fallback"] is True
    assert proceed["reasons"] == []
