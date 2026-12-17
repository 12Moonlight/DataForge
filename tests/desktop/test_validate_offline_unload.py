"""Synthetic DF-027 evidence only; no probe, process, GGUF or package runs."""
from dataclasses import replace
import importlib
from pathlib import Path

import pytest


@pytest.fixture
def case(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "apps" / "desktop" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    qa = importlib.import_module("validate_offline_unload")
    app, sidecar, child = [qa.Process("lab-boot", i, 100 + i) for i in (12, 13, 14)]
    sock = qa.Listener(41000, "socket-a", "local-net-a")
    scope = qa.Scope("1" * 40, "2" * 40, "3" * 64, "4" * 64,
                     "run-a", app, "owner-a", 3, "unload-a")
    budget = qa.Budget(10, 3, 2, 3, 4, 2, 10)
    plan = qa.Plan(scope, child, sock, (app, sidecar), 30, 40, 50, 70, budget)

    def series(phase, timestamps, members):
        return qa.PssSeries(scope, phase, tuple(
            qa.PssSample(at, tuple((p, kib + i) for p, kib in members))
            for i, at in enumerate(timestamps)
        ))

    inputs = dict(worker=qa.WorkerExit(scope, child, 44, False),
                  listener=qa.ListenerClosure(scope, sock, 46, 58, True, True),
                  idle=series("idle", (20, 22, 24), ((app, 30), (sidecar, 10))),
                  loaded=series("loaded", (32, 34, 36), ((app, 36), (sidecar, 12), (child, 100))),
                  unloaded=series("unloaded", (52, 54, 56), ((app, 38), (sidecar, 10))))
    return qa, plan, inputs


def result(case, *, plan=None, **overrides):
    qa, default, inputs = case
    return qa.check_unload(default if plan is None else plan, **(inputs | overrides))


def test_exact_unload_and_median_are_only_normalized_evidence(case):
    qa, plan, inputs = case
    observed = result(case)
    assert observed == qa.Result("PASS", "consistent_unload_receipt",
                                 qa.Measurement(42, 151, 50, 101, 8))
    assert plan.scope.model_sha256 not in repr(observed)
    assert inputs["listener"].listener.socket_id not in repr(observed)


@pytest.mark.parametrize("field,value", [
    ("build_sha", "9" * 40), ("tree_sha", "9" * 40), ("runtime_sha256", "9" * 64),
    ("model_sha256", "9" * 64), ("run_id", "old-run"), ("owner_id", "other-owner"),
    ("lease_generation", 2), ("unload_id", "old-unload"),
])
def test_old_receipt_does_not_count_in_each_new_scope(case, field, value):
    _qa, plan, inputs = case
    stale = replace(plan.scope, **{field: value})
    report = result(case, worker=replace(inputs["worker"], scope=stale))
    assert (report.status, report.reason) == ("REJECT", "worker_identity_mismatch")


def test_reused_pid_and_reused_port_do_not_keep_authority(case):
    _qa, plan, inputs = case
    child = replace(plan.worker, started=plan.worker.started - 1)
    port = replace(plan.listener, socket_id="old-listener")
    foreign_net = replace(plan.listener, network_scope="other-namespace")
    assert result(case, listener=replace(inputs["listener"], listener=foreign_net)).reason == "listener_identity_mismatch"
    assert result(case, worker=replace(inputs["worker"], worker=child)).reason == "worker_identity_mismatch"
    assert result(case, listener=replace(inputs["listener"], listener=port)).reason == "listener_identity_mismatch"


def test_measurement_cannot_be_borrowed_from_old_app_with_same_pid(case):
    _qa, plan, inputs = case
    old_app = replace(plan.scope.app, started=1)
    old_scope = replace(plan.scope, app=old_app)
    stale = replace(inputs["unloaded"], scope=old_scope)
    assert result(case, unloaded=stale).reason == "measurement_identity_mismatch"


@pytest.mark.parametrize("missing", ["worker", "listener", "idle", "loaded", "unloaded"])
def test_missing_receipts_are_not_zero_or_success(case, missing):
    report = result(case, **{missing: None})
    assert report.status == "HOLD"
    assert report.memory is None


def test_unload_does_not_confuse_worker_reap_and_listener_quiet(case):
    _qa, _plan, inputs = case
    assert result(case, listener=replace(inputs["listener"], continuous=False)).reason == "listener_quiet_window_unproven"
    assert result(case, listener=replace(inputs["listener"], observed_until_ns=49)).status == "HOLD"
    report = result(case, listener=replace(inputs["listener"], observed_until_ns=54))
    assert (report.status, report.reason) == ("HOLD", "listener_not_observed_through_measurement")
    report = result(case, worker=replace(inputs["worker"], forced=True))
    assert (report.status, report.reason) == ("REJECT", "forced_worker_cleanup")


@pytest.mark.parametrize("quiet,status,reason", [
    (False, "REJECT", "listener_endpoint_rebound"),
    (None, "HOLD", "listener_quiet_window_unproven"),
])
def test_exact_socket_gone_does_not_prove_endpoint_stayed_free(case, quiet, status, reason):
    qa, _plan, inputs = case
    closed = replace(inputs["listener"], port_quiet=quiet)
    assert result(case, listener=closed) == qa.Result(status, reason)


@pytest.mark.parametrize("receipt,time_field,signal", [
    ("worker", "reaped_ns", "worker_outside_cleanup_window"),
    ("listener", "closed_ns", "listener_outside_observation_window"),
])
def test_predeclared_closure_deadline_is_exclusive(case, receipt, time_field, signal):
    _qa, plan, inputs = case
    evidence = replace(inputs[receipt], **{time_field: plan.cleanup_by_ns})
    assert result(case, **{receipt: evidence}).reason == signal


def test_reject_time_order_and_unsettled_measurement(case):
    _qa, _plan, inputs = case
    phase = inputs["unloaded"]
    assert result(case, unloaded=replace(phase, samples=phase.samples[::-1])).reason == "measurement_time_mismatch"
    early = tuple(replace(s, measured_ns=s.measured_ns - 2) for s in phase.samples)
    assert result(case, unloaded=replace(phase, samples=early)).reason == "post_unload_sample_too_early"
    bad_cadence = (*phase.samples[:2], replace(phase.samples[-1], measured_ns=59))
    assert result(case, unloaded=replace(phase, samples=bad_cadence)).reason == "measurement_cadence_mismatch"


def test_validate_each_explicit_sample_process_set(case):
    _qa, plan, inputs = case
    loaded = inputs["loaded"]
    first = loaded.samples[0]
    old = replace(plan.worker, started=plan.worker.started - 1)
    for rows in (first.processes[:-1], (*first.processes[:-1], (old, 100)),
                 (*first.processes[:-1], first.processes[0]),
                 (*first.processes[:-1], (plan.worker, True))):
        replaced = replace(loaded, samples=(replace(first, processes=rows), *loaded.samples[1:]))
        assert result(case, loaded=replaced).status == "REJECT"
    after = inputs["unloaded"]
    unexpected = replace(after.samples[0], processes=(*after.samples[0].processes, (plan.worker, 0)))
    assert result(case, unloaded=replace(after, samples=(unexpected, *after.samples[1:]))).status == "REJECT"


def test_missing_and_late_declared_budget_are_not_defaults(case):
    _qa, plan, inputs = case
    report = result(case, plan=replace(plan, budget=None))
    assert (report.status, report.memory) == ("HOLD", None)
    late = replace(plan.budget, declared_ns=inputs["idle"].samples[0].measured_ns + 1)
    assert result(case, plan=replace(plan, budget=late)).reason == "measurement_cadence_mismatch"
    assert result(case, plan=replace(plan, budget=replace(plan.budget, samples=True))).reason == "invalid_plan"


def test_only_a_complete_predeclared_sampling_budget_counts(case):
    _qa, plan, inputs = case
    loaded = inputs["loaded"]
    incomplete = replace(loaded, samples=loaded.samples[:2])
    assert result(case, loaded=incomplete).reason == "incomplete_pss_measurement"
    wide = replace(loaded.samples[-1], measured_ns=38)
    assert result(case, loaded=replace(loaded, samples=(*loaded.samples, wide))).reason == "measurement_count_exceeds_budget"
    stricter = replace(plan.budget, max_residual_kib=7)
    report = result(case, plan=replace(plan, budget=stricter))
    assert (report.status, report.reason, report.memory.residual_kib) == (
        "REJECT", "residual_exceeds_predeclared_budget", 8)
    boundary = replace(plan.budget, max_residual_kib=8)
    assert result(case, plan=replace(plan, budget=boundary)).status == "PASS"


def test_no_observed_increase_or_return_cannot_be_pass(case):
    _qa, plan, inputs = case
    loaded = inputs["loaded"]
    low = tuple(replace(sample, processes=((plan.scope.app, 29), (plan.residents[1], 10),
                                           (plan.worker, 0))) for sample in loaded.samples)
    report = result(case, loaded=replace(loaded, samples=low))
    assert (report.status, report.reason) == ("HOLD", "memory_return_not_observed")
    assert report.memory.returned_kib < 0


def test_a_contradictory_receipt_cannot_be_hidden_by_missing_one(case):
    _qa, _plan, inputs = case
    stale = replace(inputs["idle"], phase="unloaded")
    report = result(case, worker=None, idle=stale)
    assert (report.status, report.reason) == ("REJECT", "measurement_identity_mismatch")
