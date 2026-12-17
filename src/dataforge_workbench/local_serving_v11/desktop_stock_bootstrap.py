"""Private, source-only stock handoff. No native registration or automatic launch.

The authenticated native caller owns the sole writer, exact selection, terminal
fence and pre-attach deadline. It moves a socket, never an FD number from a
client, and retains this bootstrap until retirement. No attachment, Ready or
Quit can be inferred from a returned marker, task, EOF or timer.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import Context
from dataclasses import dataclass
import inspect
import math
from pathlib import Path
import socket
from threading import Lock, Timer, TIMEOUT_MAX
import time
from weakref import ReferenceType, ref

from .desktop_stock_join import StockProducerFactory
from .desktop_stock_loader import (
    ArmedStockLoss, StockLossAdopter, _check_cancelled, _close, _on_loop,
)
from .stock_launcher import StockLease, StockSelection, guard, launch_stock


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class PendingStockLaunch:
    """Trusted host only. The armed reader is provisional, not an owner proof."""

    marker: ArmedStockLoss
    task: asyncio.Task[StockLease | None]


_INGRESS_SECRET = object()


@dataclass(frozen=True, slots=True, eq=False, repr=False, init=False)
class CommittedStockIngress:
    """Historical confirmation of one private Owner-loop ingress; not Ready."""

    _bootstrap: ReferenceType[StockBootstrap]

    def __init__(self, key, bootstrap):
        if key is not _INGRESS_SECRET:
            raise TypeError("Use the stock ingress confirmation boundary")
        object.__setattr__(self, "_bootstrap", ref(bootstrap))


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _HeldIngress:
    offer: PendingStockLaunch
    start: asyncio.Future[None]


def _duration(value) -> bool:
    return (type(value) in (int, float) and 0 < value <= TIMEOUT_MAX
            and math.isfinite(value))


class StockBootstrap:
    """One previously authorized host scope; construct before moving the reader.

    native_current rechecks the exact grant on the original loop. Both hooks
    must be nonblocking; seal_retired is a thread-safe fence/mailbox signal,
    never Registry or UI work. Retire explicitly after observing idle Quit.
    The local watchdog covers reception through supervisor arm only. It does
    not cap cold loading or replace native pre-attach or post-attach deadlines.
    """

    def __init__(self, *, origin_loop: asyncio.AbstractEventLoop, channel: object,
                 view: object, fence: object, snapshot: object, generation: int,
                 model: Path, stamp: tuple[int, ...], quit_token: object,
                 native_current: Callable[[], bool], seal_retired: Callable[[], None],
                 max_handoff_s: float, enabled: bool = False):
        handles = (channel, view, fence, snapshot, quit_token)
        if (not all(type(h) is object for h in handles) or len(set(handles)) != len(handles)
                or not callable(native_current) or not callable(seal_retired)
                or not _duration(max_handoff_s)):
            raise ValueError("Invalid private stock scope")
        self._loop, self._channel = origin_loop, channel
        self._native_current, self._seal_retired = native_current, seal_retired
        self._limit = max_handoff_s
        self._lock = Lock()
        self._spent = self._lost = self._bound = False
        self._deadline = 0.0
        self._watchdog: Timer | None = None
        self._inbound: socket.socket | None = None
        self._marker: ArmedStockLoss | None = None
        self._task: asyncio.Task[StockLease | None] | None = None
        self._held: _HeldIngress | None = None
        self._recorded: CommittedStockIngress | None = None
        self._taking = self._correlated = False
        self._selection = StockSelection(model, stamp, snapshot, view, fence, generation,
                                         self._current, self._bind, self._abort, quit_token)
        self._adopter = StockLossAdopter(
            origin_loop=origin_loop, channel=channel, fence=fence,
            notify_retired=self._on_loss, enabled=enabled)
        self._factory = StockProducerFactory(
            origin_loop=origin_loop, view=view, fence=fence, current=self._current,
            config_sha256=guard.CONFIG, enabled=enabled)
        self._enabled = enabled is True

    def _on_loss(self):
        # Called exactly once by the adopter, possibly on its reader thread.
        with self._lock:
            self._lost = True
            timer = self._watchdog
            inbound, self._inbound = self._inbound, None
            held, self._held = self._held, None
            self._recorded = None
        _close(inbound)
        if timer is not None:
            timer.cancel()
        try:
            self._seal_retired()
        finally:
            try:
                self._factory.invalidate(view=self._selection.view, fence=self._selection.fence)
            finally:
                if held is not None:
                    try:
                        self._loop.call_soon_threadsafe(held.offer.task.cancel, context=Context())
                    except RuntimeError:
                        pass  # The descriptor/fence are already closed if the loop is gone.

    def retire(self, *, channel: object, fence: object) -> bool:
        """The native owner can abort even before the launch task first runs."""
        return self._adopter.retire(channel=channel, fence=fence)

    def _abort(self):
        self.retire(channel=self._channel, fence=self._selection.fence)

    def _expire(self):
        # Neither the Owner loop nor an asyncio done callback need be running.
        with self._lock:
            if self._bound or self._lost:
                return
            self._lost = True
        self._abort()

    def _current(self):
        with self._lock:
            marker = self._marker
            if self._lost or marker is None or not _on_loop(self._loop):
                return False
        if self._native_current() is not True or not marker.current():
            return False
        with self._lock:
            return not self._lost and (self._bound or time.monotonic() < self._deadline)

    def _bind(self, notify):
        marker = self._marker
        if marker is None or not marker.arm_supervisor(notify) or not self._current():
            return False
        with self._lock:
            if (self._lost or self._bound or self._watchdog is None
                    or time.monotonic() >= self._deadline):
                return False
            self._bound = True
            timer = self._watchdog
        timer.cancel()
        return True

    async def _launch_after_accept(self, accepted: asyncio.Future[None], runtime, archive):
        # An eager task factory may enter here inside create_task(). Never
        # construct the launcher coroutine until the last checkpoint passed.
        await accepted
        if not self._current():
            return None
        _check_cancelled()
        return await launch_stock(selection=self._selection, runtime=runtime, archive=archive,
                                  intake_factory=self._factory, enabled=True)

    def _settled(self, task):
        if task.cancelled() or task.exception() is not None or task.result() is None:
            self._abort()

    def accept(self, *, owned_endpoint: socket.socket, channel: object, fence: object,
               runtime: Path, archive: Path, handoff_remaining_s: float) -> PendingStockLaunch | None:
        """Move the endpoint now, not inside a coroutine that may never start.

        Remaining time comes from the native budget; not a wall-clock timestamp.
        A duplicate or foreign offer can only lose its own incoming endpoint.
        """
        if self._reserve(owned_endpoint, channel, fence, handoff_remaining_s):
            return self._receive(runtime, archive, None)
        return None

    def post_from_thread(
        self, *, owned_endpoint: socket.socket, channel: object, fence: object,
        runtime: Path, archive: Path, handoff_remaining_s: float,
        retain: Callable[[PendingStockLaunch], bool],
        hold_for_confirmation: bool = False,
    ) -> None:
        """Move an already authenticated offer from a native loader thread.

        No queue ACK. Only the original loop may retain the provisional marker
        and task. Its nonblocking hook must refuse abandoned offers, never
        publish Ready. Holding for confirmation parks launch. The original loop
        may record the exact retained offer after this callback has returned,
        but recording does not release launch.
        The original caller must retire on abandonment or close its sole writer.
        No renderer or wire credentials are accepted.
        """
        if not self._reserve(owned_endpoint, channel, fence, handoff_remaining_s):
            return
        posted = False
        try:
            if (not callable(retain) or type(hold_for_confirmation) is not bool
                    or not self._loop.is_running()):
                return
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass  # dedicated loader thread, not an asyncio caller
            else:
                return
            self._loop.call_soon_threadsafe(self._receive_posted, runtime, archive,
                                            retain, hold_for_confirmation, context=Context())
            posted = True
        except Exception:
            return
        finally:
            if not posted:
                self._abort()

    def _held_live(self, held):
        offer = held.offer
        return (offer.marker is self._marker and offer.task is self._task
                and not held.start.done() and not offer.task.done()
                and not offer.task.cancelling() and self._current())

    def _receive_posted(self, runtime, archive, retain, hold):
        pending = self._receive(runtime, archive, retain, hold=hold)
        if type(pending) is not _HeldIngress:
            return
        staged = False
        try:
            if not self._held_live(pending):
                return
            with self._lock:
                if self._lost or self._held is not None or time.monotonic() >= self._deadline:
                    return
                self._held = pending
                staged = True
        except (Exception, asyncio.CancelledError):
            return
        finally:
            if not staged:
                self._abort()
                pending.offer.task.cancel()

    def take_confirmation(
        self, offer: PendingStockLaunch, *, channel: object, fence: object,
    ) -> CommittedStockIngress | None:
        """Consume the exact retained offer only after its original callback returned.

        Host-private historical confirmation does not resolve the launch gate.
        The original watchdog and retention still own the parked reader and task.
        """
        if (not _on_loop(self._loop) or channel is not self._channel
                or fence is not self._selection.fence):
            return None
        with self._lock:
            held = self._held
            if held is None or held.offer is not offer or self._taking or self._recorded is not None:
                return None
            self._taking = True
        try:
            _check_cancelled()
            if self._held_live(held):
                _check_cancelled()
                with self._lock:
                    if (self._held is held and self._recorded is None and not self._lost
                            and not held.start.done()
                            and not offer.task.cancelling() and not offer.task.done()
                            and time.monotonic() < self._deadline):
                        confirmation = CommittedStockIngress(_INGRESS_SECRET, self)
                        self._recorded = confirmation
                        return confirmation
        except (Exception, asyncio.CancelledError):
            pass
        finally:
            with self._lock:
                self._taking = False
        self._abort()
        return None

    def take_reader_correlation(
        self, confirmation: CommittedStockIngress, offer: PendingStockLaunch, *,
        channel: object, view: object, fence: object, snapshot: object, generation: int,
    ) -> int | None:
        """Take one current-scope kernel observation for the trusted native caller.

        This is not a wire ACK, a peer credential, a launch grant, or Ready.
        Both reader and retained task are still parked under the original
        deadline. The caller must independently recheck native peer, loss and
        cutoffs at its receiver; a past correlation cannot be reused as proof.
        """
        scope = self._selection
        if (not _on_loop(self._loop) or channel is not self._channel or fence is not scope.fence
                or view is not scope.view or snapshot is not scope.snapshot
                or type(generation) is not int or type(scope.generation) is not int
                or generation != scope.generation or generation <= 0
                or type(confirmation) is not CommittedStockIngress):
            return None
        with self._lock:
            held = self._held
            if (self._taking or self._correlated or held is None or held.offer is not offer
                    or self._recorded is not confirmation or confirmation._bootstrap() is not self):
                return None
            self._taking = True
        try:
            _check_cancelled()
            if self._held_live(held):
                cookie = offer.marker._retained_reader_cookie()
                if cookie is not None and self._held_live(held):
                    _check_cancelled()
                    with self._lock:
                        if (self._held is held and self._recorded is confirmation and not self._lost
                                and not held.start.done()
                                and not offer.task.cancelling() and not offer.task.done()
                                and time.monotonic() < self._deadline):
                            self._correlated = True
                            return cookie
        except (Exception, asyncio.CancelledError):
            pass
        finally:
            with self._lock:
                self._taking = False
        self._abort()  # the exact candidate could not produce current correlation
        return None

    def _current_frozen_reply(
        self, confirmation: CommittedStockIngress, offer: PendingStockLaunch,
    ) -> bool:
        """Recheck the exact still-parked correlation before its private reply."""
        if not _on_loop(self._loop) or type(confirmation) is not CommittedStockIngress:
            return False
        with self._lock:
            held = self._held
            if (not self._correlated or self._lost or held is None or held.offer is not offer
                    or self._recorded is not confirmation or confirmation._bootstrap() is not self):
                return False
        if not self._held_live(held):
            return False
        with self._lock:
            return (self._held is held and self._recorded is confirmation and not self._lost
                    and not held.start.done() and not offer.task.done()
                    and not offer.task.cancelling() and time.monotonic() < self._deadline)

    def _reserve(self, owned_endpoint, channel, fence, remaining):
        received = time.monotonic()
        # Spend synchronously. Never pin a moved socket in a queued Handle:
        # retirement and the same handoff timer can close it on a stalled loop.
        with self._lock:
            first = (channel is self._channel and fence is self._selection.fence
                     and not self._spent and not self._lost)
            if first:
                self._spent = True
                self._inbound = owned_endpoint
        if not first:
            _close(owned_endpoint)
            return False

        reserved = False
        try:
            if (not self._enabled or type(owned_endpoint) is not socket.socket
                    or not _duration(remaining) or remaining > self._limit):
                return False
            self._deadline = received + remaining
            delay = self._deadline - time.monotonic()
            if delay <= 0:
                return False
            timer = Timer(min(delay, remaining), self._expire)
            timer.daemon = True
            with self._lock:
                if self._lost:
                    return False
                self._watchdog = timer
            timer.start()
            reserved = True
            return True
        except Exception:
            return False
        finally:
            if not reserved:
                self._abort()

    def _receive(self, runtime, archive, retain, *, hold=False):
        pending = owned_endpoint = None
        try:
            with self._lock:
                if self._lost or not _on_loop(self._loop) or time.monotonic() >= self._deadline:
                    return None
            _check_cancelled()
            if self._native_current() is not True:
                return None
            _check_cancelled()
            with self._lock:
                if self._lost or time.monotonic() >= self._deadline:
                    return None
                owned_endpoint, self._inbound = self._inbound, None
            marker = self._adopter.adopt(
                owned_endpoint=owned_endpoint, channel=self._channel, fence=self._selection.fence)
            if marker is None:
                return None
            self._marker = marker
            if not self._current():
                return None
            _check_cancelled()
            accepted = self._loop.create_future()
            launch = self._launch_after_accept(accepted, runtime, archive)
            try:
                task = self._loop.create_task(launch)
            except BaseException:
                launch.close()
                raise
            self._task = task
            task.add_done_callback(self._settled)
            if not self._current() or task.cancelling() or task.done():
                return None
            _check_cancelled()
            offer = PendingStockLaunch(marker, task)
            if retain is not None:
                kept = retain(offer)
                if inspect.iscoroutine(kept):
                    kept.close()
                if (kept is not True or not self._current()
                        or task.cancelling() or task.done()):
                    return None
                _check_cancelled()
            if hold:
                pending = _HeldIngress(offer, accepted)
            else:
                accepted.set_result(None)
                pending = offer
            return pending
        except asyncio.CancelledError:
            if retain is None:
                raise
            return None
        except Exception:
            return None
        finally:
            if pending is None:
                _close(owned_endpoint)
                self._abort()
                if self._task is not None and not self._task.done():
                    self._task.cancel()
