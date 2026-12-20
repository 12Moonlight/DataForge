"""Tests for Wave 2 Labs & Architecture Core (DF-052..059)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from dataforge_workbench.labs import (
    ENTITY_TABLES,
    STAGES,
    AdapterSpec,
    AutoRepairEngine,
    BudgetCap,
    BudgetOptimizer,
    CycleDetectedError,
    ExperimentEditor,
    IntelligenceLabSession,
    ModelGitStore,
    NodeGraph,
    compose_adapters,
    execute_merge_preview_on_copy,
    preview_mergekit_plan,
)


def test_df052_intelligence_lab_7_stage_loop_and_checkpoints() -> None:
    session = IntelligenceLabSession("sess-1", "Fix JSON preamble regression")
    assert session.current_stage() == "observe"

    with pytest.raises(ValueError, match="before 'observe'"):
        session.record_stage("diagnose", "Too early")

    session.record_stage("observe", "Found preamble prose", {"rate": 0.4})
    session.record_stage("diagnose", "System prompt missing JSON rule", {"cause": "config"})
    session.record_stage("hypothesize", "Strict prompt fixes formatting")
    session.record_stage("plan", "Run replay on held-out split", {"split": "eval"})

    with pytest.raises(PermissionError, match="checkpoint 'plan'"):
        session.record_stage("run", "Execute replay")

    session.approve("plan", "reviewer")
    session.record_stage("run", "Replay finished", {"json_rate": 1.0})
    session.record_stage("verify", "Zero regression on VI chat", {"vi_score": 0.9})
    session.record_stage("propose", "Ship config change")
    assert not session.is_complete()

    session.approve("propose", "reviewer")
    assert session.is_complete()
    trace = session.export_trace()
    assert tuple(trace["stages"]) == STAGES
    assert trace["complete"] is True
    assert trace["records"]["plan"]["approved_by"] == "reviewer"


def test_df053_auto_repair_isolated_copy_regression_gate_and_undo(tmp_path: Path) -> None:
    active = tmp_path / "active_model.bin"
    active.write_bytes(b"original-weights-v1")
    orig_sha = hashlib.sha256(active.read_bytes()).hexdigest()

    engine = AutoRepairEngine(tmp_path / "repairs")

    # Regressing repair cannot be promoted and never mutates active file.
    bad = engine.propose_repair(
        "r-bad",
        active,
        repair_fn=lambda path: path.write_bytes(b"bad-weights"),
        regression_check_fn=lambda _orig, _cand: {
            "baseline_score": 0.85,
            "candidate_score": 0.70,
            "protected_checks_passed": True,
        },
    )
    assert bad.regression_detected is True
    assert hashlib.sha256(active.read_bytes()).hexdigest() == orig_sha
    with pytest.raises(ValueError, match="regression"):
        engine.promote("r-bad", confirm=True)

    # Good repair requires explicit confirm=True and supports lossless undo.
    good = engine.propose_repair(
        "r-good",
        active,
        repair_fn=lambda path: path.write_bytes(b"repaired-weights-v2"),
        regression_check_fn=lambda _orig, _cand: {
            "baseline_score": 0.85,
            "candidate_score": 0.92,
            "protected_checks_passed": True,
        },
    )
    assert good.regression_detected is False
    with pytest.raises(PermissionError, match="confirm=True"):
        engine.promote("r-good", confirm=False)

    promoted = engine.promote("r-good", confirm=True)
    assert promoted["promoted"] is True
    assert active.read_bytes() == b"repaired-weights-v2"

    undone = engine.undo("r-good")
    assert undone["restored"] is True
    assert undone["restored_sha256"] == orig_sha
    assert active.read_bytes() == b"original-weights-v1"


def test_df054_budget_optimizer_caps_and_history_export(tmp_path: Path) -> None:
    candidates = [{"lr": 1e-4}, {"lr": 2e-4}, {"lr": 3e-4}, {"lr": 4e-4}]
    opt_trials = BudgetOptimizer(BudgetCap(max_wall_seconds=100.0, max_memory_mb=16000.0, max_trials=2))
    res_trials = opt_trials.run(
        candidates,
        lambda c: {"score": c["lr"] * 1000, "peak_memory_mb": 4000.0},
        clock_fn=lambda: 0.0,
    )
    assert res_trials["stop_reason"] == "max_trials"
    assert res_trials["trials_run"] == 2
    assert res_trials["best_trial"]["candidate"] == {"lr": 2e-4}

    out_path = opt_trials.export_history(tmp_path / "budget_history.json")
    assert out_path.is_file()

    ticks = iter([0.0, 0.0, 6.0])
    opt_time = BudgetOptimizer(BudgetCap(max_wall_seconds=5.0, max_memory_mb=16000.0, max_trials=10))
    res_time = opt_time.run(
        candidates,
        lambda _c: {"score": 0.5, "peak_memory_mb": 1000.0},
        clock_fn=lambda: next(ticks),
    )
    assert res_time["stop_reason"] == "max_wall_seconds"

    opt_mem = BudgetOptimizer(BudgetCap(max_wall_seconds=100.0, max_memory_mb=2000.0, max_trials=10))
    res_mem = opt_mem.run(
        candidates,
        lambda _c: {"score": 0.9, "peak_memory_mb": 3500.0},
        clock_fn=lambda: 0.0,
    )
    assert res_mem["stop_reason"] == "max_memory_mb"
    assert res_mem["best_trial"] is None


def test_df055_experiment_editor_branching_undo_redo_and_reload(tmp_path: Path) -> None:
    editor = ExperimentEditor({"lr": 1e-4, "lora_r": 16})
    editor.push_tweak({"lr": 2e-4})
    editor.create_branch("exp-a")
    editor.checkout("exp-a")
    editor.push_tweak({"lora_r": 32})
    editor.push_tweak({"dropout": 0.05})

    state_after_two = editor.branch_snapshot("exp-a")
    assert editor.undo(2) == {"lr": 2e-4, "lora_r": 16}
    assert editor.redo(2) == state_after_two["params"]

    editor.checkout("main")
    assert editor.branch_snapshot("main")["params"] == {"lr": 2e-4, "lora_r": 16}

    saved = editor.save(tmp_path / "editor_state.json")
    reloaded = ExperimentEditor.load(saved)
    assert reloaded.branch_snapshot("main")["digest"] == editor.branch_snapshot("main")["digest"]
    assert reloaded.branch_snapshot("exp-a")["digest"] == editor.branch_snapshot("exp-a")["digest"]


def test_df056_multi_adapter_compatibility_provenance_and_repro(tmp_path: Path) -> None:
    src = tmp_path / "base.bin"
    src.write_bytes(b"base-tensor-data")
    src_sha = hashlib.sha256(src.read_bytes()).hexdigest()

    a1 = AdapterSpec("ad-b", "qwen3-4b", 16, ("q_proj", "v_proj"), 0.8, "a" * 64, 4.0)
    a2 = AdapterSpec("ad-a", "qwen3-4b", 8, ("o_proj",), 0.5, "b" * 64, 4.0)

    r1 = compose_adapters([a1, a2], work_dir=tmp_path / "run1", source_artifact=src)
    r2 = compose_adapters([a2, a1], work_dir=tmp_path / "run2", source_artifact=src)
    assert r1["composition_digest"] == r2["composition_digest"]
    assert [a["adapter_id"] for a in r1["adapters"]] == ["ad-a", "ad-b"]
    assert r1["source_mutated"] is False
    assert hashlib.sha256(src.read_bytes()).hexdigest() == src_sha

    mismatch = AdapterSpec("ad-x", "llama-8b", 16, ("q_proj",), 1.0, "c" * 64, 8.0)
    with pytest.raises(ValueError, match="Incompatible base_model"):
        compose_adapters([a1, mismatch], work_dir=tmp_path / "run3", source_artifact=src)


def test_df057_mergekit_preview_license_audit_and_copy_merge(tmp_path: Path) -> None:
    bad_cfg = {
        "merge_method": "slerp",
        "dtype": "bfloat16",
        "models": [
            {"model_id": "org/a-4b", "params_b": 4.0, "license": "apache-2.0", "weight": 0.5},
            {"model_id": "org/b-4b", "params_b": 4.0, "license": "GPL-3.0", "weight": 0.5},
        ],
    }
    bad_plan = preview_mergekit_plan(bad_cfg)
    assert bad_plan["license_audit_passed"] is False
    with pytest.raises(PermissionError, match="license audit"):
        execute_merge_preview_on_copy(bad_cfg, source_files={}, output_dir=tmp_path / "bad")

    over_cfg = {
        "models": [
            {"model_id": "org/a", "params_b": 40.0, "license": "mit"},
            {"model_id": "org/b", "params_b": 40.0, "license": "mit"},
        ]
    }
    with pytest.raises(ValueError, match="70.0B"):
        preview_mergekit_plan(over_cfg)

    m1 = tmp_path / "m1.bin"
    m2 = tmp_path / "m2.bin"
    m1.write_bytes(b"model-1")
    m2.write_bytes(b"model-2")
    good_cfg = {
        "merge_method": "linear",
        "dtype": "bfloat16",
        "models": [
            {"model_id": "org/a-4b", "params_b": 4.0, "license": "apache-2.0", "weight": 0.6},
            {"model_id": "org/b-4b", "params_b": 4.0, "license": "mit", "weight": 0.4},
        ],
    }
    report = execute_merge_preview_on_copy(
        good_cfg,
        source_files={"org/a-4b": m1, "org/b-4b": m2},
        output_dir=tmp_path / "merge_out",
    )
    assert report["license_audit_passed"] is True
    assert report["source_mutated"] is False
    assert Path(report["yaml_path"]).is_file()
    assert report["estimated_ram_gb"] > report["estimated_disk_gb"]


def test_df058_node_graph_save_load_replay_and_cycle_rejection(tmp_path: Path) -> None:
    graph = NodeGraph()
    graph.add_node("n1", "add", {"delta": 2})
    graph.add_node("n2", "mul", {"factor": 3})
    graph.add_node("n3", "add", {"delta": 5})
    graph.add_edge("n1", "n2")
    graph.add_edge("n2", "n3")

    saved = graph.save(tmp_path / "dag.json")
    loaded = NodeGraph.load(saved)
    result = loaded.replay(
        {
            "add": lambda x, cfg: x + cfg["delta"],
            "mul": lambda x, cfg: x * cfg["factor"],
        },
        initial_input=4,
    )
    assert result["order"] == ["n1", "n2", "n3"]
    assert result["outputs"]["n3"] == 23

    cyclic = NodeGraph()
    cyclic.add_node("a", "noop")
    cyclic.add_node("b", "noop")
    cyclic.add_edge("a", "b")
    cyclic.add_edge("b", "a")
    with pytest.raises(CycleDetectedError) as exc_info:
        cyclic.topological_order()
    assert exc_info.value.cycle[0] == exc_info.value.cycle[-1]


def test_df059_model_git_9_entities_provenance_and_lossless_undo(tmp_path: Path) -> None:
    with ModelGitStore(tmp_path / "model_git.sqlite") as store:
        assert tuple(sorted(ENTITY_TABLES)) == tuple(store.list_tables())
        assert len(store.list_tables()) == 9

        store.register_model("m1", "Qwen3-4B", "Qwen/Qwen3-4B", params_b=4.0, license_id="apache-2.0")
        store.register_dataset("d1", "vi-sft", "d" * 64, row_count=200)
        store.register_run("r1", "m1", dataset_id="d1", config={"lora_r": 16})
        store.register_artifact("a1", run_id="r1", kind="adapter", sha256="e" * 64, size_bytes=1024)

        c1 = store.commit("main", model_id="m1", dataset_id="d1", run_id="r1", artifact_id="a1", message="baseline")
        store.record_evaluation("e1", c1, "json_valid", 0.90)
        store.create_tag("v1-base", c1)

        c2 = store.commit("main", model_id="m1", dataset_id="d1", run_id="r1", artifact_id="a1", message="candidate")
        store.record_evaluation("e2", c2, "json_valid", 0.85)
        store.record_merge("mg1", c2, [c1], "linear")

        assert store.checkout("v1-base")["commit_id"] == c1
        chain = store.trace_provenance(c2)
        assert [c["commit_id"] for c in chain] == [c2, c1]
        assert chain[1]["evaluations"][0]["metric_value"] == 0.90

        c_revert = store.undo_last_commit("main")
        assert store.checkout("main")["reverted_from_commit_id"] == c2
        # Lossless: both c1, c2, and revert commit remain in history.
        assert store.commit_count() == 3
        assert store.checkout(c_revert)["message"] == f"revert {c2}"
