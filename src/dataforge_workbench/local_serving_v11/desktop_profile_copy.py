"""Private bounded acknowledgement correlation; not native clipboard authority.

Neither gesture markers nor receipt matching certify user consent, an OS write,
or a key grant. No installed native transport/provider supplies those facts yet.
This module deliberately neither reads profiles nor writes the clipboard.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from threading import Event, Lock
from weakref import WeakSet

from .entrypoint import ReviewSession
from .owner import Owner
from .server import LocalServer


_MAX_OFFER_SECONDS = 5.0


class _GestureMarker:
    """One anchored transport marker after the future real native consent check."""

    __slots__ = ("__weakref__",)


class _CopyOffer:
    __slots__ = ()


class _ObservedAcknowledgement:
    """A local correlation result only; never a clipboard or credential proof."""

    __slots__ = ()


@dataclass(slots=True, repr=False, eq=False)
class _Pending:
    gesture: _GestureMarker
    offer: _CopyOffer
    cutoff: float
    done: asyncio.Future[_ObservedAcknowledgement | None]
    expiry: asyncio.TimerHandle | None = None
    correlated: _ObservedAcknowledgement | None = None
    waiting: bool = False


class CopyReceiptGate:
    """One live offer per private peer and original listener incarnation.

    Construct only on the listener's owning loop. Future native adapter must
    authenticate the gesture and clipboard completion independently before
    invoking these hooks. Object equality is only local correlation.
    """

    def __init__(self, session: ReviewSession, *, source: object, sink: object):
        if (type(session) is not ReviewSession or type(source) is not object
                or type(sink) is not object or source is sink or type(session.owner) is not Owner
                or type(session._server) is not LocalServer):
            raise ValueError("copy receipt unavailable")
        loop = asyncio.get_running_loop()
        server, owner = session._server, session.owner
        listener, base = server._server, server.base_url
        if (server._loop is not loop or server._owner is not owner or not server._enabled
                or listener is None or not listener.is_serving() or base is None):
            raise ValueError("copy receipt unavailable")
        self._loop, self._server, self._owner = loop, server, owner
        self._listener, self._base = listener, base
        self._source, self._sink = source, sink
        self._retired = Event()
        self._publication = Lock()
        self._spent: WeakSet[_GestureMarker] = WeakSet()
        self._pending: _Pending | None = None
        self._model = self._server._current_model()
        if not self._listener_current():
            raise ValueError("copy receipt unavailable")

    def _on_loop(self):
        try:
            return asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return False

    def _listener_current(self):
        server = self._server
        return (self._on_loop() and not self._retired.is_set() and server._enabled
                and server._loop is self._loop and server._owner is self._owner
                and server._server is self._listener and server.base_url == self._base
                and self._listener.is_serving())

    def _scope_current(self):
        try:
            return (self._listener_current() and self._server._current_model() == self._model
                    and self._listener_current())
        except (Exception, asyncio.CancelledError):
            return False

    def _finish(self, pending):
        if self._pending is pending:
            self._pending = None
            if pending.expiry is not None:
                pending.expiry.cancel()
            if not pending.done.done():
                pending.done.set_result(None)

    def _expire(self, pending):
        if self._pending is not pending:
            return
        if self._loop.time() < pending.cutoff:
            # call_at() can run early by one clock-resolution tick on some loops.
            pending.expiry = self._loop.call_at(pending.cutoff, self._expire, pending)
        else:
            self._finish(pending)

    def begin(self, *, source, sink, gesture, cutoff):
        """Consume one marker and park one nonsecret offer at its original cutoff."""
        if (not self._on_loop() or source is not self._source or sink is not self._sink
                or type(gesture) is not _GestureMarker or gesture in self._spent
                or self._pending is not None or type(cutoff) not in (int, float)):
            return None
        now = self._loop.time()
        if not now < cutoff <= now + _MAX_OFFER_SECONDS or not self._scope_current():
            return None
        # Synchronous Owner observation may reenter and/or cross the deadline.
        if (self._loop.time() >= cutoff or gesture in self._spent
                or self._pending is not None or not self._listener_current()):
            return None
        offer = _CopyOffer()
        pending = _Pending(gesture, offer, cutoff, self._loop.create_future())
        with self._publication:
            if self._retired.is_set() or self._loop.time() >= cutoff:
                return None
            self._spent.add(gesture)
            self._pending = pending
        try:
            pending.expiry = self._loop.call_at(cutoff, self._expire, pending)
        except RuntimeError:
            self._finish(pending)
            return None
        return offer

    def acknowledge(self, *, source, sink, gesture, offer):
        """Record correlation on the original loop, without acknowledging clipboard I/O."""
        if not self._on_loop() or source is not self._source or sink is not self._sink:
            return False
        pending = self._pending
        if (pending is None or pending.offer is not offer or pending.gesture is not gesture
                or pending.done.done()):
            return False
        if not self._valid(pending):
            self._finish(pending)
            return False
        # Only commit local correlation here. No Owner or sink callback runs
        # under the lock; a result observed before later loss is historical.
        matched = False
        with self._publication:
            if (self._publishable(pending) and pending.correlated is None
                    and not pending.done.done()):
                pending.correlated = _ObservedAcknowledgement()
                matched = True
        if matched:
            pending.done.set_result(pending.correlated)
        else:
            self._finish(pending)
        return matched

    def _publishable(self, pending):
        # Called under _publication, on the original loop.
        return (not self._retired.is_set() and self._pending is pending
                and self._loop.time() < pending.cutoff)

    def _valid(self, pending):
        return (self._pending is pending and self._loop.time() < pending.cutoff
                and self._scope_current() and self._pending is pending
                and self._listener_current() and self._loop.time() < pending.cutoff)

    async def wait(self, offer):
        """One observer only. A late or lost event cannot produce a result."""
        if not self._on_loop():
            return None
        pending = self._pending
        if pending is None or pending.offer is not offer or pending.waiting:
            return None
        pending.waiting = True
        try:
            if not self._valid(pending):
                return None
            async with asyncio.timeout_at(pending.cutoff):
                observed = await asyncio.shield(pending.done)
            if observed is not None and self._valid(pending):
                with self._publication:
                    if self._publishable(pending) and pending.correlated is observed:
                        # A later loss does not turn this history into authority.
                        return observed
            return None
        except TimeoutError:
            return None
        finally:
            self._finish(pending)

    def can_dispatch(self, offer):
        """Recheck local eligibility for this pending offer, never native authority."""
        if not self._on_loop():
            return False
        pending = self._pending
        if pending is None or pending.offer is not offer or pending.done.done():
            return False
        if not self._valid(pending):
            self._finish(pending)
            return False
        with self._publication:
            return self._publishable(pending) and not pending.done.done()

    def abandon(self, offer):
        """Discard one exact unfinished local operation without retiring the source."""
        if not self._on_loop():
            return False
        pending = self._pending
        if pending is None or pending.offer is not offer:
            return False
        self._finish(pending)
        return True

    def retire_source(self, source):
        """Publish loss before any Owner-loop wake; never cancel its Future off-loop."""
        if source is not self._source:
            return False
        with self._publication:
            self._retired.set()
        if self._on_loop():
            self._retire_pending()
        else:
            try:
                self._loop.call_soon_threadsafe(self._retire_pending)
            except RuntimeError:
                pass  # the original loop is already closed
        return True

    def _retire_pending(self):
        if self._pending is not None:
            self._finish(self._pending)
