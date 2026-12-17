"""Opt-in DF-027 Linux PSS collection from explicitly approved process pins.

No process discovery, launch, permission changes, or end-to-end acceptance.
A separately trusted host witness attests phases and teardown; the existing
unload validator owns the final sample cadence, count and tolerance.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import os
import re
import stat
import sys
from time import monotonic_ns
from typing import Literal

from validate_offline_unload import (
    Budget, Listener, ListenerClosure, Plan, Process, PssSample, PssSeries, Scope, WorkerExit,
    _integer, _listener, _plan, _policy, _process, _scope, _series,
)

_MAX_NS = (1 << 63) - 1
_STAT_CAP, _ROLLUP_CAP, _BOOT_CAP = 16_384, 65_536, 80
_BOOT = re.compile(rb"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")


@dataclass(frozen=True, slots=True)
class Window:
    scope: Scope
    budget: Budget
    phase: Literal["idle", "loaded", "unloaded"]
    residents: tuple[Process, ...]
    old_worker: Process | None
    listener: Listener | None
    opens_ns: int
    closes_ns: int  # Exclusive authorization window, not a guessed lifecycle event.


@dataclass(frozen=True, slots=True)
class Witness:
    scope: Scope
    phase: Literal["idle", "loaded", "unloaded"]
    worker: Process | None
    listener: Listener | None
    observed_from_ns: int
    observed_through_ns: int
    reaped: WorkerExit | None = None
    closed: ListenerClosure | None = None


@dataclass(frozen=True, slots=True)
class Captured:
    window: Window
    began_ns: int
    point: PssSample


class CaptureRefused(RuntimeError):
    """Fixed reason only; do not expose raw proc data or paths."""


def _refuse(reason):
    raise CaptureRefused(reason)


def _start_time(raw: bytes, pid: int) -> int:
    # comm can contain spaces and right parentheses; parse from its closing delimiter.
    prefix = str(pid).encode("ascii") + b" ("
    marker = raw.rfind(b") ")
    if not raw.startswith(prefix) or marker < len(prefix):
        _refuse("invalid_process_stat")
    fields = raw[marker + 2:].split()
    if len(fields) < 20 or len(fields[0]) != 1 or re.fullmatch(rb"[0-9]{1,19}", fields[19]) is None:
        _refuse("invalid_process_stat")
    if fields[0] in (b"Z", b"X", b"x"):
        _refuse("process_not_live")
    result = int(fields[19])
    if not 1 <= result <= _MAX_NS:
        _refuse("invalid_process_stat")
    return result


def _pss_kib(raw: bytes) -> int:
    rows = [re.fullmatch(rb"Pss:[ \t]*([0-9]{1,19})[ \t]+kB[ \t]*", x)
            for x in raw.splitlines() if x.startswith(b"Pss:")]
    if len(rows) != 1 or rows[0] is None:
        _refuse("pss_missing_or_malformed")
    pss = int(rows[0].group(1))
    if pss > _MAX_NS:
        _refuse("pss_missing_or_malformed")
    return pss


def _read_at(fd: int, name: str, cap: int) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    target = os.open(name, flags, dir_fd=fd)
    try:
        if not stat.S_ISREG(os.fstat(target).st_mode):
            _refuse("not_proc_regular_file")
        chunks = bytearray()
        while len(chunks) <= cap:
            block = os.read(target, cap + 1 - len(chunks))
            if not block:
                return bytes(chunks)
            chunks.extend(block)
        _refuse("proc_record_oversize")
    finally:
        os.close(target)


class _BoundProc:
    def __init__(self, boot_fd, process_fds):
        self._boot_fd, self._process_fds = boot_fd, process_fds

    def verify_boot(self, expected):
        raw = _read_at(self._boot_fd, "boot_id", _BOOT_CAP).strip()
        if _BOOT.fullmatch(raw) is None or raw != expected.encode("ascii"):
            _refuse("boot_identity_mismatch")

    def verify_start(self, process):
        data = _read_at(self._process_fds[process], "stat", _STAT_CAP)
        if _start_time(data, process.pid) != process.started:
            _refuse("process_incarnation_mismatch")

    def memory(self, process):
        return _pss_kib(_read_at(self._process_fds[process], "smaps_rollup", _ROLLUP_CAP))


@contextmanager
def _linux_proc(processes):
    if not sys.platform.startswith("linux"):
        _refuse("linux_proc_required")
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    # Only fixed directory components and caller-specified validated PIDs.
    with ExitStack() as stack:
        root = os.open("/proc", directory)
        stack.callback(os.close, root)
        component = root
        for name in ("sys", "kernel", "random"):
            component = os.open(name, directory, dir_fd=component)
            stack.callback(os.close, component)
        fds = {}
        for process in processes:
            fd = os.open(str(process.pid), directory, dir_fd=root)
            stack.callback(os.close, fd)
            fds[process] = fd
        yield _BoundProc(component, fds)


def _approved_boot(value):
    return type(value) is str and value.isascii() and _BOOT.fullmatch(value.encode("ascii")) is not None


def _window(value):
    if (type(value) is not Window or not _scope(value.scope)
            or value.phase not in ("idle", "loaded", "unloaded")
            or type(value.residents) is not tuple or not 1 <= len(value.residents) <= 16
            or not all(_process(row) for row in value.residents)
            or value.scope.app not in value.residents
            or not _approved_boot(value.scope.app.boot)
            or not _integer(value.opens_ns, 1) or not _integer(value.closes_ns, 1)
            or value.opens_ns >= value.closes_ns
            or not _policy(value.budget, value.opens_ns)):
        _refuse("invalid_window_or_budget")
    if value.phase == "idle":
        if value.listener is not None or value.old_worker is not None:
            _refuse("idle_must_not_relabel_active_resources")
    elif not _listener(value.listener) or not _process(value.old_worker):
        _refuse("missing_scope_resources")
    rows = (*value.residents, value.old_worker) if value.old_worker is not None else value.residents
    if len({p.pid for p in rows}) != len(rows) or any(p.boot != value.scope.app.boot for p in rows):
        _refuse("invalid_scope_process_set")
    return rows if value.phase == "loaded" else value.residents


def _cleanup(scope, budget, worker, listener, reaped, closed, *, through):
    if (type(reaped) is not WorkerExit or type(closed) is not ListenerClosure
            or reaped.scope != scope or closed.scope != scope
            or reaped.worker != worker or closed.listener != listener
            or reaped.forced is not False or closed.continuous is not True
            or closed.port_quiet is not True
            or not _integer(reaped.reaped_ns, 1) or not _integer(closed.closed_ns, 1)
            or not _integer(closed.observed_until_ns, 1)):
        _refuse("exact_cleanup_unproven")
    stable = max(reaped.reaped_ns, closed.closed_ns + budget.listener_quiet_ns) + budget.settle_ns
    if stable > through or closed.observed_until_ns < through:
        _refuse("cleanup_window_unproven")
    return stable


def _witness(window, proof, *, since, through):
    if (type(proof) is not Witness or proof.scope != window.scope
            or proof.phase != window.phase or proof.worker != window.old_worker
            or proof.listener != window.listener):
        _refuse("phase_scope_changed")
    if (not _integer(proof.observed_from_ns, 0, since)
            or not _integer(proof.observed_through_ns, through, _MAX_NS)):
        _refuse("phase_observation_gap")
    if window.phase == "unloaded":
        _cleanup(window.scope, window.budget, window.old_worker, window.listener,
                 proof.reaped, proof.closed, through=through)
    elif proof.reaped is not None or proof.closed is not None:
        _refuse("unexpected_cleanup_evidence")


def _observe(observer):
    try:
        return observer()
    except Exception:
        raise CaptureRefused("phase_observer_unavailable") from None


def collect_sample(window: Window, observe, *, read=_linux_proc, clock=monotonic_ns) -> Captured:
    """Return one PSS sample, or refuse it without partial data.

    A genuine separately approved procfs mount and independently trusted,
    current phase observer are prerequisites. One monotonic clock is shared with
    the observer. Test injection is fixture-only. This synchronous reader
    refuses a late result but does not interrupt a blocked kernel read. Process
    PSS reads are sequential, not atomic; a sampled maximum is not a peak.
    """
    rows = _window(window)
    before = clock()
    if not _integer(before, window.opens_ns, window.closes_ns - 1):
        _refuse("outside_capture_window")
    try:
        first = _observe(observe)
        _witness(window, first, since=before, through=before)
        with read(rows) as view:
            view.verify_boot(window.scope.app.boot)
            for process in rows:
                view.verify_start(process)
            measured = tuple((process, view.memory(process)) for process in rows)
            for process in rows:
                view.verify_start(process)
            view.verify_boot(window.scope.app.boot)
        after = clock()
        if not _integer(after, before, window.closes_ns - 1):
            _refuse("outside_capture_window")
        last = _observe(observe)
        _witness(window, last, since=before, through=after)
        if window.phase == "unloaded" and (first.reaped != last.reaped or first.closed.closed_ns != last.closed.closed_ns):
            _refuse("cleanup_evidence_changed")
        accepted = clock()
        if not _integer(accepted, after, window.closes_ns - 1):
            _refuse("outside_capture_window")
        if any(not _integer(kib) for _, kib in measured):
            _refuse("pss_missing_or_malformed")
        return Captured(window, before, PssSample(after, measured))
    except OSError:
        raise CaptureRefused("proc_or_observer_unavailable") from None


def seal_series(plan: Plan, phase: Literal["idle", "loaded", "unloaded"],
                captured: tuple[Captured, ...]) -> PssSeries:
    """Bind measured metadata to observed (not projected) final phase boundaries."""
    if (not _plan(plan) or plan.budget is None or phase not in ("idle", "loaded", "unloaded")
            or type(captured) is not tuple or not 1 <= len(captured) <= plan.budget.samples):
        _refuse("invalid_final_scope")
    points = []
    for reading in captured:
        if type(reading) is not Captured or type(reading.point) is not PssSample:
            _refuse("invalid_captured_point")
        window = reading.window
        _window(window)
        worker, listener = (None, None) if phase == "idle" else (plan.worker, plan.listener)
        if (window.scope, window.phase, window.budget, window.residents,
                window.old_worker, window.listener) != (
                plan.scope, phase, plan.budget, plan.residents, worker, listener):
            _refuse("capture_scope_cannot_be_relabelled")
        end = reading.point.measured_ns
        if (not _integer(reading.began_ns, window.opens_ns, window.closes_ns - 1)
                or not _integer(end, reading.began_ns, window.closes_ns - 1)
                or (phase == "idle" and end >= plan.ready_ns)
                or (phase == "loaded" and not plan.ready_ns <= reading.began_ns <= end < plan.unload_ns)
                or (phase == "unloaded" and not plan.unload_ns <= reading.began_ns <= end <= plan.measured_by_ns)):
            _refuse("capture_crossed_actual_phase_boundary")
        points.append(reading.point)
    series = PssSeries(plan.scope, phase, tuple(points))
    problem, _ = _series(plan, series, phase)
    if problem is not None:
        _refuse(problem)
    return series


def require_retry_cut(failed: Window, reaped: WorkerExit | None, closed: ListenerClosure | None,
                      successor: Window, *, successor_started_ns: int) -> None:
    """Check the handoff from a failed A with known resources; never launch B."""
    _window(failed)
    _window(successor)
    if (failed.phase != "loaded" or successor.phase != "loaded"
            or not _integer(successor_started_ns, 1)):
        _refuse("missing_failed_scope")
    stable = _cleanup(failed.scope, failed.budget, failed.old_worker, failed.listener, reaped, closed,
                      through=successor_started_ns)
    if (min(reaped.reaped_ns, closed.closed_ns) < failed.opens_ns
            or successor_started_ns <= max(stable, failed.closes_ns)
            or successor.opens_ns < successor_started_ns
            or successor.old_worker == failed.old_worker or successor.listener == failed.listener
            or successor.scope.app != failed.scope.app or successor.scope.build_sha != failed.scope.build_sha
            or successor.scope.tree_sha != failed.scope.tree_sha
            or successor.scope.run_id != failed.scope.run_id
            or successor.scope.runtime_sha256 != failed.scope.runtime_sha256
            or successor.scope.owner_id == failed.scope.owner_id
            or successor.scope.lease_generation <= failed.scope.lease_generation
            or successor.scope.unload_id == failed.scope.unload_id
            or successor.scope.model_sha256 == failed.scope.model_sha256):
        _refuse("retry_not_fresh_after_cleanup")
