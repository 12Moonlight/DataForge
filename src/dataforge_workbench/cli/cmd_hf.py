"""Standalone commands for inspecting pinned Hugging Face downloads."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from dataforge_workbench.security.paths import (
    contained_destination,
    open_artifact_file,
    reject_link_ancestors,
)
from dataforge_workbench.security.secrets import redact_secret_text
from dataforge_workbench.studio import model_store
from dataforge_workbench.studio.gguf_library import (
    free_disk_bytes,
    origin_summary,
    reuse_gguf,
)
from dataforge_workbench.studio.hf_catalog import (
    build_model_file_catalog,
    cancel_download,
    gguf_shard_group,
    list_downloads,
)
from dataforge_workbench.studio.huggingface import (
    HF_MAX_JSON_BYTES,
    HF_MAX_REPOSITORY_FILES,
)
from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.service import StudioService


def _memory_bytes(value: int | None) -> int | None:
    if value is None:
        return None
    if not 0 <= value <= 2**32 - 1:
        raise StudioError("DF618", "Memory in MiB must be between 0 and 4294967295")
    return value * 1024**2


def _model_paths(directory: Path, files: list[Any]) -> dict[str, str | None]:
    paths: dict[str, str | None] = {"artifact_path": None, "base_model_path": None}
    names = [file["path"] for file in files if isinstance(file, Mapping) and isinstance(file.get("path"), str)]
    if any(name.lower().endswith(".safetensors") for name in names):
        paths["base_model_path"] = str(directory)
        if any(name.rsplit("/", 1)[-1] in {"config.json", "adapter_config.json"} for name in names):
            paths["artifact_path"] = str(directory)
        return paths

    ggufs = sorted(name for name in names if name.lower().endswith(".gguf"))
    if ggufs:
        try:
            file = contained_destination(directory, ggufs[0])
            reject_link_ancestors(file)
            if file.is_file():
                paths["base_model_path"] = str(file)
                if len(ggufs) == 1:
                    paths["artifact_path"] = str(file)
        except (OSError, ValueError):
            pass
    return paths


def _gguf_selection(raw: dict[str, Any]) -> dict[str, tuple[int, str]]:
    """Only a single GGUF or one complete shard group can back an exact-file action."""
    try:
        files = raw["files"]
        expected = {row["path"]: (row["size"], row["sha256"]) for row in files}
        if (raw.get("kind") != "model" or not expected or len(expected) != len(files)
                or not all(isinstance(n, str) and n.lower().endswith(".gguf") for n in expected)):
            return {}
        first = min(expected)
        if group := gguf_shard_group(first):
            prefix, count = group
            if count != len(files) or any(
                f"{prefix}-{i:05}-of-{count:05}.gguf".casefold() != name.casefold()
                for i, name in enumerate(sorted(expected), 1)
            ):
                return {}
        elif len(files) != 1:
            return {}
        return expected
    except (TypeError, KeyError):
        return {}


def _pulled_library(hf_dir: Path, kind: str, verify_gguf: str | None = None) -> list[dict[str, Any]]:
    bases = [hf_dir / ("models" if kind == "model" else "datasets")]
    if kind == "model":
        bases.append(Path(model_store.model_store_get_config()["directory"]))
    return [item for base in dict.fromkeys(bases) for item in _library_at(base, kind, verify_gguf)]


def _library_at(base: Path, kind: str, verify_gguf: str | None) -> list[dict[str, Any]]:
    try:
        reject_link_ancestors(base)
    except (OSError, ValueError):
        return []
    manifests = []
    for path in base.glob("*/manifest.json"):
        try:
            manifests.append((path.lstat().st_mtime_ns, path))
        except OSError:
            continue
    items = []
    for _, path in sorted(manifests, reverse=True)[:100]:
        try:
            with open_artifact_file(path) as stream:
                body = stream.read(HF_MAX_JSON_BYTES + 1)
            if len(body) > HF_MAX_JSON_BYTES:
                continue
            # A path never comes from the renderer. Bind actions to both the workspace
            # snapshot and the exact manifest, including the complete shard inventory.
            check_id = hashlib.sha256(path.parent.name.encode() + b"\0" + body).hexdigest()
            if verify_gguf is not None and verify_gguf != check_id:
                continue
            raw = json.loads(body)
            files = raw["files"]
            if not isinstance(files, list):
                continue
            item = {
                "repo_id": redact_secret_text(str(raw["repo_id"]))[:128],
                "kind": kind,
                "revision": str(raw["revision"])[:40],
                "local_dir": str(path.parent),
                "total_bytes": max(0, min(int(raw.get("total_bytes", 0)), 2**63 - 1)),
                "file_count": len(files),
                "pulled_at": str(raw.get("pulled_at", ""))[:64],
            }
        except (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError):
            continue
        if kind == "model":
            item.update(_model_paths(path.parent, files))
            if origin := origin_summary(raw):
                item["gguf_origin"] = origin
                expected = _gguf_selection(raw)
                if expected and origin["file_count"] == len(files) and raw["revision"] == item["revision"]:
                    item["gguf_verify_id"] = check_id
                    if verify_gguf is not None:
                        verified = reuse_gguf(
                            path.parent, raw["repo_id"], raw["revision"], expected,
                            check_chat=True, manifest_snapshot=body,
                        )
                        if verified:
                            item["chat_preflight"] = verified["chat_preflight"]
                            return [item]
        if verify_gguf is None:
            items.append(item)
    return items


def _gguf_worker(action: str, workspace: str, value: str) -> int:
    """Internal desktop worker only. No shell, remote lookup or public CLI extension."""
    if not Path(workspace).is_absolute() or len(value.encode()) > 4096:
        return 2
    try:
        hf_dir = Path(workspace).resolve() / "studio" / "hf"
        if action == "import" and Path(value).is_absolute():
            from dataforge_workbench.studio.gguf_library import import_gguf

            saved = import_gguf(hf_dir, Path(value))
            result = {"ok": True, "reused": saved["reused"]}
        elif action == "verify" and re.fullmatch("[0-9a-f]{64}", value):
            models = _pulled_library(hf_dir, "model", value)
            if not models:
                raise StudioError("DF618", "GGUF selection unavailable or changed")
            result = {"downloads": [], "pulled_models": models, "pulled_datasets": [], "verified_gguf": value}
        else:
            return 2
    except (OSError, RuntimeError, ValueError):
        print(json.dumps({"ok": False, "code": "DF618"}))
        return 1
    print(json.dumps(result, allow_nan=False))
    return 0


def _hf_command(args: argparse.Namespace, json_output: bool) -> int:
    try:
        if hasattr(args, "workspace"):
            workspace = args.workspace.resolve()
            hf_dir = workspace / "studio" / "hf"
        if args.hf_command == "model-store-get-config":
            result = model_store.model_store_get_config()
        elif args.hf_command == "model-store-set-dir":
            result = model_store.model_store_set_dir(args.directory)
        elif args.hf_command == "list-local-models":
            result = model_store.list_local_models(hf_dir)
        elif args.hf_command == "scan-external-models":
            result = model_store.scan_external_models(args.folder)
        elif args.hf_command == "register-external-model-path":
            result = model_store.register_external_model_path(args.path)
        elif args.hf_command == "unregister-external-model-path":
            result = model_store.unregister_external_model_path(args.path)
        elif args.hf_command == "cancel":
            entry = cancel_download(hf_dir, args.download_id, cleanup_partial=args.cleanup_partial)
            result = {"ok": True, "download": entry}
        elif args.hf_command == "tree":
            service = StudioService(workspace)
            vram_bytes = _memory_bytes(args.vram_mb)
            ram_bytes = _memory_bytes(args.ram_mb)
            client = service._hf_client_factory(service._read_hf_token())
            entries = client.list_tree(args.repo_id, args.revision, kind=args.kind)
            if len(entries) > HF_MAX_REPOSITORY_FILES:
                raise StudioError("DF618", "Hugging Face repository exceeds file limit")
            result = build_model_file_catalog(
                args.repo_id.strip(), args.revision.strip(), entries, kind=args.kind,
                vram_bytes=vram_bytes, ram_bytes=ram_bytes, unified_memory=args.unified,
            )
            result["free_disk_bytes"] = free_disk_bytes((model_store.model_root() if args.kind == "model" else hf_dir) / ".staging")
            has_readme = any(
                isinstance(entry, Mapping)
                and str(entry.get("path") or entry.get("rfilename") or "").strip().lower() == "readme.md"
                for entry in entries
            )
            readme_markdown = ""
            if has_readme:
                try:
                    readme_markdown = client.fetch_readme(args.repo_id, args.revision, kind=args.kind)
                except Exception:
                    readme_markdown = ""
            result["readme_markdown"] = readme_markdown
        else:
            result = {
                "downloads": list_downloads(hf_dir),
                "pulled_models": _pulled_library(hf_dir, "model"),
                "pulled_datasets": _pulled_library(hf_dir, "dataset"),
            }
    except StudioError as exc:
        print(json.dumps({"ok": False, "error": redact_secret_text(exc.message), "code": exc.code}))
        return 1
    except (OSError, RuntimeError, ValueError):
        message = "Could not access the workspace Hugging Face download state"
        if json_output:
            print(json.dumps({"ok": False, "error": message, "code": "DF618"}))
        else:
            print(message, file=sys.stderr)
        return 1
    print(json.dumps(result, indent=None if json_output else 2, allow_nan=False))
    return 0
