"""DF-017: the file picker imports SFT, not raw preference files."""

import csv
import json
import unicodedata
from pathlib import Path

import pytest

from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.pairs import (
    StudioPairStore,
    export_preference_from_dataset_rows,
    export_preference_jsonl,
    import_sft_pairs_file,
    read_dataset_export_rows,
)
from dataforge_workbench.studio.service import StudioService


FORMATS = ("jsonl", "csv", "tsv")
PROMPT = 'Dịch "東京", từ tiếng Nhật:\nMục\t0007'
CHOSEN = 'Đúng: "Hà Nội", số 3,14\nDòng\tthứ hai'
REJECTED = 'Sai: "東京", số 314\nKhông\tchọn'


def _write(path: Path, *rows: dict[str, str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        if path.suffix == ".jsonl":
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\r\n")
        else:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]), delimiter="\t" if path.suffix == ".tsv" else ",")
            writer.writeheader()
            writer.writerows(rows)


@pytest.mark.parametrize("extension", FORMATS)
def test_sft_preserves_multiline_columns_through_verified_dataset(tmp_path, extension):
    source = tmp_path / f"nguồn.{extension}"
    example = {"response": unicodedata.normalize("NFD", CHOSEN), "prompt": PROMPT}
    _write(source, example, {"prompt": "thiếu đáp án"}, {"response": "thiếu câu hỏi"}, example)
    workspace = tmp_path / "workspace"
    report = StudioService(workspace).import_sft_file(source_path=source)
    assert (report["source_format"], report["accepted_count"], report["skipped_count"]) == (extension, 1, 3)
    _, [row] = read_dataset_export_rows(workspace, report["manifest_artifact_id"])
    assert (row["input"], row["output"]) == (f"Instruction:\n{PROMPT}\n\nResponse:", CHOSEN)


@pytest.mark.parametrize("extension", FORMATS)
def test_raw_preference_columns_are_not_silently_treated_as_sft(tmp_path, extension):
    source = tmp_path / f"pairs.{extension}"
    _write(source, {"prompt": PROMPT, "chosen": CHOSEN, "rejected": REJECTED})
    workspace = tmp_path / "workspace"
    with pytest.raises(StudioError) as err:
        import_sft_pairs_file(workspace, source)
    assert err.value.code == "DF812"
    assert not workspace.exists()


@pytest.mark.parametrize("extension", FORMATS)
def test_sft_syntax_error_names_physical_line_without_publishing(tmp_path, extension):
    source = tmp_path / f"broken.{extension}"
    _write(source, {"input": "Hà Nội\ndòng hai", "output": "東京"})
    # One blank physical line. JSON string newlines are escaped; CSV/TSV span two lines.
    with source.open("ab") as stream:
        stream.write(b'\r\n{"private":}\r\n' if extension == "jsonl" else b'\r\n"private"oops\r\n')
    workspace = tmp_path / "workspace"
    with pytest.raises(StudioError) as err:
        import_sft_pairs_file(workspace, source)
    assert err.value.code == "DF617"
    assert not workspace.exists()
    assert "private" not in err.value.message
    assert ("line 3:" if extension == "jsonl" else "line 5:") in err.value.message


@pytest.mark.parametrize("aliases", [False, True])
def test_preference_rows_keep_direction_and_drop_incomplete_or_reversed_pairs(tmp_path, aliases):
    p, c, r = ("input", "positive_response", "negative_response") if aliases else ("prompt", "chosen", "rejected")
    rows = [
        {r: REJECTED, p: PROMPT, c: CHOSEN},
        {p: PROMPT, c: REJECTED, r: CHOSEN},
        {p: "thiếu chọn", r: REJECTED},
        {p: "thiếu loại", c: CHOSEN},
        {c: CHOSEN, r: REJECTED},
    ]
    report = export_preference_from_dataset_rows(tmp_path, iter(rows))
    assert (report["valid_count"], report["dropped_count"]) == (1, 4)
    assert (report["qa"]["empty_fields_count"], report["qa"]["reversed_pair_count"]) == (3, 1)
    value = json.loads(Path(report["path"]).read_bytes())
    assert (value["prompt"], value["chosen"], value["rejected"]) == (PROMPT, CHOSEN, REJECTED)


def test_pair_store_round_trip_keeps_positive_as_chosen(tmp_path):
    store = StudioPairStore(tmp_path)
    pair, _ = store.add_pair(trait="dịch", prompt=PROMPT, positive_response=CHOSEN, negative_response=REJECTED)
    report = export_preference_jsonl(tmp_path)
    row = json.loads(Path(report["path"]).read_bytes())
    assert row["pair_id"] == pair.pair_id
    assert (row["prompt"], row["chosen"], row["rejected"]) == (PROMPT, CHOSEN, REJECTED)
