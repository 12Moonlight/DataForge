"""Review entrypoint only. Synthetic prepared host; no process, model or native ACK."""
import asyncio
from dataclasses import replace
from hashlib import sha256
import json
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from dataforge_workbench.local_serving_v11.entrypoint import (
    REVIEW_BASE, open_review, review_plan,
)
from dataforge_workbench.local_serving_v11.linux_host import LinuxHost, Receipt
from dataforge_workbench.local_serving_v11.owner import (
    Binding, Frame, Observation, Unavailable,
)
from dataforge_workbench.local_serving_v11.server import LocalServer


_CONFIG = sha256(b"fixture-only:config").hexdigest()
_RECEIPT = sha256(b"fixture-only:receipt").hexdigest()
_LOOPBACK = unittest.skipUnless(os.environ.get("DATAFORGE_V11_LOOPBACK_TESTS") == "1",
                                "opt-in IPv4 loopback only")


class _Prepared:
    """Scripted observations. No authority, runtime files or worker connection."""

    def __init__(self, binding, facts, loaded_at):
        self.observation = Observation(binding, facts, _RECEIPT, loaded_at, True,
                                       binding.process, binding.process, True, True)
        self.pending = []
        self.stops = self.cancels = 0

    def observe(self, binding):
        return self.observation

    def submit(self, attempt, messages):
        self.pending = [Frame(attempt, 1, "TEXT", "Chào!"), Frame(attempt, 2, "STOP"),
                        Frame(attempt, 3, "WORKER_DONE", idle=True)]
        return True

    def poll(self, attempt):
        return self.pending.pop(0) if self.pending else None

    def cancel(self, ticket):
        self.cancels += 1
        return False

    def stop(self, ticket):
        self.stops += 1
        return False


class EntryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.binding = Binding(object(), object(), object(), object(), 1)
        self.receipt = Receipt(pid=17, start_ticks=123, port=1234, listener_inode=3,
                               model_path="/synthetic/not-opened.gguf", model_alias="fixture",
                               receipt_sha256=_RECEIPT, loaded_at=1234567890, max_tokens=16)
        self.authority = Mock(spec_set=["observe", "admit", "worker_key", "idle", "stop", "poll_stop"])
        self.authority.worker_key.side_effect = AssertionError("only the verified host may ask")
        self.addCleanup(self.authority.worker_key.assert_not_called)
        self.args = dict(binding=self.binding, receipt=self.receipt, authority=self.authority,
                         config_sha256=_CONFIG)
        self.plan = review_plan(config_sha256=_CONFIG)
        self.host = _Prepared(self.binding, self.plan, self.receipt.loaded_at)
        self.prepare = AsyncMock(return_value=self.host)
        self.enterContext(patch.object(LinuxHost, "prepare", self.prepare))

    def test_only_pinned_profile_with_distinct_config(self):
        self.assertEqual(REVIEW_BASE, "0b1c671700224edc86bb77911c7f93d2fbd3e252")
        p = self.plan
        self.assertEqual((p.platform, p.arch, p.backend, p.quant, p.adapter),
                         ("linux", "x86_64", "cpu", "Q4_K_M", "none"))
        self.assertEqual((p.runtime_build, p.manifest_members, p.context, p.threads,
                          p.slots, p.gpu_layers, p.bind, p.offline),
                         ("b13171", 19, 512, 2, 1, 0, "127.0.0.1", True))
        for value in (None, True, "", "0"*64, _CONFIG.upper(), p.model_sha256,
                      p.template_sha256, p.archive_sha256, p.manifest_sha256, p.executable_sha256):
            with self.assertRaises(Unavailable):
                review_plan(config_sha256=value)

    async def test_no_implicit_enable_or_authority(self):
        for override in ({}, {"enable_http": 1}, {"enable_http": True, "authority": None},
                         {"enable_http": True, "config_sha256": None}):
            with self.assertRaises(Unavailable):
                await open_review(**(self.args | override))
        self.prepare.assert_not_awaited()

    async def test_drift_or_missing_observation_never_binds(self):
        accepted = self.host.observation
        with patch.object(LocalServer, "start", new_callable=AsyncMock) as start:
            for obs in (None, replace(accepted, binding=replace(self.binding)),
                        replace(accepted, loaded_at=1),
                        replace(accepted, facts=replace(self.plan, manifest_members=18)),
                        replace(accepted, facts=replace(self.plan, config_sha256="a"*64))):
                self.host.observation = obs
                with self.assertRaises(Unavailable):
                    await open_review(enable_http=True, **self.args)
            start.assert_not_awaited()

    async def test_prepare_failure_is_redacted_without_fallback(self):
        self.prepare.side_effect = RuntimeError("private fixture detail")
        with self.assertRaises(Unavailable) as error:
            await open_review(enable_http=True, **self.args)
        self.assertNotIn("private fixture detail", str(error.exception))
        self.prepare.assert_awaited_once_with(self.binding, self.plan, self.receipt,
                                              self.args["authority"])

    @_LOOPBACK
    async def test_drift_after_bind_closes_new_listener(self):
        original, opened = LocalServer.start, []

        async def change(server):
            await original(server)
            opened.append(int(server.base_url.split(":")[-1].split("/")[0]))
            self.host.observation = None
            return server

        with patch.object(LocalServer, "start", change):
            with self.assertRaises(Unavailable):
                await open_review(enable_http=True, **self.args)
        self.assertEqual(len(opened), 1)
        with self.assertRaises(ConnectionRefusedError):
            await asyncio.wait_for(asyncio.open_connection("127.0.0.1", opened[0]), 1)
        self.assertEqual(self.host.stops, 0)

    @_LOOPBACK
    async def test_opt_in_json_sse_and_http_disable_only(self):
        session = await open_review(enable_http=True, **self.args)
        try:
            port = int(session.base_url.split(":")[-1].split("/")[0])
            keys = session.issue_key(), session.issue_key()
            self.assertTrue(keys[0] != keys[1])
            self.assertEqual(session.model_id, "df-" + self.plan.model_sha256)

            async def wire(method, path, token, request=None):
                body, content = b"", ""
                if request is not None:
                    body = json.dumps(request).encode()
                    content = f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                head = (f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                        f"Authorization: Bearer {token}\r\n{content}\r\n")
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                try:
                    writer.write(head.encode("ascii") + body)
                    await writer.drain()
                    headers, payload = (await asyncio.wait_for(reader.read(), 2)).split(b"\r\n\r\n", 1)
                    self.assertTrue(reader.at_eof())
                finally:
                    writer.close()
                    await writer.wait_closed()
                self.assertTrue(headers.startswith(b"HTTP/1.1 200 "))
                self.assertIn(b"Connection: close", headers.split(b"\r\n"))
                return headers.split(b"\r\n"), payload

            ids = []
            for stream, token in zip((False, True), keys):
                headers, models = await wire("GET", "/v1/models", token)
                self.assertIn(f"Content-Length: {len(models)}".encode(), headers)
                model = session.model_id
                self.assertEqual(json.loads(models), {"object": "list", "data": [
                    {"id": model, "created": self.receipt.loaded_at, "object": "model", "owned_by": "local"},
                ]})
                discovered = json.loads(models)["data"][0]["id"]
                request = {"model": discovered, "stream": stream,
                           "messages": [{"role": "user", "content": "fixture"}]}
                headers, raw = await wire("POST", "/v1/chat/completions", token, request)
                if stream:
                    self.assertIn(b"Content-Type: text/event-stream", headers)
                    self.assertFalse(any(line.startswith(b"Content-Length:") for line in headers))
                    text, terminal, done, eof = raw.split(b"\n\n")
                    self.assertEqual((done, eof), (b"data: [DONE]", b""))
                    self.assertTrue(all(frame.startswith(b"data: ") for frame in (text, terminal)))
                    chunks = [json.loads(frame[6:]) for frame in (text, terminal)]
                    self.assertEqual([(chunk["model"], chunk["object"]) for chunk in chunks],
                                     [(discovered, "chat.completion.chunk")] * 2)
                    self.assertEqual((chunks[0]["id"], chunks[0]["created"]),
                                     (chunks[1]["id"], chunks[1]["created"]))
                    self.assertEqual([chunk["choices"] for chunk in chunks], [
                        [{"index": 0, "finish_reason": None, "logprobs": None,
                          "delta": {"role": "assistant", "content": "Chào!"}}],
                        [{"index": 0, "finish_reason": "stop", "logprobs": None, "delta": {}}],
                    ])
                    reply = chunks[0]
                else:
                    self.assertIn(b"Content-Type: application/json", headers)
                    self.assertIn(f"Content-Length: {len(raw)}".encode(), headers)
                    self.assertNotIn(b"[DONE]", raw)
                    reply = json.loads(raw)
                    self.assertEqual((reply["model"], reply["object"]), (discovered, "chat.completion"))
                    self.assertEqual(reply["choices"], [{"index": 0, "finish_reason": "stop", "logprobs": None,
                        "message": {"role": "assistant", "content": "Chào!"}}])
                self.assertRegex(reply["id"], r"^chatcmpl-[0-9a-f]{32}$")
                ids.append(reply["id"])
                self.assertTrue(session.revoke(token))
            self.assertNotEqual(*ids)  # same model, separate HTTP completions
        finally:
            self.assertIs(await session.stop_http(), True)
        self.assertIsNone(session.base_url)
        self.assertEqual((self.host.stops, self.host.cancels), (0, 0))
        with self.assertRaises(ConnectionRefusedError):
            await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 1)
