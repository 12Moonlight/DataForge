"""Public Copy and private recipient transfer: test providers, no OS output."""
import asyncio
from dataclasses import replace
import json
import os
from threading import Thread
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import server as _http
from dataforge_workbench.local_serving_v11.desktop_lifecycle import (
    DesktopPrivateProfileTransfer, _EnrolledRecipient, _RecipientAuthority,
    _RecipientIncarnation, _TransferGesture, _Transferred, copy_public_profile,
)
from dataforge_workbench.local_serving_v11.entrypoint import ReviewSession
from dataforge_workbench.local_serving_v11.server import LocalServer
import test_local_serving_v11_profiles as fixture


class _FixtureRecipient(_RecipientAuthority):
    def __init__(self, case):
        self.case = case
        self.incarnation = case.incarnation
        self.deadline = None
        self.expected = self.staged = self.token = None
        self.ack = object()
        self.stages = self.discards = self.receipts = 0
        self.on_discard = None
        self.wrong_reply = False

    def take_enrollment(self, gesture):
        self.expected = _EnrolledRecipient(
            self.case.session, self, gesture, self.incarnation,
            self.deadline if self.deadline is not None else asyncio.get_running_loop().time() + 2,
        )
        return self.expected

    def observe(self, recipient):
        return self.expected if self.incarnation is self.case.incarnation else None

    def stage(self, recipient, offer, public_and_private_text):
        self.stages += 1
        self.staged = recipient, offer
        row = json.loads(public_and_private_text)
        self.token = row["api_key"]
        self.case.assertFalse(self.case.server._authorized(_http.fingerprint(self.token)))
        return True

    def take_receipt(self, recipient, offer, wire_reply):
        self.receipts += 1
        if wire_reply is not self.ack or self.staged[0] is not recipient or self.staged[1] is not offer:
            return None
        if self.wrong_reply:
            recipient = replace(recipient, incarnation=replace(recipient.incarnation))
        return _Transferred(recipient, offer)

    def discard(self, recipient, offer):
        self.discards += 1
        self.case.assertIs(self.staged[0], recipient)
        self.case.assertIs(self.staged[1], offer)
        self.staged = None
        if self.on_discard is not None:
            self.on_discard()


