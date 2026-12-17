import array
import errno
import os
import socket
import sys
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import desktop_stock_offer_transport as P
FRAME = b"DF-A1"


def live_fds():
    view = {}
    for name in os.listdir("/proc/self/fd"):
        try:
            view[name] = os.readlink(f"/proc/self/fd/{name}")
        except FileNotFoundError:
            pass
    return view


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64",
                     "Linux x64 private descriptor transport")
class ParserTests(unittest.TestCase):
    def setUp(self):
        self.send, self.recv = self.pair(socket.SOCK_DGRAM)
        self.recv.setblocking(False)
        self.loss, self.writer = self.pair(socket.SOCK_STREAM)

    def pair(self, kind):
        a, b = socket.socketpair(socket.AF_UNIX, kind)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        return a, b

    def rights(self, *descriptors):
        return (socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", descriptors))

    def send_offer(self, payload=FRAME, descriptors=None):
        descriptors = (self.loss.fileno(),) if descriptors is None else descriptors
        records = [self.rights(*descriptors)] if descriptors else []
        self.assertEqual(self.send.sendmsg([payload], records), len(payload))

    def deny(self):
        before = live_fds()
        with self.assertRaises(P.OfferRejected):
            P.receive_one(self.recv)
        self.assertEqual(live_fds(), before)
        self.assertIsNone(P.receive_one(self.recv))

    def assert_closed(self, fd):
        with self.assertRaises(OSError) as raised:
            os.fstat(fd)
        self.assertEqual(raised.exception.errno, errno.EBADF)

    def test_positive_same_inode_cloexec_and_unchanged_sender(self):
        self.loss.set_inheritable(True)  # Only this no-child test process.
        before = live_fds()
        writer_fd = self.writer.fileno()
        mode = os.get_blocking(self.loss.fileno())
        self.send_offer()
        with P.receive_one(self.recv) as observed:
            fd = observed.fileno()
            self.assertNotEqual(self.loss.fileno(), fd)
            self.assertEqual(os.fstat(fd).st_ino, os.fstat(self.loss.fileno()).st_ino)
            self.assertEqual(set(live_fds()) - set(before), {str(fd)})
            self.assertFalse(observed.get_inheritable())
            self.assertTrue(self.loss.get_inheritable())
            self.assertEqual(os.get_blocking(self.loss.fileno()), mode)
            self.writer.close()
            self.assertEqual(observed.recv(1, socket.MSG_DONTWAIT), b"")
            self.assertEqual(observed.recv(1), b"")
        self.assert_closed(fd)
        self.assertEqual(live_fds(), {k: v for k, v in before.items()
                                      if k != str(writer_fd)})
        self.assertIsNone(P.receive_one(self.recv))

    def test_empty_and_wrong_payload_still_close_installed_fds(self):
        for payload in (b"", b"DF-", b"DF-A0", FRAME + b"x"):
            with self.subTest(payload=payload):
                self.send_offer(payload)
                self.deny()

    def test_queued_while_live_but_retired_before_receive(self):
        with self.assertRaises(BlockingIOError):
            self.loss.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        self.send_offer()
        self.writer.close()
        self.deny()
        self.assertEqual(self.loss.recv(1, socket.MSG_DONTWAIT), b"")
        self.assertEqual(self.loss.recv(1, socket.MSG_DONTWAIT), b"")

    def test_unexpected_readable_data_is_rejected_without_consuming(self):
        self.send_offer()
        self.writer.sendall(b"x")
        self.deny()
        self.assertEqual(self.loss.recv(1, socket.MSG_DONTWAIT), b"x")

    def test_valid_payload_without_rights(self):
        self.send_offer(descriptors=())
        self.deny()

    def test_many_rights_deny_even_if_kernel_coalesces_or_truncates(self):
        fd = self.loss.fileno()
        self.assertEqual(self.send.sendmsg([FRAME], [self.rights(fd), self.rights(fd)]), 5)
        self.deny()
        self.send_offer(descriptors=(fd, fd, fd))
        self.deny()
        os.fstat(fd)

    def test_wrong_socket_shape_and_non_socket(self):
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        for fd in (self.recv.fileno(), read):
            with self.subTest(fd=fd):
                self.send_offer(descriptors=(fd,))
                self.deny()
                os.fstat(fd)

    def test_unexpected_or_partial_control_record_still_closes_rights(self):
        for records_kind in ("unexpected", "partial"):
            with self.subTest(records_kind=records_kind):
                duplicate = os.dup(self.loss.fileno())
                rights_bytes = array.array("i", [duplicate]).tobytes()
                records = [
                    (socket.SOL_SOCKET, socket.SCM_RIGHTS,
                     rights_bytes + (b"X" if records_kind == "partial" else b"")),
                ]
                if records_kind == "unexpected":
                    records.insert(0, (socket.SOL_SOCKET, -1, b"a"))
                with self.assertRaises(P.OfferRejected):
                    P._consume_frame(FRAME, records, 0, None)
                self.assert_closed(duplicate)
                os.fstat(self.loss.fileno())

    def test_unexpected_fd_bearing_pidfd_records_are_closed_before_denial(self):
        for kind in P._SCM_PIDFDS:
            with self.subTest(kind=kind):
                # A real installed copy for each record without requiring a child.
                copy1 = os.dup(self.loss.fileno())
                copy2 = os.dup(self.loss.fileno())
                records = [
                    (socket.SOL_SOCKET, kind, array.array("i", [copy1]).tobytes()),
                    (socket.SOL_SOCKET, socket.SCM_RIGHTS,
                     array.array("i", [copy2]).tobytes()),
                ]
                with self.assertRaises(P.OfferRejected):
                    P._consume_frame(FRAME, records, 0, None)
                self.assert_closed(copy1)
                self.assert_closed(copy2)
                os.fstat(self.loss.fileno())

    def test_pidfd_control_guard_does_not_consume_packet(self):
        self.send_offer()
        with patch.object(P, "_pidfd_options_disabled", return_value=False):
            with self.assertRaises(P.OfferRejected):
                P.receive_one(self.recv)
        with P.receive_one(self.recv):
            pass

    def test_enabling_pidfd_delivery_fails_closed_when_kernel_supports_it(self):
        option = P._SO_PASSPIDFDS[0]
        try:
            self.recv.setsockopt(socket.SOL_SOCKET, option, 1)
        except OSError as error:
            if error.errno != errno.ENOPROTOOPT:
                raise
            self.assertTrue(P._pidfd_options_disabled(self.recv))
            return
        self.assertFalse(P._pidfd_options_disabled(self.recv))
        with self.assertRaises(P.OfferRejected):
            P.receive_one(self.recv)

    def test_non_atomic_inheritable_example_is_rejected_without_repair(self):
        raw = os.dup(self.loss.fileno())
        os.set_inheritable(raw, True)
        records = [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                    array.array("i", [raw]).tobytes())]
        with self.assertRaises(P.OfferRejected):
            P._consume_frame(FRAME, records, 0, None)
        self.assert_closed(raw)

    def test_duplication_failure_closes_allocated_and_received_descriptors(self):
        self.send_offer()
        with patch.object(P.os, "dup2", side_effect=OSError(errno.EMFILE, "fixture")):
            self.deny()

    def test_socket_inspection_failure_closes_allocated_and_received_descriptors(self):
        self.send_offer()
        verify = P._anonymous_connected

        def inspection(sock, kind):
            if kind == socket.SOCK_STREAM:
                raise OSError(errno.ENOTCONN, "fixture")
            return verify(sock, kind)

        with patch.object(P, "_anonymous_connected", side_effect=inspection):
            self.deny()

    def test_fails_closed_before_consuming_nonconforming_control(self):
        a, b = self.pair(socket.SOCK_STREAM)
        b.setblocking(False)
        a.sendall(b"x")
        with self.assertRaises(P.OfferRejected):
            P.receive_one(b)
        self.assertEqual(b.recv(1), b"x")
        self.recv.setblocking(True)
        self.send_offer()
        with self.assertRaises(P.OfferRejected):
            P.receive_one(self.recv)
        self.recv.setblocking(False)
        with P.receive_one(self.recv):
            pass

    def test_no_packet_reports_pending_without_consuming_later_packet(self):
        self.assertIsNone(P.receive_one(self.recv))
        self.send_offer()
        with P.receive_one(self.recv):
            pass
        self.assertIsNone(P.receive_one(self.recv))
