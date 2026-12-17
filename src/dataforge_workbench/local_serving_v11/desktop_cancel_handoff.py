"""Private observation of one already-issued R2 cancellation, never an IPC grant.

Only a trusted registrar for an exclusive local turn can attest that this
specific Cancel came from this document's explicit request. An HTTP disconnect
can also cause Owner.cancel, so a native receipt alone is insufficient. The
registrar must revoke before shutdown, loss or replacement. No command,
polling, publication, retry or transport is installed by this module.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from enum import Enum, auto
import math
from threading import Lock
from weakref import WeakSet

from .linux_host import LinuxHost
from .owner import Attempt, Cancel, Idle, Owner, _native_plan


class Observation(Enum):
    """Local history only. Never serialize this value or the underlying Idle."""
    CLEANUP_OBSERVED = auto()


_PRIVATE = object()
_CLAIM = Lock()
_USED: WeakSet[Attempt] = WeakSet()


def _on(loop):
    try:
        task = asyncio.current_task()
        return asyncio.get_running_loop() is loop and (task is None or not task.cancelling())
    except RuntimeError:
        return False


class CancelHandoff:
    """Bind during the original dispatch, then inspect once after Owner settles.

    The nonblocking attestor checks the original document, fence, request and
    cancellation by identity, including any stricter native deadline. It is
    not supplied by a renderer. The ordinary Owner continues to drive cleanup.
    """

    def __init__(self, key, owner, host, cancel, view, fence, request, attest):
        if key is not _PRIVATE:
            raise TypeError("Use the private handoff")
        self._owner, self._host, self._cancel = owner, host, cancel
        self._view, self._fence, self._request = view, fence, request
        self._loop, self._attest = host._loop, attest
        self._clock, self._by = owner._clock, owner._cancel_by
        self._retired = self._spent = False
        self._lock = Lock()

    @classmethod
    def bind(cls, *, owner: Owner, host: LinuxHost, cancel: Cancel, view: object,
             fence: object, request: object, attest: Callable[[object, object, object, Cancel], bool],
             enabled: bool = False) -> CancelHandoff | None:
        handles = (view, fence, request)
        if (cls is not CancelHandoff or enabled is not True or type(owner) is not Owner
                or type(host) is not LinuxHost or type(cancel) is not Cancel
                or type(cancel.attempt) is not Attempt or not callable(attest)
                or not all(type(h) is object for h in handles) or len(set(handles)) != 3
                or not callable(getattr(LinuxHost, "take_cancel_idle", None))
                or not host._ready or not _on(host._loop) or not _native_plan(owner._plan)
                or host._plan is not owner._plan or host._binding is not cancel.attempt.binding
                or owner._host is not host or owner._binding is not cancel.attempt.binding
                or owner._active is not cancel.attempt or host._active is not cancel.attempt
                or owner._cancel is not cancel or not owner._nonblank or owner._reason is not None
                or getattr(owner, "_requested_cancel", False) is not True):
            return None
        # Claim before external checks: a failed/reentrant attestation may not
        # replace the grant and try to consume the same outcome again.
        with _CLAIM:
            if cancel.attempt in _USED:
                return None
            _USED.add(cancel.attempt)
        gate = cls(_PRIVATE, owner, host, cancel, view, fence, request, attest)
        if (gate._current() and owner._active is cancel.attempt and owner._cancel is cancel
                and host._active is cancel.attempt):
            return gate
        return None

    def _current(self):
        try:
            if not _on(self._loop) or not self._valid():
                return False
            if self._attest(self._view, self._fence, self._request, self._cancel) is not True:
                return False
            return self._valid() and _on(self._loop)
        except (Exception, asyncio.CancelledError):
            return False

    def _valid(self):
        owner, host, binding = self._owner, self._host, self._cancel.attempt.binding
        # The Owner cutoff is captured, not refreshed. The R2 marker and
        # original-reader deadlines remain solely the native host's checks.
        if (owner._clock is not self._clock or owner._cancel_by != self._by
                or not math.isfinite(self._by) or not self._clock() < self._by
                or owner._inside or owner._closing or owner._failed or not host._ready
                or host._loop is not self._loop or owner._binding is not binding
                or owner._plan is not host._plan or not _native_plan(owner._plan)
                or host._binding is not binding or owner._host is not host):
            return False
        with self._lock:
            return not self._retired

    def retire(self, *, view: object, fence: object) -> bool:
        """Latch exact loss from any thread without waiting for the owner loop."""
        if view is not self._view or fence is not self._fence:
            return False
        with self._lock:
            self._retired = True
        return True

    def take(self, *, view: object, fence: object, request: object) -> Observation | None:
        if (view is not self._view or fence is not self._fence
                or request is not self._request or not _on(self._loop)):
            return None
        with self._lock:
            if self._retired or self._spent:
                return None
            self._spent = True
        if not self._current():
            return None
        if not self._owner.drained(self._cancel.attempt):
            return None
        try:
            # Only the exact host may consume the original Owner-accepted Idle.
            ack = LinuxHost.take_cancel_idle(
                self._host, self._owner, self._cancel.attempt, enabled=True)
        except (Exception, asyncio.CancelledError):
            return None
        if (type(ack) is not Idle or ack.cancellation is not self._cancel
                or ack.quiescent is not True or not self._current()):
            return None
        with self._lock:
            return None if self._retired else Observation.CLEANUP_OBSERVED