@unittest.skipUnless(os.environ.get("DATAFORGE_V11_LOOPBACK_TESTS") == "1", "opt-in loopback only")
class PrivateProfileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner, self.host = fixture._fixture_owner()
        self.server = await LocalServer(self.owner).start()
        self.session = ReviewSession(self.owner, self.server)
        self.addAsyncCleanup(self.session.stop_http)
        self.incarnation = _RecipientIncarnation(object(), object())
        self.peer = _FixtureRecipient(self)
        self.route = DesktopPrivateProfileTransfer(
            self.session, incarnation=self.incarnation, authority=self.peer,
        )

    port = staticmethod(fixture.ProfileLoopbackTests.port)
    request = fixture.ProfileLoopbackTests.request

    async def test_public_profile_only_has_url_and_model_and_never_mints(self):
        copies = []
        with patch.object(self.server, "_new_credential") as mint:
            self.assertTrue(copy_public_profile(
                self.session, lambda text: (copies.append(json.loads(text)), True)[1],
            ))
        mint.assert_not_called()
        self.assertEqual(copies, [{"base_url": self.session.base_url, "model": fixture._MODEL}])
        self.assertEqual(len(self.server._keys), 0)

    async def test_public_profile_loses_success_if_original_listener_closes(self):
        def accept(text):
            self.assertEqual(set(json.loads(text)), {"base_url", "model"})
            self.server._server.close()
            return True

        self.assertFalse(copy_public_profile(self.session, accept))

    async def test_no_verified_provider_or_wrong_channel_does_not_mint(self):
        unmounted = DesktopPrivateProfileTransfer(self.session, incarnation=self.incarnation)
        self.peer.incarnation = replace(self.incarnation)
        with patch.object(self.server, "_new_credential") as mint:
            self.assertIsNone(unmounted.offer(_TransferGesture()))
            self.assertIsNone(self.route.offer(_TransferGesture()))
        mint.assert_not_called()
        self.assertEqual(self.peer.stages, 0)

    async def test_exact_os_peer_fixture_receipt_activates_once_until_exact_retirement(self):
        gesture = _TransferGesture()
        offer = self.route.offer(gesture)
        self.assertIsNotNone(offer)
        self.assertEqual((await self.request(self.peer.token))[0], 401)
        self.assertIsNone(self.route.redeem(object(), self.peer.ack))
        self.assertEqual(self.peer.receipts, 0)
        ticket = self.route.redeem(offer, self.peer.ack)
        self.assertIsNotNone(ticket)
        self.assertEqual((await self.request(self.peer.token))[0], 200)
        self.assertIsNone(self.route.redeem(offer, self.peer.ack))
        self.assertIsNone(self.route.offer(gesture))
        self.assertFalse(self.route.retire(replace(self.incarnation)))
        self.assertEqual((await self.request(self.peer.token))[0], 200)
        unrelated = self.server.issue_key()
        thread = Thread(target=self.route.retire, args=(self.incarnation,), daemon=True)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertFalse(self.server._authorized(_http.fingerprint(self.peer.token)))
        self.assertEqual((await self.request(self.peer.token))[0], 401)
        self.assertEqual((await self.request(unrelated))[0], 200)

    async def test_shaped_receipt_of_wrong_channel_never_activates(self):
        self.peer.wrong_reply = True
        offer = self.route.offer(_TransferGesture())
        self.assertIsNotNone(offer)
        self.assertIsNone(self.route.redeem(offer, self.peer.ack))
        self.assertEqual((await self.request(self.peer.token))[0], 401)
        self.assertIsNone(self.server._native_pending)
        self.assertEqual(self.peer.discards, 1)

    def replace_peer_during_owner_discovery(self, at):
        real = self.server._current_model
        count = 0

        def observe():
            nonlocal count
            count += 1
            value = real()
            if count == at:
                # Even unchanged process/channel markers do not identify a
                # replacement enrollment instance. No asynchronous callback.
                self.peer.incarnation = replace(self.incarnation)
            return value
        return observe

    async def test_peer_replacement_during_final_owner_observation_denies_staging(self):
        with patch.object(self.server, "_current_model", side_effect=self.replace_peer_during_owner_discovery(2)):
            self.assertIsNone(self.route.offer(_TransferGesture()))
        self.assertEqual(self.peer.stages, 0)
        self.assertIsNone(self.server._native_pending)
        self.assertEqual(len(self.server._keys), 0)

    async def test_peer_replacement_during_final_owner_observation_denies_redemption(self):
        offer = self.route.offer(_TransferGesture())
        self.assertIsNotNone(offer)
        with patch.object(self.server, "_current_model", side_effect=self.replace_peer_during_owner_discovery(1)):
            self.assertIsNone(self.route.redeem(offer, self.peer.ack))
        self.assertEqual(self.peer.receipts, 1)
        self.assertEqual((await self.request(self.peer.token))[0], 401)
        self.assertIsNone(self.server._native_pending)

    async def test_expired_original_deadline_discards_and_keeps_key_inactive(self):
        loop = asyncio.get_running_loop()
        offer = self.route.offer(_TransferGesture())
        self.assertIsNotNone(offer)
        with patch.object(loop, "time", return_value=self.peer.expected.cutoff):
            self.assertIsNone(self.route.redeem(offer, self.peer.ack))
        self.assertEqual(self.peer.receipts, 0)
        self.assertEqual((await self.request(self.peer.token))[0], 401)
        self.assertIsNone(self.server._native_pending)

    async def test_oversized_lifetime_refused_and_post_receipt_loss_prevents_admission(self):
        self.peer.deadline = asyncio.get_running_loop().time() + 6
        with patch.object(self.server, "_new_credential") as mint:
            self.assertIsNone(self.route.offer(_TransferGesture()))
        mint.assert_not_called()
        self.peer.deadline = None
        self.peer.on_discard = lambda: self.route.retire(self.incarnation)
        offer = self.route.offer(_TransferGesture())
        self.assertIsNotNone(offer)
        self.assertIsNone(self.route.redeem(offer, self.peer.ack))
        self.assertEqual(self.peer.receipts, 1)
        self.assertEqual((await self.request(self.peer.token))[0], 401)
        self.assertIsNone(self.server._native_pending)
