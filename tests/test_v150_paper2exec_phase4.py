"""Phase 4 tests: 20-paper pilot corpus, M2N2 macro/micro flip, streaming >500 eval, merge search & GPU gate."""

from __future__ import annotations

import pytest

from dataforge_workbench.research_map import (
    MetricContract,
    SeedManifest,
    StatisticalAnalysisPlan,
    build_studio_handoff_spec,
    check_merge_numerical_parity,
    evaluate_benchmark_aggregation,
    evaluate_statistical_claim,
    holm_bonferroni_adjust,
    list_negative_results,
    run_bounded_merge_search,
    run_chunked_eval_batches,
    run_pre_gpu_smoke_checks,
    validate_merge_method_provenance,
    validate_research_map_v2,
    verify_eval_readiness,
)
from tests.fixtures.paper2exec_pilot_20 import build_pilot_20_corpus


def test_pilot_20_corpus_covers_five_archetypes_and_passes_smoke_checks() -> None:
    corpus = build_pilot_20_corpus()
    assert len(corpus) == 20
    counts: dict[str, int] = {}
    for item in corpus:
        counts[item["archetype"]] = counts.get(item["archetype"], 0) + 1
        validate_research_map_v2(item["map_v2"])
        smoke = run_pre_gpu_smoke_checks(item["smoke_spec"])
        assert smoke["all_passed"] is True, item["id"]
    assert counts == {
        "sft_lora": 4,
        "rl_reasoning": 4,
        "vlm": 4,
        "audio_diffusion": 4,
        "merge_tool_use": 4,
    }


def test_m2n2_table1_macro_micro_sign_reversal_detected() -> None:
    result = evaluate_benchmark_aggregation(
        rows_by_benchmark={
            "gsm8k": {"no_attraction": 40.34, "m2n2": 40.16},
            "webshop": {"no_attraction": 85.75, "m2n2": 86.81},
        },
        benchmark_sample_counts={"gsm8k": 1319, "webshop": 100},
        metric_contract=MetricContract(
            metric_name="table1_avg",
            aggregation_mode="macro_benchmark",
            denominator="benchmark_mean",
            unit="percent",
        ),
        baseline_method="no_attraction",
        candidate_method="m2n2",
    )
    assert result["sign_reversal_detected"] is True
    assert result["comparison"]["macro_delta"] == pytest.approx(0.44, abs=0.02)
    assert result["comparison"]["micro_delta"] == pytest.approx(-0.0926, abs=0.01)


def test_chunked_streaming_eval_1419_samples_and_readiness_guards() -> None:
    samples = [{"sample_id": f"s-{i}", "score": 1.0 if i % 2 == 0 else 0.0, "passed": i % 2 == 0} for i in range(1419)]
    out = run_chunked_eval_batches(samples, lambda batch: batch, batch_size=500)
    assert out["total_available_samples"] == 1419
    assert out["sample_count"] == 1419
    assert out["batches_executed"] == 3
    assert out["partial_sample_capped"] is False
    assert len(out["suite_digest"]) == 64

    bad = verify_eval_readiness(
        None,
        None,
        [{"sample_id": "x"}],
        train_sample_digests=[],
        dev_sample_ids=[],
        base_tokenizer_ids=[1, 2],
        candidate_tokenizer_ids=[1, 3],
        metric_contract={"aggregation_mode": "invalid"},
    )
    assert bad["ready"] is False
    assert bad["contamination_status"] == "CONTAMINATION_UNKNOWN"
    assert bad["tokenizer_parity_ok"] is False


def test_one_seed_rejected_holm_bonferroni_merge_guard_and_handoff_gate(tmp_path) -> None:
    plan = StatisticalAnalysisPlan(primary_metric="acc", weighting_mode="macro_benchmark", min_seeds=2)
    one_seed = evaluate_statistical_claim(
        seed_manifest=SeedManifest(seeds=[1], completed_seeds=[1]),
        p_values=[0.001],
        plan=plan,
    )
    assert one_seed["statistically_verified"] is False
    assert one_seed["reason_code"] == "insufficient_seeds"

    adj = holm_bonferroni_adjust([0.01, 0.04, 0.03])
    assert adj == pytest.approx([0.03, 0.06, 0.06])

    with pytest.raises(ValueError, match="SLERP"):
        validate_merge_method_provenance("slerp", {"density": 0.5, "sign_consensus": True})
    with pytest.raises(ValueError, match="SLERP"):
        validate_merge_method_provenance("slerp", {"drop_rate": 0.9})

    assert check_merge_numerical_parity([1.0, 2.0], [1.0, 2.0])["parity_ok"] is True
    assert check_merge_numerical_parity([1.0, 2.0], [1.0, float("nan")])["parity_ok"] is False

    search = run_bounded_merge_search(
        [{"t": 0.3}, {"t": 0.7}],
        lambda c: {"score": 1.0 - abs(c["t"] - 0.5), "peak_memory_mb": 128.0},
        merge_method="slerp",
        max_trials=4,
        param_ranges={"t": (0.0, 1.0)},
        workspace_root=str(tmp_path),
        project_id="proj-merge",
    )
    assert search["trials_run"] == 4
    assert len(list_negative_results(tmp_path, "proj-merge")) == search["dominated_logged"]

    project = {"id": "proj-h", "revision": 2, "branches": {"main": {"name": "Main", "parameters": {}}}}
    with pytest.raises(ValueError, match="smoke checks"):
        build_studio_handoff_spec(project, "main", target="colab", smoke_check_report={"all_passed": False})
    spec = build_studio_handoff_spec(
        project, "main", target="kaggle", smoke_check_report={"all_passed": True, "elapsed_ms": 12.0}, merge_method="slerp", merge_recipe={"t": 0.5}
    )
    assert spec["target"] == "kaggle"
    assert spec["contains_secrets"] is False
