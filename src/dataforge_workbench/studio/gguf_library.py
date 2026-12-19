"""GGUF single-file import and verified reuse. No native model loader is invoked."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import struct
import tempfile
from pathlib import Path
from typing import Any, BinaryIO

from dataforge_workbench.security.paths import (
    contained_destination,
    external_relative_path,
    open_artifact_file,
    reject_link_ancestors,
)
from dataforge_workbench.security.secrets import redact_secret_text
from dataforge_workbench.security.supply_chain import (
    _read_gguf_string,
    _skip_gguf_value,
    assert_model_artifact_safe,
)
from dataforge_workbench.state import LocalFileLock

from .gguf_chat import PROFILE, ChatMetadata
from .hf_catalog import gguf_shard_group
from .models import StudioError, utc_now_iso

# GGML type id -> (values per block, bytes per block), from gguf-py/gguf/constants.py.
# Unknown encodings must not pass as complete solely because the magic is correct.
_BLOCKS = {
    0: (1, 4), 1: (1, 2), 2: (32, 18), 3: (32, 20), 6: (32, 22),
    7: (32, 24), 8: (32, 34), 9: (32, 36), 10: (256, 84), 11: (256, 110),
    12: (256, 144), 13: (256, 176), 14: (256, 210), 15: (256, 292),
    16: (256, 66), 17: (256, 74), 18: (256, 98), 19: (256, 50),
    20: (32, 18), 21: (256, 110), 22: (256, 82), 23: (256, 136),
    24: (1, 1), 25: (1, 2), 26: (1, 4), 27: (1, 8), 28: (1, 8),
    29: (256, 56), 30: (1, 2), 34: (256, 54), 35: (256, 66),
    39: (32, 17), 40: (64, 36), 41: (128, 18), 42: (64, 18), 43: (1, 1),
    143: (128, 28),  # PTQ1_0
}


def _layout(stream: BinaryIO, size: int, *, standalone: bool, chat: ChatMetadata | None = None) -> list[str]:
    # GGUF metadata is advisory, not proof that a parent is trainable or pinned.
    parents: list[str] = []
    def read(fmt: str) -> tuple[Any, ...]:
        spec = struct.Struct("<" + fmt)
        raw = stream.read(spec.size)
        if len(raw) != spec.size:
            raise ValueError("Truncated GGUF header or tensor directory")
        return spec.unpack(raw)

    magic, version, tensors, keys = read("4sIQQ")
    if magic != b"GGUF" or version not in (2, 3) or not 0 < tensors <= 100_000 or keys > 4096:
        raise ValueError("Invalid or unsupported GGUF header")
    if chat is not None:
        chat.version = version
    alignment = 32
    for _ in range(keys):
        key = _read_gguf_string(stream, file_size=size)
        typ, = read("I")
        if typ == 8 and re.fullmatch(r"general\.base_model\.\d+\.repo_url", key):
            value = _read_gguf_string(stream, file_size=size)
            match = re.fullmatch(r"https://huggingface\.co/([\w.-]+/[\w.-]+)/?", value, flags=re.ASCII)
            if match and len(parents) < 16 and _valid_repo(match[1]):
                parents.append(match[1])
        elif key == "general.alignment":
            if typ != 4:
                raise ValueError("Invalid GGUF alignment type")
            alignment, = read("I")
            if alignment < 8 or alignment > 65536 or alignment & (alignment - 1):
                raise ValueError("Invalid GGUF alignment")
        elif key == "split.count" and standalone:
            if typ not in (2, 4) or read("H" if typ == 2 else "I")[0] != 1:
                raise ValueError("Import the complete GGUF shard set from the Hub")
        else:
            start = stream.tell() if chat is not None else 0
            _skip_gguf_value(stream, typ, file_size=size)
            if chat is not None:
                chat.observe(stream, key, typ, start)
    spans: list[tuple[int, int]] = []
    names: set[str] = set()
    for _ in range(tensors):
        name = _read_gguf_string(stream, file_size=size)
        rank, = read("I")
        if not 1 <= rank <= 4 or not 1 <= len(name) <= 128 or name in names:
            raise ValueError("Invalid GGUF tensor directory")
        names.add(name)
        shape = read("Q" * rank)
        dtype, offset = read("IQ")
        if dtype not in _BLOCKS:
            raise ValueError("Unsupported GGUF tensor encoding")
        block, width = _BLOCKS[dtype]
        if not all(shape) or shape[0] % block or offset % alignment:
            raise ValueError("Invalid GGUF tensor shape or offset")
        spans.append((offset, offset + math.prod(shape) // block * width))
    remaining = size - ((stream.tell() + alignment - 1) // alignment) * alignment
    previous = 0
    for start, end in sorted(spans):
        if start < previous or end > remaining:
            raise ValueError("Overlapping or truncated GGUF tensor data")
        previous = end
    return parents


def _valid_repo(value: Any) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 128 and ".." not in value
            and all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", part) for part in value.split("/"))
            and value.count("/") <= 1)


def origin_summary(manifest: dict[str, Any]) -> dict[str, Any] | None:
    """Read v1 and legacy manifests; never treat local digests as Hub revisions.

    Full file inventory lives in manifest.files. Bound the library IPC projection so
    listing 100 large multi-part models does not exceed the workbench reply cap.
    """
    rows = []
    # Keep the first shard in the bounded preview regardless of Hub listing order.
    entries = (row for row in manifest["files"] if isinstance(row, dict) and isinstance(row.get("path"), str))
    for item in sorted(entries, key=lambda row: row["path"]):
        name, digest = item.get("path"), item.get("sha256")
        if (not isinstance(name, str) or not name.lower().endswith(".gguf")
                or len(name) > 512 or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
            continue
        try:
            external_relative_path(name)
        except ValueError:
            continue
        rows.append({"filename": redact_secret_text(name), "sha256": digest})
    if not rows:
        return None
    data = manifest.get("gguf_origin")
    repo, revision = manifest.get("repo_id"), manifest.get("revision")
    manual = isinstance(data, dict) and data.get("source") == "local"
    pinned = (not manual and _valid_repo(repo) and isinstance(revision, str)
              and bool(re.fullmatch("[0-9a-f]{40}", revision)))
    parents = data.get("base_models") if isinstance(data, dict) else []
    valid = [item for item in parents[:16] if _valid_repo(item)] if isinstance(parents, list) else []
    return {
        "source": "hub" if pinned else "unknown", "repo_id": redact_secret_text(repo) if pinned else None,
        "revision": revision if pinned else None, "base_models": [redact_secret_text(p) for p in valid[:4]],
        "files": rows[:2], "file_count": len(rows),
    }


_FileVersion = tuple[int, int, int, int, int, int]


def _file_version(info: os.stat_result) -> _FileVersion:
    # st_ino denotes the inode or Windows file index. A missing identity is
    # not evidence even when the model's size and timestamps are available.
    if not stat.S_ISREG(info.st_mode) or info.st_dev <= 0 or info.st_ino <= 0:
        raise ValueError("Cannot establish GGUF file identity")
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _named_file_version(path: Path) -> _FileVersion:
    with open_artifact_file(path) as stream:
        return _file_version(os.fstat(stream.fileno()))


def _measure_gguf(
    path: Path, *, standalone: bool, chat: ChatMetadata | None, require_identity: bool,
) -> tuple[int, str, list[str], _FileVersion | None]:
    with open_artifact_file(path) as stream:
        before = os.fstat(stream.fileno())
        observed = _file_version(before) if require_identity else None
        parents = _layout(stream, before.st_size, standalone=standalone, chat=chat)
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())
        if ((before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size)
                or (observed is not None and observed != _file_version(after))):
            raise ValueError("GGUF changed during verification")
        return before.st_size, digest, parents, observed


def inspect_gguf(
    path: Path, *, standalone: bool = False, chat: ChatMetadata | None = None,
) -> tuple[int, str, list[str]]:
    size, digest, parents, _ = _measure_gguf(path, standalone=standalone, chat=chat, require_identity=False)
    return size, digest, parents


def _read_manifest(directory: Path) -> bytes:
    with open_artifact_file(directory / "manifest.json") as stream:
        body = stream.read(16 * 1024**2 + 1)
    if len(body) > 16 * 1024**2:
        raise ValueError("Manifest too large")
    return body


def reuse_gguf(
    directory: Path, repo: str, revision: str, expected: dict[str, tuple[int, str | None]],
    *, check_chat: bool = False, manifest_snapshot: bytes | None = None,
) -> dict[str, Any] | None:
    """Only reuse exact selections. A changed local file requires a deliberate repair."""
    if not expected or not directory.exists():
        return None
    try:
        reject_link_ancestors(directory)
        body = _read_manifest(directory)
        # Explicit Verify already bound its ID to the bytes from the listing.
        if manifest_snapshot is not None and body != manifest_snapshot:
            raise ValueError("GGUF manifest changed")
        saved = json.loads(body)
        files = saved["files"]
        if (saved["kind"] != "model" or saved["repo_id"] != repo or saved["revision"] != revision
                or not isinstance(files, list) or len(files) != len(expected)
                or {entry["path"] for entry in files} != set(expected)):
            raise ValueError("Unexpected cached selection")
        total = 0
        chat = ChatMetadata() if check_chat and len(files) == 1 else None
        checked_digest = None
        measured: list[tuple[Path, _FileVersion]] = []
        for entry in files:
            name = entry["path"]
            wanted_size, wanted_digest = expected[name]
            path = contained_destination(directory, name)
            standalone = not gguf_shard_group(name)
            if manifest_snapshot is None:
                size, digest, _ = inspect_gguf(path, standalone=standalone, chat=chat)
            else:
                size, digest, _, version = _measure_gguf(
                    path, standalone=standalone, chat=chat, require_identity=True,
                )
                if version is None:
                    raise ValueError("Cannot establish GGUF file identity")
                measured.append((path, version))
            if (size != entry["size"] or digest != entry["sha256"]
                    or (wanted_size and size != wanted_size) or (wanted_digest and digest != wanted_digest)):
                raise ValueError("Cached GGUF digest or length mismatch")
            if chat is not None:
                checked_digest = digest
            total += size
        if total != saved["total_bytes"]:
            raise ValueError("Invalid combined size")
        report = assert_model_artifact_safe(directory)
        # Only emit fresh observations for an explicit verification; never persist them.
        saved.pop("chat_preflight", None)
        if check_chat:
            saved["chat_preflight"] = {
                "profile": PROFILE, "model_sha256": checked_digest,
                "result": chat.compare(checked_digest, total) if chat and checked_digest else "unsupported_shards",
            }
        # An explicit result describes the named objects at this checkpoint,
        # not that the files will remain unchanged after returning.
        for path, version in measured:
            if _named_file_version(path) != version:
                raise ValueError("GGUF changed during verification")
        if manifest_snapshot is not None and _read_manifest(directory) != manifest_snapshot:
            raise ValueError("GGUF manifest changed")
        return {**saved, "security_report": report, "local_dir": str(directory),
                "manifest_path": str(directory / "manifest.json"), "reused": True}
    except (ValueError, TypeError, OSError, KeyError, RecursionError) as exc:
        raise StudioError("DF618", "Cached GGUF is incomplete or changed; move it aside before retrying") from exc


def free_disk_bytes(path: Path) -> int | None:
    """Use the staging filesystem, not the Desktop process's current disk."""
    try:
        while not path.exists() and path != path.parent:
            path = path.parent
        reject_link_ancestors(path)
        return shutil.disk_usage(path).free
    except (OSError, ValueError):
        return None


