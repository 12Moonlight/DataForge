"""Inert integration: a real ToolExchange over fictional in-memory observations only."""
import asyncio
from dataclasses import replace
from hashlib import sha256
import importlib
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11._http import Request, Response
from dataforge_workbench.local_serving_v11._tool_provider import (
    ToolExchange, ToolIdle, ToolLoad, ToolProfile, _COMMIT,
)
from dataforge_workbench.local_serving_v11._tool_wire import ToolDeclaration
from dataforge_workbench.local_serving_v11.owner import Attempt, Binding, Observation, Plan


def _json(value):
    return json.dumps(value, ensure_ascii=True).encode("ascii")


class _Capture:
    def __init__(self):
        self.pieces = []

    def write(self, value):
        self.pieces.append(value)

    async def drain(self):
        pass


class PrivateToolTrialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scripts = Path(__file__).resolve().parents[2] / "apps" / "desktop" / "scripts"
        self.enterContext(patch.object(sys, "path", [str(scripts), *sys.path]))

        def forbidden(*args, **kwargs):
            self.fail("an offline evidence test must not start a process or connection")

        self.enterContext(patch.object(asyncio, "open_connection", side_effect=forbidden))
        self.enterContext(patch.object(asyncio, "create_subprocess_exec", side_effect=forbidden))
        self.enterContext(patch.object(subprocess, "Popen", side_effect=forbidden))
        self.module = importlib.import_module("check_private_tool_trial")
        self.scope = dict(run_id="offline-fixture", client_instance="client-scope",
                          listener_id="listener-front", generation=7, attempt_id="text-probe")
        self.plan = dict(issued_port=39407, model_sha256="c" * 64, client_image_sha256="b" * 64,
                         profile_sha256="a" * 64, cutoff_ns=90)
        ap = dict(owner_instance="owner-fixture", worker_instance="worker-fixture",
                  runtime_executable_sha256="d" * 64, effective_config_sha256="e" * 64,
                  effective_tool_template_sha256="f" * 64)
        first = self.module.ApprovedFirstPost(**self.scope, **self.plan, **ap,
                                             selected_tool_profile_approved=True)
        self.approved = self.module.ApprovedToolTrial(
            first_post=first, network_scope="net-test", worker_listener_id="listener-worker",
            worker_port=39408, call_attempt_id="call-review", continuation_attempt_id="next-review",
            selected_policy_sha256="1" * 64, chat_template_sha256="2" * 64, private_trial_approved=True)
        self.selected = dict(**ap, model_sha256=first.model_sha256)
        self.model = "df-" + first.model_sha256
        self.front = f"http://127.0.0.1:{first.issued_port}/v1"
        self.worker = "http://127.0.0.1:39408/v1"
        network = dict(observed_from_ns=1, observed_through_ns=60, blocked_non_loopback=True,
                       non_loopback_attempts=0, complete=True, client_tree_covered=True,
                       host_runtime_tree_covered=True)
        self.text = {
            "schema": "dataforge.hermes-offline-receipt.v1",
            "plan": {"scope": self.scope.copy(), **self.plan},
            "effective": dict(scope=self.scope.copy(), basis="request_runtime_observation",
                              version="v1.0.4", upstream_commit="3158e0779add50282a6fa69e16e4eb2a26a9a623",
                              client_image_sha256=first.client_image_sha256, profile_sha256=first.profile_sha256,
                              observed_ns=25, base_url=self.front, model_id=self.model, provider="custom",
                              api_mode="chat_completions", streaming=False, fallback_count=0,
                              isolated_overrides=True, same_route_through_exit=True),
            "command": dict(scope=self.scope.copy(), started_ns=20, finished_ns=60, outcome="exited",
                            exit_code=0, synthetic_text_only=True),
            "dispatch": dict(scope=self.scope.copy(), dispatch_id="post-text", at_ns=31,
                             method="POST", path="/v1/chat/completions",
                             single_chat_dispatch=True, client_binding_verified=True),
            "network": dict(scope=self.scope.copy(), **network),
            "text": dict(scope=self.scope.copy(), dispatch_id="post-text", started_ns=22, finished_ns=50,
                         discovery_model_id=self.model, response_model_id=self.model, desktop_chat_closed=True,
                         observed_loaded_model_sha256=first.model_sha256, reply_nonempty=True, terminal="stop"),
        }
        self.first_host = dict(schema="dataforge.hermes-first-post-binding.v1", scope=self.scope.copy(),
                               dispatch_id="post-text", basis="trusted_native_observation", admitted_ns=32,
                               tool_policy_observed_ns=29, stable_through_ns=60, selected=self.selected.copy(),
                               selected_policy_continuous=True, observed_policy="bounded_one_integer_client_only",
                               request_authenticated=True, request_tools_present=False)
        selection = dict(self.selected, selected_policy_sha256=self.approved.selected_policy_sha256,
                         chat_template_sha256=self.approved.chat_template_sha256)

        def phase(attempt, dispatch, route, admit, idle, finish, terminal):
            return dict(attempt_id=attempt, dispatch_id=dispatch, route_observed_ns=route,
                        admitted_ns=admit, idle_ns=idle, finished_ns=finish, terminal=terminal,
                        request_scope_verified=True, native_idle_exact=True, exact_body_admitted=True,
                        route_basis="trusted_effective_request_observation", selected=selection.copy(), effective_base_url=self.front, worker_base_url=self.worker,
                        worker_listener_id="listener-worker", network_scope="net-test",
                        effective_fallback_count=0, response_model_id=self.model)

        self.witness = dict(
            schema="dataforge.private-tool-trial-receipt.v1", scope=self.scope.copy(),
            parent_dispatch_id="post-text",
            command=dict(started_ns=61, finished_ns=88, outcome="exited", exit_code=0),
            continuity=dict(basis="trusted_native_observation", observed_from_ns=28,
                            observed_through_ns=88, selected=selection.copy(), selection_continuous=True,
                            same_original_owner_loop=True, policy_signature_verified=True),
            network=dict(network, scope="net-test", observed_from_ns=61, observed_through_ns=88),
            call=dict(phase=phase("call-review", "post-call", 62, 63, 65, 66, "tool_calls"),
                      call_id="fictional-call"),
            result=dict(attempt_id="call-review", call_id="fictional-call", accepted_ns=69,
                        caller_and_credential_match=True, client_result_consumed_once=True,
                        server_tool_executed=False),
            continuation=dict(phase=phase("next-review", "post-next", 70, 71, 73, 74, "stop"),
                              consumed_call_id="fictional-call", normal_text=True),
        )

    def outcome(self, **changes):
        return self.module.verify_tool_trial(**dict(
            dict(approved=self.approved, text_receipt=_json(self.text),
                 first_host_witness=_json(self.first_host), tool_witness=_json(self.witness)), **changes))

    def test_approval_is_separate_and_false_is_default(self):
        denied = replace(self.approved, private_trial_approved=False)
        self.assertEqual(self.outcome(approved=denied)["reason"], "private_tool_trial_not_approved")
        first = replace(self.approved.first_post, selected_tool_profile_approved=False)
        self.assertEqual(self.outcome(approved=replace(self.approved, first_post=first))["status"], "HOLD")
        self.assertEqual(self.outcome(approved=None)["status"], "HOLD")

    def test_history_scope_and_all_pins_cannot_be_rebased_after_text(self):
        for field in self.witness["continuation"]["phase"]["selected"]:
            with self.subTest(field=field):
                selected = self.witness["continuation"]["phase"]["selected"]
                old = selected[field]
                selected[field] = "worker-elsewhere" if field == "worker_instance" else (
                    "owner-elsewhere" if field == "owner_instance" else "9" * 64)
                self.assertEqual(self.outcome()["status"], "REJECT")
                selected[field] = old
        self.witness["scope"]["generation"] += 1
        self.assertEqual(self.outcome()["status"], "REJECT")

    def test_caller_result_scope_monotonic_window_and_attempts(self):
        checks = [(self.witness["continuation"]["phase"], "attempt_id", "call-review"),
                  (self.witness["continuation"]["phase"], "dispatch_id", "post-call"),
                  (self.witness["result"], "call_id", "another-call"),
                  (self.witness["result"], "accepted_ns", 70),
                  (self.witness["result"], "accepted_ns", 66),
                  (self.witness["command"], "finished_ns", 90),
                  (self.witness["result"], "client_result_consumed_once", False),
                  (self.witness["result"], "caller_and_credential_match", False),
                  (self.witness["result"], "server_tool_executed", True),
                  (self.witness["call"]["phase"], "exact_body_admitted", False)]
        for obj, key, value in checks:
            with self.subTest(key=key, value=value):
                old = obj[key]
                obj[key] = value
                self.assertEqual(self.outcome()["status"], "REJECT")
                obj[key] = old

    def test_loopback_scope_and_entire_command_require_positive_witnesses(self):
        checks = [
            (self.witness["network"], "non_loopback_attempts", 1, "REJECT"),
            (self.witness["network"], "observed_through_ns", 87, "HOLD"),
            (self.witness["network"], "host_runtime_tree_covered", None, "HOLD"),
            (self.witness["continuity"], "observed_from_ns", 30, "HOLD"),
            (self.witness["continuity"], "policy_signature_verified", None, "HOLD"),
            (self.witness["call"]["phase"], "worker_base_url", self.front, "REJECT"),
            (self.witness["call"]["phase"], "effective_base_url", "http://localhost:39407/v1", "REJECT"),
            (self.witness["call"]["phase"], "network_scope", "other-net", "REJECT"),
            (self.witness["call"]["phase"], "route_basis", "declared_profile", "HOLD"),
            (self.witness["call"]["phase"], "effective_fallback_count", 1, "REJECT"),
            (self.witness["call"]["phase"], "effective_fallback_count", None, "HOLD"),
            (self.witness["continuation"]["phase"], "native_idle_exact", None, "HOLD"),
            (self.witness["continuation"]["phase"], "response_model_id", "other-model", "REJECT"),
        ]
        for obj, key, value, status in checks:
            with self.subTest(key=key, status=status):
                old = obj[key]
                obj[key] = value
                self.assertEqual(self.outcome()["status"], status)
                obj[key] = old

    def test_prior_text_cannot_be_replaced_with_known_fallback(self):
        self.text["effective"]["fallback_count"] = 1
        self.assertEqual(self.outcome()["reason"], "first_text_binding_not_established")
        self.assertEqual(self.outcome()["status"], "REJECT")

    def test_parser_keeps_diagnostics_inert(self):
        canary = b"PRIVATE-MUST-NOT-LOG"
        for malformed in (b'{"schema":"fake","schema":"duplicate"}', b" " * 8193, canary,
                          _json(dict(self.witness, api_key=canary.decode("ascii")))):
            outcome = self.outcome(tool_witness=malformed)
            self.assertNotIn(canary, _json(outcome))
            self.assertEqual(outcome["status"], "REJECT")

    async def test_native_provider_fixture_pair_correlates_once_without_any_tool_execution(self):
        binding = Binding(object(), object(), object(), object(), self.scope["generation"])
        plan = Plan(model_sha256=self.approved.first_post.model_sha256, model_bytes=31,
                    template_sha256=self.approved.chat_template_sha256, template_bytes=13,
                    tokenizer_source="3" * 40, revision="4" * 40, quant="Q4_K_M",
                    runtime_build="b13171", runtime_commit=_COMMIT, archive_sha256="5" * 64,
                    manifest_members=19, manifest_sha256="6" * 64,
                    executable_sha256=self.approved.first_post.runtime_executable_sha256,
                    config_sha256=self.approved.first_post.effective_config_sha256, platform="linux",
                    arch="x86_64", adapter="none", backend="cpu", context=512, threads=2, slots=1,
                    gpu_layers=0, bind="127.0.0.1", offline=True)
        profile = ToolProfile(binding, plan, 1, "7" * 64, self.approved.first_post.effective_tool_template_sha256,
                              "fixture-worker")
        load = ToolLoad(Observation(binding, replace(plan), profile.receipt_sha256, 1, True,
                                    binding.process, binding.process, True, True), profile.tool_template_sha256)
        approvals = []
        credential = bytes(range(32))
        call_attempt, next_attempt = Attempt(binding), Attempt(binding)
        capture = _Capture()
        response = Response(capture, 1.0)
        request = Request(credential, self.model, (("user", "fixture only"),))

        def idle(attempt, generation):
            approvals.append((attempt, generation))
            return ToolIdle(attempt, generation, True)

        def native(message, reason, ident):
            return _json(dict(id=ident, model=profile.upstream_model, object="chat.completion", created=1,
                              choices=[dict(index=0, finish_reason=reason, message=message)]))

        bridge = ToolExchange(profile=profile, observation=lambda b: load if b is binding else None,
                              idle=idle, authorized=lambda key: key == credential, attempt=call_attempt,
                              credential=credential, declaration=ToolDeclaration("add", (("x", 0, 9),)),
                              deadline=asyncio.get_running_loop().time() + 5)
        self.assertEqual(json.loads(bridge.request_call(
            request=request, response=response, max_tokens=9))["tool_choice"], "required")
        call = await bridge.publish_call(
            request=request, response=response,
            body=native(dict(role="assistant", content="", tool_calls=[dict(
                id="original-worker-call", type="function", function=dict(name="add", arguments='{"x":2}'))]),
                "tool_calls", "fixture-native-call"))
        wire_result = {"role": "tool", "tool_call_id": call.call_id, "content": "3"}
        self.assertIsNone(bridge.request_after_result(attempt=next_attempt, credential=credential,
                                                      result=wire_result, continuation=next_attempt))
        admitted = bridge.request_after_result(attempt=call_attempt, credential=credential,
                                                result=wire_result, continuation=next_attempt)
        self.assertEqual(json.loads(admitted)["tool_choice"], "none")
        self.assertIsNone(bridge.request_after_result(attempt=call_attempt, credential=credential,
                                                      result=wire_result, continuation=next_attempt))
        self.assertEqual(bridge.accept_text(attempt=next_attempt, body=native(
            dict(role="assistant", content="fixture final"), "stop", "fixture-native-next")), ("stop", "fixture final"))
        self.assertEqual(approvals, [(call_attempt, "fixture-native-call"), (next_attempt, "fixture-native-next")])
        # Correlate the actual in-memory call with its consumed result through an
        # opaque fixture alias. No raw call/result data is given to the verifier.
        alias = "fixture-" + sha256(call.call_id.encode("ascii")).hexdigest()[:24]
        self.witness["call"]["call_id"] = self.witness["result"]["call_id"] = alias
        self.witness["continuation"]["consumed_call_id"] = alias
        # Native admission, route and egress witnesses are still synthetic;
        # ToolExchange's in-memory transitions do not create those observations.
        self.assertEqual(self.outcome(), dict(status="CONSISTENT", reason="bounded_tool_trial_receipts_agree",
                                               execution_by_verifier="NOT_RUN", provenance="EXTERNAL_REQUIRED",
                                               tool_execution="NOT_VERIFIED"))
