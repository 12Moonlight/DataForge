"""Private #16 Linux CPU producer intake; not a launcher, authority, or transport."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import re
from threading import Event as Loss, Lock
from typing import Protocol
from weakref import WeakSet, WeakValueDictionary

from .desktop_pilot_session import DesktopSession, ExclusiveOwnerLease, Result
from .entrypoint import review_plan
from .linux_host import LinuxHost, Receipt
from .owner import Attempt, Binding, Observation, Owner, Plan, Stop, Stopped

_SHA = re.compile(r"[0-9a-f]{64}\Z")
_MISSING = object()
_PRIVATE = object()
_CLAIM_LOCK = Lock()
_SPENT: WeakSet[Owner] = WeakSet()
_LIVE_WORKER_ROUTES: WeakValueDictionary[tuple[int, int], Owner] = WeakValueDictionary()


def _claim_owner_route(owner: Owner) -> bool:
    """Spend an exact Owner; reject concurrent claims for a measured Linux worker."""
    host = owner._host
    worker = None
    if type(host) is LinuxHost:
        receipt = getattr(host, "_receipt", None)
        if (type(receipt) is not Receipt or type(receipt.pid) is not int or receipt.pid <= 0
                or type(receipt.start_ticks) is not int or receipt.start_ticks <= 0):
            return False
        # The Owner's concrete host owns this independently measured incarnation.
        # This key only denies duplicate claims; it is never an authority.
        worker = receipt.pid, receipt.start_ticks
    with _CLAIM_LOCK:
        if owner in _SPENT or (worker is not None and worker in _LIVE_WORKER_ROUTES):
            return False
        _SPENT.add(owner)
        if worker is not None:
            _LIVE_WORKER_ROUTES[worker] = owner
        return True


@dataclass(frozen=True, eq=False, slots=True, repr=False)
class DesktopCreation:
    """Immutable lookup from the trusted creation ledger, not a UI/wire type."""
    owner: Owner
    binding: Binding
    origin_loop: asyncio.AbstractEventLoop
    view: object
    fence: object  # original native document/transport lifetime capability
    approved_snapshot: object  # identity of the exact immutable selected/open artifact
    route: str
    ever_published_http: bool


@dataclass(frozen=True, eq=False, slots=True, repr=False)
class LaunchObservation:
    """Native independent measurement and live mapping after the fence was armed."""
    creation: DesktopCreation
    opened_snapshot: object
    mapped_snapshot: object
    load: Observation


@dataclass(frozen=True, eq=False, slots=True, repr=False)
class WorkerStopReceipt:
    """Obtained from the original Native Authority, never from UI/HTTP/drained."""
    creation: DesktopCreation
    worker: object
    process: object
    worker_listener: object
    generation: int
    ack: Stopped


class DesktopAuthority(Protocol):
    """Private native host capability; no implementation or default on this base.

    Only a trusted composition root can supply this interface. The same native
    fence must guard registry publication/delivery and atomic Host admission.
    Before notifying Python of loss, revoke that fence natively. All callbacks
    here except the supplied loss notifier run on the original Owner loop.
    """
    def creation(self, owner: Owner) -> DesktopCreation | None: ...
    def arm_loss(self, creation: DesktopCreation, notify: Callable[[], None]) -> bool: ...
    def observe_launch(self, creation: DesktopCreation) -> LaunchObservation | None: ...
    def current(self, creation: DesktopCreation, observation: LaunchObservation) -> bool: ...
    def authorize_quit(self, creation: DesktopCreation, authorization: object) -> bool: ...


def _on_loop(loop) -> bool:
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


def _plan_matches(actual, expected) -> bool:
    # Dataclass equality treats True and 1 alike: require exact scalar types.
    return (type(actual) is Plan
            and all(type(getattr(actual, n)) is type(getattr(expected, n))
                    for n in Plan.__dataclass_fields__)
            and actual == expected)


def _load_matches(row, witness, expected) -> bool:
    if (type(witness) is not LaunchObservation or witness.creation is not row
            or witness.opened_snapshot is not row.approved_snapshot
            or witness.mapped_snapshot is not witness.opened_snapshot):
        return False
    load, b = witness.load, row.binding
    excluded = {expected.config_sha256, expected.model_sha256, expected.template_sha256,
                expected.archive_sha256, expected.manifest_sha256, expected.executable_sha256,
                "0" * 64}
    return (type(load) is Observation and load.binding is b
            and load.facts is not getattr(row.owner, "_plan", _MISSING)
            and _plan_matches(load.facts, expected)
            and load.worker_process is b.process and load.listener_process is b.process
            and load.process_live is True and load.mapped_source_verified is True
            and load.executable_verified is True and type(load.loaded_at) is int
            and 0 < load.loaded_at < 2**53 and type(load.receipt_sha256) is str
            and _SHA.fullmatch(load.receipt_sha256) is not None
            and load.receipt_sha256 not in excluded)


class DesktopProducer:
    """One explicitly verified Desktop-owned load, at most one attempt.

    Neither a Grant nor current() is cross-language authorization. The native
    recipient must fence its own commit and accept no late delivery after loss.
    """

    def __init__(self, key, row, authority, loss):
        if key is not _PRIVATE:
            raise TypeError("Use DesktopProducer.open")
        self._row, self._authority, self._loss = row, authority, loss
        self._grant = object()
        self._witness = self._lease = self._session = None
        self._quit = self._dispatch = self._stop_ack = None
        self._checking = self._quit_check = self._quit_started = self._stop_settled = False

    @property
    def grant(self) -> object:
        return self._grant

    @property
    def model_id(self) -> str:
        return self._lease.model_id

    @classmethod
    def open(cls, *, owner: Owner, view: object, fence: object,
             authority: DesktopAuthority | None = None, config_sha256: str,
             enabled: bool = False) -> DesktopProducer | None:
        if (cls is not DesktopProducer or enabled is not True or authority is None
                or type(owner) is not Owner or type(view) is not object or type(fence) is not object
                or view is fence):
            return None
        try:
            expected = review_plan(config_sha256=config_sha256)
            row = authority.creation(owner)
            if (type(row) is not DesktopCreation or row.owner is not owner
                    or row.view is not view or row.fence is not fence or not _on_loop(row.origin_loop)
                    or type(row.route) is not str or row.route != "desktop-exclusive"
                    or row.ever_published_http is not False or type(row.approved_snapshot) is not object
                    or type(row.binding) is not Binding
                    or getattr(owner, "_binding", _MISSING) is not row.binding
                    or getattr(owner, "_active", _MISSING) is not None
                    or getattr(owner, "_enabled", _MISSING) is not True
                    or getattr(owner, "_closing", _MISSING) is not False
                    or getattr(owner, "_failed", _MISSING) is not False
                    or not _plan_matches(getattr(owner, "_plan", _MISSING), expected)):
                return None
            # Quarantine this Owner after any armed/possibly armed intake. Do
            # not recover through a second observer, HTTP facade, or R2.
            if not _claim_owner_route(owner):
                return None
            loss = Loss()
            producer = cls(_PRIVATE, row, authority, loss)
            authorized = False
            try:
                if authority.arm_loss(row, loss.set) is not True or loss.is_set():
                    return None
                witness = authority.observe_launch(row)
                if loss.is_set() or not _load_matches(row, witness, expected):
                    return None
                producer._witness = witness
                model = "df-" + expected.model_sha256
                if (not producer.current(producer.grant, view=view, fence=fence)
                        or getattr(owner, "_active", _MISSING) is not None
                        or owner.discover() != (model, witness.load.loaded_at)
                        or not producer._same_load()):
                    return None
                lease = ExclusiveOwnerLease(owner, row.binding, model, view)
                producer._lease = lease
                session = DesktopSession.open(lease, view=view, current_exclusive=producer._current_lease)
                if session is None or loss.is_set():
                    return None
                producer._session = session
                authorized = True
                return producer
            finally:
                if not authorized:
                    loss.set()  # no callbacks or Owner actions, even for partial arm
        except (Exception, asyncio.CancelledError):
            return None

    def _exact(self, grant, view, fence) -> bool:
        return (grant is self._grant and view is self._row.view and fence is self._row.fence
                and _on_loop(self._row.origin_loop)
                and getattr(self._row.owner, "_binding", _MISSING) is self._row.binding)

    def current(self, grant, *, view, fence) -> bool:
        if (not self._exact(grant, view, fence) or self._loss.is_set()
                or self._quit is not None or self._checking):
            return False
        self._checking = True
        try:
            ok = (self._authority.creation(self._row.owner) is self._row
                  and not self._loss.is_set()
                  and self._authority.current(self._row, self._witness) is True)
        except (Exception, asyncio.CancelledError):
            ok = False
        finally:
            self._checking = False
        # The callback can synchronously revoke its exact source.
        if not ok or not self._exact(grant, view, fence) or self._quit is not None:
            self._loss.set()
        return not self._loss.is_set()

    def _same_load(self) -> bool:
        load = self._witness.load
        return getattr(self._row.owner, "_proof", _MISSING) == (load.receipt_sha256, load.loaded_at)

    def _current_lease(self, lease) -> bool:
        return lease is self._lease and self._same_load() and self.current(
            self._grant, view=self._row.view, fence=self._row.fence
        )

    def start(self, grant, *, view, fence, messages) -> Attempt | None:
        if not self._exact(grant, view, fence) or self._loss.is_set():
            return None
        # The native authority must recheck the same fence atomically at
        # actual reservation; this Python read cannot linearize native admit.
        return self._session.start(self._lease, view=view, messages=messages)

    def poll(self, grant, *, view, fence, attempt: Attempt) -> Result:
        if not self._exact(grant, view, fence):
            return Result("stale")
        if self._loss.is_set():
            return Result("held")
        return self._session.poll(self._lease, view=view, attempt=attempt)

    def retire(self, grant, *, view, fence) -> bool:
        """Local revoke only; native caller must separately close its fence."""
        if not self._exact(grant, view, fence):
            return False
        self._loss.set()
        return self._session.retire(self._lease, view=view)

    def authorize_quit(self, grant, *, view, fence, authorization: object) -> object | None:
        """Separately authenticated original app Quit, even after mailbox loss."""
        owner = self._row.owner
        if (not self._exact(grant, view, fence) or type(authorization) is not object
                or self._quit is not None or self._quit_check
                or getattr(owner, "_active", _MISSING) is not None
                or getattr(owner, "_shutdown_task", _MISSING) is not None):
            return None
        self._quit_check = True
        try:
            accepted = (self._authority.creation(owner) is self._row
                        and self._authority.authorize_quit(self._row, authorization) is True)
        except (Exception, asyncio.CancelledError):
            accepted = False
        finally:
            self._quit_check = False
        if (not accepted or not self._exact(grant, view, fence)
                or getattr(owner, "_active", _MISSING) is not None
                or getattr(owner, "_shutdown_task", _MISSING) is not None):
            return None
        self._loss.set()
        self._quit = object()
        return self._quit

    async def begin_shutdown(self, quit: object) -> None:
        """Begin at most once. A cancelled waiter cannot cancel Owner's retained task.

        Deliberately returns no success value. Only the causal Stop receipt
        evaluated against a completed original Owner task can establish proof.
        """
        if (quit is None or quit is not self._quit or self._quit_started
                or not self._exact(self._grant, self._row.view, self._row.fence)
                or getattr(self._row.owner, "_active", _MISSING) is not None
                or getattr(self._row.owner, "_shutdown_task", _MISSING) is not None):
            return
        self._quit_started = True
        await self._row.owner.shutdown()

    def note_stop(self, quit: object, *, authority: DesktopAuthority, ticket: Stop,
                  accepted: bool) -> bool:
        """Only actual native Stop-dispatch callback on the retained Quit task."""
        owner = self._row.owner
        if (quit is None or quit is not self._quit or not self._quit_started
                or authority is not self._authority or self._dispatch is not None
                or not self._exact(self._grant, self._row.view, self._row.fence)
                or type(ticket) is not Stop or ticket.binding is not self._row.binding):
            return False
        task = getattr(owner, "_shutdown_task", _MISSING)
        if not isinstance(task, asyncio.Task) or asyncio.current_task() is not task:
            return False
        self._dispatch = (task, ticket, accepted is True)
        return accepted is True

    def note_stopped(self, quit: object, *, authority: DesktopAuthority, ack: Stopped) -> bool:
        """Retain the original positive ACK returned by the running native Stop probe."""
        if (quit is None or quit is not self._quit or authority is not self._authority
                or self._dispatch is None or self._stop_ack is not None
                or not self._exact(self._grant, self._row.view, self._row.fence)):
            return False
        task, ticket, accepted = self._dispatch
        if (not accepted or asyncio.current_task() is not task or type(ack) is not Stopped
                or ack.stop is not ticket or ack.worker_exited is not True
                or ack.worker_port_closed is not True):
            return False
        self._stop_ack = ack
        return True

    def verify_stopped(self, quit: object, *, authority: DesktopAuthority,
                       receipt: WorkerStopReceipt) -> bool:
        """True only for separately supplied, exact, once-consumed native evidence."""
        if (quit is None or quit is not self._quit or not self._quit_started
                or authority is not self._authority or self._dispatch is None or self._stop_settled
                or not self._exact(self._grant, self._row.view, self._row.fence)):
            return False
        owner, binding = self._row.owner, self._row.binding
        task, ticket, accepted = self._dispatch
        if (not accepted or getattr(owner, "_shutdown_task", _MISSING) is not task
                or not task.done() or task.cancelled()):
            return False
        try:
            if task.result() is not True:
                return False
        except (Exception, asyncio.CancelledError):
            return False
        if (type(receipt) is not WorkerStopReceipt or receipt.creation is not self._row
                or receipt.worker is not binding.worker or receipt.process is not binding.process
                or receipt.worker_listener is not binding.listener or type(receipt.generation) is not int
                or receipt.generation != binding.generation or type(receipt.ack) is not Stopped
                or receipt.ack is not self._stop_ack or receipt.ack.stop is not ticket or receipt.ack.worker_exited is not True
                or receipt.ack.worker_port_closed is not True
                or getattr(owner, "_active", _MISSING) is not None):
            return False
        self._stop_settled = True
        return True
