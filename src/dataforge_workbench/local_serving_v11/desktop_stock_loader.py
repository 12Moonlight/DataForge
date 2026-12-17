"""Private, default-off adopter for an already authorized native stock offer.

Native owns descriptor provenance and delivery fencing. This module does not
transfer across processes, start a launcher, attach a view, or attest Ready.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
import socket
import sys
from threading import Lock

from .desktop_stock_loss import StockLossReader

_PRIVATE = object()


def _on_loop(original) -> bool:
    try:
        return asyncio.get_running_loop() is original
    except RuntimeError:
        return False


def _check_cancelled():
    # Synchronous native/arm callbacks may request cancellation yet return.
    # Without another await this handoff must not leave an unowned watcher.
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


def _retire_reader(reader, channel, fence):
    if reader is not None:
        try:
            reader.retire(channel=channel, fence=fence)
        except (Exception, asyncio.CancelledError):
            pass  # exact native loss is still signalled by the caller


def _notify(callback):
    if callback is not None:
        try:
            callback()
        except (Exception, asyncio.CancelledError):
            pass  # fault cannot undo loss or substitute for cleanup


def _close(owned_endpoint):
    if type(owned_endpoint) is socket.socket:
        try:
            owned_endpoint.close()
        except OSError:
            pass


class ArmedStockLoss:
    """Opaque local arm witness. Not a grant, app event or Stop receipt."""

    def __init__(self, key, *, original, channel, fence, notify_retired):
        if key is not _PRIVATE:
            raise TypeError("Use the original stock loss adopter")
        self._loop, self._channel, self._fence = original, channel, fence
        self._lock = Lock()
        self._reader: StockLossReader | None = None
        self._native = notify_retired
        self._supervisor = None
        self._supervisor_armed = self._lost = self._native_notified = False

    def _record_loss(self):
        with self._lock:
            if self._lost:
                return
            self._lost = True
            native, self._native = self._native, None
        # The trusted native callback is a nonblocking exact fence signal, not
        # Registry/Tauri work. Complete it before releasing a supervisor even
        # if arm_supervisor() first arrives while this callback is in progress.
        try:
            _notify(native)
        finally:
            with self._lock:
                self._native_notified = True
                supervisor, self._supervisor = self._supervisor, None
            _notify(supervisor)

    def _arm_reader(self, reader: StockLossReader) -> bool:
        with self._lock:
            if self._lost:
                return False
            self._reader = reader
        return (reader.arm_loss(self._record_loss, channel=self._channel, fence=self._fence)
                and self.current())

    def current(self) -> bool:
        """Original-loop checkpoint only, never final native authorization."""
        if not _on_loop(self._loop):
            return False
        with self._lock:
            reader = self._reader if not self._lost else None
        if reader is None or not reader.current(channel=self._channel, fence=self._fence):
            return False
        with self._lock:
            return not self._lost

    def _retained_reader_cookie(self) -> int | None:
        if not _on_loop(self._loop):
            return None
        with self._lock:
            reader = self._reader if not self._lost else None
        if reader is None:
            return None
        cookie = reader._retained_cookie(channel=self._channel, fence=self._fence)
        with self._lock:
            return cookie if not self._lost and self._reader is reader else None

    def arm_supervisor(self, notify: Callable[[], None]) -> bool:
        """Existing StockSelection.arm_loss hook on the original Owner loop.

        The transport already watches; an earlier EOF is sticky and replayed
        inline before A's stock launcher could start its retained supervisor.
        """
        if not _on_loop(self._loop) or not callable(notify):
            return False
        with self._lock:
            if self._supervisor_armed:
                return False
            self._supervisor_armed = True
            lost = self._lost
            replay = lost and self._native_notified
            if not replay:
                self._supervisor = notify
        if replay:
            _notify(notify)
        return not lost and self.current()

    def _retire(self):
        with self._lock:
            reader = self._reader
        _retire_reader(reader, self._channel, self._fence)
        self._record_loss()


class StockLossAdopter:
    """Accept one moved endpoint; no raw FD, wire data, or renderer selector."""

    def __init__(self, *, origin_loop: asyncio.AbstractEventLoop, channel: object,
                 fence: object, notify_retired: Callable[[], None] | None = None,
                 enabled: bool = False):
        self._loop, self._channel, self._fence = origin_loop, channel, fence
        self._enabled = enabled
        self._lock = Lock()
        self._spent = False
        self._marker = ArmedStockLoss(_PRIVATE, original=origin_loop, channel=channel,
                                      fence=fence, notify_retired=notify_retired)
        self._notify_valid = callable(notify_retired)

    def _exact(self, channel, fence) -> bool:
        return (channel is self._channel and fence is self._fence and type(channel) is object
                and type(fence) is object and channel is not fence)

    def retire(self, *, channel: object, fence: object) -> bool:
        """Abort this exact pending lease from native timeout, loss, or cancel."""
        if not self._exact(channel, fence):
            return False
        with self._lock:
            self._spent = True
        self._marker._retire()
        return True

    def adopt(self, *, owned_endpoint: socket.socket, channel: object,
              fence: object) -> ArmedStockLoss | None:
        """The trusted caller moves ownership on entry, including on refusal."""
        if not self._exact(channel, fence):
            _close(owned_endpoint)
            return None
        with self._lock:
            first = not self._spent
            self._spent = True
        if not first:
            _close(owned_endpoint)
            return None  # stale offer must not retire a previously issued marker
        reader = None
        accepted = False
        try:
            if (self._enabled is not True or not self._notify_valid
                    or sys.platform != "linux" or getattr(sys, "frozen", False)
                    or os.uname().machine != "x86_64" or not _on_loop(self._loop)):
                return None
            _check_cancelled()
            reader = StockLossReader.open(endpoint=owned_endpoint, origin_loop=self._loop,
                                          channel=channel, fence=fence, enabled=True)
            _check_cancelled()
            armed = reader is not None and self._marker._arm_reader(reader)
            _check_cancelled()
            if not armed:
                return None
            accepted = True
            return self._marker
        except asyncio.CancelledError:
            raise
        except Exception:
            return None
        finally:
            if not accepted:
                _retire_reader(reader, channel, fence)
                _close(owned_endpoint)
                self._marker._retire()
