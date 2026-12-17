"""DF-003: exporting a script or receiving a completion event is not a local model."""

from __future__ import annotations

import json
import struct
import zipfile
from pathlib import Path

import pytest

from dataforge_workbench.cli.single_node import init_workspace
from dataforge_workbench.studio.models import StudioError, StudioRunRecord
from dataforge_workbench.studio.service import StudioService


def _tiny_tensor() -> bytes:
    header = json.dumps({"weight": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}})
    raw = header.encode()
    raw += b" " * (-len(raw) % 8)
    return struct.pack("<Q", len(raw)) + raw + struct.pack("<f", 1.0)


@pytest.fixture
def studio(tmp_path: Path) -> StudioService:
    ws = tmp_path / "ws"
    init_workspace(ws)
    service = StudioService(ws)
    adapter = ws / "adapter.zip"
    with zipfile.ZipFile(adapter, "w") as archive:
        archive.writestr("adapter_config.json", '{"peft_type":"LORA","r":1,"lora_alpha":1}')
        archive.writestr("adapter_model.safetensors", _tiny_tensor())
    service._save_run(StudioRunRecord(
        run_id="ft-source", kind="finetune", status="completed", execution_mode="local",
        base_model="Qwen/Qwen2.5-0.5B-Instruct", runtime_spec="local_cpu",
        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        artifacts={"adapter_zip_path": str(adapter)},
    ))
    return service


@pytest.mark.parametrize("case", [
    "no_event", "event_only", "gone", "empty_file", "empty_directory", "empty_zip",
    "config_only", "zero_weight", "wrong_key", "wrong_run",
])
def test_export_requires_real_output(studio, monkeypatch, case):
    def launch(*, download_dir, **_):
        download_dir.mkdir(parents=True, exist_ok=True)
        target = download_dir / "merged.zip"
        if case == "no_event":
            return {}
        response = {"events": [{"stage": "model_exported", "artifact_path": "merged.zip", "size_bytes": 42}]}
        if case == "event_only":
            return response
        if case == "empty_file":
            target.touch()
        elif case == "empty_directory":
            target.mkdir()
        elif case == "empty_zip":
            with zipfile.ZipFile(target, "w"):
                pass
        elif case in {"config_only", "zero_weight"}:
            target = download_dir / "model"
            target.mkdir()
            (target / "config.json").write_text("{}", encoding="utf-8")
            if case == "zero_weight":
                (target / "model.safetensors").touch()
        elif case == "wrong_key":
            return {**response, "downloaded_artifacts": {"modelfile_path": "model.Modelfile"}}
        elif case == "wrong_run":
            target = download_dir.parent / "previous.zip"
            with zipfile.ZipFile(target, "w") as archive:
                archive.writestr("model.safetensors", _tiny_tensor())
        return {**response, "downloaded_artifacts": {"exported_model_path": str(target)}}

    monkeypatch.setattr(studio, "_launch_compute", launch)
    with pytest.raises(StudioError, match="export") as exc:
        studio.model_export(run_id="ft-source", export_format="hf_merged", execution_mode="local")
    assert exc.value.code == "DF618"
    exported = [r for r in studio.runs_list()["runs"] if r["kind"] == "model_export"]
    assert len(exported) == 1
    saved = studio._load_run(exported[0]["run_id"])
    assert saved.status == "failed" and saved.error
    assert "exported_model_path" not in saved.artifacts
    assert Path(saved.artifacts["notebook_path"]).is_file()
    assert studio._load_run("ft-source").status == "completed"


@pytest.mark.parametrize("directory", [True, False])
def test_valid_local_checkpoint_or_archive_completes(studio, monkeypatch, directory):
    def launch(*, download_dir, **_):
        download_dir.mkdir(parents=True)
        if directory:
            target = download_dir / "merged"
            target.mkdir()
            (target / "model.safetensors").write_bytes(_tiny_tensor())
        else:
            target = download_dir / "merged.zip"
            with zipfile.ZipFile(target, "w") as archive:
                archive.writestr("model.safetensors", _tiny_tensor())
        return {"downloaded_artifacts": {"exported_model_path": str(target)}}

    monkeypatch.setattr(studio, "_launch_compute", launch)
    result = studio.model_export(run_id="ft-source", export_format="hf_merged", execution_mode="local")
    assert result["run"]["status"] == "completed"
    assert Path(result["exported_model_path"]).exists()
    assert studio._load_run(result["run"]["run_id"]).status == "completed"


