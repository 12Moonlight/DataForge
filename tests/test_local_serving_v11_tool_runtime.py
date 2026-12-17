"""Controlled localhost native provider, not authenticated installed-runtime evidence."""
import asyncio
from dataclasses import replace
import json
import os
import sys
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import linux_host
from dataforge_workbench.local_serving_v11._http import Request, Response
from dataforge_workbench.local_serving_v11._tool_provider import ToolLoad, ToolProfile
from dataforge_workbench.local_serving_v11._tool_runtime import SelectedToolRuntime, ToolAdmission
from dataforge_workbench.local_serving_v11._tool_wire import ToolDeclaration
from dataforge_workbench.local_serving_v11.entrypoint import review_plan
from dataforge_workbench.local_serving_v11.owner import Attempt, Binding, Busy, Observation, Owner, Stop, Stopped, Unavailable

_PIN = ("executable", "model")
_NATIVE = "BHfg72JwE9LPsQARZJ68RTTS8amhLcmc"
_KEY = "fixture-loopback-key-123"


class _Capture:
    def __init__(self):
        self.parts = []

    def write(self, data):
        self.parts.append(data)

    async def drain(self):
        pass


class _ControlledAuthority:
    def __init__(self, profile):
        self.profile = profile
        self.connected = []
        self.admitted = {}
        self.deadlines = []
        self.eligible = {}
        self.completed = {}
        self.idle_checks = []
        self.ready = True
        self.rewrite = lambda grant: grant
        self.on_native_reply = lambda: None

    def observe(self, binding):
        p = self.profile
        if self.ready and binding is p.binding:
            return Observation(binding, replace(p.plan), p.receipt_sha256, p.loaded_at,
                               True, binding.process, binding.process, True, True)

    def observe_tool(self, binding):
        return ToolLoad(self.observe(binding), self.profile.tool_template_sha256)

    def worker_key(self, binding):
        return _KEY if binding is self.profile.binding else None

    def admit(self, *_):
        raise AssertionError("stock text admission is not tool admission")

    def admit_tool(self, attempt, profile, phase, body, deadline):
        if profile is not self.profile or self.eligible.get(attempt) != phase:
            return None
        if attempt in self.admitted:
            raise AssertionError("duplicate native admission")
        self.admitted[attempt] = phase
        self.deadlines.append(deadline)
        return self.rewrite(ToolAdmission(attempt, profile, phase, body, deadline))

    def idle(self, attempt, completion):
        self.idle_checks.append((attempt, completion))
        return self.completed.get(attempt) == completion

    def stop(self, *_):
        return False

    def poll_stop(self, *_):
        return None


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64"
                     and os.environ.get("DATAFORGE_V11_LOOPBACK_TESTS") == "1", "isolated Linux loopback")
class SelectedRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        loop = asyncio.get_running_loop()
        self.loop = loop
        self.cutoff = loop.time() + 4.0
        plan = review_plan(config_sha256="a" * 64)
        binding = Binding(object(), object(), object(), object(), 13)
        self.profile = ToolProfile(binding, plan, 3, "b" * 64, "c" * 64, "fixture-native")
        self.auth = _ControlledAuthority(self.profile)
        self.started, self.continued = Attempt(binding), Attempt(binding)
        self.auth.eligible = {self.started: "call", self.continued: "continuation"}
        self.good = True
        self.on_authorize = lambda: None
        self.hold_peer_eof = None
        self.framing = lambda data: (b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)
        self.peer = await asyncio.start_server(self.backend, "127.0.0.1", 0)
        self.addAsyncCleanup(self.stop_backend)
        port = self.peer.sockets[0].getsockname()[1]
        receipt = linux_host.Receipt(1, 1, port, 1, "/fixture.gguf", "fixture-native", "b" * 64, 3, 12)
        self.probes = []
        self.pin_result = lambda client_port: _PIN

        def pin(r, p, pins=None, client_port=None):
            self.assertIs(r, receipt)
            self.assertIs(p, plan)
            self.probes.append((pins, client_port))
            return self.pin_result(client_port)

        patcher = patch.object(linux_host, "_probe", side_effect=pin)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Production verifies proc/process/executable/model/peer. Here a sterile
        # controlled authority replaces that external evidence, not the TCP
        # connection, worker-specific authentication, body or EOF checks.
        self.host = await linux_host.LinuxHost.prepare(binding, plan, receipt, self.auth)
        self.owner = Owner(binding, plan, self.host)
        self.host._bind_review_owner(self.owner)
        self.key = bytes(range(32))
        self.req = Request(self.key, "df-" + plan.model_sha256, (("user", "Add two and three"),))
        self.writer = _Capture()
        self.http = Response(self.writer, 1.0)
        self.decl = ToolDeclaration("add", (("x", 0, 9), ("y", 0, 9)))
        self.runtime = SelectedToolRuntime(self.host, self.profile, authorized=self.authorize,
                                           deadline=self.cutoff)

    def authorize(self, key):
        self.on_authorize()
        return key == self.key and self.good

    async def stop_backend(self):
        self.peer.close()
        await self.peer.wait_closed()

    async def backend(self, reader, writer):
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            path, *pairs = raw[:-4].decode("ascii").split("\r\n")
            fields = dict(line.split(": ", 1) for line in pairs)
            if path != "POST /v1/chat/completions HTTP/1.1" or fields.get("Authorization") != "Bearer " + _KEY:
                return
            body = json.loads(await reader.readexactly(int(fields["Content-Length"])))
            self.auth.connected.append(body)
            if len(self.auth.connected) == 1:
                attempt, completion, reason = self.started, "native-first", "tool_calls"
                message = {"role": "assistant", "content": "", "tool_calls": [
                    {"id": _NATIVE, "type": "function", "function": {
                        "name": "add", "arguments": '{"x":2,"y":3}'}}]}
            else:
                attempt, completion, reason = self.continued, "native-second", "stop"
                message = {"role": "assistant", "content": "The sum is five."}
            self.auth.completed[attempt] = completion
            self.auth.on_native_reply()
            data = json.dumps({"id": completion, "model": "fixture-native", "object": "chat.completion",
                               "created": 100,
                               "choices": [{"index": 0, "finish_reason": reason, "message": message}]}).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n" + self.framing(data))
            await writer.drain()
            if self.hold_peer_eof is not None:
                await self.hold_peer_eof(reader)
        except asyncio.IncompleteReadError as exc:
            if exc.partial:
                raise
        finally:
            writer.close()
            await writer.wait_closed()

    async def first(self):
        return await self.runtime.first(request=self.req, response=self.http, attempt=self.started,
                                        declaration=self.decl, max_tokens=12)

    def result(self, tool, content="5"):
        return {"role": "tool", "tool_call_id": tool.call_id, "content": content}

    async def next(self, tool, **change):
        args = dict(attempt=self.started, credential=self.key,
                    continuation=self.continued, result=self.result(tool))
        args.update(change)
        return await self.runtime.next(**args)

    async def test_exact_buffered_native_call_client_addition_distinct_admission_and_idle(self):
        tool = await self.first()
        self.assertEqual(tool.name, "add")
        arguments = dict(tool.arguments)
        self.assertEqual(arguments, {"x": 2, "y": 3})
        # Only the test client performs this fixed, explicitly allowlisted arithmetic.
        value = str(arguments["x"] + arguments["y"])
        self.assertIsNone(await self.next(tool, credential=bytes(32)))
        self.assertEqual(await self.next(tool, result=self.result(tool, value)), ("stop", "The sum is five."))
        self.assertIsNone(await self.next(tool))
        self.assertEqual(self.auth.admitted, {self.started: "call", self.continued: "continuation"})
        self.assertEqual(self.auth.deadlines, [self.cutoff, self.cutoff])
        self.assertEqual(self.auth.idle_checks, [(self.started, "native-first"),
                                               (self.continued, "native-second")])
        first, second = self.auth.connected
        self.assertFalse(first["stream"])
        self.assertEqual(first["tool_choice"], "required")
        self.assertFalse(second["stream"])
        self.assertEqual(second["tool_choice"], "none")
        self.assertEqual(second["messages"][-2]["tool_calls"][0]["id"], _NATIVE)
        self.assertEqual(second["messages"][-1], {"role": "tool", "tool_call_id": _NATIVE, "content": value})
        self.assertEqual(sum(port is not None for _, port in self.probes), 2)
        self.assertIsNone(self.host._active)
        self.assertNotIn(_NATIVE.encode(), b"".join(self.writer.parts))

    async def test_reentrant_text_is_busy_without_minting_while_either_tool_phase_holds_owner(self):
        observed = []

        def probe_text():
            held = self.owner._tool_hold
            self.assertIsNotNone(held)
            with self.assertRaises(Busy):
                self.owner.start(self.req.model, self.req.messages)
            self.assertIsNone(self.owner._active)
            self.assertFalse(self.owner._failed)
            self.assertIs(self.owner._tool_hold, held)
            observed.append((held.attempt, held.cutoff))

        self.auth.on_native_reply = probe_text
        with patch.object(self.host, "submit", wraps=self.host.submit) as submit:
            tool = await self.first()
            self.assertIsNone(self.owner._tool_hold)
            self.assertEqual(await self.next(tool), ("stop", "The sum is five."))
            self.assertIsNone(self.owner._tool_hold)
        submit.assert_not_called()
        self.assertEqual(observed, [(self.started, self.cutoff), (self.continued, self.cutoff)])

    async def test_existing_text_owner_reservation_refuses_tool_before_native_connect(self):
        # A known text reservation without actual inference. The Owner has
        # assigned its Attempt even though this controlled Host has yet to publish.
        with patch.object(self.host, "submit", return_value=True):
            text = self.owner.start(self.req.model, self.req.messages)
        self.assertIs(self.owner._active, text)
        self.assertIsNone(self.host._active)
        with self.assertRaises(Unavailable):
            await self.first()
        self.assertIs(self.owner._active, text)
        self.assertIsNone(self.owner._tool_hold)
        self.assertEqual(self.auth.admitted, {})
        self.assertEqual(self.auth.connected, [])
        self.assertEqual(self.writer.parts, [])

    async def test_unbound_or_replacement_owner_is_not_eligible_for_private_tools(self):
        other = Owner(self.profile.binding, self.profile.plan, self.host)
        with self.assertRaises(Unavailable):
            self.host._bind_review_owner(other)
        with patch.object(self.host, "_review_owner_ref", None):
            with self.assertRaises(Unavailable):
                SelectedToolRuntime(self.host, self.profile, authorized=self.authorize,
                                    deadline=self.cutoff)
        self.assertIs(self.host._review_owner_ref(), self.owner)
        self.assertEqual(self.auth.connected, [])

    async def test_quit_retires_the_exact_tool_reader_before_independent_worker_stop(self):
        staged = asyncio.Event()
        body_read = asyncio.Event()
        peer_eof = asyncio.Event()
        original_body = linux_host._body

        async def record_body(*args, **kwargs):
            async for part in original_body(*args, **kwargs):
                yield part
            body_read.set()

        async def keep_peer_open(reader):
            staged.set()
            self.assertEqual(await asyncio.wait_for(reader.read(1), 2), b"")
            peer_eof.set()

        self.hold_peer_eof = keep_peer_open
        with patch.object(linux_host, "_body", new=record_body):
            worker = asyncio.create_task(self.first())
            await asyncio.wait_for(staged.wait(), 2)
            await asyncio.wait_for(body_read.wait(), 2)
        held = self.owner._tool_hold
        self.assertIs(held.task, worker)
        self.assertIs(held.attempt, self.started)
        self.assertIsNotNone(self.host._writer)

        def stop(ticket):
            self.assertIs(type(ticket), Stop)
            self.assertIs(ticket.binding, self.profile.binding)
            self.assertIsNone(self.owner._tool_hold)
            self.assertIsNone(self.host._writer)
            self.assertIsNone(self.host._task)
            self.assertFalse(self.host._ready)
            self.assertEqual(self.auth.idle_checks, [])
            return True

        with patch.object(self.auth, "stop", side_effect=stop) as stopping, patch.object(
                self.auth, "poll_stop", side_effect=lambda ticket: Stopped(ticket, True, True)):
            self.assertIs(await asyncio.wait_for(self.owner.shutdown(), 2), True)
        stopping.assert_called_once()
        with self.assertRaises(asyncio.CancelledError):
            await worker
        await asyncio.wait_for(peer_eof.wait(), 2)
        self.assertEqual(self.writer.parts, [])
        self.assertIsNone(self.runtime._idle_receipt)

    async def test_stock_absent_provider_declines_before_connect(self):
        self.auth.admit_tool = None
        with self.assertRaises(Unavailable):
            SelectedToolRuntime(self.host, self.profile, authorized=self.authorize, deadline=self.cutoff)
        self.assertEqual(self.auth.connected, [])
        self.assertEqual(self.writer.parts, [])

    async def test_wrong_attempt_authorization_never_connects_or_claims_idle(self):
        self.auth.rewrite = lambda permit: replace(permit, attempt=self.continued)
        with self.assertRaises(Unavailable):
            await self.first()
        self.assertEqual(self.auth.connected, [])
        self.assertEqual(self.auth.idle_checks, [])
        self.assertEqual(self.writer.parts, [])
        self.assertFalse(self.host._ready)

    async def test_original_cutoff_equality_after_admission_never_connects(self):
        def expire(permit):
            self.loop.time = lambda: self.cutoff
            return permit

        self.auth.rewrite = expire
        with patch.object(self.loop, "time", self.loop.time):
            with self.assertRaises(Unavailable):
                await self.first()
        self.assertEqual(self.auth.connected, [])
        self.assertEqual(self.probes, [(None, None)])
        self.assertEqual(self.writer.parts, [])

    async def test_genuine_body_with_extra_bytes_never_publishes_or_claims_idle(self):
        valid = self.framing
        self.framing = lambda data: valid(data) + b"!"
        with self.assertRaises(Unavailable):
            await self.first()
        self.assertEqual(len(self.auth.connected), 1)
        self.assertEqual(self.writer.parts, [])
        self.assertEqual(self.auth.idle_checks, [])
        self.assertFalse(self.host._ready)

    async def test_exact_load_loss_after_socket_reply_never_accepts_or_retries(self):
        self.auth.on_native_reply = lambda: setattr(self.auth, "ready", False)
        with self.assertRaises(Unavailable):
            await self.first()
        self.assertEqual(len(self.auth.connected), 1)
        self.assertEqual(self.writer.parts, [])
        self.assertEqual(self.auth.idle_checks, [])
        self.auth.ready = True
        with self.assertRaises(Unavailable):
            await self.first()
        self.assertEqual(len(self.auth.connected), 1)

    async def test_stale_runtime_before_result_never_admits_fresh_turn(self):
        tool = await self.first()
        self.good = False
        with self.assertRaises(ValueError):
            await self.next(tool)
        self.good = True
        self.assertIsNone(await self.next(tool))
        self.assertEqual(self.auth.admitted, {self.started: "call"})
        self.assertEqual(len(self.auth.connected), 1)

    async def test_wrong_accepted_peer_pin_sends_nothing(self):
        self.pin_result = lambda client_port: _PIN if client_port is None else ("other peer", "model")
        with self.assertRaises(Unavailable):
            await self.first()
        self.assertEqual(self.auth.connected, [])
        self.assertTrue(any(port is not None for _, port in self.probes))
        self.assertEqual(self.auth.idle_checks, [])
        self.assertEqual(self.writer.parts, [])

    async def test_chunked_native_reply_requires_exact_terminal_http_boundary(self):
        def chunks(data):
            part = (data[:12], data[12:])
            return (b"Transfer-Encoding: chunked\r\n\r\n"
                    + b"".join(f"{len(item):x}\r\n".encode() + item + b"\r\n" for item in part)
                    + b"0\r\n\r\n")

        self.framing = chunks
        tool = await self.first()
        self.assertEqual(await self.next(tool), ("stop", "The sum is five."))

    async def test_unchanged_bytes_from_another_permit_do_not_authorize(self):
        self.auth.rewrite = lambda permit: replace(permit, body=bytes(bytearray(permit.body)))
        with self.assertRaises(Unavailable):
            await self.first()
        self.assertEqual(self.auth.connected, [])
        self.assertEqual(self.auth.idle_checks, [])
        self.assertEqual(self.writer.parts, [])

    @unittest.skipUnless(hasattr(asyncio, "eager_task_factory"), "Python 3.12 eager tasks")
    async def test_first_is_reserved_before_eager_authority_reentry(self):
        nested = []

        def reenter():
            self.on_authorize = lambda: None
            nested.append(asyncio.create_task(self.first()))

        self.on_authorize = reenter
        prior = self.loop.get_task_factory()
        self.loop.set_task_factory(asyncio.eager_task_factory)
        try:
            # The original call owns the gate even when a callback runs the
            # nested task synchronously up to its first blocking operation.
            try:
                tool = await self.first()
            finally:
                found = await asyncio.gather(*nested, return_exceptions=True)
            self.assertEqual(tool.name, "add")
        finally:
            self.loop.set_task_factory(prior)
        self.assertEqual(len(found), 1)
        self.assertIsInstance(found[0], Unavailable)
        self.assertEqual(self.auth.admitted, {self.started: "call"})
        self.assertEqual(len(self.auth.connected), 1)

    async def test_tool_observer_stop_after_native_idle_does_not_publish(self):
        real = self.runtime._observe_tools
        retired = []

        def retire(binding):
            sampled = real(binding)
            if self.runtime._idle_receipt is not None and not retired:
                # This is a benign original host Stop, not runtime Stop proof.
                retired.append(self.host.stop(Stop(binding)))
                self.assertFalse(self.host._ready)
            return sampled

        self.runtime._observe_tools = retire
        with self.assertRaises(ValueError):
            await self.first()
        self.assertEqual(retired, [False])
        self.assertEqual(self.writer.parts, [])
        self.assertEqual(self.auth.idle_checks, [(self.started, "native-first")])

    async def test_credential_sample_cannot_return_live_if_it_retires_selected_host(self):
        self.on_authorize = lambda: self.host.stop(Stop(self.profile.binding))
        self.assertFalse(self.runtime._credential_current(self.key))
        self.assertFalse(self.host._ready)
        self.assertEqual(self.auth.connected, [])

    async def test_original_host_stop_invalidates_prior_observer_value(self):
        real = self.runtime._observe_tools

        def retire(binding):
            observed = real(binding)
            self.host.stop(Stop(binding))
            return observed

        self.runtime._observe_tools = retire
        self.assertIsNone(self.runtime._load(self.profile.binding))
        self.assertFalse(self.host._ready)
        self.assertEqual(self.auth.connected, [])
