"""Private verification binding only; no signer key, native worker or HTTP."""
import asyncio
from dataclasses import replace
from hashlib import sha256
import unittest

from dataforge_workbench.local_serving_v11 import _tool_policy_binding as T
from dataforge_workbench.local_serving_v11._tool_policy_manifest import _PolicyScope, _expected_bytes
from dataforge_workbench.local_serving_v11._tool_provider import ToolProfile
from dataforge_workbench.local_serving_v11._tool_wire import ToolDeclaration
from dataforge_workbench.local_serving_v11.entrypoint import review_plan
from dataforge_workbench.local_serving_v11.linux_host import LinuxHost, Receipt
from dataforge_workbench.local_serving_v11.owner import Attempt, Binding, Owner


_SIGNATURE = b"controlled-test-result-not-a-signature"


class _VerifierFixture(T._InstalledToolPolicyAuthority):
    def __init__(self):
        self.signer = object()
        self.requests = []
        self.receive = None

    def _tool_policy_signer(self):
        return self.signer

    async def _verify_selected_tool_policy(self, check):
        self.requests.append(check)
        if self.receive is not None:
            return await self.receive(check)
        return T._ToolPolicyVerification(check, self.signer)


class ToolPolicyBindingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.plan = review_plan(config_sha256="a" * 64)
        self.binding = Binding(object(), object(), object(), object(), 1)
        self.authority = _VerifierFixture()
        self.host = LinuxHost()
        self.host._loop, self.host._binding, self.host._plan = self.loop, self.binding, self.plan
        self.host._ready, self.host._pins, self.host._authority = True, object(), self.authority
        self.receipt = self.host._receipt = Receipt(
            1, 2, 12345, 3, "/unused.gguf", "synthetic", "b" * 64, 4, 1)
        self.owner = Owner(self.binding, self.plan, self.host)
        self.attempt = Attempt(self.binding)
        self.profile = ToolProfile(
            self.binding, self.plan, self.receipt.loaded_at, self.receipt.receipt_sha256,
            "d" * 64, "synthetic")
        self.decl = ToolDeclaration("add", (("x", 0, 9), ("y", 0, 9)))
        self.scope = _PolicyScope(
            self.owner, self.host, self.receipt, self.authority, self.host._pins, self.profile,
            self.attempt, self.decl, "e" * 40, self.loop, self.loop.time() + 8.0)
        self.message = _expected_bytes(self.scope)
        self.gate = T._ToolPolicyBinding(self.scope)

    def observe(self, gate=None, *, message=None, signature=_SIGNATURE, owner=None, attempt=None):
        return (self.gate if gate is None else gate).verify(
            self.message if message is None else message, signature,
            owner=self.owner if owner is None else owner,
            attempt=self.attempt if attempt is None else attempt,
        )

    async def test_only_exact_scoped_observation_once_without_attempt_admission(self):
        observed = await self.observe()
        self.assertIs(type(observed), T._ObservedToolPolicy)
        self.assertIs(observed._scope, self.scope)
        self.assertIs(observed._signer, self.authority.signer)
        self.assertEqual(observed._message_sha256, sha256(self.message).hexdigest())
        [request] = self.authority.requests
        self.assertIs(request.message, self.message)
        self.assertIs(request.signature, _SIGNATURE)
        self.assertIs(request.signer, self.authority.signer)
        self.assertEqual(request.cutoff, self.scope.cutoff)
        self.assertIsNone(await self.observe())
        self.assertIsNone(self.host._active)
        self.assertIsNone(self.host._native)

    async def test_no_provider_and_duck_typed_same_methods_are_not_a_verifier(self):
        self.assertIsNone(await self.observe(T._ToolPolicyBinding()))
        self.assertEqual(self.authority.requests, [])

        class Duck:
            _tool_policy_signer = self.authority._tool_policy_signer
            _verify_selected_tool_policy = self.authority._verify_selected_tool_policy

        self.host._authority = duck = Duck()
        self.assertIsNone(await self.observe(T._ToolPolicyBinding(replace(self.scope, authority=duck))))
        self.assertEqual(self.authority.requests, [])

    async def test_invalid_message_or_signature_never_reaches_the_authority(self):
        for message, signature in ((None, _SIGNATURE), (self.message + b"\n", _SIGNATURE),
                                   (b"", _SIGNATURE), (self.message, b""), (self.message, b"s" * 16385),
                                   (self.message, bytearray(_SIGNATURE))):
            with self.subTest(message=type(message), signature_len=len(signature)):
                gate = T._ToolPolicyBinding(self.scope)
                self.assertIsNone(await gate.verify(message, signature, owner=self.owner, attempt=self.attempt))
                self.assertIsNone(await self.observe(gate))  # invalid attempt was spent
        self.assertEqual(self.authority.requests, [])

    async def test_original_owner_attempt_and_loop_are_required_before_consume(self):
        self.assertIsNone(await self.observe(owner=Owner(self.binding, self.plan, self.host)))
        self.assertIsNone(await self.observe(attempt=Attempt(self.binding)))

        async def outside():
            return await self.observe()

        self.assertIsNone(await asyncio.to_thread(lambda: asyncio.run(outside())))
        self.assertEqual(self.authority.requests, [])
        self.assertIs(type(await self.observe()), T._ObservedToolPolicy)

    async def test_boolean_or_recreated_request_or_different_signer_never_observed(self):
        async def truth(check):
            return True

        async def recreated(check):
            return T._ToolPolicyVerification(replace(check), check.signer)

        async def wrong_key(check):
            return T._ToolPolicyVerification(check, object())

        for reply in (truth, recreated, wrong_key):
            with self.subTest(reply=reply.__name__):
                self.authority.receive = reply
                self.assertIsNone(await self.observe(T._ToolPolicyBinding(self.scope)))

    async def test_reentrancy_spent_and_original_scope_must_still_be_current_after_yield(self):
        entered = []

        async def swapped(check):
            entered.append(await self.observe())
            await asyncio.sleep(0)
            self.host._receipt = replace(self.receipt)
            self.assertEqual(self.host._receipt, self.receipt)
            return T._ToolPolicyVerification(check, check.signer)

        self.authority.receive = swapped
        self.assertIsNone(await self.observe())
        self.assertEqual(entered, [None])
        self.assertEqual(len(self.authority.requests), 1)

    async def test_same_result_cannot_survive_signer_rotation_or_owner_close(self):
        original_signer = self.authority.signer

        async def rotate(check):
            self.authority.signer = object()
            return T._ToolPolicyVerification(check, original_signer)

        self.authority.receive = rotate
        self.assertIsNone(await self.observe())
        self.authority.signer = original_signer

        async def close_owner(check):
            self.owner._closing = True
            return T._ToolPolicyVerification(check, original_signer)

        self.authority.receive = close_owner
        self.assertIsNone(await self.observe(T._ToolPolicyBinding(self.scope)))

    async def test_original_cutoff_cancels_wait_without_retry_or_late_accept(self):
        cutoff = self.loop.time() + .05
        gate = T._ToolPolicyBinding(replace(self.scope, cutoff=cutoff))
        cancelled = asyncio.Event()

        async def withheld(check):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                return T._ToolPolicyVerification(check, check.signer)

        self.authority.receive = withheld
        self.assertIsNone(await self.observe(gate))
        await asyncio.wait_for(cancelled.wait(), 2)
        await asyncio.sleep(0)
        self.assertEqual(self.authority.requests[0].cutoff, cutoff)
        self.assertIsNone(gate._verifier_task)
        self.assertIsNone(await self.observe(gate))

    async def test_inline_uncancel_regression_never_returns_an_observation(self):
        entered = asyncio.Event()

        async def clears_its_cancellation(check):
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                asyncio.current_task().uncancel()
                return T._ToolPolicyVerification(check, check.signer)

        self.authority.receive = clears_its_cancellation
        caller = asyncio.create_task(self.observe())
        await asyncio.wait_for(entered.wait(), 2)
        caller.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await caller

    async def test_adapter_uncancel_cannot_clear_owner_cancellation_or_return_late_proof(self):
        entered, cancelled, let_reply = asyncio.Event(), asyncio.Event(), asyncio.Event()
        verifying = []

        async def fake_sign(check):
            verifying.append(asyncio.current_task())
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                asyncio.current_task().uncancel()  # can only clear its own cancellation
                cancelled.set()
                await let_reply.wait()
                return T._ToolPolicyVerification(check, check.signer)

        self.authority.receive = fake_sign
        task = asyncio.create_task(self.observe())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            [child] = verifying
            self.assertIsNot(child, task)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(cancelled.wait(), 2)
            self.assertIs(self.gate._verifier_task, child)
            self.assertFalse(child.done())
            self.assertIsNone(await self.observe())
            let_reply.set()
            proof = await asyncio.wait_for(child, 2)
            self.assertIs(type(proof), T._ToolPolicyVerification)
            await asyncio.sleep(0)
            self.assertIsNone(self.gate._verifier_task)
            self.assertIsNone(await self.observe())
            self.assertIsNone(self.host._active)
        finally:
            let_reply.set()

    async def test_late_verifier_error_is_retrieved_and_only_releases_tracking(self):
        entered, cancelled, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
        loop_errors = []
        previous = self.loop.get_exception_handler()
        self.loop.set_exception_handler(lambda loop, facts: loop_errors.append(facts))

        async def fake_sign(check):
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                asyncio.current_task().uncancel()
                cancelled.set()
                await finish.wait()
                raise OSError("fixture failed after cancellation")

        self.authority.receive = fake_sign
        caller = asyncio.create_task(self.observe())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            self.assertIsNotNone(self.gate._verifier_task)
            caller.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await caller
            await asyncio.wait_for(cancelled.wait(), 2)
            finish.set()
            for _ in range(4):
                await asyncio.sleep(0)
            self.assertIsNone(self.gate._verifier_task)
            self.assertEqual(loop_errors, [])
            self.assertIsNone(await self.observe())
        finally:
            finish.set()
            self.loop.set_exception_handler(previous)
