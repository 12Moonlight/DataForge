"""Private, default-off Python intake for an already-owned Desktop stock lease.

Only a verified native composition root installs the host take capability.
There is no launcher, Authority implementation, Ready/attachment, or IPC here.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock

from .desktop_pilot_producer import DesktopAuthority, DesktopProducer
from .entrypoint import review_plan
from .owner import Binding, Owner

_MISSING = object()


@dataclass(frozen=True, eq=False, repr=False, slots=True)
class HostOfferedLease:
    """A's native supervisor supplies this retained record, never a wire DTO."""

    offer_ref: object
    origin_loop: asyncio.AbstractEventLoop
    owner: Owner
    binding: Binding
    view: object
    fence: object
    authority: DesktopAuthority


# A must atomically spend this exact offer, including an uncertain outcome.
# A retains the worker and cleanup duty; intake never assumes ownership.
TakeOffer = Callable[[object], HostOfferedLease | None]


class DesktopLeaseIntake:
    """Bridge one exact native offer to the merged DesktopProducer guard."""

    def __init__(self, *, offer_ref: object, origin_loop: asyncio.AbstractEventLoop,
                 view: object, fence: object, config_sha256: str,
                 take_offer: TakeOffer | None = None, enabled: bool = False):
        self._ref, self._loop, self._view, self._fence = offer_ref, origin_loop, view, fence
        self._config, self._take, self._enabled = config_sha256, take_offer, enabled
        self._lock = Lock()
        self._spent = self._lost = False

    def _matches(self, offer_ref, view, fence) -> bool:
        return (offer_ref is self._ref and view is self._view and fence is self._fence
                and all(type(x) is object for x in (offer_ref, view, fence))
                and len({offer_ref, view, fence}) == 3)

    def retire_pending(self, offer_ref: object, *, view: object, fence: object) -> bool:
        """Latch exact pending loss from any thread, without a host/Owner call.

        Native source loss separately closes the original Rust fence first and
        reaches the producer's own armed observer. This latch cannot replace
        either operation; after prepare the producer is governed by its observer.
        """
        if not self._matches(offer_ref, view, fence):
            return False
        with self._lock:
            self._lost = True
        return True

    def _pending_live(self) -> bool:
        with self._lock:
            return not self._lost

    def prepare(self, offer_ref: object, *, view: object, fence: object) -> DesktopProducer | None:
        """Return a provisional producer, never publish, start, or show Ready."""
        if (self._enabled is not True or not callable(self._take)
                or not self._matches(offer_ref, view, fence)):
            return None
        try:
            if asyncio.get_running_loop() is not self._loop:
                return None
            review_plan(config_sha256=self._config)  # reject bad pins before spending A's offer
        except (Exception, asyncio.CancelledError):
            return None
        with self._lock:
            if self._spent or self._lost:
                return None
            self._spent = True  # no retries, including callback exceptions and reentrancy
        try:
            lease = self._take(offer_ref)
            if (not self._pending_live() or type(lease) is not HostOfferedLease
                    or lease.offer_ref is not offer_ref or lease.origin_loop is not self._loop
                    or lease.view is not view or lease.fence is not fence
                    or type(lease.owner) is not Owner or type(lease.binding) is not Binding
                    or getattr(lease.owner, "_binding", _MISSING) is not lease.binding
                    or lease.authority is None):
                return None
            # A's existing arm_loss must refuse or replay a known loss inline.
            # Only DesktopProducer may arm the lifetime observer before proof.
            producer = DesktopProducer.open(owner=lease.owner, view=view, fence=fence,
                                            authority=lease.authority,
                                            config_sha256=self._config, enabled=True)
            if producer is not None and not self._pending_live():
                producer.retire(producer.grant, view=view, fence=fence)
                return None
            return producer
        except (Exception, asyncio.CancelledError):
            return None
