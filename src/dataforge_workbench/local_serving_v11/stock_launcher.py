"""Opt-in Linux x86_64 stock GGUF load and idle Quit pilot.

Source/interpreter-only (frozen sidecars rejected). For a trusted native
registrar, never a renderer, CLI or public HTTP owner.
No generation admission, automatic retry, UI registration or startup hook.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import inspect
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from typing import Protocol
from weakref import WeakSet

from . import _stock_guard as guard
from .desktop_lease_intake import DesktopLeaseIntake, HostOfferedLease, TakeOffer
from .desktop_pilot_producer import (
    DesktopCreation, DesktopProducer, LaunchObservation, WorkerStopReceipt,
)
from .linux_host import LinuxHost, Receipt, _probe
from .owner import Binding, Observation, Owner, Plan, Stop, Stopped, Unavailable


@dataclass(frozen=True, slots=True, eq=False, repr=False, weakref_slot=True)
class StockSelection:
    """Native registrar grants one exact local snapshot, never a path from IPC.

    The host arms an exact, sticky loss callback (including prior loss). Native
    delivery must be fenced before calling it, independent of the Python loop.
    Neither an opaque handle nor a check here authenticates a broker peer.
    """
    model: Path
    stamp: tuple[int, ...]
    snapshot: object
    view: object
    fence: object
    generation: int
    current: Callable[[], bool]
    arm_loss: Callable[[Callable[[], None]], bool]
    revoke: Callable[[], None]
    quit_token: object


class StockIntakeFactory(Protocol):
    """Trusted native registrar constructs the #33 intake, never a renderer."""

    def __call__(self, *, offer_ref: object, origin_loop: asyncio.AbstractEventLoop,
                 view: object, fence: object, config_sha256: str,
                 take_offer: TakeOffer) -> DesktopLeaseIntake: ...


class _Standalone:
    """Only omission selects the existing source-only canary."""


_STANDALONE = _Standalone()
_PRIVATE = object()
_spent = WeakSet()
_claim = threading.Lock()


def _require_launch(valid):
    # A synchronous native callback may request cancellation and still return
    # True. With no remaining await the caller can lose the lease without an
    # exception entering launch_stock. Abort inside its cleanup boundary.
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError
    guard.check(valid)


def _claim_selection(selection):
    if type(selection) is not StockSelection:
        return False
    handles = (selection.view, selection.fence, selection.snapshot, selection.quit_token)
    if (not all(type(x) is object for x in handles) or len(set(handles)) != 4
            or type(selection.generation) is not int or not 0 < selection.generation < 2**53
            or type(selection.stamp) is not tuple or len(selection.stamp) != 5
            or not all(type(n) is int for n in selection.stamp)
            or not isinstance(selection.model, Path) or not selection.model.is_absolute()):
        return False
    with _claim:
        if selection in _spent:
            return False
        _spent.add(selection)
        return True


