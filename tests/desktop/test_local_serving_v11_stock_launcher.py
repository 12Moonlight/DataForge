"""No worker/model launch in CI: real Producer + Owner, synthetic read-only facts."""
import asyncio
from contextlib import redirect_stdout
from dataclasses import replace
import io
from itertools import count
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from dataforge_workbench.local_serving_v11 import owner as linux_host, desktop_lifecycle as L
from dataforge_workbench.local_serving_v11.owner import Stop, Unavailable


# Every mocked launch represents a fresh worker incarnation, even though the
# synthetic PID is reused. Deliberate measured-worker collisions are tested
# separately by the Serve attachment suite.
_FIXTURE_BIRTH_TICKS = count(77)


def denied(*args, **kwargs):
    raise AssertionError("No worker or socket in fixture tests")


class CleanupTests(unittest.TestCase):
    def test_force_is_never_evidence(self):
        p = Mock(returncode=0)
        p.poll.return_value = None
        p.wait.side_effect = [subprocess.TimeoutExpired("fixture", 3), 0]
        with patch.object(L.guard, "refused", denied):
            self.assertFalse(L.guard._reap(p, 1234))
        p.terminate.assert_called_once()
        p.kill.assert_called_once()

    def test_independent_listener_check(self):
        p = Mock(returncode=0)
        p.poll.return_value = None
        with patch.object(L.guard, "refused", return_value=False) as refusal:
            self.assertFalse(L.guard._reap(p, 1234))
        refusal.assert_called_once_with(1234)

    def _idle_control(self, case):
        # Simulate a change during the final select(), not at the prior poll.
        # No /proc access, network, worker or real clock.
        g = L.guard
        model = Path("/fixture.gguf")
        child = Mock(pid=42, args=["fixture"])
        child.poll.return_value = None
        pins = ((1, 2), (3, 4))
        clock = Mock()
        clock.monotonic.return_value = 0
        received = False

        def read(fd, count):
            nonlocal received
            self.assertEqual((fd, count), (0, 1))
            received = True
            clock.monotonic.return_value = 60 if case == "late_request" else 59.999
            if case == "child_exit":
                child.poll.return_value = 0
            return b"" if case == "eof" else b"Q"

        def probe(receipt, plan, expected=None):
            if received:
                self.assertIs(expected, pins)
                self.assertEqual((receipt.start_ticks, receipt.listener_inode), (7, 8))
                if case == "listener_changed":
                    raise Unavailable()
                if case == "late_probe":
                    clock.monotonic.return_value = 60
            return pins

        def members(*_):
            return ["other"] if received and case == "mapping_changed" else ["original"]

        pending, wake = ([], [], []), ([0], [], [])
        data = [b"(fixture) " + b"1 " * 19 + b"7", os.fsencode(model), b"fixture\x00"]
        with patch.object(g.select, "select", side_effect=[pending, pending, wake]), \
             patch.object(g, "time", clock), patch.object(g.os, "read", read), \
             patch.object(g.os, "uname", create=True, return_value=Mock(machine="x86_64")), \
             patch.object(Path, "read_bytes", side_effect=data), \
             patch.object(g, "_listener", return_value=8), patch.object(g, "_probe", probe), \
             patch.object(g, "_properties", return_value={"slots": 1}), \
             patch.object(g, "mapped", members), redirect_stdout(io.StringIO()):
            return g._watch(child, Path("/fixture"), model, pins[1], "", 12345, {})

    def test_quit_rechecks_the_original_worker_before_accepting_control(self):
        for case in ("listener_changed", "mapping_changed", "child_exit"):
            with self.subTest(case=case), self.assertRaises(Unavailable):
                self._idle_control(case)

    def test_quit_cannot_cross_the_idle_deadline_on_read_or_revalidation(self):
        for case in ("late_request", "late_probe"):
            with self.subTest(case=case), self.assertRaises(Unavailable):
                self._idle_control(case)

    def test_immediate_quit_needs_live_identity_and_eof_never_acknowledges(self):
        self.assertTrue(self._idle_control("within_budget"))
        self.assertFalse(self._idle_control("eof"))

    def test_control_eof_is_not_quit(self):
        with patch.object(L.guard.select, "select", return_value=([0], [], [])), \
             patch.object(Path, "read_bytes", return_value=b"(worker) " + b"1 " * 20):
            self.assertFalse(L.guard._watch(Mock(pid=100), None, None, (), "", 1234, {}))

    @unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64", "Linux x86_64")
    def test_control_pipe_eof_after_spawn_before_listener_reaps_stub(self):
        # Real anonymous pipe and disposable child, not a model, HTTP or the
        # parent application. EOF occurs after Popen and before any listener.
        spawn, select = subprocess.Popen, L.guard.select.select
        child = None
        read, write = os.pipe()
        output = io.StringIO()
        with os.fdopen(read, "r", encoding="ascii") as control, os.fdopen(write, "wb") as writer:
            writer.write(json.dumps(["/fixture"] * 3 + [[1, 2, 3, 4, 5], 12345]).encode("ascii") + b"\n")
            writer.flush()

            def stub(*args, **kwargs):
                nonlocal child
                child = spawn([sys.executable, "-I", "-B", "-S", "-c",
                               "import time; time.sleep(5)"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                writer.close()
                return child

            def watch(fds, _, __, timeout):
                self.assertEqual(fds, [0])
                return select([read], [], [], timeout)

            try:
                with patch.object(L.guard.sys, "stdin", control), \
                     patch.object(L.guard, "_stage", return_value={}), \
                     patch.object(L.guard, "fingerprint", return_value=((1, 2, 3, 4, 5), L.guard.PLAN.model_sha256)), \
                     patch.object(L.guard.select, "select", watch), \
                     patch.object(L.guard, "_listener", denied), \
                     patch.object(L.guard, "refused", denied), \
                     patch.object(subprocess, "Popen", stub), redirect_stdout(output):
                    L.guard._main()
                self.assertIsNotNone(child)
                self.assertIsNotNone(child.returncode)
                with self.assertRaises(ChildProcessError):
                    os.waitpid(child.pid, os.WNOHANG)
                self.assertEqual(output.getvalue(), "")
            finally:
                if child is not None and child.poll() is None:
                    child.kill()
                    child.wait(timeout=2)

    def test_never_observed_listener_is_not_a_shutdown_receipt(self):
        child = Mock(returncode=0)
        child.poll.return_value = None
        with patch.object(L.guard, "refused", denied):
            self.assertFalse(L.guard._reap(child, None))

    def test_closed_supervisor_cannot_dispatch(self):
        s = L._Supervisor(denied)
        writer = s.writer = Mock()
        s.close()
        s.close()
        writer.close.assert_called_once()
        self.assertFalse(s.request_stop())
        self.assertFalse(s.confirmed)

    def test_close_during_stop_observation_cannot_publish_confirmation(self):
        for loss_at in (None, "wait", "listener"):
            with self.subTest(loss_at=loss_at):
                on_loss = Mock()
                supervisor = L._Supervisor(on_loss)
                scope = Mock(stamp=(1, 2, 3, 4, 5))

                def reap(*, timeout):
                    self.assertEqual(timeout, 2)
                    if loss_at == "wait":
                        supervisor.close()
                    return 0

                def listener(port):
                    self.assertEqual(port, 12345)
                    if loss_at == "listener":
                        supervisor.close()
                    return True

                def report(limit):
                    if limit == 8192:
                        return b"fixture measurement\n"
                    self.assertEqual(limit, 64)
                    self.assertTrue(supervisor.request_stop())
                    return b"stopped\n"

                with patch.object(L, "socket") as network, \
                     patch.object(L.subprocess, "Popen") as spawn, \
                     patch.object(L.guard, "_stamp", return_value=scope.stamp), \
                     patch.object(supervisor, "_measure"), \
                     patch.object(L.guard, "refused", side_effect=listener) as refusal, \
                     patch.object(L.os, "write", return_value=1) as send:
                    reservation = network.socket.return_value.__enter__.return_value
                    reservation.getsockname.return_value = (L.guard.LOOPBACK, 12345)
                    process = spawn.return_value.__enter__.return_value
                    process.poll.return_value = None
                    process.stdout.readline.side_effect = report
                    process.wait.side_effect = reap
                    supervisor._monitor(scope, Path("/fixture"), Path("/fixture.archive"))

                send.assert_called_once_with(process.stdin.fileno.return_value, b"Q")
                process.wait.assert_called_once_with(timeout=2)
                refusal.assert_called_once_with(12345)
                process.stdin.close.assert_called_once()
                self.assertTrue(supervisor.done.is_set() and supervisor.closed)
                self.assertIsNone(supervisor.writer)
                self.assertEqual(supervisor.confirmed, loss_at is None)
                self.assertEqual(on_loss.call_count, int(loss_at is not None))


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64", "Linux x86_64")
class StockTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.file = Path(self.tmp.name) / "synthetic.gguf"
        self.file.write_bytes(b"fixture")
        self.stamp, _ = L.guard.fingerprint(self.file)
        self.pins = ((1, 2, 3, 4, 5), self.stamp)
        self.token = object()
        self.live = True
        self.early = self.during_load = self.fail_stop = False
        self.selection = L.StockSelection(self.file, self.stamp, object(), object(), object(), 1,
                                          lambda: self.live, self.arm, self.revoke, self.token)
        self.supervisor = None
        self.starts = self.stops = self.revocations = 0
        self.ack = asyncio.Event()
        self.ack.set()
        self.entered = asyncio.Event()

        async def measured(s, selection, runtime, archive):
            self.starts += 1
            self.supervisor = s
            s.process = Mock()
            s.process.poll.return_value = None
            s.receipt = L.Receipt(42, next(_FIXTURE_BIRTH_TICKS), 9999, 88, str(self.file),
                                  "qa-smol", "f"*64, 123, 1)
            s.facts = replace(L.guard.PLAN)
            s.pins, s.members = self.pins, ["fixture"]
            if self.during_load:
                self.notify()

        def request_stop(s):
            self.stops += 1
            self.entered.set()
            if self.fail_stop:
                return False

            async def settle():
                await self.ack.wait()
                s.confirmed = True
                s.done.set()
            asyncio.create_task(settle())
            return True

        for obj, name, value in (
            (L._Supervisor, "start", measured),
            (L._Supervisor, "request_stop", request_stop),
            (L.guard, "mapped", lambda *_: ["fixture"]),
            (L, "_probe", lambda *_: self.pins),
            (linux_host, "_probe", lambda *_: self.pins),
            (subprocess, "Popen", denied),
            (L.guard.socket, "create_connection", denied),
        ):
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)

    def arm(self, notify):
        self.notify = notify
        if self.early:
            notify()
        return True

    def revoke(self):
        self.revocations += 1
        self.live = False

    async def launch(self, selected=None, **kw):
        return await L.launch_stock(selection=selected or self.selection, runtime=self.file,
                                    archive=self.file, **kw)

    async def test_synchronous_task_cancel_before_delivery_abandons_exact_load(self):
        from dataforge_workbench.local_serving_v11.desktop_lifecycle import StockProducerFactory

        prepare, observe = L.DesktopLeaseIntake.prepare, L.StockLease.observe
        for stage in ("factory", "after_prepare", "final_observation"):
            with self.subTest(stage=stage):
                selected = replace(self.selection)
                self.live = True
                revoked = self.revocations
                prepared, cancellations = [], []

                def cancel():
                    cancellations.append(asyncio.current_task().cancel())
                    return True  # stale success from the synchronous callback

                def on_prepare(*args, **kw):
                    producer = prepare(*args, **kw)
                    prepared.append(producer)
                    if stage == "after_prepare":
                        cancel()
                    return producer

                def on_observe(lease, binding):
                    proof = observe(lease, binding)
                    if stage == "final_observation" and lease._producer is not None:
                        cancel()
                    return proof

                factory = StockProducerFactory(
                    origin_loop=asyncio.get_running_loop(), view=selected.view, fence=selected.fence,
                    config_sha256=L.guard.CONFIG, enabled=True,
                    current=cancel if stage == "factory" else lambda: True,
                )
                with patch.object(L.DesktopLeaseIntake, "prepare", on_prepare), \
                     patch.object(L.StockLease, "observe", on_observe):
                    task = asyncio.create_task(self.launch(selected, enabled=True, intake_factory=factory))
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                self.assertEqual(cancellations, [True])
                self.assertTrue(self.supervisor.closed)
                self.assertEqual(self.revocations, revoked + 1)
                self.assertEqual(self.stops, 0)
                self.assertFalse(self.supervisor.confirmed)
                lease = self.notify.__self__
                self.assertIsNone(lease.model_id)
                self.assertFalse(await lease.quit(self.token))
                self.assertIsNone(await self.launch(selected, enabled=True, intake_factory=factory))
                if stage == "factory":
                    self.assertEqual(prepared, [])
                else:
                    self.assertEqual(len(prepared), 1)
                    self.assertTrue(prepared[0]._loss.is_set())
                    self.assertFalse(prepared[0]._stop_settled)
                    if stage == "after_prepare":
                        self.assertIsNone(lease._producer)

    async def test_exact_intake_once_and_original_idle_quit(self):
        trace, captured, early = [], {}, []
        real_prepare, real_open = L.DesktopLeaseIntake.prepare, L.DesktopProducer.open

        def factory(**kw):
            captured.update(kw)
            early.append(kw["take_offer"](kw["offer_ref"]))
            return L.DesktopLeaseIntake(**kw, enabled=True)

        def prepare(intake, ref, **scope):
            producer = real_prepare(intake, ref, **scope)
            trace.append((intake, producer))
            return producer

        with patch.object(L.DesktopProducer, "open", wraps=real_open) as opening, \
             patch.object(L.DesktopLeaseIntake, "prepare", prepare):
            lease = await self.launch(enabled=True, intake_factory=factory)
        opening.assert_called_once()
        self.assertEqual(early, [None])
        self.assertEqual(len(trace), 1)
        intake, result = trace[0]
        self.assertIs(result, lease._producer)
        self.assertIs(result._row, lease._row)
        self.assertIs(result._authority, lease)
        self.assertIs(result._row.binding, lease._binding)
        self.assertIs(captured["origin_loop"], asyncio.get_running_loop())
        self.assertIs(captured["view"], self.selection.view)
        self.assertIs(captured["fence"], self.selection.fence)
        ref = captured["offer_ref"]
        self.assertIsNone(captured["take_offer"](ref))
        self.assertIsNone(intake.prepare(ref, view=self.selection.view, fence=self.selection.fence))
        with self.assertRaises(Unavailable):
            lease._adopt(result)
        self.assertTrue(await lease.quit(self.token))
        self.assertTrue(result._stop_settled)
        self.assertEqual((self.starts, self.stops), (1, 1))

    async def test_take_is_loop_local_and_spent_before_reentrant_current(self):
        prepare = L.DesktopLeaseIntake.prepare
        capture, attempts = {}, []

        def factory(**kw):
            capture.update(kw)
            return L.DesktopLeaseIntake(**kw, enabled=True)

        def current():
            if capture.pop("reenter", False):
                attempts.append(capture["take_offer"](capture["offer_ref"]))
            return self.live

        def before(intake, ref, **scope):
            take = capture["take_offer"]
            attempts.append(take(object()))
            other = threading.Thread(target=lambda: attempts.append(take(ref)))
            other.start()
            other.join(2)
            capture["reenter"] = True
            return prepare(intake, ref, **scope)

        # Spy on construction without replacing the exact type checked by intake.
        with patch.object(L.DesktopLeaseIntake, "prepare", before), \
             patch.object(L.HostOfferedLease, "__init__", autospec=True,
                          side_effect=L.HostOfferedLease.__init__) as offered:
            lease = await self.launch(selected=replace(self.selection, current=current),
                                      enabled=True, intake_factory=factory)
        self.assertEqual(attempts, [None, None, None])
        offered.assert_called_once()
        self.assertIs(offered.call_args.args[3], lease._row.owner)
        self.assertIs(offered.call_args.args[4], lease._binding)
        self.assertTrue(await lease.quit(self.token))

    async def test_pending_retirement_before_prepare_spends_no_owner(self):
        captures = []

        def retired(**kw):
            intake = L.DesktopLeaseIntake(**kw, enabled=True)
            captures.append(intake.retire_pending(kw["offer_ref"], view=kw["view"], fence=kw["fence"]))
            return intake

        with patch.object(L.DesktopProducer, "open") as opening:
            self.assertIsNone(await self.launch(enabled=True, intake_factory=retired))
        self.assertEqual(captures, [True])
        opening.assert_not_called()
        self.assertTrue(self.supervisor.closed)
        self.assertFalse(self.supervisor.confirmed)
        self.assertEqual((self.revocations, self.stops), (1, 0))

    async def test_absent_factory_only_legacy_open_never_mixed(self):
        with patch.object(L.DesktopProducer, "open", wraps=L.DesktopProducer.open) as opening, \
             patch.object(L.DesktopLeaseIntake, "prepare") as prepare:
            lease = await self.launch(enabled=True)
            self.assertTrue(await lease.quit(self.token))
        opening.assert_called_once()
        prepare.assert_not_called()

    async def test_registration_rejected_without_standalone_fallback(self):
        self.assertIsNone(await self.launch(enabled=True, intake_factory=None))
        self.assertEqual(self.starts, 0)
        for case in ("disabled", "error", "wrong-view", "wrong-fence", "other-take", "invalid"):
            with self.subTest(case=case):
                self.live = True

                def factory(**kw):
                    if case == "error":
                        raise RuntimeError("fixture")
                    if case == "invalid":
                        return object()
                    if case.startswith("wrong-"):
                        kw[case[6:]] = object()
                    if case == "other-take":
                        kw["take_offer"] = denied
                    return L.DesktopLeaseIntake(**kw, enabled=case != "disabled")

                with patch.object(L.DesktopProducer, "open") as opening:
                    self.assertIsNone(await self.launch(selected=replace(self.selection),
                                                        enabled=True, intake_factory=factory))
                opening.assert_not_called()
                self.assertTrue(self.supervisor.closed)

    async def test_factory_blocked_does_not_delay_cleanup_on_external_loss(self):
        entered, release = threading.Event(), threading.Event()
        observations = []

        def revoke():
            entered.set()
            release.wait(2)

        def factory(**kw):
            # Simulate source loss while both the original loop and the
            # registrar's revoke path are waiting on a held registry lock.
            other = threading.Thread(target=self.notify)
            other.start()
            try:
                observations.append((entered.wait(1), self.supervisor.closed))
            finally:
                release.set()
                other.join(2)
            return L.DesktopLeaseIntake(**kw, enabled=True)

        with patch.object(L.DesktopLeaseIntake, "prepare") as prepare:
            lease = await self.launch(selected=replace(self.selection, revoke=revoke),
                                      enabled=True, intake_factory=factory)
        self.assertEqual(observations, [(True, True)])
        prepare.assert_not_called()
        self.assertIsNone(lease)
        self.assertEqual(self.stops, 0)

    async def test_loss_during_intake_and_after_prepare_never_adopted(self):
        observe, prepare = L.StockLease.observe_launch, L.DesktopLeaseIntake.prepare
        for when in ("observe", "after"):
            with self.subTest(when=when):
                self.live = True
                trace = []

                def during(lease, row):
                    result = observe(lease, row)
                    if when == "observe":
                        self.notify()
                    return result

                def after(*args, **kw):
                    producer = prepare(*args, **kw)
                    trace.append(producer)
                    if when == "after":
                        self.notify()
                    return producer

                with patch.object(L.StockLease, "observe_launch", during), \
                     patch.object(L.DesktopLeaseIntake, "prepare", after):
                    result = await self.launch(selected=replace(self.selection), enabled=True,
                        intake_factory=lambda **kw: L.DesktopLeaseIntake(**kw, enabled=True))
                self.assertIsNone(result)
                self.assertEqual(len(trace), 1)
                if when == "after":
                    self.assertTrue(trace[0]._loss.is_set())
                    self.assertIsNone(trace[0]._authority._producer)
                else:
                    self.assertIsNone(trace[0])
                self.assertTrue(self.supervisor.closed)
                self.assertEqual(self.stops, 0)

    async def test_foreign_producer_same_view_and_model_cannot_be_substituted(self):
        original = await self.launch(enabled=True)
        prepare = L.DesktopLeaseIntake.prepare
        opened = []

        def wrong(*args, **kw):
            opened.append(prepare(*args, **kw))
            return original._producer

        other = replace(self.selection, generation=2, revoke=lambda: None, quit_token=object())
        with patch.object(L.DesktopLeaseIntake, "prepare", wrong):
            result = await self.launch(selected=other, enabled=True,
                intake_factory=lambda **kw: L.DesktopLeaseIntake(**kw, enabled=True))
        self.assertIsNone(result)
        self.assertEqual(len(opened), 1)
        self.assertIsNot(opened[0]._row.owner, original._row.owner)
        self.assertTrue(opened[0]._loss.is_set())
        self.assertTrue(self.supervisor.closed)
        self.assertTrue(await original.quit(self.token))
        self.assertEqual(self.stops, 1)

    async def test_default_off_and_invalid_identity(self):
        self.assertIsNone(await self.launch())
        self.assertIsNone(await self.launch(enabled=1))
        with patch.object(L.sys, "frozen", True, create=True):
            self.assertIsNone(await self.launch(enabled=True))
        self.assertIsNone(await self.launch(replace(self.selection, generation=True), enabled=True))
        self.assertIsNone(await self.launch(replace(self.selection, view=self.selection.fence), enabled=True))
        self.assertEqual(self.starts, 0)

    def test_same_bytes_replacement_stops_before_port_reservation_and_guard(self):
        # Only the synthetic file is real. Stop even the unchanged control
        # at a mocked guard launch; neither case may publish a load receipt.
        for replaced in (False, True):
            if replaced:
                incoming = self.file.with_name("incoming.gguf")
                incoming.write_bytes(self.file.read_bytes())
                incoming.replace(self.file)
                self.assertNotEqual(self.file.lstat().st_ino, self.stamp[1])
            with self.subTest(replaced=replaced), patch.object(L, "socket") as net, \
                    patch.object(L, "subprocess") as proc:
                reserve = net.socket.return_value.__enter__.return_value
                reserve.getsockname.return_value = (L.guard.LOOPBACK, 12345)
                proc.Popen.side_effect = OSError("fixture: no guard")
                lost = Mock()
                monitor = L._Supervisor(lost)
                monitor._monitor(self.selection, self.file, self.file)
                lost.assert_called_once_with()
                self.assertTrue(monitor.done.is_set() and monitor.ready.is_set())
                self.assertIsNone(monitor.receipt)
                if replaced:
                    net.socket.assert_not_called()
                    proc.Popen.assert_not_called()
                else:
                    reserve.bind.assert_called_once_with((L.guard.LOOPBACK, 0))
                    proc.Popen.assert_called_once()

    async def test_early_loss_no_launch_even_if_replayed(self):
        self.early = True
        self.assertIsNone(await self.launch(enabled=True))
        self.early = False
        self.live = True
        self.assertIsNone(await self.launch(enabled=True))
        self.assertEqual((self.starts, self.revocations), (0, 1))

    async def test_loss_between_launch_and_ready(self):
        self.during_load = True
        self.assertIsNone(await self.launch(enabled=True))
        self.assertTrue(self.supervisor.closed)
        self.assertEqual(self.revocations, 1)

    async def test_dead_guard_at_publication_cannot_issue_lease(self):
        def probe(*args):
            self.supervisor.process.poll.return_value = 0
            return self.pins
        with patch.object(L, "_probe", probe):
            self.assertIsNone(await self.launch(enabled=True))
        self.assertEqual(self.revocations, 1)
        self.assertTrue(self.supervisor.closed)

    async def test_kernel_birth_and_listener_mismatch_never_publish(self):
        for field in ("start_ticks", "listener_inode"):
            with self.subTest(field=field):
                self.live = True

                def probe(receipt, *args):
                    if getattr(receipt, field) != 12345:
                        raise Unavailable()
                    return self.pins
                with patch.object(L, "_probe", probe), \
                     patch.object(L.DesktopProducer, "open") as publish:
                    self.assertIsNone(await self.launch(selected=replace(self.selection), enabled=True))
                publish.assert_not_called()
                self.assertTrue(self.supervisor.closed)

    async def test_replacement_during_final_probe_cannot_publish_the_load(self):
        incoming = self.file.with_name("incoming.gguf")
        incoming.write_bytes(self.file.read_bytes())

        def probe(*_):
            # The real probe samples the file before finishing its listener checks.
            if self.notify.__self__._producer is not None:
                incoming.replace(self.file)
            return self.pins

        with patch.object(L, "_probe", probe):
            lease = await self.launch(enabled=True)
        self.assertNotEqual(self.file.lstat().st_ino, self.stamp[1])
        self.assertIsNone(lease)
        self.assertTrue(self.supervisor.closed)
        self.assertEqual((self.starts, self.revocations, self.stops), (1, 1, 0))

    async def test_replacement_in_final_current_check_cannot_return_stale_model(self):
        incoming = self.file.with_name("incoming.gguf")
        incoming.write_bytes(self.file.read_bytes())
        sampled = False

        def probe(*_):
            nonlocal sampled
            sampled = True
            return self.pins

        def current():
            if sampled and incoming.exists():
                incoming.replace(self.file)
            return self.live

        lease = await self.launch(selected=replace(self.selection, current=current), enabled=True)
        self.assertEqual(lease.model_id, "df-" + L.guard.PLAN.model_sha256)
        with patch.object(L, "_probe", probe):
            result = lease.model_id
        self.assertNotEqual(self.file.lstat().st_ino, self.stamp[1])
        self.assertIsNone(result)
        self.assertTrue(self.supervisor.closed)
        self.assertIsNone(lease.model_id)
        self.assertFalse(await lease.quit(self.token))
        self.assertEqual((self.starts, self.revocations, self.stops), (1, 1, 0))

    async def test_live_receipt_is_required_after_ready(self):
        lease = await self.launch(enabled=True)
        self.assertEqual(lease.model_id, "df-" + L.guard.PLAN.model_sha256)
        self.file.write_bytes(b"replacement file")
        self.assertIsNone(lease.model_id)
        self.assertTrue(self.supervisor.closed)
        self.assertFalse(await lease.quit(self.token))

    async def test_one_lease_no_generation_or_replay(self):
        lease = await self.launch(enabled=True)
        self.assertIsNone(await self.launch(enabled=True))
        self.assertEqual(self.starts, 1)
        with self.assertRaises(Unavailable):
            lease.worker_key(lease._binding)
        self.assertFalse(lease.admit(object(), ()))
        self.assertFalse(lease.idle(object(), "fixture"))
        self.assertFalse(await lease.quit(object()))
        self.assertFalse(lease.stop(Stop(lease._binding)))
        self.assertEqual(self.stops, 0)
        self.assertTrue(await lease.quit(self.token))
        self.assertTrue(lease._producer._stop_settled)
        self.assertIsNone(lease.model_id)
        self.assertFalse(await lease.quit(self.token))
        self.assertEqual(self.stops, 1)

    async def test_synchronous_loss_without_poll(self):
        lease = await self.launch(enabled=True)
        await asyncio.to_thread(self.notify)
        self.notify()
        self.assertTrue(self.supervisor.closed)
        self.assertEqual(self.revocations, 1)
        self.assertFalse(await lease.quit(self.token))
        self.assertFalse(lease._producer._stop_settled)

    async def test_lost_during_stop_no_late_success(self):
        lease = await self.launch(enabled=True)
        self.ack.clear()
        waiter = asyncio.create_task(lease.quit(self.token))
        await self.entered.wait()
        self.notify()
        self.ack.set()
        self.assertFalse(await waiter)
        self.assertFalse(lease._valid_quit())
        self.assertFalse(lease._producer._stop_settled)

    async def test_reap_after_app_deadline_is_cleanup_only(self):
        lease = await self.launch(enabled=True)
        lease._quit = object()
        lease._quit_by = 13
        lease._stop = Stop(lease._binding)
        self.supervisor.confirmed = True
        self.supervisor.done.set()
        for at in (13, 13.5):
            with patch.object(L.time, "monotonic", return_value=at):
                self.assertFalse(lease._valid_quit())
                self.assertFalse(lease.poll_stop(lease._stop).worker_exited)
        self.assertFalse(lease._producer._stop_settled)

    async def test_cancelled_waiter_does_not_abort_retained_cleanup(self):
        lease = await self.launch(enabled=True)
        self.ack.clear()
        with patch.object(lease._producer, "verify_stopped") as verify:
            waiter = asyncio.create_task(lease.quit(self.token))
            await self.entered.wait()
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.assertTrue(lease._loss.is_set())
            self.assertTrue(self.supervisor.closed)
            self.assertEqual(self.revocations, 1)
            self.ack.set()
            await self.supervisor_settled(lease)
            verify.assert_not_called()

    async def supervisor_settled(self, lease):
        await lease._waiter
        self.assertTrue(self.supervisor.confirmed)
        self.assertFalse(lease._valid_quit())
        self.assertFalse(lease._producer._stop_settled)
        self.assertFalse(lease._row.owner._shutdown_task.cancelled())
        self.assertFalse(await lease.quit(self.token))
        self.assertEqual(self.stops, 1)

    async def test_cancel_between_shutdown_and_observer_resume_cannot_verify(self):
        lease = await self.launch(enabled=True)

        async def cancel_at_delivery(shielded, timeout):
            await shielded
            raise asyncio.CancelledError()

        with patch.object(L.asyncio, "wait_for", cancel_at_delivery), \
             patch.object(lease._producer, "verify_stopped") as verify:
            with self.assertRaises(asyncio.CancelledError):
                await lease.quit(self.token)
            self.assertIsNotNone(lease._ack)
            self.assertTrue(lease._loss.is_set())
            self.assertTrue(self.supervisor.closed)
            await self.supervisor_settled(lease)
            verify.assert_not_called()

    async def test_caller_timeout_abandons_proof_not_cleanup(self):
        lease = await self.launch(enabled=True)
        self.ack.clear()

        async def expire(shielded, timeout):
            await self.entered.wait()
            shielded.cancel()
            raise TimeoutError

        with patch.object(L.asyncio, "wait_for", expire), \
             patch.object(lease._producer, "verify_stopped") as verify:
            self.assertFalse(await lease.quit(self.token))
            self.assertTrue(lease._loss.is_set())
            self.assertTrue(self.supervisor.closed)
            self.ack.set()
            await self.supervisor_settled(lease)
            verify.assert_not_called()

    async def test_negative_dispatch_is_not_evidence(self):
        self.fail_stop = True
        lease = await self.launch(enabled=True)
        self.assertFalse(await lease.quit(self.token))
        self.assertTrue(self.supervisor.closed)
        self.assertFalse(lease._producer._stop_settled)
