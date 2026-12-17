"""DF-004: a comparison is not proof that the registered files still exist."""

import json
import os
from pathlib import Path
import zipfile

import pytest

from dataforge_workbench.impact import ImpactError, ImpactGatePolicy, ImpactService
from dataforge_workbench.impact import importer


def _report(root):
    report = root / "samples.jsonl"
    report.write_text("".join(
        json.dumps({"id": i, "passed": True, "sample_digest": f"held-out-{i}"}) + "\n"
        for i in range(24)
    ), encoding="utf-8")
    return report


def _eval(svc, key, report):
    result = svc.ingest_eval(key, report, split="held_out", train_sample_digests=["train"])
    return result["eval_run"]["eval_id"]


def _pair(svc, root):
    report = _report(root)
    paths = {"baseline": root / "baseline.gguf", "candidate": root / "candidate.gguf"}
    paths["baseline"].write_bytes(b"GGUFbaseline0")
    paths["candidate"].write_bytes(b"GGUFcandidate0")
    keys = [svc.import_artifact(path)["artifact"]["artifact_id"] for path in paths.values()]
    ids = [_eval(svc, key, report) for key in keys]
    comparison = svc.compare_evals(*ids, release_artifact_id=keys[1], n_resamples=100)
    return paths, keys[1], ids, comparison["comparison_id"]


@pytest.mark.parametrize("role", ["baseline", "candidate"])
@pytest.mark.parametrize("change", ["rewrite", "move", "invalid"])
def test_gate_rechecks_bytes_after_restart_even_without_reimport(tmp_path, role, change):
    ws = tmp_path / "ws"
    relaxed = ImpactGatePolicy(allow_report_only=True)
    with ImpactService(ws) as svc:
        paths, release, ids, comparison = _pair(svc, tmp_path)
        assert svc.run_gate(comparison)["verdict"] == "INCONCLUSIVE"
        assert svc.run_gate(comparison, policy=relaxed)["verdict"] == "PASS"

    path = paths[role]
    if change == "move":
        path.rename(tmp_path / "moved.gguf")
    elif change == "invalid":
        path.write_bytes(b"invalid fixture")
    else:
        # Same length and mtime: neither file metadata nor the registry is proof.
        info = path.stat()
        path.write_bytes(path.read_bytes()[:-1] + b"1")
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))

    with ImpactService(ws) as svc:
        for policy in (ImpactGatePolicy(), relaxed):
            gate = svc.run_gate(comparison, policy=policy)
            assert (gate["verdict"], gate["exit_code"]) == ("INCONCLUSIVE", 2)
            assert "stale_evaluation" in gate["reasons"]
            assert gate["release_artifact_verified"] is False
            assert str(tmp_path) not in json.dumps(gate)
            exported = svc.export_report(comparison, policy=policy, output_dir=tmp_path / "reports")
            saved = json.loads(Path(exported["json_path"]).read_text(encoding="utf-8"))
            assert saved["comparison"]["status"] == "STALE"
            assert saved["gate"]["verdict"] == "INCONCLUSIVE"
            assert not saved["gate"]["release_artifact_verified"]
        result = svc.compare_evals(*ids, release_artifact_id=release, n_resamples=100)
        assert result["status"] == "STALE"
        assert any(role in reason.lower() for reason in result["status_reasons"])
        assert str(tmp_path) not in json.dumps(result["status_reasons"])


def test_only_explicit_identical_reimport_recovers_moved_source(tmp_path):
    with ImpactService(tmp_path / "ws") as svc:
        paths, key, _, comparison = _pair(svc, tmp_path)
        relaxed = ImpactGatePolicy(allow_report_only=True)
        moved = paths["candidate"].rename(tmp_path / "new-name.gguf")
        assert svc.run_gate(comparison, policy=relaxed)["verdict"] == "INCONCLUSIVE"
        with pytest.raises(ImpactError):
            _eval(svc, key, tmp_path / "samples.jsonl")
        assert svc.import_artifact(moved)["artifact"]["artifact_id"] == key
        gate = svc.run_gate(comparison, policy=relaxed)
        assert gate["verdict"] == "PASS" and gate["release_artifact_verified"]


