"""Private native-thread ingress. Real local socketpairs/loop, fixture authority and worker."""
import asyncio
from contextlib import closing
from contextvars import ContextVar
import os
import sys
from threading import Thread
import unittest
from unittest.mock import patch

import test_local_serving_v11_desktop_stock_bootstrap as fixture


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64", "Linux x64")
class IngressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = fixture.BootstrapTests()
        self.f.addCleanup = self.addCleanup
        await self.f.asyncSetUp()
        self.origin = ContextVar("synthetic", default="clean")
        self.retained = []

    def retain(self, offer):
        self.retained.append((offer, asyncio.get_running_loop(), self.origin.get(),
                              offer.marker.current(), self.f.worker.starts))
        return True

    def post(self, host, endpoint, **overrides):
        args = dict(owned_endpoint=endpoint, runtime=self.f.worker.file, archive=self.f.worker.file,
                    handoff_remaining_s=3, retain=self.retain, **self.f.scope)
        args.update(overrides)
        returned = []

        def deliver():
            self.origin.set("foreign")
            returned.append(host.post_from_thread(**args))

        # Keep the Owner loop parked until the transport callback returns.
        thread = Thread(target=deliver, daemon=True)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(returned, [None])  # posting is not an arm receipt

    async def test_only_first_exact_offer_reaches_owner_with_clean_context(self):
        host = self.f.host()
        _, foreign = self.f.pair()
        self.post(host, foreign, channel=object())
        self.assertEqual(foreign.fileno(), -1)
        self.post(host, self.f.pair()[1])
        _, duplicate = self.f.pair()
        self.post(host, duplicate)
        self.assertEqual(duplicate.fileno(), -1)
        self.assertEqual(self.retained, [])
        await asyncio.sleep(0)
        (entry,) = self.retained
        self.assertEqual(entry[1:], (self.f.loop, "clean", True, 0))
        lease = await entry[0].task
        self.assertIsNotNone(lease.model_id)
        self.assertTrue(await lease.quit(self.f.worker.token))
        self.assertEqual((self.f.worker.starts, self.f.worker.stops), (1, 1))
        self.assertEqual(self.f.signals, [])

    async def test_loss_or_abandonment_before_dispatch_never_reaches_retain(self):
        for case in ("retire", "eof", "disabled", "unavailable", "not_running", "queue_error"):
            with self.subTest(case=case), closing(asyncio.new_event_loop()) as stopped:
                self.f.signals.clear()
                loop = stopped if case == "not_running" else self.f.loop
                host = self.f.host(enabled=case != "disabled", origin_loop=loop)
                writer, endpoint = self.f.pair()
                if case == "queue_error":
                    with patch.object(loop, "call_soon_threadsafe", side_effect=RuntimeError):
                        self.post(host, endpoint)
                else:
                    self.post(host, endpoint, retain=None if case == "unavailable" else self.retain)
                if case == "eof":
                    writer.close()
                elif case == "retire":
                    self.assertTrue(host.retire(**self.f.scope))
                if case != "eof":
                    self.assertEqual(endpoint.fileno(), -1)
                await asyncio.sleep(0)
                self.assertEqual(endpoint.fileno(), -1)
                self.assertFalse(self.retained)
                self.f.no_start()

    async def test_no_async_or_same_loop_retention(self):
        async def async_retain(offer):
            return self.retain(offer)

        for case in ("async", "same_loop"):
            with self.subTest(case=case):
                self.f.signals.clear()
                host = self.f.host()
                _, endpoint = self.f.pair()
                if case == "async":
                    self.post(host, endpoint, retain=async_retain)
                else:
                    host.post_from_thread(owned_endpoint=endpoint, runtime=self.f.worker.file,
                                          archive=self.f.worker.file, handoff_remaining_s=3,
                                          retain=self.retain, **self.f.scope)
                await asyncio.sleep(0)
                self.assertEqual(endpoint.fileno(), -1)
                self.assertFalse(self.retained)
                self.f.no_start()

    async def test_stalled_loop_watchdog_alone_closes_queued_endpoint(self):
        self.f.loop.slow_callback_duration = 3
        _, endpoint = self.f.pair()
        self.post(self.f.host(), endpoint, handoff_remaining_s=.25)
        self.assertTrue(self.f.lost.wait(2))
        self.assertEqual(endpoint.fileno(), -1)
        await asyncio.sleep(0)
        self.assertFalse(self.retained)
        self.f.no_start()

    async def test_queue_delay_consumes_original_budget_even_when_timer_is_late(self):
        host = self.f.host()
        _, endpoint = self.f.pair()
        with patch.object(fixture.B.Timer, "start"), patch.object(fixture.B, "time") as clock:
            clock.monotonic.return_value = 10.
            self.post(host, endpoint, handoff_remaining_s=1)
            clock.monotonic.return_value = 11.
            await asyncio.sleep(0)
        self.assertEqual(endpoint.fileno(), -1)
        self.assertFalse(self.retained)
        self.f.no_start()

    async def test_no_launch_when_retention_fails_or_loses_source(self):
        factories = [None]
        if hasattr(asyncio, "eager_task_factory"):
            factories.append(asyncio.eager_task_factory)
        for factory in factories:
            for case in ("refuse", "error", "cancel", "lost", "eof", "stale"):
                with self.subTest(case=case, factory=factory):
                    self.f.signals.clear()
                    self.f.active = True
                    host = self.f.host()
                    writer, endpoint = self.f.pair()

                    def retain(offer):
                        self.retain(offer)
                        if case == "error":
                            raise RuntimeError
                        if case == "cancel":
                            offer.task.cancel()
                        if case == "lost":
                            host.retire(**self.f.scope)
                        if case == "eof":
                            writer.close()
                        if case == "stale":
                            self.f.active = False
                        return 1 if case == "refuse" else True

                    self.post(host, endpoint, retain=retain)
                    original = self.f.loop.get_task_factory()
                    self.f.loop.set_task_factory(factory)
                    try:
                        await asyncio.sleep(0)
                    finally:
                        self.f.loop.set_task_factory(original)
                    (entry,) = self.retained
                    self.retained.clear()
                    self.assertEqual(entry[1:], (self.f.loop, "clean", True, 0))
                    with self.assertRaises(asyncio.CancelledError):
                        await entry[0].task
                    self.assertFalse(entry[0].marker.current())
                    self.f.no_start()
