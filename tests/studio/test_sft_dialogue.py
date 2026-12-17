"""DF-001: the file importer and the direct training exporter must agree."""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.pairs import (
    _extract_sft_pair,
    _read_sft_pairs,
    export_unsloth_sft_jsonl,
    import_sft_pairs_file,
)


def _chat(*turns: tuple[str, str]) -> dict:
    return {"messages": [{"role": role, "content": text} for role, text in turns]}


class TestSftDialogue(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def _source(self, *rows):
        path = self.root / "selected.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def _export(self, rows, **kwargs):
        bundle = export_unsloth_sft_jsonl(self.root, records=rows, **kwargs)
        lines = Path(bundle.sft_jsonl_path).read_text(encoding="utf-8").splitlines()
        self.assertEqual(bundle.record_count, len(lines))
        return [json.loads(line) for line in lines]

    def test_instruction_and_input_survive_both_paths(self):
        row = {"instruction": " Translate into Vietnamese. ", "input": " Good morning ",
               "output": " Chào buổi sáng ", "record_id": "r1"}
        prompt = "Translate into Vietnamese.\n\nGood morning"
        self.assertEqual(_read_sft_pairs(self._source(row)), ([(prompt, "Chào buổi sáng")], 0))
        exported, = self._export([row])
        self.assertEqual(exported["instruction"], prompt)
        self.assertEqual(exported["messages"], _chat(("user", prompt), ("assistant", "Chào buổi sáng"))["messages"])
        self.assertEqual(exported["source_record_id"], "r1")

    def test_delimited_pairs_keep_instruction_input_and_context(self):
        for suffix, sep in ((".csv", ","), (".tsv", "\t")):
            with self.subTest(suffix=suffix):
                path = self.root / ("pairs" + suffix)
                with path.open("w", encoding="utf-8-sig", newline="") as stream:
                    writer = csv.writer(stream, delimiter=sep)
                    writer.writerow(["Instruction", "Input", "Context", "Output"])
                    writer.writerow(["Translate", "Hello, world", "formal", "Xin chào"])
                    writer.writerow(["Translate", "", "", "OK"])
                self.assertEqual(_read_sft_pairs(path), ([
                    ("Translate\n\nHello, world\n\nformal", "Xin chào"), ("Translate", "OK"),
                ], 0))

    def test_single_answer_preserves_system_and_never_targets_a_dangling_user(self):
        row = _chat(("system", "Be brief."), ("user", "Capital?"),
                    ("assistant", "Hanoi"), ("user", "Unanswered"))
        self.assertEqual(_extract_sft_pair(row), ("Be brief.\n\nCapital?", "Hanoi"))
        exported, = self._export([row])
        self.assertEqual(exported["messages"], row["messages"][:-1])
        self.assertNotIn("Unanswered", json.dumps(exported))

    def test_multi_turn_retains_matched_history_without_future_text(self):
        row = _chat(("system", "Be concise."), ("user", "First?"), ("assistant", "A1"),
                    ("user", "Second?"), ("assistant", "A2"), ("user", "Third?"))
        before = deepcopy(row)
        prompt = "Be concise.\n\nUser: First?\n\nAssistant: A1\n\nUser: Second?"
        self.assertEqual(_read_sft_pairs(self._source(row)), ([(prompt, "A2")], 0))
        exported, = self._export([row])
        self.assertEqual(exported["instruction"], prompt)
        self.assertEqual(exported["output"], "A2")
        self.assertEqual(exported["messages"], row["messages"][:-1])
        self.assertNotIn("Third?", json.dumps(exported))
        self.assertEqual(row, before)

    def test_merged_system_and_train_split_filter(self):
        row = _chat(("system", "In English."), ("user", "Q1"), ("assistant", "A1"),
                    ("user", "Q2"), ("assistant", "A2"))
        original = deepcopy(row)
        holdout = dict(_chat(("user", "Never train"), ("assistant", "Test")), split="test")
        exported, = self._export([holdout, row], system_prompt="Be exact.")
        self.assertEqual(exported["messages"][0], {"role": "system", "content": "Be exact.\n\nIn English."})
        self.assertEqual(exported["messages"][1:], original["messages"][1:])
        self.assertEqual(row, original)

    def test_skip_unanswered_and_malformed_without_cross_pairing(self):
        invalid = [
            _chat(("system", "Rules"), ("user", "Unanswered")),
            _chat(("assistant", "Orphan"), ("user", "Later question")),
            _chat(("user", "First"), ("user", "Next"), ("assistant", "Ambiguous")),
            _chat(("user", "First"), ("tool", "Tool output"), ("assistant", "Ambiguous")),
            _chat(("user", "First"), ("assistant", ""), ("user", "Next"), ("assistant", "Answer")),
            dict(_chat(("user", "No answer")), input="stale", output="stale"),
        ]
        complete = _chat(("user", "First"), ("assistant", "Answer"))
        dangling = _chat(("user", "First"), ("assistant", "Answer"), ("user", "Next"), ("assistant", " "))
        self.assertEqual(_read_sft_pairs(self._source(*invalid, complete, dangling)),
                         ([("First", "Answer")], len(invalid) + 1))
        exported, = self._export([*invalid, dangling])
        self.assertEqual(exported["messages"], complete["messages"])

    def test_unanswered_only_is_rejected_before_workspace_creation(self):
        row = _chat(("user", "Pending"))
        workspace = self.root / "workspace"
        with self.assertRaises(StudioError) as error:
            import_sft_pairs_file(workspace, self._source(row))
        self.assertEqual(error.exception.code, "DF812")
        self.assertFalse(workspace.exists())
        with self.assertRaises(StudioError) as error:
            self._export([row])
        self.assertEqual(error.exception.code, "DF812")

    def test_original_flat_aliases_and_single_turn_still_work(self):
        self.assertEqual(_extract_sft_pair({"ja": "朝", "vi": "Sáng"}), ("朝", "Sáng"))
        self.assertEqual(_extract_sft_pair(_chat(("user", "Q"), ("assistant", "A"))), ("Q", "A"))
        self.assertEqual(_extract_sft_pair({"instruction": "Q", "input": " ", "output": "A"}), ("Q", "A"))
        exported, = self._export([{"prompt": "Q", "response": "A"}], system_prompt="Rules")
        self.assertEqual(exported["messages"], _chat(("system", "Rules"), ("user", "Q"), ("assistant", "A"))["messages"])
