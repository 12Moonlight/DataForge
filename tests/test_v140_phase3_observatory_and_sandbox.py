"""Phase 3 (v1.4.0-rc) tests: Observatory (DF-064), Causal 3-arm (DF-065), OS sandboxes."""

from __future__ import annotations

from pathlib import Path

import pytest

from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.observatory import (
    compile_nnsight_trace_plan,
    evaluate_causal_patching_3arm,
    hash_checkpoint_shards,
    verify_zero_mutation,
)
from dataforge_workbench.studio.runner_sandbox import (
    SANDBOX_PROFILE_SCHEMA,
    build_sandbox_launch_spec,
)

_PINNED_SHA = "a" * 40


def test_observatory_zero_mutation_and_opt_in_guard(tmp_path: Path) -> None:
    ckpt = tmp_path / "ckpt"
    ckpt.mkdir()
    shard = ckpt / "model-00001-of-00001.safetensors"
    shard.write_bytes(b"safetensors-payload-v1")

    before = hash_checkpoint_shards(ckpt)
    after_same = hash_checkpoint_shards(ckpt)
    res = verify_zero_mutation(before, after_same)
    assert res["status"] == "ZERO_MUTATION_VERIFIED"
    assert res["shard_count"] == 1

    # 1-byte mutation triggers CORRUPTED_STATE fail-closed.
    shard.write_bytes(b"safetensors-payload-v2")
    after_mutated = hash_checkpoint_shards(ckpt)
    with pytest.raises(StudioError, match="CORRUPTED_STATE"):
        verify_zero_mutation(before, after_mutated)

    with pytest.raises(StudioError):
        compile_nnsight_trace_plan(
            model_id="org/small-lm",
            model_revision=_PINNED_SHA,
            target_modules=["model.layers.0"],
            trace_output_path="trace.npz",
            allow_experimental=False,
        )

    plan = compile_nnsight_trace_plan(
        model_id="org/small-lm",
        model_revision=_PINNED_SHA,
        target_modules=["model.layers.0"],
        trace_output_path="trace.npz",
        allow_experimental=True,
    )
    assert plan["read_only"] is True
    assert plan["requires_grad"] is False
    assert plan["trust_remote_code"] is False


def test_causal_patching_3arm_validation_and_caveat() -> None:
    clean = [1.0] * 10
    corrupted = [0.0] * 10
    patched = [0.8] * 10
    neg_ok = [0.01] * 10
    neg_noisy = [0.3] * 10

    ok = evaluate_causal_patching_3arm(
        clean, corrupted, patched, neg_ok, model_revision=_PINNED_SHA, seed=42
    )
    assert ok["status"] == "COMPARABLE"
    assert abs(ok["recovery_ratio"] - 0.8) < 1e-6
    assert "scientific_caveat" in ok and ok["scientific_caveat"]

    noisy = evaluate_causal_patching_3arm(
        clean, corrupted, patched, neg_noisy, model_revision=_PINNED_SHA, seed=42
    )
    assert noisy["status"] == "INCONCLUSIVE"

    with pytest.raises(StudioError):
        evaluate_causal_patching_3arm(
            clean, corrupted, patched, None, model_revision=_PINNED_SHA, seed=42
        )

    with pytest.raises(StudioError):
        evaluate_causal_patching_3arm(
            clean, corrupted, patched, neg_ok, model_revision="main", seed=42
        )


def test_runner_sandbox_specs_across_three_oses(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    venv = tmp_path / "venv"
    cmd = ("python", "-m", "runner")

    darwin = build_sandbox_launch_spec("darwin", workspace_dir=ws, venv_dir=venv, command=cmd, allow_network=False)
    assert darwin.schema_version == SANDBOX_PROFILE_SCHEMA
    assert darwin.mechanism == "seatbelt"
    assert darwin.argv[0] == "sandbox-exec"
    assert "(deny network*)" in darwin.profile_text

    linux = build_sandbox_launch_spec("linux", workspace_dir=ws, venv_dir=venv, command=cmd, allow_network=False)
    assert linux.mechanism == "landlock_unshare"
    assert "--net" in linux.argv

    win = build_sandbox_launch_spec("win32", workspace_dir=ws, venv_dir=venv, command=cmd, allow_network=False)
    assert win.mechanism == "job_object"
    assert "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE" in win.teardown_flags

    with pytest.raises(StudioError):
        build_sandbox_launch_spec("plan9", workspace_dir=ws, venv_dir=venv, command=cmd)
