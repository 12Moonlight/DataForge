from __future__ import annotations

import copy
import json
import re
import socket
import subprocess
import sys
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from dataforge_workbench.artifacts.local import LocalArtifactStore
from dataforge_workbench.artifacts.record_ndjson import RecordNDJSONWriter
from dataforge_workbench.datasets import (
    DeterministicQAStage,
    TrainingCandidateConfig,
    TrainingCandidateStage,
)
from dataforge_workbench.datasets.common import iter_jsonl
from dataforge_workbench.domain.artifact import Artifact, ArtifactRef
from dataforge_workbench.domain.external_job import ExternalJobState
from dataforge_workbench.domain.record import Record
from dataforge_workbench.external import ExternalJobCoordinator
from dataforge_workbench.media.models import RecordArtifact
from dataforge_workbench.pipeline.stage import StageContext
from dataforge_workbench.state import SQLiteExternalJobRepository, SQLiteStateRepository
from dataforge_workbench.teachers import ExternalTeacherStage, TeacherRequestStage, nllb
from dataforge_workbench.teachers.models import (
    AdapterFailure,
    AdapterReady,
    ExternalTeacherInput,
    TeacherRequestConfig,
    TeacherResult,
)
from dataforge_workbench.teachers.nllb import (
    NLLBLocalTeacherAdapter,
    NLLBRuntimeConfig,
    NLLBSemanticConfig,
    _asset_fingerprint,
    _load_runtime,
    _runtime_fingerprint,
    _TransformersRuntime,
)
from dataforge_workbench.teachers.wire import (
    batch_identity,
    iter_request_sections,
    request_id,
    request_signature,
)

_VERSIONS = {
    "torch": "2.14.0",
    "transformers": "5.17.0",
    "sentencepiece": "0.2.1",
    "safetensors": "0.8.0",
}


def _assets(root: Path) -> Path:
    root.mkdir(parents=True)
    files = {
        "config.json": b'{"model_type":"nllb-mock"}',
        "model.safetensors": b"weight-bytes",
        "tokenizer.json": b'{"version":"1.0"}',
        "tokenizer_config.json": b'{"tokenizer_class":"NllbTokenizerFast"}',
        "special_tokens_map.json": b"{}",
        "sentencepiece.bpe.model": b"sentencepiece-bytes",
    }
    for name, data in files.items():
        (root / name).write_bytes(data)
    return root


class _FakeRuntime:
    def __init__(self, translate=None):
        self.calls: list[tuple[str, ...]] = []
        self.translate = translate or (lambda text: f"translated:{text}")

    def translate_batch(self, texts, **_kwargs):
        values = tuple(texts)
        self.calls.append(values)
        return [self.translate(text) for text in values]


def _adapter(root: Path, monkeypatch, *, semantic=None, memory_mb=4096, fake=None):
    monkeypatch.setattr(nllb, "_package_versions", lambda: dict(_VERSIONS))
    if fake is not None:
        monkeypatch.setattr(nllb, "_load_runtime", lambda _config: fake)
    return NLLBLocalTeacherAdapter(
        semantic
        or NLLBSemanticConfig(
            model_id="nllb-200-distilled-600m",
            source_language="jpn_Jpan",
            target_language="vie_Latn",
            max_new_tokens=64,
            max_batch_size=2,
        ),
        NLLBRuntimeConfig(root, stage_memory_mb=memory_mb),
    )


def _source(store: LocalArtifactStore, records: tuple[Record, ...]) -> RecordArtifact:
    temp = store.put_temp()
    writer = RecordNDJSONWriter(temp)
    for record in records:
        writer.write(record)
    temp.close()
    ref = store.publish_atomic(temp, artifact_id="nllb-source-records")
    artifact = Artifact(
        artifact_id=ref.artifact_id,
        content_hash=ref.content_hash,
        size_bytes=store.stat(ref).size_bytes,
        media_type="application/x-ndjson",
        schema_id="dataforge.record.ndjson",
        schema_version="1",
        source_asset_id=records[0].asset_id if records else "nllb-source-asset",
        metadata={"record_count": len(records)},
    )
    return RecordArtifact(artifact.source_asset_id, artifact, ref, len(records))


