"""DF-031 receipt adapter checks over fictional evidence only."""
import copy
import importlib
import io
import json
from pathlib import Path
import socket
import subprocess

import pytest


@pytest.fixture
def harness(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "apps" / "desktop" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    module = importlib.import_module("check_hermes_offline_receipt")
    scope = {"run_id": "test-7", "client_instance": "fictional-boot.start",
             "listener_id": "fictional-socket", "generation": 2, "attempt_id": "fictional-command-1"}
    profile, image, model = "a" * 64, "b" * 64, "c" * 64
    model_id = "df-" + model
    data = {
        "schema": "dataforge.hermes-offline-receipt.v1",
        "plan": {"scope": scope, "issued_port": 41000, "model_sha256": model,
                 "client_image_sha256": image, "profile_sha256": profile, "cutoff_ns": 90},
        "effective": {
            "scope": scope, "basis": "request_runtime_observation", "version": "v1.0.4",
            "upstream_commit": "3158e0779add50282a6fa69e16e4eb2a26a9a623",
            "client_image_sha256": image, "profile_sha256": profile, "observed_ns": 25,
            "base_url": "http://127.0.0.1:41000/v1", "model_id": model_id,
            "provider": "custom", "api_mode": "chat_completions", "streaming": False,
            "fallback_count": 0, "isolated_overrides": True, "same_route_through_exit": True,
        },
        "command": {"scope": scope, "started_ns": 20, "finished_ns": 60,
                    "outcome": "exited", "exit_code": 0, "synthetic_text_only": True},
        "dispatch": {"scope": scope, "dispatch_id": "fixture-post-1", "at_ns": 31,
                     "method": "POST", "path": "/v1/chat/completions",
                     "single_chat_dispatch": True, "client_binding_verified": True},
        "network": {"scope": scope, "observed_from_ns": 5, "observed_through_ns": 60,
                    "blocked_non_loopback": True, "non_loopback_attempts": 0, "complete": True,
                    "client_tree_covered": True, "host_runtime_tree_covered": True},
        "text": {"scope": scope, "dispatch_id": "fixture-post-1", "started_ns": 22, "finished_ns": 50,
                 "discovery_model_id": model_id, "response_model_id": model_id,
                 "observed_loaded_model_sha256": model, "desktop_chat_closed": True,
                 "reply_nonempty": True, "terminal": "stop"},
    }

    def forbidden(*_args, **_kwargs):
        pytest.fail("the receipt adapter must not start a process, resolve DNS or open sockets")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    return module, data


def _bytes(data):
    return json.dumps(data, separators=(",", ":")).encode("ascii")


def test_consistent_receipt_uses_no_live_hermes(harness):
    module, data = harness
    assert module.evaluate_receipt(_bytes(data)) == {
        "status": "RECEIPT_PASS", "execution_by_adapter": "NOT_RUN",
        "reason": "consistent_observed_text_only",
    }


@pytest.mark.parametrize(("section", "key", "value", "status", "reason"), [
    ("effective", "basis", "declaration", "HOLD", "runtime_route_unproven"),
    ("effective", "basis", "merged_config", "HOLD", "runtime_route_unproven"),
    ("effective", "version", "v1.0.5", "REJECT", "effective_pin_mismatch"),
    ("effective", "upstream_commit", "1" * 40, "REJECT", "effective_pin_mismatch"),
    ("effective", "client_image_sha256", "d" * 64, "REJECT", "effective_pin_mismatch"),
    ("effective", "profile_sha256", "f" * 64, "REJECT", "effective_pin_mismatch"),
    ("effective", "base_url", "http://localhost:41000/v1", "REJECT", "effective_route_mismatch"),
    ("effective", "base_url", "http://127.0.0.1:41001/v1", "REJECT", "effective_route_mismatch"),
    ("effective", "model_id", "df-" + "f" * 64, "REJECT", "effective_route_mismatch"),
    ("effective", "api_mode", "responses", "REJECT", "effective_route_mismatch"),
    ("effective", "streaming", True, "REJECT", "effective_route_mismatch"),
    ("effective", "streaming", None, "HOLD", "runtime_route_incomplete"),
    ("effective", "observed_ns", 19, "REJECT", "route_outside_command"),
    ("effective", "observed_ns", 31, "REJECT", "dispatch_out_of_order"),
    ("effective", "observed_ns", 32, "REJECT", "dispatch_out_of_order"),
    ("effective", "observed_ns", 60, "REJECT", "route_outside_command"),
    ("effective", "fallback_count", 1, "REJECT", "fallback_enabled"),
    ("effective", "fallback_count", None, "HOLD", "runtime_route_incomplete"),
    ("effective", "same_route_through_exit", False, "REJECT", "runtime_scope_changed"),
    ("effective", "isolated_overrides", None, "HOLD", "runtime_route_incomplete"),
    ("command", "outcome", "timed_out", "REJECT", "command_not_completed_before_cutoff"),
    ("command", "outcome", "interrupted", "REJECT", "command_not_completed_before_cutoff"),
    ("command", "finished_ns", 90, "REJECT", "command_not_completed_before_cutoff"),
    ("command", "exit_code", 1, "REJECT", "command_unsuccessful"),
    ("command", "exit_code", None, "HOLD", "command_scope_unverified"),
    ("command", "synthetic_text_only", False, "REJECT", "command_outside_scope"),
    ("dispatch", "method", "GET", "REJECT", "wrong_dispatch_route"),
    ("dispatch", "path", "/v1/models", "REJECT", "wrong_dispatch_route"),
    ("dispatch", "at_ns", 60, "REJECT", "dispatch_out_of_order"),
    ("dispatch", "single_chat_dispatch", False, "REJECT", "dispatch_scope_unproven"),
    ("dispatch", "client_binding_verified", False, "REJECT", "dispatch_scope_unproven"),
    ("dispatch", "client_binding_verified", None, "HOLD", "dispatch_scope_unverified"),
    ("network", "observed_from_ns", 21, "HOLD", "network_does_not_cover_command"),
    ("network", "observed_through_ns", 59, "HOLD", "network_does_not_cover_command"),
    ("network", "non_loopback_attempts", 1, "REJECT", "non_loopback_not_excluded"),
    ("network", "client_tree_covered", False, "HOLD", "network_window_unproven"),
    ("network", "host_runtime_tree_covered", False, "HOLD", "network_window_unproven"),
    ("text", "dispatch_id", "other-post", "REJECT", "text_dispatch_mismatch"),
    ("text", "started_ns", 32, "REJECT", "text_outside_exact_dispatch"),
    ("text", "finished_ns", 30, "REJECT", "text_outside_exact_dispatch"),
    ("text", "finished_ns", 31, "REJECT", "text_outside_exact_dispatch"),
    ("text", "finished_ns", 61, "REJECT", "text_outside_exact_dispatch"),
    ("text", "terminal", "length", "REJECT", "text_not_complete"),
    ("text", "observed_loaded_model_sha256", "f" * 64, "REJECT", "model_mismatch"),
    ("text", "observed_loaded_model_sha256", None, "HOLD", "host_model_or_chat_state_unverified"),
    ("plan", "model_sha256", "0" * 64, "REJECT", "invalid_receipt"),
])
def test_mismatched_or_missing_witness_does_not_pass(harness, section, key, value, status, reason):
    module, data = harness
    data[section][key] = value
    assert module.evaluate_receipt(_bytes(data)) == {
        "status": status, "execution_by_adapter": "NOT_RUN", "reason": reason,
    }


@pytest.mark.parametrize("section", ["effective", "command", "dispatch", "network", "text"])
def test_receipt_cannot_reuse_different_listener_generation(harness, section):
    module, data = harness
    data[section]["scope"] = {**data[section]["scope"], "generation": 1}
    assert module.evaluate_receipt(_bytes(data))["reason"] == "scope_mismatch"


@pytest.mark.parametrize("section", ["effective", "command", "dispatch", "network", "text"])
def test_different_command_on_same_listener_generation_is_rejected(harness, section):
    module, data = harness
    data[section]["scope"] = {**data[section]["scope"], "attempt_id": "fictional-command-2"}
    assert module.evaluate_receipt(_bytes(data))["reason"] == "scope_mismatch"


def test_timed_out_command_fails_without_text_or_network_receipt(harness):
    module, data = harness
    data["command"]["outcome"] = "timed_out"
    data["network"] = data["text"] = None
    assert module.evaluate_receipt(_bytes(data))["status"] == "REJECT"


def test_undeclared_payload_and_bad_arguments_never_echo_canary(harness):
    module, data = harness
    canary = "confidential-FICTIONAL-canary"
    injected = copy.deepcopy(data)
    injected["effective"]["argv"] = [canary]
    for payload, argv in (
        (_bytes(injected), ()),
        (b'{"schema":"confidential-FICTIONAL-canary","schema":"other"}', ()),
        (_bytes(data), ("--unexpected", canary)),
        (_bytes(data) + b" " * 8193, ()),
        (b"\xff" + canary.encode("ascii"), ()),
    ):
        out = io.StringIO()
        assert module.main(argv, stdin=io.BytesIO(payload), stdout=out) == 2
        assert canary not in out.getvalue()
        assert json.loads(out.getvalue())["status"] == "REJECT"


def test_missing_dispatch_is_not_inferred_from_valid_response(harness):
    module, data = harness
    data["dispatch"] = None
    assert module.evaluate_receipt(_bytes(data))["reason"] == "chat_dispatch_unobserved"


def test_positive_cli_reports_consistency_without_claiming_execution(harness):
    module, data = harness
    out = io.StringIO()
    assert module.main((), stdin=io.BytesIO(_bytes(data)), stdout=out) == 0
    lines = out.getvalue().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {
        "status": "RECEIPT_PASS", "execution_by_adapter": "NOT_RUN",
        "reason": "consistent_observed_text_only",
    }


def test_help_success_does_not_consume_or_certify_a_receipt(harness):
    module, _ = harness

    class Unreadable:
        def read(self, *_args):
            pytest.fail("--help must not read receipt input")

    out = io.StringIO()
    assert module.main(("--help",), stdin=Unreadable(), stdout=out) == 0
    assert "stdin" in out.getvalue()
    assert "RECEIPT_PASS" not in out.getvalue()


def test_unknown_evidence_uses_hold_exit_and_closed_input_rejects(harness):
    module, data = harness
    data["effective"] = None
    out = io.StringIO()
    assert module.main((), stdin=io.BytesIO(_bytes(data)), stdout=out) == 3
    assert json.loads(out.getvalue())["status"] == "HOLD"
    out = io.StringIO()
    stream = io.BytesIO(b"")
    stream.close()
    assert module.main((), stdin=stream, stdout=out) == 2
    assert json.loads(out.getvalue())["reason"] == "receipt_unreadable"


def test_no_nan_or_duplicated_keys_can_form_a_receipt(harness):
    module, _ = harness
    for payload in (b'{"scope":NaN}', b'{"schema":"a","schema":"b"}'):
        assert module.evaluate_receipt(payload)["reason"] == "invalid_receipt"
