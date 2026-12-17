"""Correlate one signed tool-policy observation with the original Owner.

Only an installed native authority already bound to the exact reviewed host
can implement the private verifier facet. Stock does not provide it; there is
no registration, worker attempt admission or renderer/HTTP/CLI route here.
"""
from __future__ import annotations

import asyncio
from contextvars import Context
from dataclasses import dataclass
import hashlib

from ._tool_policy_manifest import _PolicyScope, _policy_signature_input

_SIGNATURE_MAX = 16 << 10


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ToolPolicyCheck:
    message: bytes
    signature: bytes
    signer: object
    cutoff: float


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ToolPolicyVerification:
    """Response of the pre-enrolled verifier, not a request DTO or lease."""

    check: _ToolPolicyCheck
    signer: object


class _InstalledToolPolicyAuthority:
    """Optional nominal facet of a genuine, previously admitted authority.

    Implementations must supply their independently enrolled policy signer
    and verify the original signed message off the Owner loop, under the
    original cutoff. Signer identity is per enrollment and never reused
    after revocation or rotation. Caller-provided keys/results are not accepted.
    """

    def _tool_policy_signer(self) -> object | None:
        return None

    async def _verify_selected_tool_policy(
        self, check: _ToolPolicyCheck,
    ) -> _ToolPolicyVerification | None:
        return None


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ObservedToolPolicy:
    """Exact private observation; cannot admit a tool or create a route."""

    _scope: _PolicyScope
    _signer: object
    _message_sha256: str


class _ToolPolicyBinding:
    """One consumption per binding on its Owner loop, not an admission."""

    __slots__ = ("_scope", "_used", "_verifier_task")

    def __init__(self, scope: _PolicyScope | None = None):
        self._scope = scope
        self._used = False
        self._verifier_task: asyncio.Task | None = None

    @staticmethod
    async def _run_verifier(authority, check):
        return await authority._verify_selected_tool_policy(check)

    def _verifier_settled(self, child):
        if self._verifier_task is child:
            self._verifier_task = None
        try:
            child.exception()  # late failures cannot become unobserved tasks or results
        except asyncio.CancelledError:
            pass

    async def verify(self, message: bytes, signature: bytes, *, owner, attempt) -> _ObservedToolPolicy | None:
        scope = self._scope
        child = None
        try:
            if (type(scope) is not _PolicyScope or asyncio.get_running_loop() is not scope.loop
                    or owner is not scope.owner or attempt is not scope.attempt or self._used):
                return None
            self._used = True  # before any native callback/reentrant coroutine
            task = asyncio.current_task()
            if (task is None or task.cancelling() or type(message) is not bytes or type(signature) is not bytes
                    or not 0 < len(signature) <= _SIGNATURE_MAX
                    or _policy_signature_input(message, expected=scope, owner=owner, attempt=attempt) is not message):
                return None

            # No verifier callback/key comes from the requester. The exact
            # scope already pinned this same authority on the original host.
            authority = scope.authority
            if not isinstance(authority, _InstalledToolPolicyAuthority):
                return None
            signer = authority._tool_policy_signer()
            if (type(signer) is not object or task.cancelling()
                    or _policy_signature_input(message, expected=scope, owner=owner, attempt=attempt) is not message):
                return None
            check = _ToolPolicyCheck(message, signature, signer, scope.cutoff)
            digest = hashlib.sha256(message).hexdigest()
            async with asyncio.timeout_at(scope.cutoff) as bound:
                if scope.loop.time() >= scope.cutoff:
                    return None
                work = self._run_verifier(authority, check)
                try:
                    child = scope.loop.create_task(work, context=Context())
                except BaseException:
                    work.close()
                    raise
                self._verifier_task = child
                child.add_done_callback(self._verifier_settled, context=Context())
                # Cancel the Owner wait independently. An adapter that catches
                # cancellation or uncancels its own task cannot clear ours.
                seen = await asyncio.shield(child)
            if (bound.expired() or task.cancelling() or type(seen) is not _ToolPolicyVerification
                    or seen.check is not check or seen.signer is not signer
                    or authority._tool_policy_signer() is not signer or task.cancelling()
                    or _policy_signature_input(message, expected=scope, owner=owner, attempt=attempt) is not message):
                return None
            return _ObservedToolPolicy(scope, signer, digest)
        except Exception:
            return None
        finally:
            if child is not None and not child.done():
                child.cancel()  # never wait for an adapter that suppresses cancellation
                # The spent binding owns it until the cleanup-only callback.
