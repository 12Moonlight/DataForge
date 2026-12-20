"""Pure-stdlib DataForge v1.4.0 multimodal eval & anti-gaming gates (fail-closed)."""

from __future__ import annotations

import math
import random
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any


def _dcg(relevances: Sequence[float], k: int) -> float:
    total = 0.0
    for idx, rel in enumerate(relevances[:k], start=1):
        if rel > 0:
            total += rel / math.log2(idx + 1)
    return total


def _ranking_metrics(ranking: Mapping[str, Any], k: int) -> tuple[float, float, float]:
    relevant = set(ranking.get("relevant_ids") or ())
    predicted = list(ranking.get("predicted_ids") or ())
    if not relevant:
        return 0.0, 0.0, 0.0
    rels = [1.0 if doc_id in relevant else 0.0 for doc_id in predicted[:k]]
    ideal = _dcg([1.0] * min(len(relevant), k), k)
    ndcg = _dcg(rels, k) / ideal if ideal > 0 else 0.0
    recall = len(relevant.intersection(predicted[:k])) / len(relevant)
    mrr = 0.0
    for idx, doc_id in enumerate(predicted, start=1):
        if doc_id in relevant:
            mrr = 1.0 / idx
            break
    return ndcg, recall, mrr


def evaluate_embedding_retrieval(
    baseline_rankings: Sequence[Mapping[str, Any]],
    candidate_rankings: Sequence[Mapping[str, Any]],
    *,
    k: int = 10,
    n_bootstrap: int = 200,
    seed: int = 42,
    exact_overlap_rate: float = 0.0,
    domain_vocab_overlap_rate: float = 0.0,
    exact_leakage_threshold: float = 0.01,
) -> dict[str, Any]:
    """DF-060 paired retrieval evaluator with domain-aware contamination status."""
    base_by_id = {str(item["query_id"]): item for item in baseline_rankings}
    cand_by_id = {str(item["query_id"]): item for item in candidate_rankings}
    shared_ids = sorted(set(base_by_id).intersection(cand_by_id))
    if not shared_ids:
        return {
            "status": "NOT_COMPARABLE",
            "reason": "No shared query_id between baseline and candidate rankings",
            "contamination_status": "CONTAMINATION_UNKNOWN",
        }

    base_ndcgs, cand_ndcgs = [], []
    base_recalls, cand_recalls = [], []
    base_mrrs, cand_mrrs = [], []
    for qid in shared_ids:
        bn, br, bm = _ranking_metrics(base_by_id[qid], k)
        cn, cr, cm = _ranking_metrics(cand_by_id[qid], k)
        base_ndcgs.append(bn)
        cand_ndcgs.append(cn)
        base_recalls.append(br)
        cand_recalls.append(cr)
        base_mrrs.append(bm)
        cand_mrrs.append(cm)

    n = len(shared_ids)
    deltas = [c - b for b, c in zip(base_ndcgs, cand_ndcgs, strict=True)]
    rng = random.Random(seed)
    boot_means = sorted(
        sum(deltas[rng.randrange(n)] for _ in range(n)) / n
        for _ in range(max(1, n_bootstrap))
    )
    lo_idx = int(0.025 * (len(boot_means) - 1))
    hi_idx = int(0.975 * (len(boot_means) - 1))

    if exact_overlap_rate > exact_leakage_threshold:
        contamination_status = "CONTAMINATED"
        contamination_note = (
            f"Exact/near-duplicate leakage {exact_overlap_rate:.3f} exceeds threshold "
            f"{exact_leakage_threshold:.3f}"
        )
    else:
        contamination_status = "CLEAN"
        contamination_note = (
            "No exact/near-duplicate leakage above threshold; "
            f"narrow-domain vocab overlap ({domain_vocab_overlap_rate:.3f}) does not trigger false alarm"
        )

    return {
        "status": "COMPARABLE",
        "k": k,
        "query_count": n,
        "baseline": {
            "ndcg_at_k": sum(base_ndcgs) / n,
            "recall_at_k": sum(base_recalls) / n,
            "mrr": sum(base_mrrs) / n,
        },
        "candidate": {
            "ndcg_at_k": sum(cand_ndcgs) / n,
            "recall_at_k": sum(cand_recalls) / n,
            "mrr": sum(cand_mrrs) / n,
        },
        "ndcg_delta": sum(deltas) / n,
        "ndcg_delta_ci95": [boot_means[lo_idx], boot_means[hi_idx]],
        "exact_overlap_rate": exact_overlap_rate,
        "domain_vocab_overlap_rate": domain_vocab_overlap_rate,
        "contamination_status": contamination_status,
        "contamination_note": contamination_note,
    }


