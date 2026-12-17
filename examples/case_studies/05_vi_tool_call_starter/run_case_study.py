"""Chấm câu trả lời có sẵn và so sánh theo từng câu hỏi, hoàn toàn ngoại tuyến."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from dataforge_workbench.impact import ImpactService
from dataforge_workbench.studio.eval_lab import (
    EvalRubricRule,
    EvalRubricSpec,
    EvalSuiteRequest,
    grade_rubric_suite,
)

HERE = Path(__file__).resolve().parent


def run():
    spec = json.loads((HERE / "rubric.json").read_text(encoding="utf-8"))
    rules = tuple(EvalRubricRule(**rule) for rule in spec.pop("rules"))
    rubric = EvalRubricSpec(**spec, rules=rules)
    with TemporaryDirectory() as temp, ImpactService(Path(temp) / "workspace") as service:
        root = Path(temp)
        ids = []
        for label in ("baseline", "candidate"):
            lines = (HERE / f"{label}.jsonl").read_text(encoding="utf-8").splitlines()
            samples = tuple(json.loads(line) for line in lines)
            graded = grade_rubric_suite(EvalSuiteRequest("Thời tiết", rubric, samples=samples))
            # Synthetic identifiers only. No weights are loaded or executed.
            artifact = root / f"{label}.gguf"
            artifact.write_bytes(b"GGUF" + label.encode())
            artifact_id = service.import_artifact(artifact)["artifact"]["artifact_id"]
            report = root / f"{label}.jsonl"
            report.write_text("".join(
                json.dumps({"id": row.sample_id, "passed": row.passed, "score": row.score}) + "\n"
                for row in graded.samples
            ), encoding="utf-8")
            result = service.ingest_eval(artifact_id, report, split="held_out")
            ids.append(result["eval_run"]["eval_id"])
        comparison = service.compare_evals(*ids, min_samples=4)
        gate = service.run_gate(comparison["comparison_id"])
        return {
            "rules": [rule.kind for rule in rules],
            "comparison": {key: comparison[key] for key in (
                "n_paired", "baseline_pass_rate", "candidate_pass_rate", "matrix",
            )},
            "verdict": gate["verdict"], "reasons": gate["reasons"],
        }


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, indent=2))
