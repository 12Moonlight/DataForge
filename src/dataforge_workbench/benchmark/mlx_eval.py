"""DF-046: Native Apple Silicon mlx-lm inference probe (decoupled from finetune_mlx.py)."""

from __future__ import annotations

import importlib.util
import platform
from typing import Any

SUPPORTED_MLX_FORMAT = "mlx_safetensors"


def probe_mlx_lm_environment() -> dict[str, Any]:
    """Report mlx-lm availability without coupling inference to MLX training code."""
    is_apple_silicon = platform.system() == "Darwin" and platform.machine() == "arm64"
    mlx_present = importlib.util.find_spec("mlx") is not None
    mlx_lm_present = importlib.util.find_spec("mlx_lm") is not None
    return {
        "platform": platform.system(),
        "machine": platform.machine(),
        "apple_silicon": is_apple_silicon,
        "mlx_installed": mlx_present,
        "mlx_lm_installed": mlx_lm_present,
        "format": SUPPORTED_MLX_FORMAT,
        "separate_from_gguf": True,
        "decoupled_from_training": True,
        "available": is_apple_silicon and mlx_present and mlx_lm_present,
        "verification_status": "ready" if (is_apple_silicon and mlx_present and mlx_lm_present) else "not_installed",
    }


def build_mlx_eval_record(
    *,
    model_id: str,
    model_format: str,
    ttft_ms: float | None = None,
    decode_tok_per_s: float | None = None,
    peak_memory_gb: float | None = None,
    verification_status: str = "not_measured",
) -> dict[str, Any]:
    """Reject GGUF payloads in the native mlx-lm ledger to keep format claims separate."""
    if model_format.strip().lower() == "gguf":
        raise ValueError("GGUF models cannot be recorded under the native mlx-lm format")
    return {
        "engine": "mlx-lm",
        "model_id": model_id,
        "model_format": model_format,
        "ttft_ms": ttft_ms,
        "decode_tok_per_s": decode_tok_per_s,
        "peak_memory_gb": peak_memory_gb,
        "verification_status": verification_status,
        "separate_from_gguf": True,
    }
