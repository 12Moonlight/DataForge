"""Offline release checks with synthetic, external PEFT artifacts."""

import json
import struct
import subprocess
import sys
from pathlib import Path

from dataforge_workbench.cli import main
from dataforge_workbench.impact import (
    ImpactGatePolicy,
    ImpactService,
    export_impact_report,
)

ROOT = Path(__file__).resolve().parents[1]


def test_canonical_contracts_match():
    result = subprocess.run(
        [sys.executable, "scripts/generate_contracts.py", "--check"],
        check=False, cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "All 5 canonical contracts match codebase." in result.stdout


def _weights(path, shapes):
    header = {}
    payload = bytearray()
    for name, (rows, cols) in shapes.items():
        offset = len(payload)
        payload.extend(struct.pack("<f", 0.25) * (rows * cols))
        header[name] = {"dtype": "F32", "shape": [rows, cols], "data_offsets": [offset, len(payload)]}
    encoded = json.dumps(header).encode()
    encoded += b" " * (-len(encoded) % 8)
    path.write_bytes(struct.pack("<Q", len(encoded)) + encoded + payload)


def _import_pair(service, root):
    base, adapter = root / "base", root / "adapter"
    base.mkdir()
    adapter.mkdir()
    (base / "config.json").write_text('{"_name_or_path":"fixture/base"}', encoding="utf-8")
    _weights(base / "model.safetensors", {"model.q_proj.weight": (16, 16)})
    before = service.import_artifact(base)["artifact"]
    config = {
        "peft_type": "LORA", "base_model_name_or_path": "fixture/base",
        "r": 2, "lora_alpha": 4, "target_modules": ["q_proj"],
    }
    (adapter / "adapter_config.json").write_text(json.dumps(config), encoding="utf-8")
    _weights(adapter / "adapter_model.safetensors", {
        "base_model.model.model.q_proj.lora_A.weight": (2, 16),
        "base_model.model.model.q_proj.lora_B.weight": (16, 2),
    })
    after = service.import_artifact(adapter, trainer_source="unsloth", base_artifact_id=before["artifact_id"])["artifact"]
    assert after["base_artifact_id"] == before["artifact_id"]
    assert after["lora_r"] == 2
    return before, after


def _compare(service, root, artifacts, split):
    eval_ids = []
    for index, artifact in enumerate(artifacts):
        report = root / f"{split}-{index}.jsonl"
        with report.open("w", encoding="utf-8") as stream:
            for i in range(24):
                key = f"{split}-{i}"
                row = {"sample_id": key, "sample_digest": key, "passed": i < 16 + index * 6}
                stream.write(json.dumps(row) + "\n")
        run = service.ingest_eval(
            artifact["artifact_id"], report, split=split, train_sample_digests=["training-only"],
        )["eval_run"]
        assert run["verification_tier"] == "REPORT_ONLY_UNVERIFIED"
        assert run["metadata"]["artifact_digest"] == artifact["content_digest"]
        eval_ids.append(run["eval_id"])
    return service.compare_evals(*eval_ids)


def test_external_peft_impact_release(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    with ImpactService(workspace) as service:
        pair = _import_pair(service, tmp_path)
        base, adapter = pair
        candidate = adapter["artifact_id"]
        xray = service.xray_artifact(candidate, baseline_id_or_path=base["artifact_id"], chunk_bytes=64)
        assert xray["adapter_compatibility"]["compatible"] is True
        assert len(xray["added_tensors"]) == 2
        dev = _compare(service, tmp_path, pair, "dev")
        assert dev["status"] == "NOT_COMPARABLE"
        assert any("Dev samples" in reason for reason in dev["status_reasons"])
        comparison = _compare(service, tmp_path, pair, "held_out")
        assert comparison["status"] == "COMPARABLE"
        assert comparison["n_paired"] == 24
        assert comparison["matrix"]["fail_to_pass"] == 6
        cid = comparison["comparison_id"]
        gate = service.run_gate(cid, release_artifact_id=candidate, policy=ImpactGatePolicy(allow_report_only=True))
        assert gate["release_artifact_verified"] is True
        # The service wrapper includes source_path. Share only public artifact identity fields.
        fields = ("artifact_id", "content_digest", "trainer_source", "base_artifact_id")
        before, after = [{key: item[key] for key in fields} for item in pair]
        token = "hf_syntheticCredentialForRedaction"
        after["provenance"] = {"origin": f"external {token}", "path": "/home/fixture/adapter"}
        exported = export_impact_report(
            comparison, gate_result=gate, xray=xray, baseline_artifact=before, candidate_artifact=after,
            output_dir=tmp_path / "reports",
        )

    raw = Path(exported["json_path"]).read_text(encoding="utf-8")
    html = Path(exported["html_path"]).read_text(encoding="utf-8")
    report = json.loads(raw)
    assert report["schema"] == "dataforge.impact.report.v1"
    assert report["comparison"]["matrix"] == comparison["matrix"]
    assert report["gate"]["verdict"] == "PASS"
    assert report["xray"]["adapter_compatibility"]["compatible"] is True
    for role, artifact in zip(("baseline_artifact", "candidate_artifact"), pair, strict=True):
        assert report[role]["content_digest"] == artifact["content_digest"]
        assert artifact["content_digest"] in html
    for section in ("Verdict", "Paired 2×2 Matrix", "Artifact Digests &amp; Provenance", "X-Ray Diff Summary",
                    "McNemar p-value", "Bootstrap 95% CI", "default-src 'none'"):
        assert section in html
    assert not any(tag in html.lower() for tag in ("<script", "https://", "http://"))
    for text in (json.dumps(report, ensure_ascii=False), html):
        assert "[REDACTED_TOKEN]" in text
        for sensitive in (token, "/home/fixture", tmp_path.as_posix(), json.dumps(str(tmp_path))[1:-1]):
            assert sensitive not in text

    args = ["impact", "gate", cid, "--workspace", str(workspace), "--release-artifact-id", candidate,
            "--allow-report-only", "--json"]
    for threshold, expected in [("0.9", ("PASS", 0)), ("1", ("FAIL", 1))]:
        code = main([*args, "--min-pass-rate", threshold])
        result = json.loads(capsys.readouterr().out)
        assert (result["verdict"], code) == expected
        assert result["exit_code"] == code
