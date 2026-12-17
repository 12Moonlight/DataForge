"""Every attempt counts. Cold/warm denote scheduled phases, not verified cache state."""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import asdict, fields
from http.client import HTTPConnection
from statistics import median

from ..studio.runtime_telemetry import (
    EffectiveRuntime,
    build_runtime_attestation,
    normalize_memory_telemetry,
)
from .schema import BenchmarkSpec, endpoint_target

_METRICS = ("latency_ms", "ttft_ms", "prefill_tok_per_s", "decode_tok_per_s")


def _http(endpoint, request):
    # Direct numeric connection: no proxy settings, DNS or redirect following.
    host, port, path = endpoint_target(endpoint)
    connection = HTTPConnection(host, port, timeout=120)
    try:
        connection.request(
            "POST", path, json.dumps(request), {"Content-Type": "application/json"}
        )
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Endpoint error")
        raw = response.read(4_194_305)
        if len(raw) > 4_194_304:
            raise ValueError("Oversized completion")
        data = json.loads(raw)
        if data.get("error"):
            raise ValueError("Completion failed")
        if not isinstance(data["choices"][0]["message"]["content"], str):
            raise TypeError("Invalid completion")
        timings = data.get("timings", {})
        return {
            "ok": True,
            "served_model_id": data.get("model"),
            "model_sha256": data.get("model_sha256"),
            "prefill_tok_per_s": timings.get("prompt_per_second"),
            "decode_tok_per_s": timings.get("predicted_per_second"),
            "ttft_ms": data.get("ttft_ms"),
        }
    finally:
        connection.close()


def _number(value):
    return value if type(value) in (int, float) and 0 <= value < math.inf else None


def _trial(spec, request, transport):
    start = time.perf_counter_ns()
    try:
        data = (
            transport(request)
            if transport is not None
            else _http(spec.endpoint, request)
        )
        if not isinstance(data, dict):
            raise TypeError("Invalid trial response")
    except Exception as exc:  # noqa: BLE001 - each transport failure is a trial
        # Never serialize exception messages containing local paths or credentials.
        data = {"error": type(exc).__name__}
    elapsed = (time.perf_counter_ns() - start) / 1e6
    metrics = {key: _number(data.get(key)) for key in _METRICS}
    error = None
    if (
        not data
        or data.get("error")
        or data.get("ok", True) is not True
        or data.get("success", True) is not True
        or data.get("completed", True) is not True
    ):
        error = "transport_error"
    if metrics["latency_ms"] is None:
        if "latency_ms" in data:
            error = "invalid_latency"
        metrics["latency_ms"] = elapsed
    observed = data.get("model_sha256")
    if not isinstance(observed, str) or not re.fullmatch("[0-9a-f]{64}", observed):
        observed = None
    if spec.model_sha256 is not None and observed != spec.model_sha256:
        error = "unverified_model_digest"
    memory = normalize_memory_telemetry(
        peak_rss_mb=data.get("peak_rss_mb"),
        peak_vram_mb=data.get("peak_vram_mb"),
        source=data.get("memory_source"),
    )
    served = data.get("served_model_id")
    effective = EffectiveRuntime(
        served if isinstance(served, str) and served else "unknown",
        observed,
        backend_actual=data.get("backend_actual"),
        kv_cache_dtype_actual=data.get("kv_cache_dtype_actual"),
    )
    return {
        **metrics,
        "error": error,
        "completed": error is None,
        "peak_rss_mb": memory.peak_rss_mb,
        "peak_vram_mb": memory.peak_vram_mb,
        "memory_status": memory.status,
        "runtime_attestation": build_runtime_attestation(
            spec.requested_runtime, effective, memory
        ),
    }


def _stats(runs):
    def values(field):
        return [row[field] for row in runs if row[field] is not None]

    completed = sum(row["completed"] for row in runs)
    stats = {
        "completed_count": completed,
        "error_count": len(runs) - completed,
        "p95_latency_ms": sorted(values("latency_ms"))[math.ceil(0.95 * len(runs)) - 1],
    }
    for key in _METRICS:
        measured = values(key)
        stats["median_" + key] = median(measured) if measured else None
    for key in ("peak_rss_mb", "peak_vram_mb"):
        stats[key] = max(values(key), default=None)
    return stats


def run_benchmark(spec: BenchmarkSpec, transport=None) -> dict:
    """Inject transport(request_dict) returning metrics in ms, tokens/s and MB.

    An optional baseline label identifies this engine's bundle for paired comparison.
    Use the same spec with another endpoint and label for the second engine.
    """
    if callable(spec.endpoint):
        if transport is not None:
            raise ValueError("Provide only one transport")
        transport = spec.endpoint
    params = {"temperature": 0, "seed": 0, "max_tokens": 128, "stream": False}
    runs = []
    for phase, count in (("cold", spec.cold_runs), ("warm", spec.warm_runs)):
        for repeat in range(count):
            for index, prompt in enumerate(spec.prompts):
                request = {
                    **params,
                    "model": spec.model_id,
                    "messages": [{"role": "user", "content": prompt}],
                }
                result = _trial(spec, request, transport)
                runs.append(
                    {"phase": phase, "repeat": repeat, "prompt_index": index, **result}
                )
    workload = {f.name: getattr(spec, f.name) for f in fields(spec)}
    workload["requested_runtime"] = asdict(spec.requested_runtime)
    if transport is not None:
        workload["endpoint"] = "injected"
    workload["prompts"] = list(spec.prompts)
    return {
        "schema": "dataforge.benchmark.bundle.v1",
        "spec": workload,
        "params": params,
        "all_runs": runs,
        "stats": _stats(runs),
    }
