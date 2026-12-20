"""DF-080: 4-column hardware capability matrix with strict no-extrapolation guard (<=70B scope)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

MAX_MODEL_PARAMS_B = 70.0
VALID_VERIFICATION_STATUSES = frozenset({"measured_on_target", "estimated_unverified", "not_measured"})


@dataclass(frozen=True)
class HardwareCapabilityRecord:
    gguf_sha256: str
    runtime_version: str
    machine_profile: str
    context_length: int
    concurrent_slots: int
    kv_cache_dtype_requested: str
    kv_cache_dtype_effective: str
    disk_gguf_gb: float | None = None
    disk_aux_tables_gb: float = 0.0
    peak_process_rss_gb: float | None = None
    peak_vram_gb: float | None = None
    prefill_tok_per_s: float | None = None
    ttft_ms: float | None = None
    decode_tok_per_s: float | None = None
    model_params_b: float | None = None
    quality_anchor_pass_rate: float | None = None
    verification_status: str = "not_measured"

    def __post_init__(self) -> None:
        if self.verification_status not in VALID_VERIFICATION_STATUSES:
            raise ValueError(f"Invalid verification_status: {self.verification_status!r}")
        if self.context_length <= 0 or self.concurrent_slots <= 0:
            raise ValueError("context_length and concurrent_slots must be positive")
        if self.model_params_b is not None and self.model_params_b > MAX_MODEL_PARAMS_B:
            raise ValueError(
                f"model_params_b={self.model_params_b} exceeds v1.4.0 consumer <=70B scope"
            )

    @property
    def primary_key(self) -> tuple[str, str, str, int, int, str]:
        return (
            self.gguf_sha256,
            self.runtime_version,
            self.machine_profile,
            self.context_length,
            self.concurrent_slots,
            self.kv_cache_dtype_requested,
        )

    def to_four_column_row(self) -> dict[str, Any]:
        disk_total = None if self.disk_gguf_gb is None else round(self.disk_gguf_gb + self.disk_aux_tables_gb, 4)
        return {
            **asdict(self),
            "columns": {
                "disk_footprint_gb": disk_total,
                "peak_ram_vram_gb": {
                    "rss_gb": self.peak_process_rss_gb,
                    "vram_gb": self.peak_vram_gb,
                },
                "prefill_ttft": {
                    "prefill_tok_per_s": self.prefill_tok_per_s,
                    "ttft_ms": self.ttft_ms,
                },
                "decode_tok_per_s": self.decode_tok_per_s,
            },
        }


def lookup_exact_capability(
    records: Iterable[HardwareCapabilityRecord],
    *,
    gguf_sha256: str,
    runtime_version: str,
    machine_profile: str,
    context_length: int,
    concurrent_slots: int,
    kv_cache_dtype_requested: str,
) -> dict[str, Any]:
    """Never extrapolate a Q2/short-context/other-host measurement to a different cell."""
    target = (
        gguf_sha256,
        runtime_version,
        machine_profile,
        context_length,
        concurrent_slots,
        kv_cache_dtype_requested,
    )
    for rec in records:
        if rec.primary_key == target:
            return {
                "matched_exact": True,
                "verification_status": rec.verification_status,
                "warning": None,
                "record": rec.to_four_column_row(),
            }
    return {
        "matched_exact": False,
        "verification_status": "estimated_unverified",
        "warning": (
            "No exact measurement for this (SHA, runtime, host, context, slots, kv_cache) cell; "
            "refusing to extrapolate from another quantization or context length."
        ),
        "record": None,
    }


def merge_capability_records(
    records: Iterable[HardwareCapabilityRecord],
) -> list[dict[str, Any]]:
    """Serialize distinct capability cells without collapsing mismatched keys."""
    seen: dict[tuple[str, str, str, int, int, str], HardwareCapabilityRecord] = {}
    for rec in records:
        seen[rec.primary_key] = rec
    return [rec.to_four_column_row() for rec in seen.values()]


def is_consumer_in_scope(meta: Mapping[str, Any]) -> bool:
    params = meta.get("model_params_b")
    return params is None or float(params) <= MAX_MODEL_PARAMS_B
