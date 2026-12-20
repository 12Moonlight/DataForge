"""Pre-GA contract freeze, stability docs, and report path redaction checks."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from dataforge_workbench.impact import (
    ImpactGatePolicy,
    ImpactService,
    export_impact_report,
)
from dataforge_workbench.plugins import PluginError, PluginRegistry, load_manifest

ROOT = Path(__file__).resolve().parents[1]


def test_canonical_contracts_freeze_five_manifests():
    proc = subprocess.run(
        [sys.executable, "scripts/generate_contracts.py", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "All 5 canonical contracts match codebase." in proc.stdout


def test_cli_contract_freezes_core_commands_and_impact_surface():
    doc = json.loads((ROOT / "contracts" / "cli" / "commands.json").read_text(encoding="utf-8"))
    assert doc["schema_version"] == "dataforge.contracts.cli_commands.v1"
    assert set(doc["entry_points"]) == {"dataforge", "dataforge-workbench", "dforge"}
    assert doc["desktop_native_commands"] == ["mcp"]

    by_name = {entry["name"]: entry for entry in doc["commands"]}
    assert {"init", "run", "hf", "impact", "studio", "live"} <= set(by_name)
    assert by_name["hf"]["subcommands"]
    impact_subs = {sub["name"]: sub for sub in by_name["impact"]["subcommands"]}
    assert {"import", "xray", "eval-ingest", "compare", "gate", "report", "sweep"} <= set(impact_subs)
    assert "--json" in impact_subs["gate"]["options"]
    assert "--workspace" in impact_subs["gate"]["options"]


def test_schemas_contract_freezes_protocols_manifests_and_enums():
    doc = json.loads((ROOT / "contracts" / "schemas" / "manifests.json").read_text(encoding="utf-8"))
    assert doc["schema_version"] == "dataforge.contracts.schemas.v1"
    assert doc["protocols"] == {
        "desktop_sidecar": "dataforge.desktop.v1",
        "live_ipc": "dataforge.live.v1",
        "plugin": "dataforge.plugin.v1",
        "runner": "dataforge.runner.v1",
        "tools_api": "dataforge.tools.v1",
    }
    assert doc["schemas"] == {
        "capability_registry": "dataforge.capability_registry.v1",
        "multimodal_bundle": "dataforge.multimodal.bundle.v1",
        "surgery_policy": "dataforge.surgery_policy.v1",
        "training_preset": "dataforge.training_preset.v1",
        "impact_artifact": "dataforge.impact.artifact.v1",
        "impact_eval_run": "dataforge.impact.eval_run.v1",
        "impact_comparison": "dataforge.impact.comparison.v1",
        "impact_report": "dataforge.impact.report.v1",
        "impact_gate": "dataforge.impact.gate.v1",
        "impact_lora_sweep": "dataforge.impact.lora_sweep.v1",
    }
    enums = doc["enums"]
    assert len(enums["eval_rubric_rule_kinds"]) == 17
    assert {
        "tool_call_json_valid", "tool_call_abstain_correct", "tool_call_name_match", "tool_call_args_match",
    } <= set(enums["eval_rubric_rule_kinds"])
    assert "json_keys_present" in enums["eval_rubric_rule_kinds"]
    assert enums["gate_exit_codes"] == {"FAIL": 1, "INCONCLUSIVE": 2, "PASS": 0}
    assert {"text_llm", "vlm", "whisper_asr"} <= set(enums["model_families"])
    assert {
        "embedding",
        "image_diffusion",
        "text_llm",
        "tts",
        "video_diffusion",
        "video_vlm",
        "vlm",
        "whisper_asr",
    } == set(enums["model_families"])
    assert {
        "audio_stt",
        "audio_tts",
        "embedding",
        "image_diffusion",
        "text",
        "video_diffusion",
        "video_qa",
        "vlm",
    } == set(enums["bundle_modalities"])


def _write_eval_jsonl(path: Path, count: int = 24) -> Path:
    rows = [json.dumps({"id": i, "passed": True, "sample_digest": f"sample-{i}"}) for i in range(count)]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def test_impact_report_strips_local_and_windows_source_paths(tmp_path):
    base_dir = tmp_path / "private_stage" / "base_model.gguf"
    cand_dir = tmp_path / "private_stage" / "candidate_adapter.gguf"
    base_dir.parent.mkdir(parents=True, exist_ok=True)
    base_dir.write_bytes(b"GGUFbaseline-v1")
    cand_dir.write_bytes(b"GGUFcandidate-v1")
    eval_file = _write_eval_jsonl(tmp_path / "held_out.jsonl")

    with ImpactService(tmp_path / "ws") as svc:
        base_art = svc.import_artifact(base_dir)["artifact"]
        cand_art = svc.import_artifact(cand_dir)["artifact"]
        before_eval = svc.ingest_eval(base_art["artifact_id"], eval_file, split="held_out", train_sample_digests=["train-0"])["eval_run"]
        after_eval = svc.ingest_eval(cand_art["artifact_id"], eval_file, split="held_out", train_sample_digests=["train-0"])["eval_run"]
        comparison = svc.compare_evals(before_eval["eval_id"], after_eval["eval_id"])
        exported = svc.export_report(
            comparison["comparison_id"],
            release_artifact_id=cand_art["artifact_id"],
            policy=ImpactGatePolicy(allow_report_only=True),
        )

    json_text = Path(exported["json_path"]).read_text(encoding="utf-8")
    html_text = Path(exported["html_path"]).read_text(encoding="utf-8")
    report = json.loads(json_text)
    assert report["baseline_artifact"]["content_digest"] == base_art["content_digest"]
    assert report["candidate_artifact"]["content_digest"] == cand_art["content_digest"]
    assert report["baseline_artifact"]["source_name"] == "base_model.gguf"
    assert report["candidate_artifact"]["source_name"] == "candidate_adapter.gguf"
    assert "source_path" not in report["baseline_artifact"]
    assert "source_path" not in report["candidate_artifact"]
    for text in (json_text, html_text):
        for leaked in (str(tmp_path), tmp_path.as_posix(), "private_stage"):
            assert leaked not in text

    direct = export_impact_report(
        comparison,
        baseline_artifact={
            "artifact_kind": "hf_checkpoint",
            "content_digest": "digest-base",
            "source_path": r"D:\secret\model\base",
        },
        candidate_artifact={
            "artifact_kind": "peft_lora_adapter",
            "content_digest": "digest-cand",
            "source_path": r"D:\secret\model\adapter",
            "base_model_name_or_path": r"D:\secret\model\base",
        },
        output_dir=tmp_path / "direct_reports",
        stem="windows-path-check",
    )
    direct_json = Path(direct["json_path"]).read_text(encoding="utf-8")
    direct_html = Path(direct["html_path"]).read_text(encoding="utf-8")
    direct_report = json.loads(direct_json)
    assert direct_report["baseline_artifact"]["artifact_kind"] == "hf_checkpoint"
    assert direct_report["baseline_artifact"]["source_name"] == "base"
    assert direct_report["candidate_artifact"]["source_name"] == "adapter"
    assert direct_report["candidate_artifact"]["base_model_name_or_path"] == "base"
    assert "source_path" not in direct_report["candidate_artifact"]
    for text in (direct_json, direct_html):
        assert r"D:\secret" not in text
        assert "D:\\\\secret" not in text
        assert "D:/secret" not in text


def test_stability_docs_and_site_link_contracts_with_strict_csp():
    stability = (ROOT / "docs" / "STABILITY.md").read_text(encoding="utf-8")
    for rel_contract in (
        "contracts/live/methods.json",
        "contracts/mcp/tools.json",
        "contracts/errors/codes.json",
        "contracts/cli/commands.json",
        "contracts/schemas/manifests.json",
    ):
        assert rel_contract in stability

    site_html = (ROOT / "docs" / "site" / "index.html").read_text(encoding="utf-8")
    assert "STABILITY.md" in site_html
    assert "default-src 'none'" in site_html


def test_builtin_plugins_support_v100_and_reject_incompatible_range(tmp_path):
    builtin_dir = ROOT / "src" / "dataforge_workbench" / "plugins" / "builtin"
    manifests = sorted(builtin_dir.glob("*/dataforge-plugin.toml"))
    assert len(manifests) == 5
    for manifest_path in manifests:
        manifest = load_manifest(manifest_path, dataforge_version="1.0.0")
        assert manifest.plugin_id

    registry = PluginRegistry(storage_root=tmp_path / "plugins", dataforge_version="1.0.0")
    assert registry._errors == {}
    discovered_ids = {info.manifest.plugin_id for info in registry.list()}
    assert {
        "dataforge-plugin-asr",
        "dataforge-plugin-direct-url",
        "dataforge-plugin-documents",
        "dataforge-plugin-media",
        "dataforge-plugin-web-content",
    } <= discovered_ids

    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "dataforge-plugin.toml").write_text(
        '[plugin]\n'
        'id = "legacy-pre-v1"\n'
        'name = "Legacy"\n'
        'version = "0.5.0"\n'
        'plugin_api = 1\n'
        'description = "Legacy plugin"\n'
        'author = "Test"\n'
        'license = "MIT"\n'
        'entrypoint = "legacy:handle"\n'
        'capabilities = ["transform"]\n'
        'permissions = []\n'
        'platforms = ["macos-arm64"]\n'
        'dataforge_compatibility = ">=0.1.0,<1.0.0"\n'
        'source = "community"\n'
        'revision = "0.5.0"\n'
        'dependencies = []\n'
        'health_check = "health"\n',
        encoding="utf-8",
    )
    with pytest.raises(PluginError) as exc_info:
        load_manifest(legacy / "dataforge-plugin.toml", dataforge_version="1.0.0")
    assert exc_info.value.code == "DF900"


def test_impact_report_recursively_strips_nested_and_model_id_local_paths(tmp_path):
    comparison = {
        "schema": "dataforge.impact.comparison.v1",
        "status": "COMPARABLE",
        "gate_verdict": "PASS",
        "n_paired": 24,
        "matrix": {"pass_to_pass": 24, "fail_to_pass": 0, "pass_to_fail": 0, "fail_to_fail": 0},
        "mcnemar": {"p_value": 1.0},
        "bootstrap_pass_rate": {"alpha": 0.05, "ci_low": 0.0, "ci_high": 0.0},
    }
    exported = export_impact_report(
        comparison,
        xray={"baseline": {"model_dir": "/opt/private/xray_base"}, "local_path": r"C:\Users\alice\secret.json"},
        baseline_artifact={
            "artifact_kind": "hf_checkpoint",
            "content_digest": "digest-base",
            "model_id": "/opt/private/checkpoint",
            "source_path": "/opt/private/source",
        },
        candidate_artifact={
            "artifact_kind": "peft_lora_adapter",
            "content_digest": "digest-cand",
            "model_id": "Qwen/Qwen2.5-0.5B-Instruct",
            "base_model_name_or_path": r"D:\private\model\base",
            "evaluation_provenance": {
                "report_path": r"C:\Users\alice\eval.json",
                "reported_provenance": {
                    "source_path": "/opt/private/test",
                    "dataset_dir": r"D:\private\datasets\sft",
                    "url": "https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct",
                },
            },
        },
        output_dir=tmp_path / "reports",
        stem="nested-path-redaction",
    )
    json_text = Path(exported["json_path"]).read_text(encoding="utf-8")
    html_text = Path(exported["html_path"]).read_text(encoding="utf-8")
    report = json.loads(json_text)
    assert report["baseline_artifact"]["artifact_kind"] == "hf_checkpoint"
    assert report["baseline_artifact"]["model_id"] == "checkpoint"
    assert report["baseline_artifact"]["source_name"] == "source"
    assert report["candidate_artifact"]["model_id"] == "Qwen/Qwen2.5-0.5B-Instruct"
    assert report["candidate_artifact"]["base_model_name_or_path"] == "base"
    nested = report["candidate_artifact"]["evaluation_provenance"]["reported_provenance"]
    assert "source_path" not in nested
    assert nested["source_name"] == "test"
    assert nested["dataset_dir"] == "sft"
    for text in (json_text, html_text):
        for leaked in ("/opt/private", r"D:\private", "D:\\\\private", r"C:\Users\alice", "C:\\\\Users\\\\alice"):
            assert leaked not in text
