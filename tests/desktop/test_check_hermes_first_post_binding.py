"""Read-only first POST correlation over pre-recorded fictional witness metadata."""
from dataclasses import replace
import importlib
import json
from pathlib import Path
import socket
import subprocess
import sys
import unittest
from unittest.mock import patch


class FirstPostBindingTests(unittest.TestCase):
    def setUp(self):
        scripts = Path(__file__).resolve().parents[2] / "apps" / "desktop" / "scripts"
        self.enterContext(patch.object(sys, "path", [str(scripts), *sys.path]))

        def forbidden(*_args, **_kwargs):
            self.fail("the verifier does not acquire evidence or launch processes")

        self.enterContext(patch.object(socket, "socket", side_effect=forbidden))
        self.enterContext(patch.object(socket, "getaddrinfo", side_effect=forbidden))
        self.enterContext(patch.object(subprocess, "Popen", side_effect=forbidden))
        self.check = importlib.import_module("check_hermes_first_post_binding")
        origin = dict(run_id="test-7", client_instance="fixture-boot", listener_id="fixture-listener",
                      generation=2, attempt_id="fixture-command-1")
        plan = dict(issued_port=41000, model_sha256="c" * 64, client_image_sha256="b" * 64,
                    profile_sha256="a" * 64, cutoff_ns=90)
        selected = dict(model_sha256=plan["model_sha256"], owner_instance="owner-fixtureone",
                        worker_instance="worker-fixtureone", runtime_executable_sha256="d" * 64,
                        effective_config_sha256="e" * 64, effective_tool_template_sha256="f" * 64)
        self.approval = self.check.ApprovedFirstPost(
            **origin, **plan, **{k: v for k, v in selected.items() if k != "model_sha256"},
            selected_tool_profile_approved=True)
        model_id = "df-" + plan["model_sha256"]
        self.text = {
            "schema": "dataforge.hermes-offline-receipt.v1",
            "plan": {"scope": origin.copy(), **plan},
            "effective": {
                "scope": origin.copy(), "basis": "request_runtime_observation", "version": "v1.0.4",
                "upstream_commit": "3158e0779add50282a6fa69e16e4eb2a26a9a623",
                "client_image_sha256": plan["client_image_sha256"], "profile_sha256": plan["profile_sha256"],
                "observed_ns": 25, "base_url": "http://127.0.0.1:41000/v1", "model_id": model_id,
                "provider": "custom", "api_mode": "chat_completions", "streaming": False,
                "fallback_count": 0, "isolated_overrides": True, "same_route_through_exit": True,
            },
            "command": {"scope": origin.copy(), "started_ns": 20, "finished_ns": 60,
                        "outcome": "exited", "exit_code": 0, "synthetic_text_only": True},
            "dispatch": {"scope": origin.copy(), "dispatch_id": "post-fixture-1", "at_ns": 31,
                         "method": "POST", "path": "/v1/chat/completions",
                         "single_chat_dispatch": True, "client_binding_verified": True},
            "network": {"scope": origin.copy(), "observed_from_ns": 1, "observed_through_ns": 60,
                        "blocked_non_loopback": True, "non_loopback_attempts": 0, "complete": True,
                        "client_tree_covered": True, "host_runtime_tree_covered": True},
            "text": {"scope": origin.copy(), "dispatch_id": "post-fixture-1", "started_ns": 22,
                     "finished_ns": 50, "discovery_model_id": model_id, "response_model_id": model_id,
                     "observed_loaded_model_sha256": plan["model_sha256"], "desktop_chat_closed": True,
                     "reply_nonempty": True, "terminal": "stop"},
        }
        self.host = {
            "schema": "dataforge.hermes-first-post-binding.v1", "scope": origin.copy(),
            "dispatch_id": "post-fixture-1", "basis": "trusted_native_observation", "admitted_ns": 32,
            "tool_policy_observed_ns": 29, "stable_through_ns": 60, "selected": selected,
            "selected_policy_continuous": True, "observed_policy": "bounded_one_integer_client_only",
            "request_authenticated": True, "request_tools_present": False,
        }

    def outcome(self, **override):
        kws = {"approved": self.approval, "text_receipt": json.dumps(self.text).encode("ascii"),
               "host_witness": json.dumps(self.host).encode("ascii")}
        kws.update(override)
        return self.check.verify_first_post(**kws)

    def test_exact_text_post_and_selected_host_pins_only_are_consistent(self):
        self.assertEqual(self.outcome(), {
            "status": "BINDING_RECEIPT_PASS", "reason": "consistent_first_text_post_selected_policy",
            "execution_by_verifier": "NOT_RUN", "tool_execution": "NOT_VERIFIED",
        })

    def test_no_independent_approval_never_inferred_even_if_both_witnesses_align(self):
        self.assertEqual(self.outcome(approved=None)["status"], "HOLD")
        self.assertEqual(self.outcome(host_witness=None)["status"], "HOLD")
        not_approved = replace(self.approval, selected_tool_profile_approved=False)
        self.assertEqual(self.outcome(approved=not_approved)["reason"], "selected_tool_profile_not_approved")

    def test_consistent_text_plan_is_not_independent_owner_approval(self):
        for mismatch in (replace(self.approval, cutoff_ns=80), replace(self.approval, generation=3),
                         replace(self.approval, client_image_sha256="1" * 64),
                         replace(self.approval, model_sha256="1" * 64)):
            with self.subTest():
                self.assertEqual(self.outcome(approved=mismatch)["reason"], "text_plan_differs_from_approval")

    def test_exact_first_post_source_and_scope_are_not_replaceable(self):
        self.host["dispatch_id"] = "different-post"
        self.assertEqual(self.outcome()["reason"], "host_post_mismatch")
        self.host["dispatch_id"] = self.text["dispatch"]["dispatch_id"]
        self.host["scope"]["attempt_id"] = "stale-command"
        self.assertEqual(self.outcome()["reason"], "host_scope_mismatch")

    def test_no_egress_does_not_compensate_for_effective_fallback(self):
        self.text["effective"]["fallback_count"] = 1
        self.assertEqual(self.outcome()["status"], "REJECT")
        self.text["effective"]["fallback_count"] = None
        self.assertEqual(self.outcome()["status"], "HOLD")
        self.text["effective"]["fallback_count"] = 0
        self.text["effective"]["same_route_through_exit"] = False
        self.assertEqual(self.outcome()["status"], "REJECT")

    def test_echo_or_declared_profile_does_not_verify_selected_tool_permission(self):
        self.host["basis"] = "declared_policy"
        self.assertEqual(self.outcome()["reason"], "host_policy_not_observed")
        self.host["basis"] = "trusted_native_observation"
        self.host["observed_policy"] = "text_only"
        self.assertEqual(self.outcome()["reason"], "selected_tool_policy_unavailable")
        self.host["observed_policy"] = None
        self.assertEqual(self.outcome()["status"], "HOLD")

    def test_any_owner_or_tool_specific_pin_mismatch_rejects(self):
        for k in tuple(self.host["selected"]):
            with self.subTest(pin=k):
                value = self.host["selected"][k]
                self.host["selected"][k] = ("2" * 64 if k.endswith("sha256") else
                                             k.split("_", 1)[0] + "-different")
                self.assertEqual(self.outcome()["reason"], "selected_host_pin_mismatch")
                self.host["selected"][k] = None
                self.assertEqual(self.outcome()["status"], "HOLD")
                self.host["selected"][k] = value

    def test_credentials_inert_and_text_probe_cannot_attest_actual_tool_request(self):
        self.host["request_authenticated"] = None
        self.assertEqual(self.outcome()["status"], "HOLD")
        self.host["request_authenticated"] = False
        self.assertEqual(self.outcome()["status"], "REJECT")
        self.host["request_authenticated"] = True
        self.host["request_tools_present"] = True
        self.assertEqual(self.outcome()["reason"], "host_request_outside_text_probe")
        self.assertEqual(self.outcome()["tool_execution"], "NOT_VERIFIED")

    def test_exact_monotonic_order_and_nonretirement_are_required(self):
        for key, bad in (("admitted_ns", 30), ("admitted_ns", 50), ("tool_policy_observed_ns", 31),
                         ("stable_through_ns", 49), ("stable_through_ns", 61)):
            with self.subTest(field=key):
                old, self.host[key] = self.host[key], bad
                self.assertEqual(self.outcome()["reason"], "host_witness_outside_original_window")
                self.host[key] = old
        self.host["selected_policy_continuous"] = False
        self.assertEqual(self.outcome()["reason"], "selected_host_retired")
        self.host["selected_policy_continuous"] = None
        self.assertEqual(self.outcome()["status"], "HOLD")

    def test_extra_fields_duplicate_keys_and_canaries_are_not_echoed(self):
        canary = "fixture-never-echo-client-metadata"
        self.host["unrecognized"] = canary
        result = self.outcome()
        self.assertEqual(result["status"], "REJECT")
        self.assertNotIn(canary, json.dumps(result))
        self.host.pop("unrecognized")
        duplicate = b'{"dispatch_id":"fake",' + json.dumps(self.host)[1:].encode()
        self.assertEqual(self.outcome(host_witness=duplicate)["status"], "REJECT")
        self.host["selected"]["owner_instance"] = "a" * 64
        self.assertEqual(self.outcome()["status"], "REJECT")
