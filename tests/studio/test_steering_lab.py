"""Tests for Anthropic-style steering linear algebra, weight baking, and scripts."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.steering import (
    extract_mean_diff_direction,
    orthogonalize_attention_heads,
    orthogonalize_subspace_matrix,
    orthogonalize_weight_matrix,
    project_score,
    render_steering_compare_script,
    render_steering_extract_script,
    write_steering_notebook,
)


def test_mean_diff_direction_and_neuron_ranking() -> None:
    pos = [
        [0.1, 3.0, 0.2, 0.0],
        [0.3, 2.8, 0.0, 0.1],
    ]
    neg = [
        [0.1, 0.0, 0.2, 0.0],
        [0.3, 0.2, 0.0, 0.1],
    ]
    direction, top_neurons = extract_mean_diff_direction(pos, neg, top_k_neurons=2)
    assert len(direction) == 4
    assert direction[1] == pytest.approx(1.0, abs=1e-6)
    assert top_neurons[0]["neuron_index"] == 1
    assert top_neurons[0]["polarity"] == "positive"

    assert project_score([0.0, 2.5, 0.0, 0.0], direction) == pytest.approx(2.5, abs=1e-6)


def test_orthogonalize_weight_matrix_removes_direction_projection() -> None:
    direction = [0.0, 1.0, 0.0]
    weights = [
        [1.0, 2.0, 3.0],
        [4.0, -5.0, 6.0],
        [0.5, 0.5, -1.0],
    ]
    baked = orthogonalize_weight_matrix(weights, direction, strength=1.0)
    assert baked[0] == pytest.approx([1.0, 2.0, 3.0])
    assert baked[1] == pytest.approx([0.0, 0.0, 0.0], abs=1e-9)
    assert baked[2] == pytest.approx([0.5, 0.5, -1.0])


def test_steering_scripts_and_notebook_parse_cleanly(tmp_path: Path) -> None:
    extract_code = render_steering_extract_script(
        base_model="unsloth/Qwen2.5-3B-Instruct-bnb-4bit",
        pairs_jsonl_path=str(tmp_path / "pairs.jsonl"),
        trait="concise_truthful",
        layer_fraction=0.65,
    )
    ast.parse(extract_code)
    assert "steering_extracted" in extract_code

    compare_code = render_steering_compare_script(
        base_model="unsloth/Qwen2.5-3B-Instruct-bnb-4bit",
        vector_path=str(tmp_path / "steering_vector.json"),
        prompt="Explain checkpoint provenance.",
        alpha=1.25,
        bake_mode="orthogonalize",
    )
    ast.parse(compare_code)
    assert "orthogonalize" in compare_code

    nb_path = write_steering_notebook(
        base_model="unsloth/Qwen2.5-3B-Instruct-bnb-4bit",
        pairs_jsonl_path=str(tmp_path / "pairs.jsonl"),
        trait="concise_truthful",
        destination=tmp_path / "steering_lab.ipynb",
        alpha=1.25,
        bake_mode="bias_shift",
    )
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4
    ast.parse("".join(nb["cells"][3]["source"]))
    ast.parse("".join(nb["cells"][4]["source"]))


def test_steering_scripts_roundtrip_multiline_quoted_config(tmp_path: Path) -> None:
    tricky_prompt = 'Line1\n\t"quoted" \\path\\ """triple"""'
    extract_code = render_steering_extract_script(
        base_model="unsloth/Qwen2.5-3B-Instruct-bnb-4bit",
        pairs_jsonl_path=str(tmp_path / 'pairs_"quoted".jsonl'),
        trait='trait\n"x"',
        layer_fraction=0.65,
    )
    extract_tree = ast.parse(extract_code)
    extract_cfg_node = next(
        n.value
        for n in extract_tree.body
        if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id == "CONFIG"
    )
    assert isinstance(extract_cfg_node, ast.Call)
    assert json.loads(ast.literal_eval(extract_cfg_node.args[0]))["trait"] == 'trait\n"x"'

    compare_code = render_steering_compare_script(
        base_model="unsloth/Qwen2.5-3B-Instruct-bnb-4bit",
        vector_path=str(tmp_path / "steering_vector.json"),
        prompt=tricky_prompt,
        alpha=1.25,
        bake_mode="orthogonalize",
    )
    compare_tree = ast.parse(compare_code)
    compare_cfg_node = next(
        n.value
        for n in compare_tree.body
        if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id == "CONFIG"
    )
    assert isinstance(compare_cfg_node, ast.Call)
    assert json.loads(ast.literal_eval(compare_cfg_node.args[0]))["prompt"] == tricky_prompt


def test_steering_extract_sanitizes_trait_and_uses_residual_top_neurons(tmp_path: Path) -> None:
    extract_code = render_steering_extract_script(
        base_model="Qwen/Qwen3-0.6B",
        pairs_jsonl_path=str(tmp_path / "pairs.jsonl"),
        trait="style/formal natural",
        layer_fraction=0.6,
    )
    ast.parse(extract_code)
    assert "_mlp_hook" not in extract_code
    assert 'vector_json_path=str(vec_json_path)' in extract_code
    assert 'safe_trait = re.sub(r"[^A-Za-z0-9._-]+", "_", CONFIG["trait"])' in extract_code
    assert "raw_diff_norm = round(float(diff.norm().item()), 6)" in extract_code
    assert "mean_hidden_norm = round(float(torch.stack(pos_vecs + neg_vecs).norm(dim=-1).mean().item()), 6)" in extract_code
    assert '"raw_diff_norm": raw_diff_norm' in extract_code
    assert '"mean_hidden_norm": mean_hidden_norm' in extract_code


def test_steering_compare_removes_hook_before_scoring_and_preserves_raw_norm(tmp_path: Path) -> None:
    compare_code = render_steering_compare_script(
        base_model="Qwen/Qwen3-0.6B",
        vector_path=str(tmp_path / "vec.json"),
        prompt="Translate to Vietnamese.",
        alpha=1.25,
        bake_mode="orthogonalize",
    )
    ast.parse(compare_code)
    # Hook must be removed inside finally BEFORE trait_projection(steered_out)
    pos_remove = compare_code.index("handle.remove()")
    pos_score = compare_code.index("score_steered = trait_projection(steered_out)")
    assert pos_remove < pos_score
    assert "raw_direction" in compare_code
    assert "unit_direction" in compare_code
    assert compare_code.index("d = raw_direction.to") < compare_code.index("d = unit_direction.to")


def test_steering_scripts_reject_seq2seq_and_include_colab_prelude(tmp_path: Path) -> None:
    with pytest.raises(StudioError, match="CausalLM"):
        render_steering_extract_script(
            base_model="facebook/nllb-200-distilled-600M",
            pairs_jsonl_path=str(tmp_path / "pairs.jsonl"),
            trait="style",
        )
    with pytest.raises(StudioError, match="CausalLM"):
        render_steering_compare_script(
            base_model="facebook/nllb-200-distilled-600M",
            vector_path=str(tmp_path / "vec.json"),
            prompt="Hello",
        )

    ext = render_steering_extract_script(
        base_model="unsloth/Qwen3-0.6B-unsloth-bnb-4bit",
        pairs_jsonl_path=str(tmp_path / "pairs.jsonl"),
        trait="concise",
    )
    ast.parse(ext)
    assert "ensure_dependencies()" in ext
    assert "bitsandbytes" in ext
    assert "torch_mod.cuda.is_bf16_supported()" in ext
    assert "def _resolve_layers(model):" in ext
    assert 'positive_response' in ext

    cmp_script = render_steering_compare_script(
        base_model="Qwen/Qwen3-0.6B",
        vector_path=str(tmp_path / "vec.json"),
        prompt="Test",
    )
    ast.parse(cmp_script)
    assert "ensure_dependencies()" in cmp_script
    assert "bitsandbytes" not in cmp_script
    assert "pad_token_id=pad_id" in cmp_script

    bias_script = render_steering_compare_script(
        base_model="Qwen/Qwen3-0.6B",
        vector_path=str(tmp_path / "vec.json"),
        prompt="Test",
        bake_mode="bias_shift",
    )
    ast.parse(bias_script)
    assert 'model.config.mlp_bias = True' in bias_script
    assert 'mlp_bias_persisted=bool(' in bias_script
    assert 'unexpected_keys' in bias_script
    assert "def _resolve_layers(model):" in cmp_script

    batch_script = render_steering_compare_script(
        base_model="Qwen/Qwen3-0.6B",
        vector_path=str(tmp_path / "vec.json"),
        prompt="Prompt A",
        prompts=["Prompt A", "Prompt B"],
        alpha=20.0,
    )
    ast.parse(batch_script)
    assert '"batch_results"' in batch_script
    assert "Prompt B" in batch_script

    nb_batch = write_steering_notebook(
        base_model="Qwen/Qwen3-0.6B",
        pairs_jsonl_path=str(tmp_path / "pairs.jsonl"),
        trait="concise",
        destination=tmp_path / "batch_steer.ipynb",
        sample_prompt="Prompt A",
        prompts=["Prompt A", "Prompt B"],
        alpha=20.0,
    )
    assert nb_batch.is_file()
    assert "Prompt B" in nb_batch.read_text(encoding="utf-8")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_steering_extract_script_preserves_u2028_u2029_in_pairs_jsonl(tmp_path: Path, newline: str) -> None:
    pairs_path = tmp_path / "pairs.jsonl"
    extract_code = render_steering_extract_script(
        base_model="Qwen/Qwen3-0.6B",
        pairs_jsonl_path=str(pairs_path),
        trait="vietnamese_format",
    )
    assert '.read_text(encoding="utf-8").split("\\n")' in extract_code
    assert '.read_text(encoding="utf-8").splitlines()' not in extract_code

    rows = [
        {"prompt": "Viết đoạn văn\u2028có tách dòng", "positive": "Chuẩn\u2029xác", "negative": "Sai"},
        {"prompt": "Câu hai", "positive": "Đúng", "negative": "Không"},
    ]
    with pairs_path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(newline.join(json.dumps(r, ensure_ascii=False) for r in rows) + newline)

    loaded = [
        json.loads(raw_line.removesuffix("\r"))
        for raw_line in pairs_path.read_text(encoding="utf-8").split("\n")
        if raw_line.strip()
    ]
    assert loaded == rows



def test_protected_projection_and_row_norms():
    matrix = [[3., 4.], [1., 0.], [0., 0.]]
    result = orthogonalize_weight_matrix(matrix, [1, 1, 1], protect_direction=[2, 0, 0])
    assert result[0] == pytest.approx(matrix[0])
    assert result[1] == pytest.approx([0.5, 0])
    assert result[2] == pytest.approx([-0.5, 0])
    preserved = orthogonalize_weight_matrix(matrix, [1, 1, 0], preserve_norm=True)
    assert preserved[0] == pytest.approx([5**0.5, 2 * 5**0.5])
    assert preserved[1] == pytest.approx([-1 / 5**0.5, -2 / 5**0.5])
    assert preserved[2] == [0, 0]
    assert orthogonalize_weight_matrix(matrix, [1, 0, 0], preserve_norm=True) == matrix
    assert orthogonalize_weight_matrix(matrix, [1, 1, 1], protect_direction=[2, 2, 2]) == matrix
    for invalid in ([0, 0, 0], [1, 2]):
        with pytest.raises(StudioError):
            orthogonalize_weight_matrix(matrix, [1, 1, 1], protect_direction=invalid)


def test_sae_subspace_left_projection() -> None:
    weights = [[1, 2], [3, 4], [5, 6]]
    features = [[1, 1, 0], [1, 0, 0], [2, 2, 0]]
    result = orthogonalize_subspace_matrix(weights, features, strength=0.5)
    for row, expected in zip(result, [[0.5, 1], [1.5, 2], [5, 6]], strict=True):
        assert row == pytest.approx(expected)
    assert weights[0] == [1, 2]
    assert orthogonalize_subspace_matrix(weights, [[1, 0, 0]], preserve_norm=True) == weights


def test_retrieval_head_guard() -> None:
    weights = [[1, 2, 3, 4, 5, 6], [7, 8, 9, 10, 11, 12]]
    result = orthogonalize_attention_heads(
        weights, [1, 1], num_heads=3, target_heads=[0, 1], protected_heads=[1],
        protect_direction=[0, 1], strength=0.5,
    )
    assert result[0] == pytest.approx([0.5, 1, 3, 4, 5, 6])
    assert result[1] == pytest.approx(weights[1])
    assert orthogonalize_attention_heads(weights, [1, 0], num_heads=3, target_heads=[]) == weights
    assert weights[0][0] == 1


def test_head_norm_restoration_is_local() -> None:
    weights = [[3, 4, 7, 8], [0, 2, 9, 10]]
    result = orthogonalize_attention_heads(
        weights, [1, 1], num_heads=2, protected_heads=[1], preserve_norm=True,
    )
    for row, original in zip(result, weights, strict=True):
        assert row[2:] == original[2:]
        assert sum(x*x for x in row[:2]) == pytest.approx(sum(x*x for x in original[:2]))
    assert result[0][:2] != weights[0][:2]


@pytest.mark.parametrize("kwargs", [
    {"num_heads": 0}, {"num_heads": 3}, {"num_heads": 2, "protected_heads": [-1]},
    {"num_heads": 2, "target_heads": [2]},
])
def test_invalid_head_layout(kwargs) -> None:
    with pytest.raises(StudioError):
        orthogonalize_attention_heads([[1, 2]], [1], **kwargs)


@pytest.mark.parametrize("features", [[], [[0]], [[1, 2]], [[float("nan")]]])
def test_invalid_features(features) -> None:
    with pytest.raises(StudioError):
        orthogonalize_subspace_matrix([[1, 2]], features)
