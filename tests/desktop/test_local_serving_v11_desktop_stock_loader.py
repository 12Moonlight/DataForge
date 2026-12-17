"""Private adopter fixtures only: unnamed local pairs, no launcher or worker."""
import asyncio
import os
from pathlib import Path
import socket
import sys
from threading import Event, Thread, get_ident
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import desktop_lifecycle as L
from dataforge_workbench.local_serving_v11.desktop_lifecycle import StockSelection


class LoaderTests(unittest.TestCase):
    def setUp(self):
        if sys.platform != "linux" or os.uname().machine != "x86_64":
            self.skipTest("Private source-interpreter Linux x64 only")
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.channel, self.fence = object(), object()
        self.retired = []

    def scope(self):
        return dict(channel=self.channel, fence=self.fence)

    def pair(self):
        writer, read = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        writer.shutdown(socket.SHUT_RD)
        read.shutdown(socket.SHUT_WR)
        self.addCleanup(writer.close)
        self.addCleanup(read.close)
        return writer, read

    def adopter(self, **overrides):
        opts = dict(origin_loop=self.loop, **self.scope(),
                    notify_retired=lambda: self.retired.append(True), enabled=True)
        opts.update(overrides)
        adopter = L.StockLossAdopter(**opts)
        self.addCleanup(adopter.retire, **self.scope())
        return adopter

    def on(self, method, *args, loop=None, **opts):
        async def run():
            return method(*args, **opts)
        return (loop or self.loop).run_until_complete(run())

    def adopt(self, adopter, endpoint, **opts):
        settings = dict(**self.scope(), owned_endpoint=endpoint)
        settings.update(opts)
        return self.on(adopter.adopt, **settings)

    def test_default_off_closes_moved_endpoint_and_retires_exact_offer(self):
        _, read = self.pair()
        adopter = self.adopter(enabled=False)
        self.assertIsNone(self.adopt(adopter, read))
        self.assertEqual(read.fileno(), -1)
        self.assertEqual(self.retired, [True])

    def test_frozen_interpreter_never_opens_reader(self):
        _, read = self.pair()
        adopter = self.adopter()
        with patch.object(L.sys, "frozen", True, create=True), patch.object(L.StockLossReader, "open") as opening:
            self.assertIsNone(self.adopt(adopter, read))
            opening.assert_not_called()
        self.assertEqual(read.fileno(), -1)
        self.assertEqual(self.retired, [True])

    def test_foreign_offer_only_closes_its_moved_endpoint(self):
        _, foreign = self.pair()
        _, original = self.pair()
        adopter = self.adopter()
        self.assertIsNone(self.adopt(adopter, foreign, channel=object()))
        self.assertEqual(foreign.fileno(), -1)
        self.assertEqual(self.retired, [])
        marker = self.adopt(adopter, original)
        self.assertTrue(self.on(marker.current))

    def test_wrong_original_loop_retires_first_exact_offer(self):
        _, read = self.pair()
        other = asyncio.new_event_loop()
        self.addCleanup(other.close)
        adopter = self.adopter()
        self.assertIsNone(self.adopt(adopter, read, loop=other))
        self.assertEqual(read.fileno(), -1)
        self.assertEqual(self.retired, [True])
        _, late = self.pair()
        self.assertIsNone(self.adopt(adopter, late))
        self.assertEqual(late.fileno(), -1)
        self.assertEqual(self.retired, [True])

    def test_eof_before_handoff_never_returns_marker(self):
        writer, read = self.pair()
        writer.close()
        adopter = self.adopter()
        self.assertIsNone(self.adopt(adopter, read))
        self.assertEqual(read.fileno(), -1)
        self.assertEqual(self.retired, [True])

    def test_marker_is_armed_before_selection_binds_and_only_one_offer(self):
        _, read = self.pair()
        _, another = self.pair()
        adopter = self.adopter()
        marker = self.adopt(adopter, read)
        self.assertIs(type(marker), L.ArmedStockLoss)
        self.assertTrue(self.on(marker.current))
        self.assertEqual(read.fileno(), -1)
        self.assertIsNone(self.adopt(adopter, another))
        self.assertTrue(self.on(marker.current))
        self.assertEqual(another.fileno(), -1)
        seen = []
        selected = StockSelection(Path("/not-opened-fixture"), (1, 2, 3, 4, 5), object(),
                                  object(), self.fence, 2, marker.current,
                                  marker.arm_supervisor, lambda: None, object())
        self.assertTrue(self.on(selected.arm_loss, lambda: seen.append(True)))
        self.assertFalse(self.on(selected.arm_loss, lambda: seen.append(False)))
        self.assertTrue(adopter.retire(**self.scope()))
        self.assertFalse(self.on(selected.current))
        self.assertEqual(seen, [True])
        self.assertEqual(self.retired, [True])

    def test_lost_after_native_notification_replays_inline(self):
        _, read = self.pair()
        adopter = self.adopter()
        marker = self.adopt(adopter, read)
        self.assertIsNotNone(marker)
        self.assertTrue(adopter.retire(**self.scope()))
        self.assertEqual(self.retired, [True])
        seen = []
        self.assertFalse(self.on(marker.arm_supervisor, lambda: seen.append(get_ident())))
        self.assertEqual(seen, [get_ident()])
        self.assertFalse(self.on(marker.current))

    def test_supervisor_bound_during_loss_waits_for_native_seal(self):
        _, read = self.pair()
        native_entered, finish_native, native_done = Event(), Event(), Event()
        seen = []

        def seal_native():
            native_entered.set()
            if finish_native.wait(5):
                native_done.set()

        adopter = self.adopter(notify_retired=seal_native)
        marker = self.adopt(adopter, read)
        self.assertIsNotNone(marker)
        retirement = Thread(target=adopter.retire, kwargs=self.scope(), daemon=True)
        retirement.start()
        try:
            self.assertTrue(native_entered.wait(2))
            self.assertFalse(self.on(marker.arm_supervisor, lambda: seen.append(native_done.is_set())))
            self.assertFalse(self.on(marker.arm_supervisor, lambda: seen.append(False)))
            self.assertFalse(self.on(marker.current))
            self.assertEqual(seen, [], "native fence must finish before supervisor wake")
        finally:
            finish_native.set()
            retirement.join(2)
        self.assertFalse(retirement.is_alive())
        self.assertEqual(seen, [True])

    def test_bound_supervisor_wakes_with_python_loop_paused(self):
        writer, read = self.pair()
        wakes = Event()
        adopter = self.adopter()
        marker = self.adopt(adopter, read)
        self.assertTrue(self.on(marker.arm_supervisor, wakes.set))
        self.assertFalse(self.loop.is_running())
        writer.close()
        self.assertTrue(wakes.wait(2))
        self.assertEqual(self.retired, [True])
        self.assertFalse(self.on(marker.current))

    def test_exact_retirement_before_handoff_consumes_no_reader(self):
        _, read = self.pair()
        adopter = self.adopter()
        self.assertFalse(adopter.retire(channel=object(), fence=self.fence))
        self.assertTrue(adopter.retire(**self.scope()))
        with patch.object(L.StockLossReader, "open") as opening:
            self.assertIsNone(self.adopt(adopter, read))
            opening.assert_not_called()
        self.assertEqual(read.fileno(), -1)
        self.assertEqual(self.retired, [True])

    def test_native_wake_fault_cannot_prevent_supervisor_loss(self):
        _, read = self.pair()
        seen = []

        def fault():
            raise RuntimeError("synthetic native notification fault")

        adopter = self.adopter(notify_retired=fault)
        marker = self.adopt(adopter, read)
        self.assertTrue(self.on(marker.arm_supervisor, lambda: seen.append(True)))
        self.assertTrue(adopter.retire(**self.scope()))
        self.assertFalse(self.on(marker.current))
        self.assertEqual(seen, [True])

    def test_latched_cancellation_before_adopt_closes_offer_without_open(self):
        _, read = self.pair()
        adopter = self.adopter()

        async def cancel_before():
            asyncio.current_task().cancel()
            return adopter.adopt(owned_endpoint=read, **self.scope())

        with patch.object(L.StockLossReader, "open") as opening:
            with self.assertRaises(asyncio.CancelledError):
                self.loop.run_until_complete(cancel_before())
            opening.assert_not_called()
        self.assertEqual(read.fileno(), -1)
        self.assertEqual(self.retired, [True])

    def test_synchronous_cancel_during_successful_arm_retires_whole_handoff(self):
        _, read = self.pair()
        adopter = self.adopter()
        original_arm = L.StockLossReader.arm_loss
        seen = []

        def cancel_inside_arm(reader, *args, **opts):
            seen.append(original_arm(reader, *args, **opts))
            asyncio.current_task().cancel()
            return True

        with patch.object(L.StockLossReader, "arm_loss", cancel_inside_arm):
            with self.assertRaises(asyncio.CancelledError):
                self.adopt(adopter, read)
        self.assertEqual(seen, [True])
        self.assertEqual(read.fileno(), -1)
        self.assertEqual(self.retired, [True])
        _, late = self.pair()
        self.assertIsNone(self.adopt(adopter, late))
        self.assertEqual(late.fileno(), -1)
        self.assertEqual(self.retired, [True])

    def test_original_loop_native_callback_need_not_be_an_asyncio_task(self):
        _, read = self.pair()
        adopter = self.adopter()
        outcome = self.loop.create_future()

        def handoff():
            self.assertIsNone(asyncio.current_task())
            outcome.set_result(adopter.adopt(owned_endpoint=read, **self.scope()))

        self.loop.call_soon(handoff)
        marker = self.loop.run_until_complete(outcome)
        self.assertIs(type(marker), L.ArmedStockLoss)
        self.assertTrue(self.on(marker.current))


if __name__ == "__main__":
    unittest.main()
