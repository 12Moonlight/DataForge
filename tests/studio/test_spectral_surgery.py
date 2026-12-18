import pytest

from dataforge_workbench.studio.spectral_surgery import (
    evaluate_pareto_sweep,
    laser_rank_reduce_matrix,
)


@pytest.mark.parametrize("matrix", [[], [[]], [[0, 0], [0, 0]], [[1, 2, 3]]])
def test_degenerate(matrix):
    assert laser_rank_reduce_matrix(matrix) == matrix


def test_rank_one_optimal_error():
    matrix = [[3, 1, 0], [1, 3, 0]]
    reduced = laser_rank_reduce_matrix(matrix, keep_ratio=1, max_rank=1)
    assert reduced == laser_rank_reduce_matrix(matrix, keep_ratio=0.5)
    for row in reduced:
        assert row == pytest.approx([2, 2, 0])
    error = sum((x - y) ** 2 for a, b in zip(matrix, reduced) for x, y in zip(a, b))
    assert error == pytest.approx(4)
    assert laser_rank_reduce_matrix(matrix, keep_ratio=1) == matrix


def test_rank_two():
    matrix = [[1, 0, 0], [0, 4, 0], [0, 0, 2]]
    assert laser_rank_reduce_matrix(matrix) == [[0, 0, 0], [0, 4, 0], [0, 0, 2]]


@pytest.mark.parametrize("matrix", [[[1], []], [[float("nan")]], [[1] * 129] * 129])
def test_invalid_matrix(matrix):
    with pytest.raises(ValueError):
        laser_rank_reduce_matrix(matrix)


def test_frontier():
    rows = [
        {"params": i, "target_score": s, "ppl_delta": p}
        for i, (s, p) in enumerate(
            [(2, 0.03), (1, 0.01), (2, 0.02), (4, 0.04), (0, 0.01)]
        )
    ]
    sweep = evaluate_pareto_sweep(rows)
    assert [r["status"] for r in sweep["candidates"]] == [
        "PASS",
        "PASS",
        "PASS",
        "FAIL",
        "PASS",
    ]
    assert [r["params"] for r in sweep["frontier"]] == [2, 1]
    assert sweep["best"]["params"] == 2
    assert "status" not in rows[0]


def test_fail_closed():
    rows = [
        {"target_score": 1, "ppl_delta": 0, "kl_divergence": k}
        for k in (None, 0.2, float("nan"))
    ]
    sweep = evaluate_pareto_sweep(rows, max_kl_divergence=0.1)
    assert sweep["best"] is None and sweep["frontier"] == []
    assert evaluate_pareto_sweep(rows, max_kl_divergence=0.2)["best"] == {
        **rows[1],
        "status": "PASS",
    }
    assert (
        evaluate_pareto_sweep([{"target_score": 1, "ppl_delta": 0.04}])["best"] is None
    )
