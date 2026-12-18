"""Small-rank LoRA surgery. Matrices are row-major, bases are lists of columns."""

import hashlib
import json
import math
import random
import re
import struct
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .models import atomic_write_text
from .weights_codec import (
    _DTYPE_SIZES,
    _EDITABLE_FLOAT_DTYPES,
    _decode_float_slice,
    _encode_float_slice,
    _parse_safetensors_header,
    _parse_tensor_entries,
)


def _matrix(rows):
    result = [list(map(float, row)) for row in rows]
    if (
        not result
        or not result[0]
        or any(
            len(row) != len(result[0]) or not all(map(math.isfinite, row))
            for row in result
        )
    ):
        raise ValueError("Expected a nonempty rectangular finite matrix")
    return result


def _transpose(rows):
    return list(zip(*rows, strict=True))


def _dot(x, y):
    return math.fsum(a * b for a, b in zip(x, y, strict=True))


def _qr(columns):
    """Thin modified Gram-Schmidt with reorthogonalization and rank detection."""
    q, r = [], []
    for j, col in enumerate(columns):
        v = list(col)
        for _ in range(2):
            for u, coefficients in zip(q, r, strict=True):
                c = _dot(u, v)
                coefficients[j] += c
                v = [x - c * y for x, y in zip(v, u, strict=True)]
        length = math.hypot(*v)
        if length > 1e-12 * math.hypot(*col):
            q.append([x / length for x in v])
            r.append([0.0] * len(columns))
            r[-1][j] = length
    return q, r


def _combine(columns, coefficients):
    return [_dot(row, coefficients) for row in zip(*columns, strict=True)]


def _rotate(columns, i, j, c, s):
    pairs = list(zip(columns[i], columns[j], strict=True))
    columns[i] = [c * x - s * y for x, y in pairs]
    columns[j] = [s * x + c * y for x, y in pairs]


def _jacobi_svd(matrix, tolerance):
    """One-sided Jacobi. Diagonalize symmetric Gram blocks without squaring
    the condition number of the full core. Yield (sigma, left, right).
    """
    if len(matrix) < len(matrix[0]):
        return [(s, v, u) for s, u, v in _jacobi_svd(_transpose(matrix), tolerance)]
    cols = _transpose(matrix)
    n = len(cols)
    right = [[float(i == j) for i in range(n)] for j in range(n)]
    for _ in range(80):
        changed = False
        for i in range(n):
            for j in range(i + 1, n):
                x, y = cols[i], cols[j]
                a, b, d = _dot(x, x), _dot(x, y), _dot(y, y)
                if abs(b) <= 1e-14 * math.sqrt(a) * math.sqrt(d):
                    continue
                z = (d - a) / (2 * b)
                t = math.copysign(1.0, z) / (abs(z) + math.hypot(1, z))
                c = 1 / math.hypot(1, t)
                for basis in (cols, right):
                    _rotate(basis, i, j, c, c * t)
                changed = True
        if not changed:
            break
    else:
        raise ArithmeticError("Jacobi SVD did not converge")
    values = [math.hypot(*col) for col in cols]
    cutoff = max(tolerance, max(values) * 1e-12)
    return [
        (values[i], [x / values[i] for x in cols[i]], right[i])
        for i in sorted(range(n), key=values.__getitem__, reverse=True)
        if values[i] > cutoff
    ]


def _factor_svd(left, right):
    # L R^T = Q_l (R_l R_r^T) Q_r^T. Only the middle factor needs an SVD.
    ql, rl = _qr(left)
    qr, rr = _qr(right)
    if not ql or not qr:
        return []
    core = [[_dot(x, y) for y in rr] for x in rl]
    bound = math.fsum(
        math.hypot(*x) * math.hypot(*y) for x, y in zip(left, right, strict=True)
    )
    return [
        (s, _combine(ql, u), _combine(qr, v))
        for s, u, v in _jacobi_svd(core, 1e-14 * bound)
    ]


def _whiten(columns):
    """Polar factor U V^T, using the partial isometry for dependent columns."""
    q, r = _qr(columns)
    modes = _jacobi_svd(r, 0)
    left = [_combine(q, u) for _, u, _ in modes]
    return [_combine(left, [v[i] for _, _, v in modes]) for i in range(len(columns))]


def _tasks(b_list, a_list, scales):
    if not b_list:
        raise ValueError("Expected adapters")
    tasks = []
    for b, a, scale in zip(b_list, a_list, scales, strict=True):
        b, a = _matrix(b), _matrix(a)
        if len(b[0]) != len(a) or len(a) > 64 or not math.isfinite(scale):
            raise ValueError("Expected finite scale and matching LoRA rank 1..64")
        if tasks and (
            len(b) != len(tasks[0][0][0]) or len(a[0]) != len(tasks[0][1][0])
        ):
            raise ValueError("Adapter layer shapes differ")
        tasks.append(([[scale * x for x in col] for col in _transpose(b)], a))
    return tasks


