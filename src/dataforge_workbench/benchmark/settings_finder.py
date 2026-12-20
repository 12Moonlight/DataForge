"""DF-045: Evidence-only runtime settings recommender (consumer <=70B scope)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

MAX_CONSUMER_PARAMS_B = 70.0
PRIORITIES = frozenset({"speed", "memory", "context"})


def _safe_default(reason: str) -> dict[str, Any]:
    return {
        "status": "fallback_safe_default",
        "selected": {
            "context_length": 2048,
            "gpu_layers": 0,
            "kv_cache_dtype": "f16",
            "batch_size": 256,
            "concurrent_slots": 1,
        },
        "reason": reason,
        "source_record": None,
        "max_model_params_b": MAX_CONSUMER_PARAMS_B,
    }


def find_best_settings(
    records: Sequence[Mapping[str, Any]],
    *,
    priority: str = "speed",
    machine_profile: str,
    model_params_b: float | None = None,
    max_memory_gb: float | None = None,
) -> dict[str, Any]:
    """Select the best verified configuration for a target machine without extrapolating."""
    if priority not in PRIORITIES:
        raise ValueError(f"priority must be one of {sorted(PRIORITIES)}")
    if model_params_b is not None and model_params_b > MAX_CONSUMER_PARAMS_B:
        return _safe_default(
            f"Model size {model_params_b:g}B exceeds v1.4.0 consumer <=70B scope; returning safe default."
        )

    eligible: list[Mapping[str, Any]] = []
    for row in records:
        if row.get("verification_status") != "measured_on_target":
            continue
        if row.get("machine_profile") != machine_profile:
            continue
        if row.get("error") or row.get("oom"):
            continue
        mem = row.get("peak_process_rss_gb")
        if max_memory_gb is not None and isinstance(mem, (int, float)) and mem > max_memory_gb:
            continue
        eligible.append(row)

    if not eligible:
        return _safe_default(
            f"No verified error-free measurements found for machine_profile={machine_profile!r}."
        )

    if priority == "speed":
        best = max(
            eligible,
            key=lambda r: (
                float(r.get("decode_tok_per_s") or -1.0),
                float(r.get("prefill_tok_per_s") or -1.0),
                -(float(r.get("ttft_ms") or float("inf"))),
            ),
        )
    elif priority == "memory":
        best = min(
            eligible,
            key=lambda r: (
                float(r.get("peak_process_rss_gb") or float("inf")),
                float(r.get("peak_vram_gb") or float("inf")),
                -(float(r.get("decode_tok_per_s") or 0.0)),
            ),
        )
    else:  # context
        best = max(
            eligible,
            key=lambda r: (
                int(r.get("context_length") or 0),
                float(r.get("decode_tok_per_s") or 0.0),
                -(float(r.get("peak_process_rss_gb") or float("inf"))),
            ),
        )

    return {
        "status": "measured_recommendation",
        "priority": priority,
        "selected": {
            "context_length": best.get("context_length"),
            "gpu_layers": best.get("gpu_layers"),
            "kv_cache_dtype": best.get("kv_cache_dtype_effective") or best.get("kv_cache_dtype_requested"),
            "concurrent_slots": best.get("concurrent_slots", 1),
        },
        "reason": f"Selected from verified {machine_profile} measurements optimizing {priority}.",
        "source_record": dict(best),
        "max_model_params_b": MAX_CONSUMER_PARAMS_B,
    }
