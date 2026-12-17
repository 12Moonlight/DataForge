"""Exact Python intake: no registrar, native Authority, sockets or worker."""
from dataclasses import replace
import socket
import subprocess
from threading import Thread
import unittest
from unittest.mock import patch

import test_local_serving_v11_desktop_pilot_producer as fixture

from dataforge_workbench.local_serving_v11.desktop_lease_intake import (
    DesktopLeaseIntake, HostOfferedLease,
)
from dataforge_workbench.local_serving_v11.desktop_pilot_producer import DesktopCreation, DesktopProducer
from dataforge_workbench.local_serving_v11.entrypoint import review_plan
from dataforge_workbench.local_serving_v11.owner import Binding, Owner


class IntakeTests(unittest.TestCase):
    def setUp(self):
        for mod, name in ((socket, "socket"), (socket, "socketpair"), (subprocess, "Popen")):
            guard = patch.object(mod, name, fixture.deny)
            guard.start()
            self.addCleanup(guard.stop)
        self.loop = fixture._Loop()
        self.addCleanup(self.loop.close)
        self.ref, self.view, self.fence = object(), object(), object()
        self.calls = []
        self.stock = review_plan(config_sha256=fixture.CONFIG)
        self.reset_offer()

    def reset_offer(self):
        b = Binding(object(), object(), object(), object(), 7)
        self.host = fixture._Host(b, self.stock)
        self.owner = Owner(b, self.stock, self.host, clock=self.loop.time)
        row = DesktopCreation(self.owner, b, self.loop, self.view, self.fence,
                              object(), "desktop-exclusive", False)
        self.authority = fixture._Authority(row, self.host)
        self.offer = HostOfferedLease(self.ref, self.loop, self.owner, b, self.view, self.fence,
                                      self.authority)

    def take(self, ref):
        self.calls.append(ref)
        return self.offer

    def intake(self, **overrides):
        options = dict(offer_ref=self.ref, origin_loop=self.loop, view=self.view, fence=self.fence,
                       config_sha256=fixture.CONFIG, take_offer=self.take, enabled=True)
        options.update(overrides)
        return DesktopLeaseIntake(**options)

    def on(self, fn, *args, loop=None, **opts):
        async def run():
            return fn(*args, **opts)
        return (loop or self.loop).run_until_complete(run())

    def scope(self):
        return dict(view=self.view, fence=self.fence)

    def prepare(self, intake):
        return self.on(intake.prepare, self.ref, **self.scope())

    def test_default_off_missing_host_or_bad_config_never_takes(self):
        for opts in ({"enabled": False}, {"enabled": 1}, {"take_offer": None},
                     {"config_sha256": "0" * 64}):
            self.assertIsNone(self.prepare(self.intake(**opts)))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.authority.calls, [])

    def test_wrong_ref_view_fence_or_loop_does_not_spend(self):
        intake = self.intake()
        self.assertIsNone(self.on(intake.prepare, object(), **self.scope()))
        self.assertIsNone(self.on(intake.prepare, self.ref, view=object(), fence=self.fence))
        self.assertIsNone(self.on(intake.prepare, self.ref, view=self.view, fence=object()))
        other = fixture._Loop()
        try:
            self.assertIsNone(self.on(intake.prepare, self.ref, loop=other, **self.scope()))
        finally:
            other.close()
        self.assertEqual(self.calls, [])
        self.assertIsNotNone(self.prepare(intake))

    def test_misbound_host_record_refused_before_arming(self):
        original = self.offer
        replacements = (dict(offer_ref=object()), dict(view=object()), dict(fence=object()),
                        dict(origin_loop=object()), dict(binding=replace(original.binding)),
                        dict(owner=object()), dict(authority=None))
        for opts in replacements:
            with self.subTest(field=tuple(opts)):
                self.offer = replace(original, **opts)
                self.assertIsNone(self.prepare(self.intake()))
        self.assertEqual(self.authority.calls, [])
        self.assertEqual(self.host.calls, [])

    def test_one_use_before_callback_and_exact_loss_arm_before_proof(self):
        def take(ref):
            self.assertIsNone(intake.prepare(ref, **self.scope()))
            return self.take(ref)
        intake = self.intake(take_offer=take)
        provisional = self.prepare(intake)
        self.assertIs(type(provisional), DesktopProducer)
        self.assertEqual(self.authority.calls[:3], ["creator", "arm", "launch"])
        self.assertEqual(self.host.calls, ["observe"])
        self.assertEqual(self.calls, [self.ref])
        self.assertIsNone(self.prepare(intake))

    def test_uncertain_host_take_is_not_retried(self):
        def take(ref):
            self.calls.append(ref)
            raise RuntimeError("test provider exception")
        intake = self.intake(take_offer=take)
        self.assertIsNone(self.prepare(intake))
        self.assertIsNone(self.prepare(intake))
        self.assertEqual(self.calls, [self.ref])
        self.assertEqual(self.host.calls, [])

    def test_cross_thread_pending_loss_closes_without_polls(self):
        intake = self.intake()
        retired = []
        observer = Thread(target=lambda: retired.append(intake.retire_pending(self.ref, **self.scope())))
        observer.start()
        observer.join()
        self.assertEqual(retired, [True])
        self.assertIsNone(self.prepare(intake))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.host.calls, [])

    def test_exact_pending_loss_during_take_never_reaches_proof(self):
        def take(ref):
            self.calls.append(ref)
            self.assertTrue(intake.retire_pending(ref, **self.scope()))
            return self.offer
        intake = self.intake(take_offer=take)
        self.assertIsNone(self.prepare(intake))
        self.assertIsNone(self.prepare(intake))
        self.assertEqual(self.calls, [self.ref])
        self.assertEqual(self.authority.calls, [])
        self.assertEqual(self.host.calls, [])

    def test_native_replay_of_lost_source_at_arm_never_observes(self):
        self.authority.on_arm = lambda: self.authority.notify()
        self.assertIsNone(self.prepare(self.intake()))
        self.assertEqual(self.authority.calls, ["creator", "arm"])
        self.assertEqual(self.host.calls, [])

    def test_pending_retirement_during_proof_cannot_escape_as_provisional(self):
        intake = self.intake()
        self.authority.on_launch = lambda: intake.retire_pending(self.ref, **self.scope())
        self.assertIsNone(self.prepare(intake))
        # The separately armed source has not replayed loss in this fixture;
        # a read-only Owner verification may be in flight, but nothing starts.
        self.assertEqual(self.host.calls, ["observe"])
        self.assertIsNone(self.owner._active)
        self.assertIsNone(self.owner._shutdown_task)
        self.assertIsNone(self.prepare(intake))

    def test_late_retirement_is_not_successor_retirement(self):
        old_ref, old_fence = self.ref, self.fence
        old_scope = self.scope()
        previous = self.intake()
        self.assertTrue(previous.retire_pending(old_ref, **old_scope))

        self.ref, self.fence = object(), object()  # same view and model, fresh scope
        self.reset_offer()
        latest = self.intake()
        self.assertFalse(latest.retire_pending(old_ref, **old_scope))
        self.assertFalse(latest.retire_pending(self.ref, view=self.view, fence=old_fence))
        newer = self.prepare(latest)
        self.assertIsNotNone(newer)
        self.assertTrue(previous.retire_pending(old_ref, **old_scope))
        self.assertTrue(self.on(newer.current, newer.grant, **self.scope()))
        self.assertEqual(self.host.calls, ["observe"])


if __name__ == "__main__":
    unittest.main()
