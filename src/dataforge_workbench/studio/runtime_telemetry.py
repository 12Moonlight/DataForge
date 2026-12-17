"""Record requested settings separately from runtime observations. No device probes."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

_BACKENDS = ("metal", "cuda", "vulkan", "cpu")
_KV_TYPES = ("f16", "q8_0", "q4_0")
_SOURCES = ("nvidia_ml", "cuda_mem_get_info", "metal_rusage", "psutil")


def _label(value: object, choices: tuple[str, ...]) -> str:
    key = value.strip().lower() if isinstance(value, str) else ""
    return key if key in choices else "unknown"


@dataclass(frozen=True)
class RequestedRuntime:
    model_alias: str
    gguf_sha256: str | None = None
    backend_requested: str = "auto"
    kv_cache_dtype_requested: str = "auto"
    gpu_layers_requested: int | None = None
    context_requested: int | None = None
    chat_template_requested: str | None = None
    adapter_id: str | None = None


@dataclass(frozen=True)
class EffectiveRuntime:
    served_model_id: str
    gguf_sha256: str | None = None
    backend_actual: str = "unknown"
    kv_cache_dtype_actual: str = "unknown"
    gpu_layers_actual: int | None = None
    context_actual: int | None = None
    chat_template_source: str | None = None
    adapter_digest: str | None = None
    fallback_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "backend_actual", _label(self.backend_actual, _BACKENDS))
        object.__setattr__(self, "kv_cache_dtype_actual", _label(self.kv_cache_dtype_actual, _KV_TYPES))


def _valid_mb(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value < math.inf


@dataclass(frozen=True)
class MemoryTelemetry:
    peak_rss_mb: float | None = None
    peak_vram_mb: float | None = None
    free_vram_mb: float | None = None
    source: str = "unknown"
    status: str = "unavailable"

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", _label(self.source, _SOURCES))
        if not _valid_mb(self.peak_rss_mb):
            object.__setattr__(self, "peak_rss_mb", None)
        pair = (self.peak_vram_mb, self.free_vram_mb)
        if self.status != "measured" or pair == (0, 0) or any(
            value is not None and not _valid_mb(value) for value in pair
        ) or pair == (None, None):
            object.__setattr__(self, "peak_vram_mb", None)
            object.__setattr__(self, "free_vram_mb", None)
            if self.status != "query_failed":
                object.__setattr__(self, "status", "unavailable")


def normalize_memory_telemetry(
    *,
    peak_rss_mb: float | None = None,
    peak_vram_mb: float | None = None,
    free_vram_mb: float | None = None,
    total_vram_mb: float | None = None,
    source: str = "unknown",
    query_failed: bool = False,
) -> MemoryTelemetry:
    """Status describes VRAM availability. Independent process RSS survives a failed query."""
    invalid_total = total_vram_mb is not None and (
        not _valid_mb(total_vram_mb) or total_vram_mb == 0
        or (_valid_mb(free_vram_mb) and free_vram_mb > total_vram_mb)
    )
    unconfirmed_zero = free_vram_mb == 0 and peak_vram_mb is None and total_vram_mb is None
    status = "unavailable" if invalid_total or unconfirmed_zero else "measured"
    if query_failed:
        status = "query_failed"
    return MemoryTelemetry(peak_rss_mb, peak_vram_mb, free_vram_mb, source, status)


def build_runtime_attestation(
    requested: RequestedRuntime, effective: EffectiveRuntime, memory: MemoryTelemetry,
) -> dict[str, Any]:
    """Only a known mismatch confirms fallback. Unknown observations get warnings."""
    warnings = []

    def fallback(name: str, wanted: str, actual: str) -> bool:
        if actual == "unknown":
            warnings.append(f"Actual {name} unknown")
        elif wanted != "unknown" and wanted != actual:
            warnings.append(f"{name} fallback from {wanted} to {actual}")
            return True
        return False

    backend = fallback("backend", _label(requested.backend_requested, _BACKENDS), effective.backend_actual)
    kv = fallback("KV cache dtype", _label(requested.kv_cache_dtype_requested, _KV_TYPES),
                  effective.kv_cache_dtype_actual)
    if effective.fallback_reason:
        warnings.append(effective.fallback_reason)
    if memory.status != "measured":
        warnings.append(f"VRAM {memory.status}")
    return {
        "requested_runtime": asdict(requested),
        "effective_runtime": asdict(effective),
        "memory_telemetry": asdict(memory),
        "backend_fallback_detected": backend,
        "kv_cache_fallback_detected": kv,
        "warnings": warnings,
    }
