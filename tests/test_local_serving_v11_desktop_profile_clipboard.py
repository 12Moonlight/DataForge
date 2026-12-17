"""Clipboard completion wiring proofs refuse absent or unrelated native authority."""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11.desktop_profile_clipboard import (
    DesktopClipboardCompletion, _ClipboardAuthority, _ClipboardSink, _NativeConsent,
)
from dataforge_workbench.local_serving_v11.desktop_profile_copy import (
    CopyReceiptGate, _GestureMarker,
)
from dataforge_workbench.local_serving_v11.entrypoint import ReviewSession
from dataforge_workbench.local_serving_v11.server import LocalServer
from test_local_serving_v11_desktop_profile_copy import _owner


class _UncalledSink(_ClipboardSink):
    def __init__(self):
        self.calls = 0

    async def request_write(self, offer, cutoff):
        self.calls += 1
        raise AssertionError("no clipboard side effects")


class _Decline(_ClipboardAuthority):
    def __init__(self, response=None):
        self.response, self.calls, self.prepares, self.verifies = response, 0, 0, 0

    def take_consent(self, gesture, session, source, sink, platform):
        self.calls += 1
        return self.response

    def prepare_write(self, consent, offer):
        self.prepares += 1
        raise AssertionError("no native prepare")

    def verify_completion(self, consent, offer, wire_reply):
        self.verifies += 1
        raise AssertionError("no native verification")


