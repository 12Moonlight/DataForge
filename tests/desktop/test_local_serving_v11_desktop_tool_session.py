"""A real local profile lifecycle, with controlled observation and no worker."""
import asyncio
from dataclasses import replace
from itertools import count
import os
import socket
import sys
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import desktop_serve_attachment as attach
from dataforge_workbench.local_serving_v11 import desktop_tool_session as tools
from dataforge_workbench.local_serving_v11._http import fingerprint
from dataforge_workbench.local_serving_v11._tool_provider import ToolLoad, ToolProfile
from dataforge_workbench.local_serving_v11.entrypoint import open_review, review_plan
from dataforge_workbench.local_serving_v11.linux_host import Receipt
from dataforge_workbench.local_serving_v11.owner import Binding, Observation, Unavailable


# Different test-only birth domain from the sibling attachment fixture.
_BIRTH = count(1 << 32)


class ObservedOnly:
    """Loaded-fact fixture, not a packaged issuer or active inference process."""

    def __init__(self, profile):
        self.profile = profile
        self.on_tool_observation = lambda: None
        self.observed_template = profile.tool_template_sha256

    def observe(self, binding):
        p = self.profile
        if binding is p.binding:
            return Observation(binding, replace(p.plan), p.receipt_sha256, p.loaded_at,
                               True, binding.process, binding.process, True, True)
        return None

    def observe_tool(self, binding):
        self.on_tool_observation()
        return ToolLoad(self.observe(binding), self.observed_template)

    def worker_key(self, _):
        raise AssertionError("no actual worker secret")

    def admit_tool(self, *_):
        raise AssertionError("scope binding must not dispatch")

    def admit(self, *_):
        raise AssertionError("scope binding must not dispatch text")

    def idle(self, *_):
        raise AssertionError("scope binding cannot claim idle")

    def stop(self, *_):
        raise AssertionError("HTTP closure is not Owner stop")

    def poll_stop(self, *_):
        return None


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64",
                     "private source-review listener uses Linux x64")
class ProfileToolScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.session, self.attachment, self.authority = await self.scope()
        self.ticket, self.digest = self.enroll(self.session)
        self.deadline = self.loop.time() + 8.0

    async def scope(self):
        binding = Binding(object(), object(), object(), object(), 1)
        digest = "1" * 64
        plan = review_plan(config_sha256=digest)
        profile = ToolProfile(binding, plan, 1, "2" * 64, "3" * 64, "fixture")
        authority = ObservedOnly(profile)
        # Only the two loopback listener identities are real in this fixture.
        worker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(worker.close)
        worker.bind(("127.0.0.1", 0))
        worker.listen()
        receipt = Receipt(os.getpid(), next(_BIRTH), worker.getsockname()[1],
                          os.fstat(worker.fileno()).st_ino, "/fixture.gguf",
                          profile.upstream_model, profile.receipt_sha256, profile.loaded_at, 1)
        with patch("dataforge_workbench.local_serving_v11.linux_host._probe",
                   return_value=(object(),)):
            session = await open_review(binding=binding, receipt=receipt, authority=authority,
                                        config_sha256=digest, enable_http=True)
        self.addAsyncCleanup(session.stop_http)
        authority.profile = replace(profile, plan=session.owner._plan)
        attachment = attach._attach_review_gateway(session, owner=session.owner,
                                                   binding=binding, enabled=True)
        self.assertIsNotNone(attachment)
        return session, attachment, authority

    def enroll(self, session):
        before = set(session._server._keys)
        ticket = session.copy_connection_profile(lambda unused: True)
        digest, = session._server._keys - before
        return ticket, digest

    def open(self, **changes):
        fields = dict(attachment=self.attachment, epoch=self.attachment.epoch,
                      ticket=self.ticket, profile=self.authority.profile, deadline=self.deadline)
        fields.update(changes)
        return tools._open_selected_profile_runtime(**fields)

    async def test_only_the_exact_approved_profile_credential_stays_current(self):
        other, other_digest = self.enroll(self.session)
        generic_digest = fingerprint(self.session.issue_key())
        runtime = self.open()
        self.assertTrue(runtime._credential_current(self.digest))
        for wrong in (other_digest, generic_digest, object(), b""):
            self.assertFalse(runtime._credential_current(wrong))
        self.assertTrue(self.session.revoke_connection_profile(self.ticket))
        self.assertFalse(runtime._credential_current(self.digest))
        with self.assertRaises(Unavailable):
            self.open()
        self.assertTrue(self.open(ticket=other)._credential_current(other_digest))

    async def test_same_model_other_gateway_epoch_and_owner_are_not_interchangeable(self):
        session, attachment, authority = await self.scope()
        ticket, digest = self.enroll(session)
        self.assertEqual(session.model_id, self.session.model_id)
        for wrong in (dict(ticket=ticket), dict(epoch=attachment.epoch),
                      dict(profile=authority.profile),
                      dict(attachment=attachment, epoch=attachment.epoch, ticket=ticket)):
            with self.assertRaises(Unavailable):
                self.open(**wrong)
        self.assertFalse(self.open()._credential_current(digest))
        exact = self.open(attachment=attachment, epoch=attachment.epoch,
                          ticket=ticket, profile=authority.profile)
        self.assertTrue(exact._credential_current(digest))

    async def test_native_effective_template_is_required_not_profile_declaration(self):
        class NonPlainText(str):
            pass

        expected = self.authority.profile.tool_template_sha256
        for template in ("4" * 64, NonPlainText(expected)):
            with self.subTest(field_type=type(template)):
                self.authority.observed_template = template
                with self.assertRaises(Unavailable):
                    self.open()
        self.authority.observed_template = expected
        with patch.object(self.authority, "admit_tool", None):
            with self.assertRaises(Unavailable):
                self.open()
        self.assertTrue(self.open()._credential_current(self.digest))

    async def test_revocation_inside_trusted_observer_invalidates_exact_open(self):
        other, digest = self.enroll(self.session)
        self.authority.on_tool_observation = lambda: self.session.revoke_connection_profile(self.ticket)
        with self.assertRaises(Unavailable):
            self.open()
        self.authority.on_tool_observation = lambda: None
        self.assertTrue(self.open(ticket=other)._credential_current(digest))

    async def test_exact_listener_stop_and_original_cutoff_retire_credential(self):
        runtime = self.open()
        with patch.object(self.loop, "time", return_value=self.deadline):
            self.assertFalse(runtime._credential_current(self.digest))
            with self.assertRaises(Unavailable):
                self.open()
        self.assertIsNotNone(await self.attachment.stop_http(self.attachment.epoch))
        self.assertFalse(runtime._credential_current(self.digest))
        self.assertIsNotNone(self.session.owner.discover())

    async def test_live_shell_profile_is_not_transferable_to_foreign_running_loop(self):
        runtime = self.open()

        async def check():
            with self.assertRaises(Unavailable):
                self.open()
            return runtime._credential_current(self.digest)

        self.assertFalse(await asyncio.to_thread(lambda: asyncio.run(check())))
        self.assertTrue(runtime._credential_current(self.digest))
