from __future__ import annotations

import io
from pathlib import Path

import pytest

from dataforge_workbench.artifacts.local import LocalArtifactStore
from dataforge_workbench.artifacts.record_ndjson import iter_record_ndjson
from dataforge_workbench.domain.artifact import Artifact
from dataforge_workbench.domain.asset import SourceAsset
from dataforge_workbench.subtitles import SubtitleImportConfig, SubtitleImportStage
from dataforge_workbench.subtitles.errors import SubtitleFailure
from dataforge_workbench.subtitles.models import SubtitleCue, SubtitleSourceInput
from dataforge_workbench.subtitles.parser import iter_decoded_lines, parse_webvtt


def _parse_vtt_bytes(
    payload: bytes,
    *,
    profile: str = "permissive-v1",
) -> tuple[list[SubtitleCue], list[str]]:
    encodings: list[str] = []
    lines = iter_decoded_lines(
        io.BytesIO(payload),
        encodings,
        utf8_only=(profile == "w3c-2026-strict"),
    )
    return list(parse_webvtt(lines, profile=profile)), encodings  # type: ignore[arg-type]


def _make_vtt_source(tmp_path: Path, payload: bytes) -> tuple[LocalArtifactStore, SubtitleSourceInput]:
    store = LocalArtifactStore(tmp_path / "artifacts")
    temp = store.put_temp()
    temp.write(payload)
    temp.close()
    ref = store.publish_atomic(temp, artifact_id="vtt-source")
    artifact = Artifact(
        artifact_id=ref.artifact_id,
        content_hash=ref.content_hash,
        size_bytes=len(payload),
        media_type="text/vtt",
        schema_id="dataforge.subtitle.source",
        schema_version="1",
        source_asset_id="asset-vtt",
    )
    asset = SourceAsset(
        id="asset-vtt",
        kind="subtitle",
        source_locator="/missing/source.vtt",
        source_version=None,
        content_hash=ref.content_hash,
    )
    return store, SubtitleSourceInput(asset, artifact, ref)


def _run_stage(
    tmp_path: Path,
    payload: bytes,
    *,
    config: SubtitleImportConfig | None = None,
) -> list:
    store, source = _make_vtt_source(tmp_path, payload)
    result = next(
        SubtitleImportStage(store, config or SubtitleImportConfig(format="webvtt")).process(
            [source], None
        )
    )
    with store.open(result.ref) as stream:
        return list(iter_record_ndjson(stream))


def test_vtt_cue_identifier_with_double_dash_is_accepted() -> None:
    payload = (
        b"WEBVTT\n\n"
        b"cue--1\n00:00.000 --> 00:01.000\nFirst\n\n"
        b"--\n00:01.000 --> 00:02.000\nSecond\n"
    )
    cues, _ = _parse_vtt_bytes(payload)
    assert [cue.cue_identifier for cue in cues] == ["cue--1", "--"]
    assert [cue.content for cue in cues] == ["First", "Second"]


def test_vtt_cue_identifier_containing_arrow_is_rejected_as_timing() -> None:
    payload = b"WEBVTT\n\nid-->1\n00:00.000 --> 00:01.000\nBad\n"
    with pytest.raises(SubtitleFailure) as error:
        _parse_vtt_bytes(payload)
    assert error.value.code == "DF260"


def test_vtt_standalone_identifier_without_timing_raises_df262() -> None:
    payload = b"WEBVTT\n\norphan-id\n"
    with pytest.raises(SubtitleFailure) as error:
        _parse_vtt_bytes(payload)
    assert error.value.code == "DF262"


@pytest.mark.parametrize(
    "timing_line",
    [
        b"00:00.000 -->",
        b"00:00.000 --> align:start",
        b"00:00.000 --> 00:01,000",
        b"00:00.000 --> 00:01.00",
        b"00:00.000 --> 00:60.000",
        b"00:00.000 --> 01.000",
    ],
)
def test_vtt_missing_or_malformed_end_time_raises_df260(timing_line: bytes) -> None:
    payload = b"WEBVTT\n\n" + timing_line + b"\nText\n"
    with pytest.raises(SubtitleFailure) as error:
        _parse_vtt_bytes(payload)
    assert error.value.code == "DF260"


