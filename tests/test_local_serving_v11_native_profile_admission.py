"""Private native profile admission; test providers never touch a clipboard."""
import asyncio
import json
import os
from threading import Thread
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import _http, server as server_module
from dataforge_workbench.local_serving_v11.desktop_profile_clipboard import (
    DesktopClipboardCompletion, _ClipboardProfileAuthority, _ClipboardSink, _NativeCompletion,
    _NativeConsent,
)
from dataforge_workbench.local_serving_v11.desktop_profile_copy import _GestureMarker
from dataforge_workbench.local_serving_v11.entrypoint import ReviewSession
from dataforge_workbench.local_serving_v11.server import LocalServer
import test_local_serving_v11_profiles as fixture


class _ScopedFixture(_ClipboardProfileAuthority, _ClipboardSink):
    def __init__(self, case):
        self.case = case
        self.parked = None
        self.token = None
        self.canary = object()
        self.consumed = False
        self.dispatch_count = self.discard_count = 0
        self.pending_status = None
        self.on_discard = self.on_pending = None
        self.refuse = False

    def take_consent(self, gesture, session, source, sink, platform):
        return _NativeConsent(session, source, sink, platform, self, gesture,
                              asyncio.get_running_loop().time() + 2)

    def prepare_write(self, consent, offer):
        return True

    def stage_profile(self, consent, offer, text):
        self.parked = (consent, offer)
        self.canary = object()
        self.consumed = False
        row = json.loads(text)
        # Capture credential in isolated test memory only; never print it.
        self.token = row["api_key"]
        self.case.assertEqual(row["base_url"], self.case.session.base_url)
        self.case.assertFalse(self.case.server._authorized(_http.fingerprint(self.token)))
        return True

    async def request_write(self, offer, cutoff):
        self.dispatch_count += 1
        self.case.assertIs(self.parked[1], offer)
        self.case.assertEqual(self.parked[0].cutoff, cutoff)
        self.pending_status, _ = await self.case.request(self.token)
        if self.on_pending is not None:
            self.on_pending()
        return True if self.refuse else self.canary

    def verify_completion(self, consent, offer, wire_reply):
        raise AssertionError("generic acknowledgement is not credential admission")

    def take_profile_completion(self, consent, offer, wire_reply):
        if (not self.consumed and wire_reply is self.canary and self.parked[0] is consent
                and self.parked[1] is offer):
            self.consumed = True
            return _NativeCompletion(consent, offer)
        return None

    def discard_profile(self, consent, offer):
        pair = self.parked
        self.parked = None
        self.discard_count += 1
        self.case.assertIs(pair[0], consent)
        self.case.assertIs(pair[1], offer)
        if self.on_discard is not None:
            self.on_discard(consent)


