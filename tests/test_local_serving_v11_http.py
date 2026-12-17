"""Real IPv4 loopback, scripted owner only. Opt in with DATAFORGE_V11_LOOPBACK_TESTS=1."""
import asyncio
import json
import os
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11.owner import (
    Busy, Event, Owner, SubmissionUnconfirmed,
)
from dataforge_workbench.local_serving_v11.server import Deadlines, LocalServer


_MODEL = "df-" + "a" * 64
_CHAT = {"model": _MODEL, "messages": [{"role": "user", "content": "Xin chào!"}]}
_SDK = ("X-Stainless-Lang: python", "X-Stainless-Package-Version: 1.109.1",
        "X-Stainless-OS: synthetic", "X-Stainless-Arch: fixture", "X-Stainless-Runtime: CPython",
        "X-Stainless-Runtime-Version: 3.12", "X-Stainless-Async: false", "X-Stainless-Retry-Count: 0",
        "X-Stainless-Read-Timeout: 1.0")


class _Script:
    """All positive and negative owner events are synthetic. No runtime or IPC."""
    def __init__(self):
        self.queue = []
        self.started = asyncio.Event()
        self.awaiting_idle = asyncio.Event()
        self.ack = self.terminal = True
        self.busy = self.uncertain = False
        self.handles, self.messages, self.cancelled = [], [], []
        self.idle = set()
        self.quit_calls = 0

    def discover(self):
        return _MODEL, 1234567890

    def start(self, model, messages):
        if self.busy:
            raise Busy
        handle = object()
        self.handles.append(handle)
        self.messages.append(messages)
        self.started.set()
        if self.uncertain:
            self.cancel(handle)
            raise SubmissionUnconfirmed(handle)
        return handle

    def poll(self, handle):
        if not self.queue:
            return None
        kind, text = self.queue.pop(0)
        if kind in ("stop", "length") and self.terminal:
            self.idle.add(handle)
        if kind == "stale":
            return Event(object(), "delta", "stale-data")
        return Event(handle, kind, text)

    def cancel(self, handle):
        self.cancelled.append(handle)

    def tick(self):
        if self.ack:
            self.idle.update(self.cancelled)

    def drained(self, handle):
        if not self.ack and handle in self.cancelled:
            self.awaiting_idle.set()
        return handle in self.idle

    async def shutdown(self):
        self.quit_calls += 1
        return True