def test_vtt_three_digit_minutes_with_hours_is_accepted() -> None:
    payload = b"WEBVTT\n\n01:005:00.000 --> 01:005:01.000\nPermissive minutes\n"
    cues, _ = _parse_vtt_bytes(payload)
    assert len(cues) == 1
    assert (cues[0].start_ms, cues[0].end_ms) == (3_900_000, 3_901_000)


def test_vtt_zero_duration_cue_is_accepted() -> None:
    payload = b"WEBVTT\n\n00:01.000 --> 00:01.000\nInstant\n"
    cues, _ = _parse_vtt_bytes(payload)
    assert len(cues) == 1
    assert (cues[0].start_ms, cues[0].end_ms) == (1_000, 1_000)


def test_vtt_reversed_end_time_raises_df261() -> None:
    payload = b"WEBVTT\n\n00:02.000 --> 00:01.000\nBackwards\n"
    with pytest.raises(SubtitleFailure) as error:
        _parse_vtt_bytes(payload)
    assert error.value.code == "DF261"


def test_vtt_overlapping_and_out_of_order_cues_are_accepted_and_stage_sorted(tmp_path: Path) -> None:
    payload = (
        b"WEBVTT\n\n"
        b"late\n00:03.000 --> 00:04.000\nLate\n\n"
        b"first\n00:00.000 --> 00:05.000\nSpan\n\n"
        b"overlap\n00:02.000 --> 00:04.000\nOverlap\n"
    )
    cues, _ = _parse_vtt_bytes(payload)
    assert [cue.cue_identifier for cue in cues] == ["late", "first", "overlap"]
    assert [cue.source_cue_ordinal for cue in cues] == [0, 1, 2]

    records = _run_stage(tmp_path, payload)
    assert [r.extensions["subtitle"]["cue_identifier"] for r in records] == [
        "first",
        "overlap",
        "late",
    ]
    assert [r.extensions["subtitle"]["source_cue_ordinal"] for r in records] == [1, 2, 0]


def test_vtt_header_allows_leading_blank_lines_and_lowercase() -> None:
    payload = b"\n\nwebvtt title\n\n00:00.000 --> 00:01.000\nHello\n"
    cues, _ = _parse_vtt_bytes(payload)
    assert [cue.content for cue in cues] == ["Hello"]


def test_vtt_header_requires_whitespace_separator_if_suffixed() -> None:
    payload = b"WEBVTTx\n\n00:00.000 --> 00:01.000\nHello\n"
    with pytest.raises(SubtitleFailure) as error:
        _parse_vtt_bytes(payload)
    assert error.value.code == "DF254"


def test_vtt_header_consumes_x_timestamp_map_without_offsetting_cues() -> None:
    payload = (
        b"WEBVTT\n"
        b"X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:900000\n\n"
        b"00:01.000 --> 00:02.000\nSynced\n"
    )
    cues, _ = _parse_vtt_bytes(payload)
    assert len(cues) == 1
    assert (cues[0].start_ms, cues[0].end_ms) == (1_000, 2_000)
    assert cues[0].content == "Synced"


def test_vtt_header_swallows_arrow_before_first_blank_line() -> None:
    payload = (
        b"WEBVTT\n"
        b"00:00.000 --> 00:01.000\n\n"
        b"00:02.000 --> 00:03.000\nAfter blank\n"
    )
    cues, _ = _parse_vtt_bytes(payload)
    assert len(cues) == 1
    assert (cues[0].start_ms, cues[0].end_ms) == (2_000, 3_000)
    assert cues[0].content == "After blank"


def test_vtt_note_style_region_case_insensitive_and_post_cue_skipped() -> None:
    payload = (
        b"WEBVTT\n\n"
        b"note leading comment\nline two\n\n"
        b"00:00.000 --> 00:01.000\nCue\n\n"
        b"Style\n::cue { color: red; }\n\n"
        b"region\nid:r1\n"
    )
    cues, _ = _parse_vtt_bytes(payload)
    assert len(cues) == 1
    assert cues[0].content == "Cue"


