import asyncio
import os
import socket
import sys
import unittest

from dataforge_workbench.local_serving_v11._native_cancel import NativeCancel
from dataforge_workbench.local_serving_v11.desktop_stock_loss import StockLossReader
from dataforge_workbench.local_serving_v11.owner import Attempt, Binding, Cancel, Unavailable


@unittest.skipUnless(sys.platform == "linux", "uses Linux native receipt sockets")
class NativeCancelTests(unittest.TestCase):
    ID = "chatcmpl-" + "a" * 32

    def setUp(self):
        self.ours, self.peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(self.peer.close)
        self.addCleanup(self.ours.close)
        self.ours.setblocking(False)
        self.peer.settimeout(.5)
        self.binding = Binding(object(), object(), object(), object(), 1)
        self.attempt = Attempt(self.binding)
        self.alive = True
        self.now = 10
        self.proof = NativeCancel(self.ours, self.binding,
                                  lambda b: b is self.binding and self.alive, lambda: self.now)
        self.ticket = Cancel(self.attempt)

    def active(self):
        self.peer.send(f"DF15/1 ACTIVE 0 11 {self.ID}".encode())
        self.assertTrue(self.proof.bind_text(self.attempt, self.ID))

    def request(self):
        self.active()
        self.proof.request(self.ticket)
        packet = self.peer.recv(160)
        self.assertTrue(packet.startswith(f"DF15/1 CANCEL 0 11 {self.ID} ".encode()))
        return packet.removeprefix(b"DF15/1 CANCEL ")

    def test_stock_loss_and_native_receipts_keep_their_original_channels(self):
        if os.uname().machine != "x86_64":
            self.skipTest("Desktop stock loss is Linux x86_64 only")
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        channel, fence = object(), object()

        async def adopt(endpoint):
            return StockLossReader.open(endpoint=endpoint, origin_loop=loop,
                                        channel=channel, fence=fence, enabled=True)

        # Refusing the receipt channel must preserve even an already queued ACTIVE.
        self.peer.send(f"DF15/1 ACTIVE 0 11 {self.ID}".encode())
        self.assertIsNone(loop.run_until_complete(adopt(self.ours)))
        self.assertTrue(self.proof.bind_text(self.attempt, self.ID))

        # Conversely, a nonblocking stock stream must remain with the loss reader.
        writer, endpoint = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with writer, endpoint:
            writer.shutdown(socket.SHUT_RD)
            endpoint.shutdown(socket.SHUT_WR)
            endpoint.setblocking(False)
            with self.assertRaises(Unavailable):
                NativeCancel(endpoint, self.binding, lambda b: b is self.binding, lambda: self.now)
            reader = loop.run_until_complete(adopt(endpoint))
            self.assertIsNotNone(reader)
            self.assertTrue(reader.retire(channel=channel, fence=fence))

    def replace_on_observation(self, *, after_cleanup=False):
        replacement, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(replacement.close)
        self.addCleanup(peer.close)
        replacement.setblocking(False)
        peer.setblocking(False)
        original = self.proof._observe

        def observe(binding):
            live = original(binding)
            if not after_cleanup or all(self.proof.audit):
                # Same Python socket and fd, different endpoint when observe returns.
                os.dup2(replacement.fileno(), self.ours.fileno(), inheritable=False)
            return live

        self.proof._observe = observe
        return peer

    def test_replaced_during_observation_does_not_consume_active(self):
        peer = self.replace_on_observation()
        active = f"DF15/1 ACTIVE 0 11 {self.ID}".encode()
        peer.send(active)
        with self.assertRaises(Unavailable):
            self.proof.bind_text(self.attempt, self.ID)
        self.assertEqual(self.ours.recv(160), active)

    def test_replaced_during_observation_does_not_receive_cancel(self):
        self.active()
        peer = self.replace_on_observation()
        with self.assertRaises(Unavailable):
            self.proof.request(self.ticket)
        with self.assertRaises(BlockingIOError):
            peer.recv(160)

    def test_replaced_during_final_observation_cannot_confirm_idle(self):
        suffix = self.request()
        self.peer.send(b"DF15/1 CANCEL_APPLIED " + suffix)
        self.peer.send(b"DF15/1 QUIESCENT " + suffix)
        self.assertIsNone(self.proof.poll(self.ticket))
        self.proof.retire(self.attempt)
        self.replace_on_observation(after_cleanup=True)
        with self.assertRaises(Unavailable):
            self.proof.poll(self.ticket)
        self.assertEqual(self.proof.audit, (True, True, True))

    def test_ack_pair_without_reader_retirement_not_idle(self):
        suffix = self.request()
        self.peer.send(b"DF15/1 CANCEL_APPLIED " + suffix)
        self.peer.send(b"DF15/1 QUIESCENT " + suffix)
        self.assertIsNone(self.proof.poll(self.ticket))
        self.assertIsNone(self.proof.poll(self.ticket))
        self.proof.retire(self.attempt)
        self.assertIs(self.proof.poll(self.ticket).cancellation, self.ticket)

    def test_reader_retirement_without_native_ack_not_idle(self):
        self.request()
        self.proof.retire(self.attempt)
        self.assertIsNone(self.proof.poll(self.ticket))

    def test_bad_nonce_poisoned_even_if_later_correct(self):
        suffix = self.request()
        self.peer.send(b"DF15/1 CANCEL_APPLIED " + suffix + b"!")
        with self.assertRaises(Unavailable):
            self.proof.poll(self.ticket)
        self.peer.send(b"DF15/1 CANCEL_APPLIED " + suffix)
        with self.assertRaises(Unavailable):
            self.proof.poll(self.ticket)

    def test_foreign_and_reordered_receipt_fail_closed(self):
        suffix = self.request()
        self.peer.send(b"DF15/1 QUIESCENT " + suffix)
        with self.assertRaises(Unavailable):
            self.proof.poll(self.ticket)

    def test_lost_worker_invalidates_correct_receipt(self):
        suffix = self.request()
        self.alive = False
        self.peer.send(b"DF15/1 CANCEL_APPLIED " + suffix)
        with self.assertRaises(Unavailable):
            self.proof.poll(self.ticket)

    def test_binding_cannot_change_before_receipt(self):
        self.request()
        with self.assertRaises(Unavailable):
            self.proof.poll(Cancel(self.attempt))

    def test_absolute_deadline_not_refreshed(self):
        suffix = self.request()
        self.now += 1
        self.peer.send(b"DF15/1 CANCEL_APPLIED " + suffix)
        self.proof.poll(self.ticket)
        self.now += 1
        self.peer.send(b"DF15/1 QUIESCENT " + suffix)
        with self.assertRaises(Unavailable):
            self.proof.poll(self.ticket)

    def test_mismatched_completion_cannot_bind(self):
        self.peer.send(f"DF15/1 ACTIVE 0 11 {self.ID}".encode())
        with self.assertRaises(Unavailable):
            self.proof.bind_text(self.attempt, self.ID + "b")

    def test_oversized_packet_cannot_bind(self):
        self.peer.send(f"DF15/1 ACTIVE 0 11 {self.ID}".encode() + b"x" * 160)
        with self.assertRaises(Unavailable):
            self.proof.bind_text(self.attempt, self.ID)
