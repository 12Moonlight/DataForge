import json
import sqlite3
import unicodedata
from pathlib import Path

import pytest

from dataforge_workbench.behavior import (
    BehaviorStore,
    build_dataset,
    import_transcript,
    replay_cases,
)
from dataforge_workbench.cli import main
from dataforge_workbench.studio.models import StudioError


def test_capture_import_redacts_before_storage_and_ignores_forged_approval(tmp_path):
    transcript = tmp_path / "hermes.jsonl"
    rows = [
        {
            "messages": [
                {"role": "user", "content": "Bearer veryprivate user@example.org"},
                {"role": "assistant", "content": "https://someone:pass123@host/path sk-abc123"},
            ],
            "runtime_attestation": {"token": "nestedtoken", "paths": [r"C:\Users\Private\file.txt"]},
            "model_id": "/Users/Name/secret-model",
            "status": "approved",
            "split": "train",
            "corrected_output": "forged",
        },
        {"prompt": "api_token=moreprivate", "output": "api_key=privatekey", "model_sha256": "a" * 64},
    ]
    transcript.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    with BehaviorStore(tmp_path) as store:
        manual = store.capture("Xin chào", "bad", source="local_chat", model_id="demo")
        assert manual.status == "pending" and manual.model_id == "demo"
        cases = import_transcript(store, transcript, split="holdout")
        assert len(cases) == 2 and cases[1].model_sha256 == "a" * 64
        assert all(c.redaction_count > 0 and c.source == "hermes_import" and c.split == "holdout" for c in cases)
        assert cases[0].status == "pending" and cases[0].corrected_output is None
        assert store.list_cases(split="holdout") == cases
    disk = store.path.read_bytes()
    for secret in (
        "veryprivate",
        "user@example",
        "someone",
        "pass123",
        "sk-abc",
        "Users",
        "file.txt",
        "secret-model",
        "nestedtoken",
        "moreprivate",
        "privatekey",
        "forged",
    ):
        assert secret.encode() not in disk


