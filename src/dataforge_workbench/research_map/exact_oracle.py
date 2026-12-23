"""Small scoring IR. Rational operations are exact. Transcendentals use Decimal references."""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import product

from .m2n2_sim import _A, _DEFAULT, DOC_CANDIDATES, LEGACY, PAPER, SHARED, m2n2_weights

SOFTMAX = "temperature_softmax_routing.v1"
LOSS = "weighted_loss_aggregation.v1"
ALGORITHM_REGISTRY = {
    LEGACY: ("anchor", "A", "candidates", "domain", "zero_weight_policy"),
    SHARED: ("anchor", "A", "candidates", "domain", "zero_weight_policy"),
    PAPER: (
        "anchor",
        "A",
        "candidates",
        "domain",
        "zero_weight_policy",
        "alpha",
        "capacity",
        "eps",
    ),
    SOFTMAX: ("logits", "temperature"),
    LOSS: ("losses", "group_sizes", "reduction"),
}


@dataclass
class ScoringIR:
    algorithm_id: str
    params: dict = field(default_factory=dict)


def _rational(x):
    if type(x) in (int, Fraction):
        return Fraction(x)
    if type(x) is not float:
        raise ValueError("Expected finite numeric input")
    return Fraction(str(x))


def _float(x):
    if type(x) not in (int, float, Fraction):
        raise ValueError("Expected numeric input")
    value = float(x)
    if not math.isfinite(value):
        raise ValueError("Expected finite float")
    return value


def _softmax(p, number):
    raw = p["logits"]
    if isinstance(raw, (list, tuple)):
        raw = {str(i): v for i, v in enumerate(raw)}
    if (
        not isinstance(raw, dict)
        or not raw
        or any(not isinstance(k, str) or not k for k in raw)
    ):
        raise ValueError("Expected logits")
    logits = {k: number(v) for k, v in raw.items()}
    t = number(p["temperature"])
    if t <= 0:
        raise ValueError("Temperature must be positive")
    peak = max(logits.values())
    if number is _float:
        return {k: math.exp((x - peak) / t) for k, x in logits.items()}
    # Rationalize high-precision exponentials before exact normalization.
    with localcontext() as ctx:
        ctx.prec = 80

        def exp(x):
            if x < -1000:
                return Fraction(0)
            return Fraction((Decimal(x.numerator) / Decimal(x.denominator)).exp())

        return {k: exp((x - peak) / t) for k, x in logits.items()}


def _loss(p, number):
    losses, sizes = p["losses"], p["group_sizes"]
    if (
        not isinstance(losses, (list, tuple))
        or not isinstance(sizes, (list, tuple))
        or not losses
        or len(sizes) != len(losses)
        or any(type(n) != int or n <= 0 for n in sizes)
    ):
        raise ValueError("Expected one positive group size per mean loss")
    means = [number(x) for x in losses]
    macro = sum(means) / len(means)
    micro = sum(x * n for x, n in zip(means, sizes, strict=True)) / sum(sizes)
    if number is _float and not (math.isfinite(macro) and math.isfinite(micro)):
        raise ValueError("Nonfinite loss")
    result = {"macro": macro, "micro": micro}
    reduction = p.get("reduction", "macro")
    if reduction not in result:
        raise ValueError("Invalid reduction")
    return result | {"loss": result[reduction]}


def _evaluate(ir, number):
    if isinstance(ir, dict):
        ir = ScoringIR(**ir)
    if not isinstance(ir, ScoringIR):
        raise TypeError("Expected ScoringIR")
    key, p = ir.algorithm_id, ir.params
    if (
        key not in ALGORITHM_REGISTRY
        or not isinstance(p, dict)
        or p.keys() - set(ALGORITHM_REGISTRY[key])
    ):
        raise ValueError("Unknown algorithm or parameters")
    if key == LOSS:
        return _loss(p, number)
    policy = (
        p["zero_weight_policy"]
        if key == PAPER
        else p.get("zero_weight_policy", "select_none")
    )
    if policy not in ("uniform", "error", "select_none"):
        raise ValueError("Invalid zero_weight_policy")
    weights = _softmax(p, number) if key == SOFTMAX else m2n2_weights(key, p, number)
    total = sum(weights.values())
    if number is _float and not math.isfinite(total):
        raise ValueError("Nonfinite weight")
    if total:
        probs = {k: v / total for k, v in weights.items()}
    elif policy == "uniform":
        probs = dict.fromkeys(weights, number(1) / len(weights))
    elif policy == "error":
        raise ValueError("Zero total weight")
    else:
        probs = None
    return {"weights": weights, "probabilities": probs}


def _run(ir, number):
    try:
        return _evaluate(ir, number)
    except (KeyError, TypeError, ArithmeticError) as exc:
        raise ValueError(f"Invalid scoring inputs: {exc}") from exc


def evaluate_ir_exact(ir):
    return _run(ir, _rational)


def evaluate_ir_float64(ir):
    return _run(ir, _float)


def _bits(x):
    magnitude = struct.unpack(">Q", struct.pack(">d", abs(x)))[0]
    return -magnitude if x < 0 else magnitude