def _request(store, source, adapter):
    return next(
        TeacherRequestStage(store, adapter.teacher_request_config()).process(
            [source], StageContext()
        )
    )


def _artifact_rows(store: LocalArtifactStore, ref: ArtifactRef) -> list[dict]:
    with store.open(ref) as stream:
        return list(iter_jsonl(stream))


def _nested_set(value, path, new_value):
    target = value
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = new_value


def test_nllb_profile_contract_and_path_independent_fingerprints(tmp_path, monkeypatch):
    first_root = _assets(tmp_path / "one")
    second_root = _assets(tmp_path / "two")
    first = _adapter(first_root, monkeypatch)
    second = _adapter(second_root, monkeypatch)

    assert first.adapter_id == "nllb-local-v1"
    assert first.provider_id == "local"
    assert first.model_id == "nllb-200-distilled-600m"
    assert first.network_required is False
    assert first.synchronous is True
    assert first.idempotency_mode == "guaranteed"
    assert first.prompt_id == "translation"
    assert first.prompt_version == "1"
    assert first.request_config == second.request_config
    assert str(first_root) not in json.dumps(first.request_config)
    assert first.request_config["backend"] == "transformers-pytorch"
    assert first.request_config["generation"] == {
        "do_sample": False,
        "num_beams": 1,
        "num_return_sequences": 1,
        "max_generated_units": 64,
    }
    assert first.request_config["decode"] == {
        "omit_special_symbols": True,
        "cleanup_spaces": False,
    }


def test_asset_fingerprints_separate_model_and_tokenizer_bytes(tmp_path, monkeypatch):
    root = _assets(tmp_path / "assets")
    model_before = _asset_fingerprint(root, tokenizer=False)
    tokenizer_before = _asset_fingerprint(root, tokenizer=True)
    (root / "model.safetensors").write_bytes(b"different-model")
    assert _asset_fingerprint(root, tokenizer=False) != model_before
    assert _asset_fingerprint(root, tokenizer=True) == tokenizer_before
    model_after = _asset_fingerprint(root, tokenizer=False)
    (root / "sentencepiece.bpe.model").write_bytes(b"different-tokenizer")
    assert _asset_fingerprint(root, tokenizer=True) != tokenizer_before
    assert _asset_fingerprint(root, tokenizer=False) == model_after


def test_asset_hashing_is_streamed_and_runtime_fingerprint_has_no_host_identity(
    tmp_path, monkeypatch
):
    root = _assets(tmp_path / "assets")
    (root / "model.safetensors").write_bytes(b"w" * (3 * 1024 * 1024))
    monkeypatch.setattr(Path, "read_bytes", lambda *_args: pytest.fail("unbounded read"))
    first = _asset_fingerprint(root, tokenizer=False)
    versions = dict(_VERSIONS)
    runtime_a = _runtime_fingerprint(versions, device_class="cpu", compute_dtype="float32")
    runtime_b = _runtime_fingerprint(versions, device_class="cpu", compute_dtype="float32")
    versions["torch"] = "different-version"
    runtime_changed = _runtime_fingerprint(
        versions, device_class="cpu", compute_dtype="float32"
    )
    assert first.startswith("sha256:")
    assert runtime_a == runtime_b
    assert runtime_changed != runtime_a


