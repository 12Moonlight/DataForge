"""Private default-off Linux stock loss reader, not a native bootstrap.

The trusted caller must supply the *owned read half* of its exact authenticated
anonymous Unix stream. Neither an FD number nor socket shape authenticates a
peer. EOF, any byte or failure means loss only, never Quit/Stop evidence.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
import select
import socket
import sys
from threading import Lock, Thread

_PRIVATE = object()
_HANGUP = select.POLLHUP | select.POLLERR | select.POLLNVAL if sys.platform == "linux" else 0
_POLL_MS = 100  # bound a concurrent local close; no renderer or asyncio poll needed


# Linux x86_64 SOL_SOCKET option, also when Python 3.12 does not expose it.
_SO_COOKIE = getattr(socket, "SO_COOKIE", 57)


def _observe_owned_cookie(endpoint: socket.socket) -> int | None:
    try:
        value = endpoint.getsockopt(socket.SOL_SOCKET, _SO_COOKIE, 8)
    except OSError:
        return None
    if len(value) != 8:
        return None
    return int.from_bytes(value, sys.byteorder) or None


class StockLossReader:
    def __init__(self, key, *, origin_loop, channel, fence):
        if key is not _PRIVATE:
            raise TypeError("Use the trusted stock loss open path")
        self._loop, self._channel, self._fence = origin_loop, channel, fence
        self._lock = Lock()
        self._fd: int | None = None
        self._cookie: int | None = None
        self._armed = self._lost = False
        self._notify: Callable[[], None] | None = None

    def __del__(self):
        # An armed watcher owns a strong reference until loss. This is only
        # the fallback for an abandoned, unarmed handoff, never an ACK.
        fd = getattr(self, "_fd", None)
        self._fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    @classmethod
    def open(cls, *, endpoint: socket.socket, origin_loop: asyncio.AbstractEventLoop,
             channel: object, fence: object, enabled: bool = False) -> StockLossReader | None:
        """Consume the endpoint only on success; rejects leave it with its caller."""
        if (cls is not StockLossReader or enabled is not True or sys.platform != "linux"
                or type(channel) is not object or type(fence) is not object or channel is fence
                or type(endpoint) is not socket.socket):
            return None
        try:
            if (os.uname().machine != "x86_64" or asyncio.get_running_loop() is not origin_loop
                    or endpoint.family != socket.AF_UNIX
                    or endpoint.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM
                    or endpoint.getsockname() not in ("", b"")
                    or endpoint.getpeername() not in ("", b"")):
                return None
            reader = cls(_PRIVATE, origin_loop=origin_loop, channel=channel, fence=fence)
            endpoint.set_inheritable(False)
            endpoint.setblocking(False)
            # Same owned open socket, immediately before its sole detach.
            # Failure only prevents future correlation, not the legacy path.
            reader._cookie = _observe_owned_cookie(endpoint)
            reader._fd = endpoint.detach()
            return reader
        except (OSError, ValueError, RuntimeError):
            return None

    def _exact(self, channel, fence) -> bool:
        return channel is self._channel and fence is self._fence

    def _on_loop(self) -> bool:
        try:
            return asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return False

    def _seal_locked(self):
        if self._lost:
            return None
        self._lost = True
        fd, self._fd = self._fd, None
        self._cookie = None
        notify, self._notify = self._notify, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass  # no retry on a possibly reused descriptor number
        return notify

    @staticmethod
    def _deliver(notify):
        if notify is not None:
            try:
                notify()
            except (Exception, asyncio.CancelledError):
                pass  # the loss remains latched; notification is not cleanup proof

    def _probe_locked(self):
        if self._fd is None:
            return self._seal_locked()
        try:
            os.read(self._fd, 1)
        except BlockingIOError:
            return None  # still open and empty
        except OSError:
            pass
        # Either EOF, malformed data, or a read error. Never parse or acknowledge.
        return self._seal_locked()

    def _watch(self):
        try:
            with self._lock:
                fd = self._fd
                if self._lost or fd is None:
                    return
                poller = select.poll()
                poller.register(fd, select.POLLIN | _HANGUP)
            while True:
                events = poller.poll(_POLL_MS)
                with self._lock:
                    if self._lost or self._fd != fd:
                        return  # never read a reused number after local close
                    if not events:
                        continue
                    notify = (self._seal_locked() if any(flags & _HANGUP for _, flags in events)
                              else self._probe_locked())
                    lost = self._lost
                self._deliver(notify)
                if lost:
                    return
        except (OSError, ValueError, RuntimeError):
            with self._lock:
                notify = self._seal_locked()
            self._deliver(notify)

    def arm_loss(self, notify: Callable[[], None], *, channel: object, fence: object) -> bool:
        """Arm once on the original loop; replay already-known loss inline."""
        if not self._exact(channel, fence) or not self._on_loop() or not callable(notify):
            return False
        with self._lock:
            if self._armed:
                return False
            self._armed = True
            if self._lost:
                callback = notify
            else:
                self._notify = notify
                callback = self._probe_locked()
            lost = self._lost
        self._deliver(callback)
        if lost:
            return False
        try:
            Thread(target=self._watch, name="df-stock-loss", daemon=True).start()
        except (RuntimeError, OSError):
            self.retire(channel=channel, fence=fence)
            return False
        return self.current(channel=channel, fence=fence)

    def current(self, *, channel: object, fence: object) -> bool:
        """Local checkpoint only; native fence still owns the final decision."""
        if not self._exact(channel, fence) or not self._on_loop():
            return False
        with self._lock:
            if not self._armed or self._lost:
                return False
            callback = self._probe_locked()
            live = not self._lost
        self._deliver(callback)
        return live

    def _retained_cookie(self, *, channel: object, fence: object) -> int | None:
        """Local correlation for the exact armed reader, not peer or ACK proof."""
        if not self._exact(channel, fence) or not self._on_loop():
            return None
        with self._lock:
            if not self._armed or self._lost:
                return None
            callback = self._probe_locked()
            cookie = self._cookie if not self._lost else None
        self._deliver(callback)
        return cookie

    def retire(self, *, channel: object, fence: object) -> bool:
        """Latch exact local loss from any thread; native must fence separately."""
        if not self._exact(channel, fence):
            return False
        with self._lock:
            callback = self._seal_locked()
        self._deliver(callback)
        return True
