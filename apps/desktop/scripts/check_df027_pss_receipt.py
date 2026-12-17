"""DF-027 bounded metadata postcheck; never opens procfs or starts a process."""
from __future__ import annotations

from dataclasses import fields
import json
import sys

from collect_offline_pss import CaptureRefused, Captured, Window, require_retry_cut, seal_series
from validate_offline_unload import Budget, Listener, ListenerClosure, Plan, Process, PssSample, Scope, WorkerExit, check_unload

_SCHEMA = "dataforge.df027.pss-receipt.v1"
_MAX_BYTES = 512 * 1024
_PHASES = ("idle", "loaded", "unloaded")


def _row(v, names):
    if type(v) is not dict or v.keys() != set(names):
        raise ValueError
    return v


def _construct(cls, value, **converters):
    v = _row(value, (f.name for f in fields(cls)))
    return cls(**{k: converters[k](x) if k in converters else x for k, x in v.items()})


def _optional(fn):
    return lambda v: None if v is None else fn(v)


def _seq(v, fn, maximum):
    if type(v) is not list or not 1 <= len(v) <= maximum:
        raise ValueError
    return tuple(fn(x) for x in v)


def _construct_with(cls):
    return lambda v: _construct(cls, v)


_process = _construct_with(Process)
_listener = _construct_with(Listener)
_budget = _construct_with(Budget)


def _scope(v):
    return _construct(Scope, v, app=_process)


def _residents(v):
    return _seq(v, _process, 16)


def _plan(v):
    return _construct(Plan, v, scope=_scope, listener=_listener, worker=_process,
                      residents=_residents, budget=_optional(_budget))


def _window(v):
    return _construct(Window, v, scope=_scope, budget=_budget, residents=_residents,
                      old_worker=_optional(_process), listener=_optional(_listener))


def _exit(v):
    return _construct(WorkerExit, v, worker=_process, scope=_scope)


def _close(v):
    return _construct(ListenerClosure, v, listener=_listener, scope=_scope)


def _measurement_pair(v):
    if type(v) is not list or len(v) != 2:
        raise ValueError
    return (_process(v[0]), v[1])


def _point(v):
    return _construct(PssSample, v, processes=lambda rows: _seq(rows, _measurement_pair, 17))


def _capture(v):
    return _construct(Captured, v, window=_window, point=_point)


def _safe_result(status, reason, *, measurements=None, retry="NOT_RECORDED"):
    out = {"status": status, "reason": reason, "retry_cut": retry,
           "live_execution_by_postcheck": "NOT_RUN", "provenance": "EXTERNAL_REQUIRED"}
    if measurements is not None:
        out["measurements_kib"] = {f.name.removesuffix("_kib"): getattr(measurements, f.name)
                                   for f in fields(measurements)}
    return out


def _evaluate(v):
    v = _row(v, ("schema", "plan", "worker", "listener", "samples", "retry"))
    if v["schema"] != _SCHEMA:
        return _safe_result("REJECT", "unsupported_schema")
    plan = _plan(v["plan"])
    worker = _optional(_exit)(v["worker"])
    listener = _optional(_close)(v["listener"])
    buckets = _row(v["samples"], _PHASES)
    captures = {name: _seq(raw, _capture, 31) for name, raw in buckets.items() if raw is not None}
    if plan.budget is None:
        return _safe_result("HOLD", "missing_predeclared_budget")
    try:
        sealed = {name: seal_series(plan, name, rows) for name, rows in captures.items()}
    except CaptureRefused:
        return _safe_result("REJECT", "capture_phase_or_scope_invalid")
    result = check_unload(plan, worker=worker, listener=listener, **sealed)
    if result.status != "PASS":
        return _safe_result(result.status, result.reason, measurements=result.memory)
    # PASS validates the end of the final cleanup window and the first sample's
    # timestamp, not the start of each serialized PSS acquisition.
    stable_ns = max(worker.reaped_ns, listener.closed_ns + plan.budget.listener_quiet_ns) + plan.budget.settle_ns
    if any(row.began_ns < stable_ns for row in captures["unloaded"]):
        return _safe_result("REJECT", "post_unload_capture_began_before_stable")
    if v["retry"] is None:
        return _safe_result("CONSISTENT", result.reason, measurements=result.memory)
    r = _row(v["retry"], ("old_failure_observed", "old_failed_ns", "successor",
                          "successor_started_ns", "failed_window"))
    if r["old_failure_observed"] is None:
        return _safe_result("HOLD", "old_failure_unobserved")
    if r["old_failure_observed"] is not True:
        return _safe_result("REJECT", "old_failure_contradiction")
    failed, successor = _window(r["failed_window"]), _window(r["successor"])
    failed_ns = r["old_failed_ns"]
    if (type(failed_ns) is not int or not plan.ready_ns <= failed_ns < plan.unload_ns
            or not failed.opens_ns <= failed_ns < failed.closes_ns
            or not any(row.window == failed and row.point.measured_ns < failed_ns
                       for row in captures.get("loaded", ()))
            or type(r["successor_started_ns"]) is not int
            or r["successor_started_ns"] <= max(row.point.measured_ns for row in captures["unloaded"])):
        return _safe_result("REJECT", "recovery_scope_or_chronology_invalid")
    try:
        require_retry_cut(failed, worker, listener, successor, successor_started_ns=r["successor_started_ns"])
    except CaptureRefused:
        return _safe_result("REJECT", "recovery_cut_not_confirmed")
    return _safe_result("CONSISTENT", result.reason, measurements=result.memory, retry="CONSISTENT")


def _unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError
    return out


def _bad_constant(_):
    raise ValueError


def evaluate(payload: bytes):
    if type(payload) is not bytes or not 0 < len(payload) <= _MAX_BYTES:
        return _safe_result("REJECT", "invalid_receipt_size")
    try:
        return _evaluate(json.loads(payload.decode("ascii"), object_pairs_hook=_unique,
                                    parse_constant=_bad_constant))
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
        return _safe_result("REJECT", "invalid_receipt")


def main(argv=None, *, stdin=None, stdout=None):
    argv = tuple(sys.argv[1:] if argv is None else argv)
    stdout = sys.stdout if stdout is None else stdout
    if argv == ("--help",):
        print("DF-027 JSON receipt on stdin only. No live mode or process reads.", file=stdout)
        return 0
    if argv:
        result = _safe_result("REJECT", "invalid_arguments")
    else:
        try:
            f = sys.stdin.buffer if stdin is None else stdin
            result = evaluate(f.read(_MAX_BYTES + 1))
        except (OSError, ValueError):
            result = _safe_result("REJECT", "receipt_unreadable")
    print(json.dumps(result, sort_keys=True, separators=(",", ":")), file=stdout)
    return {"CONSISTENT": 0, "HOLD": 3, "REJECT": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
