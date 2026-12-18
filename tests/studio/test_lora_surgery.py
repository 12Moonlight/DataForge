import hashlib
import json
import math
import random
import struct

import pytest

from dataforge_workbench.studio.lora_surgery import (
    dare_rescale_matrix,
    iso_c_merge_lora_layer,
    merge_lora_safetensors_adapters,
    ties_merge_matrices,
    tsv_merge_lora_layer,
)

I = [[1, 0], [0, 1]]


def check(actual, expected):
    for row, want in zip(actual, expected, strict=True):
        assert row == pytest.approx(want, abs=1e-10)


def test_iso_c_signed_scaled_rotated():
    # A 90 degree rotation times diag(2,6), mean 4.
    check(
        iso_c_merge_lora_layer(
            [[[0], [1]], [[1], [0]]], [[[1, 0]], [[0, 2]]], [2, -3], alpha=0.5
        ),
        [[0, -2], [2, 0]],
    )


@pytest.mark.parametrize("merge", [iso_c_merge_lora_layer, tsv_merge_lora_layer])
def test_dependent_modes(merge):
    check(
        merge([[[1, 2], [2, 4]]], [[[3, 1, 0], [2, 0, 1]]], [1]),
        [[7, 1, 2], [14, 2, 4]],
    )
    check(merge([I], [I], [0]), [[0, 0], [0, 0]])


def test_iso_c_cancellation():
    check(iso_c_merge_lora_layer([I, I], [I, I], [1, -1]), [[0, 0], [0, 0]])


@pytest.mark.parametrize(
    "rows,cols,rank", [(5, 7, 3), (3, 2, 4), (2, 3, 4), (64, 64, 64)]
)
def test_tsv_single_reconstructs(rows, cols, rank):
    rng = random.Random(42)
    b = [[rng.uniform(-1, 1) for _ in range(rank)] for _ in range(rows)]
    a = [[rng.uniform(-1, 1) for _ in range(cols)] for _ in range(rank)]
    expected = [
        [
            -sum(x * y for x, y in zip(row, col, strict=True))
            for col in zip(*a, strict=True)
        ]
        for row in b
    ]
    check(tsv_merge_lora_layer([b], [a], [-2], alpha=0.5), expected)


def test_tsv_procrustes_and_truncation():
    # The polar factor of [[1, .6], [0, .8]] is a clockwise rotation.
    check(
        tsv_merge_lora_layer(
            [[[1], [0]], [[0.6], [0.8]]], [[[1, 0]], [[0, 1]]], [1, 2]
        ),
        [
            [3 / math.sqrt(10), 2 / math.sqrt(10)],
            [-1 / math.sqrt(10), 6 / math.sqrt(10)],
        ],
    )
    check(
        tsv_merge_lora_layer([I], [[[1, 0], [0, 3]]], [1], k_per_task=1),
        [[0, 0], [0, 3]],
    )


def test_tsv_repeated_task_partial_isometry():
    check(tsv_merge_lora_layer([I, I], [I, I], [1, 1], k_per_task=2), I)


def test_ties():
    matrices = [[[4, 1, -3, 2]], [[-2, -1, -4, 5]]]
    assert ties_merge_matrices(matrices) == [[4, 0, -3.5, 5]]
    assert ties_merge_matrices(matrices, density=1) == [[4, 0, -3.5, 3.5]]
    assert ties_merge_matrices(matrices, density=1, weights=[1, 3]) == [
        [-2, -1, -3.75, 4.25]
    ]
    assert ties_merge_matrices(matrices, density=0) == [[0] * 4]
    assert ties_merge_matrices([I]) == I


def test_dare_local_rng():
    state = random.getstate()
    assert dare_rescale_matrix([[1, 2, 3, 4]]) == [[2, 4, 0, 0]]
    assert dare_rescale_matrix(I, drop_rate=0) == I
    assert random.getstate() == state


@pytest.mark.parametrize(
    "call",
    [
        lambda: iso_c_merge_lora_layer([I], [], [1]),
        lambda: iso_c_merge_lora_layer([I], [[[1]]], [1]),
        lambda: iso_c_merge_lora_layer([I, I], [I, I], [1, math.nan]),
        lambda: tsv_merge_lora_layer([I], [I], [1], k_per_task=0),
        lambda: ties_merge_matrices([I], density=-1),
        lambda: ties_merge_matrices([I], weights=[-1]),
        lambda: ties_merge_matrices([I, [[1, 2, 3, 4]]]),
        lambda: dare_rescale_matrix(I, drop_rate=1),
        lambda: dare_rescale_matrix([[1], [2, 3]]),
    ],
)
def test_invalid(call):
    with pytest.raises(ValueError):
        call()


