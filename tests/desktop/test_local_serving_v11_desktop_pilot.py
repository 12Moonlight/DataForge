"""Run the new one-shot adapter with the exact Owner, synthetic Host/clock, and no I/O."""
from __future__ import annotations

from collections import deque
from dataclasses import replace
import socket
from threading import Thread
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import desktop_pilot_session as A
from dataforge_workbench.local_serving_v11 import owner as O


MESSAGES = (("user", "synthetic"),)


def denied(*_a, **_kw):
    raise AssertionError("Network/worker operation forbidden for this test")


class Host:
    def __init__(self):
        self.binding = O.Binding(object(), object(), object(), object(), 9)
        self.plan = O.Plan("1"*64, 10, "2"*64, 8, "3"*40, "4"*40, "Q4", "fixture",
                           "5"*40, "6"*64, 19, "7"*64, "8"*64, "9"*64,
                           "linux", "x86_64", "none", "cpu", 512, 2, 1, 0, "127.0.0.1", True)
        self.now = 0
        self.owner = O.Owner(self.binding, self.plan, host=self, clock=lambda: self.now)
        self.model = "df-" + self.plan.model_sha256
        self.calls = []
        self.frames = deque()
        self.ack = self.cancel_ticket = self.on_submit = self.on_poll = None
        self.submit_ok = True

    def observe(self, binding):
        self.calls.append("observe")
        assert binding is self.binding
        return O.Observation(binding, replace(self.plan), "a"*64, 1, True, binding.process,
                             binding.process, True, True)

    def submit(self, handle, messages):
        self.calls.append("submit")
        assert handle.binding is self.binding and messages == MESSAGES
        if self.on_submit:
            self.on_submit()
        return self.submit_ok

    def poll(self, handle):
        self.calls.append("poll")
        assert handle.binding is self.binding
        if self.on_poll:
            self.on_poll()
        return self.frames.popleft() if self.frames else None

    def cancel(self, ticket):
        self.calls.append("owner_internal_cleanup")
        self.cancel_ticket = ticket
        return True

    def poll_cancel(self, ticket):
        self.calls.append("owner_internal_quiescence")
        assert ticket is self.cancel_ticket
        return self.ack

    stop = poll_stop = denied

    def grant(self, *, binding=None, view=None):
        return A.ExclusiveOwnerLease(self.owner, binding or self.binding, self.model, view or object())


