"""Private verification input for a separately signed selected-tool policy.

This compares expected, canonical bytes before a trusted signature check.
It does not check signatures, authenticate an installed Owner, approve a
worker, or grant an attempt. Build and installed-file evidence is not policy.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import math

from ._tool_provider import ToolProfile, _COMMIT, _tool_schema
from ._tool_wire import ToolDeclaration
from .linux_host import LinuxHost, Receipt
from .owner import Attempt, Owner, _binding, _hex, _plan


_POLICY_DOMAIN = b"dataforge.desktop.selected-tool-policy.v1\0"
_LIMIT = 8192


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _PolicyScope:
    """Same-turn host expectations only, never signed or issued proof."""

    owner: Owner
    host: LinuxHost
    receipt: Receipt
    authority: object
    pins: object
    profile: ToolProfile
    attempt: Attempt
    declaration: ToolDeclaration
    distribution_build_sha: str
    loop: asyncio.AbstractEventLoop
    cutoff: float


def _live(expected, owner, attempt):
    p, h, loop = expected.profile, expected.host, expected.loop
    return (
        asyncio.get_running_loop() is loop and loop.time() < expected.cutoff
        and owner is expected.owner and attempt is expected.attempt
        and type(owner) is Owner and type(attempt) is Attempt and type(h) is LinuxHost
        and owner._enabled and not owner._closing and not owner._failed
        and h._ready and h._native is None and not h._native_used
        and h is owner._host and h._loop is loop and h._binding is owner._binding
        and type(expected.receipt) is Receipt and h._receipt is expected.receipt
        and h._authority is expected.authority and expected.authority is not None
        and h._pins is expected.pins and expected.pins is not None
        and p.binding is h._binding and attempt.binding is p.binding
        and h._plan is owner._plan and p.plan is h._plan
    )


def _declaration(decl):
    if (type(decl) is not ToolDeclaration or type(decl.name) is not str
            or type(decl.arguments) is not tuple or len(decl.arguments) > 8
            or not all(type(row) is tuple and len(row) == 3 and type(row[0]) is str
                       and type(row[1]) is int and type(row[2]) is int for row in decl.arguments)):
        raise ValueError
    wire = _tool_schema(decl)
    if ToolDeclaration.from_wire(wire) != decl:
        raise ValueError
    return wire


def _expected_bytes(scope):
    p, plan, receipt = scope.profile, scope.profile.plan, scope.host._receipt
    if (not _binding(p.binding) or not _plan(plan)
            or plan.runtime_build != "b13171" or plan.runtime_commit != _COMMIT
            or not _hex(scope.distribution_build_sha, 40)
            or not _hex(p.tool_template_sha256)
            or type(p.loaded_at) is not int or not 0 < p.loaded_at < 2**53
            or not _hex(p.receipt_sha256) or type(p.upstream_model) is not str
            or receipt.receipt_sha256 != p.receipt_sha256 or receipt.loaded_at != p.loaded_at
            or receipt.model_alias != p.upstream_model):
        raise ValueError
    # The stable installed build and measured load pins are different facts.
    # No ephemeral identity, key, receipt, deadline or request body is signed
    # by the offline policy. The live Owner gate below is still mandatory.
    fields = {
        "distribution_build_sha": scope.distribution_build_sha,
        "runtime": {
            "build": plan.runtime_build, "commit": plan.runtime_commit,
            "archive_sha256": plan.archive_sha256, "members_sha256": plan.manifest_sha256,
            "executable_sha256": plan.executable_sha256, "model_sha256": plan.model_sha256,
            "effective_config_sha256": plan.config_sha256,
            "chat_template_sha256": plan.template_sha256,
            "effective_tool_template_sha256": p.tool_template_sha256,
        },
        "policy": {"transport": "ipv4-loopback", "remote_fallback": False,
                   "execution": "client-only", "parallel": False},
        "tools": _declaration(scope.declaration),
    }
    return _POLICY_DOMAIN + json.dumps(fields, sort_keys=True, ensure_ascii=True,
                                     separators=(",", ":")).encode("ascii") + b"\n"


def _policy_signature_input(message, *, expected, owner, attempt):
    """Return these original bytes to a future trusted verifier, or None.

    No parser-shaped data can select a verification key, renew the request
    cutoff, replace its Owner, or admit it. Even matching bytes are not proof.
    The real verifier must recheck current scope and deadline after the
    signature check, then separately obtain actual native admission.
    """
    try:
        if (type(message) is not bytes or not 0 < len(message) <= _LIMIT
                or type(expected) is not _PolicyScope
                or type(expected.profile) is not ToolProfile
                or type(expected.cutoff) is not float or not math.isfinite(expected.cutoff)
                or not _live(expected, owner, attempt)):
            return None
        if message == _expected_bytes(expected) and _live(expected, owner, attempt):
            return message
    except (Exception, asyncio.CancelledError):
        pass
    return None
