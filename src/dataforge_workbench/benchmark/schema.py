"""Immutable workload shared by all engines in a comparison."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

from ..impact import MAX_SAMPLES
from ..studio.runtime_telemetry import RequestedRuntime

DEFAULT_ENDPOINT = "http://127.0.0.1:8080/v1/chat/completions"


def endpoint_target(endpoint: str):
    url = urlsplit(endpoint)
    host = "127.0.0.1" if url.hostname == "localhost" else url.hostname
    if (
        url.scheme != "http"
        or not host
        or "%" in host
        or not ipaddress.ip_address(host).is_loopback
        or url.username is not None
        or url.query
        or url.fragment
        or url.port == 0
    ):
        raise ValueError("Expected a loopback HTTP endpoint")
    path = url.path.rstrip("/")
    if path in ("", "/v1"):
        path = "/v1/chat/completions"
    return host, url.port or 80, path


@dataclass(frozen=True)
class BenchmarkSpec:
    """Each repetition runs the entire prompt sequence once in input order."""

    model_id: str
    prompts: tuple[str, ...]
    model_sha256: str | None = None
    cold_runs: int = 1
    warm_runs: int = 0
    endpoint: str | Callable[[dict], dict] = DEFAULT_ENDPOINT
    requested_runtime: RequestedRuntime | None = None
    baseline_engine_label: str | None = None
    api_key: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if not isinstance(self.model_id, str) or not self.model_id.strip():
            raise ValueError("Missing model ID")
        if (
            not isinstance(self.prompts, (tuple, list))
            or not self.prompts
            or not all(isinstance(p, str) and p.strip() for p in self.prompts)
        ):
            raise ValueError("Expected a nonempty list of prompts")
        object.__setattr__(self, "prompts", tuple(self.prompts))
        if (
            type(self.cold_runs) is not int
            or self.cold_runs < 1
            or type(self.warm_runs) is not int
            or self.warm_runs < 0
            or (self.cold_runs + self.warm_runs) * len(self.prompts) > MAX_SAMPLES
        ):
            raise ValueError("Invalid trial count")
        if not callable(self.endpoint):
            endpoint_target(self.endpoint)
        runtime = self.requested_runtime or RequestedRuntime(
            self.model_id, self.model_sha256
        )
        if (
            not isinstance(runtime, RequestedRuntime)
            or runtime.model_alias != self.model_id
        ):
            raise ValueError("Inconsistent runtime request")
        digest = (
            self.model_sha256 if self.model_sha256 is not None else runtime.gguf_sha256
        )
        if digest is not None and (
            not isinstance(digest, str)
            or not re.fullmatch("[0-9a-f]{64}", digest)
            or runtime.gguf_sha256 not in (None, digest)
        ):
            raise ValueError("Invalid or conflicting model SHA-256")
        object.__setattr__(self, "model_sha256", digest)
        object.__setattr__(
            self, "requested_runtime", replace(runtime, gguf_sha256=digest)
        )
        if (
            self.baseline_engine_label is not None
            and not self.baseline_engine_label.strip()
        ):
            raise ValueError("Missing baseline label")
        if self.api_key is not None:
            if not isinstance(self.api_key, str) or any(
                ch in self.api_key for ch in ("\r", "\n", "\0")
            ):
                raise ValueError("Invalid api_key")
            stripped = self.api_key.strip()
            object.__setattr__(self, "api_key", stripped or None)
