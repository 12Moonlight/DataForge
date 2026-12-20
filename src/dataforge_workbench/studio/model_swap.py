"""Paired artifact evidence and confirmed transitions for a stable serving alias."""

import json
import re
from collections.abc import Callable, Mapping, Sequence

from dataforge_workbench.impact import mcnemar_exact_test

from .eval_lab import EvalRubricSpec, EvalSuiteRequest, grade_rubric_suite
from .models import StudioError, require_text, utc_now_iso
from .training_handoff import verify_artifact


def _sha(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise StudioError("DF618", "Expected a lowercase SHA-256 digest")
    return value


def _grade(case, output, rubric):
    sample = {"sample_id": case["case_id"], "prompt": case["prompt"], "output": output}
    return (
        grade_rubric_suite(EvalSuiteRequest("Swap", rubric, samples=(sample,)))
        .samples[0]
        .passed
    )


def compare_candidate_artifacts(
    baseline: Mapping,
    candidate: Mapping,
    eval_cases: Sequence[Mapping],
    config: dict,
) -> dict:
    """Grade paired outputs keyed by case_id using one Eval Lab rubric per case.

    Each run supplies sha256, eval_config, outputs and optionally a local path.
    Status describes observed changes, not statistical significance.
    """
    if not isinstance(config, dict) or not config:
        raise StudioError("DF618", "Evaluation config required")
    canonical = json.dumps(config, sort_keys=True, allow_nan=False)
    for run in (baseline, candidate):
        if (
            json.dumps(run.get("eval_config"), sort_keys=True, allow_nan=False)
            != canonical
        ):
            raise StudioError("DF618", "Evaluation config mismatch")
        digest = _sha(run["sha256"])
        if "path" in run:
            verify_artifact(run["path"], digest)

    if baseline["sha256"] == candidate["sha256"]:
        raise StudioError("DF618", "Expected distinct artifacts")

    buckets = {
        key: []
        for key in (
            "improved",
            "regressed",
            "insufficient_evidence",
            "still_passing",
            "still_failing",
        )
    }
    rows = []
    seen = set()
    coverage = set()
    for case in eval_cases:
        key = case["case_id"]
        split = case["split"]
        if key in seen or split not in ("unseen", "holdout", "regression"):
            raise StudioError("DF618", "Expected unique unseen or regression cases")
        seen.add(key)
        outputs = [run["outputs"].get(key) for run in (baseline, candidate)]
        before = after = None
        if all(isinstance(output, str) for output in outputs):
            rubric = EvalRubricSpec.from_dict(case["rubric"])
            before, after = (_grade(case, output, rubric) for output in outputs)
            coverage.add("unseen" if split == "holdout" else split)
            if before:
                outcome = "still_passing" if after else "regressed"
            else:
                outcome = "improved" if after else "still_failing"
        else:
            outcome = "insufficient_evidence"
        rows.append(
            {
                "case_id": key,
                "split": split,
                "baseline_passed": before,
                "candidate_passed": after,
                "outcome": outcome,
            }
        )
        buckets[outcome].append(key)

    status = "insufficient_evidence"
    if buckets["regressed"]:
        status = "regressed"
    elif (
        buckets["improved"]
        and len(coverage) == 2
        and not buckets["insufficient_evidence"]
    ):
        status = "improved"
    return {
        "status": status,
        "buckets": buckets,
        "cases": rows,
        "eval_config": json.loads(canonical),
        "baseline_sha256": baseline["sha256"],
        "candidate_sha256": candidate["sha256"],
        "mcnemar": mcnemar_exact_test(
            len(buckets["improved"]), len(buckets["regressed"])
        ),
    }


class ModelSwapController:
    """Record a transition only after the serving integration reports the target digest."""

    def __init__(self, api_model_id: str, active_sha256: str):
        self.api_model_id = require_text(api_model_id, "api_model_id")
        self.active_sha256 = _sha(active_sha256)
        self.previous_sha256 = None
        self.history = []

    def swap(
        self,
        candidate_sha256: str,
        *,
        confirmed: bool,
        served_sha256_fn: Callable[[], str],
    ):
        return self._transition("swap", candidate_sha256, confirmed, served_sha256_fn)

    def rollback(self, *, confirmed: bool, served_sha256_fn: Callable[[], str]):
        return self._transition(
            "rollback", self.previous_sha256, confirmed, served_sha256_fn
        )

    def _transition(self, action, target, confirmed, served_sha256_fn):
        if confirmed is not True:
            raise StudioError("DF618", "Explicit confirmation required")
        if target is None or _sha(target) == self.active_sha256:
            raise StudioError("DF618", "No distinct target artifact")
        served = served_sha256_fn()
        if served != target:
            raise StudioError("DF618", "Served SHA-256 mismatch")
        receipt = {
            "action": action,
            "api_model_id": self.api_model_id,
            "verified": True,
            "previous_sha256": self.active_sha256,
            "active_sha256": target,
            "served_sha256": served,
            "timestamp": utc_now_iso(),
        }
        self.previous_sha256, self.active_sha256 = self.active_sha256, target
        self.history.append(receipt.copy())
        return receipt
