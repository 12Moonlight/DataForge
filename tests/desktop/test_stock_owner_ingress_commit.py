"""Committed stock ingress; local descriptor pair, never a real worker."""
import asyncio
from pathlib import Path
import os
import socket
import sys
from threading import Thread
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import desktop_lifecycle as lifecycle


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64", "Linux x64")
class CommitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.scope = dict(channel=object(), fence=object())
        self.pick = dict(view=object(), snapshot=object(), generation=1)
        self.starts = 0
        self.loss = []
        self.lease = object()
        self.path = Path("/synthetic/stock")
        self.host = lifecycle.StockBootstrap(
            origin_loop=self.loop, **self.pick,
            model=self.path, stamp=(1, 2, 3, 4, 5), quit_token=object(),
            native_current=lambda: True, seal_retired=lambda: self.loss.append(True),
            max_handoff_s=3, enabled=True, **self.scope)
        self.addCleanup(self.host.retire, **self.scope)
        self.retained = []

        async def launch_stock(**kwargs):
            self.starts += 1
            return self.lease
        self.enterContext(patch.object(lifecycle, "launch_stock", launch_stock))

    def post(self, **callbacks):
        writer, endpoint = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.writer = writer
        self.offered_cookie = lifecycle._observe_owned_cookie(endpoint)
        self.addCleanup(writer.close)
        self.addCleanup(endpoint.close)
        writer.shutdown(socket.SHUT_RD)
        endpoint.shutdown(socket.SHUT_WR)
        returned = []

        def deliver():
            returned.append(self.host.post_from_thread(
                owned_endpoint=endpoint, runtime=self.path, archive=self.path,
                handoff_remaining_s=2, **callbacks, **self.scope))

        thread = Thread(target=deliver, daemon=True)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(returned, [None])

    def retain(self, offer):
        self.retained.append(offer)
        return True

    def take(self, offer, **overrides):
        return self.host.take_confirmation(offer, **{**self.scope, **overrides})

    async def park(self, **overrides):
        args = dict(retain=self.retain, hold_for_confirmation=True)
        args.update(overrides)
        self.post(**args)
        await asyncio.sleep(0)
        (offer,) = self.retained
        return offer

    async def check_order(self, factory):
        phases = []
        receive = self.host._receive

        def retain(offer):
            phases.append(("retained", self.take(offer), self.starts))
            return self.retain(offer)

        def observe_return(*args, **kwargs):
            result = receive(*args, **kwargs)
            phases.append(("returned", self.starts))
            return result

        with patch.object(self.host, "_receive", observe_return):
            self.post(retain=retain, hold_for_confirmation=True)
            self.assertEqual(phases, [])
            original = self.loop.get_task_factory()
            self.loop.set_task_factory(factory)
            try:
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            finally:
                self.loop.set_task_factory(original)

        (offer,) = self.retained
        self.assertEqual(phases, [("retained", None, 0), ("returned", 0)])
        self.assertFalse(offer.task.done())
        self.assertEqual(self.starts, 0)
        self.assertIsNone(self.take(offer, channel=object()))
        self.assertIsNone(self.take(offer, fence=object()))
        self.assertIsNone(self.take(lifecycle.PendingStockLaunch(offer.marker, offer.task)))
        confirmation = self.take(offer)
        self.assertIs(type(confirmation), lifecycle.CommittedStockIngress)
        self.assertIsNone(self.take(offer))
        await self.assert_recorded_not_activated(offer, confirmation)
        self.assertTrue(self.host.retire(**self.scope))
        await self.assert_retired(offer)

    async def test_default_owner_loop_post_return_one_shot(self):
        await self.check_order(None)

    @unittest.skipUnless(hasattr(asyncio, "eager_task_factory"), "Python 3.12 eager")
    async def test_eager_owner_loop_post_return_one_shot(self):
        await self.check_order(asyncio.eager_task_factory)

    async def test_legacy_retention_never_offers_a_confirmation(self):
        offer = await self.park(hold_for_confirmation=False)
        self.assertIsNone(self.take(offer))
        self.assertIs(await offer.task, self.lease)
        self.assertIsNone(self.take(offer))

    async def test_direct_accept_keeps_legacy_nonheld_launch(self):
        writer, endpoint = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(writer.close)
        self.addCleanup(endpoint.close)
        writer.shutdown(socket.SHUT_RD)
        endpoint.shutdown(socket.SHUT_WR)
        offer = self.host.accept(
            owned_endpoint=endpoint, runtime=self.path, archive=self.path,
            handoff_remaining_s=2, **self.scope)
        self.assertIs(type(offer), lifecycle.PendingStockLaunch)
        self.assertIsNone(self.take(offer))
        self.assertIs(await offer.task, self.lease)
        self.assertEqual(self.starts, 1)

    def correlate(self, confirmation, offer, **overrides):
        return self.host.take_reader_correlation(
            confirmation, offer, **{**self.scope, **self.pick, **overrides})

    async def test_exact_current_receipt_correlates_adopted_kernel_reader_once(self):
        offer = await self.park()
        receipt = self.take(offer)
        self.assertIsNotNone(receipt)
        # A different real kernel peer is not the received read half.
        self.assertIsNotNone(self.offered_cookie)
        self.assertNotEqual(self.offered_cookie, lifecycle._observe_owned_cookie(self.writer))
        # New document, changed selection generation, aliases and mismatched
        # bootstrap handles must not retire or spend the current candidate.
        for override in ({"channel": object()}, {"fence": object()}, {"view": object()},
                         {"snapshot": object()}, {"generation": 2}, {"generation": True}):
            with self.subTest(scope=override):
                self.assertIsNone(self.correlate(receipt, offer, **override))
        self.assertIsNone(self.correlate(receipt, lifecycle.PendingStockLaunch(offer.marker, offer.task)))
        self.assertEqual(self.correlate(receipt, offer), self.offered_cookie)
        self.assertIsNone(self.correlate(receipt, offer))
        await self.assert_recorded_not_activated(offer, receipt)
        self.assertTrue(self.host.retire(**self.scope))
        await self.assert_retired(offer)

    async def test_previous_receipt_cannot_bind_replacement_even_with_same_native_labels(self):
        stale_offer = await self.park()
        stale_receipt = self.take(stale_offer)
        self.assertIsNotNone(stale_receipt)
        self.assertTrue(self.host.retire(**self.scope))
        await self.assert_retired(stale_offer)
        self.loss.clear()
        self.retained.clear()
        # A distinct bootstrap and kernel reader are not the original session,
        # even if the caller reuses all selection handles and generation.
        self.host = lifecycle.StockBootstrap(
            origin_loop=self.loop, **self.pick, model=self.path,
            stamp=(1, 2, 3, 4, 5), quit_token=object(), native_current=lambda: True,
            seal_retired=lambda: self.loss.append(True), max_handoff_s=3, enabled=True,
            **self.scope)
        self.addCleanup(self.host.retire, **self.scope)
        current_offer = await self.park()
        current_receipt = self.take(current_offer)
        self.assertIsNotNone(current_receipt)
        self.assertIsNone(self.correlate(stale_receipt, current_offer))
        self.assertIsNone(self.correlate(current_receipt, stale_offer))
        self.assertEqual(self.correlate(current_receipt, current_offer), self.offered_cookie)
        await self.assert_recorded_not_activated(current_offer, current_receipt)
        self.assertTrue(self.host.retire(**self.scope))
        await self.assert_retired(current_offer)

    async def test_foreign_loop_and_reentry_cannot_spend_current_correlation(self):
        offer = await self.park()
        receipt = self.take(offer)

        async def check_off_loop():
            self.assertIsNot(asyncio.get_running_loop(), self.loop)
            return self.correlate(receipt, offer)

        self.assertIsNone(await asyncio.to_thread(lambda: asyncio.run(check_off_loop())))
        reentered = []
        original = self.host._native_current

        def native_current():
            reentered.append(self.correlate(receipt, offer))
            return original()

        with patch.object(self.host, "_native_current", native_current):
            self.assertEqual(self.correlate(receipt, offer), self.offered_cookie)
        self.assertEqual(reentered, [None, None])
        await self.assert_recorded_not_activated(offer, receipt)
        self.assertTrue(self.host.retire(**self.scope))
        await self.assert_retired(offer)

    async def test_unavailable_cookie_never_recovers_historical_receipt_into_ack(self):
        with patch.object(lifecycle, "_observe_owned_cookie", return_value=None):
            offer = await self.park()
        receipt = self.take(offer)
        await self.assert_recorded_not_activated(offer, receipt)
        self.assertIsNone(self.correlate(receipt, offer))
        await self.assert_retired(offer)

    async def test_cutoff_after_read_keeps_past_receipt_from_becoming_current(self):
        with patch.object(lifecycle.Timer, "start"), patch.object(lifecycle, "time") as clock:
            clock.monotonic.return_value = 10.
            offer = await self.park()
            receipt = self.take(offer)
            await self.assert_recorded_not_activated(offer, receipt)
            original = offer.marker._retained_reader_cookie

            def cross_cutoff():
                cookie = original()
                self.assertEqual(cookie, self.offered_cookie)
                clock.monotonic.return_value = 12.
                return cookie

            with patch.object(offer.marker, "_retained_reader_cookie", cross_cutoff):
                self.assertIsNone(self.correlate(receipt, offer))
            await self.assert_retired(offer)

    async def test_eof_after_receipt_is_not_an_owner_correlation(self):
        offer = await self.park()
        receipt = self.take(offer)
        self.writer.close()
        self.assertIsNone(self.correlate(receipt, offer))
        await self.assert_retired(offer)

    async def test_cancel_after_receipt_is_not_an_owner_correlation(self):
        offer = await self.park()
        receipt = self.take(offer)
        offer.task.cancel()
        self.assertIsNone(self.correlate(receipt, offer))
        await self.assert_retired(offer)

    async def assert_recorded_not_activated(self, offer, confirmation):
        await asyncio.sleep(0)
        self.assertIs(type(confirmation), lifecycle.CommittedStockIngress)
        self.assertIs(self.host._recorded, confirmation)
        self.assertIs(self.host._held.offer, offer)
        self.assertFalse(self.host._held.start.done())
        self.assertFalse(offer.task.done())
        self.assertEqual(self.starts, 0)
        self.assertEqual(self.loss, [])

    async def assert_retired(self, offer):
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(offer.task, 2)
        self.assertFalse(offer.marker.current())
        self.assertIsNone(self.host._recorded)
        self.assertIsNone(self.host._held)
        self.assertIsNone(self.take(offer))
        self.assertEqual(self.starts, 0)
        self.assertEqual(self.loss, [True])

    async def test_expired_exact_offer_cannot_be_consumed(self):
        with patch.object(lifecycle.Timer, "start"), patch.object(lifecycle, "time") as clock:
            clock.monotonic.return_value = 10.
            offer = await self.park()
            self.assertEqual(self.host._deadline, 12.)
            clock.monotonic.return_value = 12.
            self.assertIsNone(self.take(offer))
        await self.assert_retired(offer)

    async def test_late_retain_cannot_publish_any_confirmation(self):
        with patch.object(lifecycle.Timer, "start"), patch.object(lifecycle, "time") as clock:
            clock.monotonic.return_value = 10.

            def retain(offer):
                self.retain(offer)
                clock.monotonic.return_value = 12.
                return True

            offer = await self.park(retain=retain)
            self.assertIsNone(self.take(offer))
        await self.assert_retired(offer)

    async def test_peer_eof_closes_held_confirmation_before_consumption(self):
        offer = await self.park()
        self.writer.close()
        self.assertIsNone(self.take(offer))
        await self.assert_retired(offer)

    async def test_cancelled_retained_task_cannot_publish_confirmation(self):
        offer = await self.park()
        offer.task.cancel()
        self.assertIsNone(self.take(offer))
        await self.assert_retired(offer)

    async def test_walk_away_uses_original_watchdog_and_cancels_parked_task(self):
        with patch.object(lifecycle.Timer, "start"):
            offer = await self.park()
            self.assertIsNotNone(self.host._watchdog)
            self.assertFalse(self.host._bound)
            await asyncio.to_thread(self.host._expire)
        await self.assert_retired(offer)

    async def test_native_callback_reentry_does_not_consume_or_retire(self):
        offer = await self.park()
        nested = []
        original = self.host._native_current

        def current():
            nested.append(self.take(offer))
            return original()

        with patch.object(self.host, "_native_current", current):
            confirmation = self.take(offer)
        self.assertEqual(nested, [None])
        await self.assert_recorded_not_activated(offer, confirmation)
        self.assertTrue(self.host.retire(**self.scope))
        await self.assert_retired(offer)

    async def test_foreign_running_loop_does_not_consume_exact_offer(self):
        self.post(retain=self.retain, hold_for_confirmation=True)
        await asyncio.sleep(0)
        (offer,) = self.retained
        outcome = []

        def take_from_foreign_loop():
            async def attempt():
                return (asyncio.get_running_loop(),
                        self.host.take_confirmation(offer, **self.scope))

            try:
                outcome.append(asyncio.run(attempt()))
            except Exception as error:
                outcome.append(error)

        thread = Thread(target=take_from_foreign_loop, daemon=True)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        (result,) = outcome
        self.assertIsInstance(result, tuple)
        other_loop, foreign_confirmation = result
        self.assertIsNot(other_loop, asyncio.get_running_loop())
        self.assertIsNone(foreign_confirmation)
        self.assertFalse(offer.task.done())
        self.assertEqual(self.starts, 0)

        confirmation = self.host.take_confirmation(offer, **self.scope)
        await self.assert_recorded_not_activated(offer, confirmation)
        self.assertTrue(self.host.retire(**self.scope))
        await self.assert_retired(offer)

    async def test_peer_eof_after_recorded_receipt_retires_without_launch(self):
        offer = await self.park()
        confirmation = self.take(offer)
        await self.assert_recorded_not_activated(offer, confirmation)
        self.writer.close()
        await self.assert_retired(offer)

    async def test_original_watchdog_stays_armed_after_recording(self):
        with patch.object(lifecycle.Timer, "start"):
            offer = await self.park()
            timer = self.host._watchdog
            deadline = self.host._deadline
            confirmation = self.take(offer)
            await self.assert_recorded_not_activated(offer, confirmation)
            self.assertIs(self.host._watchdog, timer)
            self.assertEqual(self.host._deadline, deadline)
            self.assertFalse(timer.finished.is_set())
            await asyncio.to_thread(self.host._expire)
        await self.assert_retired(offer)

    async def test_cancel_after_recorded_receipt_does_not_release_launch(self):
        offer = await self.park()
        confirmation = self.take(offer)
        await self.assert_recorded_not_activated(offer, confirmation)
        offer.task.cancel()
        await self.assert_retired(offer)
