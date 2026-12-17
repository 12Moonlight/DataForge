"""A-shaped Python callback ABI; not A's native launcher or transport."""
from dataclasses import replace
import gc
import socket
import subprocess
import unittest
from unittest.mock import patch
from weakref import ref

import test_local_serving_v11_desktop_pilot_producer as fixture

from dataforge_workbench.local_serving_v11.desktop_lease_intake import DesktopLeaseIntake, HostOfferedLease
from dataforge_workbench.local_serving_v11.desktop_pilot_producer import DesktopCreation, DesktopProducer
from dataforge_workbench.local_serving_v11.desktop_stock_join import StockProducerFactory
from dataforge_workbench.local_serving_v11.entrypoint import review_plan
from dataforge_workbench.local_serving_v11.owner import Binding, Owner


class JoinTests(unittest.TestCase):
    def setUp(self):
        for obj, method in ((socket, "socket"), (socket, "socketpair"), (subprocess, "Popen")):
            guard = patch.object(obj, method, fixture.deny)
            guard.start()
            self.addCleanup(guard.stop)
        self.loop = fixture._Loop()
        self.addCleanup(self.loop.close)
        self.ref, self.view, self.fence = object(), object(), object()
        self.plan = review_plan(config_sha256=fixture.CONFIG)
        b = Binding(object(), object(), object(), object(), 3)
        self.host = fixture._Host(b, self.plan)
        self.owner = Owner(b, self.plan, self.host, clock=self.loop.time)
        row = DesktopCreation(self.owner, b, self.loop, self.view, self.fence,
                              object(), "desktop-exclusive", False)
        self.authority = fixture._Authority(row, self.host)
        self.offer = HostOfferedLease(self.ref, self.loop, self.owner, b, self.view, self.fence,
                                      self.authority)
        self.taking = self.spent = False
        self.takes = []

    def scope(self):
        return dict(view=self.view, fence=self.fence)

    def take(self, token):
        # Mimic only the A hook's phase and one-use checks, not a native signer.
        self.takes.append(token)
        if token is not self.ref or not self.taking or self.spent:
            return None
        self.spent = True
        return self.offer

    def factory(self, **overrides):
        opts = dict(origin_loop=self.loop, **self.scope(), config_sha256=fixture.CONFIG,
                    current=lambda: True, enabled=True)
        opts.update(overrides)
        return StockProducerFactory(**opts)

    def on(self, fn, *args, loop=None, **opts):
        async def run():
            return fn(*args, **opts)
        return (loop or self.loop).run_until_complete(run())

    def issue(self, factory, **overrides):
        opts = dict(offer_ref=self.ref, origin_loop=self.loop, **self.scope(),
                    config_sha256=fixture.CONFIG, take_offer=self.take)
        opts.update(overrides)
        return self.on(factory, **opts)

    def prepare(self, intake):
        self.taking = True
        try:
            # A calls unbound prepare only after verifying exact class and take.
            return self.on(DesktopLeaseIntake.prepare, intake, self.ref, **self.scope())
        finally:
            self.taking = False

    def test_default_off_or_unapproved_config_never_calls_a(self):
        self.assertIsNone(self.issue(self.factory(enabled=False)))
        self.assertIsNone(self.issue(self.factory(current=None)))
        self.assertIsNone(self.issue(self.factory(), config_sha256="ab" * 32))
        self.assertEqual(self.takes, [])
        self.assertEqual(self.host.calls, [])

    def test_exact_loop_and_scope_before_intake(self):
        f = self.factory()
        other = fixture._Loop()
        try:
            self.assertIsNone(self.issue(f, loop=other))
            self.assertIsNone(self.issue(f, origin_loop=other))
        finally:
            other.close()
        self.assertIsNone(self.issue(f, view=object()))
        self.assertIsNone(self.issue(f, fence=object()))
        self.assertIs(type(self.issue(f)), DesktopLeaseIntake)
        self.assertEqual(self.takes, [])

    def test_exact_a_callback_unwrapped_and_a_prepares_same_producer_once(self):
        f, take = self.factory(), self.take
        real_open = DesktopProducer.open
        observed = []

        def record(*args, **kwargs):
            result = real_open(*args, **kwargs)
            observed.append(result)
            return result

        with patch.object(DesktopProducer, "open", side_effect=record):
            intake = self.issue(f, take_offer=take)
            self.assertIs(type(intake), DesktopLeaseIntake)
            self.assertIs(intake._take, take)
            self.assertEqual(self.takes, [])
            self.assertEqual(observed, [])
            producer = self.prepare(intake)
            self.assertIs(type(producer), DesktopProducer)
            self.assertIs(producer, observed[0])
            self.assertIsNone(self.prepare(intake))
            self.assertIsNone(self.issue(f, take_offer=take))
        self.assertEqual(len(observed), 1)
        self.assertEqual(self.takes, [self.ref])
        self.assertEqual(self.authority.calls[:3], ["creator", "arm", "launch"])
        self.assertEqual(self.host.calls, ["observe"])

    def test_native_loss_before_a_prepare_retires_exact_pending_without_poll(self):
        f = self.factory()
        intake = self.issue(f)
        self.assertFalse(f.invalidate(view=self.view, fence=object()))
        self.assertTrue(f.invalidate(**self.scope()))
        self.assertIsNone(self.prepare(intake))
        self.assertEqual(self.takes, [])
        self.assertEqual(self.authority.calls, [])

    def test_late_true_native_scan_cannot_resurrect_lost_intake(self):
        def current():
            f.invalidate(**self.scope())
            return True
        f = self.factory(current=current)
        self.assertIsNone(self.issue(f))
        self.assertIsNone(self.issue(f))
        self.assertEqual(self.takes, [])

    def test_native_loss_during_a_prepare_drops_opened_provisional(self):
        f = self.factory()
        intake = self.issue(f)
        self.authority.on_launch = lambda: f.invalidate(**self.scope())
        self.assertIsNone(self.prepare(intake))
        self.assertIsNone(self.prepare(intake))
        self.assertEqual(self.takes, [self.ref])
        self.assertNotIn("submit", self.host.calls)
        self.assertIsNone(self.owner._shutdown_task)

    def test_a_mismatched_binding_refuses_without_retry_or_proof(self):
        f = self.factory()
        offering = self.offer
        self.offer = replace(offering, binding=replace(offering.binding))
        intake = self.issue(f)
        self.assertIsNone(self.prepare(intake))
        self.offer = offering
        self.assertIsNone(self.prepare(intake))
        self.assertEqual(self.takes, [self.ref])
        self.assertEqual(self.authority.calls, [])

    def test_native_current_exception_fails_closed(self):
        def fail():
            raise RuntimeError("synthetic liveness failure")
        f = self.factory(current=fail)
        self.assertIsNone(self.issue(f))
        self.assertIsNone(self.issue(f))
        self.assertEqual(self.takes, [])

    def test_factory_does_not_retain_a_through_returned_intake(self):
        f = self.factory()
        intake = self.issue(f)
        weak = ref(intake)
        del intake
        gc.collect()
        self.assertIsNone(weak())
        self.assertTrue(f.invalidate(**self.scope()))
        self.assertEqual(self.takes, [])


if __name__ == "__main__":
    unittest.main()
