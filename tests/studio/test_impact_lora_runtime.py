"""DF-014: verified HF inference must not inherit unsupported registry settings."""

import json
import struct
import zipfile
from dataclasses import replace

import pytest

from dataforge_workbench.impact import ImpactError, ImpactEvalRun, ImpactService


def _adapter(svc, root):
    path = root / "adapter"
    path.mkdir()
    config = {"peft_type": "LORA", "base_model_name_or_path": "local/fixture", "r": 8, "lora_alpha": 16}
    (path / "adapter_config.json").write_text(json.dumps(config), encoding="utf-8")
    (path / "adapter_model.safetensors").write_bytes((2).to_bytes(8, "little") + b"{}")
    key = svc.import_artifact(path)["artifact"]["artifact_id"]
    return key, path


@pytest.mark.parametrize("enabled,scale", [(False, 1.0), (True, 0.0), (True, 0.5), (True, 1.5)])
def test_unsupported_peft_state_rejected_before_launch(tmp_path, enabled, scale):
    with ImpactService(tmp_path / "ws") as svc:
        key, path = _adapter(svc, tmp_path)
        svc.sweep_lora(key, scales=[scale], enabled=enabled)
        with pytest.raises(ImpactError, match="cannot apply this LoRA state") as error:
            svc.run_lm_eval(key, model="hf", model_args={"peft": str(path)}, tasks="task",
                            output_path=tmp_path / "out", runner=lambda _: pytest.fail("unexpected launch"))
        assert error.value.code == "DF704"
        assert svc.list_evals(key)["eval_runs"] == []
        assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("enabled,scale", [(False, 1.0), (True, 0.0), (True, 0.5), (True, 1.5)])
def test_legacy_unapplied_state_cannot_pass_live_gate(tmp_path, enabled, scale):
    ws = tmp_path / "ws"
    with ImpactService(ws) as svc:
        key, _ = _adapter(svc, tmp_path)
        svc.sweep_lora(key, scales=[scale], enabled=enabled)
        path = tmp_path / "held-out.jsonl"
        path.write_text("".join(json.dumps({"id": i, "passed": True, "sample_digest": f"sample-{i}"}) + "\n"
                                for i in range(24)), encoding="utf-8")
        raw = svc.ingest_eval(key, path, split="held_out", train_sample_digests=["training"])
        ref = raw["eval_run"]["eval_id"]
        report = svc.store.get_eval_run(ref)
        samples = svc.store.get_eval_samples(ref)
        legacy = replace(report, eval_id="old", verification_tier="VERIFIED_HARNESS", harness="lm_eval",
                         metadata={**report.metadata, "source_kind": "lm_eval_harness",
                                   "provenance": {"report_format": "lm_eval", "config": {"model": "hf"}}})
        svc.store.save_eval_run(legacy, samples)
        saved = svc.compare_evals(ref, ref, release_artifact_id=key)
        old = replace(svc.store.get_comparison(saved["comparison_id"]), comparison_id="archive",
                      candidate_eval_id=legacy.eval_id)
        svc.store.save_comparison(old)

    with ImpactService(ws) as svc:
        gate = svc.run_gate("archive")
        assert gate["verdict"] == "INCONCLUSIVE" and "stale_evaluation" in gate["reasons"]
        assert svc.compare_evals(ref, "old", release_artifact_id=key)["status"] == "STALE"
        assert svc.compare_evals("old", ref, release_artifact_id=key)["status"] == "STALE"
        assert svc.store.get_eval_run("old") == legacy
        assert svc.store.get_comparison("archive") == old


def test_legacy_guard_does_not_guess_or_downgrade_other_sources(tmp_path):
    with ImpactService(tmp_path / "ws") as svc:
        key, _ = _adapter(svc, tmp_path)
        original = svc.store.get_artifact(key)
        meta = {"artifact_digest": original.content_digest, "source_kind": "lm_eval_harness",
                "provenance": {"report_format": "lm_eval", "config": {"model": "hf"}}}
        run = ImpactEvalRun("test", key, harness="lm_eval", verification_tier="VERIFIED_HARNESS", metadata=meta)
        assert not svc._stale_reasons(run, original, "Candidate")  # No scale or enabled metadata.
        default = replace(run, metadata={**meta, "adapter_enabled": True, "lora_scale": 1.0})
        assert not svc._stale_reasons(default, original, "Candidate")
        scaled = replace(original, lora_scale=0.5)
        other = {**meta, "lora_scale": 0.5}
        assert not svc._stale_reasons(replace(run, verification_tier="REPORT_ONLY_UNVERIFIED", metadata=other),
                                      scaled, "Candidate")
        for change in ({"provenance": {"config": {"model": "custom"}}}, {"provenance": None},
                       {"source_kind": "custom_evaluator"}):
            assert not svc._stale_reasons(replace(run, metadata={**other, **change}), scaled, "Candidate")


def test_mlx_archive_layer_scale_preserves_a_and_metadata(tmp_path):
    from dataforge_workbench.studio.weights import edit_adapter_weights

    module = "model.layers.2.self_attn.q_proj"
    header = json.dumps({
        module + ".lora_a": {"dtype": "F32", "shape": [2, 1], "data_offsets": [0, 8]},
        module + ".lora_b": {"dtype": "F32", "shape": [1, 2], "data_offsets": [8, 16]},
    }).encode()
    src, dst = tmp_path / "adapter.zip", tmp_path / "scaled.zip"
    with zipfile.ZipFile(src, "w") as archive:
        archive.writestr("adapters.safetensors", struct.pack("<Q", len(header)) + header + struct.pack("<4f", 1, 2, 3, 4))
        archive.writestr("adapter_config.json", '{"lora_parameters":{"scale":2}}')
    result = edit_adapter_weights(src, dst, global_scale=-1, layer_scales={"L2": 0.5})
    assert result["modified_tensors"] == 1
    with zipfile.ZipFile(dst) as archive:
        assert struct.unpack("<4f", archive.read("adapters.safetensors")[-16:]) == (1, 2, -1.5, -2)
        assert json.loads(archive.read("adapter_config.json"))["lora_parameters"]["scale"] == 2
