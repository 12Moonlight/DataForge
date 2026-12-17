"""Scripted source ledgers + real Python R2 issue/receipt path, no native app."""
import asyncio
from dataclasses import replace
import sys
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11.desktop_cancel_handoff import Observation
from dataforge_workbench.local_serving_v11.desktop_cancel_registrar import (
    ExplicitCancel, VerifiedTurn, register_cancel,
)
from dataforge_workbench.local_serving_v11.desktop_pilot_producer import (
    DesktopCreation, LaunchObservation,
)
import test_local_serving_v11_cancel_issue as dispatch


class Ledger:
    def __init__(self, record):
        self.record = record
        self.notify = None
        self.arms = 0

    def arm(self, notify):
        self.arms += 1
        self.notify = notify
        return self.record

    def current(self):
        return self.record


@unittest.skipUnless(sys.platform == "linux", "Private R2 registration")
class RegistrarTests(unittest.IsolatedAsyncioTestCase):
    async def begin(self, **options):
        x = self.x = dispatch.IssueTests()
        x.addCleanup = self.addCleanup
        await x.begin(**options)
        snap = object()
        self.row = DesktopCreation(x.owner, x.turn.binding, asyncio.get_running_loop(),
                                   x.scope["view"], x.scope["fence"], snap,
                                   "desktop-exclusive", False)
        self.launch = LaunchObservation(self.row, snap, snap, x.authority.obs)
        self.pair(self.launch)

    def pair(self, launch):
        self.turn = VerifiedTurn(launch, self.x.turn)
        self.admission = Ledger(self.turn)
        self.orders = Ledger(ExplicitCancel(self.turn, self.x.scope["request"]))

    def register(self):
        return register_cancel(owner=self.x.owner, admission=self.admission,
                               orders=self.orders, enabled=True)

    def denied(self):
        self.assertIsNone(self.register())
        self.x.cancel.assert_not_called()

    async def test_off_by_default_wrong_loop_and_missing_sources(self):
        await self.begin()
        args = dict(owner=self.x.owner, admission=self.admission, orders=self.orders)
        self.assertIsNone(register_cancel(owner=self.x.owner))
        self.assertIsNone(register_cancel(**args))
        self.assertIsNone(register_cancel(**args, enabled=1))
        for bad in (dict(admission=None), dict(orders=None), dict(orders=self.admission)):
            self.assertIsNone(register_cancel(**{**args, **bad}, enabled=True))
        self.assertIsNone(await asyncio.to_thread(self.register))
        self.assertEqual((self.admission.arms, self.orders.arms), (0, 0))
        self.x.cancel.assert_not_called()

    async def test_exact_original_registration_survives_release_for_one_read(self):
        await self.begin()
        gate = self.register()
        self.assertIsNotNone(gate)
        self.assertIsNone(self.register())
        await self.x.drain()
        self.assertIsNone(self.x.owner._active)
        self.assertIsNone(self.x.owner._cancel)
        self.assertIs(gate.take(**self.x.scope), Observation.CLEANUP_OBSERVED)
        self.assertIsNone(gate.take(**self.x.scope))
        self.assertEqual((self.admission.arms, self.orders.arms), (1, 1))

    async def test_http_history_not_an_exclusive_admission(self):
        await self.begin()
        self.pair(replace(self.launch, creation=replace(self.row, ever_published_http=True)))
        self.denied()
        self.assertEqual(self.orders.arms, 0)

    async def test_unrelated_mapped_snapshot(self):
        await self.begin()
        self.pair(replace(self.launch, mapped_snapshot=object()))
        self.denied()
        self.assertEqual(self.orders.arms, 0)

    async def test_valid_looking_but_different_load_receipt(self):
        await self.begin()
        self.pair(replace(self.launch, load=replace(self.launch.load, receipt_sha256="3" * 64)))
        self.denied()
        self.assertEqual(self.orders.arms, 0)

    async def test_admission_cannot_reconstruct_the_attempt(self):
        await self.begin()
        self.admission.record = replace(self.turn, attempt=replace(self.x.turn))
        self.denied()
        self.assertEqual(self.orders.arms, 0)

    async def test_order_must_name_identical_admission(self):
        await self.begin()
        self.orders.record = replace(self.orders.record, turn=replace(self.turn))
        self.denied()
        self.orders.record = replace(self.orders.record, turn=self.turn)
        self.denied()
        self.assertEqual((self.admission.arms, self.orders.arms), (1, 1))

    async def test_worker_identity_cannot_double_as_request(self):
        await self.begin()
        self.orders.record = replace(self.orders.record, request=self.row.binding.worker)
        self.denied()

    async def test_arm_loss_before_order_even_if_turn_returned(self):
        await self.begin()

        def lost(notify):
            notify()
            return self.turn

        self.admission.arm = lost
        self.denied()
        self.assertEqual(self.orders.arms, 0)

    async def test_order_rotation_during_current_lookup(self):
        await self.begin()
        self.orders.current = lambda: replace(self.orders.record)
        self.denied()

    async def test_reentry_during_registration_cannot_rearm(self):
        await self.begin()
        nested = []
        arm = self.orders.arm

        def reenter(notify):
            nested.append(self.register())
            return arm(notify)

        self.orders.arm = reenter
        gate = self.register()
        self.assertEqual(nested, [None])
        await self.x.drain()
        self.assertIs(gate.take(**self.x.scope), Observation.CLEANUP_OBSERVED)

    async def test_http_cancellation_in_request_ledger_never_adopted(self):
        await self.begin()

        def foreign(notify):
            self.x.foreign_cancel()
            return self.orders.record

        self.orders.arm = foreign
        self.assertIsNone(self.register())
        await self.x.drain()
        self.assertIsNotNone(self.x.host.take_cancel_idle(self.x.owner, self.x.turn, enabled=True))

    async def test_original_cutoff_crossed_while_arming(self):
        await self.begin()

        def late(notify):
            self.x.now = self.x.owner._deadline
            self.x.owner._deadline += 1
            return self.orders.record

        self.orders.arm = late
        self.denied()

    async def test_loss_after_send_keeps_only_cleanup(self):
        await self.begin()
        observe = self.x.authority.observe

        def lose(binding):
            if self.x.host._native._ticket is not None:
                self.admission.notify()
            return observe(binding)

        with patch.object(self.x.authority, "observe", side_effect=lose):
            self.assertIsNone(self.register())
        await self.x.drain()

    async def test_order_revocation_while_draining_without_a_poll(self):
        await self.begin()
        gate = self.register()
        await asyncio.to_thread(self.orders.notify)
        self.assertTrue(gate._retired)
        await self.x.drain()
        self.assertIsNone(gate.take(**self.x.scope))

    async def test_stale_admission_after_owner_release(self):
        await self.begin()
        gate = self.register()
        await self.x.drain()
        self.admission.record = replace(self.turn)
        self.assertIsNone(gate.take(**self.x.scope))

    async def test_no_stock_registration(self):
        await self.begin(stock=True)
        self.denied()
        self.assertEqual(self.admission.arms, 0)
