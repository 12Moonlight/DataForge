"""Injected CPU-owner fixtures only. No real runtime, network or user data."""
import asyncio
from dataclasses import replace
import unittest

from dataforge_workbench.local_serving_v11.owner import (
    Binding, Busy, Event, Frame, Idle, Observation, Owner, Plan, Stopped,
    SubmissionUnconfirmed, Unavailable, UnknownModel,
)


MESSAGES = (("user", "Chào!"),)
MODEL = "df-" + "a" * 64


class FakeHost:
    """All inputs are invented, including digest labels and positive proofs."""
    def __init__(self):
        self.binding = Binding(object(), object(), object(), object(), 1)
        self.plan = Plan("a"*64, 123, "b"*64, 45, "c"*40, "d"*40, "Q4",
                         "synthetic-1", "b"*40, "9"*64, 19, "e"*64, "f"*64, "1"*64,
                         "linux", "x86_64", "none", "cpu", 512, 2, 1, 0, "127.0.0.1", True)
        self.receipt = Observation(self.binding, replace(self.plan), "2"*64, 1234567890,
                                   True, self.binding.process, self.binding.process, True, True)
        self.queue = []
        self.requests, self.cancels, self.stops = [], [], []
        self.idle = self.exited = self.port_closed = True
        self.now = 0.0

    def owner(self):
        return Owner(self.binding, self.plan, self, clock=lambda: self.now)

    def observe(self, binding):
        return self.receipt if binding is self.binding else None

    def submit(self, attempt, messages):
        self.requests.append(attempt)
        self.seq = 0
        return True

    def poll(self, attempt):
        if not self.queue:
            return None
        item = self.queue.pop(0)
        if isinstance(item, Frame):
            return item
        kind, text = item
        self.seq += 1
        return Frame(attempt, self.seq, kind, text, kind == "WORKER_DONE")

    def cancel(self, ticket):
        self.cancels.append(ticket)
        return True

    def poll_cancel(self, ticket):
        return None if self.idle is None else Idle(ticket, self.idle)

    def stop(self, ticket):
        self.stops.append(ticket)
        return True

    def poll_stop(self, ticket):
        return Stopped(ticket, self.exited, self.port_closed)


def immediate(coro):
    # A retained Quit task requires a loop even with immediate fake proofs.
    return asyncio.run(coro)


