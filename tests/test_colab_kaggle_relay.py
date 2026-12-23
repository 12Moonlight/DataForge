"""Tests for cross-provider Colab <-> Kaggle checkpoint digest portability & provenance."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

import pytest

from dataforge_workbench.studio.checkpoint_manifest import (
    build_checkpoint_manifest,
    verify_checkpoint_manifest,
    write_checkpoint_manifest,
)
from dataforge_workbench.studio.finetune import FinetuneJobConfig, normalize_text_training_settings
from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.training_config import ProTrainingConfig


def test_effective_settings_digest_invariant_across_provider_and_resume() -> None:
    with tempfile.TemporaryDirectory() as td:
        ds = Path(td) / "train.jsonl"
        ds.write_text('{"text":"hello world"}\n', encoding="utf-8")
        pro = ProTrainingConfig(seed=42, lr_scheduler_type="cosine")
        leg1 = FinetuneJobConfig(
            sft_jsonl_path=str(ds),
            base_model="Qwen/Qwen2.5-0.5B-Instruct",
            output_name="run1",
            resume_from_checkpoint=None,
            pro_config=pro,
        )
        leg2 = FinetuneJobConfig(
            sft_jsonl_path=str(ds),
            base_model="Qwen/Qwen2.5-0.5B-Instruct",
            output_name="run2",
            resume_from_checkpoint="/kaggle/input/dataforge-studio-stage/resume_ckpt",
            pro_config=pro,
        )
        p1 = normalize_text_training_settings(leg1, execution_mode="colab_api", dataset_source_path=ds)
        p2 = normalize_text_training_settings(leg2, execution_mode="kaggle_api", dataset_source_path=ds)
        assert p1["effective_settings_digest"] == p2["effective_settings_digest"]
        assert p1["dataset_sha256"] == p2["dataset_sha256"]


def test_remote_checkpoint_provenance_does_not_launder_to_local_verified() -> None:
    with tempfile.TemporaryDirectory() as td:
        ckpt = Path(td) / "checkpoint-10"
        ckpt.mkdir()
        (ckpt / "adapter_config.json").write_text('{"r": 16}', encoding="utf-8")
        ds_sha = "sha256:" + hashlib.sha256(b"data").hexdigest()
        manifest = build_checkpoint_manifest(
            ckpt,
            step=10,
            recipe_id="text.causal.v1",
            plan_digest="sha256:" + "1" * 64,
            dataset_digest=ds_sha,
            effective_settings_digest="sha256:" + "2" * 64,
            base_model="Qwen/Qwen2.5-0.5B-Instruct",
            model_revision="rev1",
            provenance_trust="remote_self_reported",
        )
        write_checkpoint_manifest(ckpt, manifest)
        verified = verify_checkpoint_manifest(
            ckpt,
            expected_base_model="Qwen/Qwen2.5-0.5B-Instruct",
            expected_model_revision="rev1",
            expected_dataset_digest=ds_sha,
            require_local_verification=True,
        )
        assert verified.provenance_trust == "remote_digest_verified"
        with pytest.raises(StudioError, match="model_revision mismatch"):
            verify_checkpoint_manifest(ckpt, expected_model_revision="rev2")


def test_extract_emitted_artifact_targets_includes_checkpoint_zip() -> None:
    from dataforge_workbench.studio.telemetry import extract_emitted_artifact_targets

    targets, meta = extract_emitted_artifact_targets([
        {
            "stage": "checkpoint_flushed",
            "step": 40,
            "checkpoint_zip_path": "/kaggle/working/checkpoint_latest.zip",
            "checkpoint_zip_bytes": 1234,
            "checkpoint_zip_sha256": "a" * 64,
        }
    ])
    assert ("checkpoint_zip_path", "/kaggle/working/checkpoint_latest.zip") in targets
    assert meta["artifact_metadata"]["checkpoint_zip_path"]["size_bytes"] == 1234
    assert meta["artifact_metadata"]["checkpoint_zip_path"]["sha256"] == "a" * 64
