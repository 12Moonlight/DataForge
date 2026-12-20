"""DF-081: Skill-bucketed multilingual (VI/EN) canary regression analysis."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

SUPPORTED_LANGUAGES = frozenset({"vi", "en", "other"})


def analyze_skill_buckets(
    paired_samples: Sequence[Mapping[str, Any]],
    *,
    per_bucket_max_pass_to_fail: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Compute per-(skill_bucket, language) pass-to-fail regressions without hiding them in totals.

    Each sample expects:
      - sample_id: str
      - baseline_passed: bool
      - candidate_passed: bool
      - skill_bucket: str (defaults to "general")
      - language: "vi" | "en" | "other" (defaults to "other")
    """
    buckets: dict[str, dict[str, Any]] = {}
    base_total = cand_total = 0

    for item in paired_samples:
        bucket = str(item.get("skill_bucket") or "general").strip() or "general"
        lang = str(item.get("language") or "other").strip().lower()
        if lang not in SUPPORTED_LANGUAGES:
            lang = "other"
        b_pass = bool(item.get("baseline_passed"))
        c_pass = bool(item.get("candidate_passed"))
        base_total += int(b_pass)
        cand_total += int(c_pass)

        entry = buckets.setdefault(
            bucket,
            {
                "skill_bucket": bucket,
                "languages": set(),
                "total": 0,
                "baseline_passed": 0,
                "candidate_passed": 0,
                "pass_to_fail": 0,
                "fail_to_pass": 0,
                "regression_sample_ids": [],
            },
        )
        entry["languages"].add(lang)
        entry["total"] += 1
        entry["baseline_passed"] += int(b_pass)
        entry["candidate_passed"] += int(c_pass)
        if b_pass and not c_pass:
            entry["pass_to_fail"] += 1
            entry["regression_sample_ids"].append(str(item.get("sample_id", "")))
        elif not b_pass and c_pass:
            entry["fail_to_pass"] += 1

    limits = dict(per_bucket_max_pass_to_fail or {})
    breakdown: dict[str, dict[str, Any]] = {}
    bucket_failures: list[str] = []
    hidden_regression_buckets: list[str] = []
    overall_non_regressing = cand_total >= base_total

    for name in sorted(buckets):
        raw = buckets[name]
        total = raw["total"]
        b_rate = raw["baseline_passed"] / total if total else 0.0
        c_rate = raw["candidate_passed"] / total if total else 0.0
        row = {
            "skill_bucket": name,
            "languages": sorted(raw["languages"]),
            "total": total,
            "baseline_passed": raw["baseline_passed"],
            "candidate_passed": raw["candidate_passed"],
            "baseline_pass_rate": round(b_rate, 6),
            "candidate_pass_rate": round(c_rate, 6),
            "pass_rate_delta": round(c_rate - b_rate, 6),
            "pass_to_fail": raw["pass_to_fail"],
            "fail_to_pass": raw["fail_to_pass"],
            "regression_sample_ids": raw["regression_sample_ids"],
            "max_pass_to_fail": limits.get(name, limits.get("*")),
            "regressed": raw["pass_to_fail"] > 0,
        }
        threshold = row["max_pass_to_fail"]
        if threshold is not None and raw["pass_to_fail"] > threshold:
            bucket_failures.append(
                f"bucket_regression: {name} pass_to_fail={raw['pass_to_fail']} exceeds {threshold}"
            )
        if overall_non_regressing and raw["pass_to_fail"] > 0:
            hidden_regression_buckets.append(name)
        breakdown[name] = row

    return {
        "total_samples": len(paired_samples),
        "baseline_total_passed": base_total,
        "candidate_total_passed": cand_total,
        "overall_tie_or_gain": overall_non_regressing,
        "hidden_regression_buckets": hidden_regression_buckets,
        "bucket_breakdown": breakdown,
        "bucket_failures": bucket_failures,
        "verdict": "FAIL" if bucket_failures else "PASS",
    }
