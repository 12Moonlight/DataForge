"""Offline pair selection. Probability rules expose distributions without drawing a sample."""

from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction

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


# The evidence document differs from the original UI fixture on Q6 and Q7.
DOC_CANDIDATES = {
    "B": _DEFAULT["B"],
    "C": (0, 1, 0, 0, 0, 1, 1, 1),
    "D": (1, 1, 0, 1, 0, 0, 1, 0),
}
LEGACY = "m2n2.legacy_count.v1"
SHARED = "m2n2.shared_credit_binary.v1"
PAPER = "m2n2.paper_eq4.v1"


def _competition(z, alpha):
    """Eq. 5 extension. Non-integral powers generally have no rational form."""
    if alpha == int(alpha):
        return z ** int(alpha)
    if isinstance(z, float):
        return z**alpha
    with localcontext() as ctx:
        ctx.prec = 80
        base = Decimal(z.numerator) / Decimal(z.denominator)
        exponent = Decimal(alpha.numerator) / Decimal(alpha.denominator)
        return Fraction(base**exponent)


def m2n2_weights(algorithm_id, params, number):
    """Eq. 3 sums the entire archive, including A. Eq. 4 uses alpha=1."""
    if algorithm_id not in (LEGACY, SHARED, PAPER) or (
        "A" in params and "anchor" in params
    ):
        raise ValueError("Unknown operator or ambiguous anchor")
    rows = params.get(
        "candidates", _DEFAULT if algorithm_id == LEGACY else DOC_CANDIDATES
    )
    anchor = params.get("anchor", params.get("A", _A))
    domain = params.get("domain", "binary")
    if domain not in ("binary", "continuous") or (
        domain != "binary" and algorithm_id != PAPER
    ):
        raise ValueError("Expected binary scores for binary operators")
    if (
        not isinstance(rows, dict)
        or not rows
        or any(not isinstance(k, str) or not k or k == "A" for k in rows)
    ):
        raise ValueError("Invalid candidates")
    if not isinstance(anchor, (list, tuple)) or not anchor:
        raise ValueError("Invalid anchor")

    def scores(row):
        if not isinstance(row, (list, tuple)) or len(row) != len(anchor):
            raise ValueError("Score vector length mismatch")
        values = [number(x) for x in row]
        if any(
            not 0 <= x <= 1 or (domain == "binary" and x not in (0, 1)) for x in values
        ):
            raise ValueError("Invalid scores for declared domain")
        return values

    a = scores(anchor)
    candidates = {k: scores(row) for k, row in rows.items()}
    zero, one = number(0), number(1)
    weights = dict.fromkeys(rows, zero)
    if algorithm_id == PAPER:
        alpha = number(params["alpha"])
        eps = number(params["eps"])
        capacity = params["capacity"]
        if (
            not isinstance(capacity, (list, tuple))
            or len(capacity) != len(a)
            or eps < 0
            or not 0 <= alpha <= 64
        ):
            raise ValueError("Invalid capacity, eps or alpha")
    for j, base in enumerate(a):
        z = base + sum(row[j] for row in candidates.values())
        if algorithm_id == PAPER:
            c = number(capacity[j])
            if c < 0:
                raise ValueError("Negative capacity")
            denominator = _competition(z, alpha) + eps
            factor = c / denominator if denominator else zero
        elif algorithm_id == SHARED:
            factor = one / z if z else zero
        else:
            factor = one
        for key, row in candidates.items():
            weights[key] += factor * max(row[j] - base, zero)
    return weights
