"""Private default-off constructor for the native stock pilot's #33 intake.

The A supervisor passes the original one-use callback and calls prepare once.
The native caller owns publication, no-poll revocation, and the actual fence.
Neither the intake nor its existence is a producer, attachment, or Ready.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from threading import Lock
from weakref import ReferenceType, ref

from .desktop_lease_intake import DesktopLeaseIntake, TakeOffer
from .entrypoint import review_plan


class StockProducerFactory:
    """Capture exact B scope, then construct one A-compatible intake."""

    def __init__(self, *, origin_loop: asyncio.AbstractEventLoop, view: object, fence: object,
                 config_sha256: str, current: Callable[[], bool] | None = None,
                 enabled: bool = False):
        self._loop, self._view, self._fence = origin_loop, view, fence
        self._config, self._current, self._enabled = config_sha256, current, enabled
        self._lock = Lock()
        self._spent = self._lost = False
        self._pending: tuple[ReferenceType[DesktopLeaseIntake], object] | None = None

    def _exact(self, view, fence) -> bool:
        return (view is self._view and fence is self._fence and type(view) is object
                and type(fence) is object and view is not fence)

    def invalidate(self, *, view: object, fence: object) -> bool:
        """Latch this exact local loss from any thread without an Owner call.

        The native source fences publication and independently wakes A. A
        still owns worker cleanup and the lifetime loss observer.
        """
        if not self._exact(view, fence):
            return False
        with self._lock:
            self._lost = True
            pending, self._pending = self._pending, None
        if pending is not None:
            weak_intake, offer_ref = pending
            intake = weak_intake()
            if intake is not None:
                intake.retire_pending(offer_ref, view=view, fence=fence)
        return True

    def __call__(self, *, offer_ref: object, origin_loop: asyncio.AbstractEventLoop,
                 view: object, fence: object, config_sha256: str,
                 take_offer: TakeOffer) -> DesktopLeaseIntake | None:
        """A's StockIntakeFactory ABI. The original A callback is not wrapped."""
        if (self._enabled is not True or not callable(self._current) or not callable(take_offer)
                or origin_loop is not self._loop or not self._exact(view, fence)
                or type(offer_ref) is not object or offer_ref is view or offer_ref is fence
                or type(config_sha256) is not str or type(self._config) is not str
                or config_sha256 != self._config):
            return None
        try:
            if asyncio.get_running_loop() is not self._loop:
                return None
            review_plan(config_sha256=self._config)
        except (Exception, asyncio.CancelledError):
            return None
        with self._lock:
            if self._spent or self._lost:
                return None
            self._spent = True
        issued = False
        try:
            # A checks intake._take by identity. A alone allows its original
            # closure to be used during prepare and spends it before current().
            intake = DesktopLeaseIntake(offer_ref=offer_ref, origin_loop=origin_loop,
                                        view=view, fence=fence, config_sha256=self._config,
                                        take_offer=take_offer, enabled=True)
            with self._lock:
                if self._lost:
                    return None
                self._pending = (ref(intake), offer_ref)
            if self._current() is not True:
                return None
            with self._lock:
                issued = not self._lost
            return intake if issued else None
        except (Exception, asyncio.CancelledError):
            return None
        finally:
            if not issued:
                self.invalidate(view=view, fence=fence)
