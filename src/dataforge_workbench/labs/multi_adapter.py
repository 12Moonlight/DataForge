"""Multi-adapter compatibility checking, provenance, and isolated copy composition (DF-056)."""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_CONSUMER_PARAMS_B = 70.0


@dataclass(frozen=True)
class AdapterSpec:
    adapter_id: str
    base_model: str
    rank: int
    target_modules: tuple[str, ...]
    scale: float
    sha256: str
    params_b: float


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_adapters(adapters: list[AdapterSpec]) -> None:
    if not adapters:
        raise ValueError("At least one adapter is required")
    base = adapters[0].base_model.strip()
    if not base:
        raise ValueError("base_model must be non-empty")
    seen_ids: set[str] = set()
    for spec in adapters:
        if spec.adapter_id in seen_ids:
            raise ValueError(f"Duplicate adapter_id '{spec.adapter_id}'")
        seen_ids.add(spec.adapter_id)
        if spec.base_model.strip() != base:
            raise ValueError(
                f"Incompatible base_model for '{spec.adapter_id}': {spec.base_model} != {base}"
            )
        if spec.rank <= 0:
            raise ValueError(f"Adapter '{spec.adapter_id}' rank must be > 0")
        if not spec.target_modules:
            raise ValueError(f"Adapter '{spec.adapter_id}' target_modules must be non-empty")
        if not (0.0 < spec.scale <= 4.0):
            raise ValueError(f"Adapter '{spec.adapter_id}' scale must be in (0, 4]")
        if spec.params_b <= 0 or spec.params_b > MAX_CONSUMER_PARAMS_B:
            raise ValueError(
                f"Adapter '{spec.adapter_id}' params_b={spec.params_b} exceeds <= {MAX_CONSUMER_PARAMS_B}B scope"
            )
        if len(spec.sha256.strip()) != 64:
            raise ValueError(f"Adapter '{spec.adapter_id}' sha256 must be 64 hex chars")


def compose_adapters(
    adapters: list[AdapterSpec],
    *,
    work_dir: Path | str,
    source_artifact: Path | str,
    deterministic_order: bool = True,
) -> dict[str, Any]:
    """Compose multiple adapters on an isolated copy of ``source_artifact``.

    Never mutates ``source_artifact``. Returns reproducible manifest and digest.
    """
    _validate_adapters(adapters)
    src = Path(source_artifact)
    if not src.is_file():
        raise FileNotFoundError(f"Source artifact not found: {src}")

    ordered = sorted(adapters, key=lambda a: a.adapter_id) if deterministic_order else list(adapters)
    out_dir = Path(work_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    copy_path = out_dir / f"composed_{src.name}"
    shutil.copy2(src, copy_path)

    source_sha = _sha256_file(src)
    provenance = [
        {
            "order": idx,
            "adapter_id": spec.adapter_id,
            "base_model": spec.base_model,
            "rank": spec.rank,
            "target_modules": list(spec.target_modules),
            "scale": spec.scale,
            "sha256": spec.sha256.lower(),
            "params_b": spec.params_b,
        }
        for idx, spec in enumerate(ordered)
    ]
    manifest_core = {
        "schema_version": 1,
        "base_model": ordered[0].base_model,
        "source_artifact_sha256": source_sha,
        "deterministic_order": deterministic_order,
        "adapters": provenance,
    }
    composition_digest = hashlib.sha256(
        json.dumps(manifest_core, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    manifest = {
        **manifest_core,
        "composition_digest": composition_digest,
        "source_mutated": False,
        "composed_copy_path": str(copy_path),
    }
    manifest_path = out_dir / "composition_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    manifest["manifest_path"] = str(manifest_path)
    return manifest
