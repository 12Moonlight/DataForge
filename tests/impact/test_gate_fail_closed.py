"""Unit regression tests for fail-closed ImpactGatePolicy.require_exact_release_artifact."""

from __future__ import annotations

import json

from dataforge_workbench.impact import ImpactGatePolicy, ImpactService, evaluate_impact_gate


def _comparable_metrics(**overrides):
    return {
        "status": "COMPARABLE",
        "n_paired": 24,
        "regression_rate": 0.0,
        "matrix": {"pass_to_pass": 17, "fail_to_pass": 6, "pass_to_fail": 0, "fail_to_fail": 1},
        "candidate_pass_rate": 23 / 24,
        "pass_rate_delta": 0.25,
        "mcnemar": {"p_value": 0.03125},
        "bootstrap_pass_rate": {"ci_low": 0.10, "ci_high": 0.42},
        **overrides,
    }


def test_evaluate_impact_gate_never_passes_without_release_artifact_when_required():
    result = evaluate_impact_gate(_comparable_metrics())
    assert result["verdict"] != "PASS"
    assert result["verdict"] == "INCONCLUSIVE"
    assert result["exit_code"] == 2
    assert "MISSING_RELEASE_ARTIFACT" in result["reasons"]
    assert result["release_artifact_verified"] is False

    empty_release = evaluate_impact_gate(_comparable_metrics(), release_artifact={})
    assert empty_release["verdict"] == "INCONCLUSIVE"
    assert "MISSING_RELEASE_ARTIFACT" in empty_release["reasons"]
    assert empty_release["release_artifact_verified"] is False

    relaxed = evaluate_impact_gate(
        _comparable_metrics(),
        policy=ImpactGatePolicy(require_exact_release_artifact=False),
    )
    assert relaxed["verdict"] == "PASS"
    assert relaxed["exit_code"] == 0


def test_service_run_gate_never_passes_without_verified_release_artifact(tmp_path):
    base = tmp_path / "base.gguf"
    cand = tmp_path / "cand.gguf"
    base.write_bytes(b"GGUFbase-v1")
    cand.write_bytes(b"GGUFcand-v1")
    eval_file = tmp_path / "held_out.jsonl"
    eval_file.write_text(
        "".join(json.dumps({"id": i, "passed": True, "sample_digest": f"s-{i}"}) + "\n" for i in range(24)),
        encoding="utf-8",
    )

    with ImpactService(tmp_path / "ws") as svc:
        base_id = svc.import_artifact(base)["artifact"]["artifact_id"]
        cand_id = svc.import_artifact(cand)["artifact"]["artifact_id"]
        e_base = svc.ingest_eval(base_id, eval_file, split="held_out", train_sample_digests=["train"])["eval_run"]["eval_id"]
        e_cand = svc.ingest_eval(cand_id, eval_file, split="held_out", train_sample_digests=["train"])["eval_run"]["eval_id"]
        cid = svc.compare_evals(e_base, e_cand)["comparison_id"]

        gate_missing = svc.run_gate(cid, policy=ImpactGatePolicy(allow_report_only=True))
        assert gate_missing["verdict"] != "PASS"
        assert gate_missing["verdict"] == "INCONCLUSIVE"
        assert "MISSING_RELEASE_ARTIFACT" in gate_missing["reasons"]
        assert gate_missing["release_artifact_verified"] is False

        gate_bound = svc.run_gate(
            cid,
            release_artifact_id=cand_id,
            policy=ImpactGatePolicy(allow_report_only=True),
        )
        assert gate_bound["verdict"] == "PASS"
        assert gate_bound["release_artifact_verified"] is True

        gate_relaxed = svc.run_gate(
            cid,
            policy=ImpactGatePolicy(allow_report_only=True, require_exact_release_artifact=False),
        )
        assert gate_relaxed["verdict"] == "PASS"
