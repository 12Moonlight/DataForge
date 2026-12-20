"""DF-081: Guard against ignored imatrix calibration (e.g., GGUF Q8_0) and post-quant drift."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# Quantization types in llama.cpp that do not use importance matrices (imatrix).
IMATRIX_IGNORED_QUANTS = frozenset({"Q8_0", "Q8_1", "F16", "BF16", "F32"})


def evaluate_imatrix_usage(quant_type: str, imatrix_path: str | Path | None) -> dict[str, Any]:
    """Return honest calibration metadata instead of assuming hash change means imatrix applied."""
    normalized = str(quant_type or "").strip().upper()
    if not imatrix_path:
        return {
            "quant_type": normalized,
            "imatrix_provided": False,
            "imatrix_applied": False,
            "imatrix_skip_reason": "not_provided",
            "warning": None,
        }
    if normalized in IMATRIX_IGNORED_QUANTS:
        return {
            "quant_type": normalized,
            "imatrix_provided": True,
            "imatrix_applied": False,
            "imatrix_skip_reason": "quant_type_ignores_imatrix",
            "warning": (
                f"{normalized} ignores importance matrix (imatrix) data in llama.cpp; "
                "file hash differences do not mean calibration weights were applied."
            ),
        }
    return {
        "quant_type": normalized,
        "imatrix_provided": True,
        "imatrix_applied": True,
        "imatrix_skip_reason": None,
        "warning": None,
    }


def compare_sensitive_quant_outputs(
    pre_quant_outputs: Mapping[str, str],
    post_quant_outputs: Mapping[str, str],
    *,
    sensitive_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Check sensitive cases (invoices, strict JSON, numeric fields) for post-quant flips."""
    keys = list(sensitive_ids) if sensitive_ids is not None else sorted(set(pre_quant_outputs) | set(post_quant_outputs))
    mismatches: list[dict[str, str]] = []
    for case_id in keys:
        before = pre_quant_outputs.get(case_id)
        after = post_quant_outputs.get(case_id)
        if before != after:
            mismatches.append(
                {
                    "sample_id": case_id,
                    "before_first_token": (before or "").split(" ", 1)[0][:32],
                    "after_first_token": (after or "").split(" ", 1)[0][:32],
                    "before": before or "",
                    "after": after or "",
                }
            )
    return {
        "checked_count": len(keys),
        "mismatch_count": len(mismatches),
        "mismatches": mismatches,
        "token_flip_detected": bool(mismatches),
    }
