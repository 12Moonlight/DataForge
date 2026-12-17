"""Private, one-shot receipt reader for the pinned Linux R2 QA worker.

The native launcher must pass the unnamed channel it exclusively owns and
revalidate the live incarnation, executable, listener and inherited endpoint.
Neither HTTP data alone nor this reader authorizes a retry.
"""
from __future__ import annotations

import hmac
import os
import re
import secrets
import socket

from .owner import Attempt, Cancel, Idle, Unavailable

_ACTIVE = re.compile(rb"DF15/1 ACTIVE 0 (0|[1-9][0-9]{0,9}) (chatcmpl-[a-zA-Z0-9]{32})")
_CANCELLED = {"error": {"code": 500, "message": "QA request cancelled", "type": "server_error"}}


def _endpoint(channel):
    if (channel.family != socket.AF_UNIX or channel.gettimeout() != 0.0
            or channel.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_SEQPACKET
            or channel.getsockname() or channel.getpeername()):
        raise Unavailable()
    stat = os.fstat(channel.fileno())
    return stat.st_dev, stat.st_ino


class NativeCancel:
    """One active lease; no other request or FD may complete this receipt."""

    def __init__(self, channel, binding, observe, clock):
        self._channel, self._endpoint = channel, _endpoint(channel)
        self._binding, self._observe, self._clock = binding, observe, clock
        self._attempt = self._ticket = self._expected = self._lease = None
        self._completion = self._deadline = None
        self._applied = self._quiescent = self._retired = self._failed = False

    def fail(self):
        self._failed = True

    def _check(self, attempt):
        if (self._failed or type(attempt) is not Attempt or attempt.binding is not self._binding
                or (self._attempt is not None and attempt is not self._attempt)
                or (self._deadline is not None and self._clock() >= self._deadline)
                or _endpoint(self._channel) != self._endpoint
                or self._observe(self._binding) is not True
                # A live observation may outlast the original endpoint behind this fd.
                or _endpoint(self._channel) != self._endpoint
                # The observation itself must finish within the same budget.
                or (self._deadline is not None and self._clock() >= self._deadline)):
            self.fail()
            raise Unavailable()

    def _read(self):
        try:
            data, auxiliary, flags, _ = self._channel.recvmsg(160, 0, socket.MSG_DONTWAIT)
        except BlockingIOError:
            return None
        if not data or auxiliary or flags:
            self.fail()
            raise Unavailable()
        return data

    def bind_text(self, attempt, completion):
        """Call only for a nonblank delta on the independently bound stream."""
        self._check(attempt)
        if self._lease is not None:
            if completion != self._completion:
                self.fail()
                raise Unavailable()
            return True
        if self._attempt is None:
            self._attempt, self._completion = attempt, completion
            self._deadline = self._clock() + 2
        elif completion != self._completion:
            self.fail()
            raise Unavailable()
        data = self._read()
        if data is None:
            return False
        m = _ACTIVE.fullmatch(data)
        if (not m or int(m[1]) > 2147483647
                or type(completion) is not str or m[2].decode("ascii") != completion):
            self.fail()
            raise Unavailable()
        self._check(attempt)
        self._lease = data.removeprefix(b"DF15/1 ACTIVE ")
        self._deadline = None
        return True

    def request(self, ticket):
        if type(ticket) is not Cancel or ticket.attempt is not self._attempt or self._lease is None:
            self.fail()
            raise Unavailable()
        self._check(ticket.attempt)
        if self._ticket is not None or self._read() is not None:
            self.fail()
            raise Unavailable()
        self._ticket = ticket
        self._expected = self._lease + b" " + secrets.token_hex(16).encode("ascii")
        self._deadline = self._clock() + 2
        data = b"DF15/1 CANCEL " + self._expected
        if self._channel.send(data, socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL) != len(data):
            self.fail()
            raise Unavailable()
        self._check(ticket.attempt)

    def requested(self, attempt):
        return self._ticket is not None and self._ticket.attempt is attempt

    def retire(self, attempt):
        """Call only after exact cancellation error, complete framing and close."""
        self._check(attempt)
        if not self.requested(attempt) or self._retired:
            self.fail()
            raise Unavailable()
        self._retired = True

    def poll(self, ticket):
        if ticket is not self._ticket or self._expected is None:
            self.fail()
            raise Unavailable()
        self._check(ticket.attempt)
        data = self._read()
        if data is not None:
            prefix = b"DF15/1 QUIESCENT " if self._applied else b"DF15/1 CANCEL_APPLIED "
            if self._quiescent or not hmac.compare_digest(data, prefix + self._expected):
                self.fail()
                raise Unavailable()
            self._check(ticket.attempt)
            if self._applied:
                self._quiescent = True
            else:
                self._applied = True
        if self._quiescent and self._retired:
            if self._read() is not None:
                self.fail()
                raise Unavailable()
            self._check(ticket.attempt)
            self._expected = None
            return Idle(ticket, True)
        return None

    @property
    def audit(self):
        """Redacted metadata: no raw completion ID, packet, key or prompt."""
        return self._applied, self._quiescent, self._retired
