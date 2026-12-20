"""Phase 2 (v1.4.0-beta) tests: multimodal recipes, eval/anti-gaming, and labs bridge."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from dataforge_workbench.impact.multimodal_eval import (
    evaluate_diffusion_proxy,
    evaluate_embedding_retrieval,
    evaluate_grpo_anti_gaming,
    evaluate_tts_roundtrip,
    evaluate_video_qa_temporal,
)
from dataforge_workbench.labs import (
    AdapterSpec,
    IntelligenceLabSession,
    NodeGraph,
    compile_node_graph_recipes,
    gate_intelligence_stage,
    verify_adapter_composition_policy,
)
from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.recipes import RecipeCapabilities, build_default_recipe_registry


def _cuda_caps() -> RecipeCapabilities:
    return RecipeCapabilities(execution_mode="local", has_cuda=True)


def test_default_recipe_registry_compiles_all_v140_multimodal_recipes() -> None:
    registry = build_default_recipe_registry()
    caps = _cuda_caps()
    bundle = {"bundle_id": "b-test", "bundle_digest": "sha256:" + "a" * 64}

    dora_plan = registry.compile(
        task="text_dora_rslora",
        model_family="text_llm",
        bundle=bundle,
        capabilities=caps,
        options={"compute_capability": (7, 5), "vram_mb": 8192},
    )
    assert dora_plan.recipe_id == "llm.sft_dora_rslora.v1"
    assert "TRUST_REMOTE_CODE = False" in dora_plan.script_text
    assert "USE_SAFETENSORS = True" in dora_plan.script_text

    grpo_plan = registry.compile(
        task="text_grpo",
        model_family="text_llm",
        bundle=bundle,
        capabilities=caps,
        options={"compute_capability": (7, 5), "vram_mb": 8192},
    )
    assert grpo_plan.options["recommended_scale"] == "0.5B-1B"
    assert grpo_plan.options["fp32_logprob_ratio_guard"] is True
    assert grpo_plan.options["nan_fail_fast_rollback"] is True

    # GRPO rejects bf16 on Turing sm_75.
    with pytest.raises(StudioError):
        registry.compile(
            task="text_grpo",
            model_family="text_llm",
            bundle=bundle,
            capabilities=caps,
            options={"compute_capability": (7, 5), "vram_mb": 8192, "dtype": "bf16"},
        )

    # DF-060 Embedding requires GradCache.
    emb_plan = registry.compile(
        task="embedding_contrastive",
        model_family="embedding",
        bundle=bundle,
        capabilities=caps,
        options={"vram_mb": 8192, "grad_cache": True},
    )
    assert emb_plan.recipe_id == "embedding.contrastive.v1"
    with pytest.raises(StudioError):
        registry.compile(
            task="embedding_contrastive",
            model_family="embedding",
            bundle=bundle,
            capabilities=caps,
            options={"vram_mb": 8192, "grad_cache": False},
        )

    # DF-062 TTS Preview requires pinned ASR SHA and rejects CC-BY-NC for commercial_safe=True.
    tts_plan = registry.compile(
        task="audio_tts_style_adapt",
        model_family="tts",
        bundle=bundle,
        capabilities=caps,
        options={"vram_mb": 8192, "asr_evaluator_sha": "sha256:" + "b" * 64},
    )
    assert tts_plan.recipe_id == "audio.tts_style_adapt.v1"
    with pytest.raises(StudioError):
        registry.compile(
            task="audio_tts_style_adapt",
            model_family="tts",
            bundle=bundle,
            capabilities=caps,
            options={"vram_mb": 8192, "asr_evaluator_sha": "sha256:" + "b" * 64, "spdx_license": "CC-BY-NC-4.0"},
        )

    # Experimental opt-in required for Diffusion & Video QA; Flux/CogVideoX blocked.
    with pytest.raises(StudioError):
        registry.compile(task="image_diffusion_lora", model_family="image_diffusion", bundle=bundle, capabilities=caps)
    sd_plan = registry.compile(
        task="image_diffusion_lora",
        model_family="image_diffusion",
        bundle=bundle,
        capabilities=caps,
        options={"allow_experimental": True, "vram_mb": 8192},
    )
    assert sd_plan.recipe_id == "image.diffusers_lora.v1"
    with pytest.raises(StudioError):
        registry.compile(
            task="image_diffusion_lora",
            model_family="image_diffusion",
            bundle=bundle,
            capabilities=caps,
            options={"allow_experimental": True, "base_model": "black-forest-labs/FLUX.1-schnell"},
        )

    vid_plan = registry.compile(
        task="video_qa_lora",
        model_family="video_vlm",
        bundle=bundle,
        capabilities=caps,
        options={"allow_experimental": True, "num_frames": 4, "max_duration_sec": 15, "vram_mb": 8192},
    )
    assert vid_plan.recipe_id == "video.vlm_sft_lora.v1"
    with pytest.raises(StudioError):
        registry.compile(
            task="video_motion_lora",
            model_family="video_diffusion",
            bundle=bundle,
            capabilities=caps,
            options={"allow_experimental": True, "base_model": "THUDM/CogVideoX-2b"},
        )


def test_multimodal_eval_and_anti_gaming_gates() -> None:
    # Embedding retrieval: narrow-domain vocab overlap alone must NOT trigger contamination.
    base = [{"query_id": "q1", "relevant_ids": ["d1"], "predicted_ids": ["d2", "d1"]}]
    cand = [{"query_id": "q1", "relevant_ids": ["d1"], "predicted_ids": ["d1", "d2"]}]
    emb_clean = evaluate_embedding_retrieval(base, cand, exact_overlap_rate=0.0, domain_vocab_overlap_rate=0.45)
    assert emb_clean["status"] == "COMPARABLE"
    assert emb_clean["contamination_status"] == "CLEAN"
    assert emb_clean["ndcg_delta"] > 0

    emb_leaked = evaluate_embedding_retrieval(base, cand, exact_overlap_rate=0.05)
    assert emb_leaked["contamination_status"] == "CONTAMINATED"

    # GRPO anti-gaming flags.
    grpo = evaluate_grpo_anti_gaming(
        [
            {
                "response": " ".join(["the same phrase"] * 20),
                "baseline_length": 10,
                "verifier_pass": True,
                "fabricated_tool_response": True,
                "trials": [True, False],
            }
        ]
    )
    assert {"LENGTH_INFLATION", "REPETITION_LOOP", "FORMAT_GAMING"} <= set(grpo["flags"])
    assert grpo["pass_at_k"] == 1.0
    assert grpo["pass_pow_k"] == 0.0

    # TTS roundtrip STALE check.
    stale_tts = evaluate_tts_roundtrip(
        {"asr_evaluator_sha": "sha1", "sample_rate": 24000, "wer": 0.05},
        {"asr_evaluator_sha": "sha2", "sample_rate": 24000, "wer": 0.04},
        expected_asr_sha="sha1",
    )
    assert stale_tts["status"] == "STALE"

    # Diffusion sequential VRAM enforcement + proxy disclaimer.
    diff_bad = evaluate_diffusion_proxy(
        {"seed": 1, "scheduler": "euler", "resolution": 512},
        {"seed": 1, "scheduler": "euler", "resolution": 512},
        gpu_vram_mb=8192,
        sequential_vram_eval=False,
    )
    assert diff_bad["status"] == "INCONCLUSIVE"
    assert diff_bad["human_review_required"] is True

    # Video QA motion threshold prevents false positives on static clips.
    vid_static = evaluate_video_qa_temporal(
        {"frame_sampling_policy": "uniform-4", "normal_accuracy": 0.7},
        {"frame_sampling_policy": "uniform-4", "normal_accuracy": 0.7, "shuffled_or_blackout_accuracy": 0.7},
        mean_frame_diff=0.01,
        motion_threshold=0.05,
    )
    assert vid_static["flags"] == []

    vid_motion = evaluate_video_qa_temporal(
        {"frame_sampling_policy": "uniform-4", "normal_accuracy": 0.7},
        {"frame_sampling_policy": "uniform-4", "normal_accuracy": 0.7, "shuffled_or_blackout_accuracy": 0.7},
        mean_frame_diff=0.25,
        motion_threshold=0.05,
    )
    assert vid_motion["flags"] == ["TEMPORAL_INSENSITIVITY"]


def test_labs_studio_bridge_end_to_end(tmp_path: Path) -> None:
    graph = NodeGraph()
    graph.add_node(
        "train_emb",
        "recipe",
        {
            "task": "embedding_contrastive",
            "model_family": "embedding",
            "bundle_id": "b1",
            "options": {"vram_mb": 8192, "grad_cache": True},
        },
    )
    plans = compile_node_graph_recipes(
        graph,
        capabilities=_cuda_caps(),
        bundle_lookup={"b1": {"bundle_id": "b1", "bundle_digest": "sha256:" + "c" * 64}},
    )
    assert plans["train_emb"].recipe_id == "embedding.contrastive.v1"

    adapter_file = tmp_path / "adapter.safetensors"
    adapter_file.write_bytes(b"fake-safetensors")
    adapter_sha = hashlib.sha256(adapter_file.read_bytes()).hexdigest()
    spec = AdapterSpec(
        adapter_id="a1",
        base_model="HuggingFaceTB/SmolVLM-256M-Instruct",
        rank=8,
        target_modules=("q_proj", "v_proj"),
        scale=1.0,
        sha256=adapter_sha,
        params_b=0.256,
    )
    blocked = verify_adapter_composition_policy(
        [spec],
        model_family="vlm",
        target_tensors=["multi_modal_projector.linear_1.weight"],
    )
    assert not blocked["allowed"]
    assert len(blocked["blocked"]) == 1

    session = IntelligenceLabSession(session_id="s1", objective="verify gate")
    out = gate_intelligence_stage(
        session,
        "observe",
        {"status": "INCONCLUSIVE", "contamination_status": "CONTAMINATION_UNKNOWN"},
    )
    assert out["verdict"] in {"PASS", "FAIL", "INCONCLUSIVE"}
    assert "observe" in session.records


def test_multimodal_recipe_model_id_duration_and_vlm_oom_guards() -> None:
    registry = build_default_recipe_registry()
    caps = _cuda_caps()
    bundle = {"bundle_id": "b-guard", "bundle_digest": "sha256:" + "d" * 64}

    with pytest.raises(StudioError, match="Flux"):
        registry.compile(
            task="image_diffusion_lora",
            model_family="image_diffusion",
            bundle=bundle,
            capabilities=caps,
            options={"model_id": "black-forest-labs/FLUX.1-dev", "allow_experimental": True},
        )

    with pytest.raises(StudioError, match="CogVideoX/Wan"):
        registry.compile(
            task="video_motion_lora",
            model_family="video_diffusion",
            bundle=bundle,
            capabilities=caps,
            options={"model_id": "Wan-AI/Wan2.1-T2V-14B", "allow_experimental": True},
        )

    with pytest.raises(StudioError, match="num_frames"):
        registry.compile(
            task="video_motion_lora",
            model_family="video_diffusion",
            bundle=bundle,
            capabilities=caps,
            options={"num_frames": 0, "allow_experimental": True},
        )

    with pytest.raises(StudioError, match="max_duration_sec"):
        registry.compile(
            task="video_qa_lora",
            model_family="video_vlm",
            bundle=bundle,
            capabilities=caps,
            options={"duration_seconds": 60, "allow_experimental": True},
        )

    plan = registry.compile(
        task="video_qa_lora",
        model_family="video_vlm",
        bundle=bundle,
        capabilities=caps,
        options={"model_id": "HuggingFaceTB/SmolVLM-256M-Instruct", "allow_experimental": True},
    )
    assert plan.options["base_model"] == "HuggingFaceTB/SmolVLM-256M-Instruct"
    assert plan.options["do_image_splitting"] is False
    assert plan.options["gradient_checkpointing"] is True