def _render(tasks, modes, alpha):
    if not math.isfinite(alpha):
        raise ValueError("Expected finite alpha")
    if not modes:
        return [[0.0] * len(tasks[0][1][0]) for _ in tasks[0][0][0]]
    right = _transpose([v for _, _, v in modes])
    return [
        [_dot(row, col) for col in right]
        for row in _transpose([[alpha * s * x for x in u] for s, u, _ in modes])
    ]


def iso_c_merge_lora_layer(b_list, a_list, scales, *, alpha=1.0):
    """Equalize nonzero singular values of sum(scale * B @ A) to their mean."""
    tasks = _tasks(b_list, a_list, scales)
    modes = _factor_svd(
        [x for b, _ in tasks for x in b], [y for _, a in tasks for y in a]
    )
    if modes:
        mean = math.fsum(s for s, _, _ in modes) / len(modes)
        modes = [(mean, u, v) for _, u, v in modes]
    return _render(tasks, modes, alpha)


def tsv_merge_lora_layer(b_list, a_list, scales, *, k_per_task=None, alpha=1.0):
    """Whiten concatenated left and right task modes separately, retaining
    their magnitudes. Default to an equal share of the smaller layer dimension.
    """
    tasks = _tasks(b_list, a_list, scales)
    if k_per_task is None:
        k_per_task = max(1, min(len(tasks[0][0][0]), len(tasks[0][1][0])) // len(tasks))
    if type(k_per_task) is not int or k_per_task < 1:
        raise ValueError("k_per_task must be a positive integer")
    modes = [m for b, a in tasks for m in _factor_svd(b, a)[:k_per_task]]
    if modes:
        s, u, v = zip(*modes, strict=True)
        modes = list(zip(s, _whiten(u), _whiten(v), strict=True))
    return _render(tasks, modes, alpha)


def ties_merge_matrices(deltas, *, density=0.5, weights=None):
    """Keep ceil(density*N) per task (row-major tie break). Elect by weighted
    sum, then take the weighted mean of agreeing entries. Exact ties yield zero.
    """
    if not deltas or not 0 <= density <= 1:
        raise ValueError("Expected deltas and density in [0,1]")
    weights = [1.0] * len(deltas) if weights is None else list(weights)
    if len(weights) != len(deltas) or any(
        w < 0 or not math.isfinite(w) for w in weights
    ):
        raise ValueError("Expected one nonnegative finite weight per task")
    expected = (0, 0)
    trimmed = []
    for delta in deltas:
        matrix = _matrix(delta)
        shape = (len(matrix), len(matrix[0]))
        if trimmed and shape != expected:
            raise ValueError("Delta shapes differ")
        expected = shape
        flat = [x for row in matrix for x in row]
        order = sorted(range(len(flat)), key=lambda i: -abs(flat[i]))
        for i in order[math.ceil(len(flat) * density) :]:
            flat[i] = 0.0
        trimmed.append(flat)

    def consensus(entries):
        total = math.fsum(w * x for w, x in zip(weights, entries, strict=True))
        if not total:
            return 0.0
        agreeing = [
            (w, x)
            for w, x in zip(weights, entries, strict=True)
            if x and (x > 0) == (total > 0)
        ]
        return math.fsum(w * x for w, x in agreeing) / math.fsum(w for w, _ in agreeing)

    result = [consensus(xs) for xs in zip(*trimmed, strict=True)]
    width = expected[1]
    return [result[i : i + width] for i in range(0, len(result), width)]


def dare_rescale_matrix(delta, *, drop_rate=0.5, seed=0):
    """Sample a local row-major Bernoulli mask and preserve expectation."""
    if not 0 <= drop_rate < 1:
        raise ValueError("drop_rate must be in [0,1)")
    rng = random.Random(seed)
    return [
        [0.0 if rng.random() < drop_rate else x / (1 - drop_rate) for x in row]
        for row in _matrix(delta)
    ]


def _adapter_index(stream):
    size = stream.seek(0, 2)
    stream.seek(0)
    header, start = _parse_safetensors_header(stream, total_bytes=size)
    pairs = {}
    for _, name, entry, lo, hi in _parse_tensor_entries(header):
        match = re.fullmatch(r"(.+)\.lora_([AB])(?:\.[^.]+)?\.weight", name)
        if not match:
            continue
        stem, side = match.groups()
        pair = pairs.setdefault(stem + ".weight", {})
        shape, dtype = entry.get("shape"), entry.get("dtype")
        if (
            side in pair or dtype not in _EDITABLE_FLOAT_DTYPES
            or not isinstance(shape, list) or len(shape) != 2
            or any(type(d) is not int or d <= 0 for d in shape)
            or hi - lo != math.prod(shape) * _DTYPE_SIZES[dtype]
            or start + hi > size
        ):
            raise ValueError(f"Invalid or duplicate LoRA tensor: {name}")
        pair[side] = (start + lo, hi - lo, dtype, shape)
    if not pairs or any(len(pair) != 2 for pair in pairs.values()):
        raise ValueError("Expected complete LoRA A/B pairs")
    return pairs


def _read_factor(stream, spec):
    offset, length, dtype, (_, width) = spec
    stream.seek(offset)
    raw = stream.read(length)
    if len(raw) != length:
        raise ValueError("Truncated LoRA tensor")
    values = _decode_float_slice(raw, dtype)
    return [values[i:i + width] for i in range(0, len(values), width)]


def _merge_delta(bs, matrices, method, scales, alpha, k_per_task, density, drop_rate, seed):
    if method == "iso_c":
        return iso_c_merge_lora_layer(bs, matrices, scales, alpha=alpha)
    if method == "tsv_m":
        return tsv_merge_lora_layer(bs, matrices, scales, alpha=alpha, k_per_task=k_per_task)

    def deltas():
        for i, (b, a, scale) in enumerate(zip(bs, matrices, scales, strict=True)):
            columns = _transpose(a)
            delta = [[scale * _dot(row, col) for col in columns] for row in b]
            if method == "dare":
                delta = dare_rescale_matrix(delta, drop_rate=drop_rate, seed=seed + i)
            yield delta

    if method == "ties":
        merged = ties_merge_matrices(list(deltas()), density=density)
    else:
        tasks = deltas()
        merged = next(tasks)
        for delta in tasks:
            for row, other in zip(merged, delta, strict=True):
                for j, x in enumerate(other):
                    row[j] += x
    return [[alpha * x for x in row] for row in merged]


def merge_lora_safetensors_adapters(
    adapter_paths, output_path, *, method="iso_c", scales=None, alpha=1.0,
    k_per_task=None, density=0.5, drop_rate=0.5, seed=0, receipt_path=None, advisor_note=None,
) -> dict[str, Any]:
    """Stream one layer at a time into dense F32 deltas, without base weights.

    Scales multiply each B @ A before merging. DARE sums independently
    masked tasks. The default receipt is <output_path>.receipt.json.
    """
    paths = [Path(path) for path in adapter_paths]
    output = Path(output_path)
    receipt = Path(receipt_path) if receipt_path is not None else Path(str(output) + ".receipt.json")
    if len(paths) < 2 or method not in {"iso_c", "tsv_m", "ties", "dare"}:
        raise ValueError("Expected at least two adapters and a supported merge method")
    if len({output.resolve(), receipt.resolve()}) != 2 or any(
        p.resolve() in {output.resolve(), receipt.resolve()} for p in paths
    ):
        raise ValueError("Output and receipt must be distinct from each other and inputs")
    scales = [1.0] * len(paths) if scales is None else list(scales)
    if len(scales) != len(paths) or not all(map(math.isfinite, [alpha, *scales])):
        raise ValueError("Expected finite alpha and one finite scale per adapter")

    with ExitStack() as stack:
        streams = [stack.enter_context(path.open("rb")) for path in paths]
        digests = [hashlib.file_digest(f, "sha256").hexdigest() for f in streams]
        indexes = [_adapter_index(f) for f in streams]
        if any(index.keys() != indexes[0].keys() for index in indexes):
            raise ValueError("LoRA layer keys differ")
        names = sorted(indexes[0])
        header = {"__metadata__": {"format": "pt", "dataforge_delta": method}}
        cursor = 0
        for name in names:
            rows, cols = indexes[0][name]["B"][3][0], indexes[0][name]["A"][3][1]
            for index in indexes:
                rank, width = index[name]["A"][3]
                height, inner = index[name]["B"][3]
                if rank != inner or (height, width) != (rows, cols):
                    raise ValueError(f"Incompatible LoRA shapes for {name}")
            end = cursor + rows * cols * 4
            header[name] = {"dtype": "F32", "shape": [rows, cols], "data_offsets": [cursor, end]}
            cursor = end
        blob = json.dumps(header, separators=(",", ":")).encode()
        blob += b" " * (-len(blob) % 8)
        output.parent.mkdir(parents=True, exist_ok=True)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=output.parent) as staging:
            temp = Path(staging) / output.name
            with temp.open("wb") as dst:
                dst.write(struct.pack("<Q", len(blob)) + blob)
                for layer, name in enumerate(names):
                    bs, matrices = [], []
                    for stream, index in zip(streams, indexes, strict=True):
                        bs.append(_read_factor(stream, index[name]["B"]))
                        matrices.append(_read_factor(stream, index[name]["A"]))
                    for row in _merge_delta(
                        bs, matrices, method, scales, alpha, k_per_task, density,
                        drop_rate, seed + layer * len(paths),
                    ):
                        if any(not math.isfinite(x) or abs(x) > 3.4028234663852886e38 for x in row):
                            raise ValueError(f"Non-finite or overflowing delta for {name}")
                        dst.write(_encode_float_slice(row, "F32"))
            with temp.open("rb") as src:
                digest = hashlib.file_digest(src, "sha256").hexdigest()
            result = {
                "method": method, "input_digests": digests, "output_digest": digest,
                "edited_tensors": names, "tensor_count": len(names),
                "output_path": str(output), "receipt_path": str(receipt),
            }
            if advisor_note:
                result["advisor_note"] = advisor_note
            temp.replace(output)
            atomic_write_text(receipt, json.dumps(result, indent=2) + "\n")
            return result