def test_ram_reservation_does_not_change_m6_request_identity(tmp_path, monkeypatch):
    root = _assets(tmp_path / "assets")
    first = _adapter(root, monkeypatch, memory_mb=4096)
    second = _adapter(root, monkeypatch, memory_mb=8192)
    first_config = first.teacher_request_config()
    second_config = second.teacher_request_config()
    payload = {"source_record_id": "r1", "content": "text", "metadata": {}, "extensions": {}}
    first_signature = request_signature(first_config, payload)
    second_signature = request_signature(second_config, payload)
    rid = request_id("r1", first_signature)

    assert first.runtime_config.stage_memory_mb != second.runtime_config.stage_memory_mb
    assert first.request_config == second.request_config
    assert first_signature == second_signature
    assert request_id("r1", second_signature) == rid
    assert batch_identity(
        input_record_artifact_hash="sha256:source", config=first_config, ordered_request_ids=iter([rid])
    ) == batch_identity(
        input_record_artifact_hash="sha256:source", config=second_config, ordered_request_ids=iter([rid])
    )
    assert "stage_memory_mb" not in json.dumps(first_config.request_config)
    assert str(root) not in json.dumps(first_config.request_config)


def test_revision_2_1_request_config_constructs_and_passes_full_recursive_key_audit(
    tmp_path, monkeypatch
):
    adapter = _adapter(_assets(tmp_path / "assets"), monkeypatch)
    config = adapter.teacher_request_config()
    request_config = dict(config.request_config)
    pattern = re.compile(
        r"(?:password|secret|token|api[_-]?key|authorization|cookie|credential)",
        re.IGNORECASE,
    )

    def walk(value, path=()):
        if isinstance(value, Mapping):
            for key, child in value.items():
                yield (*path, str(key))
                yield from walk(child, (*path, str(key)))
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                yield from walk(child, (*path, str(index)))

    keys = tuple(walk(request_config))
    assert tuple(path for path in keys if pattern.search(path[-1])) == ()
    TeacherRequestConfig._reject_secret_keys(request_config)
    assert request_config["text_processor_fingerprint"].startswith("sha256:")
    assert request_config["generation"]["max_generated_units"] == 64
    assert request_config["decode"] == {
        "omit_special_symbols": True,
        "cleanup_spaces": False,
    }


@pytest.mark.parametrize(
    "blocked_key",
    [
        "tokenizer_fingerprint",
        "max_new_tokens",
        "skip_special_tokens",
        "clean_up_tokenization_spaces",
    ],
)
def test_original_revision_2_colliding_keys_remain_blocked_by_m6_guardrail(
    blocked_key,
):
    with pytest.raises(ValueError, match="secret fields"):
        TeacherRequestConfig(
            provider_id="local",
            model_id="nllb-test",
            prompt_id="translation",
            prompt_version="1",
            request_config={blocked_key: "value"},
        )


@pytest.mark.parametrize(
    "path",
    [
        ("profile_id",),
        ("adapter_version",),
        ("source_language",),
        ("target_language",),
        ("model_fingerprint",),
        ("text_processor_fingerprint",),
        ("runtime_fingerprint",),
        ("backend",),
        ("device_class",),
        ("compute_dtype",),
        ("quantization",),
        ("generation", "do_sample"),
        ("generation", "num_beams"),
        ("generation", "num_return_sequences"),
        ("generation", "max_generated_units"),
        ("decode", "omit_special_symbols"),
        ("decode", "cleanup_spaces"),
        ("input_policy",),
        ("normalization",),
        ("batching", "policy"),
        ("batching", "max_batch_size"),
    ],
)
def test_every_request_config_semantic_changes_request_cache_identity(
    tmp_path, monkeypatch, path
):
    adapter = _adapter(_assets(tmp_path / "assets"), monkeypatch)
    config = adapter.teacher_request_config()
    changed = copy.deepcopy(dict(config.request_config))
    current = changed
    for key in path[:-1]:
        current = current[key]
    key = path[-1]
    value = current[key]
    current[key] = (not value) if isinstance(value, bool) else (value + 1 if isinstance(value, int) else value + "-changed")
    changed_config = replace(config, request_config=changed)
    payload = {"content": "same semantic input"}

    assert request_signature(config, payload) != request_signature(changed_config, payload)