@unittest.skipUnless(os.environ.get("DATAFORGE_V11_LOOPBACK_TESTS") == "1", "opt-in loopback only")
class NativeProfileAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner, self.host = fixture._fixture_owner()
        self.server = await LocalServer(self.owner).start()
        self.session = ReviewSession(self.owner, self.server)
        self.addAsyncCleanup(self.session.stop_http)
        self.backend = _ScopedFixture(self)
        self.source, self.sink_epoch = object(), object()
        self.route = DesktopClipboardCompletion(
            self.session, authority=self.backend, sink=self.backend,
            source=self.source, sink_epoch=self.sink_epoch,
        )

    port = staticmethod(fixture.ProfileLoopbackTests.port)
    request = fixture.ProfileLoopbackTests.request

    async def test_no_native_profile_provider_denies_before_mint(self):
        with patch.object(self.server, "_new_credential") as mint:
            default = DesktopClipboardCompletion(self.session)
            self.assertIsNone(await default._copy_connection_profile(_GestureMarker()))
        mint.assert_not_called()

    async def test_fixture_completion_activates_once_and_retirement_revokes_only_that_key(self):
        gesture = _GestureMarker()
        legacy = self.server.issue_key()
        ticket = await self.route._copy_connection_profile(gesture)
        self.assertIsNotNone(ticket)
        self.assertEqual(self.backend.pending_status, 401)
        self.assertEqual((await self.request(self.backend.token))[0], 200)
        self.assertIsNone(await self.route._copy_connection_profile(gesture))
        self.assertEqual((self.backend.dispatch_count, self.backend.discard_count), (1, 1))

        other_thread = Thread(target=self.route.retire_native_source, args=(self.source,), daemon=True)
        other_thread.start()
        other_thread.join(2)
        self.assertFalse(other_thread.is_alive())
        # The original loop has not yet processed cleanup, but auth is sealed.
        self.assertEqual(len(self.server._profile_grants), 1)
        self.assertFalse(self.server._authorized(_http.fingerprint(self.backend.token)))
        self.assertEqual((await self.request(self.backend.token))[0], 401)
        self.assertEqual((await self.request(legacy))[0], 200)
        self.assertEqual(len(self.server._profile_grants), 0)
        self.assertIs(self.server.revoke_connection_profile(ticket), False)
        await self.assert_cannot_reissue(self.backend.token)

    async def test_repeated_random_source_cannot_enable_pending_profile_through_legacy_issue(self):
        def attempt_legacy():
            with self.assertRaisesRegex(RuntimeError, "^credential collision$"):
                self.server.issue_key()

        self.backend.on_pending = attempt_legacy
        with patch.object(server_module.secrets, "token_hex", return_value="a" * 64):
            ticket = await self.route._copy_connection_profile(_GestureMarker())
        self.assertIsNotNone(ticket)
        self.assertEqual(self.backend.pending_status, 401)
        self.assertIsNone(self.server._native_pending)
        self.assertEqual((await self.request(self.backend.token))[0], 200)

    async def test_truthy_generic_reply_never_activates(self):
        self.backend.refuse = True
        self.assertIsNone(await self.route._copy_connection_profile(_GestureMarker()))
        self.assertEqual(self.backend.pending_status, 401)
        self.assertEqual((await self.request(self.backend.token))[0], 401)
        self.assertEqual(self.backend.discard_count, 1)
        self.assertEqual(len(self.server._profile_grants), 0)

    async def assert_cannot_reissue(self, old_token):
        with patch.object(server_module.secrets, "token_hex", return_value=old_token):
            with self.assertRaisesRegex(RuntimeError, "^credential collision$"):
                self.server.issue_key()
            with self.assertRaisesRegex(RuntimeError, "^connection profile unavailable$"):
                self.server.copy_connection_profile(
                    lambda _: self.fail("retired credential reached the sink"),
                )
        self.assertEqual((await self.request(old_token))[0], 401)

    async def test_refused_profile_cannot_become_a_legacy_key_after_discard(self):
        self.backend.refuse = True
        self.assertIsNone(await self.route._copy_connection_profile(_GestureMarker()))
        self.assertIsNone(self.server._native_pending)
        await self.assert_cannot_reissue(self.backend.token)

    async def test_explicit_revoke_allows_fresh_gesture_but_never_reuses_old_credential(self):
        first = await self.route._copy_connection_profile(_GestureMarker())
        self.assertIsNotNone(first)
        old_token = self.backend.token
        unrelated = self.server.issue_key()
        self.assertIsNone(await self.route._copy_connection_profile(_GestureMarker()))
        self.assertTrue(self.server.revoke_connection_profile(first))
        await self.assert_cannot_reissue(old_token)
        with patch.object(server_module.secrets, "token_hex", return_value=old_token):
            self.assertIsNone(await self.route._copy_connection_profile(_GestureMarker()))
        second = await self.route._copy_connection_profile(_GestureMarker())
        self.assertIsNotNone(second)
        self.assertIsNot(first, second)
        self.assertTrue(self.backend.token != old_token, "the profile did not rotate")
        self.assertEqual((await self.request(self.backend.token))[0], 200)
        self.assertEqual((await self.request(unrelated))[0], 200)
        self.assertEqual((await self.request(old_token))[0], 401)

    async def test_saturated_native_tombstones_never_evict_and_preserve_legacy_keys(self):
        self.backend.refuse = True
        with patch.object(server_module, "_NATIVE_PROFILE_BUDGET", 2):
            for character in ("b", "c"):
                with patch.object(server_module.secrets, "token_hex", return_value=character * 64):
                    self.assertIsNone(await self.route._copy_connection_profile(_GestureMarker()))
            with patch.object(self.server, "_new_credential") as mint:
                self.assertIsNone(await self.route._copy_connection_profile(_GestureMarker()))
            mint.assert_not_called()
            self.assertEqual(len(self.server._native_fingerprints), 2)
        self.assertEqual(self.backend.dispatch_count, 2)
        for character in ("b", "c"):
            await self.assert_cannot_reissue(character * 64)
        self.assertEqual((await self.request(self.server.issue_key()))[0], 200)

    async def test_retirement_after_receipt_before_admission_wins(self):
        self.backend.on_discard = lambda _: self.route.retire_native_source(self.source)
        self.assertIsNone(await self.route._copy_connection_profile(_GestureMarker()))
        self.assertTrue(self.backend.consumed)
        self.assertEqual((await self.request(self.backend.token))[0], 401)
        self.assertEqual(len(self.server._profile_grants), 0)

    async def test_exact_cutoff_after_receipt_before_admission_is_too_late(self):
        loop = asyncio.get_running_loop()
        clock = loop.time
        stamp = []
        self.backend.on_discard = lambda consent: stamp.append(consent.cutoff)
        with patch.object(loop, "time", side_effect=lambda: stamp[0] if stamp else clock()):
            self.assertIsNone(await self.route._copy_connection_profile(_GestureMarker()))
        self.assertTrue(self.backend.consumed)
        await self.assert_cannot_reissue(self.backend.token)
        self.assertEqual(len(self.server._profile_grants), 0)