def test_vtt_note_followed_by_tab_is_not_skipped_and_fails() -> None:
    payload = b"WEBVTT\n\nNOTE\tcomment\nbody\n"
    with pytest.raises(SubtitleFailure) as error:
        _parse_vtt_bytes(payload)
    assert error.value.code == "DF262"


def test_vtt_style_with_trailing_text_is_not_skipped() -> None:
    payload = b"WEBVTT\n\nSTYLE extra\n::cue {}\n"
    with pytest.raises(SubtitleFailure) as error:
        _parse_vtt_bytes(payload)
    assert error.value.code == "DF262"


def test_vtt_duplicate_cue_ids_are_both_emitted_with_distinct_ordinals() -> None:
    payload = (
        b"WEBVTT\n\n"
        b"dup-1\n00:00.000 --> 00:01.000\nFirst\n\n"
        b"dup-1\n00:01.000 --> 00:02.000\nSecond\n"
    )
    cues, _ = _parse_vtt_bytes(payload)
    assert [(c.cue_identifier, c.source_cue_ordinal, c.content) for c in cues] == [
        ("dup-1", 0, "First"),
        ("dup-1", 1, "Second"),
    ]


def test_vtt_tied_timestamps_preserve_both_cues_in_source_order(tmp_path: Path) -> None:
    payload = (
        b"WEBVTT\n\n"
        b"00:01.000 --> 00:02.000\n<v Alice>Line A</v>\n\n"
        b"00:01.000 --> 00:02.000\n<v Bob>Line B</v>\n"
    )
    records = _run_stage(tmp_path, payload)
    assert [
        (r.metadata["start_ms"], r.metadata["end_ms"], r.metadata["speaker_id"], r.content)
        for r in records
    ] == [
        (1_000, 2_000, "Alice", "Line A"),
        (1_000, 2_000, "Bob", "Line B"),
    ]
    assert [r.extensions["subtitle"]["source_cue_ordinal"] for r in records] == [0, 1]


def test_vtt_utf8_bom_is_stripped_and_decoded_as_utf8() -> None:
    payload = b"\xef\xbb\xbfWEBVTT\n\n00:00.000 --> 00:01.000\nBOM\n"
    cues, encodings = _parse_vtt_bytes(payload)
    assert encodings == ["utf-8"]
    assert [cue.content for cue in cues] == ["BOM"]


def test_vtt_utf16_le_bom_is_also_accepted_by_decoder() -> None:
    payload = b"\xff\xfe" + "WEBVTT\n\n00:00.000 --> 00:01.000\nUTF16\n".encode("utf-16-le")
    cues, encodings = _parse_vtt_bytes(payload)
    assert encodings == ["utf-16-le"]
    assert [cue.content for cue in cues] == ["UTF16"]


def test_subtitle_import_config_webvtt_profile_validation() -> None:
    assert SubtitleImportConfig().webvtt_profile == "permissive-v1"
    assert SubtitleImportConfig(webvtt_profile="w3c-2026-strict").webvtt_profile == "w3c-2026-strict"
    with pytest.raises(ValueError, match="unsupported webvtt profile"):
        SubtitleImportConfig(webvtt_profile="invalid-profile")  # type: ignore[arg-type]


def test_strict_rejects_utf16_bom_and_accepts_utf8_bom(tmp_path: Path) -> None:
    utf8_bom_payload = b"\xef\xbb\xbfWEBVTT\n\n00:00.000 --> 00:01.000\nBOM\n"
    cues, encodings = _parse_vtt_bytes(utf8_bom_payload, profile="w3c-2026-strict")
    assert encodings == ["utf-8"]
    assert [cue.content for cue in cues] == ["BOM"]

    utf16_payload = b"\xff\xfe" + "WEBVTT\n\n00:00.000 --> 00:01.000\nUTF16\n".encode("utf-16-le")
    with pytest.raises(SubtitleFailure) as error:
        _parse_vtt_bytes(utf16_payload, profile="w3c-2026-strict")
    assert error.value.code == "DF255"

    store, source = _make_vtt_source(tmp_path, utf16_payload)
    with pytest.raises(SubtitleFailure) as stage_error:
        next(
            SubtitleImportStage(
                store,
                SubtitleImportConfig(format="auto", webvtt_profile="w3c-2026-strict"),
            ).process([source], None)
        )
    assert stage_error.value.code == "DF255"


