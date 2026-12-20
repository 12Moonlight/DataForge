"""Pure-stdlib DataForge v1.4.0 Observatory (DF-064) and 3-arm Causal Patching (DF-065)."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .models import StudioError
from .runner_protocol import RUNNER_PROTOCOL_VERSION

OBSERVATORY_SCHEMA = "dataforge.observatory.v1"
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_STREAM_CHUNK_BYTES = 4 * 1024 * 1024
_SCIENTIFIC_CAVEAT = (
    "Small-sample causal patching results are exploratory only; do not infer "
    "universal causal circuits without larger held-out replication."
)


def hash_checkpoint_shards(checkpoint_dir: str | Path) -> dict[str, str]:
    """Stream SHA-256 digests for every ``.safetensors`` shard under ``checkpoint_dir``."""
    root = Path(checkpoint_dir)
    if not root.is_dir():
        raise StudioError("DF618", f"Checkpoint directory does not exist: {root}")
    digests: dict[str, str] = {}
    for shard in sorted(root.glob("*.safetensors")):
        if not shard.is_file():
            continue
        hasher = hashlib.sha256()
        with shard.open("rb") as handle:
            while chunk := handle.read(_STREAM_CHUNK_BYTES):
                hasher.update(chunk)
        digests[shard.name] = f"sha256:{hasher.hexdigest()}"
    if not digests:
        raise StudioError("DF618", f"No .safetensors shards found in {root}")
    return digests


def verify_zero_mutation(
    before_hashes: Mapping[str, str],
    after_hashes: Mapping[str, str],
) -> dict[str, Any]:
    """Fail-closed zero-mutation verifier comparing pre- and post-observatory shard hashes."""
    before_keys = set(before_hashes)
    after_keys = set(after_hashes)
    added = sorted(after_keys - before_keys)
    removed = sorted(before_keys - after_keys)
    changed = sorted(k for k in before_keys & after_keys if before_hashes[k] != after_hashes[k])

    if added or removed or changed:
        raise StudioError(
            "DF618",
            f"CORRUPTED_STATE: checkpoint shard mutation detected "
            f"(added={added}, removed={removed}, changed={changed})",
        )
    return {
        "schema_version": OBSERVATORY_SCHEMA,
        "status": "ZERO_MUTATION_VERIFIED",
        "shard_count": len(before_hashes),
        "changed": [],
        "added": [],
        "removed": [],
    }


def compile_nnsight_trace_plan(
    *,
    model_id: str,
    model_revision: str,
    target_modules: Sequence[str],
    trace_output_path: str,
    allow_experimental: bool = False,
) -> dict[str, Any]:
    """Compile an opt-in read-only NNsight trace plan (DF-064) with zero-mutation guarantees."""
    if not allow_experimental:
        raise StudioError(
            "DF618",
            "DF-064 NNsight observatory (obs.nnsight_trace.v1) is experimental_opt_in; set allow_experimental=True",
        )
    rev = model_revision.strip().lower()
    if not _SHA40_RE.fullmatch(rev):
        raise StudioError("DF618", "model_revision must be a pinned 40-char lowercase hex SHA")
    modules = [m.strip() for m in target_modules if str(m).strip()]
    if not modules:
        raise StudioError("DF618", "At least one target module is required for NNsight tracing")

    return {
        "schema_version": OBSERVATORY_SCHEMA,
        "protocol": RUNNER_PROTOCOL_VERSION,
        "recipe_id": "obs.nnsight_trace.v1",
        "model_id": model_id.strip(),
        "model_revision": rev,
        "target_modules": modules,
        "trace_output_path": trace_output_path,
        "read_only": True,
        "requires_grad": False,
        "inference_mode": True,
        "trust_remote_code": False,
        "use_safetensors": True,
        "save_target_modules_only": True,
        "ipc_summary_fields": ["min", "max", "mean", "std", "l2_norm", "nan_count", "inf_count", "artifact_pointer"],
    }


def evaluate_causal_patching_3arm(
    clean_scores: Sequence[float] | None,
    corrupted_scores: Sequence[float] | None,
    patched_scores: Sequence[float] | None,
    negative_control_scores: Sequence[float] | None,
    *,
    model_revision: str,
    seed: int,
    min_samples: int = 10,
    max_negative_control_drift: float = 0.05,
) -> dict[str, Any]:
    """Evaluate a DF-065 3-arm causal patching experiment with mandatory negative control."""
    rev = model_revision.strip().lower()
    if not _SHA40_RE.fullmatch(rev):
        raise StudioError("DF618", "model_revision must be a pinned 40-char lowercase hex SHA")
    if any(arm is None for arm in (clean_scores, corrupted_scores, patched_scores, negative_control_scores)):
        raise StudioError(
            "DF618",
            "DF-065 causal patching requires all 3 arms (clean, corrupted, patched) plus negative_control",
        )
    assert clean_scores is not None and corrupted_scores is not None
    assert patched_scores is not None and negative_control_scores is not None

    lengths = {len(clean_scores), len(corrupted_scores), len(patched_scores), len(negative_control_scores)}
    if len(lengths) != 1:
        raise StudioError("DF618", "All causal patching arms must have equal sample counts")
    n = lengths.pop()
    if n < min_samples:
        return {
            "schema_version": OBSERVATORY_SCHEMA,
            "status": "INCONCLUSIVE",
            "reason": f"Sample count {n} below minimum {min_samples}",
            "model_revision": rev,
            "seed": seed,
            "scientific_caveat": _SCIENTIFIC_CAVEAT,
        }

    all_vals = (*clean_scores, *corrupted_scores, *patched_scores, *negative_control_scores)
    if any(not math.isfinite(float(v)) for v in all_vals):
        raise StudioError("DF618", "Causal patching scores must all be finite numbers")

    clean_mean = sum(float(v) for v in clean_scores) / n
    corrupt_mean = sum(float(v) for v in corrupted_scores) / n
    patched_mean = sum(float(v) for v in patched_scores) / n
    neg_mean = sum(float(v) for v in negative_control_scores) / n

    gap = clean_mean - corrupt_mean
    recovery = (patched_mean - corrupt_mean) / gap if abs(gap) > 1e-12 else 0.0
    neg_drift = abs(neg_mean - corrupt_mean)

    if neg_drift > max_negative_control_drift:
        return {
            "schema_version": OBSERVATORY_SCHEMA,
            "status": "INCONCLUSIVE",
            "reason": (
                f"Negative control drift ({neg_drift:.4f}) exceeds limit ({max_negative_control_drift:.4f})"
            ),
            "sample_count": n,
            "clean_mean": clean_mean,
            "corrupted_mean": corrupt_mean,
            "patched_mean": patched_mean,
            "negative_control_mean": neg_mean,
            "recovery_ratio": recovery,
            "negative_control_drift": neg_drift,
            "model_revision": rev,
            "seed": seed,
            "scientific_caveat": _SCIENTIFIC_CAVEAT,
        }

    return {
        "schema_version": OBSERVATORY_SCHEMA,
        "status": "COMPARABLE",
        "sample_count": n,
        "clean_mean": clean_mean,
        "corrupted_mean": corrupt_mean,
        "patched_mean": patched_mean,
        "negative_control_mean": neg_mean,
        "recovery_ratio": recovery,
        "negative_control_drift": neg_drift,
        "model_revision": rev,
        "seed": seed,
        "scientific_caveat": _SCIENTIFIC_CAVEAT,
    }
