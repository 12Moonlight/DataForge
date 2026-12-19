"""Local model inventory. Discovery never writes, downloads, or follows links."""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
from pathlib import Path
from typing import Any

from dataforge_workbench.security.paths import (
    is_link_metadata,
    open_artifact_file,
    reject_link_ancestors,
)
from dataforge_workbench.state import LocalFileLock

from .hf_catalog import gguf_shard_group, parse_gguf_quant
from .models import StudioError, atomic_write_text

MAX_DEPTH = 5
MAX_ENTRIES = 20000
MAX_JSON = 1024 * 1024


def _settings(name: str) -> Path:
    return Path.home() / ".dataforge" / name


def _read(path: Path) -> dict[str, Any]:
    try:
        with open_artifact_file(path) as stream:
            data = stream.read(MAX_JSON + 1)
    except FileNotFoundError:
        return {}
    if len(data) <= MAX_JSON:
        doc = json.loads(data)
        if isinstance(doc, dict):
            return doc
    raise StudioError("DF618", "Invalid model store settings")


def _absolute(value: str | Path) -> Path:
    if not isinstance(value, (str, Path)):
        raise StudioError("DF618", "Invalid model path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or ".secrets" in path.parts:
        raise StudioError("DF618", "Expected an absolute model path")
    return path


def _safe_root(path: Path) -> Path:
    existing = path
    while not existing.exists() and not existing.is_symlink():
        if existing == existing.parent:
            raise StudioError("DF618", "Model store is unavailable")
        existing = existing.parent
    reject_link_ancestors(existing)
    if not existing.is_dir():
        raise StudioError("DF618", "Expected a model directory")
    return path


def model_store_get_config() -> dict[str, Any]:
    default = _settings("models")
    if os.name == "nt":
        default = (
            Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
            / "DataForge/models"
        )
    saved = _read(_settings("model_store_config.json")).get("directory")
    if saved is not None and not isinstance(saved, str):
        raise StudioError("DF618", "Invalid configured model directory")
    env = os.environ.get("DATAFORGE_MODEL_STORE_DIR")
    return {
        "directory": str(_absolute(env or saved or default)),
        "default_directory": str(default),
        "configured_directory": saved,
        "source": "env" if env else "config" if saved else "default",
    }


def model_root(override: str | Path | None = None) -> Path:
    return _safe_root(_absolute(override or model_store_get_config()["directory"]))


def model_store_set_dir(directory: str | Path | None = None) -> dict[str, Any]:
    value = None
    if directory is not None:
        root = model_root(directory)
        root.mkdir(parents=True, exist_ok=True)
        reject_link_ancestors(root)
        value = str(root)
    path = _settings("model_store_config.json")
    _safe_root(path.parent)
    atomic_write_text(path, json.dumps({"directory": value}))
    return model_store_get_config()


def _registry() -> list[Path]:
    rows = _read(_settings("model_registry.json")).get("paths", [])
    if not isinstance(rows, list) or not all(isinstance(p, str) for p in rows):
        raise StudioError("DF618", "Invalid model registry")
    return [_absolute(p) for p in rows]


def _register(value: str | Path, add: bool) -> dict[str, Any]:
    path = _absolute(value)
    if add:
        reject_link_ancestors(path)
        path = path.resolve(strict=True)
        if not path.is_dir() and not (
            path.suffix.lower() == ".gguf" and path.is_file() and path.stat().st_size
        ):
            raise StudioError("DF618", "Select a folder or non-empty GGUF file")
    registry = _settings("model_registry.json")
    _safe_root(registry.parent).mkdir(parents=True, exist_ok=True)
    with LocalFileLock(registry.with_suffix(".lock"), timeout=10):
        paths = set(_registry())
        if add:
            paths.add(path)
        else:
            paths.discard(path)
        encoded = json.dumps({"paths": sorted(map(str, paths))})
        if len(encoded) > MAX_JSON // 2:
            raise StudioError("DF618", "Model registry full")
        atomic_write_text(registry, encoded)
    return {"path": str(path), "registered": add}


def register_external_model_path(path: str | Path) -> dict[str, Any]:
    return _register(path, True)


def unregister_external_model_path(path: str | Path) -> dict[str, Any]:
    return _register(path, False)


def _manifest(directory: Path) -> tuple[str, list[Any]] | None:
    try:
        with open_artifact_file(directory / "manifest.json") as stream:
            body = stream.read(MAX_JSON + 1)
        if len(body) <= MAX_JSON:
            doc = json.loads(body)
            if (
                isinstance(doc, dict)
                and doc.get("kind") == "model"
                and isinstance(doc.get("files"), list)
            ):
                return hashlib.sha256(
                    directory.name.encode() + b"\0" + body
                ).hexdigest(), doc["files"]
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _gguf(
    path: Path, source: str, approved: bool, snapshot: tuple[str, list[Any]] | None
) -> dict[str, Any]:
    size = path.stat().st_size
    row = {
        "source": source,
        "path": str(path),
        "name": path.name,
        "size_bytes": size,
        "format": ".gguf",
        "quantization": parse_gguf_quant(path.name)["quant"],
        "runnable_gguf": False,
    }
    if snapshot and len(snapshot[1]) == 1:
        entry = snapshot[1][0]
        if (
            isinstance(entry, dict)
            and entry.get("path") == path.name
            and entry.get("size") == size
            and isinstance(entry.get("sha256"), str)
            and re.fullmatch("[0-9a-f]{64}", entry["sha256"])
            and entry["sha256"] != "0" * 64
            and not path.name.startswith("-")
            and len(path.name.encode()) <= 240
            and "\\" not in path.name
        ):
            digest = entry["sha256"]
            row.update(snapshot_id=snapshot[0], sha256=digest, model_id=f"df-{digest}")
    elif source == "external" and approved:
        row["snapshot_id"] = hashlib.sha256(
            b"external\0" + str(path).encode()
        ).hexdigest()
    if "snapshot_id" in row and size >= 24 and not gguf_shard_group(path.name):
        with open_artifact_file(path) as stream:
            header = stream.read(24)
        if len(header) == 24:
            magic, version, tensors, keys = struct.unpack("<4sIQQ", header)
            row["runnable_gguf"] = (
                magic == b"GGUF" and version in (2, 3) and min(tensors, keys) > 0
            )
    return row


def _inventory(roots: list[tuple[str, Path]], *, approved: bool) -> dict[str, Any]:
    rows: dict[Path, dict[str, Any]] = {}
    remaining = MAX_ENTRIES
    truncated = False

    def visit(path: Path, source: str, depth: int) -> None:
        nonlocal remaining, truncated
        if path in rows or ".secrets" in path.parts:
            return
        if path.is_file():
            if path.suffix.lower() == ".gguf" and path.stat().st_size:
                snapshot = (
                    _manifest(path.parent)
                    if source != "external" and depth == 2
                    else None
                )
                rows[path] = _gguf(path, source, approved, snapshot)
            return
        if not path.is_dir():
            return
        weights = 0
        adapter = False
        with os.scandir(path) as entries:
            for entry in entries:
                if remaining <= 0:
                    truncated = True
                    break
                remaining -= 1
                if entry.name in {".secrets", ".locks", ".staging", ".git"}:
                    continue
                try:
                    meta = entry.stat(follow_symlinks=False)
                    if is_link_metadata(meta):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if depth < MAX_DEPTH:
                            visit(Path(entry.path), source, depth + 1)
                    elif entry.is_file(follow_symlinks=False):
                        name = entry.name.lower()
                        if name.endswith(".gguf"):
                            visit(Path(entry.path), source, depth + 1)
                        elif name.endswith(".safetensors"):
                            weights += meta.st_size
                            adapter |= name == "adapter_model.safetensors"
                        elif name == "adapter_config.json":
                            adapter = True
                except (OSError, ValueError):
                    continue
        if weights:
            rows[path] = {
                "source": source,
                "name": path.name,
                "path": str(path),
                "size_bytes": weights,
                "format": "adapter" if adapter else ".safetensors",
                "quantization": None,
                "runnable_gguf": False,
            }

    for source, root in roots:
        try:
            reject_link_ancestors(root)
            visit(root.resolve(strict=True), source, 0)
        except (OSError, ValueError):
            continue
    # Keep the JSON response below the desktop's 1 MiB pipe limit, including
    # space for the registered paths. Never split a model record.
    models = []
    available = MAX_JSON // 2 - 1024 if approved else MAX_JSON - 1024
    for path in sorted(rows):
        available -= len(json.dumps(rows[path])) + 2
        if available < 0:
            truncated = True
            break
        models.append(rows[path])
    return {"models": models, "truncated": truncated}


def scan_external_models(folders: list[str] | None = None) -> dict[str, Any]:
    home = Path.home()
    roots = [_absolute(p) for p in folders or []]
    roots.extend(
        [home / ".cache/huggingface/hub", home / ".lmstudio/models", home / "Downloads"]
    )
    roots.extend(_registry())
    return _inventory([("external", p) for p in roots], approved=False)


def list_local_models(hf_dir: Path) -> dict[str, Any]:
    roots = [
        ("global", Path(model_store_get_config()["directory"])),
        ("workspace", hf_dir / "models"),
    ]
    registered = _registry()
    roots.extend(("external", p) for p in registered)
    result = _inventory(roots, approved=True)
    result["registered_paths"] = list(map(str, registered))
    return result
