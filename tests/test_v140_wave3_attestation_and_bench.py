import json
from dataclasses import asdict
from io import BytesIO

import pytest

from dataforge_workbench.benchmark import (
    BenchmarkSpec,
    export_benchmark_bundle,
    run_benchmark,
)
from dataforge_workbench.benchmark.runner import (
    _parse_json_response,
    _parse_sse_response,
)
from dataforge_workbench.security.trust_root import build_trust_manifest, verify_bundle
from dataforge_workbench.studio.runtime_telemetry import RequestedRuntime


@pytest.mark.parametrize("stream", [False, True])
def test_runtime_observations_survive_endpoint_and_export(tmp_path, stream):
    sha = "a" * 64
    request = RequestedRuntime("demo", sha, "cuda", "q8_0", 32, 4096, "custom", "adapter")
    spec = BenchmarkSpec("demo", ["hi"], warm_runs=2, requested_runtime=request)
    data = {
        "model": "served",
        "model_sha256": sha,
        "runtime_version": "v3",
        "backend_actual": "cpu",
        "kv_cache_dtype_actual": "f16",
        "gpu_layers_actual": 0,
        "context_actual": 2048,
        "chat_template_source": "gguf",
        "adapter_digest": "b" * 64,
        "fallback_reason": "No GPU",
        "machine_profile": "test host",
        "disk_bytes": 1200,
        "peak_rss_mb": 40,
        "peak_vram_mb": 20,
        "query_failed": True,
        "ttft_ms": 5,
        "timings": {"prompt_per_second": 40, "predicted_per_second": 12},
        "usage": {"prompt_tokens": 7, "completion_tokens": 3},
    }
    reply = {"choices": [{"message": {"content": "ok"}}]}
    if stream:
        first = b"data: " + json.dumps(data).encode() + b"\n"
        rest = BytesIO(b"data: " + json.dumps(reply).encode() + b"\n\ndata: [DONE]\n")
        cold = _parse_sse_response(rest, first, 0)
    else:
        cold = _parse_json_response(json.dumps({**data, **reply}).encode())
    responses = iter(
        [
            cold,
            {**cold, "query_failed": False, "ttft_ms": 2},
            {
                **cold,
                "ok": False,
                "ttft_ms": 999,
                "machine_profile": "RTX 2060 SUPER 8GB",
            },
        ]
    )
    path = tmp_path / "bundle.json"
    export_benchmark_bundle(run_benchmark(spec, lambda _: next(responses)), path)
    bundle = json.loads(path.read_text(encoding="utf-8"))
    first, warm, failed = bundle["all_runs"]
    assert [r["phase"] for r in bundle["all_runs"]] == ["cold", "warm", "warm"]
    assert failed["error"] == "transport_error" and bundle["failed_count"] == 1
    assert bundle["cold_summary"]["median_ttft_ms"] == 5
    assert bundle["warm_summary"]["median_ttft_ms"] == 2
    assert (first["prompt_tokens"], first["completion_tokens"]) == (7, 3)
    assert first["runtime_version"] == "v3"
    attestation = first["runtime_attestation"]
    assert attestation["requested_runtime"] == asdict(request)
    assert attestation["effective_runtime"] == {
        "served_model_id": "served",
        "gguf_sha256": sha,
        "backend_actual": "cpu",
        "kv_cache_dtype_actual": "f16",
        "gpu_layers_actual": 0,
        "context_actual": 2048,
        "chat_template_source": "gguf",
        "adapter_digest": "b" * 64,
        "fallback_reason": "No GPU",
    }
    assert (first["kv_cache_requested"], first["kv_cache_effective"]) == ("q8_0", "f16")
    assert first["memory_status"] == "query_failed" and first["peak_vram_mb"] is None
    assert warm["peak_vram_mb"] == 20
    rows = bundle["hardware_matrix"]
    assert [r["run_index"] for r in rows if r["status"] == "measured"] == [0, 1]
    assert (rows[0]["kv_cache_requested"], rows[0]["kv_cache_effective"]) == ("q8_0", "f16")
    assert rows[0]["columns"] == {
        "disk_bytes": 1200,
        "peak_memory": {"peak_rss_mb": 40, "peak_vram_mb": None},
        "prefill_ttft": {"ttft_ms": 5, "prefill_tok_per_s": 40},
        "decode_tok_s": 12,
    }
    rtx = next(r for r in rows if r["machine_profile"] == "RTX 2060 SUPER 8GB")
    assert rtx["status"] == "not_measured" and all(v is None for v in rtx["columns"].values())


@pytest.mark.parametrize("backend", ["cuda", "metal", "vulkan"])
def test_failed_gpu_query_never_infers_requested_settings(backend):
    runtime = RequestedRuntime("demo", backend_requested=backend, kv_cache_dtype_requested="f16")
    spec = BenchmarkSpec("demo", ["hi"], requested_runtime=runtime)
    bundle = run_benchmark(spec, lambda _: {"query_failed": True, "peak_vram_mb": 42})
    run = bundle["all_runs"][0]
    actual = run["runtime_attestation"]["effective_runtime"]
    assert actual["backend_actual"] == run["kv_cache_effective"] == "unknown"
    assert actual["gpu_layers_actual"] is run["peak_vram_mb"] is None
    assert all(r["status"] == "not_measured" for r in bundle["hardware_matrix"])


def test_offline_identity_binds_full_path_role_hash_and_root(tmp_path):
    roles = {"a/data.bin": "dataset", "b/data.bin": "evidence"}
    for name in roles:
        path = tmp_path / name
        path.parent.mkdir()
        path.write_bytes(b"same")
    manifest = build_trust_manifest(tmp_path, roles)

    def verify(files):
        return verify_bundle(
            tmp_path,
            {**manifest, "files": files},
            expected_roles=roles,
            require_signature=False,
        )

    a, b = manifest["files"]
    receipt = verify([a, b])
    assert receipt["verified"]
    assert receipt["checked_files"] == [dict(item, trust_root_version="v1") for item in (a, b)]
    for change, code in [
        ({"relative_path": a["relative_path"]}, "duplicate_file"),
        ({"role": a["role"]}, "role_mismatch"),
        ({"sha256": "0" * 64}, "sha256_mismatch"),
        ({"trust_root_version": "v2"}, "unknown_trust_root_version"),
    ]:
        report = verify([a, {**b, **change}])
        assert not report["verified"]
        assert code in {finding["code"] for finding in report["findings"]}
    (tmp_path / b["relative_path"]).rename(tmp_path / "data.bin")
    report = verify([a, b])
    assert not report["verified"]
    assert "missing_file" in {finding["code"] for finding in report["findings"]}
