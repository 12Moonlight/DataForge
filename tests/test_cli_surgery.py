import hashlib
import json
from unittest.mock import patch

import pytest

from dataforge_workbench.cli import main
from dataforge_workbench.studio.service import StudioService


def _cli(capsys, *args, code=0):
    assert main(["surgery", *map(str, args), "--json"]) == code
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def demo(tmp_path, capsys):
    return _cli(capsys, "quickstart-demo", "--output-dir", tmp_path)


def test_quickstart_demo(demo, tmp_path):
    receipt = json.loads((tmp_path / "receipt.json").read_bytes())
    assert demo["merge"] == receipt
    assert receipt["method"] == "iso_c"
    assert (
        receipt["output_digest"]
        == hashlib.sha256((tmp_path / "merged.safetensors").read_bytes()).hexdigest()
    )
    assert receipt["input_digests"] == [
        hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        for name in ("A.safetensors", "B.safetensors")
    ]
    assert demo["quant_plan"]["mlx"]["predicate"] == "mixed_4_6"
    assert demo["quant_plan"]["gguf"]["lines"]
    assert [c["status"] for c in demo["pareto"]["candidates"]] == ["PASS", "FAIL"]


@pytest.mark.parametrize("method", ["iso_c", "tsv_m", "ties", "dare"])
def test_merge(demo, tmp_path, capsys, method):
    output = tmp_path / "delta.safetensors"
    receipt = tmp_path / "custom.json"
    result = _cli(
        capsys,
        "lora-merge",
        "--adapters",
        tmp_path / "A.safetensors",
        tmp_path / "B.safetensors",
        "--output",
        output,
        "--receipt",
        receipt,
        "--method",
        method,
        "--alpha",
        "0.5",
    )
    assert result == json.loads(receipt.read_bytes())
    assert result["method"] == method
    assert result["tensor_count"] == 1
    assert result["output_digest"] == hashlib.sha256(output.read_bytes()).hexdigest()
    if method == "iso_c":
        assert result["output_digest"] != demo["merge"]["output_digest"]
        for term in ("TSV-M", "Calib Pareto Sweep", "ΔPPL", "dominant singular values"):
            assert term in result["advisor_note"]
    else:
        assert "advisor_note" not in result


def test_quant_plan(demo, tmp_path, capsys):
    rules = tmp_path / "custom.txt"
    args = ("quant-plan", "--receipt", tmp_path / "receipt.json")
    assert _cli(capsys, *args)["gguf"]["lines"] == demo["quant_plan"]["gguf"]["lines"]
    plan = _cli(
        capsys, *args, "--base-bits", 3, "--edited-bits", 4, "--write-gguf-rules", rules
    )
    assert rules.read_text().splitlines() == plan["gguf"]["lines"]
    assert plan["mlx"]["predicate"] == "mixed_3_4"
    assert plan["mlx"]["affected_tensors"] == demo["merge"]["edited_tensors"]


def test_quant_missing_receipt(tmp_path, capsys):
    assert "error" in _cli(
        capsys, "quant-plan", "--receipt", tmp_path / "missing", code=2
    )


def test_pareto_eval(tmp_path, capsys):
    path = tmp_path / "candidates.json"
    path.write_text(
        json.dumps(
            [
                {"target_score": 1, "ppl_delta": 0.01, "kl_divergence": 0.04},
                {"target_score": 2, "ppl_delta": 0.01, "kl_divergence": 0.08},
                {"target_score": 3, "ppl_delta": 0.03, "kl_divergence": 0.01},
            ]
        )
    )
    args = ("pareto-eval", "--candidates", path)
    assert _cli(capsys, *args)["best"]["target_score"] == 3
    result = _cli(capsys, *args, "--max-ppl-delta", "0.02", "--max-kl", "0.05")
    assert result["frontier"] == [result["candidates"][0]]


@pytest.mark.parametrize(
    "options", [{}, {"head_surgery": {"heads": [0]}, "subspace_directions": [[1, 0]]}]
)
def test_stream_bake_forwarding(tmp_path, options):
    service = StudioService(tmp_path)
    with patch(
        "dataforge_workbench.studio.service_weights.weights_stream_bake"
    ) as bake:
        assert (
            service.weights_stream_bake(source_path="model", **options)
            is bake.return_value
        )
    bake.assert_called_once()
    assert bake.call_args.args == (service,)
    for key in ("head_surgery", "subspace_directions"):
        assert bake.call_args.kwargs[key] is options.get(key)


def test_iso_c_advisory_precedes_merge_failure(tmp_path, capsys):
    assert main([
        "surgery", "lora-merge", "--method", "iso_c", "--adapters",
        str(tmp_path / "missing-a"), str(tmp_path / "missing-b"),
        "--output", str(tmp_path / "delta.safetensors"), "--json",
    ]) == 2
    captured = capsys.readouterr()
    assert "TSV-M" in json.loads(captured.err)["advisor_note"]
    assert "error" in json.loads(captured.out)