@pytest.mark.parametrize("zipped", [True, False])
def test_changed_linked_base_invalidates_adapter_even_when_adapter_matches(tmp_path, zipped):
    base = tmp_path / "base"
    base.mkdir()
    (base / "config.json").write_text('{"_name_or_path":"fixture/base"}', encoding="utf-8")
    weights = base / "model.safetensors"
    weights.write_bytes(b"fixture-0")
    archive = tmp_path / "base.zip"

    def pack():
        with zipfile.ZipFile(archive, "w") as out:
            for file in base.iterdir():
                out.write(file, file.name)

    if zipped:
        pack()
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    (adapter / "adapter_config.json").write_text(json.dumps({
        "peft_type": "LORA", "r": 4, "lora_alpha": 8, "base_model_name_or_path": "fixture/base",
    }), encoding="utf-8")
    (adapter / "adapter_model.safetensors").write_bytes(b"fixture-adapter")
    with ImpactService(tmp_path / "ws") as svc:
        original = svc.import_artifact(archive if zipped else base)["artifact"]
        key = svc.import_artifact(adapter, base_artifact_id=original["artifact_id"])["artifact"]["artifact_id"]
        run = _eval(svc, key, _report(tmp_path))
        cid = svc.compare_evals(run, run, release_artifact_id=key, n_resamples=100)["comparison_id"]
        relaxed = ImpactGatePolicy(allow_report_only=True)
        assert svc.run_gate(cid, policy=relaxed)["verdict"] == "PASS"
        weights.write_bytes(b"fixture-1")
        if zipped:
            pack()
        gate = svc.run_gate(cid, policy=relaxed)
        assert gate["verdict"] == "INCONCLUSIVE" and not gate["release_artifact_verified"]


def test_harness_cannot_publish_results_if_source_changes_during_run(tmp_path):
    model = tmp_path / "fixture.gguf"
    model.write_bytes(b"GGUFstart")
    output = tmp_path / "harness"

    def runner(_argv):
        model.write_bytes(b"GGUFother")
        output.mkdir()
        (output / "results.json").write_text('{"results":{"task":{"acc,none":1.0}}}', encoding="utf-8")
        (output / "samples_task.jsonl").write_text('{"doc_id":1,"acc":1.0}\n', encoding="utf-8")
        return 0

    with ImpactService(tmp_path / "ws") as svc:
        key = svc.import_artifact(model)["artifact"]["artifact_id"]
        with pytest.raises(ImpactError):
            svc.run_lm_eval(key, model="fixture", model_args={"pretrained": str(model)}, tasks="task",
                            output_path=output, runner=runner)
        assert svc.list_evals(key)["eval_runs"] == []
        with pytest.raises(ImpactError):
            svc.run_lm_eval(key, model="fixture", model_args={"pretrained": str(model)}, tasks="task",
                            output_path=output, runner=lambda _argv: pytest.fail("stale input was executed"))


def test_hash_once_per_artifact_per_gate_and_preserve_mismatch_failure(tmp_path, monkeypatch):
    with ImpactService(tmp_path / "ws") as svc:
        paths, _, ids, cid = _pair(svc, tmp_path)
        inspect = importer._inspect
        calls = []

        def counted(path, kind):
            calls.append(path)
            return inspect(path, kind)

        monkeypatch.setattr(importer, "_inspect", counted)
        policy = ImpactGatePolicy(allow_report_only=True)
        assert svc.run_gate(cid, policy=policy)["verdict"] == "PASS"
        assert sorted(calls) == sorted(paths.values())
        wrong_release = svc.store.get_eval_run(ids[0]).artifact_id
        paths["baseline"].rename(tmp_path / "elsewhere.gguf")
        gate = svc.run_gate(cid, release_artifact_id=wrong_release, policy=policy)
        assert gate["verdict"] == "FAIL"
        assert not gate["release_artifact_verified"]
        assert any(reason.startswith("release_artifact_mismatch") for reason in gate["reasons"])


