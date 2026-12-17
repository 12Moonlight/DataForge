"""Offline consistency check for one normalized DF-027 unload receipt.

Inputs must come from independently trusted observers and a policy declared
before measurement. This checks the record, not the observers, GGUF, package,
actual exit, installed runtime, or DF-032 tool support. It performs no I/O.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from statistics import median_low
from typing import Literal

_MAX_INT = (1 << 63) - 1
_MAX_SAMPLES = 31
_MAX_RESIDENTS = 16


@dataclass(frozen=True, slots=True)
class Process:
    boot: str
    pid: int
    started: int  # OS start identity on this boot, not the time of measurement.


@dataclass(frozen=True, slots=True)
class Listener:
    port: int
    socket_id: str  # Observed listener identity within this boot, not just the port.
    network_scope: str  # Independently observed namespace/endpoint scope.


@dataclass(frozen=True, slots=True)
class Scope:
    build_sha: str
    tree_sha: str
    runtime_sha256: str
    model_sha256: str
    run_id: str
    app: Process
    owner_id: str
    lease_generation: int
    unload_id: str


@dataclass(frozen=True, slots=True)
class Budget:
    declared_ns: int
    samples: int  # Odd so the median is a measured integer.
    min_interval_ns: int
    max_interval_ns: int
    listener_quiet_ns: int
    settle_ns: int
    max_residual_kib: int  # Above the same app's idle median.


@dataclass(frozen=True, slots=True)
class Plan:
    scope: Scope
    worker: Process
    listener: Listener
    residents: tuple[Process, ...]  # App and other measured surviving processes.
    ready_ns: int
    unload_ns: int
    cleanup_by_ns: int
    measured_by_ns: int
    budget: Budget | None


@dataclass(frozen=True, slots=True)
class WorkerExit:
    scope: Scope
    worker: Process
    reaped_ns: int
    forced: bool  # False is not an exit-code or application Quit proof.


@dataclass(frozen=True, slots=True)
class ListenerClosure:
    scope: Scope
    listener: Listener
    closed_ns: int
    observed_until_ns: int
    continuous: bool  # Trusted observer covered the full interval, not just its endpoints.
    port_quiet: bool | None  # No listener rebound at the scoped endpoint during coverage.


@dataclass(frozen=True, slots=True)
class PssSample:
    measured_ns: int
    processes: tuple[tuple[Process, int], ...]  # Explicit proportional set size (PSS), per process in KiB.


@dataclass(frozen=True, slots=True)
class PssSeries:
    scope: Scope
    phase: Literal["idle", "loaded", "unloaded"]
    samples: tuple[PssSample, ...]


@dataclass(frozen=True, slots=True)
class Measurement:
    idle_kib: int
    loaded_kib: int
    unloaded_kib: int
    returned_kib: int
    residual_kib: int


@dataclass(frozen=True, slots=True)
class Result:
    status: Literal["PASS", "HOLD", "REJECT"]
    reason: str
    memory: Measurement | None = None


def _integer(value, low=0, high=_MAX_INT):
    return type(value) is int and low <= value <= high


def _label(value):
    return (type(value) is str and 0 < len(value) <= 64
            and re.fullmatch(r"[A-Za-z0-9_.-]+", value) is not None)


def _digest(value, size):
    return (type(value) is str and len(value) == size
            and re.fullmatch(r"[0-9a-f]+", value) is not None)


def _process(value):
    return (type(value) is Process and _label(value.boot)
            and _integer(value.pid, 1, (1 << 31) - 1) and _integer(value.started, 1))


def _scope(value):
    return (type(value) is Scope and _digest(value.build_sha, 40)
            and _digest(value.tree_sha, 40) and _digest(value.runtime_sha256, 64)
            and _digest(value.model_sha256, 64) and _process(value.app)
            and all(_label(v) for v in (value.run_id, value.owner_id, value.unload_id))
            and _integer(value.lease_generation, 1))


def _listener(value):
    return (type(value) is Listener and _integer(value.port, 1, 65535)
            and _label(value.socket_id) and _label(value.network_scope))


def _policy(value, ready_ns):
    return (type(value) is Budget and _integer(value.declared_ns)
            and value.declared_ns < ready_ns
            and _integer(value.samples, 3, _MAX_SAMPLES) and value.samples % 2 == 1
            and _integer(value.min_interval_ns, 1) and _integer(value.max_interval_ns, 1)
            and value.min_interval_ns <= value.max_interval_ns
            and _integer(value.listener_quiet_ns, 1) and _integer(value.settle_ns)
            and _integer(value.max_residual_kib))


def _plan(value):
    if (type(value) is not Plan or not _scope(value.scope) or not _process(value.worker)
            or not _listener(value.listener) or type(value.residents) is not tuple
            or not 1 <= len(value.residents) <= _MAX_RESIDENTS
            or not all(_process(p) for p in value.residents)
            or not all(_integer(v, 1) for v in
                       (value.ready_ns, value.unload_ns, value.cleanup_by_ns, value.measured_by_ns))
            or not value.ready_ns < value.unload_ns < value.cleanup_by_ns <= value.measured_by_ns):
        return False
    participants = (*value.residents, value.worker)
    return (value.scope.app in value.residents
            and all(p.boot == value.scope.app.boot for p in participants)
            and len({p.pid for p in participants}) == len(participants)
            and (value.budget is None or _policy(value.budget, value.ready_ns)))


def _worker_result(plan, exit):
    if (type(exit) is not WorkerExit or not _scope(exit.scope) or not _process(exit.worker)
            or not _integer(exit.reaped_ns, 1) or type(exit.forced) is not bool):
        return "invalid_worker_receipt"
    if exit.scope != plan.scope or exit.worker != plan.worker:
        return "worker_identity_mismatch"
    if exit.forced:
        return "forced_worker_cleanup"
    if not plan.unload_ns <= exit.reaped_ns < plan.cleanup_by_ns:
        return "worker_outside_cleanup_window"
    return None


def _listener_result(plan, closure):
    if (type(closure) is not ListenerClosure or not _scope(closure.scope)
            or not _listener(closure.listener) or not _integer(closure.closed_ns, 1)
            or not _integer(closure.observed_until_ns, 1) or type(closure.continuous) is not bool
            or (closure.port_quiet is not None and type(closure.port_quiet) is not bool)):
        return "invalid_listener_receipt"
    if closure.scope != plan.scope or closure.listener != plan.listener:
        return "listener_identity_mismatch"
    if (not plan.unload_ns <= closure.closed_ns < plan.cleanup_by_ns
            or not closure.closed_ns <= closure.observed_until_ns <= plan.measured_by_ns):
        return "listener_outside_observation_window"
    if closure.port_quiet is False:
        return "listener_endpoint_rebound"
    return None


def _series(plan, series, phase):
    if (type(series) is not PssSeries or not _scope(series.scope)
            or type(series.phase) is not str or type(series.samples) is not tuple
            or not 1 <= len(series.samples) <= _MAX_SAMPLES):
        return "invalid_pss_series", ()
    if series.scope != plan.scope or series.phase != phase:
        return "measurement_identity_mismatch", ()
    expected = set(plan.residents)
    if phase == "loaded":
        expected.add(plan.worker)
    totals = []
    last = -1
    for sample in series.samples:
        if (type(sample) is not PssSample or not _integer(sample.measured_ns)
                or type(sample.processes) is not tuple or len(sample.processes) != len(expected)):
            return "invalid_pss_sample", ()
        seen = set()
        total = 0
        for row in sample.processes:
            if (type(row) is not tuple or len(row) != 2 or not _process(row[0])
                    or not _integer(row[1]) or row[0] not in expected or row[0] in seen):
                return "invalid_pss_process_set", ()
            seen.add(row[0])
            total += row[1]
        at = sample.measured_ns
        if (at <= last or (phase == "idle" and at >= plan.ready_ns)
                or (phase == "loaded" and not plan.ready_ns <= at < plan.unload_ns)
                or (phase == "unloaded" and not plan.unload_ns <= at <= plan.measured_by_ns)):
            return "measurement_time_mismatch", ()
        if (plan.budget is not None and (at <= plan.budget.declared_ns
                or (last >= 0 and not plan.budget.min_interval_ns <= at - last
                    <= plan.budget.max_interval_ns))):
            return "measurement_cadence_mismatch", ()
        last = at
        totals.append(total)
    return None, tuple(totals)


def check_unload(plan: Plan, *, worker: WorkerExit | None = None,
                 listener: ListenerClosure | None = None, idle: PssSeries | None = None,
                 loaded: PssSeries | None = None, unloaded: PssSeries | None = None) -> Result:
    """Return fixed diagnostics; never echo individual identities, prompts or raw log data."""
    if not _plan(plan):
        return Result("REJECT", "invalid_plan")
    for receipt, checker in ((worker, _worker_result), (listener, _listener_result)):
        if receipt is not None and (problem := checker(plan, receipt)) is not None:
            return Result("REJECT", problem)
    totals = {}
    for series, phase in ((idle, "idle"), (loaded, "loaded"), (unloaded, "unloaded")):
        if series is not None:
            problem, values = _series(plan, series, phase)
            if problem is not None:
                return Result("REJECT", problem)
            totals[phase] = values
    budget = plan.budget
    if budget is None:
        return Result("HOLD", "missing_predeclared_budget")
    if worker is None or listener is None:
        return Result("HOLD", "missing_cleanup_receipt")
    if (not listener.continuous or listener.port_quiet is not True
            or listener.observed_until_ns < listener.closed_ns + budget.listener_quiet_ns):
        return Result("HOLD", "listener_quiet_window_unproven")
    if unloaded is not None:
        after_first = unloaded.samples[0].measured_ns
        after_last = unloaded.samples[-1].measured_ns
        stable_ns = max(worker.reaped_ns, listener.closed_ns + budget.listener_quiet_ns) + budget.settle_ns
        if after_first < stable_ns:
            return Result("REJECT", "post_unload_sample_too_early")
        if after_last > listener.observed_until_ns:
            return Result("HOLD", "listener_not_observed_through_measurement")
    if any(len(values) > budget.samples for values in totals.values()):
        return Result("REJECT", "measurement_count_exceeds_budget")
    if len(totals) != 3 or any(len(values) < budget.samples for values in totals.values()):
        return Result("HOLD", "incomplete_pss_measurement")
    low, high, after = (median_low(totals[p]) for p in ("idle", "loaded", "unloaded"))
    measured = Measurement(low, high, after, high - after, after - low)
    if measured.residual_kib > budget.max_residual_kib:
        return Result("REJECT", "residual_exceeds_predeclared_budget", measured)
    if high <= low or measured.returned_kib <= 0:
        return Result("HOLD", "memory_return_not_observed", measured)
    return Result("PASS", "consistent_unload_receipt", measured)
