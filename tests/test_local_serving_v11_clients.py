"""Default: offline only. Optional loopback client fixtures never start a model."""
import asyncio
from contextlib import asynccontextmanager
import importlib.util
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

_src = Path(__file__).with_name("fixtures") / "local_api_clients.py"
_spec = importlib.util.spec_from_file_location("local_api_clients", _src)
clients = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(clients)

_MODEL = "df-" + "a" * 64
_ID = "chatcmpl-" + "e" * 32
_BASE = "http://127.0.0.1:12345/v1"


def encode(obj):
    return json.dumps(obj, ensure_ascii=False).encode()


def packet(content, reason, *, stream=True, ident=_ID, model=_MODEL, index=0, role="assistant"):
    row = {"index": index, "finish_reason": reason, "logprobs": None}
    if stream:
        row["delta"] = {} if content is None else {"content": content, "role": role}
    else:
        row["message"] = {"content": content, "role": role}
    return encode({"object": "chat.completion.chunk" if stream else "chat.completion",
                   "created": 1, "model": model, "id": ident, "choices": [row]})


def wire(*items):
    return b"".join(b"data: " + x + b"\n\n" for x in items)


def typed(reason="stop"):
    return [(_ID, 1, _MODEL, 0, None, "assistant", "Chào"), (_ID, 1, _MODEL, 0, reason, None, None)]


