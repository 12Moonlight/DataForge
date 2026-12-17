from __future__ import annotations

import ast
import builtins
from dataclasses import replace
from pathlib import Path

import pytest

import dataforge_workbench.subtitles.stage as subtitle_stage
from dataforge_workbench.artifacts.local import LocalArtifactStore
from dataforge_workbench.artifacts.record_ndjson import iter_record_ndjson
from dataforge_workbench.cache.sqlite import SQLiteStageCache
from dataforge_workbench.domain.artifact import Artifact, ArtifactRef
from dataforge_workbench.domain.asset import SourceAsset
from dataforge_workbench.executors._coordinator import StageCommitCoordinator, StagePlan
from dataforge_workbench.segmenters import ConversationSegmentStage
from dataforge_workbench.state import SQLiteStateRepository
from dataforge_workbench.state._transient_sqlite import transient_sqlite
from dataforge_workbench.subtitles import SubtitleImportConfig, SubtitleImportStage
from dataforge_workbench.subtitles.errors import SubtitleFailure
from dataforge_workbench.subtitles.models import SubtitleSourceInput
from dataforge_workbench.subtitles.parser import iter_decoded_lines


def _publish_source(
    tmp_path: Path,
    payload: bytes,
    *,
    artifact_id: str = "subtitle-source-artifact",
    locator: str = "/missing/source.srt",
    media_type: str = "application/octet-stream",
) -> tuple[LocalArtifactStore, SubtitleSourceInput]:
    store = LocalArtifactStore(tmp_path / "artifacts")
    temp = store.put_temp()
    temp.write(payload)
    temp.close()
    ref = store.publish_atomic(temp, artifact_id=artifact_id)
    artifact = Artifact(
        artifact_id=ref.artifact_id,
        content_hash=ref.content_hash,
        size_bytes=len(payload),
        media_type=media_type,
        schema_id="dataforge.subtitle.source",
        schema_version="1",
        source_asset_id="asset-subtitle",
    )
    asset = SourceAsset(
        id="asset-subtitle",
        kind="subtitle",
        source_locator=locator,
        source_version=None,
        content_hash=ref.content_hash,
    )
    return store, SubtitleSourceInput(asset, artifact, ref)


def _records(store: LocalArtifactStore, result) -> list:
    with store.open(result.ref) as stream:
        return list(iter_record_ndjson(stream))


def _run(
    tmp_path: Path,
    payload: bytes,
    *,
    config: SubtitleImportConfig | None = None,
    artifact_id: str = "subtitle-source-artifact",
    locator: str = "/missing/source.srt",
    media_type: str = "application/octet-stream",
):
    store, source = _publish_source(
        tmp_path,
        payload,
        artifact_id=artifact_id,
        locator=locator,
        media_type=media_type,
    )
    result = next(SubtitleImportStage(store, config).process([source], None))
    return store, source, result


SRT = b"1\n00:00:00,000 --> 00:00:01,000\nHello &amp; world.<br>Next.\n"
VTT = b"WEBVTT\n\ncue-a\n00:00.000 --> 00:01.000 align:start\n<v Alice>Hello.</v>\n"
ASS = (
    b"[Script Info]\nScriptType: v4.00+\n[Events]\n"
    b"Format: Layer, Start, End, Style, Name, Text\n"
    b"Dialogue: 0,0:00:00.00,0:00:01.00,Default,Alice,Hello, with comma\n"
)
SSA = (
    b"[Script Info]\nScriptType: v4.00\n[Events]\n"
    b"Format: Layer, Start, End, Style, Name, Text\n"
    b"Dialogue: 0,0:00:00.00,0:00:01.00,Default,Bob,Hello\n"
)


def test_subtitles_public_facade_is_exact():
    from dataforge_workbench import subtitles

    assert set(subtitles.__all__) == {"SubtitleImportConfig", "SubtitleImportStage"}
    assert hasattr(subtitles, "SubtitleImportConfig")
    assert hasattr(subtitles, "SubtitleImportStage")
    assert not hasattr(subtitles, "SubtitleSourceInput")
    assert not hasattr(subtitles, "SubtitleFailure")


def test_subtitle_cue_index_uses_file_backed_transient_state_and_cleans_up():
    with transient_sqlite() as connection:
        database_path = Path(connection.execute("PRAGMA database_list").fetchone()[2])
        scratch_root = database_path.parent
        assert database_path.is_file()
        assert scratch_root.name.startswith("dataforge-transient-sqlite-")
        assert connection.in_transaction
        connection.execute("CREATE TABLE cue_index(value INTEGER NOT NULL)")
        connection.executemany("INSERT INTO cue_index VALUES (?)", [(i,) for i in range(100)])
        assert connection.in_transaction
    assert not scratch_root.exists()