@unittest.skipUnless(os.environ.get("DATAFORGE_V11_LOOPBACK_TESTS") == "1", "opt-in loopback only")
class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = _Script()
        limits = Deadlines(read=1, first_token=0.4, idle=0.3, total=2, write=1, cleanup=0.2)
        self.server = await LocalServer(self.owner, deadlines=limits).start()
        self.port = int(self.server.base_url.split(":")[-1].split("/")[0])
        self.key, self.other = self.server.issue_key(), self.server.issue_key()
        self.clean = True

    async def asyncTearDown(self):
        self.assertIs(await self.server.stop(), self.clean)
        self.assertEqual(self.owner.quit_calls, 0)
        with self.assertRaises(ConnectionRefusedError):
            await asyncio.wait_for(asyncio.open_connection("127.0.0.1", self.port), 1)

    async def open(self, data=None, *, key=None, extra=(), host=None, route=None, framed=True):
        lines = [route or ("GET /v1/models HTTP/1.1" if data is None else
                           "POST /v1/chat/completions HTTP/1.1"),
                 "Host: " + (host or f"127.0.0.1:{self.port}"),
                 "Authorization: Bearer " + (key or self.key), "Connection: keep-alive", *extra]
        body = b""
        if data is not None:
            body = data if type(data) is bytes else json.dumps(data).encode()
            if framed:
                lines.extend(("Content-Type: application/json", f"Content-Length: {len(body)}"))
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        await writer.drain()
        return reader, writer

    async def request(self, data=None, *, status=200, **kwargs):
        reader, writer = await self.open(data, **kwargs)
        try:
            raw = await asyncio.wait_for(reader.read(), 3)
            head, body = raw.split(b"\r\n\r\n", 1)
            self.assertEqual(int(head.split(b" ")[1]), status)
            self.assertIn(b"Connection: close", head)
            self.assertIn(b"Cache-Control: no-store", head)
            return body
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_discovery_and_unavailable_default_owner(self):
        data = json.loads(await self.request(extra=_SDK))
        self.assertEqual(data["data"], [{"id": _MODEL, "created": 1234567890,
                                         "owned_by": "local", "object": "model"}])
        self.assertIsNone(Owner().discover())

    async def test_chat_json_and_metadata_not_dispatched(self):
        self.owner.queue = [("delta", "Xin "), ("delta", "chào!"), ("stop", "")]
        data = json.loads(await self.request(_CHAT, extra=_SDK))
        self.assertEqual(data["choices"][0]["message"], {"role": "assistant", "content": "Xin chào!"})
        self.assertEqual(data["choices"][0]["finish_reason"], "stop")
        self.assertEqual(self.owner.messages, [(("user", "Xin chào!"),)])
        self.assertFalse(self.owner.cancelled)

    async def test_sse_length_single_terminal_and_same_public_id(self):
        self.owner.queue = [("delta", "A\n"), ("delta", "B"), ("length", "")]
        raw = await self.request(dict(_CHAT, stream=True), extra=_SDK)
        frames = raw.strip().split(b"\n\n")
        self.assertEqual(frames[-1], b"data: [DONE]")
        chunks = [json.loads(frame.removeprefix(b"data: ")) for frame in frames[:-1]]
        self.assertEqual(len({chunk["id"] for chunk in chunks}), 1)
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "length")
        self.assertEqual(chunks[0]["choices"][0]["delta"]["role"], "assistant")

    async def test_auth_revocation_independent_clients(self):
        self.assertTrue(self.key != self.other)
        self.assertTrue(self.server.revoke(self.key))
        await self.request(status=401)
        await self.request(key="chatcmpl-public", status=401)
        await self.request(key=self.other)

    async def test_strict_routes_and_authority(self):
        await self.request(host=f"localhost:{self.port}", status=403)
        await self.request(route="GET /v1/models?other=1 HTTP/1.1", status=404)
        for name in ("Origin", "Forwarded", "OpenAI-Organization", "OpenAI-Project",
                     "X-Stainless-Unknown", "Proxy-Authorization", "Transfer-Encoding", "Expect"):
            await self.request(extra=_SDK + (name + ": x",), status=403)
        for name in ("Host", "AUTHORIZATION", "X-STAINLESS-OS"):
            await self.request(extra=_SDK + (name + ": x",), status=400)
        await self.request(extra=_SDK[1:], status=400)
        await self.request(extra=_SDK[:2] + ("X-Stainless-OS: " + "x" * 129,), status=400)
        self.assertFalse(self.owner.handles)

    async def test_input_limits_and_duplicate_json_keys(self):
        await self.request(b"", framed=False, status=411)
        await self.request(b"", framed=False, extra=("Content-Length: 262145",), status=413)
        await self.request(b"", framed=False, extra=("Content-Length: 0",), status=415)
        await self.request(b"", framed=False, extra=("Content-Length: 00",), status=400)
        await self.request(extra=("User-Agent: " + "x"*16384,), status=431)
        await self.request(extra=tuple(f"H-{i}: x" for i in range(30)), status=431)
        await self.request(b'{"model":"x","model":"y","messages":[]}', status=400)
        await self.request(dict(_CHAT, tools=[]), status=400)
        await self.request(dict(_CHAT, stream=1), status=400)
        await self.request(dict(_CHAT, model="different"), status=404)
        self.assertFalse(self.owner.handles)

    async def test_busy_desktop_not_cancelled_on_disable(self):
        self.owner.busy = True
        await self.request(_CHAT, status=429)
        self.assertTrue(await self.server.stop())
        self.assertFalse(self.owner.cancelled)
        with self.assertRaises(RuntimeError):
            await self.server.start()

    async def test_failure_before_first_text_or_buffered_json(self):
        for stream, events in ((True, [("error", "")]), (False, [("delta", "partial"), ("error", "")]),
                               (True, [("stale", "")]), (True, [("delta", "x" * 262145)])):
            self.owner.queue = events
            body = await self.request(dict(_CHAT, stream=stream), status=502)
            self.assertEqual(json.loads(body)["error"]["code"], "incomplete_response")
            self.assertNotIn(b"partial", body)
            self.assertNotIn(b"[DONE]", body)
            self.assertIs(self.owner.cancelled[-1], self.owner.handles[-1])

    async def test_partial_error_or_missing_idle_never_becomes_done(self):
        self.owner.terminal = False
        for terminal in ("error", "stop", "timeout"):
            self.owner.queue = [("delta", "A"), (terminal, "")]
            body = await self.request(dict(_CHAT, stream=True))
            self.assertIn(b'data: {"error":', body)
            self.assertNotIn(b"[DONE]", body)
            self.assertNotIn(b'"finish_reason":"stop"', body)
            self.assertIs(self.owner.cancelled[-1], self.owner.handles[-1])

    async def test_first_token_and_idle_deadlines(self):
        await self.request(_CHAT, status=504)
        self.owner.queue = [("delta", "A")]
        body = await self.request(dict(_CHAT, stream=True))
        self.assertIn(b'"code":"timeout"', body)
        self.assertNotIn(b"[DONE]", body)

    async def test_disconnect_before_and_after_text_waits_for_ack(self):
        self.owner.ack = False
        for partial in (False, True):
            self.owner.started.clear()
            if partial:
                self.owner.queue = [("delta", "A")]
            reader, writer = await self.open(dict(_CHAT, stream=True))
            await asyncio.wait_for(self.owner.started.wait(), 1)
            if partial:
                await asyncio.wait_for(reader.readuntil(b"\n\n"), 1)
            writer.close()
            await writer.wait_closed()
            async with asyncio.timeout(1):
                while self.owner.handles[-1] not in self.owner.cancelled:
                    await asyncio.sleep(0.01)
            await self.request(_CHAT, key=self.other, status=429)
            self.owner.idle.add(self.owner.handles[-1])
            self.owner.queue = [("delta", "retry"), ("stop", "")]
            await self.request(_CHAT, key=self.other)
        self.assertEqual(self.owner.cancelled, self.owner.handles[::2])

    async def test_revoke_only_exact_inflight_client(self):
        reader, writer = await self.open(_CHAT)
        await asyncio.wait_for(self.owner.started.wait(), 1)
        self.server.revoke(self.other)
        self.assertFalse(self.owner.cancelled)
        self.server.revoke(self.key)
        self.assertEqual(self.owner.cancelled, self.owner.handles)
        self.assertFalse(await asyncio.wait_for(reader.read(), 1))
        writer.close()
        await writer.wait_closed()

    async def test_uncertain_submission_not_silently_dropped(self):
        self.owner.uncertain = True
        self.owner.ack = False
        self.clean = False
        await self.request(_CHAT, status=503)
        await self.request(_CHAT, status=429)
        self.assertEqual(len(self.owner.handles), 1)
        self.assertFalse(await self.server.stop())

    async def test_disable_with_active_turn_waits_for_idle(self):
        _, writer = await self.open(_CHAT)
        await asyncio.wait_for(self.owner.started.wait(), 1)
        self.assertTrue(await self.server.stop())
        self.assertEqual(self.owner.cancelled, self.owner.handles)
        self.assertTrue(self.owner.drained(self.owner.handles[0]))
        writer.close()
        await writer.wait_closed()

    async def _pause_stop(self):
        self.owner.ack = False
        _, writer = await self.open(_CHAT)
        self.addAsyncCleanup(writer.wait_closed)
        self.addCleanup(writer.close)
        await asyncio.wait_for(self.owner.started.wait(), 1)
        first = asyncio.create_task(self.server.stop())
        await asyncio.wait_for(self.owner.awaiting_idle.wait(), 1)
        self.assertFalse(first.done())
        self.assertIsNone(self.server.base_url)
        self.assertEqual(self.owner.cancelled, [self.owner.handles[0]])
        with self.assertRaises(RuntimeError):
            self.server.issue_key()
        return first

    async def _abandon(self, waiter):
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertFalse(self.server._stop_task.done())

    async def _observe_unattended(self, expected):
        # No stop() waiter remains. Observe completion without joining the job.
        task = self.server._stop_task
        done = asyncio.Event()
        task.add_done_callback(lambda _: done.set())
        await asyncio.wait_for(done.wait(), 1)
        self.assertIsNone(task.exception())
        self.assertIs(self.server._stopped, expected)
        self.assertIs(await self.server.stop(), expected)
        self.assertIs(self.server._stop_task, task)

    async def test_stop_cancelled_first_waiter_concurrent_join_and_retry(self):
        first = await self._pause_stop()
        job = self.server._stop_task
        second = asyncio.create_task(self.server.stop())
        await asyncio.sleep(0)  # let the second waiter join before abandonment
        await self._abandon(first)
        self.assertFalse(second.done())
        self.owner.ack = True
        self.assertIs(await asyncio.wait_for(second, 1), True)
        self.assertIs(await self.server.stop(), True)
        self.assertIs(self.server._stop_task, job)
        self.assertIs(self.server._stopped, True)
        self.assertTrue(self.owner.drained(self.owner.handles[0]))
        self.assertEqual(self.owner.cancelled, [self.owner.handles[0]])
        # Same shared owner still accepts a Desktop turn, with no HTTP restart.
        self.owner.queue = [("delta", "ui"), ("stop", "")]
        ui = self.owner.start(_MODEL, (("user", "fixture"),))
        self.assertEqual(self.owner.poll(ui).text, "ui")
        self.assertEqual(self.owner.poll(ui).kind, "stop")
        self.assertTrue(self.owner.drained(ui))
        with self.assertRaises(RuntimeError):
            await self.server.start()

    async def test_stop_all_waiters_abandon_then_idle_is_observed(self):
        await self._abandon(await self._pause_stop())
        self.owner.ack = True
        await self._observe_unattended(True)
        self.assertTrue(self.owner.drained(self.owner.handles[0]))
        self.assertEqual(self.owner.cancelled, self.owner.handles)

    async def test_stop_abandoned_deadline_stays_unconfirmed(self):
        self.clean = False
        await self._abandon(await self._pause_stop())
        await self._observe_unattended(False)
        self.owner.ack = True
        self.assertIs(await self.server.stop(), False)
        self.assertEqual(self.owner.cancelled, self.owner.handles)

    async def test_stop_abandoned_host_failure_does_not_leak_exception(self):
        self.clean = False
        await self._abandon(await self._pause_stop())

        def unavailable():
            raise RuntimeError("synthetic host unavailable")

        self.owner.tick = unavailable
        await self._observe_unattended(False)

    async def test_stop_before_start_owned_even_while_lock_busy(self):
        other = LocalServer(self.owner)
        async with other._lock:
            waiter = asyncio.create_task(other.stop())
            await asyncio.sleep(0)
            job = other._stop_task
            self.assertIsNotNone(job)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
        self.assertIs(await asyncio.wait_for(other.stop(), 1), True)
        self.assertIs(other._stop_task, job)
        with self.assertRaises(RuntimeError):
            other.issue_key()
        with self.assertRaises(RuntimeError):
            await other.start()

    async def test_abandoned_stop_during_start_never_publishes_listener(self):
        # Pause *after* the real IPv4 listener starts but before LocalServer
        # can advertise it, issue credentials or release its lifecycle lock.
        opening = LocalServer(self.owner)
        opened, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        start_serving = asyncio.Server.start_serving

        async def pause(listener):
            await start_serving(listener)
            opened.set()
            await release.wait()

        with patch.object(asyncio.Server, "start_serving", pause):
            startup = asyncio.create_task(opening.start())
            try:
                await asyncio.wait_for(opened.wait(), 1)
                self.assertTrue(opening._server.is_serving())
                ip, port = opening._server.sockets[0].getsockname()
                self.assertEqual(ip, "127.0.0.1")
                waiter = asyncio.create_task(opening.stop())
                await asyncio.sleep(0)  # waiter enters stop before abandonment
                job = opening._stop_task
                job.add_done_callback(lambda _: finished.set())
                waiter.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiter
                self.assertFalse(job.done())
                self.assertFalse(opening._server.is_serving())
                self.assertIsNone(opening.base_url)
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, "listener disabled during start"):
                await asyncio.wait_for(startup, 1)

        await asyncio.wait_for(finished.wait(), 1)  # no second stop waiter yet
        self.assertIs(job.result(), True)
        self.assertIs(await opening.stop(), True)
        self.assertIs(opening._stop_task, job)
        self.assertIsNone(opening.base_url)
        with self.assertRaises(RuntimeError):
            opening.issue_key()
        with self.assertRaises(RuntimeError):
            await opening.start()
        with self.assertRaises(ConnectionRefusedError):
            await asyncio.wait_for(asyncio.open_connection(ip, port), 1)

    async def test_late_waiter_cannot_extend_original_stop_deadline(self):
        self.clean = False
        self.owner.ack = False
        _, writer = await self.open(_CHAT)
        self.addAsyncCleanup(writer.wait_closed)
        self.addCleanup(writer.close)
        await asyncio.wait_for(self.owner.started.wait(), 1)
        loop = asyncio.get_running_loop()
        start = now = loop.time()
        budget = self.server._limits.cleanup

        async def pump(ready):
            # Advance runnable callbacks only; a frozen clock must never hang.
            for _ in range(64):
                if ready():
                    return
                await asyncio.sleep(0)
            self.fail("expected event did not run at the controlled time")

        async def advance(fraction):
            nonlocal now
            now = start + fraction * budget
            reached = asyncio.Event()
            loop.call_at(now, reached.set)
            await pump(reached.is_set)

        with patch.object(loop, "time", lambda: now):
            first = asyncio.create_task(self.server.stop())
            await pump(self.owner.awaiting_idle.is_set)
            job = self.server._stop_task
            await advance(0.4)
            await advance(0.8)
            late = asyncio.create_task(self.server.stop())
            await asyncio.sleep(0)
            self.assertIs(self.server._stop_task, job)
            await advance(0.95)
            self.assertFalse(first.done() or late.done() or job.done())
            # Past 100% of the first budget, far short of 180% if restarted.
            await advance(1.05)
            await pump(lambda: first.done() and late.done())
            self.assertIs(first.result(), False)
            self.assertIs(late.result(), False)
            self.assertIs(job.result(), False)

        self.owner.ack = True  # a late idle proof cannot repair the bound
        self.assertIs(await self.server.stop(), False)
        self.assertIs(self.server._stop_task, job)
        self.assertEqual(self.owner.cancelled, [self.owner.handles[0]])