class OwnerTests(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()
        self.o = self.h.owner()

    def start(self):
        return self.o.start(MODEL, MESSAGES)

    def test_unconfigured_has_no_fallback(self):
        empty = Owner()
        self.assertIsNone(empty.discover())
        with self.assertRaises(Unavailable):
            empty.start(MODEL, MESSAGES)
        self.assertFalse(immediate(empty.shutdown()))

    def test_exact_owner_process_and_load(self):
        for drift in (dict(binding=replace(self.h.binding)), dict(worker_process=object()),
                      dict(listener_process=object()), dict(process_live=1),
                      dict(mapped_source_verified=False), dict(executable_verified=False),
                      dict(receipt_sha256=self.h.plan.manifest_sha256), dict(loaded_at=True),
                      dict(facts=self.h.plan)):
            h = FakeHost()
            if "facts" in drift:
                drift["facts"] = h.plan  # aliases are not evidence
            h.receipt = replace(h.receipt, **drift)
            self.assertIsNone(h.owner().discover())
        self.assertEqual(self.o.discover(), (MODEL, self.h.receipt.loaded_at))

    def test_bad_static_scope_even_if_observation_agrees(self):
        for drift in (dict(slots=True), dict(gpu_layers=False), dict(gpu_layers=1),
                      dict(threads=3), dict(bind="0.0.0.0"), dict(offline=1),
                      dict(backend="auto"), dict(context=2048), dict(quant="unknown"),
                      dict(adapter="other"), dict(platform="other"), dict(arch="other"),
                      dict(manifest_members=18), dict(runtime_commit="a"*39),
                      dict(executable_sha256=self.h.plan.archive_sha256)):
            h = FakeHost()
            h.plan = replace(h.plan, **drift)
            h.receipt = replace(h.receipt, facts=replace(h.plan))
            self.assertIsNone(h.owner().discover())

    def test_generation_and_capability_types(self):
        for drift in (dict(generation=True), dict(generation=2**53), dict(generation=0),
                      dict(process=42), dict(worker="alias")):
            h = FakeHost()
            h.binding = replace(h.binding, **drift)
            h.receipt = replace(h.receipt, binding=h.binding)
            self.assertIsNone(h.owner().discover())

    def test_plan_member_mismatch(self):
        for key in ("model_sha256", "template_sha256", "config_sha256", "manifest_sha256",
                    "executable_sha256", "archive_sha256", "tokenizer_source", "revision",
                    "runtime_commit", "quant", "runtime_build"):
            h = FakeHost()
            obs = replace(h.receipt.facts, **{key: "8"*len(getattr(h.plan, key))})
            h.receipt = replace(h.receipt, facts=obs)
            self.assertIsNone(h.owner().discover())

    def test_model_alias_and_busy(self):
        with self.assertRaises(UnknownModel):
            self.o.start("auto", MESSAGES)
        handle = self.start()
        with self.assertRaises(Busy):
            self.start()
        self.assertEqual(self.h.requests, [handle])

    def test_receipt_drift_at_handoff_no_dispatch(self):
        reads = iter([self.h.receipt, replace(self.h.receipt, loaded_at=123)])
        self.h.observe = lambda _: next(reads)
        with self.assertRaises(Unavailable):
            self.start()
        self.assertFalse(self.h.requests)

    def test_receipt_change_during_poll_drops_text(self):
        a = self.start()
        def drift(_):
            self.h.receipt = replace(self.h.receipt, receipt_sha256="0"*64)
            return Frame(a, 1, "TEXT", "must not escape")
        self.h.poll = drift
        self.assertEqual(self.o.poll(a), Event(a, "error"))
        self.assertIsNone(self.o.discover())
        self.assertIs(self.h.cancels[0].attempt, a)

    def test_uncertain_submit_keeps_exact_cleanup_handle(self):
        self.h.idle = None
        def uncertain(*_):
            raise RuntimeError("private placeholder")
        self.h.submit = uncertain
        with self.assertRaises(SubmissionUnconfirmed) as raised:
            self.start()
        handle = raised.exception.handle
        self.assertNotIn("placeholder", str(raised.exception))
        self.assertIs(self.h.cancels[0].attempt, handle)
        self.assertFalse(self.o.drained(handle))
        with self.assertRaises(Busy):
            self.start()
        self.h.idle = True
        self.o.tick()
        self.assertTrue(self.o.drained(handle))

    def test_stop_and_length_require_terminal_idle(self):
        for reason in ("STOP", "LENGTH"):
            a = self.start()
            self.h.queue = [("TEXT", "Chào 👋"), (reason, ""), ("WORKER_DONE", "")]
            self.assertEqual(self.o.poll(a), Event(a, "delta", "Chào 👋"))
            self.assertIsNone(self.o.poll(a))
            self.assertFalse(self.o.drained(a))
            self.assertEqual(self.o.poll(a), Event(a, reason.lower()))
            self.assertTrue(self.o.drained(a))
            self.assertFalse(self.o.drained(replace(a)))

    def test_terminal_without_idle_and_order_faults(self):
        for seq, kind, text, idle in ((3, "WORKER_DONE", "", False), (4, "WORKER_DONE", "", True),
                                     (3, "DONE", "", True), (3, "EOF", "", False),
                                     (3, "ERROR", "", False), (3, "TEXT", "late", False)):
            a = self.start()
            self.h.queue = [("TEXT", "x"), ("STOP", ""), Frame(a, seq, kind, text, idle),
                            ("WORKER_DONE", "")]
            self.o.poll(a)
            self.o.poll(a)
            self.assertEqual(self.o.poll(a), Event(a, "error"))
            self.assertIsNone(self.o.poll(a))
            self.assertTrue(self.o.drained(a))

    def test_partial_error_then_wire_end_not_success(self):
        a = self.start()
        self.h.queue = [("TEXT", "đầu"), ("ERROR", ""), ("WORKER_DONE", "")]
        self.assertEqual(self.o.poll(a).kind, "delta")
        self.assertEqual(self.o.poll(a).kind, "error")
        self.assertIsNone(self.o.poll(a))

    def test_before_first_middle_and_after_reason_cancel(self):
        for count in range(3):
            a = self.start()
            self.h.queue = [("TEXT", "first"), ("STOP", ""), ("WORKER_DONE", "")]
            for _ in range(count):
                self.o.poll(a)
            self.h.idle = None
            self.o.cancel(a)
            self.o.cancel(a)
            with self.assertRaises(Busy):
                self.start()
            self.assertIsNone(self.o.poll(a))
            self.h.idle = True
            self.o.tick()
            self.assertTrue(self.o.drained(a))
        self.assertEqual(len(self.h.cancels), 3)

    def test_stale_ticket_and_frames_cannot_impact_retry(self):
        a = self.start()
        self.o.cancel(a)
        self.o.tick()
        b = self.start()
        self.o.cancel(a)
        self.o.cancel(replace(b))
        self.h.queue = [Frame(a, 1, "TEXT", "stale"), ("TEXT", "new")]
        self.assertIsNone(self.o.poll(a))
        self.assertIsNone(self.o.poll(b))
        self.assertEqual(self.o.poll(b), Event(b, "delta", "new"))
        self.assertEqual(len(self.h.cancels), 1)

    def test_copied_idle_ack_and_false_are_not_proof(self):
        for invalid in (lambda t: Idle(replace(t), True), lambda t: Idle(t, 1),
                        lambda t: Idle(t, False), lambda t: True):
            h = FakeHost()
            h.poll_cancel = invalid
            o = h.owner()
            a = o.start(MODEL, MESSAGES)
            o.cancel(a)
            o.tick()
            self.assertFalse(o.drained(a))
            self.assertIsNone(o.discover())
            self.assertFalse(immediate(o.shutdown()))

    def test_deadline_and_late_ack(self):
        a = self.start()
        self.h.idle = None
        self.h.now = 60
        self.assertEqual(self.o.poll(a), Event(a, "timeout"))
        self.h.now = 63
        self.h.idle = True
        self.o.tick()
        self.assertFalse(self.o.drained(a))
        self.assertIsNone(self.o.discover())

    def test_terminal_ack_deadline_and_late_first_token(self):
        a = self.start()
        self.h.now = 6
        self.h.queue = [("TEXT", "x"), ("STOP", ""), ("WORKER_DONE", "")]
        self.assertEqual(self.o.poll(a).kind, "delta")
        self.assertIsNone(self.o.poll(a))
        self.h.now += 5
        self.assertEqual(self.o.poll(a).kind, "timeout")

    def test_missing_worker_and_port_facts(self):
        for exited, port in ((False, True), (True, False), (1, True), (True, None)):
            h = FakeHost()
            h.exited, h.port_closed = exited, port
            self.assertFalse(immediate(h.owner().shutdown()))

    def test_copied_stop_ack_rejected(self):
        self.h.poll_stop = lambda t: Stopped(replace(t), True, True)
        self.assertFalse(immediate(self.o.shutdown()))

    def test_cancel_alone_not_shutdown(self):
        a = self.start()
        self.o.cancel(a)
        self.o.tick()
        self.assertEqual(self.o.discover()[0], MODEL)
        self.assertFalse(self.h.stops)
        b = self.start()
        self.assertTrue(immediate(self.o.shutdown()))
        self.assertTrue(self.o.drained(b))
        self.assertEqual(len(self.h.stops), 1)
        self.assertIsNone(self.o.discover())
        self.assertTrue(immediate(self.o.shutdown()))
        self.assertEqual(len(self.h.stops), 1)


class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.h = FakeHost()
        self.o = self.h.owner()

    async def test_cancel_only_waiter_during_drain_then_rejoin(self):
        handle = self.o.start(MODEL, MESSAGES)
        polled = asyncio.Event()
        self.h.idle = None
        original = self.h.poll_cancel

        def block_idle(ticket):
            polled.set()
            return original(ticket)

        self.h.poll_cancel = block_idle
        first = asyncio.create_task(self.o.shutdown())
        await asyncio.wait_for(polled.wait(), 1)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertIsNone(self.o.discover())
        self.assertFalse(self.o.drained(handle))
        self.h.idle = True
        self.assertTrue(await asyncio.wait_for(self.o.shutdown(), 1))
        self.assertTrue(self.o.drained(handle))
        self.assertEqual((len(self.h.cancels), len(self.h.stops)), (1, 1))

    async def test_cancel_quit_waiter_while_stop_ack_pending(self):
        polled, completed = asyncio.Event(), asyncio.Event()
        seen = []

        def delayed(stop):
            seen.append(stop)
            polled.set()
            if len(seen) == 1:
                return None
            completed.set()
            return Stopped(stop, True, True)

        self.h.poll_stop = delayed
        first = asyncio.create_task(self.o.shutdown())
        await asyncio.wait_for(polled.wait(), 1)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        # No waiter during the second poll: owner retains the task itself.
        await asyncio.wait_for(completed.wait(), 1)
        self.assertTrue(await self.o.shutdown())
        self.assertEqual(len(self.h.stops), 1)
        self.assertIs(seen[0], seen[1])

    async def test_quit_publishes_exact_stop_task_before_running_under_both_factories(self):
        loop = asyncio.get_running_loop()
        old_factory = loop.get_task_factory()
        try:
            eager = getattr(asyncio, "eager_task_factory", None)
            factories = (None,) if eager is None else (None, eager)
            for factory in factories:
                with self.subTest(eager=factory is not None):
                    loop.set_task_factory(factory)
                    host = FakeHost()
                    owner = host.owner()
                    original = host.stop
                    called = []

                    def exact_stop(ticket):
                        identity_matches = asyncio.current_task() is owner._shutdown_task
                        called.append(identity_matches)
                        return identity_matches and original(ticket)

                    host.stop = exact_stop
                    first = await owner.shutdown()
                    second = await owner.shutdown()
                    self.assertEqual(called, [True])
                    self.assertTrue(first and second)
                    self.assertEqual(len(host.stops), 1)
        finally:
            loop.set_task_factory(old_factory)

    async def test_concurrent_quit_one_stop_and_one_cancel(self):
        self.o.start(MODEL, MESSAGES)
        values = await asyncio.gather(*(self.o.shutdown() for _ in range(6)))
        self.assertEqual(values, [True] * 6)
        self.assertEqual((len(self.h.cancels), len(self.h.stops)), (1, 1))

    async def test_negative_result_is_shared_and_never_retried(self):
        self.h.port_closed = False
        self.assertEqual(await asyncio.gather(self.o.shutdown(), self.o.shutdown()),
                         [False, False])
        self.h.port_closed = True
        self.assertFalse(await self.o.shutdown())
        self.assertEqual(len(self.h.stops), 1)

    async def test_ack_crosses_deadline_or_hits_exact_boundary(self):
        for returned, expected in ((4.999, True), (5.0, False), (5.001, False)):
            host = FakeHost()
            owner = host.owner()
            original = host.stop

            def near_limit(ticket):
                host.now = 4.998
                return original(ticket)

            def finish(ticket):
                host.now = returned
                return Stopped(ticket, True, True)

            host.stop, host.poll_stop = near_limit, finish
            self.assertIs(await owner.shutdown(), expected)
            self.assertIs(await owner.shutdown(), expected)
            self.assertEqual(len(host.stops), 1)

    async def test_silent_stop_cannot_be_recovered_by_late_ack(self):
        def timeout(_):
            self.h.now = 5.001
            return None

        self.h.poll_stop = timeout
        self.assertFalse(await self.o.shutdown())
        self.h.poll_stop = lambda s: Stopped(s, True, True)
        self.assertFalse(await self.o.shutdown())
        self.assertEqual(len(self.h.stops), 1)

    async def test_stop_exception_is_a_permanent_negative_result(self):
        def bad_stop(ticket):
            self.h.stops.append(ticket)
            raise RuntimeError("not to be logged")

        self.h.stop = bad_stop
        self.assertFalse(await self.o.shutdown())
        self.assertFalse(await self.o.shutdown())
        self.assertEqual(len(self.h.stops), 1)


if __name__ == "__main__":
    unittest.main()
