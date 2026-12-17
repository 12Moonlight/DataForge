"""Synthetic reference-client receipts, not a real Hermes or API run."""
from dataclasses import replace
import importlib
from pathlib import Path

import pytest


@pytest.fixture
def case(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "apps" / "desktop" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    qa = importlib.import_module("validate_offline_client")
    scope = qa.Scope("run-a", "fixture-client", "listener-a", 2)
    plan = qa.Plan(scope, 41000, "a" * 64, "fixture-version-1")
    model_id = "df-" + plan.model_sha256
    config = qa.Config(scope, "http://127.0.0.1:41000/v1", "fixture-version-1", True)
    network = qa.Network(scope, 10, 40, True, 0, True, True, True)
    text = qa.Text(scope, 12, 31, (model_id,), model_id, plan.model_sha256, True, True, "stop")
    return qa, plan, dict(config=config, network=network, text=text)


def result(case, *, plan=None, **overrides):
    qa, default, inputs = case
    return qa.check_text_setup(default if plan is None else plan, **(inputs | overrides))


def test_exact_offline_receipt_is_synthetic_text_only(case):
    qa, _plan, _inputs = case
    assert result(case) == qa.Result("PASS", "consistent_offline_text_receipt")


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:41000/v1", "http://localhost:41000/v1", "http://127.0.0.1:41001/v1",
    "http://127.0.0.1:41000/v1?next=local", "http://192.0.2.1:41000/v1",
])
def test_only_issued_literal_loopback_endpoint_counts(case, url):
    qa, _plan, inputs = case
    report = result(case, config=replace(inputs["config"], effective_base_url=url))
    assert report == qa.Result("REJECT", "unexpected_endpoint")


def test_disabled_fallback_and_no_attempts_are_independent(case):
    qa, _plan, inputs = case
    assert result(case, config=replace(inputs["config"], remote_fallback_disabled=False)) == qa.Result(
        "REJECT", "fallback_enabled")
    assert result(case, config=replace(inputs["config"], remote_fallback_disabled=None)) == qa.Result(
        "HOLD", "fallback_state_unverified")
    assert result(case, network=replace(inputs["network"], non_loopback_attempts=1)) == qa.Result(
        "REJECT", "non_loopback_not_excluded")


@pytest.mark.parametrize("changes", [
    {"complete": False}, {"observed_through_ns": 30}, {"observed_from_ns": 13},
    {"blocked_non_loopback": None}, {"non_loopback_attempts": None},
    {"client_tree_covered": False}, {"client_tree_covered": None},
    {"host_runtime_tree_covered": False}, {"host_runtime_tree_covered": None},
])
def test_partial_network_record_does_not_certify_offline(case, changes):
    qa, _plan, inputs = case
    assert result(case, network=replace(inputs["network"], **changes)) == qa.Result(
        "HOLD", "network_window_unproven")


@pytest.mark.parametrize("receipt", ["config", "network", "text"])
def test_foreign_session_evidence_is_rejected(case, receipt):
    qa, plan, inputs = case
    old = replace(plan.scope, generation=1)
    assert result(case, **{receipt: replace(inputs[receipt], scope=old)}) == qa.Result(
        "REJECT", "scope_mismatch")


@pytest.mark.parametrize("changes", [
    {"response_model_id": "df-" + "b" * 64},
    {"discovery_model_ids": ("df-" + "b" * 64,)},
    {"observed_loaded_model_sha256": "b" * 64},
])
def test_compare_real_host_model_hash_to_the_independent_pin(case, changes):
    qa, _plan, inputs = case
    assert result(case, text=replace(inputs["text"], **changes)) == qa.Result("REJECT", "model_mismatch")


def test_version_and_host_sha_cannot_be_inferred(case):
    qa, plan, inputs = case
    assert result(case, plan=replace(plan, client_version=None)) == qa.Result("HOLD", "client_version_unverified")
    changed = replace(inputs["config"], observed_client_version="other-version")
    assert result(case, config=changed) == qa.Result("REJECT", "client_version_mismatch")
    unknown = replace(inputs["text"], observed_loaded_model_sha256=None)
    assert result(case, text=unknown) == qa.Result("HOLD", "host_model_or_chat_state_unverified")


def test_preview_not_closed_or_truncated_is_not_an_offline_reply(case):
    qa, _plan, inputs = case
    assert result(case, text=replace(inputs["text"], desktop_chat_closed=False)) == qa.Result(
        "REJECT", "desktop_chat_open")
    assert result(case, text=replace(inputs["text"], terminal="length")) == qa.Result(
        "REJECT", "text_not_complete")
