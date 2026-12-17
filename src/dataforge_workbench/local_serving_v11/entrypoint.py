"""Opt-in Linux CPU chat review, not a launcher or a run authorization.

The trusted runner owns the pre-existing worker, immutable ticket/commit pins
and independent load/idle evidence. No environment, CLI or fallback backend.
A normal terminal proof is not a native cancellation-applied proof.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re

from .linux_host import Authority, LinuxHost, Receipt
from .owner import Binding, Owner, Plan, Unavailable
from .server import LocalServer


REVIEW_BASE = "0b1c671700224edc86bb77911c7f93d2fbd3e252"
# Public upstream Git revision for HuggingFaceTB/SmolLM2-135M-Instruct.
SMOLLM_UPSTREAM_REVISION = "12fd25f77366fa6b3b4b768ec3050bf629380bac"


def review_plan(*, config_sha256: str) -> Plan:
    """Static pins. The caller must independently approve the expected config
    digest and verify observed effective settings; there is no example default.
    """
    plan = Plan(
        model_sha256="2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d",
        model_bytes=105454432,
        template_sha256="872be49dbb638044ad01b60388f48d469ff2980e5f0dccdc22ec907db54d0788",
        template_bytes=368,
        tokenizer_source=SMOLLM_UPSTREAM_REVISION,
        revision="f0a2b81d63eb57be0e90e82e327e03a7fc66a7dc",
        quant="Q4_K_M",
        runtime_build="b13171",
        runtime_commit="88405c1afe4557e6e90e078650d94d61a3a568aa",
        archive_sha256="9dfd06783e12d2d03db426fa77497f380acea847b8b3ce1c24b9d6b11b401e9b",
        manifest_members=19,
        manifest_sha256="c2efd9d9bd47074b2bcb328c6a033039950905617c65a86547c8f3c16e1096e8",
        executable_sha256="cadf98b72412985bf5504a512f158d7e422a14db81c07c1d14e0b55b8de81527",
        config_sha256=config_sha256,
        platform="linux", arch="x86_64", adapter="none", backend="cpu",
        context=512, threads=2, slots=1, gpu_layers=0, bind="127.0.0.1", offline=True,
    )
    if (type(config_sha256) is not str or not re.fullmatch("[0-9a-f]{64}", config_sha256)
            or config_sha256 in {"0" * 64, plan.model_sha256, plan.template_sha256,
                                plan.archive_sha256, plan.manifest_sha256, plan.executable_sha256}):
        raise Unavailable()
    return plan


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class ReviewSession:
    """Runner-only object. Issue a separate transient key for each client."""

    owner: Owner
    _server: LocalServer

    @property
    def base_url(self) -> str | None:
        return self._server.base_url

    @property
    def model_id(self) -> str | None:
        current = self.owner.discover()
        return current[0] if current else None

    def issue_key(self) -> str:
        return self._server.issue_key()

    def revoke(self, token: str) -> bool:
        return self._server.revoke(token)

    def copy_connection_profile(self, write_text):
        """Copy one profile to a trusted local sink; return only its revoke handle."""
        return self._server.copy_connection_profile(write_text)

    def revoke_connection_profile(self, ticket) -> bool:
        return self._server.revoke_connection_profile(ticket)

    async def stop_http(self) -> bool:
        """HTTP only. Application Quit is a separate explicit owner operation."""
        return await self._server.stop()


async def open_review(*, binding: Binding, receipt: Receipt, authority: Authority,
                      config_sha256: str, enable_http: bool = False) -> ReviewSession:
    """Call once on the trusted host loop for an exclusively assigned load.

    Host authority and receipt never come from the client or an HTTP header.
    Keep the loop alive through stop_http(), even when a waiter is cancelled.
    """
    if (enable_http is not True or type(binding) is not Binding or type(receipt) is not Receipt
            or authority is None):
        raise Unavailable()
    plan = review_plan(config_sha256=config_sha256)
    try:
        host = await LinuxHost.prepare(binding, plan, receipt, authority)
        owner = Owner(binding, plan, host)
        expected = ("df-" + plan.model_sha256, receipt.loaded_at)
        if owner.discover() != expected:
            raise Unavailable()
        if type(host) is LinuxHost:
            host._bind_review_owner(owner)
    except Exception:
        raise Unavailable() from None

    server = LocalServer(owner)
    try:
        await server.start()
        if (owner.discover() != expected
                or server.base_url == f"http://127.0.0.1:{receipt.port}/v1"):
            raise Unavailable()
        return ReviewSession(owner, server)
    except asyncio.CancelledError:
        await server.stop()
        raise
    except Exception:
        if not await server.stop():
            raise RuntimeError("HTTP cleanup unconfirmed") from None
        raise Unavailable() from None
