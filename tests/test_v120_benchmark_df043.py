import json
import threading
import time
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


def test_auth_header_and_secret_redaction(monkeypatch, tmp_path):
    seen_headers = []
    secret = "df_local_super_secret_token_xyz"
    env_secret = "df_local_env_secret_token_abc"

    class AuthHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            _ = self.rfile.read(length)
            auth = self.headers.get("Authorization")
            seen_headers.append(auth)
            if auth == f"Bearer {secret}":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"choices":[{"message":{"content":"hello"}}]}')
            else:
                self.send_response(401)
                self.end_headers()

        def log_message(self, format, *args):
            return

    with HTTPServer(("127.0.0.1", 0), AuthHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}"
            # 1) Explicit spec.api_key succeeds and is redacted from bundle & impact exports
            spec = BenchmarkSpec("model", ["hi"], endpoint=endpoint, api_key=secret)
            assert secret not in repr(spec)
            bundle = run_benchmark(spec)
            assert bundle["stats"]["completed_count"] == 1
            assert seen_headers[-1] == f"Bearer {secret}"
            out_json = tmp_path / "auth_bundle.json"
            impact_jsonl = tmp_path / "auth_impact.jsonl"
            export_benchmark_bundle(bundle, out_json, impact_out=impact_jsonl)
            assert secret not in out_json.read_text()
            assert secret not in impact_jsonl.read_text()
            assert "api_key" not in bundle["spec"]

            # 2) DATAFORGE_API_KEY env fallback is sent and redacted even on 401 failure
            monkeypatch.setenv("DATAFORGE_API_KEY", env_secret)
            failed_bundle = run_benchmark(BenchmarkSpec("model", ["hi"], endpoint=endpoint))
            assert seen_headers[-1] == f"Bearer {env_secret}"
            assert failed_bundle["failed_count"] == 1
            assert env_secret not in json.dumps(failed_bundle, allow_nan=False)
        finally:
            server.shutdown()
            worker.join()


def test_sse_streaming_ttft_and_usage_extraction():
    seen_requests = []

    class SseHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen_requests.append(req)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            # Role-only empty delta should not set TTFT before real content arrives.
            self.wfile.write(b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n')
            self.wfile.flush()
            time.sleep(0.03)
            self.wfile.write(b'data: {"model":"df-test","choices":[{"delta":{"content":"Xin "}}]}\n\n')
            self.wfile.flush()
            time.sleep(0.03)
            self.wfile.write(
                b'data: {"choices":[{"delta":{"content":"chao"},"finish_reason":"stop"}],'
                b'"timings":{"prompt_per_second":120.5,"predicted_per_second":42.0},'
                b'"usage":{"prompt_tokens":11,"completion_tokens":7}}\n\n'
            )
            self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

        def log_message(self, format, *args):
            return

    with HTTPServer(("127.0.0.1", 0), SseHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            spec = BenchmarkSpec("model", ["hello"], endpoint=f"http://127.0.0.1:{server.server_port}")
            bundle = run_benchmark(spec)
        finally:
            server.shutdown()
            worker.join()

    assert seen_requests[0]["stream"] is True
    row = bundle["all_runs"][0]
    assert row["completed"] is True
    assert row["error"] is None
    assert row["ttft_ms"] is not None and 20.0 <= row["ttft_ms"] < row["latency_ms"]
    assert row["prompt_tokens"] == 11
    assert row["completion_tokens"] == 7
    assert row["prefill_tok_per_s"] == 120.5
    assert row["decode_tok_per_s"] == 42.0


@pytest.mark.parametrize("bad_content", ["", "   \n\t ", None])
def test_empty_or_whitespace_completion_rejected_in_bundle_and_impact(bad_content):
    spec = BenchmarkSpec("model", ["prompt"])
    bundle = run_benchmark(
        spec,
        lambda _req: {"latency_ms": 5, "content": bad_content},
    )
    row = bundle["all_runs"][0]
    assert row["completed"] is False
    assert row["error"] == "empty_completion"
    assert bundle["failed_count"] == 1
    impact_rows = to_impact_eval_rows(bundle)
    assert impact_rows[0]["passed"] is False
    assert impact_rows[0]["score"] == 0.0


def test_http_sse_empty_completion_rejected():
    class EmptySseHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            _ = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"   "}}]}\n\n')
            self.wfile.write(b"data: [DONE]\n\n")

        def log_message(self, format, *args):
            return

    with HTTPServer(("127.0.0.1", 0), EmptySseHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            bundle = run_benchmark(
                BenchmarkSpec("model", ["hi"], endpoint=f"http://127.0.0.1:{server.server_port}")
            )
        finally:
            server.shutdown()
            worker.join()

    assert bundle["all_runs"][0]["completed"] is False
    assert bundle["all_runs"][0]["error"] == "empty_completion"
    assert to_impact_eval_rows(bundle)[0]["passed"] is False


def test_cold_and_warm_summaries_exclude_failures_and_separate_phases():
    trials = iter(
        [
            {"latency_ms": 100.0, "ttft_ms": 50.0, "content": "cold-ok"},
            {"latency_ms": 9999.0, "ttft_ms": 5000.0, "content": "   "},
            {"latency_ms": 10.0, "ttft_ms": 4.0, "content": "warm-1"},
            {"latency_ms": 20.0, "ttft_ms": 6.0, "content": "warm-2"},
        ]
    )
    spec = BenchmarkSpec("model", ["p1", "p2"], cold_runs=1, warm_runs=1)
    bundle = run_benchmark(spec, lambda _req: next(trials))

    assert bundle["failed_count"] == 1
    assert bundle["cold_summary"]["total_count"] == 2
    assert bundle["cold_summary"]["completed_count"] == 1
    assert bundle["cold_summary"]["failed_count"] == 1
    assert bundle["cold_summary"]["median_latency_ms"] == 100.0
    assert bundle["cold_summary"]["p95_latency_ms"] == 100.0
    assert bundle["cold_summary"]["median_ttft_ms"] == 50.0

    assert bundle["warm_summary"]["total_count"] == 2
    assert bundle["warm_summary"]["completed_count"] == 2
    assert bundle["warm_summary"]["failed_count"] == 0
    assert bundle["warm_summary"]["median_latency_ms"] == 15.0
    assert bundle["warm_summary"]["median_ttft_ms"] == 5.0
