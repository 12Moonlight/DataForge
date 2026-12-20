import json
from concurrent.futures import CancelledError
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from dataforge_workbench.behavior import BehaviorStore, build_dataset
from dataforge_workbench.studio.model_swap import (
    ModelSwapController,
    compare_candidate_artifacts,
)
from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.trainable_source import resolve_trainable_source
from dataforge_workbench.studio.training_handoff import (
    prepare_training_handoff,
    run_handoff_with_preservation,
)

PIN = {
    "repo_id": "org/base",
    "revision": "a" * 40,
    "architecture": "llama",
    "tokenizer_model": "bpe",
    "license": "MIT",
    "download_size_gb": 2.5,
    "estimated_train_vram_gb": 6,
}
META = {
    "general.repo_url": "https://huggingface.co/org/meta",
    "general.revision": "b" * 40,
    "general.architecture": "llama",
    "tokenizer.ggml.model": "bpe",
}
CONFIG = {"temperature": 0, "seed": 42}


def test_source_priority():
    user = dict(PIN, repo_id="org/manual")
    result = resolve_trainable_source(
        saved_source=PIN, gguf_metadata=META, user_source=user
    )
    assert result["source_origin"] == "saved_source" and result["tokenizer_compatible"]
    assert {k: result[k] for k in PIN} == PIN
    result = resolve_trainable_source(gguf_metadata=META, user_source=user)
    assert (result["source_origin"], result["repo_id"]) == ("gguf_metadata", "org/meta")
    result = resolve_trainable_source(
        gguf_metadata={"general.basename": "org/base"}, user_source=user
    )
    assert (
        result["source_origin"] == "user_source" and result["repo_id"] == "org/manual"
    )


@pytest.mark.parametrize(
    "revision", ["main", "a" * 39, "A" * 40, "g" * 40, "b" * 41, "a" * 40 + " ", None]
)
def test_bad_pin(revision):
    result = resolve_trainable_source(user_source=dict(PIN, revision=revision))
    assert result["status"] == "missing_trainable_source"
    assert result["chat_and_export_allowed"] is True and result["errors"]


@pytest.mark.parametrize(
    "change",
    [
        {"architecture": "qwen"},
        {"tokenizer_model": "spm"},
        {"tokenizer_compatible": False},
    ],
)
def test_incompatible_source(change):
    result = resolve_trainable_source(
        saved_source={**PIN, **change},
        expected_architecture="llama",
        expected_tokenizer="bpe",
    )
    assert not result["tokenizer_compatible"] and result["errors"][0][
        "reason"
    ].endswith("mismatch")
    assert resolve_trainable_source()["chat_and_export_allowed"] is True


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def inputs(tmp_path):
    original = tmp_path / "original.gguf"
    original.write_bytes(b"original\x00\xff")
    dataset = tmp_path / "approved.jsonl"
    dataset.write_text('{"messages":[]}\n')
    return {
        "dataset_path": dataset,
        "dataset_count": 1,
        "lora_recipe": {"lora_r": 8},
        "original_artifact_path": original,
        "original_sha256": digest(original),
        "serving_active": True,
        "serving_port": 8123,
        "serving_model_id": "stable",
        "serving_device": "cuda:0",
        "same_device": True,
    }


@pytest.mark.parametrize(
    "release",
    [
        None,
        Mock(return_value=False),
        Mock(return_value=None),
        Mock(side_effect=RuntimeError),
    ],
)
def test_release_fails_closed(inputs, release):
    with pytest.raises(StudioError, match="Inference release"):
        prepare_training_handoff(**inputs, release_inference_fn=release)


@pytest.mark.parametrize("active", [True, False])
def test_independent_device(inputs, active):
    release = Mock()
    inputs.update(serving_active=active, same_device=False)
    plan = prepare_training_handoff(**inputs, release_inference_fn=release)
    assert bool(plan["client_warning"]) == active
    assert not plan["inference_released"]
    release.assert_not_called()


@pytest.mark.parametrize(
    "override",
    [{"dataset_count": 0}, {"dataset_count": 2}, {"original_sha256": "0" * 64}],
)
def test_invalid_input_before_release(inputs, override):
    release = Mock()
    with pytest.raises(StudioError):
        prepare_training_handoff(**{**inputs, **override}, release_inference_fn=release)
    release.assert_not_called()