@pytest.mark.parametrize(
    "payload",
    [
        b"\nWEBVTT\n\n00:00.000 --> 00:01.000\nLeading blank\n",
        b"webvtt\n\n00:00.000 --> 00:01.000\nLowercase\n",
        b"WEBVTTx\n\n00:00.000 --> 00:01.000\nNo separator\n",
    ],
)
def test_strict_rejects_non_conforming_header(payload: bytes) -> None:
    with pytest.raises(SubtitleFailure) as error:
        _parse_vtt_bytes(payload, profile="w3c-2026-strict")
    assert error.value.code == "DF254"


def test_strict_aborts_header_on_arrow_before_first_blank_line() -> None:
    immediate_cue = b"WEBVTT\n00:00.000 --> 00:01.000\nImmediate\n"
    cues, _ = _parse_vtt_bytes(immediate_cue, profile="w3c-2026-strict")
    assert len(cues) == 1
    assert (cues[0].start_ms, cues[0].end_ms, cues[0].content) == (0, 1_000, "Immediate")

    empty_cue_after_header_arrow = (
        b"WEBVTT\n"
        b"00:00.000 --> 00:01.000\n\n"
        b"00:02.000 --> 00:03.000\nAfter blank\n"
    )
    with pytest.raises(SubtitleFailure) as error:
        _parse_vtt_bytes(empty_cue_after_header_arrow, profile="w3c-2026-strict")
    assert error.value.code == "DF263"


def test_strict_note_style_region_casing_whitespace_and_placement() -> None:
    valid_payload = (
        b"WEBVTT\tTitle\n\n"
        b"STYLE  \t\n::cue { color: red; }\n\n"
        b"REGION\t\nid:r1\n\n"
        b"NOTE\tpre-cue tab note\nline two\n\n"
        b"00:00.000 --> 00:01.000\nCue\n\n"
        b"NOTE post-cue space note\n"
    )
    cues, _ = _parse_vtt_bytes(valid_payload, profile="w3c-2026-strict")
    assert [cue.content for cue in cues] == ["Cue"]

    with pytest.raises(SubtitleFailure) as lowercase_note_err:
        _parse_vtt_bytes(b"WEBVTT\n\nnote lower\n\n00:00.000 --> 00:01.000\nCue\n", profile="w3c-2026-strict")
    assert lowercase_note_err.value.code == "DF262"

    with pytest.raises(SubtitleFailure) as post_cue_style_err:
        _parse_vtt_bytes(
            b"WEBVTT\n\n00:00.000 --> 00:01.000\nCue\n\nSTYLE\n::cue {}\n",
            profile="w3c-2026-strict",
        )
    assert post_cue_style_err.value.code == "DF254"

    with pytest.raises(SubtitleFailure) as post_cue_region_err:
        _parse_vtt_bytes(
            b"WEBVTT\n\n00:00.000 --> 00:01.000\nCue\n\nREGION\nid:r1\n",
            profile="w3c-2026-strict",
        )
    assert post_cue_region_err.value.code == "DF254"

    with pytest.raises(SubtitleFailure) as trailing_text_style_err:
        _parse_vtt_bytes(b"WEBVTT\n\nSTYLE extra\n::cue {}\n", profile="w3c-2026-strict")
    assert trailing_text_style_err.value.code == "DF262"


