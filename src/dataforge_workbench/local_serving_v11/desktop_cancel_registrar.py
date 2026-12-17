"""One private R2 registration at explicit request time. No production issuer.

Only trusted in-process composition may supply these two independent sources.
The first attests the original admission, the second the explicit user request.
Neither accepts an expected identity from this registrar. No HTTP, renderer,
snapshot, or bare active turn can confer authority. No route is registered.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from threading import Event, Lock
from typing import Protocol, TypeVar
from weakref import WeakSet, ref

from .desktop_cancel_handoff import CancelHandoff, _on
from .desktop_cancel_issue import CancelIntent, issue_cancel
from .desktop_pilot_producer import DesktopCreation, LaunchObservation, _load_matches
from .linux_host import LinuxHost
from .owner import Attempt, Binding, Owner, _native_plan


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class VerifiedTurn:
    launch: LaunchObservation
    attempt: Attempt


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class ExplicitCancel:
    turn: VerifiedTurn
    request: object


_T = TypeVar("_T", covariant=True)


class TrustedSource(Protocol[_T]):
    """Synchronous Owner-loop ledger, not a caller-provided authorization flag.

    Arm loss before returning the original record. Revoke natively and notify
    before replacement, expiry, HTTP publication, Quit or source loss, even
    without polling. Keep the exact record through authorized cleanup; never
    infer this historical association from Owner._active or a receipt.
    """

    def arm(self, notify: Callable[[], None]) -> _T | None: ...
    def current(self) -> _T | None: ...


class _Lifetime:
    def __init__(self):
        self.lost = Event()
        self.intent: CancelIntent | None = None

    def retire(self):
        self.lost.set()
        if self.intent is not None:
            self.intent.retire()


_LOCK = Lock()
_SPENT: WeakSet[Attempt] = WeakSet()


def _matched(owner, host, attempt, turn):
    if (type(turn) is not VerifiedTurn or turn.attempt is not attempt
            or type(turn.launch) is not LaunchObservation):
        return False
    row = turn.launch.creation
    if (type(row) is not DesktopCreation or row.owner is not owner
            or type(row.binding) is not Binding or row.binding is not attempt.binding
            or row.origin_loop is not host._loop or not _on(row.origin_loop)
            or type(row.route) is not str or row.route != "desktop-exclusive"
            or row.ever_published_http is not False or type(row.approved_snapshot) is not object
            or type(row.view) is not object or type(row.fence) is not object
            or len({row.view, row.fence, row.approved_snapshot}) != 3
            or not _load_matches(row, turn.launch, owner._plan)):
        return False
    load = turn.launch.load
    return (owner._host is host and owner._binding is host._binding is row.binding
            and owner._proof == (load.receipt_sha256, load.loaded_at))


def register_cancel(*, owner: Owner, admission: TrustedSource[VerifiedTurn] | None = None,
                    orders: TrustedSource[ExplicitCancel] | None = None,
                    enabled: bool = False) -> CancelHandoff | None:
    """Spend one registration. None never means 'resend'; the result is not an ACK."""
    if (enabled is not True or type(owner) is not Owner or admission is None
            or orders is None or orders is admission):
        return None
    host, attempt = owner._host, owner._active
    if (type(host) is not LinuxHost or not host._ready or not _on(host._loop)
            or type(attempt) is not Attempt or host._active is not attempt
            or not _native_plan(owner._plan) or owner._cancel is not None
            or not owner._nonblank or owner._reason is not None
            or owner._inside or owner._failed or owner._closing):
        return None
    with _LOCK:
        if attempt in _SPENT:
            return None
        _SPENT.add(attempt)

    lifetime = _Lifetime()
    handle = ref(lifetime)

    def revoke():
        # A retained loss hook must not keep the turn or its host alive.
        live = handle()
        if live is not None:
            live.retire()

    gate = None
    try:
        clock, cutoff = owner._clock, min(owner._deadline, owner._total)
        if not clock() < cutoff:
            return None
        turn = admission.arm(revoke)
        if lifetime.lost.is_set() or not _matched(owner, host, attempt, turn):
            return None
        row = turn.launch.creation
        order = orders.arm(revoke)
        b = row.binding
        if (lifetime.lost.is_set() or type(order) is not ExplicitCancel or order.turn is not turn
                or type(order.request) is not object
                or order.request in (row.view, row.fence, row.approved_snapshot,
                                     b.session, b.worker, b.process, b.listener)):
            return None
        intent = lifetime.intent = CancelIntent(
            owner, host, attempt, row.view, row.fence, order.request,
            exclusive=True, ever_published_http=row.ever_published_http,
        )

        def current():
            # A drained Owner has already cleared _active. Pin the original
            # admission for the read; only issue_cancel may send, once.
            if (not lifetime.lost.is_set() and admission.current() is turn
                    and not lifetime.lost.is_set() and orders.current() is order
                    and _matched(owner, host, attempt, turn) and not lifetime.lost.is_set()):
                return intent
            return None

        if (owner._clock is not clock or not clock() < cutoff or lifetime.lost.is_set()
                or min(owner._deadline, owner._total) > cutoff):
            return None
        gate = issue_cancel(intent, current=current, enabled=True)
        return gate if not lifetime.lost.is_set() else None
    except (Exception, asyncio.CancelledError):
        return None
    finally:
        if gate is None or lifetime.lost.is_set():
            lifetime.retire()
