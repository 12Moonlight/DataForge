import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from dataforge_workbench.benchmark import (
    BenchmarkSpec,
    export_benchmark_bundle,
    run_benchmark,
    to_impact_eval_rows,
)
from dataforge_workbench.cli import main
from dataforge_workbench.impact import ImpactService
from dataforge_workbench.studio.runtime_telemetry import RequestedRuntime


def test_every_trial_and_failure_in_p95():
    prompts = ["first", "second"]
    spec = BenchmarkSpec(
        "model", prompts, warm_runs=1, requested_runtime=RequestedRuntime("model")
    )
    prompts.clear()
    seen = []

    def transport(request):
        seen.append(request["messages"][0]["content"])
        i = len(seen)
        return {
            "latency_ms": [30, 900, 10, 20][i - 1],
            "ok": i != 2,
            "ttft_ms": i,
            "prefill_tok_per_s": i * 10,
            "decode_tok_per_s": i * 2,
            "peak_rss_mb": i + 8,
            "peak_vram_mb": i + 4,
            "memory_source": "nvidia_ml",
        }

    result = run_benchmark(spec, transport)
    assert seen == ["first", "second"] * 2
    assert [r["phase"] for r in result["all_runs"]] == ["cold", "cold", "warm", "warm"]
    assert result["all_runs"][1]["error"]
    assert result["stats"] == {
        "median_latency_ms": 25,
        "p95_latency_ms": 900,
        "median_ttft_ms": 2.5,
        "median_prefill_tok_per_s": 25,
        "median_decode_tok_per_s": 5,
        "peak_rss_mb": 12,
        "peak_vram_mb": 8,
        "completed_count": 3,
        "error_count": 1,
    }


def test_exception_and_unknown_telemetry():
    def failed(request):
        raise TimeoutError

    result = run_benchmark(BenchmarkSpec("model", ["prompt"], cold_runs=2), failed)
    assert result["stats"]["error_count"] == len(result["all_runs"]) == 2
    for row in result["all_runs"]:
        assert row["latency_ms"] >= 0 and row["ttft_ms"] is None
        assert row["memory_status"] == "unavailable" and row["peak_vram_mb"] is None
        assert (
            row["runtime_attestation"]["effective_runtime"]["backend_actual"]
            == "unknown"
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"cold_runs": 0},
        {"warm_runs": -1},
        {"endpoint": "http://192.0.2.1"},
        {"endpoint": "http://user@127.0.0.1"},
        {"model_sha256": "bad"},
    ],
)
def test_invalid_spec(kwargs):
    with pytest.raises(ValueError):
        BenchmarkSpec("model", ["prompt"], **kwargs)


def test_digest_must_be_observed():
    spec = BenchmarkSpec("model", ["prompt"], model_sha256="a" * 64)
    for digest in [None, "b" * 64, "a" * 64]:
        report = run_benchmark(
            spec,
            lambda request, digest=digest: {"latency_ms": 1, "model_sha256": digest},
        )
        assert report["all_runs"][0]["completed"] == (digest == spec.model_sha256)


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
def test_side_by_side_and_impact(tmp_path, suffix):
    spec = BenchmarkSpec(
        "model", ["repeat"], warm_runs=1, baseline_engine_label="lm_studio"
    )

    def transport(request):
        return {"latency_ms": 10}

    baseline = run_benchmark(spec, transport)
    candidate = run_benchmark(
        replace(spec, baseline_engine_label="llama.cpp"), transport
    )
    assert baseline["params"] == candidate["params"]
    assert [r["sample_id"] for r in to_impact_eval_rows(baseline)] == [
        r["sample_id"] for r in to_impact_eval_rows(candidate)
    ]
    out = tmp_path / "bench.json"
    rows = tmp_path / ("impact" + suffix)
    export_benchmark_bundle(baseline, out, impact_out=rows)
    raw = out.read_bytes()
    assert json.loads(raw)["spec"]["baseline_engine_label"] == "lm_studio"
    export_benchmark_bundle(run_benchmark(spec, transport), out)
    assert raw == out.read_bytes()
    model = tmp_path / "model.gguf"
    model.write_bytes(b"GGUFmodel")
    with ImpactService(tmp_path / "workspace") as service:
        artifact = service.import_artifact(model)["artifact"]
        assert service.ingest_eval(artifact["artifact_id"], rows)["sample_count"] == 2


def test_cli_loopback(tmp_path, capsys):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(
                json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"choices":[{"message":{"content":"ok"}}]}')

    prompts = tmp_path / "prompts.json"
    prompts.write_text('["hello"]')
    out, impact = tmp_path / "results.json", tmp_path / "impact.jsonl"
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            assert (
                main(
                    [
                        "bench",
                        str(prompts),
                        "--model",
                        "model",
                        "--warm-runs",
                        "1",
                        "--endpoint",
                        f"http://127.0.0.1:{server.server_port}",
                        "--out",
                        str(out),
                        "--impact-out",
                        str(impact),
                        "--json",
                    ]
                )
                == 0
            )
        finally:
            server.shutdown()
            worker.join()
    assert json.loads(capsys.readouterr().out) == json.loads(out.read_text())
    assert len(requests) == len(impact.read_text().splitlines()) == 2
    assert requests[0] == requests[1]


def test_callable_endpoint_and_nearest_rank():
    latencies = iter(range(1, 21))

    def endpoint(request):
        return {"latency_ms": next(latencies), "ttft_ms": float("nan")}

    report = run_benchmark(
        BenchmarkSpec("model", ["test"], cold_runs=20, endpoint=endpoint)
    )
    assert report["stats"]["p95_latency_ms"] == 19
    assert report["stats"]["median_ttft_ms"] is None
    assert (
        json.loads(json.dumps(report, allow_nan=False))["spec"]["endpoint"]
        == "injected"
    )
