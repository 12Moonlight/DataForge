"""Pure-stdlib Isolated External Runner Protocol v1 (JSONL <= 1 MiB, pointer-first)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .models import StudioError

RUNNER_PROTOCOL_VERSION = "dataforge.runner.v1"
MAX_IPC_FRAME_BYTES = 1024 * 1024  # 1 MiB hard ceiling matching desktop/plugins IPC.
SOFT_IPC_FRAME_BYTES = 768 * 1024  # 768 KiB recommended payload ceiling.
MAX_INLINE_BASE64_CHARS = 16 * 1024

VALID_RUNNER_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "job.start",
        "job.log",
        "job.metric",
        "job.checkpoint",
        "job.artifact",
        "job.cancel",
        "job.done",
        "job.error",
    }
)

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_BASE64_LIKE_KEY_TOKENS = ("base64", "b64", "image_bytes", "audio_bytes", "raw_blob")


def validate_pointer_payload(payload: Mapping[str, Any]) -> None:
    """Reject large inline blobs and enforce pointer-first uri/sha256/byte_size metadata."""
    for key, value in payload.items():
        lowered = key.lower()
        if isinstance(value, str) and any(tok in lowered for tok in _BASE64_LIKE_KEY_TOKENS):
            if len(value) > MAX_INLINE_BASE64_CHARS:
                raise StudioError(
                    "DF618",
                    f"Inline blob field '{key}' ({len(value)} chars) exceeds pointer-first limit "
                    f"({MAX_INLINE_BASE64_CHARS} chars); stage on disk and pass uri/sha256/byte_size",
                )
        if key == "artifact_pointer":
            if not isinstance(value, Mapping):
                raise StudioError("DF618", "artifact_pointer must be a mapping")
            uri = value.get("uri")
            sha256 = value.get("sha256")
            byte_size = value.get("byte_size")
            if not isinstance(uri, str) or not uri.strip():
                raise StudioError("DF618", "artifact_pointer.uri must be a non-empty string")
            if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
                raise StudioError("DF618", "artifact_pointer.sha256 must match sha256:<64 lowercase hex>")
            if isinstance(byte_size, bool) or not isinstance(byte_size, int) or byte_size < 0:
                raise StudioError("DF618", "artifact_pointer.byte_size must be a non-negative integer")


def encode_jsonl_frame(
    event_type: str,
    payload: Mapping[str, Any],
    *,
    job_id: str | None = None,
) -> bytes:
    """Encode a compact UTF-8 JSONL frame enforcing <= 1 MiB and strict finite JSON."""
    if event_type not in VALID_RUNNER_EVENT_TYPES:
        raise StudioError("DF618", f"Unsupported runner event type: {event_type!r}")
    if not isinstance(payload, Mapping):
        raise StudioError("DF618", "Runner frame payload must be a mapping")
    validate_pointer_payload(payload)

    envelope: dict[str, Any] = {
        "protocol": RUNNER_PROTOCOL_VERSION,
        "type": event_type,
        "payload": dict(payload),
    }
    if job_id is not None:
        envelope["job_id"] = job_id

    try:
        raw = json.dumps(
            envelope,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8") + b"\n"
    except (TypeError, ValueError) as exc:
        raise StudioError("DF618", f"Runner frame is not valid finite JSON: {exc}") from exc

    if len(raw) > MAX_IPC_FRAME_BYTES:
        raise StudioError(
            "DF618",
            f"Runner JSONL frame ({len(raw)} bytes) exceeds MAX_IPC_FRAME_BYTES ({MAX_IPC_FRAME_BYTES})",
        )
    return raw


def decode_jsonl_frame(raw_line: bytes | str) -> dict[str, Any]:
    """Decode one JSONL frame fail-closed, rejecting pollution, NaN/Inf, and oversized lines."""
    data = raw_line.encode("utf-8") if isinstance(raw_line, str) else raw_line
    if len(data) > MAX_IPC_FRAME_BYTES:
        raise StudioError(
            "DF618",
            f"Incoming runner frame ({len(data)} bytes) exceeds MAX_IPC_FRAME_BYTES ({MAX_IPC_FRAME_BYTES})",
        )
    text = data.decode("utf-8", errors="strict").strip()
    if not text or not text.startswith("{"):
        raise StudioError(
            "DF618",
            "Non-JSON stdout pollution detected on runner protocol channel",
        )

    def _reject_constant(token: str) -> Any:
        raise ValueError(f"Non-finite JSON constant rejected: {token}")

    try:
        parsed = json.loads(text, parse_constant=_reject_constant)
    except ValueError as exc:
        raise StudioError("DF618", f"Malformed runner JSONL frame: {exc}") from exc

    if not isinstance(parsed, dict):
        raise StudioError("DF618", "Runner JSONL frame must decode to a JSON object")
    if parsed.get("protocol") != RUNNER_PROTOCOL_VERSION:
        raise StudioError(
            "DF618",
            f"Unexpected runner protocol: {parsed.get('protocol')!r} (expected {RUNNER_PROTOCOL_VERSION!r})",
        )
    event_type = parsed.get("type")
    if not isinstance(event_type, str) or event_type not in VALID_RUNNER_EVENT_TYPES:
        raise StudioError("DF618", f"Invalid or missing runner event type: {event_type!r}")
    if not isinstance(parsed.get("payload"), dict):
        raise StudioError("DF618", "Runner JSONL frame 'payload' must be a JSON object")
    validate_pointer_payload(parsed["payload"])
    return parsed


def atomic_write_json(path: Path, data: Mapping[str, Any]) -> str:
    """Atomically write compact JSON via sibling temp file + os.replace and return sha256:<hex>."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(
        dict(data),
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8") + b"\n"
    digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return digest


def build_isolated_runner_env(
    base_env: Mapping[str, str],
    *,
    log_path: Path,
    allow_network: bool = False,
) -> dict[str, str]:
    """Construct a clean runner environment that silences stdout progress/log pollution."""
    env = dict(base_env)
    env["PYTHONUNBUFFERED"] = "1"
    env["TQDM_DISABLE"] = "1"
    env["TRANSFORMERS_VERBOSITY"] = "error"
    env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    env["USE_HUB_KERNELS"] = "NO"
    env["DATAFORGE_RUNNER_LOG_PATH"] = str(log_path)
    if not allow_network:
        env["HF_HUB_OFFLINE"] = "1"
        env["TRANSFORMERS_OFFLINE"] = "1"
        env["HF_DATASETS_OFFLINE"] = "1"
    else:
        env.pop("HF_HUB_OFFLINE", None)
        env.pop("TRANSFORMERS_OFFLINE", None)
        env.pop("HF_DATASETS_OFFLINE", None)
    return env
