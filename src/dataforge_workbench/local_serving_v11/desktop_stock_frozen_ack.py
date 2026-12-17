"""Internal reply sink for an already authenticated packaged Owner session.

There is deliberately no installed issuer or caller here. The future native
entry must transfer only its exact post-R1 session, with exclusive control
socket custody and the original native cutoff in the shared monotonic domain.
A socket, document labels, this local object, a write, or the kernel cookie
alone cannot authenticate a native source or admit a worker/renderer.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
import socket
import sys
from threading import Lock
import time

from .desktop_stock_bootstrap import CommittedStockIngress, PendingStockLaunch, StockBootstrap
from .desktop_stock_loader import _check_cancelled, _close, _on_loop
from .desktop_stock_offer_transport import _anonymous_connected

_SEAL = object()
_MARKER = b"DF-O1"


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _FrozenReplyBinding:
    loop: asyncio.AbstractEventLoop
    stock: StockBootstrap
    confirmation: CommittedStockIngress
    offer: PendingStockLaunch
    channel: object
    view: object
    fence: object
    snapshot: object
    generation: int
    tag: bytes
    not_after_ns: int


def _packaged_linux() -> bool:
    return (sys.platform == "linux" and getattr(sys, "frozen", False) is True
            and os.uname().machine == "x86_64")


class _FrozenReplySession:
    """Owned post-R1 control, already resecured CLOEXEC by the native entry.

    The seal is a local API boundary, not peer authentication. No production
    path may construct this object from raw descriptors, role flags, argv,
    environment, public IPC, or the historical stock confirmation.
    """
    __slots__ = ("_binding", "_control", "_lock")

    def __init__(self, seal, binding: _FrozenReplyBinding, *, owned_control: socket.socket):
        if seal is not _SEAL or type(binding) is not _FrozenReplyBinding:
            _close(owned_control)
            raise TypeError("A private scoped reply is required")
        self._binding = binding
        self._control = owned_control
        self._lock = Lock()

    def _take_control(self):
        with self._lock:
            control, self._control = self._control, None
        return control

    def close(self):
        _close(self._take_control())


def _emit_frozen_owner_reply(session: _FrozenReplySession | None) -> bool:
    """Attempt a single nonblocking transport reply. True only means written."""
    if type(session) is not _FrozenReplySession:
        return False
    control = session._take_control()
    binding = session._binding
    try:
        if (type(control) is not socket.socket or not _packaged_linux()
                or not _on_loop(binding.loop) or type(binding.stock) is not StockBootstrap
                or type(binding.tag) is not bytes or len(binding.tag) != 16
                or type(binding.not_after_ns) is not int
                or binding.not_after_ns <= time.monotonic_ns()):
            return False
        # A Python socket with a positive timeout can wait before send even
        # with MSG_DONTWAIT, so require an already nonblocking owned endpoint.
        if (control.gettimeout() != 0.0 or control.get_inheritable()
                or not _anonymous_connected(control, socket.SOCK_DGRAM)):
            return False
        _check_cancelled()
        cookie = binding.stock.take_reader_correlation(
            binding.confirmation, binding.offer, channel=binding.channel,
            view=binding.view, fence=binding.fence, snapshot=binding.snapshot,
            generation=binding.generation,
        )
        if type(cookie) is not int or not 0 < cookie < 1 << 64:
            return False
        packet = _MARKER + binding.tag + cookie.to_bytes(8, "big")
        if not binding.stock._current_frozen_reply(binding.confirmation, binding.offer):
            return False
        _check_cancelled()
        if binding.not_after_ns <= time.monotonic_ns():
            return False
        # No ancillary descriptors, retry, fallback or launch-gate release.
        # The native peer independently gives loss/expiry precedence if they
        # race this syscall, even if the datagram reaches its receive queue.
        return control.send(packet, socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL) == len(packet)
    except (Exception, asyncio.CancelledError):
        return False
    finally:
        _close(control)