def test_transient_sqlite_cleans_up_after_exception():
    with pytest.raises(RuntimeError), transient_sqlite() as connection:
        database_path = Path(connection.execute("PRAGMA database_list").fetchone()[2])
        scratch_root = database_path.parent
        assert database_path.is_file()
        raise RuntimeError("test-only transient failure")
    assert not scratch_root.exists()


def test_stage_spec_and_config_are_locked(tmp_path: Path):
    store, source = _publish_source(tmp_path, SRT)
    stage = SubtitleImportStage(store)
    assert stage.spec.name == "subtitle_import"
    assert stage.spec.stage_class == "dataforge.subtitles.SubtitleImportStage"
    assert stage.spec.input.type_id == "dataforge.subtitle_source_input"
    assert stage.spec.input.schema_version == "1"
    assert stage.spec.batch.mode == "stream"
    assert stage.spec.cache.enabled is True
    assert stage.spec.resources.network is False
    assert stage.spec.resumable is True
    assert stage.signature(source) == stage.stage_signature(source)
    with pytest.raises(ValueError):
        SubtitleImportConfig(format="bad")  # type: ignore[arg-type]


def test_stage_signature_binds_semantic_hints_but_not_physical_artifact_id(tmp_path: Path):
    store, source = _publish_source(tmp_path, SRT, locator="/missing/source.srt")
    stage = SubtitleImportStage(store)
    physical_only = replace(
        source,
        artifact=replace(source.artifact, artifact_id="physical-other"),
        ref=ArtifactRef("physical-other", source.ref.content_hash),
    )
    assert stage.signature(source) == stage.signature(physical_only)
    changed_asset = replace(source, asset=replace(source.asset, id="asset-other"))
    assert stage.signature(source) != stage.signature(changed_asset)
    assert stage.signature(source) != SubtitleImportStage(
        store, SubtitleImportConfig(format="srt")
    ).signature(source)
    changed_suffix = replace(source, asset=replace(source.asset, source_locator="/missing/source.vtt"))
    assert stage.signature(source) != stage.signature(changed_suffix)
    changed_media = replace(source, artifact=replace(source.artifact, media_type="text/vtt"))
    assert stage.signature(source) != stage.signature(changed_media)


@pytest.mark.parametrize(
    ("payload", "format_name"),
    [(SRT, "srt"), (VTT, "webvtt"), (ASS, "ass"), (SSA, "ssa")],
)
def test_all_formats_emit_canonical_records_and_pass_unchanged_m4(
    tmp_path: Path, payload: bytes, format_name: str
):
    store, _source, imported = _run(
        tmp_path / format_name,
        payload,
        config=SubtitleImportConfig(format=format_name),
        locator=f"/missing/source.{format_name if format_name != 'webvtt' else 'vtt'}",
    )
    records = _records(store, imported)
    assert imported.record_count == 1
    assert records[0].media_refs == (f"subtitle-source:{imported.artifact.provenance['source_subtitle_content_hash']}",)
    segmented = next(ConversationSegmentStage(store).process([imported], None))
    assert segmented.record_count == 1
    with store.open(segmented.ref) as stream:
        output = next(iter_record_ndjson(stream))
    assert output.lineage["parent_ids"] == [records[0].id]
    assert output.metadata["start_ms"] == records[0].metadata["start_ms"]
    assert output.metadata["end_ms"] == records[0].metadata["end_ms"]


def test_srt_markup_entities_and_metadata_are_semantic(tmp_path: Path):
    store, _source, result = _run(tmp_path, SRT, config=SubtitleImportConfig(format="srt"))
    record = _records(store, result)[0]
    assert record.content == "Hello & world.\nNext."
    assert record.metadata["language"] is None
    assert record.metadata["language_source"] == "unknown"
    assert record.extensions["subtitle"]["format"] == "srt"
    assert record.extensions["subtitle"]["cue_identifier"] == "1"
    assert "speaker_id" not in record.metadata


def test_webvtt_blocks_settings_and_explicit_voice(tmp_path: Path):
    payload = b"WEBVTT metadata\n\nNOTE ignored\nbody\n\nSTYLE\n::cue {}\n\nREGION\nid:one\n\n00:00.000 --> 00:01.000 align:start\n<v Alice>Hi</v>\n"
    store, _source, result = _run(tmp_path, payload, config=SubtitleImportConfig(format="webvtt"))
    record = _records(store, result)[0]
    assert record.metadata["speaker_id"] == "Alice"
    assert record.extensions["subtitle"]["speaker_source"] == "webvtt_voice"
    assert record.extensions["subtitle"]["source_cue_ordinal"] == 0


