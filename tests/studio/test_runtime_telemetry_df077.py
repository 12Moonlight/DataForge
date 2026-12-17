import json
from dataclasses import asdict

import pytest

from dataforge_workbench.studio.eval_provenance import compute_eval_provenance
from dataforge_workbench.studio.models import stable_digest
from dataforge_workbench.studio.runtime_telemetry import (
    EffectiveRuntime,
    MemoryTelemetry,
    RequestedRuntime,
    build_runtime_attestation,
    normalize_memory_telemetry,
)


def test_attestation_keeps_request_and_actual_separate():
    requested = RequestedRuntime("demo", "a" * 64, "cuda", "q8_0", 30, 4096, "custom", "adapter")
    effective = EffectiveRuntime("demo-1", "a" * 64, " CPU ", "F16", 0, 2048, "gguf", "b" * 64, "No GPU")
    memory = normalize_memory_telemetry(source="psutil", peak_rss_mb=200)
    report = build_runtime_attestation(requested, effective, memory)
    assert report["requested_runtime"] == asdict(requested)
    assert report["effective_runtime"] == asdict(effective)
    assert effective.backend_actual == "cpu" and effective.kv_cache_dtype_actual == "f16"
    assert report["memory_telemetry"] == asdict(memory)
    assert report["backend_fallback_detected"] is True
    assert report["kv_cache_fallback_detected"] is True
    assert "No GPU" in report["warnings"]
    assert json.loads(json.dumps(report, allow_nan=False)) == report


@pytest.mark.parametrize("invalid", [None, "unsupported", "", 123, [], "unknown"])
def test_unknown_is_not_a_confirmed_fallback(invalid):
    effective = EffectiveRuntime("demo", backend_actual=invalid, kv_cache_dtype_actual=invalid)
    assert effective.backend_actual == effective.kv_cache_dtype_actual == "unknown"
    report = build_runtime_attestation(
        RequestedRuntime("demo", backend_requested="cuda", kv_cache_dtype_requested="f16"),
        effective, MemoryTelemetry(source="unsupported", status="invalid"),
    )
    assert report["backend_fallback_detected"] is report["kv_cache_fallback_detected"] is False
    assert report["memory_telemetry"]["source"] == "unknown"
    assert report["memory_telemetry"]["status"] == "unavailable"
    assert report["warnings"]


@pytest.mark.parametrize("backend,kv", [("auto", "auto"), ("vulkan", "q4_0")])
def test_measured_full_device_and_no_fallback(backend, kv):
    memory = normalize_memory_telemetry(
        total_vram_mb=4096, free_vram_mb=0, peak_vram_mb=128, source="nvidia_ml",
    )
    assert memory.status == "measured" and memory.free_vram_mb == 0 and memory.peak_vram_mb == 128
    report = build_runtime_attestation(
        RequestedRuntime("demo", backend_requested=backend, kv_cache_dtype_requested=kv),
        EffectiveRuntime("demo", backend_actual="vulkan", kv_cache_dtype_actual="q4_0"), memory,
    )
    assert not report["backend_fallback_detected"] and not report["kv_cache_fallback_detected"]
    assert report["warnings"] == []


@pytest.mark.parametrize("query", [
    {"total_vram_mb": 0, "free_vram_mb": 0, "peak_vram_mb": 125},
    {"peak_vram_mb": 0, "free_vram_mb": 0, "total_vram_mb": 4096},
    {"peak_vram_mb": 0, "free_vram_mb": 0},
    {"free_vram_mb": 0},
    {"total_vram_mb": 128, "free_vram_mb": 256},
    {},
])
def test_unified_memory_keeps_rss_when_vram_unavailable(query):
    memory = normalize_memory_telemetry(source="metal_rusage", peak_rss_mb=123.5, **query)
    assert memory == MemoryTelemetry(peak_rss_mb=123.5, source="metal_rusage")
    assert memory.free_vram_mb is memory.peak_vram_mb is None
    assert memory.status == "unavailable"


@pytest.mark.parametrize("field", ["free_vram_mb", "peak_vram_mb", "total_vram_mb"])
@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), float("-inf"), False])
def test_bad_query_drops_both_vram_fields(field, bad):
    query = {"total_vram_mb": 512, "peak_vram_mb": 16, "free_vram_mb": 256}
    query[field] = bad
    memory = normalize_memory_telemetry(source="cuda_mem_get_info", **query)
    assert memory.free_vram_mb is memory.peak_vram_mb is None
    assert memory.status == "unavailable"


def test_failed_query_discards_stale_readings():
    memory = normalize_memory_telemetry(
        query_failed=True, peak_rss_mb=10, peak_vram_mb=20, free_vram_mb=30, source="cuda_mem_get_info",
    )
    assert memory.status == "query_failed" and memory.peak_rss_mb == 10
    assert memory.peak_vram_mb is memory.free_vram_mb is None
    assert normalize_memory_telemetry(peak_rss_mb=float("nan")).peak_rss_mb is None


def test_provenance_is_opt_in_and_digests_are_unchanged():
    rows = [{"sample_id": "x", "prompt": "p", "output": "o", "output_status": "completed"}]
    expected = {
        "input_digest": stable_digest("eval_inputs", [("x", "p", "", False)]),
        "output_digest": stable_digest("eval_outputs", [("x", "o", "completed")]),
        "rubric_digest": stable_digest("rubric_content", {"pass_threshold": 70.0, "rules": []}),
        "normalization_profiles": [],
    }
    assert compute_eval_provenance({}, rows) == compute_eval_provenance({}, rows, None, None) == expected
    report = build_runtime_attestation(RequestedRuntime("a"), EffectiveRuntime("b"), MemoryTelemetry())
    for value in ({}, report):
        assert compute_eval_provenance({}, rows, runtime_attestation=value) == {
            **expected, "runtime_attestation": value,
        }


def test_eval_runtime_evidence_round_trips_without_changing_plain_results(tmp_path):
    from dataforge_workbench.studio.service import StudioService

    service = StudioService(tmp_path)
    args = {
        "rubric": {"rules": [{"rule_id": "word", "kind": "contains", "target": "hello"}]},
        "samples": [{"output": "hello"}],
    }
    plain = service.eval_run_rubric(**args, runtime_attestation=None)
    assert "runtime_attestation" not in plain
    assert "runtime_attestation" not in plain["provenance"]
    requested = RequestedRuntime("demo", backend_requested="cuda")
    effective = EffectiveRuntime("demo", backend_actual="cpu")
    result = service.eval_run_rubric(**args, requested_runtime=asdict(requested), effective_runtime=effective)
    report = build_runtime_attestation(requested, effective, MemoryTelemetry())
    assert result["runtime_attestation"] == report
    assert result["provenance"] == {**plain["provenance"], "runtime_attestation": report}
    assert result["eval_id"] != plain["eval_id"]
    saved = {item["eval_id"]: item for item in service.eval_results_list()["results"]}
    assert saved[result["eval_id"]] == result
    assert saved[plain["eval_id"]] == plain
