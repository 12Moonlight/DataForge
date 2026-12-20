"""Offline pair selection. Probability rules expose distributions without drawing a sample."""

from __future__ import annotations

_A = (1, 1, 1, 1, 1, 0, 0, 0)
_DEFAULT = {
    "B": (1, 1, 1, 1, 1, 1, 0, 0),
    "C": (0, 1, 0, 0, 0, 0, 1, 1),
    "D": (1, 1, 0, 1, 0, 0, 0, 0),
}


def simulate_m2n2(rule="complementarity", candidates=_DEFAULT) -> dict:
    """Take candidate IDs mapped to eight binary answers, keeping A fixed."""
    if rule not in ("highest_score", "uniform", "complementarity"):
        raise ValueError(f"Unknown selection rule: {rule}")
    if not candidates or not isinstance(candidates, dict):
        raise ValueError("Expected nonempty candidates")
    for name, answers in candidates.items():
        if not isinstance(name, str) or not name or name == "A":
            raise ValueError("Invalid candidate ID")
        if (
            not isinstance(answers, (list, tuple))
            or len(answers) != 8
            or any(v not in (0, 1) for v in answers)
        ):
            raise ValueError("Each candidate needs eight binary answers")

    scores = {"A": sum(_A), **{name: sum(row) for name, row in candidates.items()}}
    counts = dict.fromkeys(candidates, 0)
    questions = []
    for i, correct in enumerate(_A):
        answers = {name: bool(row[i]) for name, row in candidates.items()}
        solvers = [name for name, solved in answers.items() if solved]
        for name in solvers:
            counts[name] += 1 - correct
        if rule == "uniform":
            contributors, why = [], "Uniform sampling ignores answers."
        elif rule == "highest_score":
            contributors, why = solvers, "Each correct candidate gains one point."
        elif correct:
            contributors, why = [], "A already answers correctly."
        else:
            contributors, why = (
                solvers,
                "Each solver covers one miss by A."
                if solvers
                else "Nobody covers this miss.",
            )
        questions.append(
            {
                "question": f"Q{i + 1}",
                "A": bool(correct),
                **answers,
                "contributors": contributors,
                "explanation": why,
            }
        )

    edge = selected = None
    tied = []
    if rule == "highest_score":
        best = max(scores[c] for c in candidates)
        leaders = sorted(c for c in candidates if scores[c] == best)
        selected = leaders[0]
        if len(leaders) > 1:
            tied, edge = leaders, "tie"
        weights = {c: int(c == selected) for c in candidates}
        explanation = "Highest total wins. Equal scores use ascending candidate ID."
    elif rule == "uniform":
        weights = dict.fromkeys(candidates, 1)
        explanation = "Every candidate has equal probability."
    else:
        weights = counts
        explanation = "Weight equals the number of missed questions covered."
    total = sum(weights.values())
    probabilities = None
    if total:
        probabilities = {c: w / total for c, w in weights.items()}
        largest = max(probabilities, key=probabilities.get)
        probabilities[largest] += 1.0 - sum(probabilities.values())
    else:
        edge = "zero_complementarity_weight"
        explanation = "No candidate covers a miss by A, so no distribution is defined."
    return {
        "rule": rule,
        "selected_candidate": selected,
        "probabilities": probabilities,
        "per_question": questions,
        "scores": scores,
        "complementarity_counts": counts,
        "edge_case": edge,
        "tied_candidates": tied,
        "explanation": explanation,
        "creates_model_files": False,
    }
