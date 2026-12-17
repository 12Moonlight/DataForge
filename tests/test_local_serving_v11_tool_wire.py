"""Tool contract regression; production remains text-only."""
import asyncio
import json
import os
import unittest

from dataforge_workbench.local_serving_v11._tool_wire import PendingToolResult, ToolDeclaration
from dataforge_workbench.local_serving_v11.owner import Attempt, Binding
import test_local_serving_v11_http as http


def declaration():
    return [{"type": "function", "function": {"name": "fixture_add", "strict": True,
             "parameters": {"type": "object", "additionalProperties": False,
                            "properties": {"left": {"type": "integer", "minimum": 0, "maximum": 8},
                                           "right": {"type": "integer", "minimum": 0, "maximum": 8}},
                            "required": ["left", "right"]}}}]


def call(name="fixture_add", args='{"left":2,"right":5}', ident="call_fixture"):
    return [{"id": ident, "type": "function", "function": {"name": name, "arguments": args}}]


_KNOWN_RESULT = {"role": "tool", "tool_call_id": "call_fixture", "content": "7"}


class ToolWireTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.attempt = Attempt(Binding(object(), object(), object(), object(), 1))
        self.key = b"f" * 32

    def gate(self):
        return PendingToolResult(ToolDeclaration.from_wire(declaration()), call(),
                                 attempt=self.attempt, credential=self.key)

    async def test_structured_call_and_result_are_inert_bound_and_one_shot(self):
        gate = self.gate()
        self.assertEqual(gate.call.wire(), call()[0])
        with self.assertRaises(AttributeError):
            gate.call = ToolDeclaration.from_wire(declaration()).decode_call(call(ident="call_other"))
        self.assertEqual(gate.call.call_id, "call_fixture")
        for attempt, key in ((Attempt(self.attempt.binding), self.key),
                             (self.attempt, b"g" * 32)):
            self.assertIsNone(gate.take(attempt=attempt, credential=key, result=_KNOWN_RESULT))
        self.assertEqual(gate.take(attempt=self.attempt, credential=self.key, result=_KNOWN_RESULT), "7")
        self.assertIsNone(gate.take(attempt=self.attempt, credential=self.key, result=_KNOWN_RESULT))

    async def test_same_binding_on_foreign_loop_cannot_consume_result(self):
        gate = self.gate()

        async def foreign_loop():
            return gate.take(attempt=self.attempt, credential=self.key, result=_KNOWN_RESULT)

        self.assertIsNone(await asyncio.to_thread(lambda: asyncio.run(foreign_loop())))
        self.assertEqual(gate.take(attempt=self.attempt, credential=self.key, result=_KNOWN_RESULT), "7")

    async def test_malformed_or_unknown_result_spends_original_gate(self):
        class LooseText(str):
            pass

        for result in (dict(_KNOWN_RESULT, tool_call_id="call_retired"),
                       dict(_KNOWN_RESULT, tool_call_id=LooseText("call_fixture")),
                       dict(_KNOWN_RESULT, role="assistant"),
                       dict(_KNOWN_RESULT, role=LooseText("tool")),
                       dict(_KNOWN_RESULT, content="x" * 4097),
                       dict(_KNOWN_RESULT, content="é" * 2049)):
            gate = self.gate()
            with self.assertRaises(ValueError):
                gate.take(attempt=self.attempt, credential=self.key, result=result)
            self.assertIsNone(gate.take(attempt=self.attempt, credential=self.key, result=_KNOWN_RESULT))

    def test_bad_call_metadata_or_arguments_never_become_a_tool(self):
        declared = ToolDeclaration.from_wire(declaration())
        for bad in (call(name="other"), call(ident="different-format"), call() * 2,
                    call(args='{"left":true,"right":5}'), call(args='{"left":9,"right":5}'),
                    call(args='{"left":2,"left":3,"right":5}'),
                    call(args='{"left":2,"right":5,"extra":0}'), '{"tool_calls":[]}'):
            with self.subTest(shape=type(bad).__name__), self.assertRaises(ValueError):
                declared.decode_call(bad)


@unittest.skipUnless(os.environ.get("DATAFORGE_V11_LOOPBACK_TESTS") == "1", "opt-in loopback only")
class ToolHttpBoundaryTests(unittest.IsolatedAsyncioTestCase):
    # Reuse the existing authenticated loopback server and scripted Owner
    # without inheriting (and rediscovering) the full HTTP test suite.
    asyncSetUp = http.HTTPTests.asyncSetUp
    asyncTearDown = http.HTTPTests.asyncTearDown
    open = http.HTTPTests.open
    request = http.HTTPTests.request

    async def test_well_formed_tool_offer_cannot_activate_stock_runtime(self):
        body = dict(http._CHAT, tools=declaration())
        rejected = json.loads(await self.request(body, key="b" * 64, status=401))
        self.assertEqual(rejected["error"]["code"], "invalid_api_key")
        for stream in (False, True):
            rejected = json.loads(await self.request(dict(body, stream=stream), status=400))
            self.assertEqual(rejected["error"]["code"], "tool_calls_unavailable")
        self.assertFalse(self.owner.handles)
        self.assertFalse(self.owner.cancelled)
        self.owner.queue = [("delta", "fixture"), ("stop", "")]
        accepted = json.loads(await self.request(http._CHAT))
        self.assertEqual(accepted["model"], http._MODEL)
        self.assertEqual(accepted["choices"][0]["finish_reason"], "stop")
        self.assertEqual(len(self.owner.handles), 1)

    async def test_malformed_declarations_and_unenrolled_result_replays_stop_before_owner(self):
        bad_declaration = declaration()
        bad_declaration[0]["function"]["parameters"]["additionalProperties"] = True
        replay = dict(http._CHAT, messages=[_KNOWN_RESULT, *http._CHAT["messages"]])
        for bad in (dict(http._CHAT, tools=[]), dict(http._CHAT, tools=bad_declaration),
                    dict(http._CHAT, tools=declaration() * 2), replay, replay):
            rejected = json.loads(await self.request(bad, status=400))
            self.assertEqual(rejected["error"]["code"], "invalid_request")
        self.assertFalse(self.owner.handles)
        self.assertFalse(self.owner.cancelled)