class ClientChecks(unittest.TestCase):
    def test_only_literal_loopback_and_bound_credential(self):
        for bad in ("https://127.0.0.1:1/v1", "http://localhost:1/v1",
                    _BASE + "?x=1", _BASE + "/", "http://127.0.0.1:70000/v1"):
            with self.assertRaises(ValueError):
                clients._target(bad, "c" * 64, _MODEL)
        with self.assertRaises(ValueError):
            clients._target(_BASE, "c" * 64 + "\n", _MODEL)

    def test_discovery_cannot_replace_the_expected_model(self):
        item = {"object": "model", "owned_by": "local", "id": _MODEL}
        for rows in ([], [item, item], [dict(item, id="df-" + "b" * 64)]):
            with self.assertRaises(ValueError):
                clients.discovery(encode({"data": rows, "object": "list"}), _MODEL)

    def test_json_stop_or_truncation_is_not_interchangeable(self):
        for reason, expected in (("stop", "PASS"), ("length", "TRUNCATED")):
            reply = packet("OK", reason, stream=False)
            self.assertEqual(clients.json_result(reply, _MODEL), expected)
        for wrong in (dict(model="other"), dict(index=False), dict(role="user")):
            with self.assertRaises(ValueError):
                clients.json_result(packet("OK", "stop", stream=False, **wrong), _MODEL)
        for content, reason in (("", "stop"), (" ", "stop"), ("OK", "unknown")):
            with self.assertRaises(ValueError):
                clients.json_result(packet(content, reason, stream=False), _MODEL)
        with self.assertRaises(ValueError):
            clients.json_result(b'{"id":0,' + reply[1:], _MODEL)

    def test_sdk_json_requires_completed_matching_text_only_wire(self):
        result = (_ID, 1, _MODEL, 0, "stop", "assistant", "Chào")
        plain = packet("Chào", "stop", stream=False)
        self.assertEqual(clients.sdk_json_result(plain, _MODEL, result, True), "PASS")
        polluted = json.loads(plain)
        polluted["choices"][0]["message"]["refusal"] = None
        for raw, typed_reply, eof in (
            (encode(polluted), result, True),
            (plain, (*result[:-1], "Khác"), True),
            (plain, result, False),
        ):
            with self.assertRaises(ValueError):
                clients.sdk_json_result(raw, _MODEL, typed_reply, eof)

    def test_stock_text_profile_does_not_admit_tool_requests_or_results(self):
        from dataforge_workbench.local_serving_v11 import server as _http

        base = {"model": _MODEL, "messages": [{"role": "user", "content": "fixture"}]}
        credential = b"fixture"
        self.assertEqual(_http._chat(encode(base), credential).messages, (("user", "fixture"),))
        # Inert examples of unsupported wire shapes. No tool is installed or run.
        tool = {"type": "function", "function": {"name": "fixture_add",
                                                 "parameters": {"type": "object"}}}
        result = {"role": "tool", "content": "7", "tool_call_id": "call_fixture"}
        for body in (dict(base, tools=[tool]), dict(base, messages=[result, *base["messages"]])):
            with self.assertRaises(ValueError):
                _http._chat(encode(body), credential)

    def test_stock_text_profile_rejects_non_chat_routes(self):
        from dataforge_workbench.local_serving_v11 import server as _http

        authority = "127.0.0.1:12345"
        key = "c" * 64
        for route in ("POST /v1/workspace/init", "POST /v1/train", "POST /mcp"):
            request = (f"{route} HTTP/1.1\r\nHost: {authority}\r\n"
                       f"Authorization: Bearer {key}\r\n\r\n").encode("ascii")
            with self.assertRaises(_http.Reject) as denied:
                _http._head(request, authority)
            self.assertEqual((denied.exception.status, denied.exception.code), (404, "unknown_route"))

    def test_fixture_tool_has_an_inert_client_only_round_trip(self):
        call = {"id": "call_fixture", "type": "function",
                "function": {"name": "fixture_add", "arguments": '{"left":2,"right":5}'}}
        client = clients.FixtureAdd()
        result = client.answer([call])

        def fixture_reply(tool_message):
            # A synthetic peer expects its own exact call result. This is not
            # a request to the LocalServer, an SDK, or a real model.
            if tool_message != {"role": "tool", "tool_call_id": call["id"], "content": "7"}:
                raise ValueError("Unmatched fixture tool result")
            return packet(tool_message["content"], "stop", stream=False)

        self.assertEqual(clients.json_result(fixture_reply(result), _MODEL), "PASS")
        with self.assertRaises(ValueError):
            fixture_reply(dict(result, tool_call_id="call_retired"))
        with self.assertRaises(ValueError):
            client.answer([call])

    def test_fixture_tool_rejects_other_names_and_non_exact_arguments(self):
        for name, arguments in (
            ("other", '{"left":2,"right":5}'),
            ("fixture_add", '{"left":true,"right":5}'),
            ("fixture_add", '{"left":2,"left":3,"right":5}'),
            ("fixture_add", '{"left":2,"right":5,"extra":0}'),
            ("fixture_add", '{"left":1001,"right":5}'),
        ):
            with self.assertRaises(ValueError):
                clients.FixtureAdd().answer([{"id": "call_fixture", "type": "function",
                                              "function": {"name": name, "arguments": arguments}}])

    def test_sse_same_wire_and_sdk(self):
        for reason, outcome in (("stop", "PASS"), ("length", "TRUNCATED")):
            raw = wire(packet("Chào", None), packet(None, reason), b"[DONE]")
            self.assertEqual(clients.stream_result(raw, _MODEL, typed(reason), True), outcome)
            for rows, eof in ((typed(reason), False), (typed(reason)[:-1], True),
                              (list(reversed(typed(reason))), True)):
                with self.assertRaises(ValueError):
                    clients.stream_result(raw, _MODEL, rows, eof)

    def test_sse_no_false_terminal(self):
        delta, stop, done = packet("Chào", None), packet(None, "stop"), b"[DONE]"
        for bad in (wire(packet("Chào", None, role="user"), stop, done),
                    wire(delta, stop), wire(delta, done), wire(delta, stop, stop, done),
                    wire(delta, stop, done, done), wire(delta, stop, done, delta),
                    wire(delta, stop, delta, done), wire(delta, b'{"error":{}}', done),
                    wire(delta, packet(None, "stop", ident="chatcmpl-" + "b" * 32), done),
                    wire(delta, stop, done)[:-1]):
            with self.assertRaises(ValueError):
                clients.stream_result(bad, _MODEL, typed(), True)

    def test_fake_curl_no_credential_in_argv_and_no_retry(self):
        key = "c" * 64
        page = encode({"object": "list", "data": [
            {"id": _MODEL, "object": "model", "owned_by": "local"}]})
        results = [SimpleNamespace(returncode=0, stdout=x + b"\n200 application/json 0 1")
                   for x in (page, packet("OK", "stop", stream=False))]
        with patch.object(clients.subprocess, "run", side_effect=results) as call:
            self.assertEqual(clients.curl_json(_BASE, key, _MODEL), "PASS")
            self.assertEqual(call.call_count, 2)
            for action, route in zip(call.call_args_list, ("/models", "/chat/completions")):
                args = action.args[0]
                self.assertEqual(args[-1], _BASE + route)
                self.assertNotIn(key, " ".join(args))
                self.assertIn(key.encode(), action.kwargs["input"])
                self.assertNotIn("--retry", args)
                self.assertEqual(args[args.index("--write-out") + 1].split(),
                                 ["%{response_code}", "%{content_type}",
                                  "%{num_redirects}", "%{num_connects}"])
        failed = SimpleNamespace(returncode=0, stdout=page + b"\n302 application/json 1 2")
        with patch.object(clients.subprocess, "run", return_value=failed) as call:
            with self.assertRaises(ValueError):
                clients.curl_json(_BASE, key, _MODEL)
            self.assertEqual(call.call_count, 1)


class InMemoryResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_json_and_sse_serialize_the_same_multilingual_text(self):
        from dataforge_workbench.local_serving_v11 import server as _http

        def response():
            buffer = io.BytesIO()
            reply = _http.Response(
                SimpleNamespace(write=buffer.write, drain=AsyncMock()), timeout=1,
            )
            reply.request_id, reply.created = _ID, 1
            return reply, buffer

        first, second = "Việt🙂\n", "hết"
        expected = first + second

        reply, buffer = response()
        await reply.completion(_http.Request(b"fixture", _MODEL), expected, "stop")
        header, delimiter, body = buffer.getvalue().partition(b"\r\n\r\n")
        self.assertEqual(delimiter, b"\r\n\r\n")
        self.assertIn(b"\r\nContent-Type: application/json\r\n", header + b"\r\n")
        self.assertGreater(len(body), len(body.decode("utf-8")))
        self.assertIn(f"\r\nContent-Length: {len(body)}\r\n".encode("ascii"), header + b"\r\n")
        json_typed = (_ID, 1, _MODEL, 0, "stop", "assistant", expected)
        self.assertEqual(clients.sdk_json_result(body, _MODEL, json_typed, True), "PASS")

        reply, buffer = response()
        request = _http.Request(b"fixture", _MODEL, stream=True)
        await reply.completion(request, first)
        await reply.completion(request, second)
        await reply.completion(request, None, "stop")
        header, delimiter, body = buffer.getvalue().partition(b"\r\n\r\n")
        self.assertEqual(delimiter, b"\r\n\r\n")
        self.assertIn(b"\r\nContent-Type: text/event-stream\r\n", header + b"\r\n")
        self.assertNotIn(b"\r\nContent-Length:", header)
        sse_typed = [
            (_ID, 1, _MODEL, 0, None, "assistant", first),
            (_ID, 1, _MODEL, 0, None, None, second),
            (_ID, 1, _MODEL, 0, "stop", None, None),
        ]
        self.assertEqual(clients.stream_result(body, _MODEL, sse_typed, True), "PASS")


@unittest.skipUnless(os.environ.get("DATAFORGE_V11_CLIENT_FIXTURES") == "1",
                     "opt in to real clients against a scripted owner")
class LocalClientFixtures(unittest.IsolatedAsyncioTestCase):
    """No GGUF or worker. Match service framing with actual client libraries."""

    @asynccontextmanager
    async def session(self):
        from test_local_serving_v11_http import LocalServer, _MODEL as expected, _Script

        script = _Script()
        script.queue = [("delta", "Xin "), ("delta", "chào!"), ("stop", "")]
        server = await LocalServer(script).start()
        try:
            yield server, script, expected
        finally:
            self.assertIs(await server.stop(), True)

    async def probe(self, client, server, key, expected):
        return await asyncio.wait_for(asyncio.to_thread(client, server.base_url, key, expected), 25)

    def assert_single_text_post(self, script):
        self.assertEqual(script.messages, [(("user", clients.FIXTURE),)])
        self.assertFalse(script.cancelled)

    async def exercise(self, client):
        async with self.session() as (server, script, expected):
            result = await self.probe(client, server, server.issue_key(), expected)
            self.assertEqual(result, "PASS")
            self.assert_single_text_post(script)

    async def test_curl_formatter_and_json(self):
        await self.exercise(clients.curl_json)

    async def test_official_sdk_json(self):
        await self.exercise(clients.sdk_json)

    async def test_official_sdk_sse(self):
        await self.exercise(clients.sdk_sse)

    async def test_sdk_rejects_complete_http_sse_missing_done(self):
        from dataforge_workbench.local_serving_v11 import server as _http

        send = _http.Response.send

        async def omit_done(response, status, payload, *, stream=False, done=False):
            return await send(response, status, payload, stream=stream,
                              done=done and not stream)

        async with self.session() as (server, script, expected):
            with (patch.object(_http.Response, "send", new=omit_done),
                  patch.object(clients, "stream_result", wraps=clients.stream_result) as check):
                with self.assertRaisesRegex(ValueError, "^Incomplete Local API evidence$"):
                    await self.probe(clients.sdk_sse, server, server.issue_key(), expected)
            self.assertEqual(check.call_count, 1)
            raw, model, received, eof = check.call_args.args
            self.assertEqual(model, expected)
            self.assertIs(eof, True)
            self.assertEqual(received[-1][4], "stop")
            self.assertNotIn(b"data: [DONE]", raw)
            self.assert_single_text_post(script)

    async def test_sdk_rejects_extra_null_refusal_in_completed_json(self):
        from dataforge_workbench.local_serving_v11 import server as _http

        send = _http.Response.send

        async def add_refusal(response, status, payload, *, stream=False, done=False):
            if not stream and payload.get("object") == "chat.completion":
                payload["choices"][0]["message"]["refusal"] = None
            return await send(response, status, payload, stream=stream, done=done)

        async with self.session() as (server, script, expected):
            with (patch.object(_http.Response, "send", new=add_refusal),
                  patch.object(clients, "sdk_json_result", wraps=clients.sdk_json_result) as check):
                with self.assertRaisesRegex(ValueError, "^Incomplete Local API evidence$"):
                    await self.probe(clients.sdk_json, server, server.issue_key(), expected)
            self.assertEqual(check.call_count, 1)
            raw, model, received, eof = check.call_args.args
            self.assertIs(eof, True)
            self.assertEqual(model, expected)
            self.assertEqual(received[2:], (expected, 0, "stop", "assistant", "Xin chào!"))
            message = json.loads(raw)["choices"][0]["message"]
            self.assertEqual(set(message), {"role", "content", "refusal"})
            self.assertIsNone(message["refusal"])
            self.assert_single_text_post(script)