@pytest.mark.parametrize("mode", ["notebook_fallback", "colab_api"])
def test_notebook_only_is_ready_never_completed(studio, monkeypatch, mode):
    monkeypatch.setattr(studio.token_store, "ensure_fresh_access_token", lambda **_: None)
    monkeypatch.setattr(studio, "_launch_compute", lambda **_: pytest.fail("unexpected launch"))
    result = studio.model_export(run_id="ft-source", export_format="hf_merged", execution_mode=mode)
    assert result["run"]["status"] == "ready_for_colab_notebook"
    assert studio._load_run(result["run"]["run_id"]).status == "ready_for_colab_notebook"
    assert result["exported_model_path"] is None and result["run"]["error"] is None
    assert json.loads(Path(result["notebook_path"]).read_text(encoding="utf-8"))["cells"]


def test_preserved_colab_handoff_keeps_recovery_metadata(studio, monkeypatch):
    target = "dataforge_exports/large.gguf"
    reason = "artifact_exceeds_stream_download_cap"
    monkeypatch.setattr(studio.token_store, "ensure_fresh_access_token", lambda **_: "fixture")
    monkeypatch.setattr(studio, "_launch_compute", lambda **_: {
        "events": [{"stage": "model_exported", "artifact_path": target, "size_bytes": 5 * 1024**3}],
        "runtime_preserved": True, "runtime_name": "fixture-runtime",
        "remote_artifact_path": target, "download_skipped_reason": reason,
        "large_artifact_guidance": {"recommended_channels": ["google_drive"]},
    })
    result = studio.model_export(run_id="ft-source", export_format="gguf_f16", execution_mode="colab_api")
    assert result["run"]["status"] == "failed"
    assert result["exported_model_path"] is None and result["runtime_preserved"]
    assert result["remote_artifact_path"] == target and result["download_skipped_reason"] == reason
    assert result["large_artifact_guidance"]["recommended_channels"] == ["google_drive"]
    saved = studio._load_run(result["run"]["run_id"])
    assert saved.status == "failed" and "download" in saved.error
    assert saved.config_summary["runtime_name"] == "fixture-runtime"


@pytest.mark.parametrize("mode", ["local_mlx", "ssh_remote", "colab_api"])
def test_other_live_modes_do_not_complete_on_missing_output(studio, monkeypatch, mode):
    monkeypatch.setattr(studio.token_store, "ensure_fresh_access_token", lambda **_: "fixture")
    monkeypatch.setattr(studio, "_launch_compute", lambda **_: None)
    with pytest.raises(StudioError, match="export"):
        studio.model_export(run_id="ft-source", export_format="hf_merged", execution_mode=mode)
    saved, = [r for r in studio.runs_list()["runs"] if r["kind"] == "model_export"]
    assert saved["status"] == "failed"


@pytest.mark.parametrize("contents", [b"", b"not-a-gguf-model"])
def test_invalid_gguf_fails_even_with_success_event(studio, monkeypatch, contents):
    monkeypatch.setattr(studio.token_store, "ensure_fresh_access_token", lambda **_: "fixture")

    def launch(*, download_dir, **_):
        download_dir.mkdir(parents=True)
        path = download_dir / "model.gguf"
        path.write_bytes(contents)
        return {
            "events": [{"stage": "model_exported", "artifact_path": path.name, "size_bytes": 42}],
            "downloaded_artifacts": {"exported_model_path": str(path)},
        }

    monkeypatch.setattr(studio, "_launch_compute", launch)
    with pytest.raises(StudioError, match="export"):
        studio.model_export(run_id="ft-source", export_format="gguf_f16", execution_mode="colab_api")


@pytest.mark.parametrize("archive", [False, True])
@pytest.mark.parametrize("name,valid", [
    ("adapter_model.safetensors", False),
    ("training_args.bin", False),
    ("optimizer.safetensors", False),
    ("model-00001-of-00001.safetensors", True),
    ("pytorch_model-00001-of-00001.bin", True),
])
def test_merged_model_requires_family_weights(studio, monkeypatch, archive, name, valid):
    def launch(*, download_dir, **_):
        download_dir.mkdir(parents=True)
        path = download_dir / ("checkpoint.zip" if archive else "checkpoint")
        if archive:
            with zipfile.ZipFile(path, "w") as out:
                out.writestr("config.json", "{}")
                out.writestr(name, _tiny_tensor())
        else:
            path.mkdir()
            (path / "config.json").write_text("{}", encoding="utf-8")
            (path / name).write_bytes(_tiny_tensor())
        return {"downloaded_artifacts": {"exported_model_path": str(path)}}

    monkeypatch.setattr(studio, "_launch_compute", launch)
    request = dict(run_id="ft-source", export_format="hf_merged", execution_mode="local")
    if valid:
        assert studio.model_export(**request)["run"]["status"] == "completed"
    else:
        with pytest.raises(StudioError, match="export"):
            studio.model_export(**request)
