"""Synthetic serialized PSS postcheck tests. No procfs, processes or sockets."""
from dataclasses import asdict
import importlib
import io
import json
from pathlib import Path
import sys

import pytest


def make_fixture():
    from collect_offline_pss import Captured, Window
    from validate_offline_unload import (
        Budget, Listener, ListenerClosure, Plan, Process, PssSample, Scope, WorkerExit,
    )
    boot = "00000000-0000-4000-8000-000000000001"
    app = Process(boot, 100, 1)
    worker = Process(boot, 102, 31)
    listener = Listener(41000, "fixture-A", "fictional-ns")
    budget = Budget(1, 3, 2, 10, 10, 4, 4)
    scope = Scope("1" * 40, "2" * 40, "3" * 64, "4" * 64, "fictional-trial",
                  app, "owner-A", 1, "unload-A")
    p = Plan(scope, worker, listener, (app,), 30, 70, 115, 155, budget)
    idle = Window(scope, budget, "idle", (app,), None, None, 10, 29)
    loaded = Window(scope, budget, "loaded", (app,), worker, listener, 33, 65)
    unloaded = Window(scope, budget, "unloaded", (app,), worker, listener, 96, 115)
    exit = WorkerExit(scope, worker, 80, False)
    close = ListenerClosure(scope, listener, 81, 136, True, True)
    scope_b = Scope(p.scope.build_sha, p.scope.tree_sha, p.scope.runtime_sha256, "5" * 64, scope.run_id,
                    app, "owner-B", 2, "unload-B")
    next_phase = Window(scope_b, budget, "loaded", (app,), Process(boot, 102, 133),
                        Listener(listener.port, "fixture-B", listener.network_scope), 137, 154)

    def captures(window, times, counts):
        return tuple(asdict(Captured(window, at, PssSample(at + 1, data))) for at, data in zip(times, counts, strict=True))

    payload = {
        "schema": "dataforge.df027.pss-receipt.v1",
        "plan": asdict(p), "worker": asdict(exit), "listener": asdict(close),
        "samples": {
            "idle": captures(idle, (20, 23, 26), (((app, 100),), ((app, 102),), ((app, 101),))),
            "loaded": captures(loaded, (40, 45, 50), (((app, 110), (worker, 92)),
                                                    ((app, 111), (worker, 91)),
                                                    ((app, 112), (worker, 90)))),
            "unloaded": captures(unloaded, (98, 103, 108), (((app, 103),), ((app, 104),), ((app, 103),))),
        },
        "retry": {"old_failure_observed": True, "old_failed_ns": 60, "failed_window": asdict(loaded),
                  "successor_started_ns": 132, "successor": asdict(next_phase)},
    }
    return json.loads(json.dumps(payload))