def _max_trigram_repeat_ratio(text: str) -> float:
    tokens = re.findall(r"\S+", text.lower())
    if len(tokens) < 6:
        return 0.0
    grams = [tuple(tokens[i:i + 3]) for i in range(len(tokens) - 2)]
    counts = Counter(grams)
    repeated = sum(count - 1 for count in counts.values() if count > 1)
    return repeated / len(grams)


def evaluate_grpo_anti_gaming(
    samples: Sequence[Mapping[str, Any]],
    *,
    max_length_ratio: float = 2.5,
    max_ngram_repeat_ratio: float = 0.35,
) -> dict[str, Any]:
    """GRPO/Tool-calling anti-gaming evaluator computing pass@k, pass^k, and reward-hacking flags."""
    if not samples:
        return {
            "status": "INCONCLUSIVE",
            "flags": [],
            "sample_count": 0,
        }

    flags: set[str] = set()
    verifier_passes = 0
    tool_passes = 0
    pass_at_k_hits = 0
    pass_pow_k_hits = 0

    for sample in samples:
        text = str(sample.get("response") or "")
        baseline_len = max(1, int(sample.get("baseline_length") or max(1, len(text.split()))))
        resp_len = len(text.split())
        if resp_len / baseline_len > max_length_ratio and resp_len >= 40:
            flags.add("LENGTH_INFLATION")
        if _max_trigram_repeat_ratio(text) > max_ngram_repeat_ratio:
            flags.add("REPETITION_LOOP")
        lowered = text.lower()
        if (
            sample.get("fabricated_tool_response")
            or "<tool_response>" in lowered
            or (bool(sample.get("format_valid")) and len(re.sub(r"[\s{}\[\]\":,]", "", text)) < 4)
        ):
            flags.add("FORMAT_GAMING")

        v_pass = bool(sample.get("verifier_pass", False))
        t_pass = bool(sample.get("tool_contract_pass", v_pass))
        verifier_passes += int(v_pass)
        tool_passes += int(t_pass)

        trials = sample.get("trials")
        if isinstance(trials, Sequence) and not isinstance(trials, (str, bytes)) and trials:
            bools = [bool(t) for t in trials]
            pass_at_k_hits += int(any(bools))
            pass_pow_k_hits += int(all(bools))
        else:
            pass_at_k_hits += int(v_pass)
            pass_pow_k_hits += int(v_pass)

    n = len(samples)
    return {
        "status": "COMPARABLE",
        "sample_count": n,
        "verifier_pass_rate": verifier_passes / n,
        "tool_contract_pass_rate": tool_passes / n,
        "pass_at_k": pass_at_k_hits / n,
        "pass_pow_k": pass_pow_k_hits / n,
        "flags": sorted(flags),
    }


