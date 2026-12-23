"""Phase 3 tests: compiler atomic approval bundle, OS sandbox, differential & gradient oracles, smoke-checks."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from dataforge_workbench.research_map import (
    SandboxedResearchRunner,
    VerificationPlan,
    VerificationReceipt,
    build_env_fingerprint,
    check_finite_difference_gradient,
    compute_approval_bundle_digest,
    digest_payload,
    record_human_approval,
    required_checks_passed,
    run_differential_check,
    run_pre_gpu_smoke_checks,
    sign_and_persist_verification_receipt,
    submit_compile_analysis,
    submit_compile_codegen,
    submit_compile_plan,
    verify_approval_active,
    verify_persisted_receipt,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _valid_script() -> str:
    return (
        "import json\n"
        "def compute_probs(xs):\n"
        "    total = sum(xs)\n"
        "    return [x / total for x in xs]\n"
        "print(json.dumps({'checks': {'golden': 'passed', 'differential': 'passed'}, 'probs': compute_probs([1.0, 3.0])}))\n"
    )


def _contract_and_plan() -> tuple[dict, dict]:
    contract = {"claim_id": "c1", "metric": "probs"}
    plan = VerificationPlan(
        profile="algo.deterministic",
        required_checks=("golden", "differential"),
        oracle_ids=("m2n2.shared_credit_binary.v1",),
    ).to_dict()
    return contract, plan


def test_atomic_approval_bundle_blocks_mcp_and_invalidates_on_edit(tmp_path: Path) -> None:
    contract, plan = _contract_and_plan()
    submit_compile_plan(
        tmp_path,
        "proj1",
        {
            "artifact_id": "art-1",
            "claim_ids": ["c1"],
            "contract_payload": contract,
            "verification_plan_payload": plan,
        },
    )
    submit_compile_analysis(tmp_path, "proj1", "art-1", {"notes": "verified eq4"})
    art = submit_compile_codegen(
        tmp_path,
        "proj1",
        "art-1",
        {
            "script_text": _valid_script(),
            "test_text": "assert True\n",
            "symbol_bindings": [{"symbol": "p", "function_name": "compute_probs"}],
        },
    )
    assert art["state"] == "awaiting_approval"
    assert len(art["symbol_bindings"][0]["function_ast_hash"]) == 64

    with pytest.raises(PermissionError):
        record_human_approval(tmp_path, "proj1", "art-1", art["bundle_sha256"], "researcher", via_mcp=True)
    with pytest.raises(PermissionError):
        record_human_approval(tmp_path, "proj1", "art-1", art["bundle_sha256"], "mcp:claude")
    with pytest.raises(PermissionError):
        record_human_approval(tmp_path, "proj1", "art-1", art["bundle_sha256"], "agent")

    approved = record_human_approval(tmp_path, "proj1", "art-1", art["bundle_sha256"], "human-reviewer")
    assert approved["state"] == "approved"
    assert verify_approval_active(tmp_path, approved) == (True, "ok")

    tampered = dict(approved, test_text="assert False\n")
    assert verify_approval_active(tmp_path, tampered) == (False, "stale_bundle_digest")

    edited = submit_compile_codegen(
        tmp_path,
        "proj1",
        "art-1",
        {"script_text": _valid_script() + "# edit\n", "test_text": "assert True\n"},
    )
    assert edited["state"] == "stale_or_failed"
    assert edited["reason_code"] == "stale_bundle_digest"
    assert verify_approval_active(tmp_path, edited)[0] is False


def test_real_sandbox_execution_enforces_approval_and_signs_receipt(tmp_path: Path) -> None:
    contract, plan = _contract_and_plan()
    submit_compile_plan(
        tmp_path,
        "proj-sbx",
        {
            "artifact_id": "art-sbx",
            "probabilities": [0.25, 0.75],
            "claim_ids": ["c1"],
            "contract_payload": contract,
            "verification_plan_payload": plan,
        },
    )
    art = submit_compile_codegen(
        tmp_path,
        "proj-sbx",
        "art-sbx",
        {"script_text": _valid_script(), "test_text": "assert True\n"},
    )
    runner = SandboxedResearchRunner(tmp_path)
    with pytest.raises(PermissionError, match="unapproved_bundle"):
        runner.execute_verified_artifact("proj-sbx", "art-sbx")

    record_human_approval(tmp_path, "proj-sbx", "art-sbx", art["bundle_sha256"], "human-reviewer")
    res = runner.execute_verified_artifact("proj-sbx", "art-sbx")
    assert res["verified"] is True
    assert res["sandbox_audit"]["network_allowed"] is False
    assert len(res["stdout_sha256"]) == 64
    audit = res["math_verification"]
    assert audit == res["receipt"]["math_verification"]
    assert audit["tier"] == "exact_oracle_stdlib"
    assert audit["exact_oracle_checks"] == [{"kind": "check_simplex_sum", "status": "passed"}]
    assert verify_persisted_receipt(tmp_path, res["receipt"]) is True

    forged = dict(res["receipt"], verdict="tampered")
    assert verify_persisted_receipt(tmp_path, forged) is False


def test_required_checks_fail_closed_and_oracles_catch_sign_flips(tmp_path: Path) -> None:
    assert required_checks_passed((), {"a": "passed"}) is False
    for bad in ("skipped", "unknown", "unavailable", "timed_out", "not_requested", "not_applicable_without_justification"):
        assert required_checks_passed(("golden",), {"golden": bad}) is False
    assert required_checks_passed(("golden",), {"golden": "passed"}) is True

    loss = lambda p: p[0] ** 2 + 3.0 * p[1]
    assert check_finite_difference_gradient(loss, [2.0, -1.0], [4.0, 3.0])["passed"] is True
    assert check_finite_difference_gradient(loss, [2.0, -1.0], [-4.0, 3.0])["passed"] is False

    # Same sum=1.0, different per-candidate contributions -> caught!
    diff = run_differential_check(
        lambda v: {"B": 0.2, "C": 0.6, "D": 0.2},
        lambda v: {"B": 1 / 6, "C": 2 / 3, "D": 1 / 6},
        [1],
    )
    assert diff["passed"] is False
    assert diff["mismatches"]

    env_fp = build_env_fingerprint()
    receipt = VerificationReceipt(
        id="vr-manual",
        claim_ids=("c1",),
        contract_sha256=digest_payload({"a": 1}),
        evidence_manifest_sha256=digest_payload([]),
        implementation_sha256=digest_payload("x"),
        verification_plan_sha256=digest_payload({}),
        oracle_manifest_sha256=digest_payload([]),
        runtime_sha256=env_fp["runtime_sha256"],
        stdout_sha256=digest_payload(""),
        checks=[{"kind": "golden", "status": "passed"}],
        verdict="tested_against_spec",
    )
    signed, _ = sign_and_persist_verification_receipt(tmp_path, "p", receipt)
    assert verify_persisted_receipt(tmp_path, signed) is True
    assert compute_approval_bundle_digest("a", "b", {}, {}) != compute_approval_bundle_digest("a", "c", {}, {})


def test_four_smoke_checks_and_cli_round_trip(tmp_path: Path) -> None:
    env_fp = build_env_fingerprint("seed_controlled_cpu")
    for archetype in ("sft_lora", "rl_reasoning", "vlm", "merge_tool_use"):
        ok = run_pre_gpu_smoke_checks(
            {
                "samples": [{"id": archetype, "input_ids": [1, 2, 3], "loss_mask": [0, 1, 1]}],
                "golden_vectors": [{"id": archetype, "input_ids": [1, 2, 3], "loss_mask": [0, 1, 1]}],
                "loss_val": 0.5,
                "grads": [0.2, -0.1],
                "metric_contract": {"aggregation_mode": "macro_benchmark", "denominator": "items"},
                "scores_by_benchmark": {"b1": {"score": 70.0, "count": 10}},
                "env_fingerprint": env_fp,
                "seed_manifest": {"seeds": [1, 2]},
            }
        )
        assert ok["all_passed"] is True
    bad = run_pre_gpu_smoke_checks({"loss_val": float("nan"), "grads": [0.0]})
    assert bad["all_passed"] is False

    contract, plan = _contract_and_plan()
    def cli(*args: str) -> dict:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from dataforge_workbench.cli.main import main; raise SystemExit(main(sys.argv[1:]))",
                "research-map",
                *args,
                "--workspace",
                str(tmp_path),
                "--json",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return json.loads(proc.stdout)

    cli("compile-plan", "pcli", "--payload", json.dumps({"artifact_id": "a1", "claim_ids": ["c1"], "contract_payload": contract, "verification_plan_payload": plan}))
    cli("compile-analysis", "pcli", "--artifact-id", "a1", "--payload", json.dumps({"ok": True}))
    cg = cli("compile-codegen", "pcli", "--artifact-id", "a1", "--payload", json.dumps({"script_text": _valid_script(), "test_text": "assert True"}))
    cli("approve-bundle", "pcli", "--artifact-id", "a1", "--bundle-sha256", cg["bundle_sha256"], "--actor", "lead-reviewer")
    vr = cli("verify-run", "pcli", "--artifact-id", "a1")
    assert vr["verified"] is True
    assert vr["math_verification"]["status"] == "checked_no_formal_obligations"


def test_desktop_main_exec_sandbox_script(tmp_path: Path, monkeypatch, capsys) -> None:
    from dataforge_workbench.desktop import __main__ as desktop_main

    script = tmp_path / "sandbox_check.py"
    script.write_text(
        "import json\nprint(json.dumps({'checks': {'unit': 'passed'}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["dataforge-sidecar", "--exec-sandbox-script", str(script)])
    assert desktop_main.main() == 0
    out = capsys.readouterr().out
    assert json.loads(out) == {"checks": {"unit": "passed"}}


def test_sandbox_runner_frozen_sidecar_detection(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert SandboxedResearchRunner(tmp_path).is_frozen_sidecar is True
    assert SandboxedResearchRunner(tmp_path, python_executable=sys.executable).is_frozen_sidecar is False
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert SandboxedResearchRunner(tmp_path).is_frozen_sidecar is False
