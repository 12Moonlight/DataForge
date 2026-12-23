"""Evaluation provenance and content-addressed rubric digests."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from .models import stable_digest


def compute_rubric_digest(rubric: Mapping[str, Any]) -> str:
    """Compute a deterministic digest of rubric rules and pass threshold independent of rubric_id."""
    payload = {
        "pass_threshold": rubric.get("pass_threshold", 70.0),
        "rules": list(rubric.get("rules") or ()),
    }
    return stable_digest("rubric_content", payload)


def extract_speech_profiles(speech_metrics: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Return normalized profile identifiers recorded in a speech_metrics summary."""
    if not isinstance(speech_metrics, Mapping):
        return ()
    profiles: list[str] = []
    reports = speech_metrics.get("groups")
    candidates = reports if isinstance(reports, Sequence) and not isinstance(reports, (str, bytes)) else (speech_metrics,)
    for report in candidates:
        if not isinstance(report, Mapping):
            continue
        config = report.get("normalization_config")
        if isinstance(config, Mapping):
            profile = config.get("profile")
            if isinstance(profile, str) and profile:
                profiles.append(profile)
            else:
                profiles.append("legacy_v1")
    return tuple(dict.fromkeys(profiles))


def compute_eval_provenance(
    rubric: Mapping[str, Any],
    samples: Sequence[Mapping[str, Any]],
    speech_metrics: Mapping[str, Any] | None = None,
    runtime_attestation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a compact provenance envelope binding rubric content, inputs, outputs, and speech profiles."""
    sample_inputs = [
        (
            sample.get("sample_id", ""),
            sample.get("prompt", ""),
            sample.get("reference", ""),
            bool(sample.get("reference_missing")),
        )
        for sample in samples
    ]
    sample_outputs = [
        (sample.get("sample_id", ""), sample.get("output", ""), sample["output_status"])
        if sample.get("output_status") is not None
        else (sample.get("sample_id", ""), sample.get("output", ""))
        for sample in samples
    ]
    result: dict[str, Any] = {
        "rubric_digest": compute_rubric_digest(rubric),
        "input_digest": stable_digest("eval_inputs", sample_inputs),
        "output_digest": stable_digest("eval_outputs", sample_outputs),
        "normalization_profiles": list(extract_speech_profiles(speech_metrics)),
    }
    if runtime_attestation is not None:
        result["runtime_attestation"] = dict(runtime_attestation)
    return result


_INFERENCE_FIELDS = (
    "chat_template", "system_prompt", "temperature", "top_p", "seed", "max_new_tokens",
    "quantization", "runtime_build",
)


def _inference_digest(fields: Mapping[str, Any]) -> str:
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_inference_provenance_lock(
    *, chat_template: str | None = None, system_prompt: str | None = None,
    temperature: float | None = None, top_p: float | None = None,
    seed: int | None = None, max_new_tokens: int | None = None,
    quantization: str | None = None, runtime_build: str | None = None,
) -> dict[str, Any]:
    """Preserve prompt and template whitespace because it can change tokenization."""
    for value in (seed, max_new_tokens):
        if value is not None and (isinstance(value, bool) or (isinstance(value, float) and not value.is_integer())):
            raise ValueError("Expected an integer seed or token limit")
    fields = {
        "chat_template": chat_template,
        "system_prompt": system_prompt,
        "temperature": None if temperature is None else float(temperature),
        "top_p": None if top_p is None else float(top_p),
        "seed": None if seed is None else int(seed),
        "max_new_tokens": None if max_new_tokens is None else int(max_new_tokens),
        "quantization": None if quantization is None else quantization.strip().lower(),
        "runtime_build": None if runtime_build is None else runtime_build.strip(),
    }
    return {**fields, "provenance_digest": _inference_digest(fields)}


def compare_inference_provenance(
    base_lock: Mapping[str, Any] | None, candidate_lock: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Reject incomplete or altered locks, even when their stored digests agree."""
    base, candidate = base_lock or {}, candidate_lock or {}
    mismatches = [
        key for key in _INFERENCE_FIELDS
        if key not in base or key not in candidate or base[key] != candidate[key]
    ]
    if any(all(lock.get(key) is None for key in _INFERENCE_FIELDS) for lock in (base, candidate)):
        mismatches.append("incomplete_inference_lock")
    if not mismatches:
        for lock in (base, candidate):
            try:
                digest = _inference_digest({key: lock[key] for key in _INFERENCE_FIELDS})
            except (TypeError, ValueError):
                digest = None
            if not digest or digest != lock.get("provenance_digest") or digest != base.get("provenance_digest"):
                mismatches.append("provenance_digest")
                break
    return {
        "comparable": not mismatches, "mismatched_fields": mismatches,
        "status": "NOT_COMPARABLE" if mismatches else "COMPARABLE",
    }
