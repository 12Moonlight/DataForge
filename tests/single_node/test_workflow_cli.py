from __future__ import annotations

import json
import socket

import pytest

from dataforge_workbench.cli.main import main


def _call(capsys, *args: str, expected: int = 0) -> dict[str, object]:
    code = main([*args, "--json"])
    output = capsys.readouterr().out
    assert code == expected, output
    return json.loads(output)


def _init(capsys, workspace):
    return _call(capsys, "init", "--workspace", str(workspace))


def test_fresh_text_workspace_run_verify_export_is_offline_and_source_only(tmp_path, capsys, monkeypatch):
    def blocked(*_args, **_kwargs):
        raise AssertionError("offline workflow attempted network access")

    monkeypatch.setenv("DATAFORGE_LIVE_FILE", str(tmp_path / "no-live.json"))
    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    workspace = tmp_path / "workspace"
    source = tmp_path / "sample.txt"
    source.write_text("A short useful paragraph for local training.\n", encoding="utf-8")
    _init(capsys, workspace)
    _init(capsys, workspace)

    result = _call(
        capsys, "run", "--workspace", str(workspace), "--source", str(source),
        "--profile", "text",
    )["data"]
    run_id = result["run_id"]
    assert result["state"] == "SUCCEEDED"
    assert result["mode"] == "source_only"
    assert result["quality_ceiling"] == "SILVER"
    assert result["counts"]["candidate"] == 1
    assert result["counts"]["accepted"] == 1
    assert result["counts"]["rejected"] == 0
    assert result["counts"]["suspicious"] == 0

    status = _call(capsys, "status", "--workspace", str(workspace))["data"]
    assert any(row["run_id"] == run_id and row["persisted_state"] == "SUCCEEDED" for row in status["runs"])
    verify = _call(capsys, "verify", "--workspace", str(workspace), "--run", run_id)
    assert verify["ok"]

    destination = tmp_path / "exported"
    exported = _call(
        capsys, "export", "--workspace", str(workspace), "--run", run_id,
        "--output", str(destination),
    )["data"]
    assert exported["quality_ceiling"] == "SILVER"
    assert set(exported["files"]) == {"train.jsonl", "validation.jsonl", "test.jsonl", "manifest.json"}
    rows = [
        json.loads(line)
        for name in ("train.jsonl", "validation.jsonl", "test.jsonl")
        for line in (destination / name).read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 1 and rows[0]["output"] is None
    assert _call(capsys, "dataset", "verify", exported["manifest_artifact_id"], "--workspace", str(workspace))["ok"]


def test_subtitle_workflow_and_existing_destination_refuses_overwrite(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    source = tmp_path / "sample.srt"
    source.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\nHow are you?\n",
        encoding="utf-8",
    )
    _init(capsys, workspace)
    run = _call(
        capsys, "run", "--workspace", str(workspace), "--source", str(source),
        "--profile", "subtitle",
    )["data"]
    assert run["state"] == "SUCCEEDED"
    assert _call(capsys, "status", "--workspace", str(workspace), "--run", run["run_id"])["data"]["run"]["persisted_state"] == "SUCCEEDED"
    assert _call(capsys, "verify", "--workspace", str(workspace), "--run", run["run_id"])["ok"]
    destination = tmp_path / "exported"
    _call(capsys, "export", "--workspace", str(workspace), "--run", run["run_id"], "--output", str(destination))
    train_file = destination / "train.jsonl"
    train_file.write_text("preserve existing export", encoding="utf-8")
    second = _call(
        capsys, "export", "--workspace", str(workspace), "--run", run["run_id"],
        "--output", str(destination), expected=1,
    )
    assert not second["ok"]
    assert train_file.read_text(encoding="utf-8") == "preserve existing export"
    dangling_link = tmp_path / "existing-link"
    dangling_link.symlink_to(tmp_path / "missing-target")
    third = _call(
        capsys, "export", "--workspace", str(workspace), "--run", run["run_id"],
        "--output", str(dangling_link), expected=1,
    )
    assert not third["ok"] and dangling_link.is_symlink()


def test_running_run_resumes_same_id_after_durable_stage_and_failed_retry_is_new_run(
    tmp_path, capsys, monkeypatch
):
    from dataforge_workbench.cli import single_node

    workspace = tmp_path / "workspace"
    source = tmp_path / "sample.txt"
    source.write_text("A durable source paragraph.\n", encoding="utf-8")
    _init(capsys, workspace)
    actual = single_node._run_stage
    interrupted = False

    def interrupt_after_first_stage(*args, **kwargs):
        nonlocal interrupted
        value = actual(*args, **kwargs)
        if not interrupted:
            interrupted = True
            raise SystemExit(75)
        return value

    monkeypatch.setattr(single_node, "_run_stage", interrupt_after_first_stage)
    with pytest.raises(SystemExit):
        main([
            "run", "--workspace", str(workspace), "--source", str(source),
            "--profile", "text", "--json",
        ])
    monkeypatch.setattr(single_node, "_run_stage", actual)
    state_path = workspace / "state" / "dataforge.sqlite"
    from dataforge_workbench.state import SQLiteSourceStateRepository

    with SQLiteSourceStateRepository(state_path) as state:
        running = state._connection.execute("SELECT run_id FROM runs WHERE state='RUNNING'").fetchone()["run_id"]
        before = state.list_stage_executions(running)
        assert len(before) == 1 and before[0].state.value == "SUCCEEDED"
    source.unlink()
    resumed = _call(capsys, "resume", "--workspace", str(workspace), "--run", running)["data"]
    assert resumed["run_id"] == running
    assert resumed["state"] == "SUCCEEDED"

    # A later failed run remains immutable; retry creates a distinct run ID.
    source2 = tmp_path / "failed.txt"
    source2.write_text("A second source paragraph.\n", encoding="utf-8")
    from dataforge_workbench.documents import DocumentParseStage

    original_process = DocumentParseStage.process
    teardown_events = []
    original_teardown = DocumentParseStage.teardown

    def record_teardown(self, ctx):
        teardown_events.append(self.spec.name)
        original_teardown(self, ctx)

    def fail_once(self, inputs, ctx):
        raise RuntimeError("injected stage failure")
        yield  # pragma: no cover

    monkeypatch.setattr(DocumentParseStage, "process", fail_once)
    monkeypatch.setattr(DocumentParseStage, "teardown", record_teardown)
    failed = _call(
        capsys, "run", "--workspace", str(workspace), "--source", str(source2),
        "--profile", "text", expected=1,
    )
    failed_id = failed["data"]["run_id"]
    assert failed["data"]["state"] == "FAILED"
    assert teardown_events == ["document_parse"]
    monkeypatch.setattr(DocumentParseStage, "process", original_process)
    with SQLiteSourceStateRepository(state_path) as state:
        assert state.get_run(failed_id).state.value == "FAILED"
    retried = _call(capsys, "retry", "--workspace", str(workspace), "--run", failed_id)["data"]
    assert retried["run_id"] != failed_id
    assert retried["retried_from_run_id"] == failed_id
    assert retried["state"] == "SUCCEEDED"


def test_corrupt_succeeded_stage_is_not_reused_and_resume_publishes_new_artifact(tmp_path, capsys, monkeypatch):
    from dataforge_workbench.artifacts.local import LocalArtifactStore
    from dataforge_workbench.cli import single_node
    from dataforge_workbench.state import SQLiteSourceStateRepository

    workspace = tmp_path / "workspace"
    source = tmp_path / "sample.txt"
    source.write_text("A corruption recovery paragraph.\n", encoding="utf-8")
    _init(capsys, workspace)
    actual = single_node._run_stage
    raised = False

    def interrupt_after_first_stage(*args, **kwargs):
        nonlocal raised
        outputs = actual(*args, **kwargs)
        if not raised:
            raised = True
            raise SystemExit(75)
        return outputs

    monkeypatch.setattr(single_node, "_run_stage", interrupt_after_first_stage)
    with pytest.raises(SystemExit):
        main(["run", "--workspace", str(workspace), "--source", str(source), "--profile", "text", "--json"])
    monkeypatch.setattr(single_node, "_run_stage", actual)
    state_path = workspace / "state" / "dataforge.sqlite"
    store = LocalArtifactStore(workspace / "artifacts", create=False)
    with SQLiteSourceStateRepository(state_path) as state:
        run_id = state._connection.execute("SELECT run_id FROM runs WHERE state='RUNNING'").fetchone()["run_id"]
        execution = state.latest_stage_execution(run_id, 0)
        old_ref = state.get_stage_outputs(execution.stage_execution_id)[0]
        old_path = store._path_for_id(old_ref.artifact_id)
        old_path.write_bytes(b"corrupted bytes")

    resumed = _call(capsys, "resume", "--workspace", str(workspace), "--run", run_id)["data"]
    assert resumed["state"] == "SUCCEEDED"
    with SQLiteSourceStateRepository(state_path) as state:
        executions = state.list_stage_executions(run_id)
        parse_attempts = [item for item in executions if item.stage_index == 0]
        assert len(parse_attempts) == 2
        new_ref = state.get_stage_outputs(parse_attempts[-1].stage_execution_id)[0]
        assert new_ref.artifact_id != old_ref.artifact_id
        assert store.hash(new_ref) == new_ref.content_hash
    assert old_path.read_bytes() == b"corrupted bytes"


def test_runtime_missing_and_profile_mismatch_fail_before_state_mutation(tmp_path, capsys, monkeypatch):
    from dataforge_workbench.cli import single_node
    from dataforge_workbench.diagnostics.catalog import make_finding
    from dataforge_workbench.state import SQLiteSourceStateRepository

    workspace = tmp_path / "workspace"
    source = tmp_path / "sample.txt"
    source.write_text("A local readiness paragraph.\n", encoding="utf-8")
    _init(capsys, workspace)

    document_source = tmp_path / "missing-runtime.pdf"
    document_source.write_bytes(b"%PDF-1.4\ntext layer\n")
    monkeypatch.setattr(
        "dataforge_workbench.diagnostics.documents.document_doctor",
        lambda **_kwargs: ({}, (make_finding("DF231"),)),
    )
    for profile_args, path, code in (
        (("--profile", "media"), source, "DF211"),
        (("--profile", "text", "--teacher", "nllb"), source, "DF350"),
        (("--profile", "document"), document_source, "DF231"),
    ):
        response = _call(
            capsys, "run", "--workspace", str(workspace), "--source", str(path),
            *profile_args, expected=1,
        )
        assert any(item["code"] == code for item in response["findings"])
    with SQLiteSourceStateRepository(workspace / "state" / "dataforge.sqlite") as state:
        assert state._connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        assert state.source_materialization_rows() == []

    original = single_node._run_stage
    interrupted = False

    def interrupt_after_first_stage(*args, **kwargs):
        nonlocal interrupted
        outputs = original(*args, **kwargs)
        if not interrupted:
            interrupted = True
            raise SystemExit(75)
        return outputs

    monkeypatch.setattr(single_node, "_run_stage", interrupt_after_first_stage)
    with pytest.raises(SystemExit):
        main(["run", "--workspace", str(workspace), "--source", str(source), "--profile", "text", "--json"])
    monkeypatch.setattr(single_node, "_run_stage", original)
    with SQLiteSourceStateRepository(workspace / "state" / "dataforge.sqlite") as state:
        run_id = state._connection.execute("SELECT run_id FROM runs WHERE state='RUNNING'").fetchone()["run_id"]
        before = len(state.list_stage_executions(run_id))
    mismatch = _call(
        capsys, "resume", "--workspace", str(workspace), "--run", run_id,
        "--profile", "subtitle", expected=1,
    )
    assert not mismatch["ok"]
    signature_mismatch = _call(
        capsys, "resume", "--workspace", str(workspace), "--run", run_id,
        "--document-policy", "docling", expected=1,
    )
    assert not signature_mismatch["ok"]
    with SQLiteSourceStateRepository(workspace / "state" / "dataforge.sqlite") as state:
        assert state.get_run(run_id).state.value == "RUNNING"
        assert len(state.list_stage_executions(run_id)) == before


def test_corrupt_published_dataset_is_reported_and_not_exported(tmp_path, capsys):
    from dataforge_workbench.artifacts.local import LocalArtifactStore
    from dataforge_workbench.state import SQLiteSourceStateRepository

    workspace = tmp_path / "workspace"
    source = tmp_path / "sample.txt"
    source.write_text("A dataset integrity paragraph.\n", encoding="utf-8")
    _init(capsys, workspace)
    run = _call(
        capsys, "run", "--workspace", str(workspace), "--source", str(source),
        "--profile", "text",
    )["data"]
    store = LocalArtifactStore(workspace / "artifacts", create=False)
    with SQLiteSourceStateRepository(workspace / "state" / "dataforge.sqlite") as state:
        executions = state.list_stage_executions(run["run_id"])
        export_stage = max(
            (item for item in executions if item.stage_class == "dataforge.datasets.DatasetExportStage"),
            key=lambda item: item.attempt,
        )
        output = state.get_stage_outputs(export_stage.stage_execution_id)[0]
        store._path_for_id(output.artifact_id).write_bytes(b"tampered export bytes")

    verified = _call(capsys, "verify", "--workspace", str(workspace), "--run", run["run_id"], expected=1)
    assert not verified["ok"]
    assert any(finding["code"] in {"DF011", "DF012", "DF015"} for finding in verified["findings"])
    destination = tmp_path / "must-not-export"
    failed_export = _call(
        capsys, "export", "--workspace", str(workspace), "--run", run["run_id"],
        "--output", str(destination), expected=1,
    )
    assert not failed_export["ok"]
    assert not destination.exists()


def test_optional_doctors_remain_callable_from_a_core_workspace(tmp_path, capsys):
    from dataforge_workbench.documents import DoclingBackend, UnstructuredBackend

    workspace = tmp_path / "workspace"
    _init(capsys, workspace)
    rich_backend = DoclingBackend().is_available() or UnstructuredBackend().is_available()
    documents = _call(
        capsys, "doctor", "--workspace", str(workspace), "--documents",
        expected=0 if rich_backend else 1,
    )
    media = _call(capsys, "doctor", "--workspace", str(workspace), "--media", expected=1)
    teachers = _call(capsys, "doctor", "--workspace", str(workspace), "--teachers")
    if not rich_backend:
        assert any(item["code"] == "DF231" for item in documents["findings"])
    assert any(item["code"] in {"DF210", "DF211"} for item in media["findings"])
    assert teachers["ok"]


@pytest.mark.parametrize("command", ["init", "run", "resume", "retry", "export"])
@pytest.mark.parametrize("placement", ["global", "subcommand"])
def test_workflow_parser_preserves_explicit_storage_overrides(command, placement, tmp_path):
    from dataforge_workbench.cli.main import _build_parser

    state_db = str(tmp_path / "custom.sqlite")
    artifact_root = str(tmp_path / "custom-artifacts")
    overrides = ["--state-db", state_db, "--artifact-root", artifact_root]
    args = [command, "--workspace", str(tmp_path / "ws")]
    if command == "run":
        args += ["--source", str(tmp_path / "source.txt"), "--profile", "text"]
    elif command in {"resume", "retry", "export"}:
        args += ["--run", "run"]
        if command == "export":
            args += ["--output", str(tmp_path / "out")]
    parsed = _build_parser().parse_args(overrides + args if placement == "global" else args + overrides)
    assert parsed.state_db == state_db
    assert parsed.artifact_root == artifact_root


def test_notification_failure_preserves_successful_workflow_result(tmp_path, monkeypatch, capsys):
    from dataforge_workbench.cli import live_client

    def failed_notification(*args, **kwargs):
        raise RuntimeError("notification failed")

    monkeypatch.setattr(live_client, "notify_live_best_effort", failed_notification)
    workspace = tmp_path / "ws"
    result = _init(capsys, workspace)
    assert result["ok"] is True
    assert (workspace / "state" / "dataforge.sqlite").is_file()


def test_human_output_includes_run_manifest_and_export_destination(capsys):
    from dataforge_workbench.cli.render import render_human
    from dataforge_workbench.diagnostics.report import DiagnosticReport
    rendered = render_human(DiagnosticReport.build("export", data={
        "run_id": "run:fixture", "manifest_artifact_id": "manifest:fixture", "destination": "/tmp/export-fixture",
    }))
    assert "run:fixture" in rendered
    assert "manifest:fixture" in rendered
    assert "/tmp/export-fixture" in rendered


@pytest.mark.parametrize("payload", ["{broken", "[1]"])
def test_malformed_live_rpc_json_returns_usage_error_and_hint(payload, capsys):
    from dataforge_workbench.cli.main import main
    assert main(["live", "rpc", "health.ping", payload]) == 2
    response = json.loads(capsys.readouterr().out)
    assert response["ok"] is False
    assert "JSON" in response["hint"]