def test_webvtt_header_metadata_is_consumed_before_first_separator(tmp_path: Path):
    payload = b"WEBVTT\nKind: captions\nLanguage: en\n\n00:00.000 --> 00:01.000\nHello\n"
    store, _source, result = _run(tmp_path, payload, config=SubtitleImportConfig(format="webvtt"))
    assert [record.content for record in _records(store, result)] == ["Hello"]


def test_webvtt_no_hour_minutes_are_unbounded_but_hour_form_is_bounded(tmp_path: Path):
    payload = (
        b"WEBVTT\n\n60:00.000 --> 100:00.000\nlong\n\n"
        b"01:02:03.000 --> 01:02:04.000\nhour\n"
    )
    store, _source, result = _run(tmp_path, payload, config=SubtitleImportConfig(format="webvtt"))
    records = _records(store, result)
    assert [(record.metadata["start_ms"], record.metadata["end_ms"]) for record in records] == [
        (3_600_000, 6_000_000),
        (3_723_000, 3_724_000),
    ]
    with pytest.raises(SubtitleFailure) as error:
        _run(
            tmp_path / "invalid-hour-minute",
            b"WEBVTT\n\n01:60:00.000 --> 01:60:01.000\ninvalid\n",
            config=SubtitleImportConfig(format="webvtt"),
        )
    assert error.value.code == "DF260"


def test_webvtt_multiple_voices_do_not_infer_one_speaker(tmp_path: Path):
    payload = b"WEBVTT\n\n00:00.000 --> 00:01.000\n<v Alice>A</v> <v Bob>B</v>\n"
    store, _source, result = _run(tmp_path, payload, config=SubtitleImportConfig(format="webvtt"))
    record = _records(store, result)[0]
    assert "speaker_id" not in record.metadata
    assert record.extensions["subtitle"]["voice_labels"] == ["Alice", "Bob"]
    assert record.extensions["subtitle"]["speaker_source"] == "webvtt_voice_multiple"


def test_ass_text_must_be_final_and_commas_are_lossless(tmp_path: Path):
    valid_store, _source, valid = _run(tmp_path / "valid", ASS, config=SubtitleImportConfig(format="ass"))
    assert _records(valid_store, valid)[0].content == "Hello, with comma"
    invalid = ASS.replace(b"Name, Text", b"Text, Name")
    with pytest.raises(SubtitleFailure) as error:
        _run(tmp_path / "invalid", invalid, config=SubtitleImportConfig(format="ass"))
    assert error.value.code == "DF254"


def test_ass_ssa_speaker_is_explicit_only(tmp_path: Path):
    store, _source, result = _run(tmp_path, SSA, config=SubtitleImportConfig(format="ssa"))
    record = _records(store, result)[0]
    assert record.metadata["speaker_id"] == "Bob"
    assert record.extensions["subtitle"]["speaker_source"] == "ssa_name"

    srt_store, _source, srt_result = _run(tmp_path / "srt", b"1\n00:00:00,000 --> 00:00:01,000\nNAME: hello\n", config=SubtitleImportConfig(format="srt"))
    assert "speaker_id" not in _records(srt_store, srt_result)[0].metadata


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16-le", "utf-16-be"])
def test_supported_encodings_have_identical_semantics_but_source_bound_identity(
    tmp_path: Path, encoding: str
):
    text = SRT.decode("utf-8")
    encoded = text.encode(encoding)
    if encoding == "utf-16-le":
        encoded = b"\xff\xfe" + encoded
    if encoding == "utf-16-be":
        encoded = b"\xfe\xff" + encoded
    store, _source, result = _run(tmp_path / encoding, encoded, config=SubtitleImportConfig(format="srt"))
    reference_store, _reference_source, reference = _run(
        tmp_path / "reference", SRT, config=SubtitleImportConfig(format="srt")
    )
    actual_records = _records(store, result)
    reference_records = _records(reference_store, reference)
    assert [(record.content, record.metadata["start_ms"], record.metadata["end_ms"]) for record in actual_records] == [
        (record.content, record.metadata["start_ms"], record.metadata["end_ms"])
        for record in reference_records
    ]
    if encoding == "utf-8":
        assert result.ref.content_hash == reference.ref.content_hash
        assert actual_records[0].id == reference_records[0].id
    else:
        assert result.ref.content_hash != reference.ref.content_hash
        assert actual_records[0].id != reference_records[0].id