class Scenarios(unittest.TestCase):
    def setUp(self):
        for name in ("connect", "connect_ex"):
            guard = patch.object(socket.socket, name, denied)
            guard.start()
            self.addCleanup(guard.stop)
        guard = patch.object(socket, "getaddrinfo", denied)
        guard.start()
        self.addCleanup(guard.stop)
        self.h = Host()
        self.g = self.h.grant()
        self.eligible = True

    def guard(self, lease):
        return self.eligible and lease is self.g

    def open(self):
        return A.DesktopSession.open(self.g, view=self.g.view, current_exclusive=self.guard)

    def begin(self):
        s = self.open()
        self.assertIsNotNone(s)
        a = self.start(s)
        self.assertIs(type(a), O.Attempt)
        self.assertIs(a.binding, self.h.binding)
        return s, a

    def start(self, session):
        return session.start(self.g, view=self.g.view, messages=MESSAGES)

    def poll(self, session, a):
        return session.poll(self.g, view=self.g.view, attempt=a)

    def emit(self, attempt, seq, kind, text="", idle=False):
        self.h.frames.append(O.Frame(attempt, seq, kind, text, idle))

    def test_default_no_capability_no_owner_effect_and_wrong_view_non_consuming(self):
        for lease, view, guard in ((None, self.g.view, self.guard),
                                   (self.g, self.g.view, None),
                                   (self.g, object(), self.guard)):
            with self.subTest(lease=lease is None, guard=guard is None):
                self.assertIsNone(A.DesktopSession.open(lease, view=view, current_exclusive=guard))
        self.assertEqual(self.h.calls, [])
        self.assertIsNotNone(self.open())

    def test_wrong_binding_rejected_before_any_submit_even_with_guard_true(self):
        self.g = self.h.grant(binding=O.Binding(object(), object(), object(), object(), 10))
        self.assertIsNone(self.open())
        self.assertEqual(self.h.calls, [])

    def test_http_owner_not_eligible_and_no_cross_owner_tick(self):
        http = Host()
        request = http.owner.start(http.model, MESSAGES)  # in-memory existing unrelated turn
        other = http.grant()
        before = list(http.calls)
        self.assertIsNone(A.DesktopSession.open(other, view=other.view, current_exclusive=lambda _: True))
        s, a = self.begin()
        self.assertEqual(s.poll(other, view=other.view, attempt=request).kind, "stale")
        self.assertFalse(s.retire(other, view=other.view))
        self.assertEqual(http.calls, before)
        self.assertFalse(http.owner.drained(request))
        self.assertIs(a.binding, self.h.binding)

    def test_non_boolean_arbiter_denial_and_no_capability_replay(self):
        self.assertIsNone(A.DesktopSession.open(self.g, view=self.g.view, current_exclusive=lambda _: 1))
        self.assertIsNone(self.open())
        again = self.h.grant()
        self.assertIsNone(A.DesktopSession.open(again, view=again.view, current_exclusive=lambda _: True))
        self.assertEqual(self.h.calls, [])

    def test_host_revoked_during_submit_does_not_expose_attempt_or_replay(self):
        s = self.open()
        self.h.on_submit = lambda: setattr(self, "eligible", False)
        self.assertIsNone(self.start(s))
        self.assertIsNone(self.start(s))
        self.assertIsNone(self.open())
        self.assertEqual(self.h.calls.count("submit"), 1)
        self.assertNotIn("owner_internal_cleanup", self.h.calls)

    def test_double_start_alias_attempt_and_other_view_no_owner_effect(self):
        s, a = self.begin()
        before = list(self.h.calls)
        self.assertIsNone(self.start(s))
        self.assertEqual(self.poll(s, O.Attempt(a.binding)).kind, "stale")
        self.assertEqual(s.poll(self.g, view=object(), attempt=a).kind, "stale")
        self.assertEqual(self.h.calls, before)

    def test_wrong_thread_does_not_poll_or_adopt(self):
        s, a = self.begin()
        results = []
        before = list(self.h.calls)
        t = Thread(target=lambda: results.extend([self.poll(s, a).kind, self.open()]))
        t.start()
        t.join(timeout=2)
        self.assertEqual(results, ["stale", None])
        self.assertEqual(self.h.calls, before)

    def test_late_foreign_frame_does_not_count_as_first_text_or_normal_end(self):
        s, a = self.begin()
        self.emit(O.Attempt(a.binding), 1, "TEXT", "do not emit")
        self.assertEqual(self.poll(s, a).kind, "pending")
        self.emit(a, 1, "TEXT", "expected")
        result = self.poll(s, a)
        self.assertEqual((result.kind, result.text), ("delta", "expected"))

    def test_normal_stop_needs_drain_and_does_not_repeat(self):
        s, a = self.begin()
        self.emit(a, 1, "TEXT", "a")
        self.emit(a, 2, "STOP")
        self.assertEqual([self.poll(s, a).kind for _ in range(3)], ["delta", "pending", "pending"])
        self.assertFalse(self.h.owner.drained(a))
        self.emit(a, 3, "WORKER_DONE", idle=True)
        self.assertEqual(self.poll(s, a).kind, "stop")
        self.assertTrue(self.h.owner.drained(a))
        self.assertEqual(self.poll(s, a).kind, "quiet")
        self.assertIsNone(self.start(s))
        self.assertNotIn("owner_internal_cleanup", self.h.calls)

    def test_normal_length_requires_exact_worker_done(self):
        s, a = self.begin()
        self.emit(a, 1, "TEXT", "a")
        self.emit(a, 2, "LENGTH")
        self.emit(O.Attempt(a.binding), 3, "WORKER_DONE", idle=True)
        self.emit(a, 3, "WORKER_DONE", idle=True)
        self.assertEqual([self.poll(s, a).kind for _ in range(4)], ["delta", "pending", "pending", "length"])

    def test_duplicate_frame_holds_never_exposing_normal_end(self):
        s, a = self.begin()
        self.emit(a, 1, "TEXT", "a")
        self.emit(a, 1, "TEXT", "duplicate")
        self.assertEqual([self.poll(s, a).kind for _ in range(3)], ["delta", "held", "held"])
        self.assertIsNone(self.start(s))
        self.assertEqual(self.h.calls.count("poll"), 2)

    def test_quiescence_following_timeout_is_not_normal_or_proven_cancel(self):
        s, a = self.begin()
        self.h.now = 61  # Owner's own deadline: adapter has no operator cancel method.
        self.assertEqual(self.poll(s, a).kind, "held")
        self.h.ack = O.Idle(self.h.cancel_ticket, True)
        self.h.owner.tick()  # external owner observes quiescence, not cancel-applied
        self.assertTrue(self.h.owner.drained(a))
        before = list(self.h.calls)
        self.assertEqual(self.poll(s, a).kind, "held")
        self.assertIsNone(self.start(s))
        self.assertEqual(self.h.calls, before)

    def test_retire_withholds_already_buffered_text_and_never_cancels_or_ticks(self):
        s, a = self.begin()
        self.emit(a, 1, "TEXT", "never publish")
        before = list(self.h.calls)
        self.assertTrue(s.retire(self.g, view=self.g.view))
        self.assertEqual(self.poll(s, a).kind, "held")
        self.assertEqual(self.h.calls, before)

    def test_retire_during_host_poll_never_emits_returning_text(self):
        s, a = self.begin()
        self.emit(a, 1, "TEXT", "never publish")
        self.h.on_poll = lambda: s.retire(self.g, view=self.g.view)
        result = self.poll(s, a)
        self.assertEqual((result.kind, result.text), ("held", ""))
        self.assertEqual(self.poll(s, a).kind, "held")
        self.assertNotIn("owner_internal_cleanup", self.h.calls)

    def test_stale_adapter_never_ticks_a_successor_even_if_registrar_incorrectly_stays_live(self):
        s, a = self.begin()
        self.emit(a, 1, "TEXT", "a")
        self.emit(a, 2, "STOP")
        self.emit(a, 3, "WORKER_DONE", idle=True)
        # Explicitly simulate a caller violating the exclusive grant contract.
        for _ in range(3):
            self.h.owner.poll(a)
        other = self.h.owner.start(self.h.model, MESSAGES)
        before = list(self.h.calls)
        self.h.now = 600  # a wrong poll would tick and cancel the successor silently
        self.assertEqual(self.poll(s, a).kind, "held")
        self.assertEqual(self.h.calls, before)
        self.assertFalse(self.h.owner.drained(other))

    def test_uncertain_submit_no_handle_to_ui_and_no_retry(self):
        self.h.submit_ok = False
        s = self.open()
        self.assertIsNone(self.start(s))
        self.assertIsNone(self.start(s))
        self.assertEqual(self.h.calls.count("submit"), 1)
