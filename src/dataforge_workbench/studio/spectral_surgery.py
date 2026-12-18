"""Small-matrix LASER and collateral-aware surgery selection."""

import math
from typing import Any

from .lora_surgery import _jacobi_svd


def laser_rank_reduce_matrix(
    weights, *, keep_ratio=0.8, max_rank=None
) -> list[list[float]]:
    """Keep floor(ratio * min(shape)) modes, at least one for positive ratios."""
    if not 0 <= keep_ratio <= 1:
        raise ValueError("keep_ratio must be in [0, 1]")
    if max_rank is not None and (type(max_rank) is not int or max_rank < 0):
        raise ValueError("max_rank must be a nonnegative integer")
    matrix = [list(map(float, row)) for row in weights]
    if not matrix:
        return []
    m, n = len(matrix), len(matrix[0])
    if any(len(row) != n for row in matrix):
        raise ValueError("Expected rectangular weights")
    if any(not math.isfinite(x) for row in matrix for x in row):
        raise ValueError("Weights must be finite")
    width = min(m, n)
    rank = max(1, int(width * keep_ratio)) if keep_ratio else 0
    if max_rank is not None:
        rank = min(rank, max_rank)
    if not rank:
        return [[0.0] * n for _ in matrix]
    scale = max(abs(x) for row in matrix for x in row) if n else 0
    if rank >= width or not scale:
        return matrix
    # Each Jacobi sweep costs O(m*n*width). Reject dense model-scale inputs.
    if m * n * width > 128**3:
        raise ValueError("Matrix exceeds the small-matrix Jacobi work limit")
    modes = _jacobi_svd([[x / scale for x in row] for row in matrix], 0)[:rank]
    return [
        [scale * math.fsum(s * u[i] * v[j] for s, u, v in modes) for j in range(n)]
        for i in range(m)
    ]


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def evaluate_pareto_sweep(
    candidates, *, max_ppl_delta=0.03, max_kl_divergence=None
) -> dict[str, Any]:
    """Return input-order results and the feasible frontier, best score first."""
    if not _finite(max_ppl_delta) or (
        max_kl_divergence is not None and not _finite(max_kl_divergence)
    ):
        raise ValueError("Thresholds must be finite")
    results = []
    for candidate in candidates:
        score = candidate.get("target_score")
        delta = candidate.get("ppl_delta")
        kl = candidate.get("kl_divergence")
        passed = (
            _finite(score)
            and _finite(delta)
            and delta <= max_ppl_delta
            and (kl is None or (_finite(kl) and kl >= 0))
            and (
                max_kl_divergence is None
                or (kl is not None and kl <= max_kl_divergence)
            )
        )
        results.append({**candidate, "status": "PASS" if passed else "FAIL"})

    passing = [row for row in results if row["status"] == "PASS"]
    passing.sort(key=lambda row: (-row["target_score"], row["ppl_delta"]))
    frontier = []
    for row in passing:
        # Earlier rows score at least as well. Equal objective pairs are peers.
        if (
            not frontier
            or row["ppl_delta"] < frontier[-1]["ppl_delta"]
            or (
                row["target_score"] == frontier[-1]["target_score"]
                and row["ppl_delta"] == frontier[-1]["ppl_delta"]
            )
        ):
            frontier.append(row)
    return {
        "candidates": results,
        "frontier": frontier,
        "best": frontier[0] if frontier else None,
    }