@pytest.mark.parametrize("failure", [CancelledError, RuntimeError])
def test_preservation(inputs, failure):
    path = inputs["original_artifact_path"]
    before = path.read_bytes(), path.stat().st_mtime_ns
    plan = prepare_training_handoff(**inputs, release_inference_fn=lambda: True)
    with pytest.raises(failure):
        run_handoff_with_preservation(plan, Mock(side_effect=failure))
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert digest(path) == inputs["original_sha256"]


def test_detect_unexpected_write(inputs):
    plan = prepare_training_handoff(**inputs, release_inference_fn=lambda: True)
    with pytest.raises(StudioError, match="SHA-256"):
        run_handoff_with_preservation(
            plan, lambda *_: inputs["original_artifact_path"].write_bytes(b"changed")
        )


def case(key, prompt, split, *rules):
    return {
        "case_id": key,
        "prompt": prompt,
        "split": split,
        "rubric": {
            "rubric_id": key,
            "name": key,
            "pass_threshold": 100,
            "rules": [dict(rule_id=str(i), **rule) for i, rule in enumerate(rules)],
        },
    }


JSON_CASE = case(
    "json",
    "Trả JSON về Hội An",
    "holdout",
    {"kind": "json_valid"},
    {"kind": "json_keys_present", "target": "city,country"},
)
CHAT = case(
    "vi", "Chào bạn!", "regression", {"kind": "exact_match", "target": "Chào bạn!"}
)
VALID = '{"city":"Hội An","country":"Việt Nam"}'
BAD = "Đây là kết quả: " + VALID


def test_comparison():
    base = {
        "sha256": "1" * 64,
        "eval_config": CONFIG,
        "outputs": {"json": BAD, "vi": "Chào bạn!"},
    }
    new = {
        "sha256": "2" * 64,
        "eval_config": CONFIG,
        "outputs": {"json": VALID, "vi": "Hello"},
    }
    cases = [JSON_CASE, CHAT]
    result = compare_candidate_artifacts(base, new, cases, CONFIG)
    assert result["status"] == "regressed"
    assert result["buckets"]["regressed"] == ["vi"]
    assert result["buckets"]["improved"] == ["json"]
    assert result["mcnemar"]["n10"] == 1
    del new["outputs"]["vi"]
    result = compare_candidate_artifacts(base, new, cases, CONFIG)
    assert result["status"] == "insufficient_evidence"
    assert result["buckets"]["insufficient_evidence"] == ["vi"]
    new["outputs"] = {"json": '{"city":"Hội An"}', "vi": "Chào bạn!"}
    result = compare_candidate_artifacts(base, new, cases, CONFIG)
    assert result["buckets"]["still_failing"] == ["json"]
    assert result["status"] == "insufficient_evidence"
    with pytest.raises(StudioError, match="config mismatch"):
        compare_candidate_artifacts(
            base, dict(new, eval_config={"seed": 0}), cases, CONFIG
        )
    with pytest.raises(StudioError, match="config mismatch"):
        compare_candidate_artifacts(base, new, cases, {"temperature": 1})
    with pytest.raises(StudioError, match="unique"):
        compare_candidate_artifacts(base, new, [CHAT, CHAT], CONFIG)


def test_swap_guards():
    old, new = "1" * 64, "2" * 64
    controller = ModelSwapController("stable", old)
    probe = Mock(return_value=old)
    with pytest.raises(StudioError):
        controller.rollback(confirmed=True, served_sha256_fn=probe)
    for flag in (False, 1, None):
        with pytest.raises(StudioError, match="confirmation"):
            controller.swap(new, confirmed=flag, served_sha256_fn=probe)
    probe.assert_not_called()
    with pytest.raises(StudioError, match="mismatch"):
        controller.swap(new, confirmed=True, served_sha256_fn=probe)
    assert controller.active_sha256 == old and not controller.history
    controller.swap(new, confirmed=True, served_sha256_fn=lambda: new)
    with pytest.raises(StudioError, match="confirmation"):
        controller.rollback(confirmed=False, served_sha256_fn=probe)
    with pytest.raises(StudioError, match="mismatch"):
        controller.rollback(confirmed=True, served_sha256_fn=lambda: new)
    assert (controller.active_sha256, controller.previous_sha256) == (new, old)
    assert len(controller.history) == 1