@pytest.fixture
def case(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "apps" / "desktop" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    m = importlib.import_module("check_df027_pss_receipt")
    assignment = make_fixture()

    def fail(*_a, **_k):
        pytest.fail("postcheck must not read live process data")

    monkeypatch.setattr(sys.modules["collect_offline_pss"], "collect_sample", fail)
    return m, assignment


def _bytes(value):
    return json.dumps(value, separators=(",", ":")).encode("ascii")


def test_consistency_not_live_or_provenance(case):
    m, v = case
    out = m.evaluate(_bytes(v))
    assert out == {"status": "CONSISTENT", "retry_cut": "CONSISTENT",
                   "reason": "consistent_unload_receipt", "live_execution_by_postcheck": "NOT_RUN",
                   "provenance": "EXTERNAL_REQUIRED",
                   "measurements_kib": {"idle": 101, "loaded": 202, "unloaded": 103,
                                        "returned": 99, "residual": 2}}


@pytest.mark.parametrize(("change", "status", "reason"), [
    (lambda v: v.update(worker=None), "HOLD", "missing_cleanup_receipt"),
    (lambda v: v["listener"].update(port_quiet=False), "REJECT", "listener_endpoint_rebound"),
    (lambda v: v["listener"].update(port_quiet=None), "HOLD", "listener_quiet_window_unproven"),
    (lambda v: v["plan"].update(budget=None), "HOLD", "missing_predeclared_budget"),
    (lambda v: v["samples"]["loaded"][0]["window"]["old_worker"].update(started=310), "REJECT",
     "capture_phase_or_scope_invalid"),
    (lambda v: v["samples"]["idle"][0]["window"]["scope"].update(owner_id="other"), "REJECT",
     "capture_phase_or_scope_invalid"),
    (lambda v: v["samples"]["loaded"][0].update(began_ns=10), "REJECT",
     "capture_phase_or_scope_invalid"),
    (lambda v: v["samples"]["unloaded"].pop(), "HOLD", "incomplete_pss_measurement"),
    (lambda v: v["retry"].update(old_failure_observed=None), "HOLD", "old_failure_unobserved"),
    (lambda v: v["retry"].update(old_failure_observed=False), "REJECT", "old_failure_contradiction"),
    (lambda v: v["retry"].update(old_failed_ns=75), "REJECT", "recovery_scope_or_chronology_invalid"),
    (lambda v: v["retry"].update(successor_started_ns=109), "REJECT", "recovery_scope_or_chronology_invalid"),
    (lambda v: v["retry"]["successor"]["old_worker"].update(started=31), "REJECT", "recovery_cut_not_confirmed"),
    (lambda v: v["retry"]["successor"]["listener"].update(socket_id="fixture-A"), "REJECT",
     "recovery_cut_not_confirmed"),
])
def test_incomplete_or_wrong_correlation_is_not_green(case, change, status, reason):
    m, v = case
    change(v)
    out = m.evaluate(_bytes(v))
    assert (out["status"], out["reason"]) == (status, reason)
    assert out["live_execution_by_postcheck"] == "NOT_RUN"


def test_malformed_input_and_unknown_switch_redacted(case):
    m, _ = case
    for sample, argv in ((b'{"some":"PRIVATE_FIXTURE"}', ()),
                         (b'{"schema":"first","schema":"PRIVATE_FIXTURE"}', ()),
                         (b" " * (m._MAX_BYTES + 1), ()),
                         (b"", ("--live", "PRIVATE_FIXTURE"))):
        stream = io.StringIO()
        assert m.main(argv, stdin=io.BytesIO(sample), stdout=stream) == 2
        assert "PRIVATE_FIXTURE" not in stream.getvalue()


def test_unreported_retry_stays_separate_from_valid_memory(case):
    m, v = case
    v["retry"] = None
    out = m.evaluate(_bytes(v))
    assert out["status"] == "CONSISTENT" and out["retry_cut"] == "NOT_RECORDED"



@pytest.mark.parametrize(("began_ns", "status", "reason"), [
    (94, "REJECT", "post_unload_capture_began_before_stable"),
    (95, "CONSISTENT", "consistent_unload_receipt"),
])
def test_unloaded_read_must_start_after_reap_quiet_settle(case, began_ns, status, reason):
    m, v = case
    first = v["samples"]["unloaded"][0]
    # Ready to sample exactly at 95 = max(reap 80, close 81 + quiet 10) + settle 4.
    # The ending point is still 99 in both cases; only the read's start differs.
    first["window"]["opens_ns"] = 90
    first["began_ns"] = began_ns
    assert first["point"]["measured_ns"] == 99
    out = m.evaluate(_bytes(v))
    assert (out["status"], out["reason"]) == (status, reason)


@pytest.mark.parametrize(("old_failed_ns", "status", "reason"), [
    (40, "REJECT", "recovery_scope_or_chronology_invalid"),
    (41, "REJECT", "recovery_scope_or_chronology_invalid"),
    (42, "CONSISTENT", "consistent_unload_receipt"),
])
def test_recovery_failure_needs_a_strictly_prior_same_window_loaded_observation(
    case, old_failed_ns, status, reason,
):
    m, v = case
    assert v["samples"]["loaded"][0]["point"]["measured_ns"] == 41
    v["retry"]["old_failed_ns"] = old_failed_ns
    out = m.evaluate(_bytes(v))
    assert (out["status"], out["reason"]) == (status, reason)


@pytest.mark.parametrize(("observed_until_ns", "exit_code", "status", "reason"), [
    pytest.param(108, 3, "HOLD", "listener_not_observed_through_measurement", id="one-tick-short"),
    pytest.param(109, 0, "CONSISTENT", "consistent_unload_receipt", id="through-last-sample"),
])
def test_receipt_cli_requires_listener_coverage_through_final_sample(
    case, observed_until_ns, exit_code, status, reason,
):
    m, receipt = case
    # Isolate unload evidence; a reported retry needs its own later cutoff.
    receipt["retry"] = None
    receipt["listener"]["observed_until_ns"] = observed_until_ns
    assert receipt["samples"]["unloaded"][-1]["point"]["measured_ns"] == 109

    output = io.StringIO()
    assert m.main((), stdin=io.BytesIO(_bytes(receipt)), stdout=output) == exit_code
    result = json.loads(output.getvalue())
    assert (result["status"], result["reason"]) == (status, reason)
    assert result["retry_cut"] == "NOT_RECORDED"
    assert result["live_execution_by_postcheck"] == "NOT_RUN"
    assert result["provenance"] == "EXTERNAL_REQUIRED"
    if exit_code == 0:
        assert result["measurements_kib"] == {
            "idle": 101, "loaded": 202, "unloaded": 103, "returned": 99, "residual": 2,
        }
    else:
        assert "measurements_kib" not in result


def test_receipt_cli_rejects_reused_pid_in_cleanup_receipt(case):
    m, receipt = case
    # A new process has the same PID but a different start identity.
    assert receipt["worker"]["worker"]["pid"] == receipt["plan"]["worker"]["pid"]
    receipt["worker"]["worker"]["started"] += 1

    output = io.StringIO()
    assert m.main((), stdin=io.BytesIO(_bytes(receipt)), stdout=output) == 2
    assert json.loads(output.getvalue()) == {
        "status": "REJECT", "reason": "worker_identity_mismatch", "retry_cut": "NOT_RECORDED",
        "live_execution_by_postcheck": "NOT_RUN", "provenance": "EXTERNAL_REQUIRED",
    }