class _Supervisor:
    """One inherited control pipe, never shared with the worker.

    Losing the app closes its only writer. The independent guard, which is
    the actual worker parent, terminates and waits even if this loop is gone.
    An unobserved/forced shutdown never yields a positive Stop receipt.
    """

    def __init__(self, on_loss):
        self.on_loss = on_loss
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.done = threading.Event()
        self.requested = self.closed = self.confirmed = False
        self.process = None
        self.writer = self.receipt = self.pins = self.members = self.folder = self.facts = None

    def live(self):
        # An enqueued Ready record alone cannot establish that the retained
        # supervisor is still running. Recheck before use and publication.
        with self.lock:
            return (not self.closed and not self.requested and not self.done.is_set()
                    and self.process is not None and self.process.poll() is None)

    def close(self):
        with self.lock:
            self.closed = True
            if self.writer is not None:
                try:
                    self.writer.close()
                except OSError:
                    pass
                self.writer = None

    def request_stop(self):
        with self.lock:
            if self.closed or self.writer is None or self.requested:
                return False
            self.requested = True
            try:
                return os.write(self.writer.fileno(), b"Q") == 1
            except OSError:
                return False

    def _measure(self, selection, port, packet):
        pid, birth, inode, directory, members, facts = json.loads(packet)
        self.facts = Plan(**facts)
        guard.check(self.facts == guard.PLAN)
        folder = Path(directory)
        model = selection.model
        observed = {
            "pid": pid, "start_ticks": birth, "port": port, "listener_inode": inode,
            "model_alias": guard.ALIAS, "loaded_at": int(time.time()), "max_tokens": 1,
        }
        digest = guard.digest({"observed": observed, "config": guard.CONFIG,
                               "members": members, "stamp": selection.stamp,
                               "facts": facts, "generation": selection.generation,
                               "epoch": os.urandom(32).hex()})
        receipt = Receipt(**observed, receipt_sha256=digest, model_path=str(model))
        pins = _probe(receipt, guard.PLAN)
        guard.check(pins is not None and pins[1] == selection.stamp)
        guard.check(guard.mapped(Path("/proc") / str(pid), folder, model) == members)
        self.folder, self.members, self.pins, self.receipt = folder, members, pins, receipt

    def _observe(self, selection, runtime, archive):
        # Reject a stale selection off-loop before reserving a port or staging
        # the runtime. The guard still reopens, fingerprints and checks the file.
        guard.check(guard._stamp(selection.model.lstat()) == selection.stamp)
        # No shell, PATH search, inherited app secrets, stdin from a terminal or
        # app-owned log pipe. The subprocess validates fixed assets before exec.
        with socket.socket() as reserve:
            reserve.bind((guard.LOOPBACK, 0))
            port = reserve.getsockname()[1]
        request = json.dumps([str(runtime), str(archive), str(selection.model),
                              selection.stamp, port]).encode("ascii") + b"\n"
        # One atomic write into an empty Linux pipe. Loss cannot be blocked
        # waiting for the guard to read an oversized request under the lock.
        guard.check(len(request) <= 4096)
        command = [sys.executable, "-I", "-B", "-S", str(Path(guard.__file__).resolve())]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env={"LC_ALL": "C"}, cwd="/",
                              start_new_session=True) as process:
            with self.lock:
                if self.closed:
                    process.stdin.close()
                    return
                self.process = process
                self.writer = process.stdin
                self.writer.write(request)
                self.writer.flush()
            try:
                self._measure(selection, port, process.stdout.readline(8192))
                guard.check(self.live())
                self.ready.set()
                reply = process.stdout.readline(64)
                with self.lock:
                    requested = self.requested
                    proof_pending = requested and not self.closed
                if not requested:
                    self.on_loss()
                # Wait and inspect the listener without holding the shutdown lock.
                # An exact close may occur during either check; do not publish
                # evidence against a supervisor that was retired in the meantime.
                if (proof_pending and reply == b"stopped\n"
                        and process.wait(timeout=2) == 0 and guard.refused(port)):
                    with self.lock:
                        self.confirmed = self.requested and not self.closed
            finally:
                self.close()

    def _monitor(self, selection, runtime, archive):
        try:
            self._observe(selection, runtime, archive)
        except Exception:
            self.confirmed = False
        finally:
            if not self.closed or not self.confirmed:
                self.on_loss()
            self.done.set()
            self.ready.set()

    async def start(self, selection, runtime, archive):
        thread = threading.Thread(target=self._monitor, args=(selection, runtime, archive),
                                  name="stock-guard-monitor", daemon=True)
        thread.start()
        if (not await asyncio.to_thread(self.ready.wait, 25)
                or self.receipt is None or not self.live()):
            raise Unavailable()


