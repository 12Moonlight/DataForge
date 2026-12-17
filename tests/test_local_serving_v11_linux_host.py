"""In-memory worker HTTP, synthetic receipts, no model, TCP or process reads."""
import asyncio
from contextlib import aclosing
from dataclasses import replace
import json
import os
import socket
import sys
import unittest
from unittest.mock import AsyncMock, patch

from dataforge_workbench.local_serving_v11 import server as _http, owner as host
from dataforge_workbench.local_serving_v11.server import LocalServer
from dataforge_workbench.local_serving_v11.owner import (
    Attempt, Binding, Observation, Owner, Plan, Stopped, Unavailable, _NATIVE_R2,
)


MESSAGES = (("user", "Chào!"),)
MODEL = "df-" + "a" * 64
PINS = ((1, 2, 3, 4, 5), (1, 3, 4, 5, 6))


def event(text="", reason=None, ident="chatcmpl-red", **extra):
    obj = {"object": "chat.completion.chunk", "model": "review-model",
           "id": ident, "choices": [{"index": 0, "delta": {"content": text},
                                     "finish_reason": reason}]}
    return b"data: " + json.dumps({**obj, **extra}, ensure_ascii=False).encode() + b"\n\n"


DONE = b"data: [DONE]\n\n"
TEXT = event("Xin ") + event("chào")
SSE = TEXT + event(reason="stop") + DONE
HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"


def response(data, *, chunked=False):
    if not chunked:
        return HEAD + f"Content-Length: {len(data)}\r\n\r\n".encode() + data
    # Deliberately split multi-byte UTF-8 and SSE delimiters.
    body = b"".join(b"1\r\n" + bytes([byte]) + b"\r\n" for byte in data)
    return HEAD + b"Transfer-Encoding: chunked\r\n\r\n" + body + b"0\r\n\r\n"


class Sink:
    def __init__(self):
        self.writes = []
        self.transport = self
        self.closed = False
        self.peer = ("127.0.0.1", 8123)

    def get_extra_info(self, key):
        return self.peer if key == "peername" else ("127.0.0.1", 23456)

    def write(self, data):
        self.writes.append(data)

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    abort = close

    async def wait_closed(self):
        pass


class Runner:
    def __init__(self):
        self.b = Binding(object(), object(), object(), object(), 9)
        self.p = Plan("a"*64, 123, "b"*64, 45, "c"*40, "d"*40, "Q4",
                      "b13171", "88405c1afe4557e6e90e078650d94d61a3a568aa",
                      "9"*64, 19, "e"*64, "f"*64, "1"*64,
                      "linux", "x86_64", "none", "cpu", 512, 2, 1, 0, "127.0.0.1", True)
        self.r = host.Receipt(101, 123456, 8123, 88, "/synthetic.gguf", "review-model",
                              "2"*64, 1234567890, 16)
        self.obs = Observation(self.b, replace(self.p), self.r.receipt_sha256, self.r.loaded_at,
                               True, self.b.process, self.b.process, True, True)
        self.admitted = self.idle_result = True
        self.key = 'Z' * 24  # inert test string
        self.key_calls = []
        self.submits, self.acks, self.stops = [], [], []
        self.offered = asyncio.Event()

    def observe(self, binding):
        return self.obs if binding is self.b else None

    def worker_key(self, binding):
        self.key_calls.append(binding)
        return self.key

    def admit(self, attempt, messages):
        self.submits.append((attempt, messages))
        return self.admitted

    def idle(self, attempt, ident):
        self.acks.append((attempt, ident))
        self.offered.set()
        return self.idle_result

    def stop(self, ticket):
        self.stops.append(ticket)
        return True

    def poll_stop(self, ticket):
        return Stopped(ticket, True, True)


