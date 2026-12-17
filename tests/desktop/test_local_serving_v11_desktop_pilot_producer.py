"""Actual pinned Python Owner/adapter with inert, independently controlled test inputs."""
import asyncio
from collections import deque
from dataclasses import replace
from hashlib import sha256
import socket
import subprocess
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11.desktop_pilot_producer import (
    DesktopCreation, DesktopProducer, LaunchObservation, WorkerStopReceipt,
)
from dataforge_workbench.local_serving_v11.entrypoint import review_plan
from dataforge_workbench.local_serving_v11.owner import (
    Attempt, Binding, Frame, Observation, Owner, Stop, Stopped, _NATIVE_R2,
)

CONFIG = sha256(b"fixture-only config").hexdigest()
RECEIPT = sha256(b"fixture-only receipt").hexdigest()


def deny(*_args, **_kwargs):
    raise AssertionError("live socket or child process not allowed")


class _NoIOSelector:
    def __init__(self, loop):
        self.loop = loop

    def select(self, timeout):
        if timeout is not None:
            self.loop.now += timeout
        return ()


class _Loop(asyncio.BaseEventLoop):
    """Actual asyncio Task/shield scheduling, no selector or self-pipe."""
    def __init__(self):
        super().__init__()
        self.now = 0.0
        self._selector = _NoIOSelector(self)

    def time(self):
        return self.now

    def _process_events(self, events):
        assert not events

    def _write_to_self(self):
        deny()


class _Host:
    def __init__(self, binding, plan):
        self.binding, self.plan = binding, plan
        self.calls, self.frames = [], deque()
        self.digest = RECEIPT
        self.ticket = self.ack = None
        self.at_stop = self.at_ack = lambda _: None
        self.release_stop = True
        self.admit = True
        self.exited = True
        self.port_closed = True

    def evidence(self):
        b = self.binding
        return Observation(b, replace(self.plan), self.digest, 50, True, b.process, b.process, True, True)

    def observe(self, _binding):
        self.calls.append("observe")
        return self.evidence()

    def submit(self, _attempt, _messages):
        self.calls.append("submit")
        return self.admit

    def poll(self, _attempt):
        self.calls.append("poll")
        return self.frames.popleft() if self.frames else None

    def cancel(self, _ticket):
        self.calls.append("cancel")
        return False

    def poll_cancel(self, _ticket):
        self.calls.append("poll_cancel")

    def stop(self, ticket):
        self.calls.append("stop")
        self.ticket = ticket
        self.at_stop(ticket)
        return True

    def poll_stop(self, ticket):
        if not self.release_stop:
            return None
        self.ack = Stopped(ticket, self.exited, self.port_closed)
        self.at_ack(self.ack)
        return self.ack


class _Authority:
    def __init__(self, row, host):
        self.row = row
        self.witness = LaunchObservation(row, row.approved_snapshot, row.approved_snapshot, host.evidence())
        self.quitter = object()
        self.calls = []
        self.notify = None
        self.on_arm = self.on_launch = self.on_current = lambda: None

    def creation(self, _owner):
        self.calls.append("creator")
        return self.row

    def arm_loss(self, row, notify):
        self.calls.append("arm")
        self.notify = notify
        self.on_arm()
        return row is self.row

    def observe_launch(self, row):
        self.calls.append("launch")
        self.on_launch()
        return self.witness if row is self.row else None

    def current(self, row, observation):
        self.calls.append("current")
        self.on_current()
        return row is self.row and observation is self.witness

    def authorize_quit(self, row, authorization):
        self.calls.append("quit")
        return row is self.row and authorization is self.quitter