def test_model_id_and_prompt_identity_invalidate_request_cache(tmp_path, monkeypatch):
    adapter = _adapter(_assets(tmp_path / "assets"), monkeypatch)
    config = adapter.teacher_request_config()
    payload = {"content": "same semantic input"}
    for changed in (
        replace(config, model_id="another-logical-model"),
        replace(config, prompt_id="another-prompt"),
        replace(config, prompt_version="2"),
    ):
        assert request_signature(config, payload) != request_signature(changed, payload)


def test_missing_optional_runtime_and_assets_are_safe_unavailable(tmp_path, monkeypatch):
    adapter = _adapter(tmp_path / "missing", monkeypatch)
    monkeypatch.setattr(nllb, "_package_versions", lambda: (_ for _ in ()).throw(nllb._ProfileUnavailable()))
    result = adapter.availability()

    assert result.available is False
    assert result.reason == "local NLLB runtime unavailable"
    assert str(tmp_path) not in (result.reason or "")


def test_nllb_modules_import_without_importing_optional_runtime():
    script = r'''
import builtins
original = builtins.__import__
blocked = {"torch", "transformers", "sentencepiece", "safetensors"}
def guarded(name, *args, **kwargs):
    if name.split(".", 1)[0] in blocked:
        raise AssertionError("optional runtime imported eagerly")
    return original(name, *args, **kwargs)
builtins.__import__ = guarded
import dataforge_workbench
import dataforge_workbench.domain
import dataforge_workbench.teachers
import dataforge_workbench.teachers.nllb
import dataforge_workbench.datasets
import dataforge_workbench.reviews
'''
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_transformers_loader_is_explicitly_local_cpu_and_float32(monkeypatch, tmp_path):
    calls = []

    class Model:
        config = SimpleNamespace(max_position_embeddings=1024)

        def to(self, device):
            calls.append(("to", device))
            return self

        def eval(self):
            calls.append(("eval",))
            return self

    class AutoTokenizer:
        @staticmethod
        def from_pretrained(path, **kwargs):
            calls.append(("tokenizer", path, kwargs))
            return object()

    class AutoModel:
        @staticmethod
        def from_pretrained(path, **kwargs):
            calls.append(("model", path, kwargs))
            return Model()

    fake_torch = SimpleNamespace(float32="float32")
    fake_transformers = SimpleNamespace(
        AutoTokenizer=AutoTokenizer,
        AutoModelForSeq2SeqLM=AutoModel,
    )
    original_import_module = nllb.importlib.import_module
    monkeypatch.setattr(
        nllb.importlib,
        "import_module",
        lambda name: fake_torch if name == "torch" else original_import_module(name),
    )
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)
    config = NLLBRuntimeConfig(tmp_path.resolve(), stage_memory_mb=4096)

    loaded = _load_runtime(config)

    assert isinstance(loaded, _TransformersRuntime)
    assert calls[0][0] == "tokenizer" and calls[0][2]["local_files_only"] is True
    assert calls[1][0] == "model" and calls[1][2]["local_files_only"] is True
    assert calls[1][2]["torch_dtype"] == "float32"
    assert calls[-2:] == [("to", "cpu"), ("eval",)]


