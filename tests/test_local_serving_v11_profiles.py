"""Connection profiles: offline boundary and opt-in scripted IPv4 loopback."""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
import logging
import os
import unittest

from dataforge_workbench.local_serving_v11 import server as _http
from dataforge_workbench.local_serving_v11.entrypoint import ReviewSession, review_plan
from dataforge_workbench.local_serving_v11.owner import Binding, Owner
from dataforge_workbench.local_serving_v11.server import LocalServer
from test_local_serving_v11_entrypoint import _CONFIG, _Prepared
from test_local_serving_v11_http import _Script


_PLAN = review_plan(config_sha256=_CONFIG)
_MODEL = "df-" + _PLAN.model_sha256


class _Host(_Prepared):
    def __init__(self, binding):
        super().__init__(binding, replace(_PLAN), 1234567890)
        self.messages = []

    def submit(self, attempt, messages):
        self.messages.append(messages)
        return super().submit(attempt, messages)


def _fixture_owner():
    binding = Binding(object(), object(), object(), object(), 1)
    host = _Host(binding)
    return Owner(binding, _PLAN, host), host


class ProfileOfflineTests(unittest.IsolatedAsyncioTestCase):
    async def test_copy_before_listen_never_calls_sink(self):
        called = []
        server = LocalServer(_fixture_owner()[0])
        with self.assertRaisesRegex(RuntimeError, "^connection profile unavailable$"):
            server.copy_connection_profile(called.append)
        self.assertEqual(called, [])


