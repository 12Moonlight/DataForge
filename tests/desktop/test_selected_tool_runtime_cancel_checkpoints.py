"""No backend: isolate cancellation at each exact existing Owner boundary."""
import asyncio
import json
import os
import sys
import unittest
from unittest.mock import patch

import test_local_serving_v11_desktop_tool_session as fixtures
from dataforge_workbench.local_serving_v11 import desktop_tool_session as gateway
from dataforge_workbench.local_serving_v11._http import Request, Response
from dataforge_workbench.local_serving_v11._tool_provider import ToolIdle
from dataforge_workbench.local_serving_v11._tool_runtime import ToolAdmission
from dataforge_workbench.local_serving_v11._tool_wire import ToolDeclaration
from dataforge_workbench.local_serving_v11.owner import Attempt, Unavailable


class _Capture:
    def __init__(self):
        self.writes = []

    def write(self, data):
        self.writes.append(data)

    async def drain(self):
        pass


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64", "Linux fixture")
class NakedToolCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.cutoff = self.loop.time() + 8
        self.session, self.attachment, self.authority = await fixtures.ProfileToolScopeTests.scope(self)
        self.owner = self.session.owner
        self.ticket, credential = fixtures.ProfileToolScopeTests.enroll(self, self.session)
        self.attempt = Attempt(self.owner._binding)
        self.request = Request(credential, self.session.model_id, (("user", "fixture"),))
        self.writer = _Capture()
        self.response = Response(self.writer, 1)
        self.tool = ToolDeclaration("add", (("x", 0, 9),))

    async def observe_at(self, phase, *, expected_claim, expected_admit):
        markers, admits, probe = [], [], []
        prior = self.authority.on_tool_observation

        def observe():
            if (phase in ("before_claim", "after_claim") and not markers
                    and (self.owner._tool_hold is None) == (phase == "before_claim")):
                markers.append(phase)
                asyncio.current_task().cancel()
            return prior()

        def admit(attempt, profile, phase_arg, body, deadline):
            admits.append((attempt, profile, phase_arg, deadline))
            if phase == "during_admit":
                markers.append(phase)
                asyncio.current_task().cancel()
                return ToolAdmission(attempt, profile, phase_arg, body, deadline)
            return None

        async def never_probe(*args):
            probe.append(1)
            raise AssertionError("fixture must never enter a native probe")

        with patch.object(self.authority, "admit_tool", side_effect=admit):
            # Runtime captures the exact bound native callback at construction.
            runtime = gateway._open_selected_profile_runtime(
                self.attachment, epoch=self.attachment.epoch, ticket=self.ticket,
                profile=self.authority.profile, deadline=self.cutoff,
            )
            with patch.object(self.authority, "on_tool_observation", observe), patch.object(
                self.owner, "_claim_tool", wraps=self.owner._claim_tool,
            ) as claim, patch(
                "dataforge_workbench.local_serving_v11._tool_runtime.asyncio.to_thread",
                side_effect=never_probe,
            ), patch(
                "dataforge_workbench.local_serving_v11._tool_runtime.asyncio.open_connection",
                side_effect=AssertionError("no connection in this fixture"),
            ) as connect:
                task = asyncio.create_task(runtime.first(
                    request=self.request, response=self.response, attempt=self.attempt,
                    declaration=self.tool, max_tokens=8,
                ))
                try:
                    await task
                except asyncio.CancelledError:
                    outcome = "CancelledError"
                except Unavailable:
                    outcome = "Unavailable"
                else:
                    outcome = "returned"
                self.assertEqual(markers, [phase])
                self.assertEqual((outcome, claim.call_count, len(admits), len(probe), connect.call_count),
                                 ("CancelledError", expected_claim, expected_admit, 0, 0))
                self.assertEqual(self.writer.writes, [])
                self.assertIsNone(self.owner._tool_hold)
                host = self.owner._host
                self.assertIsNone(host._active)
                self.assertIsNone(host._task)
                self.assertIsNone(host._writer)
                self.assertIsNone(runtime._idle_receipt)
                # Once a real hold was entered, the load is not claimed
                # quiescent or reusable. A pre-claim cancel touched neither.
                self.assertEqual(host._ready, not expected_claim)
                self.assertEqual(self.attempt in self.owner._tool_attempts, bool(expected_claim))

    async def test_before_claim(self):
        await self.observe_at("before_claim", expected_claim=0, expected_admit=0)

    async def test_after_claim_before_admit(self):
        await self.observe_at("after_claim", expected_claim=1, expected_admit=0)

    async def test_inside_already_entered_admit(self):
        await self.observe_at("during_admit", expected_claim=1, expected_admit=1)

    @unittest.skipUnless(hasattr(asyncio, "eager_task_factory"), "eager task fixture")
    async def test_rejected_eager_next_does_not_clear_exact_first_phase_idle_receipt(self):
        runtime = gateway._open_selected_profile_runtime(
            self.attachment, epoch=self.attachment.epoch, ticket=self.ticket,
            profile=self.authority.profile, deadline=self.cutoff,
        )
        nested = []
        native_id = "native-fixture-first"
        first = ToolIdle(self.attempt, native_id, True)
        body = json.dumps({
            "id": native_id, "model": self.authority.profile.upstream_model,
            "object": "chat.completion", "created": 10, "choices": [{
                "index": 0, "finish_reason": "tool_calls", "message": {
                    "role": "assistant", "content": "", "tool_calls": [{
                        "id": "fixture_native_add", "type": "function",
                        "function": {"name": "add", "arguments": '{"x":2}'},
                    }],
                },
            }],
        }).encode("ascii")

        async def only_fixture_reply(current, attempt, body_arg, phase, credential):
            self.assertIs(current, runtime)
            self.assertIs(attempt, self.attempt)
            self.assertEqual(phase, "call")
            current._idle_receipt = first
            return body  # synthetic bytes only; use the real publish path

        def reenter():
            if runtime._idle_receipt is first and not nested:
                nested.append(asyncio.create_task(runtime.next(
                    attempt=Attempt(self.owner._binding), credential=bytes(32), result=None,
                    continuation=Attempt(self.owner._binding),
                )))
                self.assertTrue(nested[0].done())

        original_factory = self.loop.get_task_factory()
        self.loop.set_task_factory(asyncio.eager_task_factory)
        try:
            with patch.object(self.authority, "on_tool_observation", reenter), patch.object(
                type(runtime), "_exchange_native", new=only_fixture_reply,
            ), patch(
                "dataforge_workbench.local_serving_v11._tool_runtime.asyncio.open_connection",
                side_effect=AssertionError("no connection in this fixture"),
            ) as connect:
                call = await runtime.first(request=self.request, response=self.response,
                                           attempt=self.attempt, declaration=self.tool, max_tokens=8)
                connect.assert_not_called()
        finally:
            self.loop.set_task_factory(original_factory)
        [rejected] = nested
        self.assertIsNone(rejected.result())
        self.assertEqual(call.name, "add")
        self.assertEqual(len(self.writer.writes), 2)
        self.assertIsNone(runtime._idle_receipt)
