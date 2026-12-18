import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from dataforge_workbench.studio.finetune_export import render_model_export_script
from dataforge_workbench.studio.quant_preservation import (
    build_gguf_tensor_type_rules,
    build_mlx_quant_preservation_plan,
    load_surgery_receipt_edited_tensors,
    write_gguf_tensor_type_file,
)


@pytest.mark.parametrize(
    "source,target",
    [
        ("model.layers.1.self_attn.o_proj.weight", "blk.1.attn_output.weight"),
        ("model.layers.1.mlp.down_proj.weight", "blk.1.ffn_down.weight"),
        (
            "model.layers.1.mlp.shared_expert.up_proj.weight",
            "blk.1.ffn_up_shexp.weight",
        ),
        ("model.embed_tokens.weight", "token_embd.weight"),
        ("lm_head.weight", "output.weight"),
    ],
)
def test_critical(source, target):
    plan = build_gguf_tensor_type_rules([source, target])
    assert plan["lines"] == ["^" + re.escape(target) + "$=Q8_0"]
    assert plan["rules"][0]["critical"]


def test_file(tmp_path):
    path = tmp_path / "rules"
    names = ["output.weight", "blk.1.attn_q.weight", "output.weight"]
    result = write_gguf_tensor_type_file(path, names)
    assert result["lines"] == build_gguf_tensor_type_rules(reversed(names))["lines"]
    assert (
        path.read_text()
        == r"^blk\.1\.attn_q\.weight$=Q6_K" + "\n" + r"^output\.weight$=Q8_0" + "\n"
    )
    assert not re.search(result["rules"][0]["pattern"], "blk.11.attn_q.weight")
    write_gguf_tensor_type_file(path, ["lm_head.weight"], critical_precision="F16")
    assert path.read_text().endswith("=F16\n")


@pytest.mark.parametrize(
    "names", [[], ["bad\nname"], ["bad=F16"], [".*"], [""], "tensor"]
)
def test_reject_before_replace(tmp_path, names):
    path = tmp_path / "rules"
    path.write_text("old")
    with pytest.raises((TypeError, ValueError)):
        write_gguf_tensor_type_file(path, names)
    assert path.read_text() == "old"


def test_reject_symlink_and_precision(tmp_path):
    path = tmp_path / "rules"
    path.symlink_to(tmp_path / "other")
    with pytest.raises(ValueError):
        write_gguf_tensor_type_file(path, ["x"])
    with pytest.raises(ValueError):
        build_gguf_tensor_type_rules(["x"], critical_precision="Q4_K")


def test_mlx():
    plan = build_mlx_quant_preservation_plan(["b.weight", "a.weight", "b.weight"])
    assert plan["predicate"] == "mixed_4_6"
    assert plan["affected_tensors"] == ["a.weight", "b.weight"]
    assert plan["overrides"] == {"a": 6, "b": 6}
    assert plan["dwq"]["recommended"]
    with pytest.raises(ValueError):
        build_mlx_quant_preservation_plan(["x"], edited_bits=4)


_NAMES = ["model.layers.1.mlp.up_proj.weight", "lm_head.weight"]


def _export(fmt="gguf_q4_k_m", **kwargs):
    script = render_model_export_script(
        base_model="Qwen/Qwen2.5-0.5B-Instruct",
        export_format=fmt,
        execution_mode="local",
        adapter_zip_name="adapter.zip",
        **kwargs,
    )
    compile(script, "<export>", "exec")
    return script


def test_receipt(tmp_path):
    receipt = tmp_path / "surgery_receipt.json"
    assert load_surgery_receipt_edited_tensors(tmp_path) == []
    receipt.write_text(json.dumps({"edited_tensors": _NAMES * 2}))
    for source in (tmp_path, receipt):
        assert load_surgery_receipt_edited_tensors(source) == sorted(_NAMES)
        assert _export(surgery_receipt_path=str(source)) == _export(
            edited_tensors=_NAMES
        )


@pytest.mark.parametrize(
    "data", ["{", "[]", '{"edited_tensors":"bad"}', '{"edited_tensors":["../x"]}']
)
def test_invalid_receipt(tmp_path, data):
    (tmp_path / "surgery_receipt.json").write_text(data)
    with pytest.raises(ValueError):
        load_surgery_receipt_edited_tensors(tmp_path)


@pytest.mark.parametrize("fmt", ["gguf_q4_k_m", "mlx_4bit"])
def test_optional_preservation(fmt):
    original = _export(fmt)
    assert original == _export(fmt, edited_tensors=None, surgery_receipt_path=None)
    assert "--tensor-type-file" not in original and "mixed_4_6" not in original
    planned = _export(fmt, edited_tensors=_NAMES)
    assert "mlx_preservation_plan=" in planned and "mixed_4_6" in planned


def test_quantizer_invocation(tmp_path, monkeypatch):
    script = _export(edited_tensors=_NAMES)
    assert "quantization_method='f16'" in script
    src, dst = tmp_path / "source.gguf", tmp_path / "dest.gguf"

    def run(args, *, check):
        assert check and args[:2] == ["llama-quantize", "--tensor-type-file"]
        assert (
            Path(args[2]).read_text().splitlines()
            == build_gguf_tensor_type_rules(_NAMES)["lines"]
        )
        assert args[3] == str(src) and args[-1] == "Q4_K_M"
        Path(args[4]).write_bytes(b"result")

    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(subprocess, "run", run)
    block = (
        script.split("    gguf_dst = ", 1)[1]
        .split("\n", 1)[1]
        .split("    modelfile_path =", 1)[0]
    )
    exec(  # noqa: S102 - exercise generated code with a mocked quantizer
        textwrap.dedent(block),
        {
            "gguf_dir": tmp_path,
            "gguf_src": src,
            "gguf_dst": dst,
            "quant": "q4_k_m",
            "shutil": shutil,
            "Path": Path,
        },
    )
    assert dst.read_bytes() == b"result"
    assert "Q6_K" not in _export("gguf_q8_0", edited_tensors=_NAMES)
    assert "--tensor-type-file" not in _export("gguf_f16", edited_tensors=_NAMES)