def test_transformers_generation_is_explicit_and_does_not_truncate():
    class Values(list):
        def tolist(self):
            return list(self)

    class Mask:
        def sum(self, dim):
            assert dim == 1
            return Values([2, 3])

    class Tokenizer:
        model_max_length = 8

        def __call__(self, texts, **kwargs):
            self.call = (texts, kwargs)
            return {"input_ids": [[1, 2, 0], [1, 2, 3]], "attention_mask": Mask()}

        unk_token_id = 3

        def convert_tokens_to_ids(self, language):
            self.language = language
            return 17

        def batch_decode(self, values, **kwargs):
            self.decode = kwargs
            return [" output ", "second"]

    class Model:
        config = SimpleNamespace(max_position_embeddings=8)

        def generate(self, **kwargs):
            self.generation = kwargs
            return [[1], [2]]

    tokenizer = Tokenizer()
    model = Model()
    runtime = _TransformersRuntime(SimpleNamespace(inference_mode=nullcontext), tokenizer, model)

    output = runtime.translate_batch(
        ["one", "two"],
        source_language="jpn_Jpan",
        target_language="vie_Latn",
        max_generated_units=23,
        omit_special_symbols=True,
        cleanup_spaces=False,
    )

    assert output == [" output ", "second"]
    assert tokenizer.call[1]["truncation"] is False
    assert tokenizer.language == "vie_Latn"
    assert not hasattr(tokenizer, "get_lang_id")
    assert model.generation["forced_bos_token_id"] == 17
    assert model.generation["do_sample"] is False
    assert model.generation["num_beams"] == 1
    assert model.generation["num_return_sequences"] == 1
    assert model.generation["max_new_tokens"] == 23
    assert tokenizer.decode == {
        "skip_special_tokens": True,
        "clean_up_tokenization_spaces": False,
    }


@pytest.mark.parametrize(
    "resolved_id",
    [
        pytest.param(None, id="none"),
        pytest.param(True, id="bool"),
        pytest.param(-1, id="negative"),
        pytest.param("17", id="non-int"),
        pytest.param(3, id="unknown-token"),
    ],
)
def test_target_language_id_invalid_values_fail_closed(resolved_id):
    class Tokenizer:
        model_max_length = 8
        unk_token_id = 3

        def __call__(self, _texts, **_kwargs):
            return {"input_ids": SimpleNamespace(shape=(1, 1))}

        def convert_tokens_to_ids(self, language):
            assert language == "vie_Latn"
            return resolved_id

    class Model:
        config = SimpleNamespace(max_position_embeddings=8)
        called = False

        def generate(self, **_kwargs):
            self.called = True
            return [[1]]

    model = Model()
    runtime = _TransformersRuntime(SimpleNamespace(inference_mode=nullcontext), Tokenizer(), model)
    with pytest.raises(nllb._InvalidRequest):
        runtime.translate_batch(
            ["one"],
            source_language="jpn_Jpan",
            target_language="vie_Latn",
            max_generated_units=8,
            omit_special_symbols=True,
            cleanup_spaces=False,
        )
    assert model.called is False


def test_transformers_runtime_fails_closed_on_over_limit_input():
    class Values(list):
        def tolist(self):
            return list(self)

    class Mask:
        def sum(self, dim):
            assert dim == 1
            return Values([9])

    class Tokenizer:
        model_max_length = 8

        def __call__(self, *_args, **_kwargs):
            return {"input_ids": [[1] * 9], "attention_mask": Mask()}

    class Model:
        config = SimpleNamespace(max_position_embeddings=8)
        called = False

        def generate(self, **_kwargs):
            self.called = True

    model = Model()
    runtime = _TransformersRuntime(SimpleNamespace(inference_mode=nullcontext), Tokenizer(), model)
    with pytest.raises(nllb._InvalidRequest):
        runtime.translate_batch(
            ["long"],
            source_language="jpn_Jpan",
            target_language="vie_Latn",
            max_generated_units=10,
            omit_special_symbols=True,
            cleanup_spaces=False,
        )
    assert model.called is False


