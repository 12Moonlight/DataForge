import hashlib
import json
import math
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.error import HTTPError

import pytest

from dataforge_workbench.impact.collateral_probe import (
    compute_kl_divergence,
    compute_mean_kl_divergence,
    compute_perplexity,
    compute_ppl_delta,
    evaluate_collateral_probe,
    probe_local_openai_endpoint,
)
from dataforge_workbench.studio.eval_provenance import (
    build_inference_provenance_lock,
    compare_inference_provenance,
)


def test_perplexity_and_relative_delta():
    assert compute_perplexity([0, -math.log(4)]) == pytest.approx(2)
    assert compute_ppl_delta([-math.log(2)], [-math.log(3)]) == pytest.approx(
        {"base_ppl": 2, "candidate_ppl": 3, "ppl_delta": 0.5}
    )


@pytest.mark.parametrize("values", [[], [math.nan], [-math.inf], [1], [-1000], [None]])
def test_invalid_scores(values):
    with pytest.raises(ValueError):
        compute_perplexity(values)


def test_normalized_kl_and_mean():
    expected = 0.5 * math.log(4 / 3)
    assert compute_kl_divergence([2, 2], [3, 1]) == pytest.approx(expected)
    assert compute_kl_divergence([1e308, 1e308], [1, 1]) == 0
    assert compute_mean_kl_divergence([[1, 1], [1, 0]], [[3, 1], [1, 0]]) == pytest.approx(expected / 2)
    assert 0 < compute_kl_divergence([1, 0], [0, 1]) < math.inf


@pytest.mark.parametrize("bad", [[], [1], [-1, 2], [0, 0], [math.inf, 1], [1, math.nan]])
def test_invalid_distributions(bad):
    with pytest.raises(ValueError):
        compute_kl_divergence([1, 1], bad)


def test_probe_limits_and_missing_evidence():
    assert evaluate_collateral_probe([-1], [-1], max_ppl_delta=0)["passed"]
    assert evaluate_collateral_probe([-1], [-2])["status"] == "FAIL"
    assert not evaluate_collateral_probe([-1], [-1], max_kl_divergence=1)["passed"]
    result = evaluate_collateral_probe(
        [-1], [-1], base_dists=[[0, 1]], candidate_dists=[[1, 0]], max_kl_divergence=0.1,
    )
    assert result["kl_divergence"] > 0.1 and result["status"] == "FAIL"
    with pytest.raises(ValueError):
        evaluate_collateral_probe([-1], [-1], base_dists=[[1]])
    with pytest.raises(ValueError):
        compute_mean_kl_divergence([[1]], [])
    with pytest.raises(ValueError):
        compute_ppl_delta([-1], [-1, -1])


@pytest.mark.parametrize("host", ["example.org", "localhost.example.org", "192.0.2.1",
                                  "127.0.0.1@localhost", "[2001:db8::1]", "127.0.0.1%2eexample.org"])
def test_reject_non_loopback(host):
    with pytest.raises(ValueError):
        probe_local_openai_endpoint(f"http://{host}", "model", ["hello"])


def test_local_endpoint(monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            if body["prompt"] == "redirect":
                self.send_response(307)
                self.send_header("Location", "/other")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            scores = [None] if body["prompt"] == "empty" else [None, -1, -2]
            self.wfile.write(json.dumps({"choices": [{"logprobs": {"token_logprobs": scores}}]}).encode())

    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        root = f"http://127.0.0.1:{server.server_port}"
        try:
            result = probe_local_openai_endpoint(root + "/v1/", "m", ["a", "b"])
            assert result["token_logprobs"] == [-1, -2, -1, -2]
            assert result["token_count"] == 4 and result["sample_count"] == 2
            assert requests == [
                ("/v1/completions", {"model": "m", "prompt": p, "echo": True, "max_tokens": 0, "logprobs": 5})
                for p in ("a", "b")
            ]
            with pytest.raises(ValueError):
                probe_local_openai_endpoint(root, "m", ["empty"])
            with pytest.raises(HTTPError):
                probe_local_openai_endpoint(root, "m", ["redirect"])
            assert len(requests) == 4
        finally:
            server.shutdown()
            thread.join()


def test_canonical_lock():
    lock = build_inference_provenance_lock(temperature=1, quantization=" Q4 ", system_prompt="Chào")
    other = build_inference_provenance_lock(quantization="q4", temperature=1.0, system_prompt="Chào")
    assert compare_inference_provenance(lock, other) == {
        "comparable": True, "mismatched_fields": [], "status": "COMPARABLE",
    }
    digest = other.pop("provenance_digest")
    canonical = json.dumps(other, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    assert digest == hashlib.sha256(canonical.encode()).hexdigest()
    assert not compare_inference_provenance(lock, other)["comparable"]
    assert not compare_inference_provenance({}, {})["comparable"]


@pytest.mark.parametrize(("key", "value"), [
    ("chat_template", "template"), ("system_prompt", " "), ("seed", 2**63 - 1), ("temperature", 0),
    ("top_p", 1), ("max_new_tokens", 128), ("quantization", "fp16"), ("runtime_build", "v2"),
])
def test_lock_mismatch(key, value):
    base = build_inference_provenance_lock()
    candidate = build_inference_provenance_lock(**{key: value})
    assert compare_inference_provenance(base, candidate) == {
        "status": "NOT_COMPARABLE", "comparable": False, "mismatched_fields": [key, "incomplete_inference_lock"],
    }
