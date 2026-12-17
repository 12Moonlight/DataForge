"""Linux stock Local API SSE lifecycle checks; both streams and authority are fake."""

import asyncio
import json
import posixpath
import socket
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import _http, linux_host, owner, server
from test_local_serving_v11_linux_host import DONE, HEAD, MODEL, PINS, Runner, Sink, event


class _Authority(Runner):
    def __init__(self):
        super().__init__()
        self.stop_receipts = []

    def poll_stop(self, ticket):
        receipt = super().poll_stop(ticket)
        self.stop_receipts.append(receipt)
        return receipt


class _ClientSink(Sink):
    def __init__(self):
        super().__init__()
        self.first = asyncio.Event()

    def write(self, data):
        super().write(data)
        if data.startswith(b"data: ") and b"first visible" in data:
            self.first.set()

    @property
    def wire(self):
        return b"".join(self.writes)


class StockStreamLifecycle(unittest.IsolatedAsyncioTestCase):
    async def _exchange(self, *, cut):
        authority = _Authority()
        authority.idle_result = None
        upstream, client = asyncio.StreamReader(), asyncio.StreamReader()
        worker_sink, user_sink = Sink(), _ClientSink()

        def forbidden(*args, **kwargs):
            raise AssertionError("The fixture must not use a network endpoint or child process")

        def probe(*args, **kwargs):
            return PINS

        async def probe_only(operation, *args, **kwargs):
            self.assertIs(operation, probe)
            return operation(*args, **kwargs)

        connections = 0

        async def fake_connect(*args, **kwargs):
            nonlocal connections
            connections += 1
            self.assertEqual(connections, 1)
            return upstream, worker_sink

        for obj, method, target in (
            (socket, "socket", forbidden),
            (socket, "getaddrinfo", forbidden),
            (subprocess, "Popen", forbidden),
            (asyncio, "start_server", forbidden),
            (asyncio, "open_connection", fake_connect),
            (asyncio, "to_thread", probe_only),
            (linux_host, "_probe", probe),
            # Simulate only the private Linux preflight shape, even on other OSes.
            (linux_host, "sys", SimpleNamespace(platform="linux")),
            (linux_host, "os", SimpleNamespace(path=posixpath,
                                              uname=lambda: SimpleNamespace(machine="x86_64"))),
        ):
            self.enterContext(patch.object(obj, method, target))

        host = await linux_host.LinuxHost.prepare(authority.b, authority.p, authority.r, authority)
        runtime = owner.Owner(authority.b, authority.p, host)
        api = server.LocalServer(runtime)
        # A synthetic already-admitted front-end, without starting a listener.
        api._loop = asyncio.get_running_loop()
        api._enabled = True
        api._authority = "127.0.0.1:23456"
        key = "c" * 64
        api._keys.add(_http.fingerprint(key))
        body = json.dumps({"model": MODEL, "stream": True,
                           "messages": [{"role": "user", "content": "fixture"}]}).encode()
        request = (
            f"POST /v1/chat/completions HTTP/1.1\r\nHost: {api._authority}\r\n"
            f"Authorization: Bearer {key}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode()
        client.feed_data(request + body)
        prefix, tail = event("first visible"), event(reason="stop") + DONE
        upstream.feed_data(HEAD + b"Transfer-Encoding: chunked\r\n\r\n"
                           + f"{len(prefix + tail):x}\r\n".encode() + prefix)
        task = asyncio.create_task(api._handle(client, user_sink))
        try:
            # The tail is not fed until actual response serialization reaches this latch.
            await asyncio.wait_for(user_sink.first.wait(), 2)
            early = user_sink.wire
            self.assertFalse(task.done())
            self.assertTrue(early.startswith(b"HTTP/1.1 200 "))
            self.assertNotIn(b"[DONE]", early)
            self.assertEqual(len(authority.submits), 1)
            self.assertFalse(authority.acks)
            attempt = authority.submits[0][0]

            upstream.feed_data(tail)
            if not cut:
                upstream.feed_data(b"\r\n0\r\n\r\n")
            upstream.feed_eof()
            if cut:
                await asyncio.wait_for(task, 2)
                wire = user_sink.wire
                self.assertTrue(wire.startswith(early))
                self.assertIn(b'"code":"incomplete_response"', wire)
                self.assertNotIn(b'"finish_reason":"stop"', wire)
                self.assertNotIn(b"[DONE]", wire)
                self.assertIs(api._draining, attempt)
                self.assertFalse(runtime.drained(attempt))
                self.assertFalse(authority.acks)
                self.assertFalse(authority.stops)
                self.assertEqual(len(authority.submits), 1)
                self.assertFalse(await runtime.shutdown())
                stop, = authority.stops
                receipt, = authority.stop_receipts
                self.assertIs(receipt.stop, stop)
                self.assertIs(receipt.worker_exited, True)
                self.assertIs(receipt.worker_port_closed, True)
                self.assertFalse(runtime.drained(attempt))
            else:
                await asyncio.wait_for(authority.offered.wait(), 2)
                self.assertFalse(task.done())
                self.assertFalse(runtime.drained(attempt))
                self.assertNotIn(b"[DONE]", user_sink.wire)
                authority.idle_result = True
                await asyncio.wait_for(task, 2)
                wire = user_sink.wire
                self.assertTrue(wire.startswith(early))
                self.assertIn(b'"finish_reason":"stop"', wire)
                self.assertEqual(wire.count(b"data: [DONE]\n\n"), 1)
                self.assertTrue(runtime.drained(attempt))
                self.assertEqual(authority.acks[-1], (attempt, "chatcmpl-red"))
                self.assertEqual(len(authority.submits), 1)
                self.assertFalse(authority.stops)
        finally:
            for pending in (task, host._task):
                if pending is not None and not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

    async def test_text_reaches_client_before_tail_but_terminal_waits_for_idle(self):
        await self._exchange(cut=False)

    async def test_midstream_body_cut_cannot_be_reclassified_by_later_stop(self):
        await self._exchange(cut=True)


if __name__ == "__main__":
    unittest.main()
