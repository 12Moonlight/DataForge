"""Tests for Wave 3 platform, SDK, notebook sync, and advanced <=70B recipes (DF-066..073)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from dataforge_workbench.labs.forge_hub import (
    RevocationRegistry,
    create_share_package,
    revoke_package,
    verify_package_access,
)
from dataforge_workbench.labs.notebook_sync import (
    export_workspace_to_notebook,
    import_notebook_to_workspace,
)
from dataforge_workbench.sdk import (
    SUPPORTED_API_VERSION,
    DataForgeSDK,
    check_compatibility,
)
from dataforge_workbench.studio.recipes_advanced import (
    build_adapter_comparison_spec,
    compare_preference_methods,
    evaluate_cpt_run,
    evaluate_grpo_verifiable_rewards,
    mask_responses_only,
    save_and_reload_recipe,
    validate_preference_dataset,
)


def test_df066_forge_hub_selective_redaction_license_and_revocation() -> None:
    bundle = {
        "model_card": "Public summary without secret",
        "metrics": {"json_valid": 0.95, "note": "Bearer fake-token-value-123456"},
        "api_token": "should-be-dropped",
        "internal_only": "omit-me",
    }
    with pytest.raises(PermissionError, match="Restricted license"):
        create_share_package(
            bundle,
            include_fields=["model_card"],
            license_id="AGPL-3.0",
            source_provenance={"origin": "workspace"},
        )

    pkg = create_share_package(
        bundle,
        include_fields=["model_card", "metrics", "api_token"],
        license_id="Apache-2.0",
        source_provenance={"origin": "local-eval", "email": "hidden@example.com"},
    )
    assert "internal_only" not in pkg.payload
    assert "api_token" not in pkg.payload
    assert "email" not in pkg.source_provenance
    assert "fake-token-value-123456" not in json.dumps(pkg.payload)

    registry = RevocationRegistry()
    assert verify_package_access(pkg, registry)["allowed"] is True
    revoke_package(pkg.package_id, registry, reason="superseded")
    blocked = verify_package_access(pkg, registry)
    assert blocked["allowed"] is False
    assert blocked["reason"] == "superseded"


def test_df067_sdk_compatibility_and_quickstart_subprocess() -> None:
    assert check_compatibility(SUPPORTED_API_VERSION)["compatible"] is True
    assert check_compatibility("1.0.0")["compatible"] is True
    assert check_compatibility("2.0.0")["compatible"] is False
    assert check_compatibility("1.9.0")["compatible"] is False

    sdk = DataForgeSDK()
    assert sdk.api_version() == "1.4.0"

    repo_root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": str(repo_root / "src")}
    proc = subprocess.run(
        [sys.executable, str(repo_root / "examples" / "sdk_quickstart.py")],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    summary = json.loads(proc.stdout.strip())
    assert summary["compatible"] is True
    assert summary["recipe_methods"] == ["lora", "dora", "rslora"]
    assert summary["provenance_depth"] == 1


def test_df068_notebook_sync_strips_secrets_both_ways(tmp_path: Path) -> None:
    nb_path = tmp_path / "sync_snapshot.ipynb"
    ws_state = {
        "config": {"model": "qwen3-4b", "api_key": "SUPER-SECRET-KEY", "lora_r": 16},
        "logs": ["step 1 ok", "Authorization: Bearer abcdefghijklmnop"],
        "results": {"json_valid": 0.94, "refresh_token": "tok-xyz"},
    }
    export_workspace_to_notebook(ws_state, nb_path)
    raw_nb_text = nb_path.read_text(encoding="utf-8")
    assert "SUPER-SECRET-KEY" not in raw_nb_text
    assert "tok-xyz" not in raw_nb_text
    assert "abcdefghijklmnop" not in raw_nb_text

    # Inject a credential into the notebook metadata to verify import-side scrubbing too.
    nb_json = json.loads(raw_nb_text)
    nb_json["metadata"]["dataforge_state"]["config"]["client_secret"] = "IMPORTED-SECRET"
    nb_path.write_text(json.dumps(nb_json), encoding="utf-8")

    imported = import_notebook_to_workspace(nb_path)
    assert imported["secrets_stripped"] is True
    assert "client_secret" not in imported["config"]
    assert imported["config"]["model"] == "qwen3-4b"
    assert "IMPORTED-SECRET" not in json.dumps(imported)


def test_df069_dora_rslora_lora_comparison_and_roundtrip(tmp_path: Path) -> None:
    spec = build_adapter_comparison_spec(
        base_model="Qwen/Qwen3-4B-Instruct-2507",
        params_b=4.0,
        dataset_sha256="f" * 64,
        rank=16,
        alpha=32,
        steps=100,
    )
    assert [r["method"] for r in spec["recipes"]] == ["lora", "dora", "rslora"]
    assert spec["recipes"][1]["use_dora"] is True
    assert spec["recipes"][2]["use_rslora"] is True
    reloaded = save_and_reload_recipe(spec, tmp_path / "adapter_spec.json")
    assert reloaded == spec

    with pytest.raises(ValueError, match="70.0B"):
        build_adapter_comparison_spec(
            base_model="huge-model",
            params_b=120.0,
            dataset_sha256="f" * 64,
        )


def test_df070_mask_responses_only_multiturn() -> None:
    turns = [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Ping"},
        {"role": "assistant", "content": "Pong"},
        {"role": "user", "content": "Next?"},
        {"role": "assistant", "content": "Ready now"},
    ]
    masked = mask_responses_only(turns)
    for role, label in zip(masked["roles"], masked["labels"], strict=True):
        if role == "assistant":
            assert label != -100
        else:
            assert label == -100
    assert masked["assistant_token_count"] == 3
    assert masked["masked_token_count"] == 4


def test_df071_grpo_verifiable_rewards_and_budget() -> None:
    samples = [
        {"checker": "json_keys", "output": '{"a": 1, "b": 2}', "expected": ["a", "b"]},
        {"checker": "numeric", "output": "42.0", "expected": 42.0},
        {"checker": "exact", "output": "bad", "expected": "good"},
    ]
    res = evaluate_grpo_verifiable_rewards(
        samples,
        resource_budget={
            "params_b": 4.0,
            "max_steps": 50,
            "max_memory_gb": 16.0,
            "observed_steps": 40,
            "observed_memory_gb": 10.5,
        },
        baseline_pass_rate=0.5,
    )
    assert res["passed_count"] == 2
    assert res["within_resource_budget"] is True
    assert res["delta_vs_baseline"] > 0


def test_df072_preference_schemas_and_matched_comparison() -> None:
    assert validate_preference_dataset(
        "dpo",
        [{"prompt": "p", "chosen": "good", "rejected": "bad"}],
    )["valid"] is True
    assert validate_preference_dataset(
        "simpo",
        [{"prompt": "p", "chosen": "good", "rejected": "bad"}],
    )["valid"] is True
    assert validate_preference_dataset(
        "kto",
        [{"prompt": "p", "completion": "ans", "label": True}],
    )["valid"] is True

    with pytest.raises(TypeError, match="bool"):
        validate_preference_dataset(
            "kto",
            [{"prompt": "p", "completion": "ans", "label": "yes"}],
        )

    budget = {"params_b": 4.0, "max_steps": 100, "dataset_rows": 500}
    comp = compare_preference_methods(
        {"max_steps": 100, "dataset_rows": 500, "score": 0.78, "peak_memory_gb": 11.0},
        {"max_steps": 100, "dataset_rows": 500, "score": 0.80, "peak_memory_gb": 9.8},
        {"max_steps": 100, "dataset_rows": 500, "score": 0.81, "peak_memory_gb": 9.5},
        budget=budget,
    )
    assert comp["comparison"]["simpo"]["delta_vs_dpo"] == 0.03

    with pytest.raises(ValueError, match="max_steps"):
        compare_preference_methods(
            {"max_steps": 100, "dataset_rows": 500, "score": 0.78},
            {"max_steps": 200, "dataset_rows": 500, "score": 0.80},
            {"max_steps": 100, "dataset_rows": 500, "score": 0.81},
            budget=budget,
        )


def test_df073_cpt_license_gate_and_forgetting_delta() -> None:
    with pytest.raises(PermissionError, match="license_verified"):
        evaluate_cpt_run(
            {"corpus_id": "c1", "license": "apache-2.0", "license_verified": False},
            target_domain_before=0.5,
            target_domain_after=0.6,
            general_before=0.8,
            general_after=0.79,
            params_b=4.0,
        )
    with pytest.raises(PermissionError, match="not permitted"):
        evaluate_cpt_run(
            {"corpus_id": "c2", "license": "GPL-3.0", "license_verified": True},
            target_domain_before=0.5,
            target_domain_after=0.6,
            general_before=0.8,
            general_after=0.79,
            params_b=4.0,
        )

    res = evaluate_cpt_run(
        {"corpus_id": "c3", "license": "cc-by-4.0", "license_verified": True},
        target_domain_before=0.50,
        target_domain_after=0.68,
        general_before=0.82,
        general_after=0.77,
        params_b=4.0,
        forgetting_threshold=0.03,
    )
    assert res["target_gain"] == 0.18
    assert res["forgetting_delta"] == -0.05
    assert res["forgetting_alert"] is True
