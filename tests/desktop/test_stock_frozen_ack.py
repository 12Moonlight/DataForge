"""Scoped Owner reply sink using controlled sockets only, not a packaged issuer."""
import asyncio
from dataclasses import replace
import os
from pathlib import Path
import socket
import sys
import time
from threading import Thread
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import desktop_stock_bootstrap as B
from dataforge_workbench.local_serving_v11 import desktop_stock_frozen_ack as A
from dataforge_workbench.local_serving_v11 import desktop_stock_loss as L


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64", "Linux x64")
class FrozenReplyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.scope = dict(channel=object(), fence=object())
        self.pick = dict(view=object(), snapshot=object(), generation=7)
        self.retained = []
        self.starts = 0
        self.model = Path("/synthetic/stock")

        async def unexpected_launch(**kwargs):
            self.starts += 1
            raise AssertionError("reply must not release the launch gate")

        self.enterContext(patch.object(B, "launch_stock", unexpected_launch))
        self.host = self.stock()

    def stock(self):
        stock = B.StockBootstrap(
            origin_loop=self.loop, model=self.model, stamp=(1, 2, 3, 4, 5), quit_token=object(),
            native_current=lambda: True, seal_retired=lambda: None,
            max_handoff_s=10, enabled=True, **self.scope, **self.pick,
        )
        self.addCleanup(stock.retire, **self.scope)
        return stock

    async def park(self, *, retain=None):
        writer, reader = socket.socketpair()
        self.addCleanup(writer.close)
        self.addCleanup(reader.close)
        writer.shutdown(socket.SHUT_RD)
        reader.shutdown(socket.SHUT_WR)
        self.writer = writer
        self.cookie = L._observe_owned_cookie(reader)
        self.assertGreater(self.cookie, 0)
        accepted = []

        def record(offer):
            accepted.append(offer)
            if retain is not None:
                retain(offer)
            return True

        thread = Thread(
            target=self.host.post_from_thread,
            kwargs=dict(owned_endpoint=reader, runtime=self.model, archive=self.model,
                        handoff_remaining_s=8, hold_for_confirmation=True, retain=record,
                        **self.scope),
            daemon=True,
        )
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        await asyncio.sleep(0)
        (offer,) = accepted
        return offer

    def binding(self, offer, **overrides):
        base = dict(
            loop=self.loop, stock=self.host, offer=offer, confirmation=None,
            tag=bytes(range(16)), not_after_ns=time.monotonic_ns() + 4_000_000_000,
            **self.scope, **self.pick,
        )
        return A._FrozenReplyBinding(**(base | overrides))

    def receive(self, binding, **options):
        tx, rx = socket.socketpair(socket.AF_UNIX, options.get("kind", socket.SOCK_DGRAM))
        self.addCleanup(tx.close)
        self.addCleanup(rx.close)
        rx.setblocking(False)
        tx.settimeout(options.get("timeout", 0.0))
        tx.set_inheritable(options.get("inheritable", False))
        return A._FrozenReplySession(A._SEAL, binding, owned_control=tx), tx, rx

    def emit(self, session):
        # Inject only the already-approved app-mode condition for this unit
        # sink; no real production caller or proof provider is installed.
        with patch.object(A, "_packaged_linux", return_value=True):
            return A._emit_frozen_owner_reply(session)

    def no_packet(self, peer):
        with self.assertRaises(BlockingIOError):
            peer.recv(64)

    def assert_parked(self, offer):
        self.assertEqual(self.starts, 0)
        self.assertFalse(offer.task.done())
        self.assertIs(self.host._held.offer, offer)
        self.assertFalse(self.host._held.start.done())

    async def test_one_exact_packet_and_no_activation(self):
        offer = await self.park()
        confirmation = self.host.take_confirmation(offer, **self.scope)
        binding = self.binding(offer, confirmation=confirmation)
        session, tx, rx = self.receive(binding)
        self.assertTrue(self.emit(session))
        self.assertEqual(tx.fileno(), -1)
        payload, ancillary, flags, _ = rx.recvmsg(64, 256)
        self.assertEqual(payload, b"DF-O1" + binding.tag + self.cookie.to_bytes(8, "big"))
        self.assertEqual((ancillary, flags), ([], 0))
        self.assertFalse(self.emit(session))
        self.no_packet(rx)
        duplicate, repeat_tx, repeat_rx = self.receive(binding)
        self.assertFalse(self.emit(duplicate))
        self.assertEqual(repeat_tx.fileno(), -1)
        self.no_packet(repeat_rx)
        self.assert_parked(offer)

    async def test_no_provider_source_entry_or_early_retain_can_emit(self):
        self.assertFalse(A._emit_frozen_owner_reply(None))
        early = []

        def retain(offer):
            confirmation = self.host.take_confirmation(offer, **self.scope)
            session, tx, rx = self.receive(self.binding(offer, confirmation=confirmation))
            early.append((confirmation, self.emit(session), tx, rx))

        offer = await self.park(retain=retain)
        [(confirmation, emitted, tx, rx)] = early
        self.assertIsNone(confirmation)
        self.assertFalse(emitted)
        self.assertEqual(tx.fileno(), -1)
        self.no_packet(rx)

        confirmation = self.host.take_confirmation(offer, **self.scope)
        binding = self.binding(offer, confirmation=confirmation)
        session, tx, rx = self.receive(binding)
        self.assertFalse(A._emit_frozen_owner_reply(session))
        self.assertEqual(tx.fileno(), -1)
        self.no_packet(rx)
        self.assertFalse(self.host._correlated)
        self.assert_parked(offer)

    async def test_foreign_owner_loop_and_wrong_exact_scope_cannot_consume_current(self):
        offer = await self.park()
        confirmation = self.host.take_confirmation(offer, **self.scope)
        binding = self.binding(offer, confirmation=confirmation)
        for change in (dict(channel=object()), dict(view=object()), dict(fence=object()),
                       dict(snapshot=object()), dict(generation=8), dict(generation=True),
                       dict(offer=B.PendingStockLaunch(offer.marker, offer.task))):
            with self.subTest(fields=tuple(change)):
                session, tx, rx = self.receive(replace(binding, **change))
                self.assertFalse(self.emit(session))
                self.assertEqual(tx.fileno(), -1)
                self.no_packet(rx)

        session, tx, rx = self.receive(binding)

        async def foreign():
            self.assertIsNot(asyncio.get_running_loop(), self.loop)
            return self.emit(session)

        self.assertFalse(await asyncio.to_thread(lambda: asyncio.run(foreign())))
        self.assertEqual(tx.fileno(), -1)
        self.no_packet(rx)
        self.assertFalse(self.host._correlated)
        self.assert_parked(offer)

    async def test_previous_bootstrap_and_exact_labels_do_not_accept_stale_confirmation(self):
        old_offer = await self.park()
        old_confirmation = self.host.take_confirmation(old_offer, **self.scope)
        self.assertIsNotNone(old_confirmation)
        self.host.retire(**self.scope)
        with self.assertRaises(asyncio.CancelledError):
            await old_offer.task

        self.host = self.stock()
        offer = await self.park()
        current_confirmation = self.host.take_confirmation(offer, **self.scope)
        self.assertIsNotNone(current_confirmation)
        session, tx, rx = self.receive(self.binding(offer, confirmation=old_confirmation))
        self.assertFalse(self.emit(session))
        self.assertEqual(tx.fileno(), -1)
        self.no_packet(rx)
        self.assertFalse(self.host._correlated)
        self.assert_parked(offer)

    async def test_elapsed_absolute_native_cutoff_is_never_renewed_at_write(self):
        offer = await self.park()
        confirmation = self.host.take_confirmation(offer, **self.scope)
        for clock, spent in (([20], False), ([10, 20], True)):
            with self.subTest(spend=spent):
                session, tx, rx = self.receive(self.binding(
                    offer, confirmation=confirmation, not_after_ns=20,
                ))
                with patch.object(A, "time") as stamp:
                    stamp.monotonic_ns.side_effect = iter(clock)
                    self.assertFalse(self.emit(session))
                self.assertEqual(tx.fileno(), -1)
                self.no_packet(rx)
                self.assertIs(self.host._correlated, spent)
        self.assert_parked(offer)

    async def test_reader_loss_after_local_correlation_preempts_the_send(self):
        offer = await self.park()
        confirmation = self.host.take_confirmation(offer, **self.scope)
        session, tx, rx = self.receive(self.binding(offer, confirmation=confirmation))
        take = self.host.take_reader_correlation

        def correlate_and_lose(*args, **kwargs):
            value = take(*args, **kwargs)
            self.assertEqual(value, self.cookie)
            self.writer.close()
            return value

        with patch.object(self.host, "take_reader_correlation", side_effect=correlate_and_lose):
            self.assertFalse(self.emit(session))
        self.assertEqual(tx.fileno(), -1)
        self.no_packet(rx)
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(offer.task, 2)
        self.assertEqual(self.starts, 0)

    async def test_bad_transport_or_wrong_tag_is_closed_without_attempting_correlation(self):
        offer = await self.park()
        confirmation = self.host.take_confirmation(offer, **self.scope)
        binding = self.binding(offer, confirmation=confirmation)
        for options in (dict(kind=socket.SOCK_STREAM), dict(timeout=.1), dict(inheritable=True)):
            with self.subTest(options=options):
                session, tx, _ = self.receive(binding, **options)
                self.assertFalse(self.emit(session))
                self.assertEqual(tx.fileno(), -1)
        for tag in (b"short", bytearray(16)):
            session, tx, rx = self.receive(replace(binding, tag=tag))
            self.assertFalse(self.emit(session))
            self.assertEqual(tx.fileno(), -1)
            self.no_packet(rx)
        self.assertFalse(self.host._correlated)
        self.assert_parked(offer)

    async def test_failed_nonblocking_send_does_not_retry_or_release_worker(self):
        offer = await self.park()
        confirmation = self.host.take_confirmation(offer, **self.scope)
        binding = self.binding(offer, confirmation=confirmation)
        session, tx, rx = self.receive(binding)
        rx.close()
        self.assertFalse(self.emit(session))
        self.assertEqual(tx.fileno(), -1)
        self.assertTrue(self.host._correlated)
        self.assertFalse(self.emit(session))
        second, repeat_tx, repeat_rx = self.receive(binding)
        self.assertFalse(self.emit(second))
        self.assertEqual(repeat_tx.fileno(), -1)
        self.no_packet(repeat_rx)
        self.assert_parked(offer)
