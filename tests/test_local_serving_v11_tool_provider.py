"""Bound native tool data without starting a model, listener or invoking tools."""
import asyncio
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11._http import Request, Response
from dataforge_workbench.local_serving_v11._tool_provider import (
    ToolExchange, ToolIdle, ToolLoad, ToolProfile,
)
from dataforge_workbench.local_serving_v11._tool_wire import ToolDeclaration
from dataforge_workbench.local_serving_v11.entrypoint import review_plan
from dataforge_workbench.local_serving_v11.owner import Attempt, Binding, Observation

_NATIVE = "BHfg72JwE9LPsQARZJ68RTTS8amhLcmc"


class _Capture:
    def __init__(self):
        self.parts = []
        self.on_drain = lambda: None
        self.block = None

    def write(self, data):
        self.parts.append(data)

    async def drain(self):
        self.on_drain()
        if self.block is not None:
            await self.block.wait()


def _frame(message, reason="tool_calls", ident="chatcmpl-original", model="fixture-native"):
    return json.dumps({
        "id": ident, "model": model, "object": "chat.completion", "created": 100,
        "system_fingerprint": "discarded-worker-metadata",
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
        "choices": [{"index": 0, "finish_reason": reason, "message": message}],
    }).encode()


def _call(**update):
    message = {"role": "assistant", "content": "", "tool_calls": [
        {"id": _NATIVE, "type": "function", "function": {"name": "add", "arguments": '{"x":2,"y":3}'}}]}
    message.update(update)
    return _frame(message)


class ToolProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        binding = Binding(object(), object(), object(), object(), 3)
        plan = review_plan(config_sha256="a" * 64)
        self.profile = ToolProfile(binding, plan, 2, "b" * 64, "c" * 64, "fixture-native")
        self.current = ToolLoad(
            Observation(binding, replace(plan), self.profile.receipt_sha256, self.profile.loaded_at,
                        True, binding.process, binding.process, True, True),
            self.profile.tool_template_sha256)
        self.attempt, self.continuation = Attempt(binding), Attempt(binding)
        self.credential = bytes(range(32))
        self.rows = (("user", "Add two and three"),)
        self.request = Request(self.credential, "df-" + plan.model_sha256, self.rows)
        self.capture = _Capture()
        self.response = Response(self.capture, 1.0)
        self.loop = asyncio.get_running_loop()
        self.cutoff = self.loop.time() + 10.0
        self.replies = []
        self.ack = self.exact_idle
        self.on_observe = lambda: None
        self.granted = True

    def authorize(self, key):
        self.assertEqual(key, self.credential)
        return self.granted

    def observe(self, binding):
        self.assertIs(binding, self.profile.binding)
        self.on_observe()
        return self.current

    def exact_idle(self, attempt, completion):
        self.replies.append((attempt, completion))
        return ToolIdle(attempt, completion, True)

    def exchange(self, **opts):
        args = dict(profile=self.profile, observation=self.observe, idle=lambda *pair: self.ack(*pair),
                    authorized=self.authorize, attempt=self.attempt,
                    credential=self.credential, deadline=self.cutoff,
                    declaration=ToolDeclaration("add", (("x", 0, 9), ("y", 0, 9))))
        args.update(opts)
        return ToolExchange(**args)

    def start(self):
        self.capture = _Capture()
        self.response = Response(self.capture, 1.0)
        x = self.exchange()
        native = json.loads(x.request_call(request=self.request, response=self.response, max_tokens=12))
        self.assertFalse(native["stream"])
        self.assertEqual(native["tool_choice"], "required")
        self.assertFalse(native["parallel_tool_calls"])
        self.assertEqual(native["messages"], [{"role": "user", "content": "Add two and three"}])
        return x

    async def publish(self, x, body=None, **kwargs):
        return await x.publish_call(request=kwargs.get("request", self.request),
                                    response=kwargs.get("response", self.response),
                                    body=_call() if body is None else body)

    def result(self, x, call, **opts):
        args = dict(attempt=self.attempt, credential=self.credential, continuation=self.continuation,
                    result={"role": "tool", "tool_call_id": call.call_id, "content": "5"})
        args.update(opts)
        return x.request_after_result(**args)

    async def test_bare_worker_id_becomes_public_id_and_continues_with_exact_native_id(self):
        x = self.start()
        call = await self.publish(x)
        head, body = b"".join(self.capture.parts).split(b"\r\n\r\n", 1)
        self.assertIn(b"HTTP/1.1 200 OK", head)
        self.assertIn(("Content-Length: " + str(len(body))).encode(), head)
        self.assertNotIn(b"text/event-stream", head)
        self.assertNotIn(_NATIVE.encode(), body)
        self.assertNotIn(b"discarded-worker-metadata", body)
        value = json.loads(body)
        self.assertEqual(value["model"], self.request.model)
        choice, = value["choices"]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"], {"role": "assistant", "content": None,
                                            "tool_calls": [call.wire()]})
        self.assertTrue(call.call_id.startswith("call_"))
        self.assertEqual(call.arguments, (("x", 2), ("y", 3)))
        self.assertEqual(self.replies, [(self.attempt, "chatcmpl-original")])
        second = json.loads(self.result(x, call))
        self.assertEqual(second["tool_choice"], "none")
        self.assertEqual(second["messages"][-2]["tool_calls"][0]["id"], _NATIVE)
        self.assertEqual(second["messages"][-1], {"role": "tool", "tool_call_id": _NATIVE, "content": "5"})
        self.assertIsNone(self.result(x, call))
        self.assertEqual(x.accept_text(attempt=self.continuation,
                         body=_frame({"role": "assistant", "content": "The sum is five."},
                                     "stop", "chatcmpl-second")), ("stop", "The sum is five."))
        self.assertEqual(self.replies[-1], (self.continuation, "chatcmpl-second"))

    async def test_no_trusted_profile_or_mismatched_effective_template(self):
        with self.assertRaises(ValueError):
            self.exchange(observation=lambda _: None)
        with self.assertRaises(ValueError):
            self.exchange(observation=lambda _: replace(self.current, tool_template_sha256="d" * 64))
        with self.assertRaises(ValueError):
            self.exchange(authorized=None)
        wrong_receipt = replace(self.current.load, receipt_sha256="e" * 64)
        with self.assertRaises(ValueError):
            self.exchange(observation=lambda _: replace(self.current, load=wrong_receipt))

    async def test_tool_text_and_nonnative_shapes_never_published(self):
        for body in [
            _frame({"role": "assistant", "content": '{"name":"add","arguments":{"x":2,"y":3}}'}, "stop"),
            _call(content="unstructured preface"),
            _call(tool_calls=[]),
            _call(tool_calls=[{"id": "one", "type": "function", "function": {
                "name": "another", "arguments": '{"x":2,"y":3}'}}]),
            _call().replace(b'"index": 0', b'"index": 0, "index": 0'),
            _call().replace(b'"fixture-native"', b'"different-model"'),
            b"x" * 262145,
        ]:
            with self.subTest(body_length=len(body)):
                with self.assertRaises(ValueError):
                    await self.publish(self.start(), body)
                self.assertEqual(self.capture.parts, [])
        self.assertEqual(self.replies, [])

    async def test_wrong_idle_or_cutoff_during_observation_sends_no_payload(self):
        for ack in (lambda *_: None, lambda a, cid: ToolIdle(self.continuation, cid, True),
                    lambda a, cid: ToolIdle(a, "wrong", True)):
            x = self.start()
            self.ack = ack
            with self.assertRaises(ValueError):
                await self.publish(x)
            self.assertEqual(self.capture.parts, [])

        def expires(attempt, cid):
            # The caller checks the original absolute deadline again once this
            # independent observer returns; an acknowledgement cannot renew it.
            self.loop.time = lambda: self.cutoff
            return self.exact_idle(attempt, cid)

        x = self.start()
        self.ack = expires
        with patch.object(self.loop, "time", self.loop.time):
            with self.assertRaises(ValueError):
                await self.publish(x)
        self.assertEqual(self.capture.parts, [])

    async def test_epoch_loss_before_result_is_latched(self):
        x = self.start()
        call = await self.publish(x)
        original, self.current = self.current, None
        with self.assertRaises(ValueError):
            self.result(x, call)
        self.current = original
        self.assertIsNone(self.result(x, call))  # later observation cannot revive a lost result

    async def test_invalid_principal_does_not_spend_and_original_malformed_result_does(self):
        x = self.start()
        with self.assertRaises(ValueError):
            await self.publish(x, request=replace(self.request, stream=True))
        call = await self.publish(x)
        self.assertIsNone(self.result(x, call, credential=bytes(32)))
        self.assertIsNone(self.result(x, call, continuation=self.attempt))

        async def foreign():
            return self.result(x, call)

        self.assertIsNone(await asyncio.to_thread(asyncio.run, foreign()))
        with self.assertRaises(ValueError):
            self.result(x, call, result={"role": "tool", "tool_call_id": "call_other", "content": "5"})
        self.assertIsNone(self.result(x, call))

    async def test_failed_public_write_never_leaves_admissible_client_stage(self):
        x = self.start()

        def disconnected():
            raise OSError

        self.capture.on_drain = disconnected
        with self.assertRaises(OSError):
            await self.publish(x)
        raw = json.loads(self.capture.parts[-1])
        ident = raw["choices"][0]["message"]["tool_calls"][0]["id"]
        self.assertIsNone(x.request_after_result(
            attempt=self.attempt, credential=self.credential, continuation=self.continuation,
            result={"role": "tool", "tool_call_id": ident, "content": "5"}))

    async def test_continuation_has_distinct_attempt_no_second_tool_and_length_is_distinct(self):
        for reason, completion, acceptable in [("tool_calls", "chatcmpl-new", False),
                                                ("stop", "chatcmpl-original", False),
                                                ("length", "chatcmpl-new", True)]:
            x = self.start()
            call = await self.publish(x)
            self.assertIsNotNone(self.result(x, call))
            body = _frame({"role": "assistant", "content": "A partial answer"}, reason, completion)
            with self.assertRaises(ValueError):
                x.accept_text(attempt=self.attempt, body=body)
            if acceptable:
                self.assertEqual(x.accept_text(attempt=self.continuation, body=body),
                                 ("length", "A partial answer"))
            else:
                with self.assertRaises(ValueError):
                    x.accept_text(attempt=self.continuation, body=body)

    async def test_original_gateway_request_response_and_writer_are_pinned_before_native(self):
        x = self.start()
        other_writer = _Capture()
        with self.assertRaises(ValueError):
            await self.publish(x, response=Response(other_writer, 1.0))
        with self.assertRaises(ValueError):
            await self.publish(x, request=replace(self.request))
        self.assertEqual(self.capture.parts, [])
        self.assertEqual(other_writer.parts, [])

        def swap_writer(attempt, cid):
            self.response.writer = other_writer
            return self.exact_idle(attempt, cid)

        self.ack = swap_writer
        with self.assertRaises(ValueError):
            await self.publish(x)
        self.assertEqual(self.capture.parts, [])
        self.assertEqual(other_writer.parts, [])

    async def test_client_one_shot_is_reserved_before_observer_reentry(self):
        x = self.start()
        call = await self.publish(x)
        entrants = []

        def reenter():
            self.on_observe = lambda: None
            entrants.append(self.result(x, call))

        self.on_observe = reenter
        self.assertIsNotNone(self.result(x, call))
        self.assertEqual(entrants, [None])
        self.assertIsNone(self.result(x, call))

    async def test_http_drain_cannot_renew_original_deadline(self):
        x = self.start()
        self.response.timeout = 60.0  # response's own deadline is later
        self.capture.block = asyncio.Event()

        def let_original_cutoff_fire():
            self.loop.time = lambda: self.cutoff
            # Avoid hanging even if original timeout ever stops wrapping
            # drain. Completion without its timeout would raise ValueError.
            self.loop.call_soon(self.capture.block.set)

        self.capture.on_drain = let_original_cutoff_fire
        with patch.object(self.loop, "time", self.loop.time):
            with self.assertRaises(TimeoutError):
                await self.publish(x)
        raw = json.loads(self.capture.parts[-1])
        ident = raw["choices"][0]["message"]["tool_calls"][0]["id"]
        self.assertIsNone(x.request_after_result(
            attempt=self.attempt, credential=self.credential, continuation=self.continuation,
            result={"role": "tool", "tool_call_id": ident, "content": "5"}))

    async def test_revoke_in_exact_idle_before_write_sends_nothing(self):
        x = self.start()

        def revoke(attempt, cid):
            self.granted = False
            return self.exact_idle(attempt, cid)

        self.ack = revoke
        with self.assertRaises(ValueError):
            await self.publish(x)
        self.assertEqual(self.capture.parts, [])
        self.granted = True
        with self.assertRaises(ValueError):
            await self.publish(x)

    async def test_revoked_client_cannot_resume_even_if_digest_later_available(self):
        x = self.start()
        call = await self.publish(x)
        self.granted = False
        self.assertIsNone(self.result(x, call, credential=bytes(32)))
        with self.assertRaises(ValueError):
            self.result(x, call)
        self.granted = True
        self.assertIsNone(self.result(x, call))

    async def test_revoke_during_gateway_drain_never_opens_client_stage(self):
        x = self.start()

        def revoke():
            self.granted = False

        self.capture.on_drain = revoke
        with self.assertRaises(ValueError):
            await self.publish(x)
        raw = json.loads(self.capture.parts[-1])
        ident = raw["choices"][0]["message"]["tool_calls"][0]["id"]
        self.granted = True
        self.assertIsNone(x.request_after_result(
            attempt=self.attempt, credential=self.credential, continuation=self.continuation,
            result={"role": "tool", "tool_call_id": ident, "content": "5"}))
