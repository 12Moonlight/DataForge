"""Reproducible JSON exports. Impact pass/fail measures completion only."""

import json
from pathlib import Path

from ..studio.models import atomic_write_text, stable_digest


def to_impact_eval_rows(bundle: dict) -> list[dict]:
    spec = bundle["spec"]
    rows = []
    for run in bundle["all_runs"]:
        index = run["prompt_index"]
        prompt = spec["prompts"][index]
        identity = [bundle["params"], prompt, index, run["phase"], run["repeat"]]
        passed = bool(run["completed"]) and run.get("error") is None
        rows.append(
            {
                "sample_id": stable_digest("trial", identity),
                "prompt": prompt,
                "source_group_id": stable_digest("prompt", prompt),
                "passed": passed,
                "score": float(passed),
                "metadata": {"engine": spec["baseline_engine_label"], **run},
            }
        )
    return rows


def export_benchmark_bundle(bundle: dict, out=None, *, impact_out=None) -> dict:
    if out and impact_out and Path(out).resolve() == Path(impact_out).resolve():
        raise ValueError("Use distinct output files")

    def encode(value):
        return (
            json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
            + "\n"
        )

    if out:
        atomic_write_text(out, encode(bundle))
    if impact_out:
        rows = to_impact_eval_rows(bundle)
        text = (
            "".join(map(encode, rows))
            if Path(impact_out).suffix.lower() == ".jsonl"
            else encode(rows)
        )
        atomic_write_text(impact_out, text)
    return bundle