@unittest.skipUnless(os.environ.get("DATAFORGE_V11_LOOPBACK_TESTS") == "1", "opt-in loopback only")
class ClipboardCompletionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        owner, self.host = _owner()
        self.server = await LocalServer(owner).start()
        self.session = ReviewSession(owner, self.server)
        self.addAsyncCleanup(self.server.stop)
        for action in ("_new_credential", "issue_key", "copy_connection_profile"):
            fn = self.enterContext(patch.object(self.server, action,
                                                 side_effect=AssertionError("no credentials")))
            self.addCleanup(fn.assert_not_called)
        self.source, self.sink_epoch, self.sink = object(), object(), _UncalledSink()

    def route(self, *, authority=None, sink=None):
        return DesktopClipboardCompletion(
            self.session, authority=authority, sink=self.sink if sink is None else sink,
            source=self.source, sink_epoch=self.sink_epoch,
        )

    async def test_no_installed_authority_refuses_without_touching_the_listener(self):
        d = self.route()
        with patch.object(self.server, "_current_model") as read_model:
            self.assertIsNone(await d.complete(_GestureMarker()))
        read_model.assert_not_called()
        self.assertEqual(self.sink.calls, 0)

    async def test_raw_callable_sink_is_not_a_trusted_native_sink(self):
        a = _Decline()

        async def raw_sink(*_):
            self.fail("raw sink was invoked")

        d = self.route(authority=a, sink=raw_sink)
        self.assertIsNone(await d.complete(_GestureMarker()))
        self.assertEqual((a.calls, a.prepares, a.verifies, self.sink.calls), (0, 0, 0, 0))

    async def test_denial_or_truthy_shape_cannot_trigger_native_write(self):
        for shape in (None, True, {"accepted": True, "verified": True}):
            a = _Decline(shape)
            d = self.route(authority=a)
            self.assertIsNone(await d.complete(_GestureMarker()))
            self.assertEqual((a.calls, a.prepares, a.verifies, self.sink.calls), (1, 0, 0, 0))

    async def test_previous_phase_observation_is_not_gesture_authority(self):
        gate = CopyReceiptGate(self.session, source=self.source, sink=self.sink_epoch)
        gesture = _GestureMarker()
        scope = dict(source=self.source, sink=self.sink_epoch, gesture=gesture)
        offer = gate.begin(**scope, cutoff=asyncio.get_running_loop().time() + 1)
        self.assertIsNotNone(offer)
        self.assertTrue(gate.acknowledge(**scope, offer=offer))
        observation = await gate.wait(offer)
        self.assertIsNotNone(observation)  # local correlation, no clipboard authority
        a = _Decline(observation)
        d = self.route(authority=a)
        self.assertIsNone(await d.complete(observation))
        self.assertIsNone(await d.complete(_GestureMarker()))
        self.assertEqual((a.calls, a.prepares, a.verifies, self.sink.calls), (1, 0, 0, 0))

    async def test_wrong_platform_scope_never_reaches_prepare_or_sink(self):
        gesture = _GestureMarker()
        a = _Decline()
        # A wrong-sink object is intentionally NOT evidence of any native consent.
        a.response = _NativeConsent(self.session, self.source, self.sink_epoch,
                                    _UncalledSink(), a, gesture,
                                    asyncio.get_running_loop().time() + 1)
        with patch.object(self.server, "_current_model") as read_model:
            self.assertIsNone(await self.route(authority=a).complete(gesture))
        read_model.assert_not_called()
        self.assertEqual((a.calls, a.prepares, a.verifies, self.sink.calls), (1, 0, 0, 0))

    async def test_exact_native_source_retirement_denies_before_provider_call(self):
        a = _Decline()
        d = self.route(authority=a)
        self.assertFalse(d.retire_native_source(object()))
        self.assertTrue(d.retire_native_source(self.source))
        self.assertIsNone(await d.complete(_GestureMarker()))
        self.assertEqual((a.calls, a.prepares, a.verifies, self.sink.calls), (0, 0, 0, 0))

    async def test_provider_failure_is_not_turned_into_a_log_or_copy(self):
        a = _Decline()
        stdout, stderr = StringIO(), StringIO()
        with patch.object(a, "take_consent", side_effect=ValueError("synthetic sensitive detail")):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertIsNone(await self.route(authority=a).complete(_GestureMarker()))
        self.assertEqual(stdout.getvalue() + stderr.getvalue(), "")
        self.assertEqual((a.prepares, a.verifies, self.sink.calls), (0, 0, 0))

    async def test_abandon_clears_only_exact_offer_without_retiring_the_listener(self):
        gate = CopyReceiptGate(self.session, source=self.source, sink=self.sink_epoch)
        gesture = _GestureMarker()
        first = gate.begin(source=self.source, sink=self.sink_epoch, gesture=gesture,
                           cutoff=asyncio.get_running_loop().time() + 1)
        self.assertIsNotNone(first)
        self.assertFalse(gate.abandon(object()))
        self.assertTrue(gate.abandon(first))
        self.assertFalse(gate.abandon(first))
        self.assertIsNone(await gate.wait(first))
        second = gate.begin(source=self.source, sink=self.sink_epoch, gesture=_GestureMarker(),
                            cutoff=asyncio.get_running_loop().time() + 1)
        self.assertIsNotNone(second)
        self.assertTrue(gate.abandon(second))
        self.assertTrue(self.server._enabled)

    async def _deny_after_prepare_loss(self, scheduled):
        gesture = _GestureMarker()
        a = _Decline()
        # Synthetic shaped consent is used only to exercise a pre-write denial,
        # never to claim native authority or to complete a clipboard action.
        loop = asyncio.get_running_loop()
        a.response = _NativeConsent(self.session, self.source, self.sink_epoch, self.sink,
                                    a, gesture, loop.time() + 1)

        def lose():
            self.host.observation = None

        def prepare(_consent, _offer):
            if scheduled:
                loop.call_soon(lose)
            else:
                lose()
            return True

        with patch.object(a, "prepare_write", side_effect=prepare) as before_write:
            self.assertIsNone(await self.route(authority=a).complete(gesture))
            before_write.assert_called_once()
        self.assertEqual((self.sink.calls, a.verifies), (0, 0))

    async def test_native_prepare_revocation_denies_sink_scheduling(self):
        await self._deny_after_prepare_loss(False)

    async def test_native_scheduled_gap_revocation_denies_sink_dispatch(self):
        await self._deny_after_prepare_loss(True)
