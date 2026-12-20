"""Wave B tests: DF-081 (VI/EN canary & Q8_0 imatrix), DF-045 (best settings), DF-080 (4-col matrix), DF-046..048."""

from __future__ import annotations

import pytest

from dataforge_workbench.benchmark.mlx_eval import (
    build_mlx_eval_record,
    probe_mlx_lm_environment,
)
from dataforge_workbench.benchmark.moe_cache_eval import (
    measure_local_ram_ssd_read_ms,
    simulate_expert_cache_policy,
)
from dataforge_workbench.benchmark.settings_finder import find_best_settings
from dataforge_workbench.impact.canary import analyze_skill_buckets
from dataforge_workbench.impact.hardware_matrix import (
    HardwareCapabilityRecord,
    lookup_exact_capability,
    merge_capability_records,
)
from dataforge_workbench.studio.gguf_quant_guard import (
    compare_sensitive_quant_outputs,
    evaluate_imatrix_usage,
)


def test_df081_hidden_english_regression_in_12_of_16_tie():
    samples = []
    # 6 EN cases: baseline 6/6, candidate 4/6 (2 pass_to_fail regressions)
    for i in range(6):
        samples.append(
            {
                "sample_id": f"en-{i}",
                "skill_bucket": "en_instruction",
                "language": "en",
                "baseline_passed": True,
                "candidate_passed": i < 4,
            }
        )
    # 10 VI cases: baseline 6/10, candidate 8/10 (+2 fail_to_pass gains)
    for i in range(10):
        samples.append(
            {
                "sample_id": f"vi-{i}",
                "skill_bucket": "vi_chat",
                "language": "vi",
                "baseline_passed": i < 6,
                "candidate_passed": i < 8,
            }
        )

    res = analyze_skill_buckets(samples, per_bucket_max_pass_to_fail={"en_instruction": 0})
    assert res["baseline_total_passed"] == 12
    assert res["candidate_total_passed"] == 12
    assert res["overall_tie_or_gain"] is True
    assert "en_instruction" in res["hidden_regression_buckets"]
    assert res["bucket_breakdown"]["en_instruction"]["pass_to_fail"] == 2
    assert res["bucket_breakdown"]["vi_chat"]["fail_to_pass"] == 2
    assert res["verdict"] == "FAIL"
    assert any("en_instruction" in msg for msg in res["bucket_failures"])


def test_df081_q8_0_ignores_imatrix_while_q4_k_m_applies():
    q8 = evaluate_imatrix_usage("Q8_0", "calib/imatrix.dat")
    assert q8["imatrix_applied"] is False
    assert q8["imatrix_skip_reason"] == "quant_type_ignores_imatrix"
    assert "Q8_0" in q8["warning"]

    q4 = evaluate_imatrix_usage("q4_k_m", "calib/imatrix.dat")
    assert q4["imatrix_applied"] is True
    assert q4["imatrix_skip_reason"] is None
    assert q4["warning"] is None

    no_im = evaluate_imatrix_usage("Q4_K_M", None)
    assert no_im["imatrix_applied"] is False
    assert no_im["imatrix_skip_reason"] == "not_provided"


def test_df081_sensitive_quant_output_flip_detection():
    diff = compare_sensitive_quant_outputs(
        {"inv-1": "100000 VND", "json-1": '{"ok":true}'},
        {"inv-1": "10000 VND", "json-1": '{"ok":true}'},
    )
    assert diff["token_flip_detected"] is True
    assert diff["mismatch_count"] == 1
    assert diff["mismatches"][0]["sample_id"] == "inv-1"


def test_df045_find_best_settings_and_safe_fallback():
    rows = [
        {
            "verification_status": "measured_on_target",
            "machine_profile": "apple_silicon_16gb",
            "context_length": 4096,
            "gpu_layers": 99,
            "kv_cache_dtype_requested": "f16",
            "kv_cache_dtype_effective": "f16",
            "decode_tok_per_s": 55.0,
            "prefill_tok_per_s": 320.0,
            "ttft_ms": 120.0,
            "peak_process_rss_gb": 1.4,
        },
        {
            "verification_status": "measured_on_target",
            "machine_profile": "apple_silicon_16gb",
            "context_length": 8192,
            "gpu_layers": 99,
            "kv_cache_dtype_requested": "q8_0",
            "kv_cache_dtype_effective": "f16",
            "decode_tok_per_s": 38.0,
            "prefill_tok_per_s": 280.0,
            "ttft_ms": 180.0,
            "peak_process_rss_gb": 0.9,
        },
        {
            "verification_status": "measured_on_target",
            "machine_profile": "apple_silicon_16gb",
            "context_length": 16384,
            "oom": True,
            "decode_tok_per_s": 999.0,
        },
    ]

    assert find_best_settings(rows, priority="speed", machine_profile="apple_silicon_16gb")["selected"]["context_length"] == 4096
    mem_best = find_best_settings(rows, priority="memory", machine_profile="apple_silicon_16gb")
    assert mem_best["source_record"]["peak_process_rss_gb"] == 0.9
    assert find_best_settings(rows, priority="context", machine_profile="apple_silicon_16gb")["selected"]["context_length"] == 8192

    fallback = find_best_settings(rows, priority="speed", machine_profile="rtx_2060s_8gb")
    assert fallback["status"] == "fallback_safe_default"
    over_scope = find_best_settings(rows, priority="speed", machine_profile="apple_silicon_16gb", model_params_b=120.0)
    assert over_scope["status"] == "fallback_safe_default"


