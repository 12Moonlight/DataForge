"""Private, default-off Desktop R2 cancellation. No production issuer is installed.

Only a trusted in-process registrar may supply current(), never a renderer.
It must attest the explicit request, live document and exclusive registration
by identity, synchronously on the Owner loop. It must retire the intent before
Quit, replacement or expiry. No polling or IPC here.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import math
from threading import Event, Lock
from weakref import ReferenceType, WeakSet

from ._native_cancel import NativeCancel
from .desktop_cancel_handoff import CancelHandoff, _on
from .linux_host import LinuxHost
from .owner import Attempt, Cancel, Owner, _native_plan


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class CancelIntent:
    """A trusted local registration snapshot, not proof by itself."""
    owner: Owner
    host: LinuxHost
    attempt: Attempt
    view: object
    fence: object
    request: object
    exclusive: bool
    ever_published_http: bool
    _lost: Event = field(default_factory=Event, init=False)
    _gate: ReferenceType[CancelHandoff] | None = field(default=None, init=False)

    def retire(self) -> None:
        """A lost request cannot be re-authorized by a stale callback."""
        with _LOCK:
            self._lost.set()
            gate = self._gate() if self._gate is not None else None
        if gate is not None:
            gate.retire(view=self.view, fence=self.fence)


_LOCK = Lock()
_CLAIMED: WeakSet[Attempt] = WeakSet()


def _eligible(row, clock, cutoff, native):
    owner, host, attempt = row.owner, row.host, row.attempt
    now = clock()
    return (math.isfinite(now) and now < min(cutoff, owner._deadline, owner._total)
            and owner._clock is clock and _on(host._loop)
            and owner._host is host and owner._plan is host._plan and _native_plan(owner._plan)
            and owner._binding is attempt.binding and host._binding is attempt.binding
            and owner._active is attempt and host._active is attempt
            and owner._enabled and not owner._inside and not owner._closing and not owner._failed
            and owner._nonblank and owner._reason is None and owner._cancel is None
            and host._ready and host._native_used and host._native is native
            and type(native) is NativeCancel and native._binding is attempt.binding
            and native._attempt is attempt and native._lease is not None
            and native._ticket is None and not native._failed and not row._lost.is_set())


def issue_cancel(intent: CancelIntent, *, current: Callable[[], CancelIntent | None],
                 enabled: bool = False) -> CancelHandoff | None:
    """Submit once. A handoff is not acknowledgement; None is never retry permission."""
    if enabled is not True or type(intent) is not CancelIntent or not callable(current):
        return None
    owner, host, turn = intent.owner, intent.host, intent.attempt
    handles = intent.view, intent.fence, intent.request
    if (type(owner) is not Owner or type(host) is not LinuxHost or type(turn) is not Attempt
            or intent.exclusive is not True or intent.ever_published_http is not False
            or not all(type(h) is object for h in handles) or len(set(handles)) != 3
            or not host._ready or not _on(host._loop)
            or owner._active is not turn or host._active is not turn):
        return None

    # Spend before calling out, including on re-entry, denial or ambiguous send.
    with _LOCK:
        if turn in _CLAIMED:
            return None
        _CLAIMED.add(turn)
    try:
        native = host._native
        clock, cutoff = owner._clock, min(owner._deadline, owner._total)
        if not _eligible(intent, clock, cutoff, native) or current() is not intent:
            return None
        # Revalidate after the registrar: even a real HTTP cancel in that
        # callback must not be adopted. No await between this check and issue.
        if not _eligible(intent, clock, cutoff, native):
            return None
        owner.cancel(turn)
        ticket = owner._cancel
        if (type(ticket) is not Cancel or ticket.attempt is not turn
                or host._native is not native or native._ticket is not ticket
                or intent._lost.is_set()):
            return None

        def attest(view, fence, request, cancel):
            return (view is intent.view and fence is intent.fence and request is intent.request
                    and cancel is ticket and not intent._lost.is_set()
                    and current() is intent and not intent._lost.is_set())

        gate = CancelHandoff.bind(owner=owner, host=host, cancel=ticket,
                                  view=intent.view, fence=intent.fence, request=intent.request,
                                  attest=attest, enabled=True)
        if gate is None:
            return None
        # Serialize publication with loss. Never extend the lifetime of the gate.
        with _LOCK:
            if intent._lost.is_set():
                return None
            object.__setattr__(intent, "_gate", ReferenceType(gate))
        return gate
    except (Exception, asyncio.CancelledError):
        return None
