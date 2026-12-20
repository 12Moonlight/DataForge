"""Phase 1 (v1.4.0-alpha) foundation tests: migration, registry, surgery policy, runner protocol, xray."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from pathlib import Path

import pytest

from dataforge_workbench.impact.xray import _super_weight_warning
from dataforge_workbench.state.repository import SQLiteStateRepository
from dataforge_workbench.studio.bundles import STUDIO_MIGRATIONS_DIR, VALID_BUNDLE_MODALITIES
from dataforge_workbench.studio.capability_registry import (
    CAPABILITY_REGISTRY_SCHEMA,
    HardwareProfile,
    build_default_capability_registry,
    validate_license_policy,
)
from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.runner_protocol import (
    MAX_IPC_FRAME_BYTES,
    RUNNER_PROTOCOL_VERSION,
    atomic_write_json,
    build_isolated_runner_env,
    decode_jsonl_frame,
    encode_jsonl_frame,
)
from dataforge_workbench.studio.surgery_policy import (
    check_tensor_surgery_allowed,
)


def _apply_migrations(db_path: Path, migrations_dir: Path) -> None:
    repo = SQLiteStateRepository(db_path, migrations_dir=migrations_dir)
    repo.close()


def test_migration_0004_expands_modalities_safely_with_foreign_keys(tmp_path: Path) -> None:
    old_dir = tmp_path / "migrations_v1"
    old_dir.mkdir()
    for name in (
        "0001_multimodal_bundles.sql",
        "0002_bundle_2pc_state.sql",
        "0003_multimodal_lineage.sql",
    ):
        shutil.copy2(STUDIO_MIGRATIONS_DIR / name, old_dir / name)

    db_path = tmp_path / "studio.db"
    _apply_migrations(db_path, old_dir)

    digest = "sha256:" + "a" * 64
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            """
            INSERT INTO multimodal_assets (asset_digest, artifact_id, media_type, byte_size, created_at)
            VALUES (?, 'art-1', 'text/plain', 12, '2026-12-20T00:00:00Z')
            """,
            (digest,),
        )
        for idx, modality in enumerate(("text", "vlm", "audio_stt")):
            conn.execute(
                """
                INSERT INTO multimodal_bundles (
                    bundle_id, schema_version, modality, bundle_digest,
                    manifest_artifact_id, shard_count, sample_count, total_asset_bytes, created_at
                ) VALUES (?, 'dataforge.multimodal.bundle.v1', ?, ?, 'm-1', 1, 1, 12, '2026-12-20T00:00:00Z')
                """,
                (f"b-{idx}", modality, f"sha256:{str(idx) * 64}"),
            )
            conn.execute(
                """
                INSERT INTO multimodal_bundle_assets (bundle_id, asset_digest, rel_path, split, split_group)
                VALUES (?, ?, ?, 'train', 'g0')
                """,
                (f"b-{idx}", digest, f"item-{idx}.txt"),
            )
        conn.commit()

    # Apply 0004 via SQLiteStateRepository (BEGIN EXCLUSIVE + PRAGMA foreign_keys = ON).
    _apply_migrations(db_path, STUDIO_MIGRATIONS_DIR)

    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM multimodal_bundles").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM multimodal_bundle_assets").fetchone()[0] == 3

        new_modalities = ("embedding", "audio_tts", "image_diffusion", "video_qa", "video_diffusion")
        for idx, modality in enumerate(new_modalities, start=10):
            assert modality in VALID_BUNDLE_MODALITIES
            conn.execute(
                """
                INSERT INTO multimodal_bundles (
                    bundle_id, schema_version, modality, bundle_digest,
                    manifest_artifact_id, shard_count, sample_count, total_asset_bytes, created_at
                ) VALUES (?, 'dataforge.multimodal.bundle.v1', ?, ?, 'm-2', 1, 1, 12, '2026-12-20T00:00:00Z')
                """,
                (f"b-{idx}", modality, f"sha256:{hex(idx)[-1] * 64}"),
            )

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO multimodal_bundles (
                    bundle_id, schema_version, modality, bundle_digest,
                    manifest_artifact_id, shard_count, sample_count, total_asset_bytes, created_at
                ) VALUES ('b-bad', 'dataforge.multimodal.bundle.v1', 'invalid_mod', ?, 'm-x', 1, 0, 0, '2026-12-20T00:00:00Z')
                """,
                ("sha256:" + "f" * 64,),
            )

        conn.execute(
            """
            INSERT INTO multimodal_artifact_pointers (
                pointer_id, asset_digest, modality, uri, byte_size, frame_start, frame_end, created_at
            ) VALUES ('ptr-1', ?, 'video_qa', 'file://frames/clip.mp4', 1024, 0, 8, '2026-12-20T00:00:00Z')
            """,
            (digest,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO multimodal_artifact_pointers (
                    pointer_id, asset_digest, modality, uri, byte_size, created_at
                ) VALUES ('ptr-orphan', ?, 'audio_tts', 'file://missing.wav', 10, '2026-12-20T00:00:00Z')
                """,
                ("sha256:" + "9" * 64,),
            )


def test_capability_registry_preflight_and_license_gate() -> None:
    registry = build_default_capability_registry()
    manifest = registry.export_manifest()
    assert manifest["schema_version"] == CAPABILITY_REGISTRY_SCHEMA

    # Honest TTS contract rename (DF-062).
    tts_entry = registry.require("audio.tts_style_adapt.v1")
    assert tts_entry.release_tier == "preview"
    assert registry.get("audio.tts_lora.v1") is None

    # Turing sm_75 rejects bf16 and FlashAttention-2, passes fp16 + sdpa.
    turing = HardwareProfile(backend="cuda", vram_mb=8192, compute_capability=(7, 5), os_name="win32")
    bad_bf16 = registry.evaluate_preflight("llm.rl_grpo.v1", turing, requested_dtype="bf16", requested_attn="sdpa")
    assert not bad_bf16.allowed
    assert any("bf16" in r for r in bad_bf16.reasons)

    bad_fa2 = registry.evaluate_preflight("llm.rl_grpo.v1", turing, requested_dtype="fp16", requested_attn="flash_attention_2")
    assert not bad_fa2.allowed
    assert any("FlashAttention-2" in r for r in bad_fa2.reasons)

    ok_turing = registry.evaluate_preflight("llm.rl_grpo.v1", turing, requested_dtype="fp16", requested_attn="sdpa")
    assert ok_turing.allowed

    # Apple Silicon 16 GB budget cap.
    apple = HardwareProfile(backend="mps", vram_mb=0, unified_memory_mb=16384, os_name="darwin", has_mlx=True)
    too_big = registry.evaluate_preflight("video.vlm_sft_lora.v1", apple, estimated_memory_mb=14000, allow_experimental=True)
    assert not too_big.allowed

    mlx_ok = registry.evaluate_preflight("text.causal.v1", apple, estimated_memory_mb=6000)
    assert mlx_ok.allowed
    assert mlx_ok.effective_backend == "mlx"

    # Experimental requires explicit opt-in; blocked never runs.
    assert not registry.evaluate_preflight("image.diffusers_lora.v1", turing, allow_experimental=False).allowed
    assert registry.evaluate_preflight("image.diffusers_lora.v1", turing, allow_experimental=True).allowed
    assert not registry.evaluate_preflight("image.flux_schnell_12b.blocked", turing, allow_experimental=True).allowed

    # License gate.
    assert not validate_license_policy("AGPL-3.0").allowed
    assert not validate_license_policy("GPL-3.0-or-later").allowed
    assert not validate_license_policy("CC-BY-NC-4.0", commercial_safe=True).allowed
    assert validate_license_policy("CC-BY-NC-4.0", commercial_safe=False).allowed
    assert validate_license_policy("Apache-2.0").allowed


@pytest.mark.parametrize(
    ("tensor_name", "family"),
    [
        ("lm_head.weight", "text_llm"),
        ("model.embed_tokens.weight", "text_llm"),
        ("model.layers.0.self_attn.rotary_emb.inv_freq", "text_llm"),
        ("model.layers.0.input_layernorm.weight", "text_llm"),
        ("multi_modal_projector.linear_1.weight", "vlm"),
        ("vae.decoder.conv_out.weight", "image_diffusion"),
        ("down_blocks.0.attentions.0.transformer_blocks.0.attn2.to_k.weight", "image_diffusion"),
        ("time_embedding.linear_1.weight", "video_diffusion"),
        ("model.encoder.conv1.weight", "whisper_asr"),
        ("vocoder.istft.window", "tts"),
        ("model.decoder.layers.0.encoder_attn.k_proj.weight", "whisper_asr"),
        ("pooler.dense.weight", "embedding"),
    ],
)
def test_surgery_policy_blocks_protected_layers_fail_closed(tensor_name: str, family: str) -> None:
    res = check_tensor_surgery_allowed(tensor_name, model_family=family, operation="merge")
    assert not res.allowed
    assert res.matched_rule is not None


def test_surgery_policy_allows_safe_mlp_targets() -> None:
    res = check_tensor_surgery_allowed(
        "model.layers.4.mlp.down_proj.weight",
        model_family="text_llm",
        operation="merge",
    )
    assert res.allowed
    assert res.matched_rule is None


def test_runner_protocol_jsonl_limits_pointers_atomic_write_and_env(tmp_path: Path) -> None:
    frame = encode_jsonl_frame(
        "job.artifact",
        {
            "artifact_pointer": {
                "uri": "file://stage/out.safetensors",
                "sha256": "sha256:" + "0" * 64,
                "byte_size": 4096,
            }
        },
        job_id="job-123",
    )
    assert len(frame) < MAX_IPC_FRAME_BYTES
    decoded = decode_jsonl_frame(frame)
    assert decoded["protocol"] == RUNNER_PROTOCOL_VERSION
    assert decoded["type"] == "job.artifact"
    assert decoded["job_id"] == "job-123"

    with pytest.raises(StudioError):
        decode_jsonl_frame(b"tqdm 100%|####|\n")

    with pytest.raises(StudioError):
        encode_jsonl_frame("job.log", {"message": "x" * (MAX_IPC_FRAME_BYTES + 16)})

    with pytest.raises(StudioError):
        encode_jsonl_frame("job.metric", {"loss": float("nan")})

    with pytest.raises(StudioError):
        encode_jsonl_frame("job.artifact", {"image_base64": "A" * 20000})

    out_file = tmp_path / "nested" / "receipt.json"
    digest = atomic_write_json(out_file, {"b": 2, "a": 1})
    assert digest == f"sha256:{hashlib.sha256(out_file.read_bytes()).hexdigest()}"

    env = build_isolated_runner_env({"PATH": "/usr/bin"}, log_path=tmp_path / "runner.log", allow_network=False)
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["TQDM_DISABLE"] == "1"
    assert env["HF_HUB_OFFLINE"] == "1"
    assert env["TRANSFORMERS_OFFLINE"] == "1"
    assert env["USE_HUB_KERNELS"] == "NO"


@pytest.mark.parametrize(
    "name",
    [
        "model.layers.2.mlp.down_proj.weight",
        "model.encoder.layers.1.fc2.weight",
        "down_blocks.1.attentions.0.transformer_blocks.0.ff.net.2.weight",
        "transformer.h.3.mlp.c_proj.weight",
    ],
)
def test_xray_super_weight_warning_supports_multimodal_ffn_suffixes(name: str) -> None:
    # 100 elements: 99 zeros + 1 extreme outlier at 10.0 -> z_score > 8.0.
    row = {
        "name": name,
        "shape": [10, 10],
        "numel": 100,
        "nan_count": 0,
        "inf_count": 0,
        "min": 0.0,
        "max": 10.0,
        "mean": 0.1,
        "std": 0.994987,
        "l2_norm": 10.0,
    }
    warning = _super_weight_warning(row)
    assert warning is not None
    assert warning["name"] == name
