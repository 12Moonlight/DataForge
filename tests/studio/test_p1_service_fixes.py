import importlib.metadata
import json
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dataforge_workbench.desktop import adapter
from dataforge_workbench.studio import service
from dataforge_workbench.studio.models import StudioRunRecord


def _seed(svc, *, age=600, mode="local", status="running_training", timestamp=None):
    stamp = timestamp or (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
    rec = StudioRunRecord(
        run_id="ft-example", kind="finetune", status=status, execution_mode=mode,
        base_model="fixture", runtime_spec="gpu_t4", created_at=stamp, updated_at=stamp,
        config_summary={"epochs": 2}, events=({"stage": "train_step", "step": 3},),
    )
    svc._save_run(rec)
    return rec


@pytest.mark.parametrize("mode", ["local", "local_mlx", "ssh_remote", "colab_api"])
@pytest.mark.parametrize("entry", ["direct", "runs_list", "overview"])
def test_reconcile_once(tmp_path, monkeypatch, mode, entry):
    svc = service.StudioService(tmp_path, colab_client_factory=lambda *_: pytest.fail("network"))
    monkeypatch.setattr(svc, "_load_active_runtime", lambda: None)
    rec = _seed(svc, mode=mode)
    if entry == "direct":
        assert svc._load_run(rec.run_id).status == "interrupted"
    else:
        summary = getattr(svc, entry)()["runs"][0]
        assert summary["status"] == "interrupted"
        assert summary["event_count"] == 2
        assert len(summary["events"]) == 1
    assert svc.cancel_run(run_id=rec.run_id)["already_terminal"]
    saved = json.loads((svc.runs_dir / f"{rec.run_id}.json").read_bytes())
    assert saved["status"] == "interrupted"
    assert saved["config_summary"] == {"epochs": 2, "gpu_auto_shutdown": True}
    assert saved["events"] == [*rec.events, {
        "stage": "interrupted", "message": "Process no longer active; reconciled stale run",
    }]


@pytest.mark.parametrize("kwargs", [
    {"age": 0}, {"age": -60}, {"timestamp": "invalid"}, {"timestamp": "2020-01-01"},
    {"status": "ready_for_colab_notebook"}, {"status": "cancelled"},
    {"status": "completed"}, {"status": "failed"}, {"status": "interrupted"},
])
def test_leave_records_unchanged(tmp_path, kwargs):
    svc = service.StudioService(tmp_path)
    rec = _seed(svc, **kwargs)
    assert svc.runs_list()["runs"][0]["status"] == rec.status
    assert svc._load_run(rec.run_id) == rec


def test_cached_summary_rechecked_after_threshold_and_handle_release(tmp_path, monkeypatch):
    svc = service.StudioService(tmp_path)
    rec = _seed(svc, age=60)
    assert svc.runs_list()["runs"][0]["status"] == rec.status
    svc = service.StudioService(tmp_path, stale_run_seconds=30)
    key = (str(tmp_path.resolve()), rec.run_id)
    monkeypatch.setitem(service._ACTIVE_RUN_HANDLES, key, object())
    assert svc.runs_list()["runs"][0]["status"] == rec.status
    monkeypatch.delitem(service._ACTIVE_RUN_HANDLES, key)
    assert svc.runs_list()["runs"][0]["status"] == "interrupted"


@pytest.mark.parametrize(("mode", "cache", "protected"), [
    ("colab_api", {"runtime_name": "gpu"}, True),
    ("colab_api", {"runtime_name": "gpu", "run_id": "other"}, False),
    ("colab_api", {"runtime_name": "gpu", "active": False}, False),
    ("colab_api", {"runtime_name": ""}, False),
    ("local", {"runtime_name": "gpu"}, False),
    ("ssh_remote", {"runtime_name": "gpu"}, False),
])
def test_cached_runtime(tmp_path, monkeypatch, mode, cache, protected):
    svc = service.StudioService(tmp_path)
    rec = _seed(svc, mode=mode)
    monkeypatch.setattr(svc, "_load_active_runtime", lambda: cache)
    assert svc._load_run(rec.run_id).status == (rec.status if protected else "interrupted")


def test_desktop_version_parity(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    desktop = root / "apps/desktop"
    tauri = desktop / "src-tauri"
    expected = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    assert adapter.DATAFORGE_VERSION == expected
    assert json.loads((desktop / "package.json").read_bytes())["version"] == expected
    assert json.loads((tauri / "tauri.conf.json").read_bytes())["version"] == expected
    assert tomllib.loads((tauri / "Cargo.toml").read_text("utf-8"))["package"]["version"] == expected

    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)
    assert adapter._resolve_package_version() == expected


def test_reconciliation_preserves_concurrent_completion(tmp_path, monkeypatch):
    svc = service.StudioService(tmp_path)
    old = _seed(svc, mode="colab_api")

    def finish_during_lookup():
        _seed(svc, mode="colab_api", status="completed", age=0)

    monkeypatch.setattr(svc, "_load_active_runtime", finish_during_lookup)
    assert svc._load_run(old.run_id).status == "completed"
    assert svc.runs_list()["runs"][0]["status"] == "completed"


def test_installed_version_without_source_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(adapter, "__file__", str(tmp_path / "desktop/adapter.py"))
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1.0")
    assert adapter._resolve_package_version() == "2.1.0"