def test_bounded_batches_preserve_request_ids_and_replay_exactly(tmp_path, monkeypatch):
    root = _assets(tmp_path / "assets")
    fake = _FakeRuntime()
    adapter = _adapter(root, monkeypatch, fake=fake)
    adapter.store = LocalArtifactStore(tmp_path / "artifacts")
    records = tuple(Record(f"r{i}", "asset", f"text-{i}", (), {}, {}, {}) for i in range(5))
    source = _source(adapter.store, records)
    request = _request(adapter.store, source, adapter)

    first = adapter.submit(
        request,
        batch_identity=request.batch_identity,
        attempt=1,
        idempotency_key="same-key",
    )
    assert isinstance(first, AdapterReady)
    first_rows = list(first.rows)
    assert [row["request_id"] for row in first_rows] == [
        row["request"]["request_id"]
        for section, row in iter_request_sections(adapter.store, request.ref)
        if section == "request"
    ]
    assert [len(batch) for batch in fake.calls] == [2, 2, 1]
    assert [row["output"] for row in first_rows] == [f"translated:text-{i}" for i in range(5)]

    second = adapter.submit(
        request,
        batch_identity=request.batch_identity,
        attempt=1,
        idempotency_key="same-key",
    )
    assert isinstance(second, AdapterReady)
    assert list(second.rows) == first_rows
    assert all(len(batch) <= adapter.semantic.max_batch_size for batch in fake.calls)


def test_inference_failure_is_redacted_and_never_reduces_batch(tmp_path, monkeypatch):
    root = _assets(tmp_path / "assets")

    class FailingRuntime:
        def __init__(self):
            self.calls = []

        def translate_batch(self, texts, **_kwargs):
            self.calls.append(tuple(texts))
            raise MemoryError(f"secret {root} private request text")

    fake = FailingRuntime()
    adapter = _adapter(root, monkeypatch, fake=fake)
    adapter.store = LocalArtifactStore(tmp_path / "artifacts")
    source = _source(
        adapter.store,
        (Record("r1", "asset", "one", (), {}, {}, {}), Record("r2", "asset", "two", (), {}, {}, {})),
    )
    request = _request(adapter.store, source, adapter)

    result = adapter.submit(
        request,
        batch_identity=request.batch_identity,
        attempt=1,
        idempotency_key="key",
    )

    assert isinstance(result, AdapterFailure)
    assert result.diagnostic_code == "DF351"
    assert dict(result.metadata) == {}
    assert fake.calls == [("one", "two")]
    assert str(root) not in repr(result)
    assert "private request text" not in repr(result)


def test_invalid_runtime_output_maps_to_existing_response_failure(tmp_path, monkeypatch):
    root = _assets(tmp_path / "assets")
    adapter = _adapter(root, monkeypatch, fake=_FakeRuntime(lambda _text: 5))
    adapter.store = LocalArtifactStore(tmp_path / "artifacts")
    source = _source(adapter.store, (Record("r1", "asset", "one", (), {}, {}, {}),))
    request = _request(adapter.store, source, adapter)

    result = adapter.submit(
        request,
        batch_identity=request.batch_identity,
        attempt=1,
        idempotency_key="key",
    )

    assert isinstance(result, AdapterFailure)
    assert result.diagnostic_code == "DF353"


