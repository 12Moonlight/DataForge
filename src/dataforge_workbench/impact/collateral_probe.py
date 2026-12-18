"""Calibration metrics for aligned token scores and OpenAI-compatible completions."""

from __future__ import annotations

import ipaddress
import json
import math
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


def _finite(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("Expected a finite number")
    return float(value)


def compute_perplexity(token_logprobs: Sequence[float]) -> float:
    """Per-token perplexity using natural logarithms."""
    if not token_logprobs or any(_finite(x) > 0 for x in token_logprobs):
        raise ValueError("Expected nonempty, nonpositive token log probabilities")
    try:
        return math.exp(-math.fsum(token_logprobs) / len(token_logprobs))
    except OverflowError as exc:
        raise ValueError("Perplexity exceeds floating-point range") from exc


def compute_ppl_delta(base_logprobs: Sequence[float], candidate_logprobs: Sequence[float]) -> dict[str, float]:
    if len(base_logprobs) != len(candidate_logprobs):
        raise ValueError("Token counts must match")
    base = compute_perplexity(base_logprobs)
    candidate = compute_perplexity(candidate_logprobs)
    return {"base_ppl": base, "candidate_ppl": candidate, "ppl_delta": (candidate - base) / base}


def _normalize(probs: Sequence[float], eps: float) -> list[float]:
    if not probs or any(_finite(x) < 0 for x in probs) or max(probs) == 0:
        raise ValueError("Distribution must have nonnegative weights and positive mass")
    scale = max(probs)
    weights = [x / scale for x in probs]
    total = math.fsum(weights)
    smoothed = [max(x / total, eps) for x in weights]
    total = math.fsum(smoothed)
    return [x / total for x in smoothed]


def compute_kl_divergence(
    base_probs: Sequence[float], candidate_probs: Sequence[float], *, eps: float = 1e-12,
) -> float:
    """KL(base || candidate) in nats, with both vectors in the same vocabulary order."""
    if len(base_probs) != len(candidate_probs) or not 0 < _finite(eps) < 1:
        raise ValueError("Expected equal dimensions and 0 < eps < 1")
    base = _normalize(base_probs, eps)
    candidate = _normalize(candidate_probs, eps)
    return max(0.0, math.fsum(p * (math.log(p) - math.log(q)) for p, q in zip(base, candidate)))


def compute_mean_kl_divergence(
    base_token_dists: Sequence[Sequence[float]], candidate_token_dists: Sequence[Sequence[float]],
) -> float:
    if not base_token_dists or len(base_token_dists) != len(candidate_token_dists):
        raise ValueError("Expected matching nonempty token distributions")
    return math.fsum(
        compute_kl_divergence(p, q) for p, q in zip(base_token_dists, candidate_token_dists)
    ) / len(base_token_dists)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe_local_openai_endpoint(
    base_url: str, model: str, prompts: Sequence[str], *, timeout_s: float = 30.0, allow_remote: bool = False,
) -> dict[str, Any]:
    """Score prompts independently, excluding the unscored initial token of each prompt."""
    url = urlsplit(base_url)
    host = url.hostname
    if (url.scheme not in {"http", "https"} or not host or url.username is not None
            or url.query or url.fragment or "%" in url.netloc or url.port == 0):
        raise ValueError("Invalid endpoint URL")
    if allow_remote is not True and host != "localhost":
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False
        if not local:
            raise ValueError("Endpoint must use a loopback address unless allow_remote=True")
    if not prompts or isinstance(prompts, str) or _finite(timeout_s) <= 0:
        raise ValueError("Expected prompts and a positive timeout")
    root = base_url.rstrip("/")
    endpoint = root + ("/completions" if root.endswith("/v1") else "/v1/completions")
    # Environment proxies and redirects could send calibration data off the host.
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    scores = []
    for prompt in prompts:
        if not isinstance(prompt, str) or not prompt:
            raise ValueError("Expected a nonempty prompt")
        body = {"model": model, "prompt": prompt, "echo": True, "max_tokens": 0, "logprobs": 5}
        request = Request(endpoint, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with opener.open(request, timeout=timeout_s) as response:
            try:
                values = json.load(response)["choices"][0]["logprobs"]["token_logprobs"]
            except (KeyError, TypeError, IndexError) as exc:
                raise ValueError("Missing token log probabilities") from exc
        if not isinstance(values, list):
            raise TypeError("Invalid token log probabilities")
        if values and values[0] is None:
            values = values[1:]
        if not values or any(_finite(x) > 0 for x in values):
            raise ValueError("Invalid or missing scored tokens")
        scores.extend(values)
    return {"model": model, "sample_count": len(prompts), "token_count": len(scores), "token_logprobs": scores}


def evaluate_collateral_probe(
    base_logprobs: Sequence[float], candidate_logprobs: Sequence[float], *,
    base_dists: Sequence[Sequence[float]] | None = None,
    candidate_dists: Sequence[Sequence[float]] | None = None,
    max_ppl_delta: float = 0.03, max_kl_divergence: float | None = None,
) -> dict[str, Any]:
    metrics = compute_ppl_delta(base_logprobs, candidate_logprobs)
    if _finite(max_ppl_delta) < 0 or (max_kl_divergence is not None and _finite(max_kl_divergence) < 0):
        raise ValueError("Limits must be nonnegative")
    passed = metrics["ppl_delta"] <= max_ppl_delta
    if base_dists is not None or candidate_dists is not None:
        if base_dists is None or candidate_dists is None or len(base_dists) != len(base_logprobs):
            raise ValueError("Expected paired distributions for each scored token")
        metrics["kl_divergence"] = compute_mean_kl_divergence(base_dists, candidate_dists)
    if max_kl_divergence is not None:
        passed = passed and metrics.get("kl_divergence", math.inf) <= max_kl_divergence
    return {**metrics, "passed": passed, "status": "PASS" if passed else "FAIL"}
