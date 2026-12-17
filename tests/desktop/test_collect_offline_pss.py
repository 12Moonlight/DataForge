"""DF-027 synthetic process, phase, and cleanup controls. No actual /proc."""
from contextlib import contextmanager
from dataclasses import replace
import importlib
import os
import traceback
from pathlib import Path

import pytest


def _stat(pid, start, *, state=b"S"):
    return (f"{pid} (fixture ) internal name) ".encode() + state + b" " +
            b" ".join([b"0"] * 18 + [str(start).encode()]) + b"\n")


@pytest.fixture
def case(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "apps/desktop/scripts"))
    c = importlib.import_module("collect_offline_pss")
    boot = "deadcafe-0bad-4000-a000-feed00112233"
    app, worker = c.Process(boot, 100, 30), c.Process(boot, 102, 55)
    owner = c.Scope("a" * 40, "b" * 40, "c" * 64, "d" * 64, "run-a", app, "owner-a", 2, "unload-a")
    route = c.Listener(41000, "socket-A", "sandbox-A")
    budget = c.Budget(1, 3, 1, 200, 10, 4, 32)
    w = c.Window(owner, budget, "loaded", (app,), worker, route, 40, 65)
    return c, w


def _capture(case, *, w=None, view=None, witness=None, times=(44, 45, 46)):
    c, base = case
    w = base if w is None else w
    witness = c.Witness(w.scope, w.phase, w.old_worker, w.listener, 0, 1000) if witness is None else witness
    observe = witness if callable(witness) else lambda: witness

    class View:
        def verify_boot(self, expected):
            assert expected == w.scope.app.boot

        def verify_start(self, process):
            assert process in (w.scope.app, w.old_worker)

        def memory(self, process):
            return {w.scope.app: 80, w.old_worker: 50}[process]

    @contextmanager
    def fixture_read(rows):
        assert rows == ((w.scope.app, w.old_worker) if w.phase == "loaded" else (w.scope.app,))
        yield View() if view is None else view

    return c.collect_sample(w, observe, read=fixture_read, clock=iter(times).__next__)


def test_parses_start_with_process_name_parentheses_and_pss_not_rss(case):
    c, _ = case
    assert c._start_time(_stat(23, 123457), 23) == 123457
    assert c._pss_kib(b"Rss: 345 kB\nPss: 26 kB\nPss_Anon: 24 kB\n") == 26
    assert c._pss_kib(b"Pss:\t0 kB\n") == 0


@pytest.mark.parametrize("data", [
    b"Rss: 10 kB\nPss_Anon: 5 kB\n", b"Pss: 2 KB\n", b"Pss: -1 kB\n",
    b"Pss: 1 kB\nPss: 2 kB\n", b"Pss: 9999999999999999999 kB\n",
])
def test_invalid_or_missing_pss_is_never_zero(case, data):
    c, _ = case
    with pytest.raises(c.CaptureRefused, match="^pss_missing_or_malformed$"):
        c._pss_kib(data)


@pytest.mark.parametrize(("data", "reason"), [
    (_stat(24, 123), "invalid_process_stat"),
    (b"23 (not enough) S 0", "invalid_process_stat"),
    (_stat(23, 0), "invalid_process_stat"),
    (_stat(23, 123, state=b"Z"), "process_not_live"),
])
def test_proc_start_rejects_wrong_pid_invalid_or_exited(case, data, reason):
    c, _ = case
    with pytest.raises(c.CaptureRefused, match=reason):
        c._start_time(data, 23)


def test_explicit_read_only_pids_and_no_follow_fds(case, monkeypatch):
    c, w = case
    for name, fallback in (("O_NOFOLLOW", 1 << 20), ("O_DIRECTORY", 1 << 21), ("O_CLOEXEC", 1 << 22)):
        if not hasattr(c.os, name):
            monkeypatch.setattr(c.os, name, fallback, raising=False)
    opened, closed = [], []
    process = w.old_worker
    access_mask = getattr(os, "O_ACCMODE", os.O_WRONLY | os.O_RDWR)

    def fixture_open(name, flags, *, dir_fd=None):
        assert flags & os.O_NOFOLLOW
        assert flags & os.O_CLOEXEC
        assert flags & os.O_DIRECTORY
        assert flags & access_mask == os.O_RDONLY
        fd = len(opened) + 5
        opened.append((name, dir_fd))
        return fd

    reads = []

    def fixture_read(fd, name, cap):
        reads.append((fd, name))
        if name == "boot_id":
            return process.boot.encode()
        if name == "stat":
            return _stat(process.pid, process.started)
        return b"Pss: 50 kB\n"

    monkeypatch.setattr(c.sys, "platform", "linux")
    monkeypatch.setattr(c.os, "open", fixture_open)
    monkeypatch.setattr(c.os, "close", closed.append)
    monkeypatch.setattr(c, "_read_at", fixture_read)
    with c._linux_proc((process,)) as view:
        view.verify_boot(process.boot)
        view.verify_start(process)
        assert view.memory(process) == 50
    assert opened == [("/proc", None), ("sys", 5), ("kernel", 6), ("random", 7), ("102", 5)]
    assert reads == [(8, "boot_id"), (9, "stat"), (9, "smaps_rollup")]
    assert closed == [9, 8, 7, 6, 5]