def test_strict_enforces_two_digit_minutes_with_hours_and_nonzero_duration() -> None:
    valid_hours, _ = _parse_vtt_bytes(
        b"WEBVTT\n\n01:05:00.000 --> 01:05:01.000\nValid\n",
        profile="w3c-2026-strict",
    )
    assert (valid_hours[0].start_ms, valid_hours[0].end_ms) == (3_900_000, 3_901_000)

    with pytest.raises(SubtitleFailure) as three_digit_min_err:
        _parse_vtt_bytes(
            b"WEBVTT\n\n01:005:00.000 --> 01:005:01.000\nBad minutes\n",
            profile="w3c-2026-strict",
        )
    assert three_digit_min_err.value.code == "DF260"

    with pytest.raises(SubtitleFailure) as zero_dur_err:
        _parse_vtt_bytes(
            b"WEBVTT\n\n00:01.000 --> 00:01.000\nZero\n",
            profile="w3c-2026-strict",
        )
    assert zero_dur_err.value.code == "DF261"


def test_strict_enforces_non_decreasing_start_times_and_unique_identifiers() -> None:
    tied_cues, _ = _parse_vtt_bytes(
        b"WEBVTT\n\na\n00:01.000 --> 00:02.000\nA\n\nb\n00:01.000 --> 00:03.000\nB\n",
        profile="w3c-2026-strict",
    )
    assert [c.cue_identifier for c in tied_cues] == ["a", "b"]

    with pytest.raises(SubtitleFailure) as out_of_order_err:
        _parse_vtt_bytes(
            b"WEBVTT\n\n00:02.000 --> 00:03.000\nFirst\n\n00:01.000 --> 00:02.000\nSecond\n",
            profile="w3c-2026-strict",
        )
    assert out_of_order_err.value.code == "DF261"

    with pytest.raises(SubtitleFailure) as dup_id_err:
        _parse_vtt_bytes(
            b"WEBVTT\n\ndup\n00:00.000 --> 00:01.000\nFirst\n\ndup\n00:01.000 --> 00:02.000\nSecond\n",
            profile="w3c-2026-strict",
        )
    assert dup_id_err.value.code == "DF262"


def test_stage_isolates_cache_signatures_parser_identities_and_record_ids_per_profile(
    tmp_path: Path,
) -> None:
    payload = b"WEBVTT\n\ncue-1\n00:00.000 --> 00:01.000\nHello\n"
    store, source = _make_vtt_source(tmp_path, payload)

    default_stage = SubtitleImportStage(store)
    permissive_stage = SubtitleImportStage(
        store,
        SubtitleImportConfig(format="webvtt", webvtt_profile="permissive-v1"),
    )
    strict_stage = SubtitleImportStage(
        store,
        SubtitleImportConfig(format="webvtt", webvtt_profile="w3c-2026-strict"),
    )

    assert default_stage.signature(source) == SubtitleImportStage(store, SubtitleImportConfig()).signature(source)
    assert permissive_stage.signature(source) != strict_stage.signature(source)

    permissive_artifact = next(permissive_stage.process([source], None))
    strict_artifact = next(strict_stage.process([source], None))

    assert permissive_artifact.artifact.metadata["subtitle_parser_identity"] == "subtitle-parser:webvtt:v1"
    assert strict_artifact.artifact.metadata["subtitle_parser_identity"] == "subtitle-parser:webvtt:w3c-2026-v1"
    assert (
        permissive_artifact.artifact.metadata["subtitle_policy_identity"]
        != strict_artifact.artifact.metadata["subtitle_policy_identity"]
    )

    with store.open(permissive_artifact.ref) as stream:
        permissive_records = list(iter_record_ndjson(stream))
    with store.open(strict_artifact.ref) as stream:
        strict_records = list(iter_record_ndjson(stream))

    assert len(permissive_records) == 1 and len(strict_records) == 1
    assert permissive_records[0].id != strict_records[0].id
    assert permissive_records[0].extensions["subtitle"]["format"] == "webvtt"
    assert strict_records[0].extensions["subtitle"]["format"] == "webvtt"
    assert permissive_records[0].lineage["subtitle_parser_identity"] == "subtitle-parser:webvtt:v1"
    assert strict_records[0].lineage["subtitle_parser_identity"] == "subtitle-parser:webvtt:w3c-2026-v1"