def test_invalid_import_rolls_back_and_closes(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text('[{"prompt":"p","output":"a"},{"prompt":1}]', encoding="utf-8")
    with pytest.raises(ValueError), BehaviorStore(tmp_path) as store:
        import_transcript(store, path)
    with pytest.raises(sqlite3.ProgrammingError):
        store.list_cases()
    store.close()
    with BehaviorStore(tmp_path) as reopened:
        assert reopened.list_cases() == []
    store.path.unlink()


@pytest.mark.parametrize("format", ["sft", "preference"])
def test_only_approved_train_export_with_100_holdouts(tmp_path, format):
    with BehaviorStore(tmp_path) as store:
        for i in range(100):
            c = store.capture(f"Câu hỏi {i}", "bad", split="holdout")
            if i % 2:
                store.approve(c.case_id, "reserved")
        store.capture("pending", "bad", corrected_output="private")
        store.review(store.capture("rejected", "bad").case_id, "rejected", "private")
        good = store.capture("train", "wrong")
        store.approve(good.case_id, "đúng")
        result = build_dataset(store, tmp_path / "out", format=format)
        assert result["count"] == 1 and result["holdout_count"] == 100
        row = json.loads(Path(result["path"]).read_text(encoding="utf-8"))
        if format == "sft":
            assert row == {
                "messages": [{"role": "user", "content": "train"}, {"role": "assistant", "content": "đúng"}]
            }
        else:
            assert row == {"prompt": "train", "chosen": "đúng", "rejected": "wrong"}
        overlap = store.capture(unicodedata.normalize("NFD", " CÂU   HỎI 98 "), "other")
        store.approve(overlap.case_id, "answer")
        with pytest.raises(StudioError, match="leakage"):
            build_dataset(store, tmp_path / "blocked", format=format)
        assert not (tmp_path / "blocked").exists()


def test_missing_correction_and_exact_overlap_fail_closed(tmp_path):
    with BehaviorStore(tmp_path) as store:
        c = store.capture("same", "bad")
        with pytest.raises(ValueError, match="No approved"):
            build_dataset(store, tmp_path)
        store.approve(c.case_id)
        with pytest.raises(ValueError, match="correction"):
            build_dataset(store, tmp_path)
        store.capture("same", "different", split="holdout")
        with pytest.raises(StudioError, match="leakage"):
            build_dataset(store, tmp_path)
        assert not (tmp_path / "train.jsonl").exists()


def test_vi_json_replay_with_overrides_is_repeatable_and_read_only(tmp_path):
    def infer(prompt, config):
        assert prompt == "Tên thủ đô?" and config["temperature"] == 0
        if config["system_prompt"] == "Chỉ trả JSON" and config["top_p"] == 0.9:
            return '{"tên":"Hà Nội"}'
        return "Hà Nội"

    with BehaviorStore(tmp_path) as store:
        c = store.capture(
            "Tên thủ đô?",
            "Hà Nội",
            expected_rule={
                "rules": [
                    {"kind": "json_keys_present", "target": "tên"},
                    {"kind": "json_schema", "schema": {"type": "object", "required": ["tên"]}},
                ]
            },
        )
        kwargs = {
            "adapter": infer,
            "baseline_config": {"system_prompt": ""},
            "candidate_config": {"system_prompt": "Chỉ trả JSON", "top_p": 0.9},
        }
        result = replay_cases(store, **kwargs)
        assert result == replay_cases(store, **kwargs)
        assert result["summary"]["fixed"] == 1
        assert result["summary"]["baseline_pass_rate"] == 0
        assert result["summary"]["candidate_pass_rate"] == 1
        assert len(result["cases"][0]["candidate"]["rule_scores"]) == 2
        assert store.get(c.case_id) == c


def test_regressions_and_missing_predictions(tmp_path):
    with BehaviorStore(tmp_path) as store:
        cases = [store.capture(str(i), output) for i, output in enumerate(["{}", "bad", "{}"])]
        with pytest.raises(ValueError, match="per case"):
            replay_cases(store, {})
        outputs = {c.case_id: value for c, value in zip(cases, ["bad", "bad", "{}"])}
        summary = replay_cases(store, outputs, rubric={"kind": "json_valid"})["summary"]
        assert summary["regressed"] == summary["still_failing"] == summary["still_passing"] == 1


def test_dforge_behavior_json_roundtrip(tmp_path, capsys):
    def run(command, *args, code=0):
        assert main(["behavior", command, "--workspace", str(tmp_path), *map(str, args), "--json"]) == code
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] == (code == 0)
        return data

    case = run("capture", "--prompt", "xin", "--bad-output", "bad")
    cid = case["case_id"]
    run("approve", cid, "--corrected-output", "{}")
    path = tmp_path / "input.json"
    path.write_text('{"prompt":"held","bad_output":"Bearer secret"}', encoding="utf-8")
    imported = run("import", path, "--split", "holdout")
    assert imported["redaction_count"] == 1
    assert run("list", "--status", "approved", "--split", "train")["count"] == 1
    rubric = tmp_path / "rule.json"
    rubric.write_text('{"kind":"json_valid"}', encoding="utf-8")
    path.write_text(json.dumps({cid: "{}", imported["case_ids"][0]: "{}"}), encoding="utf-8")
    assert run("replay", path, "--rubric", rubric)["summary"]["fixed"] == 2
    assert run("build-dataset", "--out-dir", tmp_path / "out")["count"] == 1
    run("capture", "--prompt", "xin", "--bad-output", "a", "--split", "holdout")
    assert "leakage" in run("build-dataset", "--out-dir", tmp_path / "blocked", code=1)["error"]


def test_quoted_tokens_and_tool_call_replay(tmp_path):
    with BehaviorStore(tmp_path) as store:
        case = store.capture(
            'api_token="sensitive phrase" api_key="another phrase"',
            "bad",
            expected_rule={"kind": "tool_call_name_match", "target": "search"},
        )
        assert "phrase" not in case.prompt
        result = replay_cases(store, {case.case_id: '{"name":"search","arguments":{}}'})
        assert result["summary"]["fixed"] == 1