def test_scope_and_kernel_checks_bracket_every_pss_read(case):
    c, w = case
    calls = []

    class View:
        def verify_boot(self, boot):
            calls.append(("boot", boot))

        def verify_start(self, p):
            calls.append(("start", p.pid, p.started))

        def memory(self, p):
            calls.append(("pss", p.pid))
            return 10 + p.pid

    def observe():
        calls.append(("scope", w.scope.owner_id))
        return c.Witness(w.scope, w.phase, w.old_worker, w.listener, 0, 1000)

    reading = _capture(case, view=View(), witness=observe)
    assert reading.window == w and reading.point.measured_ns == 45
    assert reading.point.processes == ((w.scope.app, 110), (w.old_worker, 112))
    assert calls == [("scope", "owner-a"), ("boot", w.scope.app.boot),
                     ("start", 100, 30), ("start", 102, 55), ("pss", 100), ("pss", 102),
                     ("start", 100, 30), ("start", 102, 55),
                     ("boot", w.scope.app.boot), ("scope", "owner-a")]


@pytest.mark.parametrize("mismatch", ["worker_start", "app_start", "boot", "permission"])
def test_no_sample_on_changed_incarnation_boot_or_unreadable_proc(case, mismatch):
    c, w = case
    starts = {}

    class View:
        boots = 0

        def verify_boot(self, boot):
            self.boots += 1
            if self.boots == 2 and mismatch == "boot":
                raise c.CaptureRefused("boot_identity_mismatch")

        def verify_start(self, process):
            starts[process] = starts.get(process, 0) + 1
            if starts[process] == 2 and ((mismatch == "worker_start" and process == w.old_worker)
                                        or (mismatch == "app_start" and process == w.scope.app)):
                raise c.CaptureRefused("process_incarnation_mismatch")

        def memory(self, process):
            if mismatch == "permission":
                raise PermissionError("CANARY: not for output")
            return 50

    with pytest.raises(c.CaptureRefused) as ex:
        _capture(case, view=View())
    assert "CANARY" not in "".join(traceback.format_exception(ex.value))


def test_failed_observer_error_never_leaks_raw_capture_material(case):
    c, _ = case

    def failed():
        raise ValueError("PRIVATE-FIXTURE-CANARY")

    with pytest.raises(c.CaptureRefused, match="^phase_observer_unavailable$") as ex:
        _capture(case, witness=failed)
    assert "PRIVATE-FIXTURE-CANARY" not in "".join(traceback.format_exception(ex.value))


def test_same_port_rebind_after_pss_is_not_the_old_listener(case):
    c, w = case
    a = c.Witness(w.scope, w.phase, w.old_worker, w.listener, 0, 1000)
    b = replace(a, listener=replace(w.listener, socket_id="different-socket"))
    with pytest.raises(c.CaptureRefused, match="phase_scope_changed"):
        _capture(case, witness=iter((a, b)).__next__)


@pytest.mark.parametrize("times", [(39, 45, 46), (44, 65, 66), (44, 45, 65), (44, 43, 46)])
def test_refuses_outside_whole_capture_window(case, times):
    c, _ = case
    with pytest.raises(c.CaptureRefused, match="outside_capture_window"):
        _capture(case, times=times)


def test_identical_scope_snapshots_without_continuous_interval_are_refused(case):
    c, w = case
    a = c.Witness(w.scope, w.phase, w.old_worker, w.listener, 40, 44)
    b = replace(a, observed_from_ns=45, observed_through_ns=45)
    with pytest.raises(c.CaptureRefused, match="phase_observation_gap"):
        _capture(case, witness=iter((a, b)).__next__)


