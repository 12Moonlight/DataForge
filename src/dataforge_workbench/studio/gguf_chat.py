"""Offline comparison with one reviewed chat preset, never launch authorization.

Collect only bounded facts while the normal GGUF layout pass walks metadata.
Never execute templates or trust profile/compatibility hints from a manifest.
"""
from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from typing import BinaryIO


@dataclass(frozen=True)
class _Preset:
    model_sha256: str
    model_bytes: int
    template_sha256: str
    vocab: int
    merges: int


# Matches local_serving_v11.entrypoint.review_plan and that exact GGUF's
# embedded metadata. Do not infer other builds, quants or token tables.
PROFILE = "smollm2-135m-instruct-b13171-linux-cpu-v1"
REFERENCE = _Preset(
    model_sha256="2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d",
    model_bytes=105454432,
    template_sha256="872be49dbb638044ad01b60388f48d469ff2980e5f0dccdc22ec907db54d0788",
    vocab=49152, merges=48900,
)
_ARCH = "general.architecture"
_TOKENIZER = ("tokenizer.ggml.model", "tokenizer.ggml.pre", "tokenizer.ggml.tokens", "tokenizer.ggml.merges")
_TEMPLATE = "tokenizer.chat_template"


class ChatMetadata:
    """One verified file. Missing, mistyped, empty and repeated keys are unknown."""

    def __init__(self) -> None:
        self.version = 0
        self.values: dict[str, str | int | None] = {}

    def observe(self, stream: BinaryIO, key: str, typ: int, start: int) -> None:
        # Called *after* _skip_gguf_value has checked size, types and array limits.
        if key not in (_ARCH, *_TOKENIZER, _TEMPLATE):
            return
        if key in self.values:
            self.values[key] = None
            return
        self.values[key] = None
        end = stream.tell()
        try:
            if key in _TOKENIZER[2:]:
                if typ == 9:  # GGUF array of strings; no raw tokens are retained.
                    stream.seek(start)
                    header = stream.read(12)
                    if len(header) == 12:
                        element, count = struct.unpack("<IQ", header)
                        if element == 8 and count:
                            self.values[key] = count
                return
            size = end - start - 8  # exclude the GGUF string length
            if typ != 8 or not 0 < size <= 256 * 1024:
                return
            stream.seek(start + 8)
            raw = stream.read(size)
            if len(raw) == size and (text := raw.decode("utf-8")).strip():
                self.values[key] = hashlib.sha256(raw).hexdigest() if key == _TEMPLATE else text
        except UnicodeDecodeError:
            pass
        finally:
            stream.seek(end)

    def compare(self, digest: str, size: int) -> str:
        if self.version != 3:
            return "unsupported_version"
        for reason, keys, expected in (
            ("architecture", (_ARCH,), ("llama",)),
            ("tokenizer", _TOKENIZER, ("gpt2", "smollm", REFERENCE.vocab, REFERENCE.merges)),
            ("template", (_TEMPLATE,), (REFERENCE.template_sha256,)),
        ):
            values = tuple(self.values.get(key) for key in keys)
            if None in values:
                return "unknown_" + reason
            if values != expected:
                return "unsupported_" + reason
        # Counts and template digest alone cannot validate arbitrary vocabularies.
        if digest != REFERENCE.model_sha256 or size != REFERENCE.model_bytes:
            return "unknown_artifact"
        return "compatible"
