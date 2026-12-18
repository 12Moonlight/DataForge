"""Replay in capture order against saved outputs or an explicit inference callable."""

from collections import Counter
from collections.abc import Callable, Mapping
from typing import Any

from dataforge_workbench.studio.eval_lab import (
    EvalRubricSpec,
    EvalSuiteRequest,
    grade_rubric_suite,
)

from .models import BehaviorCase
from .store import BehaviorStore


def _rubric(raw) -> EvalRubricSpec:
    if isinstance(raw, EvalRubricSpec):
        return raw
    if not isinstance(raw, dict):
        raise TypeError("Replay requires a rubric or a stored expected rule for every case")
    spec = raw if "rules" in raw else {"rules": [raw]}
    if not isinstance(spec["rules"], list) or not all(isinstance(r, dict) for r in spec["rules"]):
        raise ValueError("Invalid rubric rules")
    rules = [{"rule_id": f"rule-{i}", **rule} for i, rule in enumerate(spec["rules"])]
    return EvalRubricSpec.from_dict({"rubric_id": "behavior", "name": "Behavior", **spec, "rules": rules})


def _grade(case: BehaviorCase, output: str, rubric: EvalRubricSpec):
    sample = {"sample_id": case.case_id, "prompt": case.prompt, "output": output}
    if case.corrected_output and case.status == "approved":
        sample["reference"] = case.corrected_output
    return grade_rubric_suite(EvalSuiteRequest("Behavior", rubric, samples=(sample,))).samples[0]


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(row["outcome"] for row in rows)
    total = len(rows)
    summary: dict[str, Any] = {
        k: counts[k] for k in ("fixed", "still_failing", "regressed", "still_passing")
    }
    summary.update(
        total=total,
        baseline_pass_rate=(counts["still_passing"] + counts["regressed"]) / total if total else 0.0,
        candidate_pass_rate=(counts["still_passing"] + counts["fixed"]) / total if total else 0.0,
    )
    return summary


def replay_cases(
    store: BehaviorStore,
    candidate_outputs: Mapping[str, str] | None = None,
    *,
    adapter: Callable[[str, dict[str, Any]], str] | None = None,
    baseline_config: dict | None = None,
    candidate_config: dict | None = None,
    rubric: EvalRubricSpec | dict | None = None,
    split: str = "dev",
    include_holdout: bool = False,
) -> dict:
    if split not in ("dev", "train", "holdout", "all"):
        raise ValueError("Invalid replay split")
    if split == "all" and not include_holdout:
        raise ValueError("Explicit include_holdout=True is required to replay all splits")
    if split == "holdout":
        cases = store.list_cases(split="holdout")
    elif include_holdout:
        cases = store.list_cases()
    else:
        cases = store.list_cases(split="train")
    if not cases:
        raise ValueError("No cases to replay")
    if (adapter is None) == (candidate_outputs is None):
        raise ValueError("Supply either an adapter or candidate outputs")
    if candidate_outputs is not None and (
        not isinstance(candidate_outputs, Mapping)
        or set(candidate_outputs) != {c.case_id for c in cases}
        or not all(isinstance(output, str) for output in candidate_outputs.values())
    ):
        raise ValueError("Expected one text output per case ID")
    baseline = {"temperature": 0, "top_p": 1, **(baseline_config or {})}
    candidate = {**baseline, **(candidate_config or {})}
    rows = []
    for case in cases:
        spec = _rubric(case.expected_rule if rubric is None else rubric)
        if adapter is not None:
            before = adapter(case.prompt, baseline.copy())
            after = adapter(case.prompt, candidate.copy())
        else:
            before, after = case.bad_output, candidate_outputs[case.case_id]
        old, new = _grade(case, before, spec), _grade(case, after, spec)
        if old.passed:
            outcome = "still_passing" if new.passed else "regressed"
        else:
            outcome = "fixed" if new.passed else "still_failing"
        rows.append(
            {
                "case_id": case.case_id,
                "split": case.split,
                "outcome": outcome,
                "baseline": old.to_dict(),
                "candidate": new.to_dict(),
            }
        )
    dev_rows = [row for row in rows if row["split"] != "holdout"]
    holdout_rows = [row for row in rows if row["split"] == "holdout"]
    dev_summary = _summarize(dev_rows) if dev_rows else None
    holdout_summary = _summarize(holdout_rows) if holdout_rows else None
    if split == "holdout":
        summary = holdout_summary
    elif dev_summary is not None:
        summary = dev_summary
    else:
        summary = holdout_summary
    return {
        "cases": rows,
        "summary": summary,
        "dev_summary": dev_summary,
        "holdout_summary": holdout_summary,
        "splits": {
            "dev": dev_summary,
            "holdout": holdout_summary,
        },
    }
