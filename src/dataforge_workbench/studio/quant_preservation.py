"""Export plans only. Verify actual tensor names and precision after conversion."""

import json
import os
import re
import tempfile
from pathlib import Path

_PRECISIONS = ("Q5_0", "Q5_1", "Q5_K", "Q6_K", "Q8_0", "F16", "BF16", "F32")
_PROJECTIONS = {
    "o_proj": "attn_output",
    "q_proj": "attn_q",
    "k_proj": "attn_k",
    "v_proj": "attn_v",
    "down_proj": "ffn_down",
    "up_proj": "ffn_up",
    "gate_proj": "ffn_gate",
}


def _names(edited_tensors):
    if isinstance(edited_tensors, (str, bytes)):
        raise TypeError("Pass a collection of tensor names")
    names = set()
    for name in edited_tensors:
        if not isinstance(name, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", name
        ):
            raise ValueError("Invalid tensor name")
        names.add(name)
    return sorted(names)


def load_surgery_receipt_edited_tensors(checkpoint_dir_or_receipt) -> list[str]:
    """Return validated names. A malformed receipt must not silently disable pinning."""
    path = Path(checkpoint_dir_or_receipt)
    if path.is_dir():
        path /= "surgery_receipt.json"
    if path.is_symlink():
        raise ValueError("Expected a regular surgery receipt")
    if not path.exists():
        return []
    if not path.is_file():
        raise ValueError("Expected a regular surgery receipt")
    with path.open("rb") as stream:
        data = stream.read(4_194_305)
    if len(data) > 4_194_304:
        raise ValueError("Surgery receipt exceeds 4 MiB")
    receipt = json.loads(data)
    if not isinstance(receipt, dict) or not isinstance(
        receipt.get("edited_tensors", []), list
    ):
        raise ValueError("Invalid surgery receipt")  # noqa: TRY004 - malformed file data
    return _names(receipt.get("edited_tensors", []))


def _gguf_name(name):
    """Map common HF decoder weights. Other architectures need GGUF names."""
    if name in ("lm_head.weight", "model.lm_head.weight"):
        return "output.weight"
    if name in ("embed_tokens.weight", "model.embed_tokens.weight"):
        return "token_embd.weight"
    match = re.fullmatch(
        r"(?:model\.)?layers\.(\d+)\.(?:self_attn|mlp)\.(shared_experts?\.)?(\w+)\.weight",
        name,
    )
    if match:
        layer, shared, projection = match.groups()
        if projection in _PROJECTIONS:
            suffix = "_shexp" if shared else ""
            return f"blk.{layer}.{_PROJECTIONS[projection]}{suffix}.weight"
    return name


def build_gguf_tensor_type_rules(
    edited_tensors, *, default_high_precision="Q6_K", critical_precision="Q8_0"
):
    """Return exact llama.cpp regex overrides for the supplied tensors only."""
    if (
        default_high_precision not in _PRECISIONS
        or critical_precision not in _PRECISIONS
    ):
        raise ValueError("Unsupported high precision GGML type")
    names = _names(edited_tensors)
    rules = []
    for tensor in sorted({_gguf_name(n) for n in names}):
        critical = any(
            part
            in {
                "o_proj",
                "down_proj",
                "shared_expert",
                "shared_experts",
                "lm_head",
                "embed_tokens",
                "attn_output",
                "ffn_down",
                "ffn_down_exps",
                "output",
                "token_embd",
            }
            or part.endswith("_shexp")
            for part in tensor.split(".")
        )
        precision = critical_precision if critical else default_high_precision
        pattern = "^" + re.escape(tensor) + "$"
        rules.append(
            {
                "tensor": tensor,
                "critical": critical,
                "precision": precision,
                "pattern": pattern,
            }
        )
    return {
        "edited_tensors": names,
        "rules": rules,
        "lines": [f"{r['pattern']}={r['precision']}" for r in rules],
    }


def write_gguf_tensor_type_file(
    path, edited_tensors, *, default_high_precision="Q6_K", critical_precision="Q8_0"
):
    """Validate before atomic replacement. Never follow a destination symlink."""
    plan = build_gguf_tensor_type_rules(
        edited_tensors,
        default_high_precision=default_high_precision,
        critical_precision=critical_precision,
    )
    path = Path(path)
    if not plan["lines"] or path.is_symlink():
        raise ValueError("Expected nonempty rules and a regular destination")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(("\n".join(plan["lines"]) + "\n").encode("ascii"))
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return {**plan, "path": str(path)}


def build_mlx_quant_preservation_plan(edited_tensors, *, base_bits=4, edited_bits=6):
    """A built-in predicate alone does not guarantee coverage of edited layers."""
    if (
        type(base_bits) is not int
        or type(edited_bits) is not int
        or (base_bits, edited_bits) not in ((3, 4), (3, 6), (4, 6), (2, 6))
    ):
        raise ValueError("Unsupported MLX mixed-precision predicate")
    names = _names(edited_tensors)
    return {
        "base_bits": base_bits,
        "edited_bits": edited_bits,
        "predicate": f"mixed_{base_bits}_{edited_bits}",
        "affected_tensors": names,
        "overrides": {n.removesuffix(".weight"): edited_bits for n in names},
        "dwq": {
            "recommended": bool(names),
            "requires_calibration": True,
            "guidance": "Calibrate on representative data and compare edited behavior before and after export.",
        },
    }