@pytest.mark.parametrize("bom", [b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"])
def test_utf32_boms_are_rejected_before_utf16(tmp_path: Path, bom: bytes):
    with pytest.raises(SubtitleFailure) as error:
        _run(tmp_path, bom + b"ignored", config=SubtitleImportConfig(format="srt"))
    assert error.value.code == "DF255"


def test_invalid_and_bomless_utf16_are_rejected(tmp_path: Path):
    with pytest.raises(SubtitleFailure) as error:
        _run(tmp_path / "invalid", b"\xff\xfe\x00", config=SubtitleImportConfig(format="srt"))
    assert error.value.code == "DF256"
    with pytest.raises(SubtitleFailure) as error:
        _run(tmp_path / "bomless", "hello".encode("utf-16-le"), config=SubtitleImportConfig(format="srt"))
    assert error.value.code == "DF255"


class _ChunkStream:
    def __init__(self, payload: bytes, step: int):
        self.payload = payload
        self.step = step
        self.offset = 0
        self.sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        assert size >= 0
        if self.offset >= len(self.payload):
            return b""
        amount = min(size, self.step, len(self.payload) - self.offset)
        self.sizes.append(amount)
        chunk = self.payload[self.offset : self.offset + amount]
        self.offset += amount
        return chunk


def test_incremental_decoder_handles_split_utf8_and_utf16_code_units():
    utf8_stream = _ChunkStream("café\n".encode(), 1)
    assert list(iter_decoded_lines(utf8_stream)) == ["café"]
    utf16_payload = b"\xff\xfe" + "猫\n".encode("utf-16-le")
    utf16_stream = _ChunkStream(utf16_payload, 1)
    assert list(iter_decoded_lines(utf16_stream)) == ["猫"]
    assert max(utf8_stream.sizes + utf16_stream.sizes) <= 65_536


def test_explicit_format_overrides_hints_but_not_strong_content(tmp_path: Path):
    store, _source, result = _run(
        tmp_path / "override",
        SRT,
        config=SubtitleImportConfig(format="srt"),
        locator="/missing/source.vtt",
        media_type="text/vtt",
    )
    assert _records(store, result)[0].extensions["subtitle"]["format"] == "srt"
    with pytest.raises(SubtitleFailure) as error:
        _run(tmp_path / "contradiction", VTT, config=SubtitleImportConfig(format="srt"))
    assert error.value.code == "DF252"


def test_auto_detection_and_hint_conflicts_are_fail_closed(tmp_path: Path):
    store, _source, result = _run(tmp_path / "auto", SRT, locator="/missing/source.srt")
    assert _records(store, result)[0].extensions["subtitle"]["format"] == "srt"
    with pytest.raises(SubtitleFailure) as error:
        _run(tmp_path / "conflict", SRT, locator="/missing/source.srt", media_type="text/vtt")
    assert error.value.code == "DF252"
    with pytest.raises(SubtitleFailure) as error:
        _run(tmp_path / "empty", b"", locator="/missing/source")
    assert error.value.code == "DF251"


def test_zero_cue_selected_grammars_succeed(tmp_path: Path):
    fixtures = {
        "srt": b"",
        "webvtt": b"WEBVTT\n",
        "ass": b"[Events]\nFormat: Start, End, Text\n",
        "ssa": b"[Events]\nFormat: Start, End, Text\n",
    }
    for format_name, payload in fixtures.items():
        locator = f"/missing/zero.{format_name if format_name != 'webvtt' else 'vtt'}"
        store, _source, result = _run(tmp_path / format_name, payload, config=SubtitleImportConfig(format=format_name), locator=locator)
        assert result.record_count == 0
        assert result.artifact.size_bytes == 0
        with store.open(result.ref) as stream:
            assert stream.read() == b""


@pytest.mark.parametrize(
    ("payload", "format_name", "code"),
    [
        (b"WEBVTT\n\n00:00.000 --> 00:01.000\n<x>bad\n", "webvtt", "DF258"),
        (b"WEBVTT\n\n00:00.000 --> 00:01.000\n", "webvtt", "DF263"),
        (b"1\n00:00:00,000 --> 00:00:01,000\n<x>bad\n", "srt", "DF258"),
        (b"[Events]\nDialogue: 0,0:00:00.00,0:00:01.00,x\n", "ass", "DF254"),
    ],
)
def test_malformed_markup_and_structure_fail_closed(
    tmp_path: Path, payload: bytes, format_name: str, code: str
):
    with pytest.raises(SubtitleFailure) as error:
        _run(tmp_path, payload, config=SubtitleImportConfig(format=format_name))
    assert error.value.code == code


def test_timestamp_order_ties_and_range_are_exact(tmp_path: Path):
    payload = (
        b"1\n00:00:02,000 --> 00:00:03,000\nlate\n\n"
        b"2\n00:00:01,000 --> 00:00:01,000\nequal\n\n"
        b"3\n00:00:01,000 --> 00:00:02,000\ntie\n"
    )
    store, _source, result = _run(tmp_path / "ordered", payload, config=SubtitleImportConfig(format="srt"))
    records = _records(store, result)
    assert [record.content for record in records] == ["equal", "tie", "late"]
    assert [record.metadata["segment_index"] for record in records] == [0, 1, 2]
    bad = b"1\n00:00:02,000 --> 00:00:01,000\nbad\n"
    with pytest.raises(SubtitleFailure) as error:
        _run(tmp_path / "bad-range", bad, config=SubtitleImportConfig(format="srt"))
    assert error.value.code == "DF261"


def test_physical_artifact_id_and_selection_method_do_not_change_record_bytes(tmp_path: Path):
    payload = SRT
    store_a, source_a, result_a = _run(tmp_path / "a", payload, config=SubtitleImportConfig(format="srt"), artifact_id="physical-a", locator="/missing/source.srt")
    store_b, source_b, result_b = _run(tmp_path / "b", payload, config=SubtitleImportConfig(format="srt"), artifact_id="physical-b", locator="/missing/source.srt")
    with store_a.open(result_a.ref) as stream_a, store_b.open(result_b.ref) as stream_b:
        assert stream_a.read() == stream_b.read()
    assert source_a.artifact.artifact_id != source_b.artifact.artifact_id
    auto_store, _source, auto = _run(tmp_path / "auto", payload, config=SubtitleImportConfig(format="auto"), locator="/missing/source.srt")
    with store_a.open(result_a.ref) as explicit_stream, auto_store.open(auto.ref) as auto_stream:
        assert explicit_stream.read() == auto_stream.read()
    with store_a.open(result_a.ref) as stream:
        data = stream.read()
    assert b"physical-a" not in data
    assert result_a.artifact.provenance["source_subtitle_artifact_id"] == "physical-a"


def test_artifact_only_input_does_not_reopen_locator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    original_open = builtins.open

    def guarded_open(file, *args, **kwargs):
        if str(file) == "/forbidden/subtitle.srt":
            raise AssertionError("source locator was reopened")
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    store, _source, result = _run(
        tmp_path,
        SRT,
        config=SubtitleImportConfig(format="srt"),
        locator="/forbidden/subtitle.srt",
    )
    assert result.record_count == 1
    assert store.exists(result.ref)


def test_record_bytes_contain_no_physical_id_or_locator(tmp_path: Path):
    store, _source, result = _run(
        tmp_path,
        SRT,
        config=SubtitleImportConfig(format="srt"),
        artifact_id="physical-source-id",
        locator="/private/secret/subtitle.srt",
    )
    with store.open(result.ref) as stream:
        data = stream.read()
    assert b"physical-source-id" not in data
    assert b"/private/secret/subtitle.srt" not in data
    assert result.artifact.provenance["source_subtitle_artifact_id"] == "physical-source-id"


def test_physical_artifact_id_in_subtitle_content_is_allowed(tmp_path: Path):
    physical_id = "physical-source-id"
    payload = f"1\n00:00:00,000 --> 00:00:01,000\n{physical_id}\n".encode()
    store, _source, result = _run(
        tmp_path,
        payload,
        config=SubtitleImportConfig(format="srt"),
        artifact_id=physical_id,
    )
    record = _records(store, result)[0]
    assert record.content == physical_id
    assert record.media_refs == (f"subtitle-source:{result.artifact.provenance['source_subtitle_content_hash']}",)
    assert physical_id not in str(record.lineage)
    assert result.artifact.provenance["source_subtitle_artifact_id"] == physical_id


def test_stage_cache_uses_m1_and_corrupt_output_is_a_miss(tmp_path: Path):
    store, source, result = _run(tmp_path, SRT, config=SubtitleImportConfig(format="srt"))
    stage = SubtitleImportStage(store, SubtitleImportConfig(format="srt"))
    plan = StagePlan(
        stage_index=0,
        stage_class=stage.spec.stage_class,
        stage_version=stage.spec.stage_version,
        signature_schema_version="1",
        stage_signature=stage.signature(source),
        input_dependency_hashes=(source.ref.content_hash,),
    )
    with SQLiteStateRepository(tmp_path / "state.sqlite") as repository:
        repository.create_run("run-1", "subtitle")
        coordinator = StageCommitCoordinator(repository, store)
        execution = coordinator.begin_stage("run-1", plan)
        coordinator.commit_published_outputs(
            execution.stage_execution_id,
            artifacts=(result.artifact,),
            outputs=(result.ref,),
            cache_enabled=True,
        )
        repository.create_run("run-2", "subtitle")
        assert coordinator.reuse_cache("run-2", plan) == (result.ref,)
        store._path_for_id(result.ref.artifact_id).write_bytes(b"corrupt")
        assert SQLiteStageCache(repository, store).get(plan.stage_signature) is None


def test_corrupt_cache_miss_reruns_with_fresh_artifact_and_recommits_cache(tmp_path: Path):
    store, source, first = _run(tmp_path, SRT, config=SubtitleImportConfig(format="srt"))
    stage = SubtitleImportStage(store, SubtitleImportConfig(format="srt"))
    plan = StagePlan(
        0,
        stage.spec.stage_class,
        stage.spec.stage_version,
        "1",
        stage.signature(source),
        (source.ref.content_hash,),
    )
    state_path = tmp_path / "state.sqlite"
    with SQLiteStateRepository(state_path) as repository:
        repository.create_run("run-first", "subtitle")
        coordinator = StageCommitCoordinator(repository, store)
        execution = coordinator.begin_stage("run-first", plan)
        coordinator.commit_published_outputs(
            execution.stage_execution_id,
            artifacts=(first.artifact,),
            outputs=(first.ref,),
            cache_enabled=True,
        )
        with store.open(first.ref) as stream:
            expected_bytes = stream.read()
        store._path_for_id(first.ref.artifact_id).write_bytes(b"corrupt")
        repository.create_run("run-miss", "subtitle")
        assert coordinator.reuse_cache("run-miss", plan) is None
        rerun = next(stage.process([source], None))
        assert rerun.ref.artifact_id != first.ref.artifact_id
        with store.open(rerun.ref) as stream:
            rerun_bytes = stream.read()
        assert rerun.ref.content_hash == first.ref.content_hash
        assert rerun_bytes == expected_bytes
        repository.create_run("run-rerun", "subtitle")
        execution = coordinator.begin_stage("run-rerun", plan)
        coordinator.commit_published_outputs(
            execution.stage_execution_id,
            artifacts=(rerun.artifact,),
            outputs=(rerun.ref,),
            cache_enabled=True,
        )
        assert SQLiteStageCache(repository, store).get(plan.stage_signature) == (rerun.ref,)


def test_stage_crash_before_publish_has_no_success_or_cache(tmp_path: Path):
    store, source = _publish_source(tmp_path, SRT)
    stage = SubtitleImportStage(store, SubtitleImportConfig(format="srt"))
    plan = StagePlan(
        0,
        stage.spec.stage_class,
        stage.spec.stage_version,
        "1",
        stage.signature(source),
        (source.ref.content_hash,),
    )
    state_path = tmp_path / "state.sqlite"
    with SQLiteStateRepository(state_path) as repository:
        repository.create_run("run-crash", "subtitle")
        StageCommitCoordinator(repository, store).begin_stage("run-crash", plan)
    with SQLiteStateRepository(state_path) as repository:
        coordinator = StageCommitCoordinator(repository, store)
        assert coordinator.prepare_resume("run-crash", "subtitle", [plan]) == {0: ("RUN", None)}
        assert SQLiteStageCache(repository, store).get(plan.stage_signature) is None


def test_publish_before_m1_success_is_recoverable_and_reuses_new_artifact(tmp_path: Path):
    store, source, published = _run(tmp_path, SRT, config=SubtitleImportConfig(format="srt"))
    stage = SubtitleImportStage(store, SubtitleImportConfig(format="srt"))
    plan = StagePlan(
        0,
        stage.spec.stage_class,
        stage.spec.stage_version,
        "1",
        stage.signature(source),
        (source.ref.content_hash,),
    )
    state_path = tmp_path / "state.sqlite"
    with SQLiteStateRepository(state_path) as repository:
        repository.create_run("run-published", "subtitle")
        coordinator = StageCommitCoordinator(repository, store)
        coordinator.begin_stage("run-published", plan)
        assert store.exists(published.ref)
        assert coordinator.prepare_resume("run-published", "subtitle", [plan]) == {0: ("RUN", None)}
        rerun = next(stage.process([source], None))
        assert rerun.ref.artifact_id != published.ref.artifact_id
        execution = coordinator.begin_stage("run-published", plan)
        coordinator.commit_published_outputs(
            execution.stage_execution_id,
            artifacts=(rerun.artifact,),
            outputs=(rerun.ref,),
            cache_enabled=True,
        )
        assert SQLiteStageCache(repository, store).get(plan.stage_signature) == (rerun.ref,)


@pytest.mark.parametrize(
    ("code", "mutator"),
    [
        ("DF265", lambda record: replace(record, asset_id="wrong-asset")),
        ("DF266", lambda record: replace(record, id="wrong-id")),
        ("DF268", lambda record: replace(record, lineage={"stage": "spoofed"})),
    ],
)
def test_pre_publish_record_validation_is_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, mutator
):
    original_record = subtitle_stage._record
    monkeypatch.setattr(subtitle_stage, "_record", lambda *args: mutator(original_record(*args)))
    with pytest.raises(SubtitleFailure) as error:
        _run(tmp_path, SRT, config=SubtitleImportConfig(format="srt"))
    assert error.value.code == code


@pytest.mark.parametrize(("phase", "code"), [("parse", "DF260"), ("validation", "DF269")])
def test_failed_import_discards_only_its_unpublished_output(tmp_path: Path, monkeypatch, phase, code):
    payload = SRT + b"\n2\n00:00:03,000 --> 00:00:60,000\nBad clock\n" if phase == "parse" else SRT
    store, source = _publish_source(tmp_path, payload)
    if phase == "validation":
        def fail_validation(*args):
            raise OSError("validation interrupted after output was written")

        monkeypatch.setattr(subtitle_stage, "_validate_published_records", fail_validation)

    other = store.put_temp()
    try:
        other.write(b"unrelated")
        before = set(store.list_temp_files())
        with pytest.raises(SubtitleFailure) as error:
            list(SubtitleImportStage(store).process([source], None))
        assert error.value.code == code
        assert set(store.list_temp_files()) == before
        assert store.exists(source.ref)
        other.write(b" writer")
        other.close()
        with other.open_for_read() as stream:
            assert stream.read() == b"unrelated writer"
    finally:
        other.discard()


def test_discard_error_preserves_the_subtitle_diagnostic(tmp_path: Path, monkeypatch):
    store, source = _publish_source(tmp_path, SRT.replace(b"01,000", b"60,000"))
    output = store.put_temp()
    discard = output.discard

    def interrupted_discard():
        discard()
        raise OSError("cleanup interrupted")

    monkeypatch.setattr(output, "discard", interrupted_discard)
    monkeypatch.setattr(store, "put_temp", lambda: output)
    with pytest.raises(SubtitleFailure) as error:
        list(SubtitleImportStage(store).process([source], None))
    assert error.value.code == "DF260"
    assert not store.list_temp_files()


def test_pre_publish_record_validation_reports_count_mismatch(tmp_path: Path):
    store, source = _publish_source(tmp_path, SRT)
    output_temp = store.put_temp()
    output_temp.close()
    with pytest.raises(SubtitleFailure) as error:
        subtitle_stage._validate_published_records(
            source,
            output_temp,
            1,
            "subtitle-parser:srt:v1",
            subtitle_stage.subtitle_policy_id("subtitle-parser:srt:v1"),
        )
    assert error.value.code == "DF267"
    output_temp.path.unlink(missing_ok=True)


def test_large_out_of_order_input_is_bounded_and_temp_sqlite_has_no_payload(tmp_path: Path):
    source_text = "".join(
        f"{index}\n00:{index // 600:02d}:{index % 60:02d},000 --> 00:{index // 600:02d}:{index % 60:02d},001\ncue {index}\n\n"
        for index in reversed(range(10_000))
    ).encode()
    store, _source, result = _run(
        tmp_path,
        source_text,
        config=SubtitleImportConfig(format="srt"),
        locator="/missing/large.srt",
    )
    assert result.record_count == 10_000
    with store.open(result.ref) as output:
        assert sum(1 for _ in iter_record_ndjson(output)) == 10_000
    paths = [Path("src/dataforge_workbench/subtitles/parser.py"), Path("src/dataforge_workbench/subtitles/stage.py")]
    offenders: list[str] = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and (node.func.attr == "read_bytes" or (node.func.attr == "read" and not node.args))
            ):
                offenders.append(f"{path}:{node.lineno}")
    assert not offenders
    stage_text = Path("src/dataforge_workbench/subtitles/stage.py").read_text(encoding="utf-8")
    assert "CREATE TABLE cue_index" in stage_text
    assert not any(token in stage_text.split("CREATE TABLE cue_index", 1)[1].split(")", 1)[0].lower() for token in ("text", "payload", "content", "speaker"))