def test_json_preamble_loop(tmp_path, inputs):
    source = resolve_trainable_source(saved_source=PIN, gguf_metadata=META)
    assert source["status"] == "ready"
    with BehaviorStore(tmp_path) as store:
        train = store.capture("Trả JSON về Hà Nội", 'Kết quả: {"city":"Hà Nội"}')
        store.approve(train.case_id, '{"city":"Hà Nội","country":"Việt Nam"}')
        for item, output in [(JSON_CASE, BAD), (CHAT, "Chào bạn!")]:
            store.capture(item["prompt"], output, split="holdout")
        export = build_dataset(store, tmp_path / "export")
    assert export["holdout_count"] == 2
    inputs.update(dataset_path=export["path"], dataset_count=export["count"])
    inputs["lora_recipe"].update(repo_id=source["repo_id"], revision=source["revision"])
    events = []

    def release():
        events.append("release")
        return True

    plan = prepare_training_handoff(**inputs, release_inference_fn=release)
    assert plan["inference_released"] and "8123" in plan["client_warning"]
    original = inputs["original_artifact_path"]
    candidate = tmp_path / "candidate.gguf"

    def simulated_train(path, recipe):
        assert events == ["release"] and recipe["revision"] == PIN["revision"]
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        assert data["messages"][0]["content"] == "Trả JSON về Hà Nội"
        events.append("train")
        candidate.write_bytes(b"candidate")
        return candidate

    run = run_handoff_with_preservation(plan, simulated_train)
    assert run["original_preserved"] and run["original_size_bytes"] == len(
        original.read_bytes()
    )
    assert events == ["release", "train"]

    def replay(path):
        return {
            "path": path,
            "sha256": digest(path),
            "eval_config": CONFIG,
            "outputs": {
                "json": VALID if path.read_bytes() == b"candidate" else BAD,
                "vi": "Chào bạn!",
            },
        }

    report = compare_candidate_artifacts(
        replay(original), replay(run["result"]), [JSON_CASE, CHAT], CONFIG
    )
    assert report["status"] == "improved" and report["eval_config"] == CONFIG
    assert report["buckets"]["improved"] == ["json"]
    assert report["buckets"]["still_passing"] == ["vi"]
    old, new = report["baseline_sha256"], report["candidate_sha256"]
    controller = ModelSwapController(inputs["serving_model_id"], old)
    served = {"stable": original}

    def load(path):
        served["stable"] = path
        return digest(served[controller.api_model_id])

    with pytest.raises(StudioError):
        controller.swap(new, confirmed=False, served_sha256_fn=lambda: load(candidate))
    assert served["stable"] == original
    swap = controller.swap(
        new, confirmed=True, served_sha256_fn=lambda: load(candidate)
    )
    assert swap["served_sha256"] == new == controller.active_sha256
    rollback = controller.rollback(
        confirmed=True, served_sha256_fn=lambda: load(original)
    )
    assert rollback["verified"] and rollback["previous_sha256"] == new
    assert (
        rollback["served_sha256"]
        == controller.active_sha256
        == inputs["original_sha256"]
    )
    assert controller.history == [swap, rollback]
    assert (
        controller.api_model_id
        == swap["api_model_id"]
        == rollback["api_model_id"]
        == "stable"
    )


def test_comparison_requires_exact_artifacts(inputs):
    base = {
        "sha256": inputs["original_sha256"],
        "path": inputs["original_artifact_path"],
        "eval_config": CONFIG,
        "outputs": {},
    }
    with pytest.raises(StudioError, match="distinct"):
        compare_candidate_artifacts(base, base, [], CONFIG)
    with pytest.raises(StudioError, match="SHA-256"):
        compare_candidate_artifacts(base, dict(base, sha256="0" * 64), [], CONFIG)


def test_gguf_basename_and_pin_fallback():
    meta = {"general.basename": "org/base", "general.revision": PIN["revision"]}
    assert resolve_trainable_source(gguf_metadata=meta)["repo_id"] == "org/base"
    result = resolve_trainable_source(
        saved_source=dict(PIN, revision="main"), gguf_metadata=META, user_source=PIN
    )
    assert result["source_origin"] == "gguf_metadata"