def test_budget_required_before_access(case):
    c, w = case
    with pytest.raises(c.CaptureRefused, match="invalid_window_or_budget"):
        _capture(case, w=replace(w, budget=None))


def _cleanup(case, *, end=150):
    c, w = case
    return (c.WorkerExit(w.scope, w.old_worker, 80, False),
            c.ListenerClosure(w.scope, w.listener, 81, end, True, True))


def test_idle_loaded_unloaded_are_scoped_then_join_actual_plan(case):
    c, w = case
    idle = replace(w, phase="idle", old_worker=None, listener=None, opens_ns=10, closes_ns=29)
    unloaded = replace(w, phase="unloaded", opens_ns=90, closes_ns=140)
    worker, listener = _cleanup(case)
    proof = c.Witness(w.scope, "unloaded", w.old_worker, w.listener, 0, 1000, worker, listener)
    p = c.Plan(w.scope, w.old_worker, w.listener, w.residents, 30, 70, 100, 155, w.budget)
    i = _capture(case, w=idle, times=(20, 21, 22))
    ready = _capture(case)
    end = _capture(case, w=unloaded, witness=proof, times=(100, 101, 102))
    assert c.seal_series(p, "idle", (i,)).samples == (i.point,)
    assert c.seal_series(p, "loaded", (ready,)).samples == (ready.point,)
    assert c.seal_series(p, "unloaded", (end,)).samples == (end.point,)
    assert end.point.processes == ((w.scope.app, 80),)
    with pytest.raises(c.CaptureRefused, match="capture_scope_cannot_be_relabelled"):
        c.seal_series(p, "unloaded", (ready,))
    with pytest.raises(c.CaptureRefused, match="capture_crossed_actual_phase_boundary"):
        c.seal_series(replace(p, ready_ns=45), "loaded", (ready,))


def test_unload_blocks_seemingly_closed_port_and_changed_exit_receipt(case):
    c, w = case
    unloaded = replace(w, phase="unloaded", opens_ns=90, closes_ns=140)
    worker, listener = _cleanup(case)
    proof = c.Witness(w.scope, "unloaded", w.old_worker, w.listener, 0, 1000, worker, listener)
    with pytest.raises(c.CaptureRefused, match="exact_cleanup_unproven"):
        _capture(case, w=unloaded, witness=replace(proof, closed=replace(listener, port_quiet=None)),
                 times=(100, 101, 102))
    with pytest.raises(c.CaptureRefused, match="cleanup_window_unproven"):
        _capture(case, w=unloaded, witness=replace(proof, closed=replace(listener, observed_until_ns=100)),
                 times=(100, 101, 102))
    changed_reap = replace(proof, reaped=replace(worker, reaped_ns=81))
    with pytest.raises(c.CaptureRefused, match="cleanup_evidence_changed"):
        _capture(case, w=unloaded, witness=iter((proof, changed_reap)).__next__, times=(100, 101, 102))


def test_failed_A_requires_cleanup_then_fresh_B_even_if_numeric_pid_and_port_reused(case):
    c, a = case
    worker, listener = _cleanup(case)
    new = replace(a, scope=replace(a.scope, model_sha256="e" * 64, owner_id="owner-B",
                                   lease_generation=3, unload_id="unload-B"),
                  closes_ns=145, opens_ns=120, old_worker=replace(a.old_worker, started=117),
                  listener=replace(a.listener, socket_id="socket-B"))
    with pytest.raises(c.CaptureRefused, match="exact_cleanup_unproven"):
        c.require_retry_cut(a, worker, None, new, successor_started_ns=113)
    with pytest.raises(c.CaptureRefused, match="cleanup_window_unproven"):
        c.require_retry_cut(a, worker, listener, new, successor_started_ns=90)
    with pytest.raises(c.CaptureRefused, match="retry_not_fresh_after_cleanup"):
        c.require_retry_cut(a, worker, listener, replace(new, old_worker=a.old_worker),
                            successor_started_ns=113)
    with pytest.raises(c.CaptureRefused, match="retry_not_fresh_after_cleanup"):
        c.require_retry_cut(a, worker, listener, replace(new, listener=a.listener),
                            successor_started_ns=113)
    c.require_retry_cut(a, worker, listener, new, successor_started_ns=113)
    paired = _capture(case, w=new, times=(121, 122, 123))
    assert paired.window.scope.model_sha256 == "e" * 64
    assert paired.point.processes[-1][0] == new.old_worker