class Tests(unittest.TestCase):
    def setUp(self):
        for obj, method in ((socket, "socket"), (socket, "socketpair"), (subprocess, "Popen")):
            forbidden = patch.object(obj, method, deny)
            forbidden.start()
            self.addCleanup(forbidden.stop)
        self.origin = _Loop()
        self.addCleanup(self.origin.close)
        self.view, self.fence = object(), object()
        self.setup_profile(review_plan(config_sha256=CONFIG))

    def setup_profile(self, plan):
        self.plan = plan
        self.binding = Binding(object(), object(), object(), object(), 7)
        self.host = _Host(self.binding, self.plan)
        self.owner = Owner(self.binding, self.plan, self.host, clock=self.origin.time)
        self.row = DesktopCreation(self.owner, self.binding, self.origin, self.view, self.fence,
                                   object(), "desktop-exclusive", False)
        self.authority = _Authority(self.row, self.host)

    def on(self, method, /, *args, loop=None, **kwargs):
        async def run():
            return method(*args, **kwargs)
        return (loop or self.origin).run_until_complete(run())

    def open(self, **changes):
        opts = dict(enabled=True, owner=self.owner, view=self.view, fence=self.fence,
                    authority=self.authority, config_sha256=CONFIG)
        opts.update(changes)
        return self.on(DesktopProducer.open, **opts)

    def scope(self):
        return dict(view=self.view, fence=self.fence)

    def start(self, producer, grant=None):
        return self.on(producer.start, grant if grant else producer.grant,
                       messages=(("user", "fixture"),), **self.scope())

    def poll(self, producer, attempt):
        return self.on(producer.poll, producer.grant, attempt=attempt, **self.scope()).kind

    def authorize(self, producer, authority=None):
        if authority is None:
            authority = self.authority.quitter
        return self.on(producer.authorize_quit, producer.grant, authorization=authority, **self.scope())

    def note(self, producer, quit):
        self.host.at_stop = lambda t: self.assertTrue(
            producer.note_stop(quit, authority=self.authority, ticket=t, accepted=True))
        self.host.at_ack = lambda ack: self.assertTrue(
            producer.note_stopped(quit, authority=self.authority, ack=ack))

    def receipt(self):
        b = self.binding
        return WorkerStopReceipt(self.row, b.worker, b.process, b.listener, b.generation, self.host.ack)

    def verify(self, producer, quit, receipt=None, authority=None):
        return self.on(producer.verify_stopped, quit, authority=(authority or self.authority),
                       receipt=(receipt if receipt else self.receipt()))

    def test_default_off_or_missing_authority_touches_nothing(self):
        self.assertIsNone(self.open(enabled=False))
        self.assertIsNone(self.open(authority=None))
        self.assertIsNone(self.open(fence=self.view))
        self.assertEqual(self.authority.calls, [])
        self.assertEqual(self.host.calls, [])

    def test_foreign_loop_or_view_never_arms(self):
        other = _Loop()
        try:
            self.assertIsNone(self.on(DesktopProducer.open, loop=other, owner=self.owner, view=self.view,
                                      fence=self.fence, authority=self.authority, config_sha256=CONFIG,
                                      enabled=True))
        finally:
            other.close()
        self.assertIsNone(self.open(view=object()))
        self.assertNotIn("arm", self.authority.calls)
        self.assertEqual(self.host.calls, [])

    def test_borrowed_owner_with_same_plan_or_binding_refused_before_arming(self):
        for route, http in (("shared", False), ("http", False), ("desktop-exclusive", True)):
            self.authority.row = replace(self.row, route=route, ever_published_http=http)
            self.assertIsNone(self.open())
        self.authority.row = replace(self.row, binding=replace(self.binding))
        self.assertIsNone(self.open())
        self.assertNotIn("arm", self.authority.calls)
        self.assertEqual(self.host.calls, [])

    def test_r2_with_same_model_refused_before_arming(self):
        build, commit, archive, members, manifest, executable = _NATIVE_R2
        self.setup_profile(replace(self.plan, runtime_build=build, runtime_commit=commit,
                                   archive_sha256=archive, manifest_members=members,
                                   manifest_sha256=manifest, executable_sha256=executable))
        self.assertTrue(self.owner._enabled)
        self.assertIsNone(self.open())
        self.assertNotIn("arm", self.authority.calls)
        self.assertEqual(self.host.calls, [])

    def test_replaced_snapshot_needs_fresh_approval_and_cannot_reuse_owner(self):
        witness = self.authority.witness
        self.authority.witness = replace(witness, mapped_snapshot=object())
        self.assertIsNone(self.open())
        self.authority.witness = witness
        self.assertIsNone(self.open())
        self.assertEqual(self.authority.calls.count("arm"), 1)
        self.assertEqual(self.host.calls, [])

    def test_independent_observation_must_not_copy_plan_or_wrong_process(self):
        self.authority.witness = replace(self.authority.witness,
                                         load=replace(self.host.evidence(), facts=self.plan))
        self.assertIsNone(self.open())
        self.assertEqual(self.host.calls, [])

    def test_owner_probe_must_bind_exact_digest_not_alias_plan_or_timestamp(self):
        self.host.digest = sha256(b"foreign live receipt").hexdigest()
        self.assertIsNone(self.open())
        self.assertEqual(self.host.calls, ["observe"])

    def test_loss_during_arming_never_observes_or_dispatches(self):
        self.authority.on_arm = lambda: self.authority.notify()
        self.assertIsNone(self.open())
        self.assertEqual(self.authority.calls, ["creator", "arm"])
        self.assertEqual(self.host.calls, [])

    def test_loss_after_launch_before_owner_probe(self):
        self.authority.on_launch = lambda: self.authority.notify()
        self.assertIsNone(self.open())
        self.assertEqual(self.authority.calls, ["creator", "arm", "launch"])
        self.assertEqual(self.host.calls, [])

    def test_loss_during_open_after_owner_probe_denies_session_and_rearm(self):
        probes = []

        def lose_after_probe():
            # The in-flight authority.current() still returns True after loss.
            if self.host.calls == ["observe"]:
                self.authority.notify()
            probes.append(list(self.host.calls))

        self.authority.on_current = lose_after_probe
        self.assertIsNone(self.open())
        self.assertEqual(probes, [[], ["observe"]])
        self.authority.on_current = lambda: None
        self.assertIsNone(self.open())
        self.assertEqual(self.authority.calls.count("arm"), 1)
        self.assertEqual(self.authority.calls.count("current"), 2)
        self.assertEqual(self.host.calls, ["observe"])

    def test_loss_during_current_denies_without_owner_poll_even_on_stale_true(self):
        producer = self.open()
        attempt = self.start(producer)
        self.assertIsNotNone(attempt)
        self.host.calls.clear()
        self.authority.on_current = lambda: self.authority.notify()
        self.assertEqual(self.poll(producer, attempt), "held")
        self.assertEqual(self.poll(producer, attempt), "held")
        self.assertEqual(self.host.calls, [])
        self.assertIsNone(self.start(producer))

    def test_one_shot_exact_attempt_text_finish_plus_ack_not_worker_stop(self):
        producer = self.open()
        self.assertIsNotNone(producer)
        self.assertIsNone(self.open())
        self.assertIsNone(self.start(producer, object()))
        attempt = self.start(producer)
        self.assertIsNotNone(attempt)
        self.assertIsNone(self.start(producer))
        self.assertEqual(self.poll(producer, Attempt(self.binding)), "stale")
        self.assertEqual(self.poll(producer, attempt), "pending")
        self.host.frames.extend((Frame(attempt, 1, "TEXT", "synthetic text"),
                                 Frame(attempt, 2, "LENGTH"),
                                 Frame(attempt, 3, "WORKER_DONE", idle=True)))
        self.assertEqual(self.poll(producer, attempt), "delta")
        self.assertEqual(self.poll(producer, attempt), "pending")
        self.assertEqual(self.poll(producer, attempt), "length")
        self.assertEqual(self.poll(producer, attempt), "quiet")
        self.assertFalse(self.verify(producer, None))
        self.assertEqual(self.host.calls.count("submit"), 1)
        self.assertNotIn("stop", self.host.calls)

    def test_source_loss_after_owner_drain_withholds_the_terminal(self):
        producer = self.open()
        attempt = self.start(producer)
        self.host.frames.extend((Frame(attempt, 1, "TEXT", "fixture"),
                                 Frame(attempt, 2, "STOP"),
                                 Frame(attempt, 3, "WORKER_DONE", idle=True)))
        self.assertEqual(self.poll(producer, attempt), "delta")
        self.assertEqual(self.poll(producer, attempt), "pending")
        self.assertFalse(self.owner.drained(attempt))

        # The armed source is lost on revalidation after Owner commits, even
        # though the fixture authority's in-flight current() still returns True.
        def lose_after_drain():
            if self.owner.drained(attempt):
                self.authority.notify()

        self.authority.on_current = lose_after_drain
        result = self.on(producer.poll, producer.grant, attempt=attempt, **self.scope())
        self.assertTrue(self.owner.drained(attempt))
        self.assertEqual((result.kind, result.text), ("held", ""))
        before = list(self.host.calls)
        self.assertEqual(self.poll(producer, attempt), "held")
        self.assertIsNone(self.start(producer))
        self.assertEqual(self.host.calls, before)
        self.assertNotIn("cancel", before)
        self.assertNotIn("stop", before)

    def test_local_retire_and_active_quit_do_not_cancel_or_stop(self):
        producer = self.open()
        attempt = self.start(producer)
        self.assertIsNone(self.authorize(producer))
        self.assertTrue(self.on(producer.retire, producer.grant, **self.scope()))
        self.assertIsNone(self.authorize(producer))
        self.assertEqual(self.poll(producer, attempt), "held")
        self.assertIsNone(self.owner._shutdown_task)
        self.assertNotIn("cancel", self.host.calls)
        self.assertNotIn("stop", self.host.calls)

    def test_authenticated_original_quit_exact_task_ticket_ack_and_worker_listener(self):
        producer = self.open()
        self.assertTrue(self.on(producer.retire, producer.grant, **self.scope()))
        self.assertIsNone(self.authorize(producer, object()))
        quit = self.authorize(producer)
        self.assertIsNotNone(quit)
        self.assertFalse(self.on(producer.note_stop, quit, authority=self.authority,
                                 ticket=Stop(self.binding), accepted=True))
        self.note(producer, quit)
        self.assertIsNone(self.origin.run_until_complete(producer.begin_shutdown(quit)))
        self.assertIsNone(self.origin.run_until_complete(producer.begin_shutdown(quit)))
        self.assertEqual(self.host.calls.count("stop"), 1)
        receipt = self.receipt()
        self.assertFalse(self.verify(producer, quit, replace(receipt, ack=replace(receipt.ack))))
        self.assertFalse(self.verify(producer, quit, replace(receipt, worker_listener=object())))
        self.assertFalse(self.verify(producer, quit, replace(receipt, generation=self.binding.generation + 1)))
        self.assertFalse(self.verify(producer, quit, receipt, object()))
        self.assertTrue(self.verify(producer, quit, receipt))
        self.assertFalse(self.verify(producer, quit, receipt))

    def test_owner_success_without_native_observation_is_not_stop_proof(self):
        producer = self.open()
        quit = self.authorize(producer)
        self.host.at_stop = lambda t: producer.note_stop(quit, authority=self.authority,
                                                         ticket=t, accepted=True)
        self.origin.run_until_complete(producer.begin_shutdown(quit))
        self.assertTrue(self.owner._shutdown_task.result())
        self.assertFalse(self.verify(producer, quit))

    def test_pending_or_failed_original_stop_remains_unproven(self):
        producer = self.open()
        quit = self.authorize(producer)
        self.host.release_stop = self.host.port_closed = False
        self.host.at_stop = lambda t: producer.note_stop(quit, authority=self.authority,
                                                         ticket=t, accepted=True)
        self.host.at_ack = lambda ack: self.assertFalse(
            producer.note_stopped(quit, authority=self.authority, ack=ack))

        async def run():
            waiter = asyncio.create_task(producer.begin_shutdown(quit))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertIsNotNone(self.host.ticket)
            self.assertFalse(producer.verify_stopped(quit, authority=self.authority, receipt=self.receipt()))
            self.host.release_stop = True
            await waiter

        self.origin.run_until_complete(run())
        self.assertFalse(self.owner._shutdown_task.result())
        self.assertFalse(self.verify(producer, quit))
        self.assertIsNone(self.authorize(producer))


if __name__ == "__main__":
    unittest.main()