def _write_peft(path, index, layers=(0, 1)):
    header = {}
    data = bytearray()
    for layer in layers:
        stem = f"base_model.model.layers.{layer}.q_proj"
        for side, shape, factor in (("A", [1, 2], 1), ("B", [2, 1], (index + 1) * (layer + 1))):
            start = len(data)
            data.extend(struct.pack("<2e", *(factor * x for x in I[index])))
            header[f"{stem}.lora_{side}.weight"] = {
                "shape": shape, "dtype": "F16", "data_offsets": [start, len(data)],
            }
    blob = json.dumps(header).encode()
    blob += b" " * (-len(blob) % 8)
    path.write_bytes(struct.pack("<Q", len(blob)) + blob + data)


@pytest.mark.parametrize("method", ["iso_c", "tsv_m", "ties", "dare"])
def test_stream_merge_peft(tmp_path, method):
    paths = [tmp_path / f"{i}.safetensors" for i in range(2)]
    for i, path in enumerate(paths):
        _write_peft(path, i)
    output = tmp_path / "merged.safetensors"
    receipt = merge_lora_safetensors_adapters(
        paths, output, method=method, scales=[2, 3], alpha=0.5, seed=17,
    )
    assert json.loads((tmp_path / "merged.safetensors.receipt.json").read_text()) == receipt
    assert receipt["input_digests"] == [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths]
    data = output.read_bytes()
    assert receipt["output_digest"] == hashlib.sha256(data).hexdigest()
    assert receipt["method"] == method and receipt["tensor_count"] == 2
    start = 8 + struct.unpack_from("<Q", data)[0]
    header = json.loads(data[8:start])
    for i, name in enumerate(receipt["edited_tensors"]):
        assert name == f"base_model.model.layers.{i}.q_proj.weight"
        assert header[name]["shape"] == [2, 2]
        values = struct.unpack_from("<4f", data, start + header[name]["data_offsets"][0])
        left, right = (2, 2) if method == "iso_c" else (1, 3)
        if method == "dare":
            left = dare_rescale_matrix([[1, 0], [0, 0]], seed=17 + 2*i)[0][0]
            right = dare_rescale_matrix([[0, 0], [0, 3]], seed=18 + 2*i)[1][1]
        assert values == pytest.approx([left * (i + 1), 0, 0, right * (i + 1)])


def test_merge_preserves_destination_on_mismatch(tmp_path):
    a, b, output = [tmp_path / name for name in ("a", "b", "out")]
    _write_peft(a, 0)
    _write_peft(b, 1, layers=(0,))
    output.write_bytes(b"original")
    with pytest.raises(ValueError, match="keys differ"):
        merge_lora_safetensors_adapters([a, b], output)
    assert output.read_bytes() == b"original"


def test_merge_late_failure_preserves_output_and_receipt(tmp_path):
    a, b, output, receipt = [tmp_path / name for name in ("a", "b", "out", "receipt.json")]
    _write_peft(a, 0)
    _write_peft(b, 1)
    with b.open("r+b") as stream:
        stream.seek(-2, 2)
        stream.write(struct.pack("<e", math.nan))
    output.write_bytes(b"prior")
    receipt.write_text("{}")
    with pytest.raises(ValueError, match="finite"):
        merge_lora_safetensors_adapters([a, b], output, receipt_path=receipt)
    assert output.read_bytes() == b"prior"
    assert receipt.read_text() == "{}"


@pytest.mark.parametrize("merge", [iso_c_merge_lora_layer, tsv_merge_lora_layer])
def test_global_alpha_scales_once(merge):
    args = ([[[1], [0]], [[0], [1]]], [[[1, 0]], [[0, 2]]], [2, -3])
    baseline = merge(*args, alpha=1.0)
    assert any(x for row in baseline for x in row)
    check(merge(*args, alpha=2.0), [[2 * x for x in row] for row in baseline])
