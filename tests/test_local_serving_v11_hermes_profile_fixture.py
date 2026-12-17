"""Real loopback wire and profile revocation; no Hermes or model runtime."""
import asyncio
from dataclasses import replace
import json
import os
import socket
import unittest

from dataforge_workbench.local_serving_v11.entrypoint import ReviewSession, review_plan
from dataforge_workbench.local_serving_v11.owner import Binding, Cancel, Frame, Idle, Owner
from dataforge_workbench.local_serving_v11.server import LocalServer
from test_local_serving_v11_entrypoint import _CONFIG, _Prepared
from test_local_serving_v11_tool_wire import declaration


class _ScriptedLoad(_Prepared):
    def __init__(self, binding, facts):
        super().__init__(binding, facts, 1234567890)
        self.attempts = []
        self.cancelled = None
        self.allow_idle = False

    def submit(self, attempt, messages):
        self.attempts.append(attempt)
        number = len(self.attempts)
        self.pending = [Frame(attempt, 1, "TEXT", "fixture text")]
        if number != 1:
            self.pending.extend([Frame(attempt, 2, "STOP" if number == 2 else "LENGTH"),
                                 Frame(attempt, 3, "WORKER_DONE", idle=True)])
        return True

    def cancel(self, ticket):
        if type(ticket) is Cancel and ticket.attempt is self.attempts[0] and self.cancelled is None:
            self.cancelled = ticket
            self.cancels += 1
            return True
        return False

    def poll_cancel(self, ticket):
        if self.allow_idle and ticket is self.cancelled:
            return Idle(ticket, True)
        return None


@unittest.skipUnless(os.environ.get("DATAFORGE_V11_LOOPBACK_TESTS") == "1", "opt-in loopback only")
class HermesProfileFixtureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        plan = review_plan(config_sha256=_CONFIG)
        binding = Binding(object(), object(), object(), object(), 1)
        self.host = _ScriptedLoad(binding, replace(plan))
        self.owner = Owner(binding, plan, self.host)
        self.session = ReviewSession(self.owner, await LocalServer(self.owner).start())
        self.addAsyncCleanup(self.cleanup)
        self.port = int(self.session.base_url.rsplit(":", 1)[1].split("/")[0])
        self.request_body = {"model": self.session.model_id,
                             "messages": [{"role": "user", "content": "fixture text only"}]}

    async def cleanup(self):
        self.host.allow_idle = True
        self.assertIs(await self.session.stop_http(), True)
        self.assertEqual(self.host.stops, 0)

    def enroll(self):
        text = []
        def accept(value):
            text.append(value)
            return True

        ticket = self.session.copy_connection_profile(accept)
        row = json.loads(text.pop())
        return ticket, row["api_key"], (row["base_url"], row["model"])

    async def open(self, key, body=None):
        data = b"" if body is None else json.dumps(body).encode("utf-8")
        route = "GET /v1/models" if body is None else "POST /v1/chat/completions"
        lines = [f"{route} HTTP/1.1", f"Host: 127.0.0.1:{self.port}", f"Authorization: Bearer {key}",
                 "User-Agent: Hermes-fixture/0", "Connection: close"]
        if body is not None:
            lines.extend(["Content-Type: application/json", f"Content-Length: {len(data)}"])
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", self.port, family=socket.AF_INET, flags=socket.AI_NUMERICHOST)
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + data)
        await writer.drain()
        return reader, writer

    async def wire(self, key, body=None):
        reader, writer = await self.open(key, body)
        try:
            packet = await asyncio.wait_for(reader.read(), 2)
            self.assertTrue(reader.at_eof())
            head, raw = packet.split(b"\r\n\r\n", 1)
            status, *fields = head.split(b"\r\n")
            self.assertIn(b"Connection: close", fields)
            return int(status.split()[1]), fields, raw
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_revoke_partial_stream_preserves_same_load_without_tool_or_hermes_claim(self):
        a_ticket, a_key, a_profile = self.enroll()
        _, b_key, b_profile = self.enroll()
        self.assertEqual(a_profile, b_profile)
        self.assertTrue(a_key != b_key)
        observation = self.host.observation
        status, _, models = await self.wire(a_key)
        self.assertEqual(status, 200)
        model, = json.loads(models)["data"]
        self.assertEqual(model["id"], a_profile[1])
        self.assertEqual(model["created"], observation.loaded_at)

        reader, writer = await self.open(a_key, dict(self.request_body, stream=True))
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            self.assertTrue(head.startswith(b"HTTP/1.1 200 "))
            self.assertIn(b"Content-Type: text/event-stream\r\n", head)
            first = await asyncio.wait_for(reader.readuntil(b"\n\n"), 2)
            self.assertTrue(first.startswith(b"data: "))
            delta = json.loads(first[6:])
            self.assertEqual(delta["model"], model["id"])
            self.assertEqual(delta["choices"], [{"index": 0, "finish_reason": None, "logprobs": None,
                                                  "delta": {"role": "assistant", "content": "fixture text"}}])
            self.assertTrue(self.session.revoke_connection_profile(a_ticket))
            self.assertIs(self.host.cancelled.attempt, self.host.attempts[0])
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")  # no terminal, [DONE] or tool
            self.assertTrue(reader.at_eof())
        finally:
            writer.close()
            await writer.wait_closed()

        offer = dict(self.request_body, tools=declaration())
        for key, body, expected_status, code in (
            (a_key, None, 401, "invalid_api_key"),
            (a_key, offer, 401, "invalid_api_key"),
            (b_key, offer, 400, "tool_calls_unavailable"),
            (b_key, self.request_body, 429, "busy"),
        ):
            status, _, raw = await self.wire(key, body)
            self.assertEqual(status, expected_status)
            self.assertEqual(json.loads(raw)["error"]["code"], code)
        self.assertEqual(len(self.host.attempts), 1)  # no new native slot or retry
        self.host.allow_idle = True

        status, _, after = await self.wire(b_key)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(after), json.loads(models))
        status, fields, buffered = await self.wire(b_key, self.request_body)
        self.assertEqual(status, 200)
        self.assertIn(b"Content-Type: application/json", fields)
        self.assertIn(f"Content-Length: {len(buffered)}".encode(), fields)
        reply = json.loads(buffered)
        self.assertEqual(reply["model"], model["id"])
        self.assertEqual(reply["choices"], [{"index": 0, "finish_reason": "stop", "logprobs": None,
                                              "message": {"role": "assistant", "content": "fixture text"}}])

        status, fields, streaming = await self.wire(b_key, dict(self.request_body, stream=True))
        self.assertEqual(status, 200)
        self.assertIn(b"Content-Type: text/event-stream", fields)
        one, last, done, end = streaming.split(b"\n\n")
        self.assertEqual((done, end), (b"data: [DONE]", b""))
        self.assertTrue(one.startswith(b"data: ") and last.startswith(b"data: "))
        chunk, terminal = json.loads(one[6:]), json.loads(last[6:])
        self.assertEqual(chunk["model"], terminal["model"])
        self.assertEqual(terminal["model"], model["id"])
        self.assertEqual(chunk["id"], terminal["id"])
        self.assertEqual(len({delta["id"], reply["id"], terminal["id"]}), 3)
        self.assertEqual(chunk["choices"], delta["choices"])
        self.assertEqual(terminal["choices"], [{"index": 0, "finish_reason": "length",
                                                "logprobs": None, "delta": {}}])
        self.assertIs(self.host.observation, observation)
        self.assertEqual((len(self.host.attempts), self.host.cancels), (3, 1))
        self.assertEqual((await self.wire(a_key, self.request_body))[0], 401)
