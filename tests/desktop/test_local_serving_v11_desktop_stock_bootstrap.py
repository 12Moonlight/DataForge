"""Linux source bootstrap: real socketpair, real loader and launch path.

Native grants, worker facts and listener evidence are fixtures. No process,
Tauri, model, public socket, network bind or publication is used here.
"""
import asyncio
from contextlib import closing
import os
import socket
import sys
from threading import Event, Thread
import unittest
from unittest.mock import patch

import test_local_serving_v11_stock_launcher as fixture
from dataforge_workbench.local_serving_v11 import desktop_stock_bootstrap as B


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64", "Linux x64")
class BootstrapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Existing fixture replaces worker startup and supervisor measurements,
        # not launch_stock, StockSelection, the factory, intake, or producer.
        self.worker = fixture.StockTests()
        self.worker.addCleanup = self.addCleanup  # own the fixture patches on this test loop
        self.worker.setUp()
        self.loop = asyncio.get_running_loop()
        self.channel, self.fence = object(), object()
        self.scope = dict(channel=self.channel, fence=self.fence)
        self.signals = []
        self.lost = Event()
        self.active = True

    def seal(self):
        self.signals.append(True)
        self.lost.set()

    def host(self, **overrides):
        s = self.worker.selection
        args = dict(origin_loop=self.loop, view=s.view, snapshot=s.snapshot,
                    model=s.model, stamp=s.stamp, generation=s.generation,
                    native_current=lambda: self.active, seal_retired=self.seal,
                    max_handoff_s=5, quit_token=s.quit_token, enabled=True, **self.scope)
        args.update(overrides)
        host = B.StockBootstrap(**args)
        self.addCleanup(host.retire, **self.scope)
        return host

    def pair(self):
        writer, endpoint = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(writer.close)
        self.addCleanup(endpoint.close)
        writer.shutdown(socket.SHUT_RD)
        endpoint.shutdown(socket.SHUT_WR)
        return writer, endpoint

    def accept(self, host, endpoint, **overrides):
        args = dict(owned_endpoint=endpoint, runtime=self.worker.file, archive=self.worker.file,
                    handoff_remaining_s=3, **self.scope)
        args.update(overrides)
        result = host.accept(**args)
        self.assertTrue(endpoint.fileno() < 0)
        return result

    def no_start(self):
        self.assertEqual(self.signals, [True])
        self.assertEqual((self.worker.starts, self.worker.stops), (0, 0))

    async def test_disabled_or_bad_budget_or_lost_authority_spends_exact_offer(self):
        for enabled, duration, live in ((False, 1, True), (True, 0, True),
                                        (True, 6, True), (True, True, True),
                                        (True, float("nan"), True), (True, 1, False)):
            with self.subTest(enabled=enabled, duration=duration, live=live):
                self.signals.clear()
                self.active = live
                host = self.host(enabled=enabled)
                self.assertIsNone(self.accept(host, self.pair()[1], handoff_remaining_s=duration))
                self.assertIsNone(self.accept(host, self.pair()[1]))
                self.no_start()

    async def test_foreign_and_duplicate_never_revoke_the_real_acceptance(self):
        host = self.host()
        self.assertIsNone(self.accept(host, self.pair()[1], channel=object()))
        offered = self.accept(host, self.pair()[1])
        self.assertIsNone(self.accept(host, self.pair()[1]))
        self.assertFalse(host.retire(channel=self.channel, fence=object()))
        self.assertTrue(offered.marker.current())
        lease = await offered.task
        self.assertIsNotNone(lease.model_id)
        self.assertFalse(await lease.quit(object()))
        self.assertTrue(await lease.quit(self.worker.token))
        self.assertEqual(self.signals, [])
        self.assertEqual((self.worker.starts, self.worker.stops), (1, 1))

    async def test_wrong_loop_and_early_eof_cannot_start(self):
        with closing(asyncio.new_event_loop()) as wrong:
            self.assertIsNone(self.accept(self.host(origin_loop=wrong), self.pair()[1]))
        self.no_start()
        self.signals.clear()
        writer, endpoint = self.pair()
        writer.close()
        self.assertIsNone(self.accept(self.host(), endpoint))
        self.no_start()

    async def test_first_step_cancel_retires_marker_once_without_launch_finally(self):
        host = self.host()
        offered = self.accept(host, self.pair()[1])
        self.assertTrue(offered.marker.current())
        offered.task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await offered.task
        self.assertFalse(offered.marker.current())
        self.assertTrue(host.retire(**self.scope))
        self.assertTrue(host.retire(**self.scope))
        self.no_start()

    async def test_timer_covers_stalled_owner_before_task_can_run(self):
        host = self.host()
        offered = self.accept(host, self.pair()[1], handoff_remaining_s=.25)
        self.assertIsNotNone(offered)
        # Intentionally block this private test loop; no asyncio turn or callback.
        self.loop.slow_callback_duration = 3
        self.assertTrue(self.lost.wait(2))
        self.assertFalse(offered.marker.current())
        self.assertIsNone(await offered.task)
        self.no_start()

    async def test_bind_rechecks_cutoff_after_live_reader_check_without_timer(self):
        host = self.host()
        clock = [20.0]
        checked = []
        current = host._current

        def reach_cutoff():
            live = current()
            if offered.marker._supervisor_armed and not checked:
                checked.append(live)
                clock[0] = 21.0  # exactly at the deadline before the bind commits
            return live

        # The Owner loop wins scheduling, but not a fresh budget.
        with patch.object(B.Timer, "start"), patch.object(B, "time") as fake:
            fake.monotonic.side_effect = lambda: clock[0]
            offered = self.accept(host, self.pair()[1], handoff_remaining_s=1)
            self.assertIsNotNone(offered)
            with patch.object(host, "_current", reach_cutoff):
                self.assertIsNone(await offered.task)
        self.assertEqual(checked, [True])
        self.assertFalse(offered.marker.current())
        self.no_start()

    async def test_eof_after_accept_before_first_turn_retires_once(self):
        host = self.host()
        writer, endpoint = self.pair()
        # Only the reader can signal loss: no watchdog and no asyncio turn.
        with patch.object(B.Timer, "start"):
            offered = self.accept(host, endpoint)
            self.assertIsNotNone(offered)
            self.assertTrue(offered.marker.current())
            self.loop.slow_callback_duration = 3
            writer.close()
            self.assertTrue(self.lost.wait(2))
        self.assertFalse(offered.marker.current())
        self.assertIsNone(await offered.task)
        self.assertTrue(host.retire(**self.scope))
        self.no_start()

    async def test_late_native_callback_cannot_return_a_provisional_marker(self):
        clock = [20.0]

        def stale_success():
            clock[0] = 21.0
            return True

        host = self.host(native_current=stale_success)
        with patch.object(B, "time") as fake:
            fake.monotonic.side_effect = lambda: clock[0]
            self.assertIsNone(self.accept(host, self.pair()[1], handoff_remaining_s=1))
        self.no_start()

    async def test_timer_failure_and_task_creation_failure_release_reader(self):
        for target, method in ((B.Timer, "start"), (self.loop, "create_task")):
            with self.subTest(stage=method):
                self.signals.clear()
                with patch.object(target, method, side_effect=RuntimeError):
                    self.assertIsNone(self.accept(self.host(), self.pair()[1]))
                self.no_start()

    async def test_stale_authority_never_takes_the_reader(self):
        self.active = False
        with patch.object(B.StockLossAdopter, "adopt") as take:
            self.assertIsNone(self.accept(self.host(), self.pair()[1]))
        take.assert_not_called()
        self.no_start()

    def with_factory(self, host, factory):
        original = self.loop.get_task_factory()
        self.loop.set_task_factory(factory)
        try:
            return self.accept(host, self.pair()[1])
        finally:
            self.loop.set_task_factory(original)

    async def check_cancel_at_final_checkpoint(self, factory):
        def cancel_after_create():
            if host._task is not None:
                asyncio.current_task().cancel()
            return True

        async def would_start(*args):
            self.worker.starts += 1
            await asyncio.Future()  # no worker; expose even a provisional start

        host = self.host(native_current=cancel_after_create)

        async def handoff():
            return self.with_factory(host, factory)

        with patch.object(fixture.L._Supervisor, "start", would_start):
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.create_task(handoff())
            await asyncio.sleep(0)
        self.assertTrue(host._task.cancelled())
        self.assertFalse(host._marker.current())
        self.no_start()

    async def test_cancel_in_last_checkpoint_cannot_orphan_scheduled_task(self):
        await self.check_cancel_at_final_checkpoint(None)

    @unittest.skipUnless(hasattr(asyncio, "eager_task_factory"), "Python 3.12+")
    async def test_eager_cancel_in_last_checkpoint_cannot_start_supervisor(self):
        await self.check_cancel_at_final_checkpoint(asyncio.eager_task_factory)

    @unittest.skipUnless(hasattr(asyncio, "eager_task_factory"), "Python 3.12+")
    async def test_eager_loss_before_first_turn_cannot_start_supervisor(self):
        host = self.host()
        offered = self.with_factory(host, asyncio.eager_task_factory)
        self.assertIsNotNone(offered)
        host.retire(**self.scope)
        self.assertIsNone(await offered.task)
        self.no_start()

    @unittest.skipUnless(hasattr(asyncio, "eager_task_factory"), "Python 3.12+")
    async def test_eager_launch_only_after_successful_handoff(self):
        host = self.host()
        offered = self.with_factory(host, asyncio.eager_task_factory)
        self.assertIsNotNone(offered)
        self.assertEqual(self.worker.starts, 0)
        lease = await offered.task
        self.assertIsNotNone(lease.model_id)
        self.assertTrue(await lease.quit(self.worker.token))
        self.assertEqual((self.worker.starts, self.worker.stops), (1, 1))

    async def test_synchronous_native_callback_cancellation_aborts_scheduling(self):
        def request_cancel():
            asyncio.current_task().cancel()
            return True

        async def handoff():
            return self.accept(self.host(native_current=request_cancel), self.pair()[1])

        with self.assertRaises(asyncio.CancelledError):
            await asyncio.create_task(handoff())
        self.no_start()

    async def test_native_abort_does_not_need_the_owner_loop(self):
        host = self.host()
        offered = self.accept(host, self.pair()[1])
        retire = Thread(target=host.retire, kwargs=self.scope)
        retire.start()
        retire.join(2)
        self.assertFalse(retire.is_alive())
        self.assertFalse(offered.marker.current())
        self.assertIsNone(await offered.task)
        self.no_start()

    async def test_watchdog_cannot_retire_an_already_bound_supervisor(self):
        host = self.host()
        writer, endpoint = self.pair()
        offered = self.accept(host, endpoint)
        lease = await offered.task
        host._expire()  # a racing watchdog which lost to supervisor arm
        self.assertTrue(offered.marker.current())
        self.assertIsNotNone(lease.model_id)
        closed = Event()
        supervisor = self.worker.supervisor
        close = supervisor.close

        def observe_close():
            close()
            closed.set()

        with patch.object(supervisor, "close", observe_close):
            writer.close()
            self.assertTrue(self.lost.wait(2))
            self.assertTrue(closed.wait(2))
        self.assertTrue(supervisor.closed)
        self.assertIsNone(lease.model_id)
        self.assertFalse(await lease.quit(self.worker.token))
        self.assertEqual((self.worker.starts, self.worker.stops), (1, 0))
        self.assertEqual(self.signals, [True])

    async def test_loss_while_waiting_for_quit_never_accepts_late_ack(self):
        host = self.host()
        writer, endpoint = self.pair()
        lease = await self.accept(host, endpoint).task
        self.worker.ack.clear()
        waiter = asyncio.create_task(lease.quit(self.worker.token))
        try:
            await asyncio.wait_for(self.worker.entered.wait(), 2)
            writer.close()
            self.assertTrue(lease._loss.wait(2))
        finally:
            self.worker.ack.set()
        self.assertFalse(await asyncio.wait_for(waiter, 2))
        self.assertFalse(lease._producer._stop_settled)
        self.assertEqual(self.signals, [True])

    async def test_native_eof_after_owner_stop_before_quit_delivery_denies_proof(self):
        host = self.host()
        writer, endpoint = self.pair()
        offered = self.accept(host, endpoint)
        lease = await offered.task
        owner = lease._row.owner
        await_waiter = asyncio.wait_for
        delivered = []

        async def lose_before_delivery(shielded, timeout):
            result = await await_waiter(shielded, timeout)
            self.assertTrue(owner._shutdown_task.done())
            self.assertIs(owner._shutdown_task.result(), True)
            ack = lease._ack
            self.assertIsNotNone(ack)
            self.assertIs(ack, lease._producer._stop_ack)
            self.assertIs(ack.stop, lease._stop)
            self.assertTrue(ack.worker_exited)
            self.assertTrue(ack.worker_port_closed)
            self.assertTrue(lease._valid_quit())
            self.assertTrue(offered.marker.current())
            self.assertFalse(lease._producer._stop_settled)
            writer.close()
            self.assertTrue(await asyncio.to_thread(lease._loss.wait, 1))
            self.assertTrue(self.lost.is_set())
            self.assertLess(fixture.L.time.monotonic(), lease._quit_by)
            delivered.append(ack)
            return result

        with patch.object(asyncio, "wait_for", lose_before_delivery), \
             patch.object(lease._producer, "verify_stopped",
                          wraps=lease._producer.verify_stopped) as verify:
            self.assertFalse(await lease.quit(self.worker.token))

        self.assertEqual(len(delivered), 1)
        self.assertIs(delivered[0], lease._ack)
        verify.assert_not_called()
        self.assertIs(owner._shutdown_task.result(), True)
        self.assertFalse(lease._producer._stop_settled)
        self.assertFalse(offered.marker.current())
        self.assertTrue(self.worker.supervisor.closed)
        self.assertEqual((self.worker.starts, self.worker.stops), (1, 1))
        self.assertEqual(self.signals, [True])