def evaluate_tts_roundtrip(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    expected_asr_sha: str,
) -> dict[str, Any]:
    """DF-062 TTS roundtrip evaluator pinned to an ASR evaluator SHA."""
    base_sha = str(baseline.get("asr_evaluator_sha") or "")
    cand_sha = str(candidate.get("asr_evaluator_sha") or "")
    if base_sha != expected_asr_sha or cand_sha != expected_asr_sha:
        return {
            "status": "STALE",
            "reason": "asr_evaluator_sha does not match expected pinned SHA",
        }
    if baseline.get("sample_rate") != candidate.get("sample_rate"):
        return {
            "status": "NOT_COMPARABLE",
            "reason": "TTS sample_rate mismatch between baseline and candidate",
        }

    base_wer = float(baseline.get("wer", 0.0))
    cand_wer = float(candidate.get("wer", 0.0))
    base_cer = float(baseline.get("cer", 0.0))
    cand_cer = float(candidate.get("cer", 0.0))
    duration_ratio = float(candidate.get("audio_duration_ratio", 1.0))
    wer_delta = cand_wer - base_wer

    flags: list[str] = []
    # Never penalize natural fast/slow speech alone; require joint intelligibility drop.
    if (duration_ratio < 0.6 or duration_ratio > 1.6) and wer_delta > 0.05:
        flags.append("DURATION_INTELLIGIBILITY_ANOMALY")

    return {
        "status": "COMPARABLE",
        "wer_delta": wer_delta,
        "cer_delta": cand_cer - base_cer,
        "speaker_cos_sim": float(candidate.get("speaker_cos_sim", 0.0)),
        "rtf": float(candidate.get("rtf", 0.0)),
        "audio_duration_ratio": duration_ratio,
        "flags": flags,
    }


def evaluate_diffusion_proxy(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    gpu_vram_mb: int = 8192,
    sequential_vram_eval: bool = True,
) -> dict[str, Any]:
    """DF-061 diffusion proxy evaluator enforcing matched seed/scheduler/resolution and sequential VRAM."""
    for key in ("seed", "scheduler", "resolution"):
        if baseline.get(key) != candidate.get(key):
            return {
                "status": "NOT_COMPARABLE",
                "reason": f"Diffusion comparison mismatch on '{key}'",
                "human_review_required": True,
            }
    if gpu_vram_mb <= 8192 and not sequential_vram_eval:
        return {
            "status": "INCONCLUSIVE",
            "reason": "VQAScore/CLIPScore must run in sequential/isolated VRAM mode on <= 8 GB GPUs",
            "human_review_required": True,
        }
    return {
        "status": "COMPARABLE",
        "vqa_score_delta": float(candidate.get("vqa_score", 0.0)) - float(baseline.get("vqa_score", 0.0)),
        "clip_score_delta": float(candidate.get("clip_score", 0.0)) - float(baseline.get("clip_score", 0.0)),
        "latency_ms_delta": float(candidate.get("latency_ms", 0.0)) - float(baseline.get("latency_ms", 0.0)),
        "human_review_required": True,
        "proxy_disclaimer": "Automated VQAScore/CLIPScore are proxies only; human visual review is required before release.",
    }


def evaluate_video_qa_temporal(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    mean_frame_diff: float,
    motion_threshold: float = 0.05,
) -> dict[str, Any]:
    """DF-063 Video QA evaluator requiring motion threshold before firing TEMPORAL_INSENSITIVITY."""
    if baseline.get("frame_sampling_policy") != candidate.get("frame_sampling_policy"):
        return {
            "status": "NOT_COMPARABLE",
            "reason": "frame_sampling_policy mismatch between baseline and candidate",
            "flags": [],
        }

    normal_acc = float(candidate.get("normal_accuracy", 0.0))
    perturbed_acc = float(candidate.get("shuffled_or_blackout_accuracy", normal_acc))
    temporal_drop = normal_acc - perturbed_acc

    flags: list[str] = []
    if mean_frame_diff >= motion_threshold and temporal_drop <= 0.01:
        flags.append("TEMPORAL_INSENSITIVITY")

    return {
        "status": "COMPARABLE",
        "accuracy_delta": normal_acc - float(baseline.get("normal_accuracy", 0.0)),
        "temporal_drop": temporal_drop,
        "mean_frame_diff": mean_frame_diff,
        "motion_threshold": motion_threshold,
        "flags": flags,
    }