@unittest.skipUnless(os.environ.get("DATAFORGE_V11_LOOPBACK_TESTS") == "1", "opt-in loopback only")
class ProfileLoopbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner, self.host = _fixture_owner()
        self.server = await LocalServer(self.owner).start()
        self.session = ReviewSession(self.owner, self.server)
        self.addAsyncCleanup(self.async_stop)

    @staticmethod
    def port(session):
        return int(session.base_url.rsplit(":", 1)[1].split("/")[0])

    async def async_stop(self):
        self.assertIs(await self.session.stop_http(), True)
        self.assertEqual(self.host.stops, 0)

    async def request(self, token, *, message=None, session=None):
        port = self.port(session or self.session)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            route = "GET /v1/models" if message is None else "POST /v1/chat/completions"
            header = (f"{route} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                      f"Authorization: Bearer {token}\r\n")
            body = b""
            if message is not None:
                body = json.dumps({"model": _MODEL, "messages": [
                    {"role": "user", "content": message}]}).encode()
                header += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            writer.write((header + "\r\n").encode("ascii") + body)
            await writer.drain()
            head, raw = (await asyncio.wait_for(reader.read(), 2)).split(b"\r\n\r\n", 1)
            return int(head.split(b" ")[1]), json.loads(raw)
        finally:
            writer.close()
            await writer.wait_closed()

    def capture(self, seen, *, server=None):
        server = server or self.server

        def write_text(text):
            row = json.loads(text)
            self.assertFalse(server._authorized(_http.fingerprint(row["api_key"])))
            seen.append(row)
            return True
        return write_text

    async def test_profile_round_trip_and_revoke_are_exact_and_do_not_log(self):
        stdout, stderr, log = StringIO(), StringIO(), StringIO()
        handler = logging.StreamHandler(log)
        logger = logging.getLogger()
        logger.addHandler(handler)
        seen, replies = [], []
        message = "fixture prompt not for logs"
        try:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                ticket = self.session.copy_connection_profile(self.capture(seen))
                other = self.session.issue_key()
                self.assertEqual(len(seen), 1)
                profile = seen[0]
                token = profile["api_key"]
                wrong = ("1" if token[0] == "0" else "0") + token[1:]
                replies.append(await self.request(token))
                replies.append(await self.request(token, message=message))
                replies.append(await self.request(wrong, message=message))
                self.assertIs(self.session.revoke_connection_profile(ticket), True)
                self.assertIs(self.session.revoke_connection_profile(ticket), False)
                replies.append(await self.request(token, message=message))
                replies.append(await self.request(other))
        finally:
            logger.removeHandler(handler)

        self.assertEqual(set(profile), {"base_url", "model", "api_key"})
        self.assertEqual((profile["base_url"], profile["model"]), (self.session.base_url, _MODEL))
        self.assertRegex(profile["base_url"], r"^http://127\.0\.0\.1:[0-9]{1,5}/v1$")
        self.assertEqual([status for status, _ in replies], [200, 200, 401, 401, 200])
        self.assertEqual(replies[0][1]["data"][0]["id"], _MODEL)
        self.assertEqual(self.host.messages, [(("user", message),)])
        exposed = stdout.getvalue() + stderr.getvalue() + log.getvalue() + repr(ticket) + repr(replies)
        for canary in (token, wrong, other, message):
            self.assertTrue(canary not in exposed, "sensitive fixture data exposed")

    async def test_failed_sink_leaves_key_unusable_and_errors_sanitized(self):
        seen = []

        def refused(text):
            self.capture(seen)(text)
            return False

        def raised(text):
            self.capture(seen)(text)
            raise ValueError(text)

        async def asynchronous(_text):
            self.fail("async sink executed")

        for sink in (refused, raised, asynchronous):
            with self.subTest(sink=sink.__name__):
                with self.assertRaisesRegex(RuntimeError, "^connection profile unavailable$") as caught:
                    self.session.copy_connection_profile(sink)
                self.assertIsNone(caught.exception.__context__)
        self.assertEqual(len(seen), 2)
        for profile in seen:
            self.assertEqual((await self.request(profile["api_key"]))[0], 401)
        self.assertEqual(len(self.server._keys), 0)

    async def test_copy_refuses_reentry_and_discards_changed_owner_snapshot(self):
        seen, reentered = [], []

        def changed(text):
            self.capture(seen)(text)
            with self.assertRaisesRegex(RuntimeError, "^connection profile unavailable$"):
                self.session.copy_connection_profile(reentered.append)
            with self.assertRaisesRegex(RuntimeError, "^credential issuance unavailable$"):
                self.session.issue_key()
            self.host.observation = replace(self.host.observation, loaded_at=1234567891)
            return True

        with self.assertRaisesRegex(RuntimeError, "^connection profile unavailable$"):
            self.session.copy_connection_profile(changed)
        self.assertEqual(reentered, [])
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(self.server._keys), 0)
        self.assertEqual((await self.request(seen[0]["api_key"]))[0], 401)

    async def test_closed_listener_does_not_send_profile_to_trusted_sink(self):
        listener = self.server._server
        listener.close()
        self.assertFalse(listener.is_serving())
        seen = []
        with self.assertRaisesRegex(RuntimeError, "^connection profile unavailable$"):
            self.session.copy_connection_profile(self.capture(seen))
        self.assertEqual(seen, [])
        self.assertEqual(self.server._profile_grants, {})
        self.assertEqual(self.server._keys, set())

    async def test_sink_ack_does_not_activate_profile_after_original_listener_closes(self):
        listener = self.server._server
        seen = []

        def close_then_ack(text):
            self.capture(seen)(text)  # Still inactive before the sink acknowledges.
            listener.close()
            self.assertFalse(listener.is_serving())
            return True

        with self.assertRaisesRegex(RuntimeError, "^connection profile unavailable$"):
            self.session.copy_connection_profile(close_then_ack)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.server._profile_grants, {})
        self.assertEqual(self.server._keys, set())

    async def test_owner_loss_never_revives_profile_or_retires_other_listener(self):
        seen = []
        stale = self.session.copy_connection_profile(self.capture(seen))
        old_key = seen[0]["api_key"]
        other_owner, _ = _fixture_owner()
        other_server = await LocalServer(other_owner).start()
        self.addAsyncCleanup(other_server.stop)
        another = ReviewSession(other_owner, other_server)
        current = another.copy_connection_profile(self.capture(seen, server=other_server))
        current_key = seen[1]["api_key"]
        self.assertEqual(seen[0]["model"], seen[1]["model"])
        self.assertIs(another.revoke_connection_profile(stale), False)
        self.assertIs(self.session.revoke_connection_profile(current), False)
        self.assertEqual((await self.request(old_key, session=another))[0], 401)
        self.assertEqual((await self.request(current_key, session=another))[0], 200)

        observation = self.host.observation
        self.host.observation = None
        self.assertEqual((await self.request(old_key))[0], 401)
        self.assertIs(self.session.revoke_connection_profile(stale), False)
        self.host.observation = observation
        self.assertEqual((await self.request(old_key))[0], 401)
        with self.assertRaisesRegex(RuntimeError, "^connection profile unavailable$"):
            self.session.copy_connection_profile(self.capture(seen))
        self.assertEqual(len(seen), 2)
        self.assertEqual((await self.request(current_key, session=another))[0], 200)
        self.assertIs(another.revoke_connection_profile(current), True)

    async def test_descriptive_adapter_cannot_issue_a_profile(self):
        server = await LocalServer(_Script()).start()
        self.addAsyncCleanup(server.stop)
        seen = []
        with self.assertRaisesRegex(RuntimeError, "^connection profile unavailable$"):
            server.copy_connection_profile(seen.append)
        self.assertEqual(seen, [])
