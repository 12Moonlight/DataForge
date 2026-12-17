"""Private Linux x64 DF-A1 receiver. Framing is not native authority."""
from contextlib import suppress
import errno
import os
import socket
import struct
import sys

_FRAME = b"DF-A1"
_INT = struct.Struct("@i")
# Linux x86_64 UAPI constants, including those absent from CPython 3.12.
# include/linux/socket.h and include/uapi/asm-generic/socket.h.
_SCM_PIDFDS = (getattr(socket, "SCM_PIDFD", 4), getattr(socket, "SCM_PIDFD_THREAD", 5))
_SO_PASSPIDFDS = (getattr(socket, "SO_PASSPIDFD", 76),
                 getattr(socket, "SO_PASSPIDFD_THREAD", 86))


class OfferRejected(ValueError):
    pass


def _anonymous_connected(sock, kind):
    return (sock.getsockopt(socket.SOL_SOCKET, socket.SO_DOMAIN) == socket.AF_UNIX
            and sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == kind
            and sock.getsockopt(socket.SOL_SOCKET, socket.SO_PROTOCOL) == 0
            and sock.getsockname() == "" and sock.getpeername() == "")


def _pidfd_options_disabled(control):
    for option in _SO_PASSPIDFDS:
        try:
            if control.getsockopt(socket.SOL_SOCKET, option):
                return False
        except OSError as error:
            if error.errno != errno.ENOPROTOOPT:
                raise  # Older kernels do not implement these socket options.
    return True


def _consume_frame(payload, records, flags, address):
    received = []
    reader = None
    try:
        malformed = False
        # The kernel can install FDs even with empty data, truncation or extra rights.
        for level, kind, data in records:
            if level != socket.SOL_SOCKET or kind not in (socket.SCM_RIGHTS, *_SCM_PIDFDS):
                malformed = True
                continue
            malformed |= kind != socket.SCM_RIGHTS  # Reject pidfds but close them.
            remainder = len(data) % _INT.size
            malformed |= not data or bool(remainder)
            received.extend(fd for (fd,) in _INT.iter_unpack(data[:len(data) - remainder]))
        if (malformed or flags & ~socket.MSG_CMSG_CLOEXEC or address is not None
                or payload != _FRAME or len(received) != 1):
            raise OfferRejected("invalid native offer frame")

        raw = received[0]
        if os.get_inheritable(raw):
            raise OfferRejected("native offer must be CLOEXEC")

        # Shape-check through a separately owned socket wrapper. dup2 keeps the same
        # file description; all received raw FDs remain independently closable even
        # if allocation, duplication or socket inspection fails.
        reader, unused = socket.socketpair(
            socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_NONBLOCK,
        )
        unused.close()
        os.dup2(raw, reader.fileno(), inheritable=False)
        if reader.get_inheritable() or not _anonymous_connected(reader, socket.SOCK_STREAM):
            raise OfferRejected("expected an anonymous connected Unix stream")

        # Probe this EOF-only loss reader without consuming data or changing the
        # shared open-file flags. Alive now is not an even-later admission proof.
        try:
            reader.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        except BlockingIOError:
            pass
        else:
            raise OfferRejected("loss reader is retired or not idle")

        result, reader = reader, None
        return result
    except OSError:
        raise OfferRejected("invalid native offer descriptor") from None
    finally:
        if reader is not None:
            with suppress(OSError):
                reader.close()
        for fd in received:
            # Linux releases the FD even if close reports EINTR. Never retry by number.
            with suppress(OSError):
                os.close(fd)


def receive_one(control):
    """Return owned socket or None if no message. Invalid datagrams raise.

    Caller owns the control socket and must retire it after a decision. This
    checks framing, descriptor shape and current idle state. It does not
    authenticate the peer or establish the lease, deadline or future liveness.
    Only the sole, trusted owner of the control socket may call this function;
    it must not run concurrently with control option changes. The returned
    wrapper preserves the underlying file flags. Keep using MSG_DONTWAIT until
    the next owner explicitly configures nonblocking mode.
    """
    required = ("MSG_CMSG_CLOEXEC", "MSG_DONTWAIT", "MSG_PEEK", "SO_DOMAIN",
                "SO_PROTOCOL", "SOCK_NONBLOCK")
    if (sys.platform != "linux" or os.uname().machine != "x86_64"
            or not all(hasattr(socket, key) for key in required)):
        raise OfferRejected("unsupported native offer transport")
    try:
        if control.gettimeout() != 0.0 or not _anonymous_connected(control, socket.SOCK_DGRAM):
            raise OfferRejected("expected a private nonblocking Unix datagram socket")
        if not _pidfd_options_disabled(control):
            raise OfferRejected("unexpected pidfd receive option")
        packet = control.recvmsg(
            len(_FRAME), socket.CMSG_SPACE(2 * _INT.size),
            socket.MSG_CMSG_CLOEXEC | socket.MSG_DONTWAIT,
        )
    except BlockingIOError:
        return None
    except OSError:
        raise OfferRejected("native offer receive failed") from None
    return _consume_frame(*packet)