@pytest.mark.parametrize("action", ["replace", "move"])
def test_cli_never_reports_pass_or_verified_for_an_unavailable_release(tmp_path, capsys, action):
    from dataforge_workbench.cli import main

    ws = tmp_path / "ws"
    with ImpactService(ws) as svc:
        paths, key, _, cid = _pair(svc, tmp_path)
    if action == "replace":
        paths["candidate"].write_bytes(b"GGUFcandidate1")
    else:
        paths["candidate"].rename(tmp_path / "moved.gguf")
    for flags in ([], ["--allow-report-only"]):
        code = main(["impact", "gate", cid, "--release-artifact-id", key, *flags, "--workspace", str(ws), "--json"])
        result = json.loads(capsys.readouterr().out)
        assert (code, result["verdict"], result["release_artifact_verified"]) == (2, "INCONCLUSIVE", False)
        assert "stale_evaluation" in result["reasons"]
        assert any(reason.startswith("artifact_unverified:") for reason in result["reasons"])


def test_detects_source_change_during_content_check(tmp_path, monkeypatch):
    with ImpactService(tmp_path / "ws") as svc:
        paths, _, _, cid = _pair(svc, tmp_path)
        inspect = importer._inspect

        def change_after_read(path, kind):
            result = inspect(path, kind)
            if path == paths["candidate"]:
                path.write_bytes(b"GGUFnew-version")
            return result

        monkeypatch.setattr(importer, "_inspect", change_after_read)
        gate = svc.run_gate(cid, policy=ImpactGatePolicy(allow_report_only=True))
        assert gate["verdict"] == "INCONCLUSIVE"
        assert gate["release_artifact_verified"] is False


def test_missing_evaluation_digest_cannot_prove_current_bytes(tmp_path):
    from dataclasses import replace

    with ImpactService(tmp_path / "ws") as svc:
        _, _, ids, _ = _pair(svc, tmp_path)
        run = svc.store.get_eval_run(ids[1])
        metadata = dict(run.metadata)
        metadata.pop("artifact_digest")
        unpinned = replace(run, eval_id="imp_eval_unpinned", metadata=metadata)
        svc.store.save_eval_run(unpinned, svc.store.get_eval_samples(ids[1]))
        comparison = svc.compare_evals(ids[0], unpinned.eval_id, n_resamples=100)
        assert comparison["status"] == "STALE"
        gate = svc.run_gate(comparison["comparison_id"], policy=ImpactGatePolicy(allow_report_only=True))
        assert gate["verdict"] == "INCONCLUSIVE" and not gate["release_artifact_verified"]


def test_reusing_relocated_path_does_not_invalidate_fresh_evaluation(tmp_path):
    ws = tmp_path / "ws"
    with ImpactService(ws) as svc:
        paths, key, ids, _ = _pair(svc, tmp_path)
        old = paths["candidate"]
        moved = old.rename(tmp_path / "moved.gguf")
        assert svc.import_artifact(moved)["artifact"]["artifact_id"] == key
        fresh = _eval(svc, key, tmp_path / "samples.jsonl")
        cid = svc.compare_evals(ids[0], fresh, release_artifact_id=key, n_resamples=100)["comparison_id"]
        old.write_bytes(b"GGUFnew-model")
        assert svc.import_artifact(old)["artifact"]["artifact_id"] != key

    with ImpactService(ws) as svc:
        assert svc.store.get_artifact(key).source_path == str(moved)
        assert not svc.store.get_eval_run(fresh).stale
        strict = svc.run_gate(cid)
        assert strict["verdict"] == "INCONCLUSIVE" and strict["release_artifact_verified"]
        assert "stale_evaluation" not in strict["reasons"]
        approved = svc.run_gate(cid, policy=ImpactGatePolicy(allow_report_only=True))
        assert approved["verdict"] == "PASS" and approved["release_artifact_verified"]