@unittest.skipUnless(sys.platform == "linux", "Linux-only host review")
class LinuxHostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.x = Runner()
        self.probe = self.enterContext(patch.object(host, "_probe", return_value=PINS))
        self.connect = self.enterContext(patch.object(asyncio, "open_connection", new_callable=AsyncMock))
        self.enterContext(patch.object(host.os, "uname", return_value=type("Linux", (), {"machine": "x86_64"})))
        self.wire(response(SSE))

    def wire(self, byts):
        self.reader = asyncio.StreamReader()
        self.reader.feed_data(byts)
        self.reader.feed_eof()
        self.sink = Sink()
        self.connect.return_value = (self.reader, self.sink)

    async def prepare(self):
        x = self.x
        self.h = await host.LinuxHost.prepare(x.b, x.p, x.r, x)
        self.o = Owner(x.b, x.p, self.h)

    async def start(self):
        await self.prepare()
        self.turn = self.o.start(MODEL, MESSAGES)

    async def run_turn(self):
        await self.start()
        await asyncio.wait_for(asyncio.shield(self.h._task), 2)

    def terminal(self, expected="stop"):
        self.assertEqual([self.o.poll(self.turn).text for _ in range(2)], ["Xin ", "chào"])
        self.assertIsNone(self.o.poll(self.turn))  # reason alone
        self.assertFalse(self.o.drained(self.turn))
        self.assertEqual(self.o.poll(self.turn).kind, expected)
        self.assertTrue(self.o.drained(self.turn))

    def held(self):
        self.assertFalse(self.o.drained(self.turn))
        self.assertIsNone(self.o.discover())
        with self.assertRaises(Unavailable):
            self.o.start(MODEL, MESSAGES)

    async def test_preflight_no_connect(self):
        await self.prepare()
        self.assertEqual(self.o.discover(), (MODEL, self.x.r.loaded_at))
        self.connect.assert_not_called()
        self.probe.assert_called_once_with(self.x.r, self.x.p)

    async def test_bad_receipt_never_probes(self):
        original = self.x.r
        for drift in (dict(pid=True), dict(start_ticks=0), dict(listener_inode=-1),
                      dict(port=65536), dict(model_alias="x\n"), dict(model_path="relative"),
                      dict(max_tokens=512), dict(max_tokens=True), dict(receipt_sha256="0"*64)):
            self.x.r = replace(original, **drift)
            with self.assertRaises(Unavailable):
                await self.prepare()
        self.probe.assert_not_called()
        self.connect.assert_not_called()

    async def test_identity_and_load_drift(self):
        original = self.x.obs
        for drift in (dict(binding=replace(self.x.b)), dict(receipt_sha256="3"*64),
                      dict(loaded_at=123), dict(mapped_source_verified=1),
                      dict(worker_process=object()), dict(listener_process=object()),
                      dict(facts=replace(self.x.p, config_sha256="4"*64))):
            self.x.obs = replace(original, **drift)
            with self.assertRaises(Unavailable):
                await self.prepare()
        self.connect.assert_not_called()

    async def test_unreadable_worker_is_not_an_alias_fallback(self):
        self.probe.side_effect = PermissionError("private")
        with self.assertRaises(Unavailable) as caught:
            await self.prepare()
        self.assertNotIn("private", str(caught.exception))
        self.connect.assert_not_called()

    async def test_normal_length_over_split_chunked_unicode(self):
        self.wire(response(TEXT + event(reason="length") + DONE, chunked=True))
        await self.run_turn()
        self.terminal("length")
        self.assertEqual(self.x.acks, [(self.turn, "chatcmpl-red")])
        self.assertEqual(self.x.submits, [(self.turn, MESSAGES)])
        self.assertEqual(len(self.sink.writes), 1)
        head, body = self.sink.writes[0].split(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:8123"))
        self.assertTrue(head.count(b"Authorization: Bearer " + self.x.key.encode()) == 1)
        self.assertTrue(self.x.key.encode() not in body)
        self.assertEqual(self.x.key_calls, [self.x.b])
        self.assertEqual(json.loads(body), {"model": "review-model", "stream": True,
                                          "messages": [{"role": "user", "content": "Chào!"}],
                                          "max_tokens": 16})
        self.assertEqual(self.probe.call_args_list[2].args, (self.x.r, self.x.p, PINS, 23456))
        self.assertTrue(self.sink.closed)
        self.assertFalse(self.x.stops)

    async def test_normal_stop_after_exact_idle_and_fresh_handle(self):
        await self.run_turn()
        self.terminal()
        first = self.turn
        self.wire(response(SSE))
        self.turn = self.o.start(MODEL, MESSAGES)
        await self.h._task
        self.terminal()
        self.assertIsNot(self.turn, first)
        self.assertEqual([t for t, _ in self.x.acks], [first, self.turn])

    def use_r2_plan(self):
        build, commit, archive, count, manifest, executable = _NATIVE_R2
        x = self.x
        x.p = replace(x.p, runtime_build=build, runtime_commit=commit, archive_sha256=archive,
                      manifest_members=count, manifest_sha256=manifest, executable_sha256=executable)
        x.obs = replace(x.obs, facts=replace(x.p))

    def receipt_pair(self, kind=None):
        pair = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET if kind is None else kind)
        for sock in pair:
            self.addCleanup(sock.close)
            sock.setblocking(False)
        return pair

    async def prepare_r2(self):
        self.use_r2_plan()
        x = self.x
        channel, self.peer = self.receipt_pair()
        self.h = await host.LinuxHost.prepare(x.b, x.p, x.r, x, native_channel=channel)
        self.o = Owner(x.b, x.p, self.h)
        self.ident = "chatcmpl-" + "a" * 32
        self.peer.send(f"DF15/1 ACTIVE 0 11 {self.ident}".encode())

    async def test_r2_rejects_wrong_transport_before_probe(self):
        self.use_r2_plan()
        x = self.x
        with patch.object(x, "observe", wraps=x.observe) as observe:
            for kind, blocking in ((socket.SOCK_STREAM, False), (socket.SOCK_SEQPACKET, True)):
                with self.subTest(kind=kind):
                    channel, peer = self.receipt_pair(kind)
                    channel.setblocking(blocking)
                    peer.send(b"x")
                    with self.assertRaises(Unavailable):
                        await host.LinuxHost.prepare(x.b, x.p, x.r, x, native_channel=channel)
                    self.assertEqual(channel.recv(1, socket.MSG_DONTWAIT), b"x")
                    self.probe.assert_not_called()
                    observe.assert_not_called()
                    self.connect.assert_not_called()

    async def assert_r2_replacement_refused(self, *, during_probe):
        self.use_r2_plan()
        x = self.x
        channel, _ = self.receipt_pair()
        replacement, peer = self.receipt_pair()
        peer.send(b"x")

        def swap(result):
            # Same Python socket and descriptor number; different anonymous pair.
            os.dup2(replacement.fileno(), channel.fileno(), inheritable=False)
            return result

        original = x.observe
        with patch.object(x, "observe", wraps=original) as observe:
            if during_probe:
                self.probe.side_effect = lambda *_: swap(PINS)
            else:
                observe.side_effect = lambda b: swap(original(b))
            with self.assertRaises(Unavailable):
                await host.LinuxHost.prepare(x.b, x.p, x.r, x, native_channel=channel)
            self.assertEqual(channel.recv(1), b"x")
            self.probe.assert_called_once_with(x.r, x.p)
            self.assertEqual(observe.call_count, 0 if during_probe else 1)
            self.connect.assert_not_called()
            self.assertFalse(x.key_calls or x.submits)

    async def test_r2_rejects_replaced_endpoint_during_probe(self):
        await self.assert_r2_replacement_refused(during_probe=True)

    async def test_r2_rejects_replaced_endpoint_during_observation(self):
        await self.assert_r2_replacement_refused(during_probe=False)

    async def assert_r2_spent(self):
        self.assertTrue(self.o.drained(self.turn))
        probes = self.probe.call_count
        with patch.object(self.x, "observe", wraps=self.x.observe) as observe:
            for owner in (self.o, Owner(self.x.b, self.x.p, self.h)):
                with self.assertRaises(Unavailable) as error:
                    owner.start(MODEL, MESSAGES)
                self.assertIs(type(error.exception), Unavailable)  # not SubmissionUnconfirmed
            with self.assertRaises(_http.Reject) as rejected:
                await LocalServer(self.o)._route(_http.Request(b"", MODEL, MESSAGES), None, None)
            self.assertEqual((rejected.exception.status, rejected.exception.code),
                             (503, "model_not_ready"))
            self.assertFalse(self.h.submit(Attempt(self.x.b), MESSAGES))
            observe.assert_not_called()
        self.assertEqual(self.probe.call_count, probes)
        self.assertEqual(self.connect.call_count, 1)
        self.assertEqual(self.x.key_calls, [self.x.b])
        self.assertEqual(self.x.submits, [(self.turn, MESSAGES)])
        self.assertEqual(len(self.sink.writes), 1)
        self.assertTrue(await self.o.shutdown())
        self.assertEqual(len(self.x.stops), 1)
        self.assertIs(self.x.stops[0].binding, self.x.b)

    async def r2_normal(self, reason):
        await self.prepare_r2()
        data = (event("Xin ", ident=self.ident) + event("chào", ident=self.ident)
                + event(reason=reason, ident=self.ident) + DONE)
        self.wire(response(data))
        self.turn = self.o.start(MODEL, MESSAGES)
        await asyncio.wait_for(self.h._task, 2)
        self.terminal(reason)
        self.assertIsNone(self.h.take_cancel_idle(self.o, self.turn, enabled=True))
        self.assertEqual(self.x.acks, [(self.turn, self.ident)])
        await self.assert_r2_spent()

    async def test_r2_one_shot_after_stop(self):
        await self.r2_normal("stop")

    async def test_r2_one_shot_after_length(self):
        await self.r2_normal("length")

    async def prepared_cancel(self, *, timeout=False, clock=None):
        await self.prepare_r2()
        if clock is not None:
            self.o._clock = self.h._native._clock = clock
        first = event("Xin ", ident=self.ident)
        end = b'data: {"error":{"code":500,"message":"QA request cancelled","type":"server_error"}}\n\n'
        reader = asyncio.StreamReader()
        self.connect.return_value = (reader, self.sink)
        reader.feed_data(response(first + end)[:-len(end)])
        self.turn = self.o.start(MODEL, MESSAGES)
        async with asyncio.timeout(2):
            while (delta := self.o.poll(self.turn)) is None:
                await asyncio.sleep(0.01)
        self.assertEqual(delta.kind, "delta")
        if timeout:
            self.o._clock = lambda: self.o._deadline
            self.assertEqual(self.o.poll(self.turn).kind, "timeout")
        else:
            self.o.cancel(self.turn)
        packet = self.peer.recv(160)
        self.assertTrue(packet.startswith(f"DF15/1 CANCEL 0 11 {self.ident} ".encode()))
        suffix = packet.removeprefix(b"DF15/1 CANCEL ")
        self.peer.send(b"DF15/1 CANCEL_APPLIED " + suffix)
        self.peer.send(b"DF15/1 QUIESCENT " + suffix)
        self.o.tick()
        self.o.tick()
        self.assertFalse(self.o.drained(self.turn))  # still missing reader retirement
        self.assertIsNone(self.h.take_cancel_idle(self.o, self.turn, enabled=True))
        reader.feed_data(end)
        reader.feed_eof()
        await asyncio.wait_for(self.h._task, 2)

    async def test_r2_receipt_timeout_retires_pending_reader_without_idle(self):
        await self.prepare_r2()
        now = 0.0
        self.o._clock = self.h._native._clock = lambda: now
        first = event("Xin ", ident=self.ident)
        end = b'data: {"error":{"code":500,"message":"QA request cancelled","type":"server_error"}}\n\n'
        reader = asyncio.StreamReader()
        self.connect.return_value = (reader, self.sink)
        reader.feed_data(response(first + end)[:-len(end)])
        self.turn = self.o.start(MODEL, MESSAGES)
        task = self.h._task
        self.addAsyncCleanup(self.close_if_waiting, reader, task)
        async with asyncio.timeout(2):
            while (delta := self.o.poll(self.turn)) is None:
                await asyncio.sleep(.01)
        self.assertEqual(delta.kind, "delta")
        self.o.cancel(self.turn)
        self.assertTrue(self.peer.recv(160).startswith(b"DF15/1 CANCEL "))
        now = self.h._native._deadline
        self.o.tick()
        self.assertTrue(self.sink.closed)
        await asyncio.wait_for(asyncio.shield(task), 2)
        self.assertIsNone(self.h._writer)
        self.assertFalse(self.o.drained(self.turn))
        self.assertIsNone(self.h.take_cancel_idle(self.o, self.turn, enabled=True))
        self.assertFalse(self.x.stops)
        self.connect.assert_called_once()
        now = self.o._cancel_by
        self.o.tick()
        self.assertTrue(self.o._cleanup_failed)

    async def close_if_waiting(self, reader, task):
        if not task.done():
            reader.feed_eof()
            await asyncio.wait_for(task, 2)

    async def test_r2_copy_of_pending_ticket_cannot_poison_original_receipt(self):
        await self.prepared_cancel()
        ticket = self.o._cancel
        self.assertIsNone(self.h.poll_cancel(replace(ticket)))
        self.assertFalse(self.h._native._failed)
        self.o.tick()
        self.assertTrue(self.o.drained(self.turn))
        self.assertIsNotNone(self.h.take_cancel_idle(self.o, self.turn, enabled=True))

    async def test_r2_one_shot_after_proven_cancel(self):
        await self.prepared_cancel()
        self.o.tick()
        self.assertEqual(self.h._native.audit, (True, True, True))
        self.assertFalse(self.x.acks)
        await self.assert_r2_spent()
        self.assertIsNone(self.h.take_cancel_idle(self.o, self.turn, enabled=True))

    async def test_r2_take_only_owner_accepted_cancel_idle_once(self):
        await self.prepared_cancel()
        take = self.h.take_cancel_idle
        ticket = self.o._cancel
        self.assertIsNone(take(self.o, self.turn, enabled=True))  # no implicit tick
        self.o.tick()
        self.assertTrue(self.o.drained(self.turn))
        self.assertIsNone(take(self.o, self.turn))
        self.assertIsNone(take(self.o, self.turn, enabled=1))
        self.assertIsNone(take(Owner(self.x.b, self.x.p, self.h), self.turn, enabled=True))
        self.assertIsNone(take(self.o, replace(self.turn), enabled=True))
        self.assertIsNone(await asyncio.to_thread(take, self.o, self.turn, enabled=True))
        with patch.object(self.x, "observe", wraps=self.x.observe) as observe:
            ack = take(self.o, self.turn, enabled=True)
            self.assertIs(ack.cancellation, ticket)
            self.assertIs(ack.cancellation.attempt, self.turn)
            self.assertIs(ack.quiescent, True)
            self.assertIsNone(take(self.o, self.turn, enabled=True))
            observe.assert_not_called()
        await self.assert_r2_spent()

    async def test_r2_owner_timeout_cleanup_not_caller_receipt(self):
        await self.prepared_cancel(timeout=True)
        self.o.tick()
        self.assertTrue(self.o.drained(self.turn))
        self.assertIsNone(self.h.take_cancel_idle(self.o, self.turn, enabled=True))
        self.assertTrue(await self.o.shutdown())

    async def final_cancel_observation(self, finish, *, accepted):
        now = 0.0
        await self.prepared_cancel(clock=lambda: now)
        self.assertEqual(self.h._native.audit, (True, True, True))
        observe = self.x.observe

        def delayed(binding):
            nonlocal now
            result = observe(binding)
            if check.call_count == 2:  # final observation after checking for excess packets
                now = finish
            return result

        now = 1.998
        with patch.object(self.x, "observe", side_effect=delayed) as check:
            self.o.tick()
            self.assertEqual(check.call_count, 2)
        self.assertIs(self.h._native._failed, not accepted)
        self.assertIs(self.o.drained(self.turn), accepted)
        # Only the original proof is timed; reading it later grants no new budget.
        now = 3.0
        self.o.tick()
        self.assertIs(self.h.take_cancel_idle(self.o, self.turn, enabled=True) is not None, accepted)
        self.assertIsNone(self.h.take_cancel_idle(self.o, self.turn, enabled=True))
        self.assertIs(await self.o.shutdown(), accepted)

    async def test_r2_final_observation_before_native_cutoff(self):
        await self.final_cancel_observation(1.999, accepted=True)

    async def test_r2_final_observation_at_native_cutoff_is_too_late(self):
        await self.final_cancel_observation(2.0, accepted=False)

    async def test_r2_native_proof_at_owner_cutoff_cannot_be_taken(self):
        await self.prepared_cancel()
        poll = self.h.poll_cancel

        def cross_deadline(ticket):
            ack = poll(ticket)
            self.o._clock = lambda: self.o._cancel_by
            return ack

        with patch.object(self.h, "poll_cancel", side_effect=cross_deadline):
            self.o.tick()
        self.assertEqual(self.h._native.audit, (True, True, True))
        self.assertFalse(self.o.drained(self.turn))
        self.assertIsNone(self.h.take_cancel_idle(self.o, self.turn, enabled=True))
        self.assertFalse(await self.o.shutdown())

    async def test_r2_copy_of_same_ticket_idle_cannot_be_taken(self):
        await self.prepared_cancel()
        poll = self.h.poll_cancel
        with patch.object(self.h, "poll_cancel", side_effect=lambda t: replace(poll(t))):
            self.o.tick()
        self.assertTrue(self.o.drained(self.turn))
        self.assertIsNone(self.h.take_cancel_idle(self.o, self.turn, enabled=True))
        self.assertTrue(await self.o.shutdown())

    async def delayed_chunk_cancel(self, *, reader_first=False, complete=True,
                                   retire_at=1.999, accepted=True):
        # The first HTTP chunk was already in flight before cancellation.
        # Its size never anticipates the cancellation terminal in the next chunk.
        self.x.r = replace(self.x.r, max_tokens=128)
        await self.prepare_r2()
        now = 0.0
        self.o._clock = self.h._native._clock = lambda: now
        first = event("Xin ", ident=self.ident)
        tail = event("x", ident=self.ident) * 96
        size = len(first) + len(tail)
        self.assertGreater(size, 16_384)
        reader = asyncio.StreamReader()
        self.connect.return_value = (reader, self.sink)
        reader.feed_data(HEAD + b"Transfer-Encoding: chunked\r\n\r\n"
                         + f"{size:x}\r\n".encode() + first)
        self.turn = self.o.start(MODEL, MESSAGES)
        async with asyncio.timeout(2):
            while (delta := self.o.poll(self.turn)) is None:
                await asyncio.sleep(0)
        self.assertEqual((delta.kind, delta.text), ("delta", "Xin "))
        self.o.cancel(self.turn)
        packet = self.peer.recv(160)
        self.assertTrue(packet.startswith(f"DF15/1 CANCEL 0 11 {self.ident} ".encode()))
        suffix = packet.removeprefix(b"DF15/1 CANCEL ")

        def acknowledge():
            for marker in (b"CANCEL_APPLIED", b"QUIESCENT"):
                self.peer.send(b"DF15/1 " + marker + b" " + suffix)
                self.o.tick()

        if not reader_first:
            acknowledge()
            self.assertEqual(self.h._native.audit, (True, True, False))
            self.assertFalse(self.o.drained(self.turn))
        now = retire_at
        end = b'data: {"error":{"code":500,"message":"QA request cancelled","type":"server_error"}}\n\n'
        reader.feed_data(tail + b"\r\n" + f"{len(end):x}\r\n".encode() + end + b"\r\n")
        if complete:
            reader.feed_data(b"0\r\n\r\n")
        reader.feed_eof()
        await asyncio.wait_for(self.h._task, 2)
        self.assertTrue(self.sink.closed)
        self.assertIsNone(self.o.poll(self.turn))  # no in-flight text or normal terminal
        if reader_first:
            self.assertEqual(self.h._native.audit, (False, False, True))
            self.assertFalse(self.o.drained(self.turn))
            acknowledge()
        self.assertFalse(self.x.acks)  # normal completion must not provide the proof
        if accepted:
            self.assertFalse(self.h._queue)  # host also discarded every late delta
        else:
            self.assertIsNone(self.h.take_cancel_idle(self.o, self.turn, enabled=True))
        self.assertEqual(self.h._native.audit, (True, True, accepted))
        self.assertEqual(self.o.drained(self.turn), accepted)
        now = 3.0
        self.o.tick()
        self.assertEqual(self.o.drained(self.turn), accepted)
        self.assertIsNone(self.o.discover())
        self.assertEqual(self.x.submits, [(self.turn, MESSAGES)])
        self.assertEqual(self.connect.call_count, 1)
        self.assertIs(await self.o.shutdown(), accepted)

    async def test_delayed_chunk_cancel_needs_old_reader_after_acks(self):
        await self.delayed_chunk_cancel()

    async def test_delayed_chunk_cancel_needs_acks_after_old_reader(self):
        await self.delayed_chunk_cancel(reader_first=True)

    async def test_delayed_chunk_cancel_incomplete_body_never_drains(self):
        await self.delayed_chunk_cancel(complete=False, accepted=False)

    async def test_delayed_chunk_cancel_retirement_at_deadline_is_too_late(self):
        await self.delayed_chunk_cancel(retire_at=2.0, accepted=False)

    async def test_r2_consumed_before_worker_io_even_on_refused_budget(self):
        await self.prepare_r2()
        self.x.admitted = False
        self.turn = self.o.start(MODEL, MESSAGES)
        self.assertTrue(self.h._native_used)
        self.connect.assert_not_called()
        await asyncio.wait_for(self.h._task, 2)
        self.assertEqual(self.o.poll(self.turn).kind, "error")
        self.held()
        self.assertEqual(len(self.x.submits), 1)
        self.assertFalse(self.sink.writes)
        self.assertFalse(await self.o.shutdown())

    async def test_wrong_peer_sends_nothing(self):
        self.sink.peer = ("127.0.0.1", 8124)
        await self.run_turn()
        self.assertFalse(self.sink.writes)
        self.assertEqual(self.o.poll(self.turn).kind, "error")
        self.held()

    async def test_unverified_accepted_fd_sends_nothing(self):
        self.probe.side_effect = [PINS, PINS, None, Unavailable()]
        await self.run_turn()
        self.assertFalse(self.sink.writes)
        self.assertEqual(self.connect.call_count, 1)
        self.assertFalse(self.x.key_calls)
        self.assertEqual(self.o.poll(self.turn).kind, "error")
        self.held()

    async def test_absent_or_invalid_credential_no_write(self):
        for key in (None, "", "a" * 12, " " * 24, "a" * 257, b"Z" * 24):
            self.x.key = key
            self.wire(response(SSE))
            await self.run_turn()
            self.assertFalse(self.sink.writes)
            self.assertEqual(self.o.poll(self.turn).kind, "error")
            self.held()
        self.assertFalse(self.x.submits)

    async def test_worker_401_never_retries_or_returns_credentials(self):
        self.wire(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
        await self.run_turn()
        result = self.o.poll(self.turn)
        self.assertTrue((result.kind, result.text) == ("error", ""))
        self.assertTrue(self.x.key not in repr((result, self.h, self.x.r)))
        self.assertEqual(self.connect.call_count, 1)
        self.assertEqual(len(self.sink.writes), 1)
        self.assertFalse(self.x.acks)
        self.held()

    async def test_budget_denied_before_bytes(self):
        self.x.admitted = 1
        await self.run_turn()
        self.assertFalse(self.sink.writes)
        self.assertEqual(self.o.poll(self.turn).kind, "error")
        self.held()

    async def test_false_idle_no_done_or_retry(self):
        self.x.idle_result = 1
        await self.run_turn()
        self.assertEqual(self.o.poll(self.turn).kind, "error")
        self.held()

    async def test_pending_idle_then_cancel_holds_without_stop_or_retry(self):
        self.x.idle_result = None
        await self.start()
        await asyncio.wait_for(self.x.offered.wait(), 2)
        self.assertEqual(self.o.poll(self.turn).kind, "delta")
        self.assertEqual(self.o.poll(self.turn).kind, "delta")
        self.assertIsNone(self.o.poll(self.turn))
        self.assertIsNone(self.o.poll(self.turn))
        self.o.cancel(self.turn)
        await self.h._task
        self.held()
        self.assertFalse(self.x.stops)

    async def test_cancel_before_first_byte_seals_owner(self):
        await self.start()
        self.o.cancel(self.turn)
        await asyncio.gather(self.h._task, return_exceptions=True)
        self.held()
        self.connect.assert_not_called()
        self.assertFalse(await self.o.shutdown())  # stop proof does not establish cancellation
        self.assertEqual(len(self.x.stops), 1)

    async def test_refuse_bad_or_incomplete_sse(self):
        invalid = [TEXT, DONE, TEXT + DONE, SSE + DONE, event(reason="stop") + DONE,
                   event("x") + event(reason="stop", ident="other") + DONE,
                   event("x", model="different") + event(reason="stop") + DONE,
                   event("x", error={}) + event(reason="stop") + DONE,
                   event("x", reason="tool_calls") + DONE,
                   b'data: {"id":"a","id":"b"}\n\n' + DONE]
        for sse in invalid:
            self.wire(response(sse))
            await self.run_turn()
            self.assertEqual(self.o.poll(self.turn).kind, "error")
            self.held()
        self.assertFalse(self.x.acks)

    async def test_native_role_null_exact_metadata_and_empty_terminal(self):
        for reason in ("stop", "length"):
            with self.subTest(reason=reason):
                role = self.native_event({"role": "assistant", "content": None})
                terminal = self.native_event({}, reason)
                self.wire(response(role + self.native_event({"content": "Xin "})
                                   + self.native_event({"content": "chào"}) + terminal + DONE,
                                   chunked=True))
                await self.run_turn()
                self.terminal(reason)
                self.assertEqual(self.x.acks[-1], (self.turn, "chatcmpl-native-fixture"))

    async def test_refuse_native_null_outside_initial_role_only_packet(self):
        role = self.native_event({"role": "assistant", "content": None})
        text, end = self.native_event({"content": "x"}), self.native_event({}, "stop")
        malformed = [self.native_event({"content": None}),
                     self.native_event({"role": "system", "content": None}),
                     self.native_event({"role": "assistant", "content": None, "tool_calls": []}),
                     self.native_event({"role": "assistant", "content": None}, extra={"prompt_progress": {}}),
                     self.native_event({"role": "assistant", "content": None}, "stop")]
        for data in [m + text + end + DONE for m in malformed] + [
                text + role + end + DONE, role + role + text + end + DONE,
                role + text + self.native_event({"content": None}, "length") + DONE,
                role + end + DONE, role + text + end, role + text + DONE]:
            self.wire(response(data))
            await self.run_turn()
            self.assertEqual(self.o.poll(self.turn).kind, "error")
            self.held()
        self.assertFalse(self.x.acks)

    async def test_exact_bare_b13171_ping_before_and_between_events(self):
        ping = b":\n\n"
        role = self.native_event({"role": "assistant", "content": None})
        sse = (ping + role + ping + self.native_event({"content": "Xin "}) + ping
               + self.native_event({"content": "chào"}) + self.native_event({}, "stop") + DONE)
        self.wire(response(sse, chunked=True))
        await self.run_turn()
        self.terminal()
        self.assertEqual(self.x.acks, [(self.turn, "chatcmpl-native-fixture")])

    async def test_nonbare_partial_misplaced_or_trailing_comment_not_terminal(self):
        text, end = self.native_event({"content": "x"}), self.native_event({}, "stop")
        for data in (b": keepalive\n\n" + text + end + DONE, b":\n" + text + end + DONE,
                     b":\n\n", text[:-1] + b":\n\n" + end + DONE,
                     text + end + b":\n\n" + DONE, text + end + DONE + b":\n\n",
                     text + end + DONE + b":\n"):
            self.wire(response(data))
            await self.run_turn()
            self.assertEqual(self.o.poll(self.turn).kind, "error")
            self.held()
        self.assertFalse(self.x.acks)

    @staticmethod
    def native_event(delta, reason=None, *, extra=None):
        # Source-shaped fields; synthetic text, timestamp and IDs only.
        packet = {"choices": [{"finish_reason": reason, "index": 0, "delta": delta}],
                  "created": 1234567890, "id": "chatcmpl-native-fixture",
                  "model": "review-model", "system_fingerprint": "fixture-b13171",
                  "object": "chat.completion.chunk"}
        packet.update(extra or {})
        return b"data: " + json.dumps(packet, separators=(",", ":"), ensure_ascii=False).encode() + b"\n\n"

    async def test_refuse_bad_http_or_premature_eof(self):
        raw = response(SSE)
        for data in (raw[:-1], raw.replace(b"200 OK", b"302 Found"), HEAD + b"\r\n" + SSE,
                     response(SSE, chunked=True)[:-5],
                     raw.replace(b"Content-Length:", b"Transfer-Encoding: chunked\r\nContent-Length:"),
                     raw.replace(b"Content-Length:", b"Content-Length: 1\r\nContent-Length:")):
            self.wire(data)
            await self.run_turn()
            self.assertEqual(self.o.poll(self.turn).kind, "error")
            self.held()
        self.assertFalse(self.x.acks)


class IncrementalChunkTests(unittest.IsolatedAsyncioTestCase):
    def reader(self, length, first):
        r = asyncio.StreamReader()
        r.feed_data(HEAD + b"Transfer-Encoding: chunked\r\n\r\n"
                    + f"{length:x}\r\n".encode() + first)
        return r

    async def test_complete_event_yields_before_large_chunk_tail(self):
        first = event("Xin chào")
        # One large HTTP chunk can legitimately contain many small SSE events.
        suffix = event("x") * 96 + event(reason="stop") + DONE
        self.assertGreater(len(first) + len(suffix), 16384)
        r = self.reader(len(first) + len(suffix), first)
        async with aclosing(host._events(r)) as events:
            self.assertEqual(await asyncio.wait_for(anext(events), .3), first[6:-2])
            r.feed_data(suffix + b"\r\n0\r\n\r\n")
            r.feed_eof()
            rest = [frame async for frame in events]
            self.assertEqual(len(rest), 98)
            self.assertEqual(rest[-1], b"[DONE]")

    async def test_early_event_does_not_accept_bad_later_chunk_framing(self):
        first = event("Xin chào")
        for tail in (b"", b"qXX0\r\n\r\n"):
            with self.subTest(tail=bool(tail)):
                r = self.reader(len(first) + 1, first)
                r.feed_data(tail)
                r.feed_eof()
                async with aclosing(host._events(r)) as events:
                    self.assertEqual(await anext(events), first[6:-2])
                    with self.assertRaises((Unavailable, asyncio.IncompleteReadError)):
                        await anext(events)


if __name__ == "__main__":
    unittest.main()