def compare_exact_vs_float64(ir, tolerance=1e-12):
    reference, actual = evaluate_ir_exact(ir), evaluate_ir_float64(ir)
    errors = []

    def compare(x, y):
        if isinstance(x, dict) and isinstance(y, dict):
            for key in x:
                compare(x[key], y[key])
        elif x is not None or y is not None:
            if x is None or y is None or not math.isfinite(y):
                raise ValueError("Incompatible float result")
            errors.append(
                (
                    float(abs(x - Fraction.from_float(y))),
                    abs(_bits(float(x)) - _bits(y)),
                )
            )

    compare(reference, actual)
    maximum = max(e for e, _ in errors)
    return {
        "max_abs_error": maximum,
        "ulp_delta": max(u for _, u in errors),
        "within_tolerance": maximum <= tolerance,
    }


def check_simplex_sum(probabilities):
    return (
        bool(probabilities)
        and all(x >= 0 for x in probabilities.values())
        and math.isclose(sum(probabilities.values()), 1, rel_tol=1e-12)
    )


def _rows(ir):
    if ir.algorithm_id == SOFTMAX:
        logits = ir.params["logits"]
        return (
            logits
            if isinstance(logits, dict)
            else {str(i): x for i, x in enumerate(logits)}
        )
    return ir.params.get(
        "candidates", _DEFAULT if ir.algorithm_id == LEGACY else DOC_CANDIDATES
    )


def check_candidate_permutation_invariance(ir):
    field_name = "logits" if ir.algorithm_id == SOFTMAX else "candidates"
    rows = _rows(ir)
    flipped = dict(reversed(list(rows.items())))
    return evaluate_ir_exact(ir) == evaluate_ir_exact(
        ScoringIR(ir.algorithm_id, ir.params | {field_name: flipped})
    )


def check_positive_scale_invariance(ir, scale=2):
    if scale <= 0 or (
        ir.algorithm_id in (LOSS, LEGACY, SHARED)
        and (type(scale) is not int or scale > 1024)
    ):
        raise ValueError("Expected positive scale")
    p = ir.params.copy()
    if ir.algorithm_id == SOFTMAX:
        p["logits"] = {k: _rational(x) * scale for k, x in _rows(ir).items()}
        p["temperature"] = _rational(p["temperature"]) * scale
    elif ir.algorithm_id == LOSS:
        p["group_sizes"] = [n * scale for n in p["group_sizes"]]
    elif ir.algorithm_id == PAPER:
        p["capacity"] = [_rational(x) * scale for x in p["capacity"]]
    else:
        # Repeat each question equally, preserving binary scores.
        p["anchor"] = p.get("anchor", p.pop("A", _A)) * scale
        p["candidates"] = {k: v * scale for k, v in _rows(ir).items()}
    other = ScoringIR(ir.algorithm_id, p)
    before, after = evaluate_ir_exact(ir), evaluate_ir_exact(other)
    return before.get("probabilities", before) == after.get("probabilities", after)


def check_dominance(ir):
    rows = _rows(ir)
    if ir.algorithm_id == SOFTMAX:
        rows = {k: [x] for k, x in rows.items()}
    w = evaluate_ir_exact(ir)["weights"]
    return all(
        w[i] >= w[j]
        for i in rows
        for j in rows
        if all(a >= b for a, b in zip(rows[i], rows[j], strict=True))
    )


def verify_m2n2_exhaustive_3x3():
    defined = mismatches = false_positives = failures = 0
    for bits in product((0, 1), repeat=9):
        rows = {k: bits[i : i + 3] for k, i in zip("BCD", (0, 3, 6), strict=True)}
        params = {"anchor": [0] * 3, "candidates": rows}
        ir = ScoringIR(SHARED, params)
        shared = evaluate_ir_exact(ir)["probabilities"]
        legacy = evaluate_ir_exact(ScoringIR(LEGACY, params))["probabilities"]
        if shared is None:
            continue
        defined += 1
        if legacy != shared:
            mismatches += 1
            false_positives += legacy["C"] == shared["C"]
        if not (
            check_simplex_sum(shared)
            and check_candidate_permutation_invariance(ir)
            and check_positive_scale_invariance(ir)
            and check_dominance(ir)
        ):
            failures += 1
    return {
        "total_cases": 512,
        "defined_cases": defined,
        "legacy_vs_shared_mismatches": mismatches,
        "c_match_false_positives": false_positives,
        "property_failures": failures,
    }


def verify_non_m2n2():
    soft = ScoringIR(SOFTMAX, {"logits": {"x": 10000, "y": 9999}, "temperature": 2})
    loss = ScoringIR(LOSS, {"losses": [1, 3], "group_sizes": [1, 3]})
    values = evaluate_ir_exact(loss)
    return {
        SOFTMAX: compare_exact_vs_float64(soft)
        | {
            "simplex": check_simplex_sum(evaluate_ir_exact(soft)["probabilities"]),
            "scale": check_positive_scale_invariance(soft),
            "permutation": check_candidate_permutation_invariance(soft),
        },
        LOSS: compare_exact_vs_float64(loss)
        | {
            "scale": check_positive_scale_invariance(loss),
            "diverges": values["macro"] != values["micro"],
        },
    }
