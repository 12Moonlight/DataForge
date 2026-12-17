"""Host-only attachment to an already admitted, separate review listener.

This does not launch a worker, open a listener, issue a key, or bind Desktop
IPC. Only a trusted runner that already owns an independently admitted
ReviewSession may call this on its original Owner loop. The Python object is
not proof of its issuer. The attachment claim does not govern raw LocalServer
callers. A packaged native caller is not implemented here.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
import socket
import stat
import sys

from .desktop_pilot_producer import _claim_owner_route
from .entrypoint import ReviewSession
from .linux_host import LinuxHost, Receipt
from .owner import Binding, Owner
from .server import LocalServer


_PRIVATE = object()
_LOOPBACK = "127.0.0.1"


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ListenerRelease:
    """Observed HTTP closure only. Never worker exit or native authorization."""

    epoch: object
    port: int


def _on_loop(loop):
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


def _socket_stamp(endpoint):
    fd = endpoint.fileno()
    ip, port = endpoint.getsockname()
    info = os.fstat(fd)
    if (ip != _LOOPBACK or not 1 <= port <= 65535 or endpoint.family != socket.AF_INET
            or endpoint.type != socket.SOCK_STREAM or not stat.S_ISSOCK(info.st_mode)
            or endpoint.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) != 1
            or endpoint.fileno() != fd or endpoint.getsockname() != (ip, port)):
        raise ValueError("unexpected HTTP listener")
    return fd, info.st_dev, info.st_ino, port


def _port_available(port):
    # No reuse: require an independent opportunity to bind the same endpoint.
    # This is an observation, not a reservation. TIME_WAIT can leave it unknown.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((_LOOPBACK, port))


class _ServeAttachment:
    """Retain one exact TCP listener. Its epoch is local identity, not a credential."""

    __slots__ = ("_session", "_gateway", "_owner", "_binding", "_loop", "_host",
                 "_receipt", "_server", "_endpoint", "_stamp", "_epoch", "_spent")

    def __init__(self, key, session, gateway, owner, binding, loop, host, receipt, server, endpoint, stamp):
        if key is not _PRIVATE:
            raise TypeError("Use the original host attachment")
        self._session, self._gateway, self._owner, self._binding = session, gateway, owner, binding
        self._host, self._receipt = host, receipt
        self._loop, self._server, self._endpoint, self._stamp = loop, server, endpoint, stamp
        self._epoch = object()
        self._spent = False

    @property
    def epoch(self):
        return self._epoch

    def _same(self):
        return (self._session.owner is self._owner and self._session._server is self._gateway
                and self._gateway._owner is self._owner and self._owner._binding is self._binding
                and self._owner._host is self._host and self._host._receipt is self._receipt
                and self._host._binding is self._binding and self._host._loop is self._loop
                and self._gateway._loop is self._loop and self._gateway._server is self._server)

    async def stop_http(self, epoch):
        """Consume one exact local close request without stopping the Owner."""
        if epoch is not self._epoch or self._spent or not _on_loop(self._loop):
            return None
        self._spent = True
        try:
            if not self._same() or _socket_stamp(self._endpoint) != self._stamp:
                return None
            if await self._session.stop_http() is not True:
                return None
            if (not self._same() or self._server.is_serving() or self._server.sockets
                    or self._endpoint.fileno() != -1 or self._gateway.base_url is not None):
                return None
            port = self._stamp[3]
            _port_available(port)
            return _ListenerRelease(self._epoch, port)
        except (OSError, RuntimeError, ValueError):
            return None


def _attach_review_gateway(session: ReviewSession | None = None, *,
                           owner: Owner | None = None, binding: Binding | None = None,
                           enabled: bool = False) -> _ServeAttachment | None:
    """Claim an original source-review gateway without creating new admission authority."""
    if (enabled is not True or sys.platform != "linux" or os.uname().machine != "x86_64"
            or type(session) is not ReviewSession or type(owner) is not Owner
            or type(binding) is not Binding or session.owner is not owner
            or owner._binding is not binding):
        return None
    try:
        loop = asyncio.get_running_loop()
        gateway, host = session._server, owner._host
        if (type(gateway) is not LocalServer or gateway._owner is not owner or gateway._loop is not loop
                or type(host) is not LinuxHost or host._loop is not loop or host._binding is not binding):
            return None
        receipt = host._receipt
        if type(receipt) is not Receipt:
            return None
        server = gateway._server
        if type(server) is not asyncio.Server or not server.is_serving():
            return None
        endpoint, = server.sockets
        stamp = _socket_stamp(endpoint)
        # A public endpoint must be distinct from the private worker listener.
        if stamp[3] == receipt.port:
            return None
        attach = _ServeAttachment(
            _PRIVATE, session, gateway, owner, binding, loop, host, receipt, server, endpoint, stamp)
        if not attach._same():
            return None
        current = owner.discover()
        if (current is None or current[1] != receipt.loaded_at
                or gateway.base_url != f"http://{_LOOPBACK}:{stamp[3]}/v1"
                or not attach._same() or _socket_stamp(endpoint) != stamp
                or not _claim_owner_route(owner) or not attach._same()):
            return None
        return attach
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None
