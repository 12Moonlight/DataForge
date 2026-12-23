"""20-paper multimodal pilot fixtures across 5 archetypes (4 each) for Phase 4 validation."""

from __future__ import annotations

from hashlib import sha256


def _runtime_sha() -> str:
    return sha256(b"pilot-runtime-v1").hexdigest()


def _make_pilot(index: int, archetype: str, profile: str, title: str, aggregation_mode: str) -> dict:
    pid = f"pilot-{index:02d}-{archetype}"
    return {
        "id": pid,
        "archetype": archetype,
        "map_v2": {
            "id": pid,
            "schema_version": "2.0",
            "title": title,
            "profile": profile,
            "has_code": True,
            "executable": False,
            "source_pin": {
                "arxiv_id": f"2601.{index:05d}",
                "arxiv_version": "v1",
                "repo_url": f"https://github.com/example/{pid}",
                "repo_commit_sha": "a" * 40,
                "raw_source_sha256": sha256(pid.encode()).hexdigest(),
                "extracted_text_sha256": sha256(title.encode()).hexdigest(),
                "math_fidelity": "tex_verbatim",
            },
            "fidelity_refs": [
                {
                    "claim_id": "claim-main",
                    "path": f"research_map/{pid}.fidelity/claim-main.json",
                    "sha256": sha256(f"{pid}-claim".encode()).hexdigest(),
                    "ui_state": "SPEC_LOCKED",
                    "reason_code": "awaiting_broker_receipt",
                }
            ],
            "invalidation": {
                "source_hash": sha256(pid.encode()).hexdigest(),
                "spec_hash": sha256(f"{pid}-spec".encode()).hexdigest(),
                "function_ast_hash": sha256(f"{pid}-ast".encode()).hexdigest(),
            },
            "sources": [
                {
                    "id": "ref-1",
                    "title": title,
                    "url": f"https://arxiv.org/abs/2601.{index:05d}",
                    "section": "3.1",
                    "equation": "Eq. 1",
                    "code_ref": "train.py::step",
                    "notes": archetype,
                }
            ],
            "nodes": [
                {
                    "id": "main",
                    "title": title,
                    "sources": ["ref-1"],
                    "parameters": {"archetype": archetype},
                }
            ],
        },
        "metric_contract": {
            "metric_name": f"{archetype}_primary",
            "aggregation_mode": aggregation_mode,
            "benchmark_weights": {"bench_a": 1.0, "bench_b": 1.0},
            "denominator": "total_valid_items",
            "unit": "score_0_100",
            "scorer_version": "v1",
            "higher_is_better": True,
        },
        "smoke_spec": {
            "samples": [{"id": "s1", "input_ids": [1, 2, 3, 4], "loss_mask": [0, 0, 1, 1]}],
            "golden_vectors": [{"id": "s1", "input_ids": [1, 2, 3, 4], "loss_mask": [0, 0, 1, 1]}],
            "loss_val": 0.42 + index * 0.01,
            "grads": [0.1, -0.05, 0.02],
            "metric_contract": {
                "metric_name": f"{archetype}_primary",
                "aggregation_mode": aggregation_mode,
                "denominator": "total_valid_items",
            },
            "scores_by_benchmark": {
                "bench_a": {"score": 70.0 + index * 0.5, "count": 200},
                "bench_b": {"score": 65.0 + index * 0.4, "count": 100},
            },
            "env_fingerprint": {
                "runtime_sha256": _runtime_sha(),
                "determinism_class": "seed_controlled_cpu",
            },
            "seed_manifest": {"seeds": [11, 23, 37]},
        },
    }


def build_pilot_20_corpus() -> list[dict]:
    specs = [
        ("sft_lora", "ml.train_merge", "QLoRA Adapter Scaling", "macro_benchmark"),
        ("sft_lora", "ml.train_merge", "DoRA Direction Update", "macro_benchmark"),
        ("sft_lora", "ml.train_merge", "NEFTune Embedding Noise", "micro_sample"),
        ("sft_lora", "ml.train_merge", "Packed SFT Masking", "macro_source"),
        ("rl_reasoning", "ml.train_merge", "GRPO Group Advantage", "macro_benchmark"),
        ("rl_reasoning", "ml.train_merge", "DPO Margin Calibration", "micro_sample"),
        ("rl_reasoning", "ml.train_merge", "RLOO Variance Baseline", "macro_benchmark"),
        ("rl_reasoning", "ml.train_merge", "PRM Step Verification", "macro_source"),
        ("vlm", "eval.benchmark", "SigLIP Patch Resolution", "macro_benchmark"),
        ("vlm", "eval.benchmark", "OCR DocVQA Grounding", "micro_sample"),
        ("vlm", "eval.benchmark", "Multi-Image Interleaving", "macro_benchmark"),
        ("vlm", "eval.benchmark", "ChartQA Numeric Fidelity", "macro_source"),
        ("audio_diffusion", "ml.train_merge", "Whisper LoRA Accent", "micro_sample"),
        ("audio_diffusion", "eval.benchmark", "ASR Normalization Parity", "macro_benchmark"),
        ("audio_diffusion", "ml.train_merge", "Rectified Flow Timestep", "macro_benchmark"),
        ("audio_diffusion", "ml.train_merge", "CFG Guidance Schedule", "micro_sample"),
        ("merge_tool_use", "ml.train_merge", "M2N2 Evolutionary Niche", "macro_benchmark"),
        ("merge_tool_use", "ml.train_merge", "TIES Sign Consensus", "macro_benchmark"),
        ("merge_tool_use", "ml.train_merge", "DARE Drop Rescale", "micro_sample"),
        ("merge_tool_use", "eval.benchmark", "MCP Tool-Call Schema Eval", "macro_source"),
    ]
    return [
        _make_pilot(i + 1, arch, prof, title, mode)
        for i, (arch, prof, title, mode) in enumerate(specs)
    ]