def test_subtitle_scope_has_no_migration_or_network_changes():
    assert sorted(path.name for path in Path("src/dataforge_workbench/state/migrations").glob("*.sql")) == [
        "0001_initial.sql",
        "0002_source_materializations.sql",
        "0003_external_teacher.sql",
        "0004_review_repair.sql",
        "0005_multiworker.sql",
        "0006_dataset_display_names.sql",
        "0007_m8_task_counts.sql",
    ]
    assert "network=False" in Path("src/dataforge_workbench/subtitles/stage.py").read_text(encoding="utf-8")
    assert all(
        "requests" not in path.read_text(encoding="utf-8")
        for path in Path("src/dataforge_workbench/subtitles").glob("*.py")
    )


def test_subtitle_diagnostic_catalog_is_error_and_not_auto_fixable():
    from dataforge_workbench.diagnostics.catalog import CATALOG
    from dataforge_workbench.domain.diagnostic import DiagnosticSeverity

    for number in range(250, 270):
        spec = CATALOG[f"DF{number}"]
        assert spec.severity == DiagnosticSeverity.ERROR
        assert spec.auto_fixable is False


@pytest.mark.parametrize(
    ("suffix", "kind", "identifiers", "speakers"),
    [
        ("srt", "srt", ["1", "2"], [None, None]),
        ("vtt", "webvtt", ["vi-1", "vi-2"], ["Hạnh", "Đạt"]),
        ("ass", "ass", [None, None], ["Hạnh", "Đạt"]),
    ],
)
@pytest.mark.parametrize("windows", [False, True], ids=["utf8-lf", "bom-crlf"])
def test_vietnamese_multiline_import(tmp_path: Path, suffix, kind, identifiers, speakers, windows):
    fixture = Path(__file__).with_name("fixtures") / f"vi-multiline.{suffix}"
    # The first line is decomposed Vietnamese. Canonical records must be NFC.
    text = fixture.read_text(encoding="utf-8")
    assert "Tiếng Việt" not in text
    if windows:
        text = "\ufeff" + text.replace("\n\n\n", "\n \t\n\n").replace("\n", "\r\n").rstrip("\r\n")
    store, _, result = _run(tmp_path, text.encode("utf-8"), locator=f"/missing/{fixture.name}")
    records = _records(store, result)
    assert result.record_count == len(records) == 2
    assert [record.content for record in records] == [
        "Tiếng Việt: Đà Nẵng\nHà Nội, Huế & Cần Thơ.",
        "“Xin chào!” 👋\nHẹn gặp lại.",
    ]
    assert [(r.metadata["start_ms"], r.metadata["end_ms"]) for r in records] == [(1230, 3450), (5670, 7890)]
    assert [r.metadata.get("speaker_id") for r in records] == speakers
    cues = [r.extensions["subtitle"] for r in records]
    assert [cue["format"] for cue in cues] == [kind, kind]
    assert [cue["source_cue_ordinal"] for cue in cues] == [0, 1]
    assert [cue.get("cue_identifier") for cue in cues] == identifiers


@pytest.mark.parametrize("suffix", ["srt", "vtt", "ass"])
@pytest.mark.parametrize(
    ("end_seconds", "code"),
    [("60", "DF260"), ("xx", "DF260"), ("04", "DF261"), ("07", "DF263")],
    ids=["invalid-seconds", "malformed-clock", "end-before-start", "empty-text"],
)
def test_invalid_second_cue_publishes_no_partial_records(tmp_path: Path, suffix, end_seconds, code):
    fixture = Path(__file__).with_name("fixtures") / f"vi-invalid-time.{suffix}"
    text = fixture.read_text(encoding="utf-8").replace(":60", f":{end_seconds}")
    if code == "DF263":
        text = text.replace("Câu sau.", " \t")
    store, source = _publish_source(tmp_path, text.encode("utf-8"), locator=f"/missing/{fixture.name}")
    before = set(store.objects_dir.iterdir())
    with pytest.raises(SubtitleFailure) as error:
        list(SubtitleImportStage(store).process([source], None))
    assert error.value.code == code
    assert set(store.objects_dir.iterdir()) == before