def test_offline_m6_m7_teacher_pair_qa_flow_and_schema_stay_unchanged(
    tmp_path, monkeypatch
):
    def blocked_socket(*_args, **_kwargs):
        raise AssertionError("network socket must not be created")

    monkeypatch.setattr(socket, "socket", blocked_socket)
    root = _assets(tmp_path / "assets")
    fake = _FakeRuntime(
        lambda text: "\x00bad" if text == "bad" else ("same" if text == "duplicate" else f"translated:{text}")
    )
    adapter = _adapter(root, monkeypatch, fake=fake)
    store = LocalArtifactStore(tmp_path / "artifacts")
    adapter.store = store
    records = (
        Record("accept", "asset", "hello", (), {}, {}, {}),
        Record("suspicious-a", "asset", "duplicate", (), {}, {}, {}),
        Record("suspicious-b", "asset", "duplicate", (), {}, {}, {}),
        Record("reject", "asset", "bad", (), {}, {}, {}),
    )
    source = _source(store, records)
    request = _request(store, source, adapter)

    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        state.register_artifact(request.artifact)
        repository = SQLiteExternalJobRepository(state)
        coordinator = ExternalJobCoordinator(repository, store, adapter)
        job = coordinator.prepare(request)
        stage = ExternalTeacherStage(
            coordinator, memory_mb=adapter.stage_memory_mb
        )
        response = next(
            stage.process([ExternalTeacherInput(request, job)], StageContext())
        )
        ready = repository.get_job(job.job_id)
        assert ready.status == ExternalJobState.READY
        result = coordinator.import_ready(request, ready)
        assert repository.get_job(job.job_id).status == ExternalJobState.IMPORTED

        teacher_rows = _artifact_rows(store, result.ref)
        assert [row["source_record_id"] for row in teacher_rows] == [
            "accept", "suspicious-a", "suspicious-b", "reject"
        ]
        assert [row["output"] for row in teacher_rows] == [
            "translated:hello", "same", "same", "\x00bad"
        ]
        candidate = next(
            TrainingCandidateStage(
                store, TrainingCandidateConfig(mode="teacher_pair")
            ).process([source, result], StageContext())
        )
        candidate_rows = _artifact_rows(store, candidate.ref)
        assert [row["target"] for row in candidate_rows] == [
            row["output"] for row in teacher_rows
        ]
        assert [row["teacher_request_id"] for row in candidate_rows] == [
            row["request_id"] for row in teacher_rows
        ]
        qa_artifact, accepted_artifact = tuple(
            DeterministicQAStage(store).process([candidate], StageContext())
        )
        qa_rows = _artifact_rows(store, qa_artifact.ref)
        assert [row["status"] for row in qa_rows] == [
            "ACCEPT", "ACCEPT", "SUSPICIOUS", "REJECT"
        ]
        assert accepted_artifact.record_count == 2

        source_only = next(TrainingCandidateStage(store).process([source], StageContext()))
        source_only_rows = _artifact_rows(store, source_only.ref)
        assert all(row["target"] is None for row in source_only_rows)
        assert [response.provider_adapter_id] == ["nllb-local-v1"]
        assert stage.spec.resources.memory_mb == 4096
        assert stage.spec.resources.cpu == 1.0
        assert stage.spec.resources.gpu == 0
        assert stage.spec.resources.network is False
        assert stage.spec.stage_class == "dataforge.teachers.ExternalTeacherStage"
        assert stage.spec.stage_version == "1"
        assert job.stage_id == "dataforge.teachers.ExternalTeacherStage@1"
        assert [row["name"] for row in state.migration_rows()] == [
            "0001_initial",
            "0002_source_materializations",
            "0003_external_teacher",
            "0004_review_repair",
            "0005_multiworker",
            "0006_dataset_display_names",
            "0007_m8_task_counts",
        ]
        assert not any("nllb" in name or "translation" in name for name in state.table_names())
        schema_fields = {field.name for field in fields(TeacherResult)}
        assert schema_fields == {
            "request_id", "source_record_id", "output", "provider_id", "model_id",
            "prompt_id", "prompt_version", "request_artifact_id", "request_artifact_hash",
            "response_artifact_id", "response_artifact_hash", "batch_identity", "attempt", "metadata",
        }
        artifact_meta = " ".join(
            str(tuple(row))
            for row in state._connection.execute(
                "SELECT metadata_json, provenance_json FROM artifacts"
            )
        )
        assert "hello" not in artifact_meta and "translated:" not in artifact_meta
        assert str(root) not in artifact_meta


def test_zero_request_batch_is_ready_without_loading_model(tmp_path, monkeypatch):
    root = _assets(tmp_path / "assets")
    adapter = _adapter(root, monkeypatch)
    adapter.store = LocalArtifactStore(tmp_path / "artifacts")
    source = _source(adapter.store, ())
    request = _request(adapter.store, source, adapter)

    result = adapter.submit(
        request,
        batch_identity=request.batch_identity,
        attempt=1,
        idempotency_key="key",
    )

    assert isinstance(result, AdapterReady)
    assert list(result.rows) == []
    assert adapter._runtime is None