def test_df080_no_extrapolation_guard_and_70b_cap():
    rec = HardwareCapabilityRecord(
        gguf_sha256="a" * 64,
        runtime_version="llama-server-b13368",
        machine_profile="apple_silicon_16gb",
        context_length=4096,
        concurrent_slots=1,
        kv_cache_dtype_requested="f16",
        kv_cache_dtype_effective="f16",
        disk_gguf_gb=0.1,
        disk_aux_tables_gb=0.02,
        peak_process_rss_gb=0.35,
        prefill_tok_per_s=210.0,
        ttft_ms=140.0,
        decode_tok_per_s=48.0,
        model_params_b=0.135,
        verification_status="measured_on_target",
    )
    exact = lookup_exact_capability(
        [rec],
        gguf_sha256="a" * 64,
        runtime_version="llama-server-b13368",
        machine_profile="apple_silicon_16gb",
        context_length=4096,
        concurrent_slots=1,
        kv_cache_dtype_requested="f16",
    )
    assert exact["matched_exact"] is True
    assert exact["record"]["columns"]["disk_footprint_gb"] == 0.12

    mismatch = lookup_exact_capability(
        [rec],
        gguf_sha256="a" * 64,
        runtime_version="llama-server-b13368",
        machine_profile="apple_silicon_16gb",
        context_length=32768,
        concurrent_slots=1,
        kv_cache_dtype_requested="f16",
    )
    assert mismatch["matched_exact"] is False
    assert mismatch["verification_status"] == "estimated_unverified"
    assert len(merge_capability_records([rec])) == 1

    with pytest.raises(ValueError, match="<=70B"):
        HardwareCapabilityRecord(
            gguf_sha256="b" * 64,
            runtime_version="r1",
            machine_profile="host",
            context_length=4096,
            concurrent_slots=1,
            kv_cache_dtype_requested="f16",
            kv_cache_dtype_effective="f16",
            model_params_b=120.0,
        )


def test_df046_mlx_eval_decoupled_and_rejects_gguf():
    env = probe_mlx_lm_environment()
    assert env["separate_from_gguf"] is True
    assert env["decoupled_from_training"] is True
    with pytest.raises(ValueError, match="GGUF"):
        build_mlx_eval_record(model_id="demo", model_format="gguf")
    ok = build_mlx_eval_record(model_id="demo-mlx", model_format="mlx_safetensors")
    assert ok["verification_status"] == "not_measured"


def test_df048_moe_cache_policies_and_local_ram_disk_measurement():
    # Shifted hot working set [4, 5] misses fixed slots [0, 1] completely, while LRU adapts.
    trace = [4, 5, 4, 5, 4, 5, 4, 5]
    fixed = simulate_expert_cache_policy(trace, expert_size_bytes=1024, fast_tier_slots=2, policy="fixed")
    lru = simulate_expert_cache_policy(trace, expert_size_bytes=1024, fast_tier_slots=2, policy="lru")
    lfu = simulate_expert_cache_policy(trace, expert_size_bytes=1024, fast_tier_slots=2, policy="lfu")
    assert fixed["fast_hits"] == 0
    assert lru["fast_hits"] == 6
    assert lfu["fast_hits"] == 6
    assert lru["bytes_transferred"] < fixed["bytes_transferred"]
    assert lru["timing_source"] == "simulated_tier_model"

    local = measure_local_ram_ssd_read_ms(64 * 1024)
    assert local["timing_source"] == "measured_local_ram_disk"
    assert local["gpu_tier_status"] == "not_measured"
    assert local["ram_read_ms"] >= 0.0
    assert local["local_disk_read_ms"] >= 0.0
