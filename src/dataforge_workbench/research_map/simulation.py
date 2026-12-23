"""Data-only simulation descriptors and built-in numeric operators."""

import re
from dataclasses import dataclass, field

from .exact_oracle import (
    ALGORITHM_REGISTRY,
    LOSS,
    SOFTMAX,
    ScoringIR,
    evaluate_ir_float64,
)
from .m2n2_sim import PAPER

ALLOWED_WIDGETS = (
    "slider",
    "select",
    "toggle",
    "number",
    "table",
    "bar_chart",
    "line_chart",
    "symbol_table",
    "prediction_card",
)
ORIGIN_TAGS = ("paper_method", "simplified_illustration", "user_variant")


def _symbols(algorithm_id):
    if algorithm_id == SOFTMAX:
        return {"x": "logits", "T": "temperature", "p": "probabilities"}
    if algorithm_id == LOSS:
        return {"L_i": "losses", "n_i": "group_sizes", "L": "loss"}
    symbols = {
        "s_A": "anchor",
        "s_B": "candidates",
        "g": "weights",
        "p": "probabilities",
    }
    if algorithm_id == PAPER:
        symbols.update({"c": "capacity", "α": "alpha", "ε": "eps"})
    return symbols


def _passive(value, depth=0):
    if depth > 32:
        raise ValueError("Nested widget limit")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or re.search(
                r"[<>]|html|^script|javascript|vbscript|^on|^code$|^js$|^style$|^src|^href|^url|^iframe|^eval$|^handler$|^callback$",
                key,
                re.IGNORECASE,
            ):
                raise ValueError("Unsafe simulation field")
            if key in ("type", "widget", "kind") and item not in ALLOWED_WIDGETS:
                raise ValueError("Unsupported widget")
            _passive(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _passive(item, depth + 1)
    elif isinstance(value, str):
        if re.search(r"[<>]|javascript\s*:|data\s*:", value, re.IGNORECASE):
            raise ValueError("Unsafe simulation string")
    elif value is not None and type(value) not in (int, float, bool):
        raise ValueError("Expected data only")


@dataclass
class SimulationSpec:
    algorithm_id: str
    widgets: list = field(default_factory=list)
    origin: str = "simplified_illustration"
    symbol_code_map: dict = field(default_factory=dict)
    prediction_prompt: str | None = None

    def __post_init__(self):
        self.validate()

    def validate(self):
        if (
            not isinstance(self.algorithm_id, str)
            or self.algorithm_id not in ALGORITHM_REGISTRY
            or self.origin not in ORIGIN_TAGS
        ):
            raise ValueError("Unknown operator or origin")
        if not isinstance(self.widgets, (list, tuple)) or not isinstance(
            self.symbol_code_map, dict
        ):
            raise TypeError("Invalid simulation descriptor")
        for widget in self.widgets:
            kind = (
                widget.get("type", widget.get("kind", widget.get("widget")))
                if isinstance(widget, dict)
                else widget
            )
            if kind not in ALLOWED_WIDGETS:
                raise ValueError("Unsupported widget")
        _passive(vars(self))
        return self


def run_declarative_simulation(spec, params):
    if isinstance(spec, dict):
        try:
            spec = SimulationSpec(**spec)
        except TypeError as exc:
            raise ValueError("Invalid simulation descriptor") from exc
    if not isinstance(spec, SimulationSpec) or not isinstance(params, dict):
        raise TypeError("Expected spec and parameter object")
    spec.validate()
    params = params.copy()
    prediction = params.pop("prediction", None)
    _passive(params)
    result = evaluate_ir_float64(ScoringIR(spec.algorithm_id, params))
    values = result.get("probabilities", result) or {}
    rows = [{"label": name, "value": value} for name, value in values.items()]
    origin = (
        "user_variant"
        if spec.algorithm_id == PAPER and params["alpha"] != 1
        else spec.origin
    )
    output = {
        "algorithm_id": spec.algorithm_id,
        "origin": origin,
        "tables": [rows],
        "chart_series": [{"labels": list(values), "values": list(values.values())}],
        "symbol_code_map": spec.symbol_code_map or _symbols(spec.algorithm_id),
        **result,
    }
    if spec.prediction_prompt:
        _passive(prediction)
        output["prediction"] = {
            "prompt": spec.prediction_prompt,
            "answer": prediction,
            "matches": None
            if prediction is None
            else isinstance(prediction, str)
            and prediction in values
            and values[prediction] == max(values.values()),
        }
    return output
