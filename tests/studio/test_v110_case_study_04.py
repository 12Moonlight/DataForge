import runpy
from pathlib import Path

from dataforge_workbench.impact import ImpactGatePolicy, evaluate_impact_gate

CASE = Path(__file__).resolve().parents[2] / "examples/case_studies/04_v110_tool_call_and_aa_gate"


def test_offline_tool_grading_and_clustered_gate():
    run = runpy.run_path(str(CASE / "run_case_study.py"))["run"]
    result = run()
    baseline = result["baseline"]
    assert baseline["completed_count"] == 5
    assert baseline["empty_output_count"] == baseline["incomplete_count"] == 1
    assert baseline["missing_count"] == 0
    assert baseline["passed_count"] == 2
    samples = {s["sample_id"]: s for s in baseline["samples"]}
    assert samples["blank"]["output_status"] == "empty_output"
    assert samples["cut"]["output_status"] == "incomplete"
    assert samples["cut"]["score"] == 0
    assert len(samples["greeting"]["rule_scores"]) == 1
    assert samples["wrong-name"]["rule_scores"][2]["reason"] == "wrong_tool_name"
    assert samples["variant-1"]["rule_scores"][3]["reason"] == "wrong_value"
    assert baseline["tool_call_breakdown"] == {
        "json_valid_rate": 0.6667, "abstain_rate": 0.7143, "name_match_rate": 0.5, "args_match_rate": 0.3333,
    }
    repeat, comparison = result["repeat"], result["comparison"]
    assert repeat["improvement_sample_ids"] == ["wrong-name"]
    assert comparison["n_paired"] == 7 and comparison["n_clusters"] == 6
    assert comparison["improvement_sample_ids"] == ["variant-1", "variant-2"]
    assert comparison["matrix"]["fail_to_pass"] == 2
    assert comparison["n_discordant"] == comparison["mcnemar"]["n01"] == 1
    assert comparison["pass_rate_delta"] == comparison["aa_noise_band"] == abs(repeat["pass_rate_delta"]) == 1 / 6
    assert result["gate"]["verdict"] == "INCONCLUSIVE"
    assert result["gate"]["exit_code"] == 2
    assert result["gate"]["reasons"] == ["WITHIN_AA_NOISE_BAND"]
    policy = ImpactGatePolicy(**{**result["gate"]["policy"], "aa_noise_band": 0.01})
    outside = evaluate_impact_gate(comparison, policy=policy)
    assert "WITHIN_AA_NOISE_BAND" not in outside["reasons"]
    assert outside["verdict"] == "FAIL"
