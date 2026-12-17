"""Offline consistency check for normalized DF-031 client evidence.

This is not a Hermes configuration parser, a network probe, or evidence that
a client version is supported. An independently trusted observer supplies the
effective configuration, host model hash and scoped network record. No I/O.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal

_MAX_INT = (1 << 63) - 1


@dataclass(frozen=True, slots=True)
class Scope:
    run_id: str
    client_instance: str
    listener_id: str
    generation: int


@dataclass(frozen=True, slots=True)
class Plan:
    scope: Scope
    port: int
    model_sha256: str
    client_version: str | None  # Independently pinned; None never yields PASS.


@dataclass(frozen=True, slots=True)
class Config:
    scope: Scope
    effective_base_url: str
    observed_client_version: str | None
    remote_fallback_disabled: bool | None


@dataclass(frozen=True, slots=True)
class Network:
    scope: Scope
    observed_from_ns: int
    observed_through_ns: int
    blocked_non_loopback: bool | None
    non_loopback_attempts: int | None
    complete: bool  # Continuous coverage for the whole discovery/reply interval.
    client_tree_covered: bool | None
    host_runtime_tree_covered: bool | None  # Desktop host, sidecar, worker and descendants.


@dataclass(frozen=True, slots=True)
class Text:
    scope: Scope
    started_ns: int  # Before model discovery.
    finished_ns: int  # After the reply and stream end (if streaming).
    discovery_model_ids: tuple[str, ...]
    response_model_id: str
    observed_loaded_model_sha256: str | None
    desktop_chat_closed: bool | None
    reply_nonempty: bool
    terminal: Literal["stop", "length", "error"]


@dataclass(frozen=True, slots=True)
class Result:
    status: Literal["PASS", "HOLD", "REJECT"]
    reason: str


def _number(value, low=0, high=_MAX_INT):
    return type(value) is int and low <= value <= high


def _token(value, limit=64):
    return (type(value) is str and 0 < len(value) <= limit
            and re.fullmatch(r"[A-Za-z0-9_.+-]+", value) is not None)


def _scope(value):
    return (type(value) is Scope and _token(value.run_id) and _token(value.client_instance)
            and _token(value.listener_id) and _number(value.generation, 1))


def _sha(value):
    return (type(value) is str and len(value) == 64
            and re.fullmatch(r"[a-f0-9]+", value) is not None)


def _optional_bool(value):
    return value is None or type(value) is bool


def check_text_setup(plan: Plan, *, config: Config | None = None,
                     network: Network | None = None, text: Text | None = None) -> Result:
    """Do not use a text PASS as a tool, package, or release acceptance receipt."""
    if (type(plan) is not Plan or not _scope(plan.scope) or not _number(plan.port, 1, 65535)
            or not _sha(plan.model_sha256)
            or (plan.client_version is not None and not _token(plan.client_version, 128))):
        return Result("REJECT", "invalid_plan")
    if config is not None:
        if (type(config) is not Config or not _scope(config.scope)
                or type(config.effective_base_url) is not str
                or not _optional_bool(config.remote_fallback_disabled)
                or (config.observed_client_version is not None
                    and not _token(config.observed_client_version, 128))):
            return Result("REJECT", "invalid_config_receipt")
        if config.scope != plan.scope:
            return Result("REJECT", "scope_mismatch")
        if config.effective_base_url != f"http://127.0.0.1:{plan.port}/v1":
            return Result("REJECT", "unexpected_endpoint")
        if config.remote_fallback_disabled is False:
            return Result("REJECT", "fallback_enabled")
        if (plan.client_version is not None and config.observed_client_version is not None
                and config.observed_client_version != plan.client_version):
            return Result("REJECT", "client_version_mismatch")
    if network is not None:
        if (type(network) is not Network or not _scope(network.scope)
                or not _number(network.observed_from_ns) or not _number(network.observed_through_ns)
                or network.observed_from_ns >= network.observed_through_ns
                or not _optional_bool(network.blocked_non_loopback) or type(network.complete) is not bool
                or not _optional_bool(network.client_tree_covered)
                or not _optional_bool(network.host_runtime_tree_covered)
                or (network.non_loopback_attempts is not None
                    and not _number(network.non_loopback_attempts))):
            return Result("REJECT", "invalid_network_receipt")
        if network.scope != plan.scope:
            return Result("REJECT", "scope_mismatch")
        if network.blocked_non_loopback is False or (
                network.non_loopback_attempts is not None and network.non_loopback_attempts > 0):
            return Result("REJECT", "non_loopback_not_excluded")
    if text is not None:
        if (type(text) is not Text or not _scope(text.scope)
                or not _number(text.started_ns) or not _number(text.finished_ns)
                or text.started_ns >= text.finished_ns or type(text.discovery_model_ids) is not tuple
                or len(text.discovery_model_ids) != 1 or not _token(text.discovery_model_ids[0], 67)
                or not _token(text.response_model_id, 67) or not _optional_bool(text.desktop_chat_closed)
                or type(text.reply_nonempty) is not bool or type(text.terminal) is not str
                or text.terminal not in {"stop", "length", "error"}
                or (text.observed_loaded_model_sha256 is not None
                    and not _sha(text.observed_loaded_model_sha256))):
            return Result("REJECT", "invalid_text_receipt")
        if text.scope != plan.scope:
            return Result("REJECT", "scope_mismatch")
        model = "df-" + plan.model_sha256
        if (text.discovery_model_ids != (model,) or text.response_model_id != model
                or (text.observed_loaded_model_sha256 is not None
                    and text.observed_loaded_model_sha256 != plan.model_sha256)):
            return Result("REJECT", "model_mismatch")
        if text.desktop_chat_closed is False:
            return Result("REJECT", "desktop_chat_open")
        if not text.reply_nonempty or text.terminal != "stop":
            return Result("REJECT", "text_not_complete")
    if config is None or network is None or text is None:
        return Result("HOLD", "missing_evidence")
    if plan.client_version is None or config.observed_client_version is None:
        return Result("HOLD", "client_version_unverified")
    if config.remote_fallback_disabled is not True:
        return Result("HOLD", "fallback_state_unverified")
    if (network.blocked_non_loopback is not True or network.non_loopback_attempts is None
            or not network.complete or network.client_tree_covered is not True
            or network.host_runtime_tree_covered is not True or network.observed_from_ns > text.started_ns
            or network.observed_through_ns < text.finished_ns):
        return Result("HOLD", "network_window_unproven")
    if text.observed_loaded_model_sha256 is None or text.desktop_chat_closed is None:
        return Result("HOLD", "host_model_or_chat_state_unverified")
    return Result("PASS", "consistent_offline_text_receipt")