def import_gguf(hf_dir: Path, source: Path) -> dict[str, Any]:
    """Snapshot only a user-selected regular file; never store its original absolute path."""
    from .huggingface import HF_MAX_FILE_BYTES

    try:
        name = external_relative_path(source.name).as_posix()
        if not source.is_absolute() or name != source.name or source.suffix.lower() != ".gguf" or gguf_shard_group(name):
            raise ValueError("Select one complete .gguf file")
        if source.lstat().st_size > HF_MAX_FILE_BYTES:
            raise ValueError("GGUF exceeds file limit")
        size, digest, parents = inspect_gguf(source, standalone=True)
        hf_dir.mkdir(parents=True, exist_ok=True)
        reject_link_ancestors(hf_dir)
        models = hf_dir / "models"
        models.mkdir(exist_ok=True)
        reject_link_ancestors(models)
        lock_dir = hf_dir / ".locks"
        lock_dir.mkdir(exist_ok=True)
        reject_link_ancestors(lock_dir)
        folder = models / f"local-{digest}"
        with LocalFileLock(lock_dir / f"local-{digest}.lock", timeout=120):
            # Same bytes with another filename can reuse the first immutable snapshot.
            if folder.exists():
                reject_link_ancestors(folder)
                candidates = [entry.name for entry in folder.iterdir() if entry.suffix.lower() == ".gguf"]
                if len(candidates) != 1:
                    raise ValueError("Incomplete local copy")
                reused = reuse_gguf(folder, "", "", {candidates[0]: (size, digest)})
                if reused:
                    return reused
            if shutil.disk_usage(models).free < size:
                raise StudioError("DF618", "Insufficient free space to import GGUF")
            staging = Path(tempfile.mkdtemp(prefix=".local-", dir=hf_dir))
            try:
                target = staging / name
                copied = hashlib.sha256()
                with open_artifact_file(source) as stream, target.open("xb") as output:
                    remaining = size
                    while remaining:
                        chunk = stream.read(min(remaining, 1024**2))
                        if not chunk:
                            raise ValueError("Truncated source file")
                        copied.update(chunk)
                        output.write(chunk)
                        remaining -= len(chunk)
                    if stream.read(1) or copied.hexdigest() != digest:
                        raise ValueError("Source changed")
                manifest = {
                    "kind": "model", "repo_id": "", "revision": "", "local_dir": str(folder),
                    "gguf_origin": {"version": 1, "source": "local", "base_models": parents},
                    "files": [{"path": name, "size": size, "sha256": digest}], "total_bytes": size,
                    "security_report": assert_model_artifact_safe(staging), "pulled_at": utc_now_iso(),
                }
                (staging / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                os.rename(staging, folder)
                return {**manifest, "manifest_path": str(folder / "manifest.json"), "reused": False}
            finally:
                shutil.rmtree(staging, ignore_errors=True)
    except (OSError, ValueError) as exc:
        raise StudioError("DF618", "Select a complete, supported single-file GGUF or check disk space") from exc
