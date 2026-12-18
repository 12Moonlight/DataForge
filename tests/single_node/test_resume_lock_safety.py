import json

import pytest

from dataforge_workbench.cli import single_node
from dataforge_workbench.cli.main import main
from dataforge_workbench.executors._coordinator import StageCommitCoordinator
from dataforge_workbench.state import RunLockBusyError, SQLiteSourceStateRepository, run_lock


def test_competing_resume_does_not_fail_or_interrupt_active_workflow(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    source = tmp_path / "source.txt"
    source.write_text("A durable fixture paragraph.")
    assert main(["init", "--workspace", str(workspace), "--json"]) == 0
    execute = single_node._run_stage

    def interrupt(*args, **kwargs):
        execute(*args, **kwargs)
        raise SystemExit(75)

    monkeypatch.setattr(single_node, "_run_stage", interrupt)
    with pytest.raises(SystemExit):
        main(["run", "--workspace", str(workspace), "--source", str(source), "--profile", "text", "--json"])
    monkeypatch.setattr(single_node, "_run_stage", execute)
    capsys.readouterr()
    state_path = workspace / "state" / "dataforge.sqlite"
    with SQLiteSourceStateRepository(state_path) as state:
        run_id = state._connection.execute("SELECT run_id FROM runs WHERE state='RUNNING'").fetchone()["run_id"]
        before = state.list_stage_executions(run_id)
        with run_lock(state_path.parent / "locks", run_id):
            assert main(["resume", "--workspace", str(workspace), "--run", run_id, "--json"]) == 0
        output = json.loads(capsys.readouterr().out)
        assert "DF108" in json.dumps(output)
        assert output["data"]["state"] == "RUNNING"
        assert state.get_run(run_id).state.value == "RUNNING"
        assert state.list_stage_executions(run_id) == before


def test_m11_busy_resume_preserves_active_run(tmp_path, monkeypatch):
    single_node.init_workspace(tmp_path)
    state_path = tmp_path / "state" / "dataforge.sqlite"
    with SQLiteSourceStateRepository(state_path) as state:
        state.create_run("fixture-m11", "fixture-pipeline")

    def busy(**kwargs):
        with run_lock(state_path.parent / "locks", "fixture-m11"):
            pytest.fail("must not acquire active run lock")

    monkeypatch.setattr(single_node, "_execute_m11_profile", busy)
    with run_lock(state_path.parent / "locks", "fixture-m11"):
        with pytest.raises(single_node.RunExecutionFailure) as exc:
            single_node._run_m11_identity(
                workspace=tmp_path, state_db=None, artifact_root=None, run_id="fixture-m11",
                payload={}, pipeline_name="fixture-pipeline", create=False,
            )
    assert exc.value.diagnostic_code == "DF108"
    with SQLiteSourceStateRepository(state_path) as state:
        assert state.get_run("fixture-m11").state.value == "RUNNING"


def test_coordinator_busy_resume_does_not_interrupt_active_stage(tmp_path):
    from dataforge_workbench.artifacts.local import LocalArtifactStore
    from dataforge_workbench.executors._coordinator import StagePlan

    with SQLiteSourceStateRepository(tmp_path / "state.sqlite") as state:
        state.create_run("fixture", "pipeline")
        coordinator = StageCommitCoordinator(state, LocalArtifactStore(tmp_path / "artifacts"))
        plan = StagePlan(0, "fixture", "1", "1", "signature", ())
        stage = coordinator.begin_stage("fixture", plan)
        with coordinator.acquire_run("fixture"):
            with pytest.raises(RunLockBusyError):
                coordinator.prepare_resume("fixture", "pipeline", (plan,))
        assert state.get_stage_execution(stage.stage_execution_id).state.value == "RUNNING"
