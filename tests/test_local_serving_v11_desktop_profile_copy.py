"""Private phase correlation only: no native authorization, key or clipboard."""
import asyncio
from dataclasses import replace
import os
from threading import Thread
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11.desktop_profile_copy import (
    CopyReceiptGate, _GestureMarker, _ObservedAcknowledgement,
)
from dataforge_workbench.local_serving_v11.entrypoint import ReviewSession, review_plan
from dataforge_workbench.local_serving_v11.owner import Binding, Owner
from dataforge_workbench.local_serving_v11.server import LocalServer
from test_local_serving_v11_entrypoint import _CONFIG, _Prepared


_PLAN = review_plan(config_sha256=_CONFIG)


def _owner():
    binding = Binding(object(), object(), object(), object(), 1)
    host = _Prepared(binding, replace(_PLAN), 1234567890)
    return Owner(binding, _PLAN, host), host


@unittest.skipUnless(os.environ.get("DATAFORGE_V11_LOOPBACK_TESTS") == "1", "opt-in loopback only")
class CopyCorrelationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        owner, self.host = _owner()
        self.server = await LocalServer(owner).start()
        self.session = ReviewSession(owner, self.server)
        self.addAsyncCleanup(self.server.stop)
        self.key = self.enterContext(patch.object(self.server, "issue_key",
                                                  side_effect=AssertionError("no profile activity")))
        self.addCleanup(self.key.assert_not_called)
        copy = self.enterContext(patch.object(self.server, "copy_connection_profile",
                                              side_effect=AssertionError("no clipboard sink")))
        reserve = self.enterContext(patch.object(self.server, "_new_credential",
                                                 side_effect=AssertionError("no key material")))
        self.addCleanup(copy.assert_not_called)
        self.addCleanup(reserve.assert_not_called)
        # These ordinary local markers exercise pairing, not the native issuer.
        self.source, self.sink = object(), object()
        self.gate = CopyReceiptGate(self.session, source=self.source, sink=self.sink)
        self.addCleanup(self.gate.retire_source, self.source)

    def begin(self, gesture=None, *, cutoff=None):
        if gesture is None:
            gesture = _GestureMarker()
        if cutoff is None:
            cutoff = self.loop.time() + 1
        offer = self.gate.begin(source=self.source, sink=self.sink, gesture=gesture, cutoff=cutoff)
        return gesture, offer

    def acknowledge(self, gesture, offer, /, **overrides):
        scope = dict(source=self.source, sink=self.sink, gesture=gesture, offer=offer)
        return self.gate.acknowledge(**(scope | overrides))

    async def test_same_named_listener_is_not_the_original_owner(self):
        another, _ = _owner()
        with self.assertRaisesRegex(ValueError, "^copy receipt unavailable$"):
            CopyReceiptGate(ReviewSession(another, self.server), source=self.source, sink=self.sink)
        for source, sink in ((1, self.sink), (self.source, "copy"), (self.source, self.source)):
            with self.assertRaisesRegex(ValueError, "^copy receipt unavailable$"):
                CopyReceiptGate(self.session, source=source, sink=sink)
        for marker in (False, object(), None):
            self.assertIsNone(self.gate.begin(source=self.source, sink=self.sink, gesture=marker,
                                              cutoff=self.loop.time() + 1))

    async def test_exact_scope_pairs_once_only_and_observation_carries_no_payload(self):
        gesture, offer = self.begin()
        self.assertIsNotNone(offer)
        self.assertIsNone(self.begin()[1])
        for wrong in ({"source": object()}, {"sink": object()}, {"gesture": _GestureMarker()},
                      {"offer": object()}):
            self.assertFalse(self.acknowledge(gesture, offer, **wrong))
        self.assertTrue(self.acknowledge(gesture, offer))
        self.assertFalse(self.acknowledge(gesture, offer))
        matched = await self.gate.wait(offer)
        self.assertIs(type(matched), _ObservedAcknowledgement)
        self.assertFalse(hasattr(matched, "__dict__"))
        self.assertIsNone(await self.gate.wait(offer))
        self.assertIsNone(self.begin(gesture)[1])
        self.assertEqual(len(self.server._keys), 0)

    async def test_lost_owner_after_correlation_does_not_confirm(self):
        gesture, offer = self.begin()
        self.assertTrue(self.acknowledge(gesture, offer))
        saved = self.host.observation
        self.host.observation = None
        self.assertIsNone(await self.gate.wait(offer))
        self.host.observation = saved
        self.assertIsNone(self.begin()[1])

    async def test_http_stop_after_correlation_never_counts_as_native_completion(self):
        gesture, offer = self.begin()
        self.assertTrue(self.acknowledge(gesture, offer))
        self.assertIs(await self.session.stop_http(), True)
        self.assertIsNone(await self.gate.wait(offer))
        self.assertEqual(self.host.stops, 0)

    async def test_expiry_clears_unattended_offer_at_original_boundary(self):
        cut = self.loop.time() + 1
        early, offer = self.begin(cutoff=cut)
        self.assertIsNotNone(offer)
        pending = self.gate._pending
        with patch.object(self.loop, "time", return_value=cut):
            self.gate._expire(pending)
            self.assertFalse(self.acknowledge(early, offer))
        self.assertIsNone(await self.gate.wait(offer))
        self.assertIsNone(self.begin(early)[1])
        next_cut = self.loop.time() + 1
        gesture, other = self.begin(cutoff=next_cut)
        self.assertIsNotNone(other)
        self.assertTrue(self.acknowledge(gesture, other))
        with patch.object(self.loop, "time", return_value=next_cut):
            self.assertIsNone(await self.gate.wait(other))

    async def test_waiter_timeout_and_cancel_never_rearm_marker(self):
        early, offer = self.begin(cutoff=self.loop.time() + 0.05)
        self.assertIsNotNone(offer)
        self.assertIsNone(await asyncio.wait_for(self.gate.wait(offer), 1))
        self.assertIsNone(self.begin(early)[1])
        gesture, next_offer = self.begin()
        waiter = asyncio.create_task(self.gate.wait(next_offer))
        await asyncio.sleep(0)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertFalse(self.acknowledge(gesture, next_offer))
        self.assertIsNone(self.begin(gesture)[1])

    async def test_source_loss_cross_thread_is_visible_before_owner_wakeup(self):
        gesture, offer = self.begin()
        outcomes = []

        def outside():
            outcomes.append(self.acknowledge(gesture, offer))
            outcomes.append(self.gate.retire_source(object()))
            outcomes.append(self.gate.retire_source(self.source))

        t = Thread(target=outside, daemon=True)
        t.start()
        t.join(1)
        self.assertFalse(t.is_alive())
        self.assertEqual(outcomes, [False, False, True])
        self.assertFalse(self.acknowledge(gesture, offer))
        self.assertIsNone(await self.gate.wait(offer))
        self.assertTrue(self.server._enabled)

    async def test_second_waiter_does_not_override_original_offer(self):
        gesture, offer = self.begin()
        first = asyncio.create_task(self.gate.wait(offer))
        await asyncio.sleep(0)
        self.assertIsNone(await self.gate.wait(offer))
        self.assertTrue(self.acknowledge(gesture, offer))
        self.assertIs(type(await first), _ObservedAcknowledgement)

    def _retire_in_thread(self):
        t = Thread(target=lambda: self.gate.retire_source(self.source), daemon=True)
        t.start()
        t.join(1)
        self.assertFalse(t.is_alive())

    async def test_loss_after_valid_sample_wins_before_ack_publication(self):
        gesture, offer = self.begin()
        valid = self.gate._valid

        def sample_then_lose(pending):
            self.assertTrue(valid(pending))
            self._retire_in_thread()
            return True

        with patch.object(self.gate, "_valid", side_effect=sample_then_lose):
            self.assertFalse(self.acknowledge(gesture, offer))
        self.assertIsNone(await self.gate.wait(offer))

    async def test_loss_after_valid_sample_wins_before_wait_publication(self):
        gesture, offer = self.begin()
        self.assertTrue(self.acknowledge(gesture, offer))
        valid = self.gate._valid
        samples = 0

        def sample_then_lose(pending):
            nonlocal samples
            self.assertTrue(valid(pending))
            samples += 1
            if samples == 2:
                self._retire_in_thread()
            return True

        with patch.object(self.gate, "_valid", side_effect=sample_then_lose):
            self.assertIsNone(await self.gate.wait(offer))
        self.assertEqual(samples, 2)