class StockLease:
    """Private capability retained on exactly one Owner loop, including Quit."""

    def __init__(self, key, selection):
        if key is not _PRIVATE:
            raise TypeError("Use launch_stock")
        self._selected = selection
        self._loop = asyncio.get_running_loop()
        self._binding = Binding(object(), object(), object(), object(), selection.generation)
        self._supervisor = _Supervisor(self._lost)
        self._loss = threading.Event()
        self._lock = threading.Lock()
        self._notify = self._row = self._observed = self._producer = None
        self._quit = self._waiter = self._stop = self._ack = None
        self._quit_by = 0.0

    def _lost(self):
        # Called from arbitrary native threads. Wake cleanup even when this is
        # before arm_loss(), there is no renderer, or the Python UI loop stopped.
        with self._lock:
            if self._loss.is_set():
                return
            self._loss.set()
            notify = self._notify
        self._supervisor.close()
        if notify is not None:
            notify()
        # Never delay the retained cleanup or the Producer's loss event
        # behind a possibly contended registrar callback.
        try:
            self._selected.revoke()
        except (Exception, asyncio.CancelledError):
            pass

    def _current(self):
        try:
            return (not self._loss.is_set() and self._quit is None
                    and asyncio.get_running_loop() is self._loop
                    and self._selected.current() is True and not self._loss.is_set()
                    and (self._supervisor.receipt is None or self._supervisor.live()))
        except (Exception, asyncio.CancelledError):
            return False

    def _from_intake(self, factory: StockIntakeFactory):
        row, ref = self._row, object()
        taking = spent = False

        def take_offer(candidate):
            nonlocal spent
            if candidate is not ref or not taking or spent:
                return None
            try:
                if asyncio.get_running_loop() is not self._loop:
                    return None
            except RuntimeError:
                return None
            # Original loop only. Spend before even a reentrant current()
            # callback. No second lease on an uncertain handoff.
            spent = True
            _require_launch(self._current())
            return HostOfferedLease(ref, self._loop, row.owner, self._binding,
                                    row.view, row.fence, self)

        intake = factory(offer_ref=ref, origin_loop=self._loop, view=row.view,
                         fence=row.fence, config_sha256=guard.CONFIG, take_offer=take_offer)
        if inspect.iscoroutine(intake):
            intake.close()
        _require_launch(type(intake) is DesktopLeaseIntake and intake._take is take_offer
                        and self._current())
        taking = True
        try:
            producer = DesktopLeaseIntake.prepare(intake, ref, view=row.view, fence=row.fence)
        finally:
            taking = False
        _require_launch(spent)
        return producer

    def _adopt(self, producer):
        row = self._row
        _require_launch(type(producer) is DesktopProducer and self._producer is None
                        and producer._authority is self and producer._row is row
                        and row.binding is self._binding and self._observed is not None
                        and producer._witness is self._observed and self._current()
                        and producer.current(producer.grant, view=row.view, fence=row.fence))
        with self._lock:
            guard.check(self._producer is None and not self._loss.is_set() and self._supervisor.live())
            self._producer = producer  # retain exactly this provisional Producer for idle Quit

    async def _prepare(self, runtime, archive, intake_factory):
        selected, binding = self._selected, self._binding
        _require_launch(selected.arm_loss(self._lost) is True and self._current())
        await self._supervisor.start(selected, runtime, archive)
        _require_launch(self._current() and self._supervisor.receipt is not None)
        host = await LinuxHost.prepare(binding, guard.PLAN, self._supervisor.receipt, self)
        owner = Owner(binding, guard.PLAN, host)
        self._row = DesktopCreation(owner, binding, self._loop, selected.view, selected.fence,
                                    selected.snapshot, "desktop-exclusive", False)
        _require_launch(self._current())
        if intake_factory is _STANDALONE:
            producer = DesktopProducer.open(
                owner=owner, view=selected.view, fence=selected.fence, authority=self,
                config_sha256=guard.CONFIG, enabled=True)
        else:
            producer = self._from_intake(intake_factory)
        self._adopt(producer)

    @property
    def model_id(self):
        if (self._current() and self._producer is not None
                and self._producer.current(self._producer.grant, view=self._selected.view,
                                           fence=self._selected.fence)
                and self.observe(self._binding) is not None):
            return self._producer.model_id
        return None

    def creation(self, owner):
        return self._row if self._row is not None and owner is self._row.owner else None

    def arm_loss(self, creation, notify):
        with self._lock:
            if (creation is not self._row or self._notify is not None or self._loss.is_set()):
                return False
            self._notify = notify
            return True

    def observe_launch(self, creation):
        if creation is not self._row or self._observed is not None:
            return None
        proof = self.observe(self._binding)
        if proof is not None:
            snapshot = self._selected.snapshot
            self._observed = LaunchObservation(creation, snapshot, snapshot, proof)
        return self._observed

    def current(self, creation, observation):
        return (creation is self._row and observation is self._observed
                and observation is not None and self._current())

    def observe(self, binding):
        s = self._supervisor
        if (binding is not self._binding or s.closed or s.done.is_set()
                or not self._current() or s.receipt is None):
            return None
        receipt = s.receipt
        try:
            proc = Path("/proc") / str(receipt.pid)
            guard.check(guard.mapped(proc, s.folder, self._selected.model) == s.members)
            guard.check(self._selected.stamp == guard._stamp(self._selected.model.lstat()))
            guard.check(_probe(receipt, guard.PLAN, s.pins) == s.pins and self._current())
            # The probe samples the path before its remaining checks; even
            # the final current() callback may outlive a file replacement.
            guard.check(self._selected.stamp == guard._stamp(self._selected.model.lstat())
                        and s.live() and not self._loss.is_set())
        except Exception:
            self._lost()
            return None
        # A distinct measured Plan, not a shared pointer to the expected pin.
        return Observation(binding, s.facts, receipt.receipt_sha256, receipt.loaded_at,
                           True, binding.process, binding.process, True, True)

    # Load-only review: even an erroneous call through Owner cannot send a
    # prompt. The credential never leaves the supervisor/worker pair.
    def worker_key(self, binding):
        raise Unavailable()

    def admit(self, attempt, messages):
        return False

    def idle(self, attempt, completion_id):
        return False

    def authorize_quit(self, creation, authorization):
        return (self._row is not None and creation is self._row and self._current()
                and authorization is self._selected.quit_token)

    def _valid_quit(self):
        try:
            return (self._quit is not None and not self._loss.is_set()
                    and self._selected.current() is True and not self._loss.is_set()
                    and time.monotonic() < self._quit_by)
        except (Exception, asyncio.CancelledError):
            return False

    def stop(self, ticket):
        if (not self._valid_quit() or self._stop is not None or type(ticket) is not Stop
                or ticket.binding is not self._binding or self._loss.is_set()
                or asyncio.current_task() is not getattr(self._row.owner, "_shutdown_task", None)):
            return False
        self._stop = ticket
        accepted = self._supervisor.request_stop()
        return self._producer.note_stop(self._quit, authority=self, ticket=ticket, accepted=accepted)

    def poll_stop(self, ticket):
        s = self._supervisor
        if self._stop is None or ticket is not self._stop or self._ack is not None:
            return None
        if not self._valid_quit() or (s.done.is_set() and not s.confirmed):
            return Stopped(ticket, False, False)
        if not s.done.is_set():
            return None
        ack = Stopped(ticket, True, True)
        if self._producer.note_stopped(self._quit, authority=self, ack=ack):
            self._ack = ack
            return ack
        return None

    async def _settle(self):
        try:
            await self._producer.begin_shutdown(self._quit)
        finally:
            self._supervisor.close()

    async def quit(self, authorization):
        """One explicit idle Quit. A lost/abandoned waiter is never proof."""
        if (authorization is not self._selected.quit_token or not self._current()
                or self._waiter is not None or self._producer is None):
            return False
        # The existing Desktop close budget is shorter than the Owner deadline.
        # A later reap remains cleanup-only, even when the loop is still alive.
        self._quit_by = time.monotonic() + 3
        self._quit = self._producer.authorize_quit(
            self._producer.grant, view=self._selected.view,
            fence=self._selected.fence, authorization=authorization)
        if self._quit is None:
            return False
        verified = False
        try:
            # Retain only cleanup. Never give a background task authority to
            # settle proof after the original observer has left.
            self._waiter = self._loop.create_task(self._settle())
            await asyncio.wait_for(asyncio.shield(self._waiter),
                                   max(0, self._quit_by - time.monotonic()))
            if self._ack is None or not self._valid_quit() or asyncio.current_task().cancelling():
                return False
            b = self._binding
            receipt = WorkerStopReceipt(self._row, b.worker, b.process, b.listener,
                                        b.generation, self._ack)
            # Serialize local proof consumption with the native loss callback.
            # Never call the registrar's current() while holding this lock.
            with self._lock:
                if self._loss.is_set() or time.monotonic() >= self._quit_by:
                    return False
                verified = self._producer.verify_stopped(self._quit, authority=self, receipt=receipt)
                return verified
        except TimeoutError:
            return False
        finally:
            # Also covers caller cancellation. Let CancelledError propagate.
            if not verified:
                self._lost()


async def launch_stock(
    *, selection: StockSelection, runtime: Path, archive: Path, enabled: bool = False,
    intake_factory: StockIntakeFactory | _Standalone = _STANDALONE,
) -> StockLease | None:
    """Source interpreter only. A supplied registrar must succeed, never fall back.

    Its synchronous factory installs the supplied take_offer unchanged on the
    #33 intake. The supervisor alone drives prepare; no native Ready is implied.
    """
    if (enabled is not True or sys.platform != "linux" or os.uname().machine != "x86_64"
            or getattr(sys, "frozen", False)
            or (intake_factory is not _STANDALONE and not callable(intake_factory))
            or not _claim_selection(selection)):
        return None
    lease = StockLease(_PRIVATE, selection)
    try:
        await lease._prepare(runtime, archive, intake_factory)
        _require_launch(lease.model_id is not None)
        return lease
    except asyncio.CancelledError:
        lease._lost()
        raise
    except Exception:
        lease._lost()
        return None
