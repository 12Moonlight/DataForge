"""Desktop lease, cancellation, profile and stock bootstrap lifecycle."""
from __future__ import annotations

import asyncio
import errno
import inspect
import json
import math
import os
import re
import select
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from asyncio import CancelledError
from collections.abc import Callable
from contextlib import suppress
from contextvars import Context
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from threading import TIMEOUT_MAX, Event, Lock, Thread, Timer, get_ident
from threading import Event as Loss
from types import CoroutineType
from typing import Literal, Protocol, TypeVar
from weakref import ReferenceType, WeakSet, WeakValueDictionary, ref

from . import entrypoint as guard
from .entrypoint import ReviewSession, review_plan
from .owner import (
    Attempt,
    Binding,
    Cancel,
    Event as OwnerEvent,
    Idle,
    LinuxHost,
    NativeCancel,
    Observation as LoadObservation,
    Owner,
    Plan,
    Receipt,
    Stop,
    Stopped,
    SubmissionUnconfirmed,
    Unavailable,
    _hex,
    _native_plan,
    _probe,
)
from .server import LocalServer, _ProfileCopyScope, _ProfileGrant, _ProfileTicket
from .tool_runtime import SelectedToolRuntime, ToolLoad, ToolProfile

# Pilot session
# Private Linux Desktop one-shot adapter. No listener, worker, or default registrar.

@dataclass(frozen=True, eq=False, slots=True, repr=False)
class ExclusiveOwnerLease:
    """Trusted registrar input, not a wire type or attestation mechanism.

    The registrar created/verified this Owner with this exact Binding and keeps
    it exclusively Desktop-owned on the serialized owner loop, including
    during/quarantined after a lost lease. Never wrap a shared or HTTP Owner.
    """
    owner: Owner
    binding: Binding
    model_id: str
    view: object  # exact authenticated native document/generation, never a string ID
    _spent: bool = field(default=False, init=False)
    _issued_thread: int = field(default_factory=get_ident, init=False)


@dataclass(frozen=True, slots=True, repr=False)
class Result:
    kind: Literal["stale", "pending", "delta", "stop", "length", "held", "quiet"]
    text: str = ""


Guard = Callable[[ExclusiveOwnerLease], bool]
_PILOT_SESSION_PRIVATE = object()
_PILOT_SESSION_MISSING = object()
_ADOPTION_LOCK = Lock()
_ADOPTED: WeakSet[Owner] = WeakSet()
_PILOT_SESSION_MODEL = re.compile(r"df-[0-9a-f]{64}\Z")


class DesktopSession:
    """Use open() with an externally verified lease; dispatch exactly one chat."""

    def __init__(self, key, lease: ExclusiveOwnerLease, current_exclusive: Guard):
        if key is not _PILOT_SESSION_PRIVATE:
            raise TypeError("Use the verified Desktop lease path")
        self._lease, self._check = lease, current_exclusive
        self._thread = get_ident()
        self._state = "fresh"
        self._busy = self._retired = False
        self._attempt: Attempt | None = None

    @classmethod
    def open(cls, lease: ExclusiveOwnerLease | None, *, view: object,
             current_exclusive: Guard | None) -> DesktopSession | None:
        if (cls is not DesktopSession or type(lease) is not ExclusiveOwnerLease
                or type(lease.owner) is not Owner or type(lease.binding) is not Binding
                or type(view) is not object or lease.view is not view
                or lease._issued_thread != get_ident() or not callable(current_exclusive)
                or type(lease.model_id) is not str or not _PILOT_SESSION_MODEL.fullmatch(lease.model_id)):
            return None
        # One adoption per exact local Owner, including failed activation.
        # No wait on host and no callbacks while this lock is held.
        with _ADOPTION_LOCK:
            if lease._spent or lease.owner in _ADOPTED:
                return None
            object.__setattr__(lease, "_spent", True)
            _ADOPTED.add(lease.owner)
        session = cls(_PILOT_SESSION_PRIVATE, lease, current_exclusive)
        if not session._current() or session._owner_turn() is not None:
            return None
        return session

    def _request(self, lease: ExclusiveOwnerLease, view: object) -> bool:
        return (lease is self._lease and view is lease.view and get_ident() == self._thread)

    def _owner_turn(self) -> object:
        # Read-only check of the two pinned 354f173 Owner fields. There is no
        # scoped Desktop accessor on that baseline. Missing fields fail closed;
        # this is defense in depth, not a substitute for trusted exclusivity.
        return getattr(self._lease.owner, "_active", _PILOT_SESSION_MISSING)

    def _binding_matches(self) -> bool:
        return getattr(self._lease.owner, "_binding", _PILOT_SESSION_MISSING) is self._lease.binding

    def _current(self) -> bool:
        if self._retired or not self._binding_matches():
            return False
        try:
            granted = self._check(self._lease) is True
        except (Exception, CancelledError):
            return False
        return granted and not self._retired and self._binding_matches()

    def start(self, lease: ExclusiveOwnerLease, *, view: object,
              messages: tuple[tuple[str, str], ...]) -> Attempt | None:
        if not self._request(lease, view) or self._busy or self._state != "fresh":
            return None
        self._busy = True
        self._state = "held"  # consume only dispatch, including uncertain failures
        try:
            if not self._current() or self._owner_turn() is not None:
                return None
            try:
                handle = lease.owner.start(lease.model_id, messages)
            except SubmissionUnconfirmed as exc:
                if type(exc.handle) is Attempt and exc.handle.binding is lease.binding:
                    self._attempt = exc.handle  # retained identity; no retry/display
                return None
            except (Exception, CancelledError):
                return None
            if type(handle) is not Attempt or handle.binding is not lease.binding:
                return None
            self._attempt = handle
            if not self._current() or self._owner_turn() is not handle:
                return None
            self._state = "active"
            return handle
        finally:
            self._busy = False

    def poll(self, lease: ExclusiveOwnerLease, *, view: object, attempt: Attempt) -> Result:
        if (not self._request(lease, view) or type(attempt) is not Attempt
                or attempt is not self._attempt or attempt.binding is not lease.binding or self._busy):
            return Result("stale")
        if self._state == "held":
            return Result("held")
        if self._state != "active":
            return Result("quiet")
        self._busy = True
        try:
            if not self._current() or self._owner_turn() is not attempt:
                return self._hold()
            try:
                event = lease.owner.poll(attempt)
                if not self._current():  # don't surface revoked/replaced content or terminal
                    return self._hold()
                if event is None:  # no frame, foreign frame, or finish not yet acknowledged
                    return Result("pending") if self._owner_turn() is attempt else self._hold()
                if (type(event) is not OwnerEvent or event.handle is not attempt
                        or type(event.kind) is not str or type(event.text) is not str):
                    return self._hold()
                if event.kind == "delta" and event.text and self._owner_turn() is attempt:
                    return Result("delta", event.text)
                if (event.kind in ("stop", "length") and not event.text and self._owner_turn() is None
                        and lease.owner.drained(attempt) is True):
                    # Owner emitted this exact normal terminal after its positive WORKER_DONE.
                    # A drained handle alone (e.g. cancellation quiescence) cannot enter this branch.
                    self._state = "finished"
                    return Result(event.kind)
                return self._hold()  # error/timeout/unknown is never a normal terminal
            except (Exception, CancelledError):
                return self._hold()
        finally:
            self._busy = False

    def _hold(self) -> Result:
        self._state = "held"
        return Result("held")

    def retire(self, lease: ExclusiveOwnerLease, *, view: object) -> bool:
        """Withdraw local delivery only: not cancel, idle, process Stop, or port closure."""
        if not self._request(lease, view):
            return False
        self._retired = True
        if self._state != "finished":
            self._hold()
        return True


# Pilot producer
# Private #16 Linux CPU producer intake; not a launcher, authority, or transport.

_SHA = re.compile(r"[0-9a-f]{64}\Z")
_PILOT_PRODUCER_MISSING = object()
_PILOT_PRODUCER_PRIVATE = object()
_CLAIM_LOCK = Lock()
_PILOT_PRODUCER_SPENT: WeakSet[Owner] = WeakSet()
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
        if owner in _PILOT_PRODUCER_SPENT or (worker is not None and worker in _LIVE_WORKER_ROUTES):
            return False
        _PILOT_PRODUCER_SPENT.add(owner)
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
    load: LoadObservation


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
    return (type(load) is LoadObservation and load.binding is b
            and load.facts is not getattr(row.owner, "_plan", _PILOT_PRODUCER_MISSING)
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
        if key is not _PILOT_PRODUCER_PRIVATE:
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
                    or getattr(owner, "_binding", _PILOT_PRODUCER_MISSING) is not row.binding
                    or getattr(owner, "_active", _PILOT_PRODUCER_MISSING) is not None
                    or getattr(owner, "_enabled", _PILOT_PRODUCER_MISSING) is not True
                    or getattr(owner, "_closing", _PILOT_PRODUCER_MISSING) is not False
                    or getattr(owner, "_failed", _PILOT_PRODUCER_MISSING) is not False
                    or not _plan_matches(getattr(owner, "_plan", _PILOT_PRODUCER_MISSING), expected)):
                return None
            # Quarantine this Owner after any armed/possibly armed intake. Do
            # not recover through a second observer, HTTP facade, or R2.
            if not _claim_owner_route(owner):
                return None
            loss = Loss()
            producer = cls(_PILOT_PRODUCER_PRIVATE, row, authority, loss)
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
                        or getattr(owner, "_active", _PILOT_PRODUCER_MISSING) is not None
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
                and getattr(self._row.owner, "_binding", _PILOT_PRODUCER_MISSING) is self._row.binding)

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
        return getattr(self._row.owner, "_proof", _PILOT_PRODUCER_MISSING) == (load.receipt_sha256, load.loaded_at)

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
                or getattr(owner, "_active", _PILOT_PRODUCER_MISSING) is not None
                or getattr(owner, "_shutdown_task", _PILOT_PRODUCER_MISSING) is not None):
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
                or getattr(owner, "_active", _PILOT_PRODUCER_MISSING) is not None
                or getattr(owner, "_shutdown_task", _PILOT_PRODUCER_MISSING) is not None):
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
                or getattr(self._row.owner, "_active", _PILOT_PRODUCER_MISSING) is not None
                or getattr(self._row.owner, "_shutdown_task", _PILOT_PRODUCER_MISSING) is not None):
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
        task = getattr(owner, "_shutdown_task", _PILOT_PRODUCER_MISSING)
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
        if (not accepted or getattr(owner, "_shutdown_task", _PILOT_PRODUCER_MISSING) is not task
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
                or getattr(owner, "_active", _PILOT_PRODUCER_MISSING) is not None):
            return False
        self._stop_settled = True
        return True


# Lease intake
# Private, default-off Python intake for an already-owned Desktop stock lease.
#
# Only a verified native composition root installs the host take capability.
# There is no launcher, Authority implementation, Ready/attachment, or IPC here.

_LEASE_INTAKE_MISSING = object()


@dataclass(frozen=True, eq=False, repr=False, slots=True)
class HostOfferedLease:
    """A's native supervisor supplies this retained record, never a wire DTO."""

    offer_ref: object
    origin_loop: asyncio.AbstractEventLoop
    owner: Owner
    binding: Binding
    view: object
    fence: object
    authority: DesktopAuthority


# A must atomically spend this exact offer, including an uncertain outcome.
# A retains the worker and cleanup duty; intake never assumes ownership.
TakeOffer = Callable[[object], HostOfferedLease | None]


class DesktopLeaseIntake:
    """Bridge one exact native offer to the merged DesktopProducer guard."""

    def __init__(self, *, offer_ref: object, origin_loop: asyncio.AbstractEventLoop,
                 view: object, fence: object, config_sha256: str,
                 take_offer: TakeOffer | None = None, enabled: bool = False):
        self._ref, self._loop, self._view, self._fence = offer_ref, origin_loop, view, fence
        self._config, self._take, self._enabled = config_sha256, take_offer, enabled
        self._lock = Lock()
        self._spent = self._lost = False

    def _matches(self, offer_ref, view, fence) -> bool:
        return (offer_ref is self._ref and view is self._view and fence is self._fence
                and all(type(x) is object for x in (offer_ref, view, fence))
                and len({offer_ref, view, fence}) == 3)

    def retire_pending(self, offer_ref: object, *, view: object, fence: object) -> bool:
        """Latch exact pending loss from any thread, without a host/Owner call.

        Native source loss separately closes the original Rust fence first and
        reaches the producer's own armed observer. This latch cannot replace
        either operation; after prepare the producer is governed by its observer.
        """
        if not self._matches(offer_ref, view, fence):
            return False
        with self._lock:
            self._lost = True
        return True

    def _pending_live(self) -> bool:
        with self._lock:
            return not self._lost

    def prepare(self, offer_ref: object, *, view: object, fence: object) -> DesktopProducer | None:
        """Return a provisional producer, never publish, start, or show Ready."""
        if (self._enabled is not True or not callable(self._take)
                or not self._matches(offer_ref, view, fence)):
            return None
        try:
            if asyncio.get_running_loop() is not self._loop:
                return None
            review_plan(config_sha256=self._config)  # reject bad pins before spending A's offer
        except (Exception, asyncio.CancelledError):
            return None
        with self._lock:
            if self._spent or self._lost:
                return None
            self._spent = True  # no retries, including callback exceptions and reentrancy
        try:
            lease = self._take(offer_ref)
            if (not self._pending_live() or type(lease) is not HostOfferedLease
                    or lease.offer_ref is not offer_ref or lease.origin_loop is not self._loop
                    or lease.view is not view or lease.fence is not fence
                    or type(lease.owner) is not Owner or type(lease.binding) is not Binding
                    or getattr(lease.owner, "_binding", _LEASE_INTAKE_MISSING) is not lease.binding
                    or lease.authority is None):
                return None
            # A's existing arm_loss must refuse or replay a known loss inline.
            # Only DesktopProducer may arm the lifetime observer before proof.
            producer = DesktopProducer.open(owner=lease.owner, view=view, fence=fence,
                                            authority=lease.authority,
                                            config_sha256=self._config, enabled=True)
            if producer is not None and not self._pending_live():
                producer.retire(producer.grant, view=view, fence=fence)
                return None
            return producer
        except (Exception, asyncio.CancelledError):
            return None


# Cancel handoff
# Private observation of one already-issued R2 cancellation, never an IPC grant.
#
# Only a trusted registrar for an exclusive local turn can attest that this
# specific Cancel came from this document's explicit request. An HTTP disconnect
# can also cause Owner.cancel, so a native receipt alone is insufficient. The
# registrar must revoke before shutdown, loss or replacement. No command,
# polling, publication, retry or transport is installed by this module.

class Observation(Enum):
    """Local history only. Never serialize this value or the underlying Idle."""
    CLEANUP_OBSERVED = auto()


_CANCEL_HANDOFF_PRIVATE = object()
_CLAIM = Lock()
_USED: WeakSet[Attempt] = WeakSet()


def _on(loop):
    try:
        task = asyncio.current_task()
        return asyncio.get_running_loop() is loop and (task is None or not task.cancelling())
    except RuntimeError:
        return False


class CancelHandoff:
    """Bind during the original dispatch, then inspect once after Owner settles.

    The nonblocking attestor checks the original document, fence, request and
    cancellation by identity, including any stricter native deadline. It is
    not supplied by a renderer. The ordinary Owner continues to drive cleanup.
    """

    def __init__(self, key, owner, host, cancel, view, fence, request, attest):
        if key is not _CANCEL_HANDOFF_PRIVATE:
            raise TypeError("Use the private handoff")
        self._owner, self._host, self._cancel = owner, host, cancel
        self._view, self._fence, self._request = view, fence, request
        self._loop, self._attest = host._loop, attest
        self._clock, self._by = owner._clock, owner._cancel_by
        self._retired = self._spent = False
        self._lock = Lock()

    @classmethod
    def bind(cls, *, owner: Owner, host: LinuxHost, cancel: Cancel, view: object,
             fence: object, request: object, attest: Callable[[object, object, object, Cancel], bool],
             enabled: bool = False) -> CancelHandoff | None:
        handles = (view, fence, request)
        if (cls is not CancelHandoff or enabled is not True or type(owner) is not Owner
                or type(host) is not LinuxHost or type(cancel) is not Cancel
                or type(cancel.attempt) is not Attempt or not callable(attest)
                or not all(type(h) is object for h in handles) or len(set(handles)) != 3
                or not callable(getattr(LinuxHost, "take_cancel_idle", None))
                or not host._ready or not _on(host._loop) or not _native_plan(owner._plan)
                or host._plan is not owner._plan or host._binding is not cancel.attempt.binding
                or owner._host is not host or owner._binding is not cancel.attempt.binding
                or owner._active is not cancel.attempt or host._active is not cancel.attempt
                or owner._cancel is not cancel or not owner._nonblank or owner._reason is not None
                or getattr(owner, "_requested_cancel", False) is not True):
            return None
        # Claim before external checks: a failed/reentrant attestation may not
        # replace the grant and try to consume the same outcome again.
        with _CLAIM:
            if cancel.attempt in _USED:
                return None
            _USED.add(cancel.attempt)
        gate = cls(_CANCEL_HANDOFF_PRIVATE, owner, host, cancel, view, fence, request, attest)
        if (gate._current() and owner._active is cancel.attempt and owner._cancel is cancel
                and host._active is cancel.attempt):
            return gate
        return None

    def _current(self):
        try:
            if not _on(self._loop) or not self._valid():
                return False
            if self._attest(self._view, self._fence, self._request, self._cancel) is not True:
                return False
            return self._valid() and _on(self._loop)
        except (Exception, asyncio.CancelledError):
            return False

    def _valid(self):
        owner, host, binding = self._owner, self._host, self._cancel.attempt.binding
        # The Owner cutoff is captured, not refreshed. The R2 marker and
        # original-reader deadlines remain solely the native host's checks.
        if (owner._clock is not self._clock or owner._cancel_by != self._by
                or not math.isfinite(self._by) or not self._clock() < self._by
                or owner._inside or owner._closing or owner._failed or not host._ready
                or host._loop is not self._loop or owner._binding is not binding
                or owner._plan is not host._plan or not _native_plan(owner._plan)
                or host._binding is not binding or owner._host is not host):
            return False
        with self._lock:
            return not self._retired

    def retire(self, *, view: object, fence: object) -> bool:
        """Latch exact loss from any thread without waiting for the owner loop."""
        if view is not self._view or fence is not self._fence:
            return False
        with self._lock:
            self._retired = True
        return True

    def take(self, *, view: object, fence: object, request: object) -> Observation | None:
        if (view is not self._view or fence is not self._fence
                or request is not self._request or not _on(self._loop)):
            return None
        with self._lock:
            if self._retired or self._spent:
                return None
            self._spent = True
        if not self._current():
            return None
        if not self._owner.drained(self._cancel.attempt):
            return None
        try:
            # Only the exact host may consume the original Owner-accepted Idle.
            ack = LinuxHost.take_cancel_idle(
                self._host, self._owner, self._cancel.attempt, enabled=True)
        except (Exception, asyncio.CancelledError):
            return None
        if (type(ack) is not Idle or ack.cancellation is not self._cancel
                or ack.quiescent is not True or not self._current()):
            return None
        with self._lock:
            return None if self._retired else Observation.CLEANUP_OBSERVED


# Cancel issue
# Private, default-off Desktop R2 cancellation. No production issuer is installed.
#
# Only a trusted in-process registrar may supply current(), never a renderer.
# It must attest the explicit request, live document and exclusive registration
# by identity, synchronously on the Owner loop. It must retire the intent before
# Quit, replacement or expiry. No polling or IPC here.

@dataclass(frozen=True, slots=True, eq=False, repr=False)
class CancelIntent:
    """A trusted local registration snapshot, not proof by itself."""
    owner: Owner
    host: LinuxHost
    attempt: Attempt
    view: object
    fence: object
    request: object
    exclusive: bool
    ever_published_http: bool
    _lost: Event = field(default_factory=Event, init=False)
    _gate: ReferenceType[CancelHandoff] | None = field(default=None, init=False)

    def retire(self) -> None:
        """A lost request cannot be re-authorized by a stale callback."""
        with _CANCEL_ISSUE_LOCK:
            self._lost.set()
            gate = self._gate() if self._gate is not None else None
        if gate is not None:
            gate.retire(view=self.view, fence=self.fence)


_CANCEL_ISSUE_LOCK = Lock()
_CLAIMED: WeakSet[Attempt] = WeakSet()


def _eligible(row, clock, cutoff, native):
    owner, host, attempt = row.owner, row.host, row.attempt
    now = clock()
    return (math.isfinite(now) and now < min(cutoff, owner._deadline, owner._total)
            and owner._clock is clock and _on(host._loop)
            and owner._host is host and owner._plan is host._plan and _native_plan(owner._plan)
            and owner._binding is attempt.binding and host._binding is attempt.binding
            and owner._active is attempt and host._active is attempt
            and owner._enabled and not owner._inside and not owner._closing and not owner._failed
            and owner._nonblank and owner._reason is None and owner._cancel is None
            and host._ready and host._native_used and host._native is native
            and type(native) is NativeCancel and native._binding is attempt.binding
            and native._attempt is attempt and native._lease is not None
            and native._ticket is None and not native._failed and not row._lost.is_set())


def issue_cancel(intent: CancelIntent, *, current: Callable[[], CancelIntent | None],
                 enabled: bool = False) -> CancelHandoff | None:
    """Submit once. A handoff is not acknowledgement; None is never retry permission."""
    if enabled is not True or type(intent) is not CancelIntent or not callable(current):
        return None
    owner, host, turn = intent.owner, intent.host, intent.attempt
    handles = intent.view, intent.fence, intent.request
    if (type(owner) is not Owner or type(host) is not LinuxHost or type(turn) is not Attempt
            or intent.exclusive is not True or intent.ever_published_http is not False
            or not all(type(h) is object for h in handles) or len(set(handles)) != 3
            or not host._ready or not _on(host._loop)
            or owner._active is not turn or host._active is not turn):
        return None

    # Spend before calling out, including on re-entry, denial or ambiguous send.
    with _CANCEL_ISSUE_LOCK:
        if turn in _CLAIMED:
            return None
        _CLAIMED.add(turn)
    try:
        native = host._native
        clock, cutoff = owner._clock, min(owner._deadline, owner._total)
        if not _eligible(intent, clock, cutoff, native) or current() is not intent:
            return None
        # Revalidate after the registrar: even a real HTTP cancel in that
        # callback must not be adopted. No await between this check and issue.
        if not _eligible(intent, clock, cutoff, native):
            return None
        owner.cancel(turn)
        ticket = owner._cancel
        if (type(ticket) is not Cancel or ticket.attempt is not turn
                or host._native is not native or native._ticket is not ticket
                or intent._lost.is_set()):
            return None

        def attest(view, fence, request, cancel):
            return (view is intent.view and fence is intent.fence and request is intent.request
                    and cancel is ticket and not intent._lost.is_set()
                    and current() is intent and not intent._lost.is_set())

        gate = CancelHandoff.bind(owner=owner, host=host, cancel=ticket,
                                  view=intent.view, fence=intent.fence, request=intent.request,
                                  attest=attest, enabled=True)
        if gate is None:
            return None
        # Serialize publication with loss. Never extend the lifetime of the gate.
        with _CANCEL_ISSUE_LOCK:
            if intent._lost.is_set():
                return None
            object.__setattr__(intent, "_gate", ReferenceType(gate))
        return gate
    except (Exception, asyncio.CancelledError):
        return None


# Cancel registrar
# One private R2 registration at explicit request time. No production issuer.
#
# Only trusted in-process composition may supply these two independent sources.
# The first attests the original admission, the second the explicit user request.
# Neither accepts an expected identity from this registrar. No HTTP, renderer,
# snapshot, or bare active turn can confer authority. No route is registered.

@dataclass(frozen=True, slots=True, repr=False, eq=False)
class VerifiedTurn:
    launch: LaunchObservation
    attempt: Attempt


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class ExplicitCancel:
    turn: VerifiedTurn
    request: object


_T = TypeVar("_T", covariant=True)


class TrustedSource(Protocol[_T]):
    """Synchronous Owner-loop ledger, not a caller-provided authorization flag.

    Arm loss before returning the original record. Revoke natively and notify
    before replacement, expiry, HTTP publication, Quit or source loss, even
    without polling. Keep the exact record through authorized cleanup; never
    infer this historical association from Owner._active or a receipt.
    """

    def arm(self, notify: Callable[[], None]) -> _T | None: ...
    def current(self) -> _T | None: ...


class _Lifetime:
    def __init__(self):
        self.lost = Event()
        self.intent: CancelIntent | None = None

    def retire(self):
        self.lost.set()
        if self.intent is not None:
            self.intent.retire()


_CANCEL_REGISTRAR_LOCK = Lock()
_CANCEL_REGISTRAR_SPENT: WeakSet[Attempt] = WeakSet()


def _matched(owner, host, attempt, turn):
    if (type(turn) is not VerifiedTurn or turn.attempt is not attempt
            or type(turn.launch) is not LaunchObservation):
        return False
    row = turn.launch.creation
    if (type(row) is not DesktopCreation or row.owner is not owner
            or type(row.binding) is not Binding or row.binding is not attempt.binding
            or row.origin_loop is not host._loop or not _on(row.origin_loop)
            or type(row.route) is not str or row.route != "desktop-exclusive"
            or row.ever_published_http is not False or type(row.approved_snapshot) is not object
            or type(row.view) is not object or type(row.fence) is not object
            or len({row.view, row.fence, row.approved_snapshot}) != 3
            or not _load_matches(row, turn.launch, owner._plan)):
        return False
    load = turn.launch.load
    return (owner._host is host and owner._binding is host._binding is row.binding
            and owner._proof == (load.receipt_sha256, load.loaded_at))


def register_cancel(*, owner: Owner, admission: TrustedSource[VerifiedTurn] | None = None,
                    orders: TrustedSource[ExplicitCancel] | None = None,
                    enabled: bool = False) -> CancelHandoff | None:
    """Spend one registration. None never means 'resend'; the result is not an ACK."""
    if (enabled is not True or type(owner) is not Owner or admission is None
            or orders is None or orders is admission):
        return None
    host, attempt = owner._host, owner._active
    if (type(host) is not LinuxHost or not host._ready or not _on(host._loop)
            or type(attempt) is not Attempt or host._active is not attempt
            or not _native_plan(owner._plan) or owner._cancel is not None
            or not owner._nonblank or owner._reason is not None
            or owner._inside or owner._failed or owner._closing):
        return None
    with _CANCEL_REGISTRAR_LOCK:
        if attempt in _CANCEL_REGISTRAR_SPENT:
            return None
        _CANCEL_REGISTRAR_SPENT.add(attempt)

    lifetime = _Lifetime()
    handle = ref(lifetime)

    def revoke():
        # A retained loss hook must not keep the turn or its host alive.
        live = handle()
        if live is not None:
            live.retire()

    gate = None
    try:
        clock, cutoff = owner._clock, min(owner._deadline, owner._total)
        if not clock() < cutoff:
            return None
        turn = admission.arm(revoke)
        if lifetime.lost.is_set() or not _matched(owner, host, attempt, turn):
            return None
        row = turn.launch.creation
        order = orders.arm(revoke)
        b = row.binding
        if (lifetime.lost.is_set() or type(order) is not ExplicitCancel or order.turn is not turn
                or type(order.request) is not object
                or order.request in (row.view, row.fence, row.approved_snapshot,
                                     b.session, b.worker, b.process, b.listener)):
            return None
        intent = lifetime.intent = CancelIntent(
            owner, host, attempt, row.view, row.fence, order.request,
            exclusive=True, ever_published_http=row.ever_published_http,
        )

        def current():
            # A drained Owner has already cleared _active. Pin the original
            # admission for the read; only issue_cancel may send, once.
            if (not lifetime.lost.is_set() and admission.current() is turn
                    and not lifetime.lost.is_set() and orders.current() is order
                    and _matched(owner, host, attempt, turn) and not lifetime.lost.is_set()):
                return intent
            return None

        if (owner._clock is not clock or not clock() < cutoff or lifetime.lost.is_set()
                or min(owner._deadline, owner._total) > cutoff):
            return None
        gate = issue_cancel(intent, current=current, enabled=True)
        return gate if not lifetime.lost.is_set() else None
    except (Exception, asyncio.CancelledError):
        return None
    finally:
        if gate is None or lifetime.lost.is_set():
            lifetime.retire()


# Serve attachment
# Host-only attachment to an already admitted, separate review listener.
#
# This does not launch a worker, open a listener, issue a key, or bind Desktop
# IPC. Only a trusted runner that already owns an independently admitted
# ReviewSession may call this on its original Owner loop. The Python object is
# not proof of its issuer. The attachment claim does not govern raw LocalServer
# callers. A packaged native caller is not implemented here.

_SERVE_ATTACHMENT_PRIVATE = object()
_LOOPBACK = "127.0.0.1"


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ListenerRelease:
    """Observed HTTP closure only. Never worker exit or native authorization."""

    epoch: object
    port: int


def _socket_stamp(endpoint):
    fd = endpoint.fileno()
    ip, port = endpoint.getsockname()
    info = os.fstat(fd)
    if (ip != _LOOPBACK or not 1 <= port <= 65535 or endpoint.family != socket.AF_INET
            or endpoint.type != socket.SOCK_STREAM or not stat.S_ISSOCK(info.st_mode)
            or endpoint.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) != 1
            or endpoint.fileno() != fd or endpoint.getsockname() != (ip, port)):
        raise ValueError("unexpected HTTP listener")
    return fd, info.st_dev, info.st_ino, port


def _port_available(port):
    # No reuse: require an independent opportunity to bind the same endpoint.
    # This is an observation, not a reservation. TIME_WAIT can leave it unknown.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((_LOOPBACK, port))


class _ServeAttachment:
    """Retain one exact TCP listener. Its epoch is local identity, not a credential."""

    __slots__ = ("_session", "_gateway", "_owner", "_binding", "_loop", "_host",
                 "_receipt", "_server", "_endpoint", "_stamp", "_epoch", "_spent")

    def __init__(self, key, session, gateway, owner, binding, loop, host, receipt, server, endpoint, stamp):
        if key is not _SERVE_ATTACHMENT_PRIVATE:
            raise TypeError("Use the original host attachment")
        self._session, self._gateway, self._owner, self._binding = session, gateway, owner, binding
        self._host, self._receipt = host, receipt
        self._loop, self._server, self._endpoint, self._stamp = loop, server, endpoint, stamp
        self._epoch = object()
        self._spent = False

    @property
    def epoch(self):
        return self._epoch

    def _same(self):
        return (self._session.owner is self._owner and self._session._server is self._gateway
                and self._gateway._owner is self._owner and self._owner._binding is self._binding
                and self._owner._host is self._host and self._host._receipt is self._receipt
                and self._host._binding is self._binding and self._host._loop is self._loop
                and self._gateway._loop is self._loop and self._gateway._server is self._server)

    async def stop_http(self, epoch):
        """Consume one exact local close request without stopping the Owner."""
        if epoch is not self._epoch or self._spent or not _on_loop(self._loop):
            return None
        self._spent = True
        try:
            if not self._same() or _socket_stamp(self._endpoint) != self._stamp:
                return None
            if await self._session.stop_http() is not True:
                return None
            if (not self._same() or self._server.is_serving() or self._server.sockets
                    or self._endpoint.fileno() != -1 or self._gateway.base_url is not None):
                return None
            port = self._stamp[3]
            _port_available(port)
            return _ListenerRelease(self._epoch, port)
        except (OSError, RuntimeError, ValueError):
            return None


def _attach_review_gateway(session: ReviewSession | None = None, *,
                           owner: Owner | None = None, binding: Binding | None = None,
                           enabled: bool = False) -> _ServeAttachment | None:
    """Claim an original source-review gateway without creating new admission authority."""
    if (enabled is not True or sys.platform != "linux" or os.uname().machine != "x86_64"
            or type(session) is not ReviewSession or type(owner) is not Owner
            or type(binding) is not Binding or session.owner is not owner
            or owner._binding is not binding):
        return None
    try:
        loop = asyncio.get_running_loop()
        gateway, host = session._server, owner._host
        if (type(gateway) is not LocalServer or gateway._owner is not owner or gateway._loop is not loop
                or type(host) is not LinuxHost or host._loop is not loop or host._binding is not binding):
            return None
        receipt = host._receipt
        if type(receipt) is not Receipt:
            return None
        server = gateway._server
        if type(server) is not asyncio.Server or not server.is_serving():
            return None
        endpoint, = server.sockets
        stamp = _socket_stamp(endpoint)
        # A public endpoint must be distinct from the private worker listener.
        if stamp[3] == receipt.port:
            return None
        attach = _ServeAttachment(
            _SERVE_ATTACHMENT_PRIVATE, session, gateway, owner, binding, loop, host, receipt, server, endpoint, stamp)
        if not attach._same():
            return None
        current = owner.discover()
        if (current is None or current[1] != receipt.loaded_at
                or gateway.base_url != f"http://{_LOOPBACK}:{stamp[3]}/v1"
                or not attach._same() or _socket_stamp(endpoint) != stamp
                or not _claim_owner_route(owner) or not attach._same()):
            return None
        return attach
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None


# Tool session
# Bind private selected-tool authorization to an existing enrolled profile.
#
# This is the listener/credential half, not a provider issuer, HTTP route, or
# an assertion about a client's effective fallback policy. An approved text
# connection profile is necessary here but cannot confer native tool admission.

class _ProfileAuthorization:
    """Retain the original enrolled row, never its bearer or digest."""

    __slots__ = ("_attachment", "_grant", "_plan", "_deadline")

    def __init__(self, attachment, grant, plan, deadline):
        self._attachment, self._grant, self._plan = attachment, grant, plan
        self._deadline = deadline

    def current(self):
        a = self._attachment
        gateway = a._gateway
        try:
            if (asyncio.get_running_loop() is not a._loop
                    or not a._loop.time() < self._deadline
                    or a._spent or not a._same() or not gateway._enabled
                    or gateway._stop_task is not None or not a._host._ready
                    or not a._owner._enabled or a._owner._closing or a._owner._failed
                    or a._owner._plan is not self._plan or a._host._plan is not self._plan
                    or not a._server.is_serving()
                    or gateway.base_url != f"http://127.0.0.1:{a._stamp[3]}/v1"):
                return False
            current, = a._server.sockets
            return (_socket_stamp(current) == a._stamp
                    and any(row is self._grant and digest in gateway._keys
                            for digest, row in gateway._profile_grants.items())
                    and a._loop.time() < self._deadline)
        except (OSError, RuntimeError, ValueError):
            return False

    def __call__(self, digest):
        if type(digest) is not bytes or len(digest) != 32 or not self.current():
            return False
        gateway = self._attachment._gateway
        return (gateway._profile_grants.get(digest) is self._grant
                and gateway._authorized(digest)
                and self._attachment._loop.time() < self._deadline)


def _open_selected_profile_runtime(attachment, *, epoch, ticket, profile, deadline):
    """Narrow an already selected native runtime; never enroll a client.

    Only the original trusted Owner loop can use this binding. The caller
    must supply its existing selected ToolProfile and original cutoff; the
    retained native authority must still independently observe the effective
    tool template and admit each original exact worker attempt.
    """
    try:
        if (type(attachment) is not _ServeAttachment or epoch is not attachment.epoch
                or type(ticket) is not _ProfileTicket or type(profile) is not ToolProfile
                or type(deadline) is not float or not math.isfinite(deadline)
                or asyncio.get_running_loop() is not attachment._loop
                or not attachment._loop.time() < deadline
                or profile.binding is not attachment._binding
                or profile.plan is not attachment._owner._plan):
            raise Unavailable()
        row = next((row for row in attachment._gateway._profile_grants.values()
                    if row.ticket is ticket), None)
        if (type(row) is not _ProfileGrant or row.source is not attachment._owner
                or row.model != ("df-" + profile.plan.model_sha256, profile.loaded_at)):
            raise Unavailable()
        authorization = _ProfileAuthorization(attachment, row, profile.plan, deadline)
        if not authorization.current() or not _hex(profile.tool_template_sha256):
            raise Unavailable()
        runtime = SelectedToolRuntime(attachment._host, profile,
                                      authorized=authorization, deadline=deadline)
        observed = runtime._load(profile.binding)
        if (type(observed) is not ToolLoad or not _hex(observed.tool_template_sha256)
                or observed.tool_template_sha256 != profile.tool_template_sha256
                or not authorization.current()):
            raise Unavailable()
        return runtime
    except (Exception, asyncio.CancelledError):
        raise Unavailable() from None


# Private profile
# Private host profile transfer. Public Copy never contains a credential.
#
# No desktop startup or renderer path constructs a recipient authorizer. A
# future host adapter must bind an OS-authenticated client incarnation to the
# actual private channel, not infer it from a PID, label, display or HTTP IP.

_PRIVATE_PROFILE_MAX_OFFER_SECONDS = 5
_PUBLIC_URL = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1")
_PRIVATE_PROFILE_MODEL = re.compile(r"df-[0-9a-f]{64}")


def _public_current(server, scope):
    return (asyncio.get_running_loop() is scope.loop and server._loop is scope.loop
            and server._enabled and server._owner is scope.source
            and server._server is scope.listener and scope.listener.is_serving()
            and server.base_url == scope.base)


def copy_public_profile(session, write_text):
    """Trusted explicit sink for public loopback URL and stable model ID only."""
    if type(session) is not ReviewSession or not callable(write_text):
        return False
    server = session._server
    if type(server) is not LocalServer or type(session.owner) is not Owner:
        return False
    loop, listener, base = server._loop, server._server, server.base_url
    if listener is None or type(base) is not str:
        return False
    match = _PUBLIC_URL.fullmatch(base)
    if match is None or int(match[1]) > 65_535:
        return False
    scope = _ProfileCopyScope(loop, listener, session.owner, base)
    try:
        if not _public_current(server, scope):
            return False
        model = server._current_model()
        if not _PRIVATE_PROFILE_MODEL.fullmatch(model[0]) or not _public_current(server, scope):
            return False
        # Select fields, never redact an existing credential-bearing profile.
        result = write_text(json.dumps({"base_url": base, "model": model[0]},
                                       separators=(",", ":"), ensure_ascii=True))
        if type(result) is CoroutineType:
            result.close()
        return (result is True and _public_current(server, scope)
                and server._current_model() == model and _public_current(server, scope))
    except (Exception, asyncio.CancelledError):
        return False


class _TransferGesture:
    __slots__ = ("__weakref__",)


class _TransferOffer:
    __slots__ = ()


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _RecipientIncarnation:
    """Trusted host only: fresh, non-reusable identity for a live OS peer pair.

    The future provider retains the actual kernel-authenticated process and
    connected channel. These are opaque process-local markers, never wire
    fields. Enrolling either resource again requires a new incarnation.
    """

    process: object
    channel: object


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _EnrolledRecipient:
    session: ReviewSession
    issuer: _RecipientAuthority
    gesture: _TransferGesture
    incarnation: _RecipientIncarnation
    cutoff: float


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _Transferred:
    recipient: _EnrolledRecipient
    offer: _TransferOffer


class _RecipientAuthority(ABC):
    """Trusted host only. None is installed by this module."""

    @abstractmethod
    def take_enrollment(self, gesture):
        """Consume an app-approved gesture for the live verified OS process/channel."""

    @abstractmethod
    def observe(self, recipient):
        """Non-reentrant current-use check for this exact retained OS enrollment."""

    @abstractmethod
    def stage(self, recipient, offer, profile):
        """Revalidate the exact native peer and cutoff at the private write itself.

        No stale-channel send or fallback is allowed; queueing bytes cannot
        certify acceptance. Production must bind this to actual native loss.
        """

    @abstractmethod
    def take_receipt(self, recipient, offer, wire_reply):
        """Consume final exact authenticated acknowledgement, not a send/queue result."""

    @abstractmethod
    def discard(self, recipient, offer):
        """Idempotently drop only this offer's private staged material."""


@dataclass(slots=True, eq=False, repr=False)
class _PrivatePending:
    recipient: _EnrolledRecipient
    offer: _TransferOffer
    reservation: object
    alarm: asyncio.TimerHandle | None = None
    staged: bool = False


class DesktopPrivateProfileTransfer:
    """One original Owner loop and enrolled private recipient; unmounted by default."""

    def __init__(self, session, *, incarnation=None, authority=None):
        self._loop = asyncio.get_running_loop()
        self._session = session
        self._server = session._server if type(session) is ReviewSession else None
        self._incarnation = incarnation if type(incarnation) is _RecipientIncarnation else None
        self._authority = authority if isinstance(authority, _RecipientAuthority) else None
        self._lost, self._publication = Event(), Lock()
        self._spent = WeakSet()
        self._pending = self._ticket = None
        self._busy = False

    def _on_loop(self):
        try:
            return asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return False

    def _available(self):
        return (self._on_loop() and not self._lost.is_set() and self._authority is not None
                and type(self._server) is LocalServer and type(self._session.owner) is Owner
                and self._incarnation is not None and type(self._incarnation.process) is object
                and type(self._incarnation.channel) is object
                and self._incarnation.process is not self._incarnation.channel)

    def _current(self, recipient):
        return (self._available() and recipient.incarnation is self._incarnation
                and self._loop.time() < recipient.cutoff
                and self._authority.observe(recipient) is recipient
                and self._available() and self._loop.time() < recipient.cutoff)

    def _erase_staged(self, pending):
        if not pending.staged:
            return True
        pending.staged = False
        try:
            result = self._authority.discard(pending.recipient, pending.offer)
            if type(result) is CoroutineType:
                result.close()
                return False
            return result is None
        except (Exception, asyncio.CancelledError):
            return False

    def _discard(self, pending):
        if self._pending is not pending:
            return
        self._pending = None
        if pending.alarm is not None:
            pending.alarm.cancel()
        self._server._discard_native_profile(pending.reservation)
        self._erase_staged(pending)

    def _expire(self, pending):
        if self._pending is pending:
            cutoff = pending.recipient.cutoff
            if self._loop.time() < cutoff:
                pending.alarm = self._loop.call_at(cutoff, self._expire, pending)
            else:
                self._discard(pending)

    def offer(self, gesture):
        """Return only a one-use opaque correlation handle to the trusted host."""
        if (not self._available() or self._busy or self._pending is not None
                or type(gesture) is not _TransferGesture or gesture in self._spent):
            return None
        if self._ticket is not None and self._server._profile_ticket_enrolled(self._ticket):
            return None
        self._ticket = None
        self._busy = True
        pending = None
        keep = False
        try:
            start = self._loop.time()
            recipient = self._authority.take_enrollment(gesture)
            if (type(recipient) is not _EnrolledRecipient or recipient.session is not self._session
                    or recipient.issuer is not self._authority or recipient.gesture is not gesture
                    or recipient.incarnation is not self._incarnation
                    or type(recipient.cutoff) not in (int, float)
                    or not start < recipient.cutoff <= start + _PRIVATE_PROFILE_MAX_OFFER_SECONDS
                    or not self._current(recipient)):
                return None
            self._spent.add(gesture)
            material = self._server._prepare_native_profile()
            if material is None:
                return None
            reservation, profile = material
            del material
            pending = self._pending = _PrivatePending(recipient, _TransferOffer(), reservation)
            if (reservation.scope.source is not self._session.owner
                    or not self._server._profile_observation_current(reservation.scope, reservation.model)
                    or not self._current(recipient)
                    or not self._server._profile_copy_current(reservation.scope)):
                return None
            pending.staged = True
            try:
                staged = self._authority.stage(recipient, pending.offer, profile)
            finally:
                del profile
            if type(staged) is CoroutineType:
                staged.close()
            if staged is not True or not self._current(recipient):
                return None
            pending.alarm = self._loop.call_at(recipient.cutoff, self._expire, pending)
            keep = True
            return pending.offer
        except (Exception, asyncio.CancelledError):
            return None
        finally:
            if pending is not None and not keep:
                self._discard(pending)
            self._busy = False

    def redeem(self, offer, wire_reply):
        """Original Owner loop only. Exact authenticated receipt is consumed once."""
        if not self._available() or self._busy:
            return None
        pending = self._pending
        if pending is None or pending.offer is not offer:
            return None
        self._busy = True
        try:
            recipient, reservation = pending.recipient, pending.reservation
            if not self._current(recipient):
                return None
            proof = self._authority.take_receipt(recipient, offer, wire_reply)
            if (type(proof) is not _Transferred or proof.recipient is not recipient
                    or proof.offer is not offer or not self._erase_staged(pending)
                    or not self._server._profile_observation_current(reservation.scope, reservation.model)
                    or not self._current(recipient)):
                return None
            with self._publication:
                if (self._lost.is_set() or self._pending is not pending
                        or self._loop.time() >= recipient.cutoff):
                    return None
                self._ticket = self._server._commit_native_profile(
                    reservation, source_lost=self._lost,
                )
            return self._ticket
        except (Exception, asyncio.CancelledError):
            return None
        finally:
            self._discard(pending)
            self._busy = False

    def retire(self, incarnation):
        """Latch exact authenticated recipient loss before the Owner loop wake."""
        if self._incarnation is None or incarnation is not self._incarnation:
            return False
        with self._publication:
            if self._lost.is_set():
                return True
            self._lost.set()
        try:
            self._loop.call_soon_threadsafe(self._retire_here)
        except RuntimeError:
            pass
        return True

    def _retire_here(self):
        if self._pending is not None:
            self._discard(self._pending)
        if self._ticket is not None:
            self._server.revoke_connection_profile(self._ticket)
            self._ticket = None


# Profile copy
# Private bounded acknowledgement correlation; not native clipboard authority.
#
# Neither gesture markers nor receipt matching certify user consent, an OS write,
# or a key grant. No installed native transport/provider supplies those facts yet.
# This module deliberately neither reads profiles nor writes the clipboard.

_PROFILE_COPY_MAX_OFFER_SECONDS = 5.0


class _GestureMarker:
    """One anchored transport marker after the future real native consent check."""

    __slots__ = ("__weakref__",)


class _CopyOffer:
    __slots__ = ()


class _ObservedAcknowledgement:
    """A local correlation result only; never a clipboard or credential proof."""

    __slots__ = ()


@dataclass(slots=True, repr=False, eq=False)
class _CopyPending:
    gesture: _GestureMarker
    offer: _CopyOffer
    cutoff: float
    done: asyncio.Future[_ObservedAcknowledgement | None]
    expiry: asyncio.TimerHandle | None = None
    correlated: _ObservedAcknowledgement | None = None
    waiting: bool = False


class CopyReceiptGate:
    """One live offer per private peer and original listener incarnation.

    Construct only on the listener's owning loop. Future native adapter must
    authenticate the gesture and clipboard completion independently before
    invoking these hooks. Object equality is only local correlation.
    """

    def __init__(self, session: ReviewSession, *, source: object, sink: object):
        if (type(session) is not ReviewSession or type(source) is not object
                or type(sink) is not object or source is sink or type(session.owner) is not Owner
                or type(session._server) is not LocalServer):
            raise ValueError("copy receipt unavailable")
        loop = asyncio.get_running_loop()
        server, owner = session._server, session.owner
        listener, base = server._server, server.base_url
        if (server._loop is not loop or server._owner is not owner or not server._enabled
                or listener is None or not listener.is_serving() or base is None):
            raise ValueError("copy receipt unavailable")
        self._loop, self._server, self._owner = loop, server, owner
        self._listener, self._base = listener, base
        self._source, self._sink = source, sink
        self._retired = Event()
        self._publication = Lock()
        self._spent: WeakSet[_GestureMarker] = WeakSet()
        self._pending: _CopyPending | None = None
        self._model = self._server._current_model()
        if not self._listener_current():
            raise ValueError("copy receipt unavailable")

    def _on_loop(self):
        try:
            return asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return False

    def _listener_current(self):
        server = self._server
        return (self._on_loop() and not self._retired.is_set() and server._enabled
                and server._loop is self._loop and server._owner is self._owner
                and server._server is self._listener and server.base_url == self._base
                and self._listener.is_serving())

    def _scope_current(self):
        try:
            return (self._listener_current() and self._server._current_model() == self._model
                    and self._listener_current())
        except (Exception, asyncio.CancelledError):
            return False

    def _finish(self, pending):
        if self._pending is pending:
            self._pending = None
            if pending.expiry is not None:
                pending.expiry.cancel()
            if not pending.done.done():
                pending.done.set_result(None)

    def _expire(self, pending):
        if self._pending is not pending:
            return
        if self._loop.time() < pending.cutoff:
            # call_at() can run early by one clock-resolution tick on some loops.
            pending.expiry = self._loop.call_at(pending.cutoff, self._expire, pending)
        else:
            self._finish(pending)

    def begin(self, *, source, sink, gesture, cutoff):
        """Consume one marker and park one nonsecret offer at its original cutoff."""
        if (not self._on_loop() or source is not self._source or sink is not self._sink
                or type(gesture) is not _GestureMarker or gesture in self._spent
                or self._pending is not None or type(cutoff) not in (int, float)):
            return None
        now = self._loop.time()
        if not now < cutoff <= now + _PROFILE_COPY_MAX_OFFER_SECONDS or not self._scope_current():
            return None
        # Synchronous Owner observation may reenter and/or cross the deadline.
        if (self._loop.time() >= cutoff or gesture in self._spent
                or self._pending is not None or not self._listener_current()):
            return None
        offer = _CopyOffer()
        pending = _CopyPending(gesture, offer, cutoff, self._loop.create_future())
        with self._publication:
            if self._retired.is_set() or self._loop.time() >= cutoff:
                return None
            self._spent.add(gesture)
            self._pending = pending
        try:
            pending.expiry = self._loop.call_at(cutoff, self._expire, pending)
        except RuntimeError:
            self._finish(pending)
            return None
        return offer

    def acknowledge(self, *, source, sink, gesture, offer):
        """Record correlation on the original loop, without acknowledging clipboard I/O."""
        if not self._on_loop() or source is not self._source or sink is not self._sink:
            return False
        pending = self._pending
        if (pending is None or pending.offer is not offer or pending.gesture is not gesture
                or pending.done.done()):
            return False
        if not self._valid(pending):
            self._finish(pending)
            return False
        # Only commit local correlation here. No Owner or sink callback runs
        # under the lock; a result observed before later loss is historical.
        matched = False
        with self._publication:
            if (self._publishable(pending) and pending.correlated is None
                    and not pending.done.done()):
                pending.correlated = _ObservedAcknowledgement()
                matched = True
        if matched:
            pending.done.set_result(pending.correlated)
        else:
            self._finish(pending)
        return matched

    def _publishable(self, pending):
        # Called under _publication, on the original loop.
        return (not self._retired.is_set() and self._pending is pending
                and self._loop.time() < pending.cutoff)

    def _valid(self, pending):
        return (self._pending is pending and self._loop.time() < pending.cutoff
                and self._scope_current() and self._pending is pending
                and self._listener_current() and self._loop.time() < pending.cutoff)

    async def wait(self, offer):
        """One observer only. A late or lost event cannot produce a result."""
        if not self._on_loop():
            return None
        pending = self._pending
        if pending is None or pending.offer is not offer or pending.waiting:
            return None
        pending.waiting = True
        try:
            if not self._valid(pending):
                return None
            async with asyncio.timeout_at(pending.cutoff):
                observed = await asyncio.shield(pending.done)
            if observed is not None and self._valid(pending):
                with self._publication:
                    if self._publishable(pending) and pending.correlated is observed:
                        # A later loss does not turn this history into authority.
                        return observed
            return None
        except TimeoutError:
            return None
        finally:
            self._finish(pending)

    def can_dispatch(self, offer):
        """Recheck local eligibility for this pending offer, never native authority."""
        if not self._on_loop():
            return False
        pending = self._pending
        if pending is None or pending.offer is not offer or pending.done.done():
            return False
        if not self._valid(pending):
            self._finish(pending)
            return False
        with self._publication:
            return self._publishable(pending) and not pending.done.done()

    def abandon(self, offer):
        """Discard one exact unfinished local operation without retiring the source."""
        if not self._on_loop():
            return False
        pending = self._pending
        if pending is None or pending.offer is not offer:
            return False
        self._finish(pending)
        return True

    def retire_source(self, source):
        """Publish loss before any Owner-loop wake; never cancel its Future off-loop."""
        if source is not self._source:
            return False
        with self._publication:
            self._retired.set()
        if self._on_loop():
            self._retire_pending()
        else:
            try:
                self._loop.call_soon_threadsafe(self._retire_pending)
            except RuntimeError:
                pass  # the original loop is already closed
        return True

    def _retire_pending(self):
        if self._pending is not None:
            self._finish(self._pending)


# Profile clipboard
# Private Desktop clipboard completion orchestration; no installed provider.
#
# Only the trusted host may inject the native authority and clipboard sink.
# A local gesture marker or matching acknowledgement does not authenticate the
# native producer. The existing completion operation is evidence-only; the separate
# private copy operation admits a profile only for an enrolled profile provider.

_NOT_STARTED = object()


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _NativeConsent:
    """Verified by the injected native authority, never decoded from renderer data."""

    session: ReviewSession
    source: object
    sink: object
    platform: _ClipboardSink
    authority: _ClipboardAuthority
    gesture: _GestureMarker
    cutoff: float


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _NativeCompletion:
    """Separate, same-offer write evidence from the authenticated native source."""

    consent: _NativeConsent
    offer: _CopyOffer


class _ClipboardAuthority(ABC):
    """Privileged native bridge. Stock Desktop has no installed implementation."""

    @abstractmethod
    def take_consent(self, gesture, session, source, sink, platform):
        """Consume one actual native gesture; return exact _NativeConsent or None."""

    @abstractmethod
    def prepare_write(self, consent, offer):
        """Bind the exact offer to this sink and independently recheck authorization."""

    @abstractmethod
    def verify_completion(self, consent, offer, wire_reply):
        """Return _NativeCompletion only for the exact authenticated native write."""


class _ClipboardProfileAuthority(_ClipboardAuthority):
    """Privileged backend with secure staging, not a general text callback."""

    @abstractmethod
    def stage_profile(self, consent, offer, profile: str):
        """Stage one inactive profile on the existing private native handoff."""

    @abstractmethod
    def discard_profile(self, consent, offer):
        """Idempotently discard staging, including after partial staging failure.

        Must not clear someone else's selection or roll back a committed write.
        """

    @abstractmethod
    def take_profile_completion(self, consent, offer, wire_reply):
        """Consume one exact platform-success observation for this same offer.

        Return exact _NativeCompletion or None. Historical/generic ACK,
        structural receipt, bool, and unverified source are never sufficient.
        """


class _ClipboardSink(ABC):
    """Private native consumer; not a renderer clipboard command or a text API."""

    @abstractmethod
    async def request_write(self, offer, cutoff):
        """Request the already associated native handoff; never accept arbitrary text."""


def _dismiss(task):
    # A failed/cancelled sink must not print its underlying details or cause retry.
    if not task.done():
        task.cancel()
    task.add_done_callback(_silence_task)


def _silence_task(task):
    if not task.cancelled():
        task.exception()


class DesktopClipboardCompletion:
    """Async composition for the exact existing listener, disabled by default.

    A future authenticated native provider owns the private profile handoff and
    the actual clipboard write. Verified completion is historical and does
    not release credentials. This gate is never a substitute for installation
    provenance, an app-owned gesture, or an exact source-loss listener.
    """

    def __init__(self, session: ReviewSession, *, source=None, sink_epoch=None,
                 authority=None, sink=None):
        self._loop = asyncio.get_running_loop()
        self._session, self._source, self._sink_epoch = session, source, sink_epoch
        self._authority = authority if isinstance(authority, _ClipboardAuthority) else None
        self._sink = sink if isinstance(sink, _ClipboardSink) else None
        self._setup_lock = Lock()
        self._lost = Event()
        self._gate = None
        self._busy = False
        self._delivery = None
        self._native_profile = None

    def _available_here(self):
        return (asyncio.get_running_loop() is self._loop and not self._lost.is_set()
                and self._authority is not None and self._sink is not None
                and type(self._session) is ReviewSession and type(self._source) is object
                and type(self._sink_epoch) is object and self._source is not self._sink_epoch)

    def _ready_gate(self):
        if self._gate is not None:
            return self._gate
        gate = CopyReceiptGate(self._session, source=self._source, sink=self._sink_epoch)
        with self._setup_lock:
            if self._lost.is_set():
                return None
            self._gate = gate
            return gate

    async def _request_native_write(self, gate, offer, consent):
        # Scheduled delivery must revalidate again before entering the sink.
        if (not self._available_here() or not gate.can_dispatch(offer)
                or not self._available_here() or self._loop.time() >= consent.cutoff):
            return _NOT_STARTED
        return await self._sink.request_write(offer, consent.cutoff)

    async def complete(self, gesture):
        """Return historical completion only, never credential authority."""
        return await self._complete(gesture, copy_profile=False)

    async def _copy_connection_profile(self, gesture):
        """Trusted native host only; no registered caller or stock provider."""
        if not isinstance(self._authority, _ClipboardProfileAuthority):
            return None
        return await self._complete(gesture, copy_profile=True)

    def _discard_staged(self, consent, offer):
        try:
            outcome = self._authority.discard_profile(consent, offer)
            if type(outcome) is CoroutineType:
                outcome.close()
                return False
            return outcome is None
        except Exception:
            return False

    def _activate_profile(self, server, prepared, consent):
        if (not self._available_here()
                or not server._profile_observation_current(prepared.scope, prepared.model)):
            return None
        # Cross-thread source retirement and key publication share this lock.
        # Do not hold it across a host observation, provider, or clipboard call.
        with self._setup_lock:
            if (self._lost.is_set() or self._native_profile is not None
                    or self._loop.time() >= consent.cutoff):
                return None
            ticket = server._commit_native_profile(prepared, source_lost=self._lost)
            self._native_profile = ticket
            return ticket

    async def _complete(self, gesture, *, copy_profile):
        """One native-only operation, with no automatic retry or browser fallback."""
        if (not self._available_here() or self._busy or type(gesture) is not _GestureMarker
                or (self._delivery is not None and not self._delivery.done())):
            return None
        if copy_profile and self._native_profile is not None:
            server = self._session._server
            if (type(server) is not LocalServer
                    or server._profile_ticket_enrolled(self._native_profile)):
                return None  # explicitly revoke this exact grant before rotating
            self._native_profile = None
        self._busy = True
        gate = offer = delivery = watcher = consent = None
        prepared = server = None
        attempted_stage = False
        try:
            consent = self._authority.take_consent(
                gesture, self._session, self._source, self._sink_epoch, self._sink,
            )
            if (type(consent) is not _NativeConsent or consent.session is not self._session
                    or consent.source is not self._source or consent.sink is not self._sink_epoch
                    or consent.platform is not self._sink or consent.authority is not self._authority
                    or consent.gesture is not gesture or not self._available_here()):
                return None
            gate = self._ready_gate()
            if gate is None:
                return None
            offer = gate.begin(source=consent.source, sink=consent.sink,
                               gesture=gesture, cutoff=consent.cutoff)
            if (offer is None or not self._available_here() or self._loop.time() >= consent.cutoff
                    or self._authority.prepare_write(consent, offer) is not True):
                return None
            if copy_profile:
                server = self._session._server
                if type(server) is not LocalServer:
                    return None
                material = server._prepare_native_profile()
                if material is None:
                    return None
                prepared, profile = material
                del material
                if (not self._available_here() or not gate.can_dispatch(offer)
                        or self._loop.time() >= consent.cutoff):
                    return None
                attempted_stage = True
                try:
                    staged = self._authority.stage_profile(consent, offer, profile)
                finally:
                    del profile
                if type(staged) is CoroutineType:
                    staged.close()
                if staged is not True:
                    return None
            # The native sink must also recheck its own gesture, lifetime and
            # cutoff immediately before touching the clipboard.
            if (not self._available_here() or not gate.can_dispatch(offer)
                    or not self._available_here() or self._loop.time() >= consent.cutoff):
                return None
            watcher = self._loop.create_task(gate.wait(offer))
            delivery = self._delivery = self._loop.create_task(
                self._request_native_write(gate, offer, consent),
            )
            done, _ = await asyncio.wait((watcher, delivery), return_when=asyncio.FIRST_COMPLETED)
            if watcher in done or not self._available_here() or self._loop.time() >= consent.cutoff:
                return None  # Source loss/expiry wins, including simultaneous readiness.
            wire_reply = delivery.result()
            if wire_reply is _NOT_STARTED:
                return None
            verify = (self._authority.take_profile_completion if copy_profile
                      else self._authority.verify_completion)
            native = verify(consent, offer, wire_reply)
            if (type(native) is not _NativeCompletion or native.consent is not consent
                    or native.offer is not offer
                    or not gate.acknowledge(source=consent.source, sink=consent.sink,
                                            gesture=gesture, offer=offer)):
                return None
            observed = await watcher
            if (observed is None or not self._available_here()
                    or self._loop.time() >= consent.cutoff):
                return None
            if copy_profile:
                attempted_stage = False
                if not self._discard_staged(consent, offer):
                    return None
                return self._activate_profile(server, prepared, consent)
            return observed
        except Exception:
            return None  # neither platform replies nor authority errors are logged
        finally:
            if gate is not None and offer is not None:
                gate.abandon(offer)
            if watcher is not None:
                _dismiss(watcher)
            if delivery is not None:
                _dismiss(delivery)
            if attempted_stage:
                self._discard_staged(consent, offer)
            if prepared is not None:
                server._discard_native_profile(prepared)
            self._busy = False

    def retire_native_source(self, source):
        """Latch loss before scheduling any cleanup on the original Owner loop."""
        if type(self._source) is not object or source is not self._source:
            return False
        with self._setup_lock:
            if self._lost.is_set():
                return True
            self._lost.set()
            gate = self._gate
        if gate is not None:
            gate.retire_source(source)
        # Authorization reads the loss latch immediately; the Owner loop
        # performs exact grant removal and cancellation of its own active turn.
        try:
            self._loop.call_soon_threadsafe(self._revoke_native_profile)
        except RuntimeError:
            pass  # closed loop; the loss latch already denies the credential
        return True

    def _revoke_native_profile(self):
        if asyncio.get_running_loop() is not self._loop:
            return False
        ticket = self._native_profile
        self._native_profile = None
        return (ticket is not None
                and self._session._server.revoke_connection_profile(ticket))


# Stock loss
# Private default-off Linux stock loss reader, not a native bootstrap.
#
# The trusted caller must supply the *owned read half* of its exact authenticated
# anonymous Unix stream. Neither an FD number nor socket shape authenticates a
# peer. EOF, any byte or failure means loss only, never Quit/Stop evidence.

_STOCK_LOSS_PRIVATE = object()
_HANGUP = select.POLLHUP | select.POLLERR | select.POLLNVAL if sys.platform == "linux" else 0
_POLL_MS = 100  # bound a concurrent local close; no renderer or asyncio poll needed


# Linux x86_64 SOL_SOCKET option, also when Python 3.12 does not expose it.
_SO_COOKIE = getattr(socket, "SO_COOKIE", 57)


def _observe_owned_cookie(endpoint: socket.socket) -> int | None:
    try:
        value = endpoint.getsockopt(socket.SOL_SOCKET, _SO_COOKIE, 8)
    except OSError:
        return None
    if len(value) != 8:
        return None
    return int.from_bytes(value, sys.byteorder) or None


class StockLossReader:
    def __init__(self, key, *, origin_loop, channel, fence):
        if key is not _STOCK_LOSS_PRIVATE:
            raise TypeError("Use the trusted stock loss open path")
        self._loop, self._channel, self._fence = origin_loop, channel, fence
        self._lock = Lock()
        self._fd: int | None = None
        self._cookie: int | None = None
        self._armed = self._lost = False
        self._notify: Callable[[], None] | None = None

    def __del__(self):
        # An armed watcher owns a strong reference until loss. This is only
        # the fallback for an abandoned, unarmed handoff, never an ACK.
        fd = getattr(self, "_fd", None)
        self._fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    @classmethod
    def open(cls, *, endpoint: socket.socket, origin_loop: asyncio.AbstractEventLoop,
             channel: object, fence: object, enabled: bool = False) -> StockLossReader | None:
        """Consume the endpoint only on success; rejects leave it with its caller."""
        if (cls is not StockLossReader or enabled is not True or sys.platform != "linux"
                or type(channel) is not object or type(fence) is not object or channel is fence
                or type(endpoint) is not socket.socket):
            return None
        try:
            if (os.uname().machine != "x86_64" or asyncio.get_running_loop() is not origin_loop
                    or endpoint.family != socket.AF_UNIX
                    or endpoint.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM
                    or endpoint.getsockname() not in ("", b"")
                    or endpoint.getpeername() not in ("", b"")):
                return None
            reader = cls(_STOCK_LOSS_PRIVATE, origin_loop=origin_loop, channel=channel, fence=fence)
            endpoint.set_inheritable(False)
            endpoint.setblocking(False)
            # Same owned open socket, immediately before its sole detach.
            # Failure only prevents future correlation, not the legacy path.
            reader._cookie = _observe_owned_cookie(endpoint)
            reader._fd = endpoint.detach()
            return reader
        except (OSError, ValueError, RuntimeError):
            return None

    def _exact(self, channel, fence) -> bool:
        return channel is self._channel and fence is self._fence

    def _on_loop(self) -> bool:
        try:
            return asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return False

    def _seal_locked(self):
        if self._lost:
            return None
        self._lost = True
        fd, self._fd = self._fd, None
        self._cookie = None
        notify, self._notify = self._notify, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass  # no retry on a possibly reused descriptor number
        return notify

    @staticmethod
    def _deliver(notify):
        if notify is not None:
            try:
                notify()
            except (Exception, asyncio.CancelledError):
                pass  # the loss remains latched; notification is not cleanup proof

    def _probe_locked(self):
        if self._fd is None:
            return self._seal_locked()
        try:
            os.read(self._fd, 1)
        except BlockingIOError:
            return None  # still open and empty
        except OSError:
            pass
        # Either EOF, malformed data, or a read error. Never parse or acknowledge.
        return self._seal_locked()

    def _watch(self):
        try:
            with self._lock:
                fd = self._fd
                if self._lost or fd is None:
                    return
                poller = select.poll()
                poller.register(fd, select.POLLIN | _HANGUP)
            while True:
                events = poller.poll(_POLL_MS)
                with self._lock:
                    if self._lost or self._fd != fd:
                        return  # never read a reused number after local close
                    if not events:
                        continue
                    notify = (self._seal_locked() if any(flags & _HANGUP for _, flags in events)
                              else self._probe_locked())
                    lost = self._lost
                self._deliver(notify)
                if lost:
                    return
        except (OSError, ValueError, RuntimeError):
            with self._lock:
                notify = self._seal_locked()
            self._deliver(notify)

    def arm_loss(self, notify: Callable[[], None], *, channel: object, fence: object) -> bool:
        """Arm once on the original loop; replay already-known loss inline."""
        if not self._exact(channel, fence) or not self._on_loop() or not callable(notify):
            return False
        with self._lock:
            if self._armed:
                return False
            self._armed = True
            if self._lost:
                callback = notify
            else:
                self._notify = notify
                callback = self._probe_locked()
            lost = self._lost
        self._deliver(callback)
        if lost:
            return False
        try:
            Thread(target=self._watch, name="df-stock-loss", daemon=True).start()
        except (RuntimeError, OSError):
            self.retire(channel=channel, fence=fence)
            return False
        return self.current(channel=channel, fence=fence)

    def current(self, *, channel: object, fence: object) -> bool:
        """Local checkpoint only; native fence still owns the final decision."""
        if not self._exact(channel, fence) or not self._on_loop():
            return False
        with self._lock:
            if not self._armed or self._lost:
                return False
            callback = self._probe_locked()
            live = not self._lost
        self._deliver(callback)
        return live

    def _retained_cookie(self, *, channel: object, fence: object) -> int | None:
        """Local correlation for the exact armed reader, not peer or ACK proof."""
        if not self._exact(channel, fence) or not self._on_loop():
            return None
        with self._lock:
            if not self._armed or self._lost:
                return None
            callback = self._probe_locked()
            cookie = self._cookie if not self._lost else None
        self._deliver(callback)
        return cookie

    def retire(self, *, channel: object, fence: object) -> bool:
        """Latch exact local loss from any thread; native must fence separately."""
        if not self._exact(channel, fence):
            return False
        with self._lock:
            callback = self._seal_locked()
        self._deliver(callback)
        return True


# Stock loader
# Private, default-off adopter for an already authorized native stock offer.
#
# Native owns descriptor provenance and delivery fencing. This module does not
# transfer across processes, start a launcher, attach a view, or attest Ready.

_STOCK_LOADER_PRIVATE = object()


def _check_cancelled():
    # Synchronous native/arm callbacks may request cancellation yet return.
    # Without another await this handoff must not leave an unowned watcher.
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


def _retire_reader(reader, channel, fence):
    if reader is not None:
        try:
            reader.retire(channel=channel, fence=fence)
        except (Exception, asyncio.CancelledError):
            pass  # exact native loss is still signalled by the caller


def _notify(callback):
    if callback is not None:
        try:
            callback()
        except (Exception, asyncio.CancelledError):
            pass  # fault cannot undo loss or substitute for cleanup


def _close(owned_endpoint):
    if type(owned_endpoint) is socket.socket:
        try:
            owned_endpoint.close()
        except OSError:
            pass


class ArmedStockLoss:
    """Opaque local arm witness. Not a grant, app event or Stop receipt."""

    def __init__(self, key, *, original, channel, fence, notify_retired):
        if key is not _STOCK_LOADER_PRIVATE:
            raise TypeError("Use the original stock loss adopter")
        self._loop, self._channel, self._fence = original, channel, fence
        self._lock = Lock()
        self._reader: StockLossReader | None = None
        self._native = notify_retired
        self._supervisor = None
        self._supervisor_armed = self._lost = self._native_notified = False

    def _record_loss(self):
        with self._lock:
            if self._lost:
                return
            self._lost = True
            native, self._native = self._native, None
        # The trusted native callback is a nonblocking exact fence signal, not
        # Registry/Tauri work. Complete it before releasing a supervisor even
        # if arm_supervisor() first arrives while this callback is in progress.
        try:
            _notify(native)
        finally:
            with self._lock:
                self._native_notified = True
                supervisor, self._supervisor = self._supervisor, None
            _notify(supervisor)

    def _arm_reader(self, reader: StockLossReader) -> bool:
        with self._lock:
            if self._lost:
                return False
            self._reader = reader
        return (reader.arm_loss(self._record_loss, channel=self._channel, fence=self._fence)
                and self.current())

    def current(self) -> bool:
        """Original-loop checkpoint only, never final native authorization."""
        if not _on_loop(self._loop):
            return False
        with self._lock:
            reader = self._reader if not self._lost else None
        if reader is None or not reader.current(channel=self._channel, fence=self._fence):
            return False
        with self._lock:
            return not self._lost

    def _retained_reader_cookie(self) -> int | None:
        if not _on_loop(self._loop):
            return None
        with self._lock:
            reader = self._reader if not self._lost else None
        if reader is None:
            return None
        cookie = reader._retained_cookie(channel=self._channel, fence=self._fence)
        with self._lock:
            return cookie if not self._lost and self._reader is reader else None

    def arm_supervisor(self, notify: Callable[[], None]) -> bool:
        """Existing StockSelection.arm_loss hook on the original Owner loop.

        The transport already watches; an earlier EOF is sticky and replayed
        inline before A's stock launcher could start its retained supervisor.
        """
        if not _on_loop(self._loop) or not callable(notify):
            return False
        with self._lock:
            if self._supervisor_armed:
                return False
            self._supervisor_armed = True
            lost = self._lost
            replay = lost and self._native_notified
            if not replay:
                self._supervisor = notify
        if replay:
            _notify(notify)
        return not lost and self.current()

    def _retire(self):
        with self._lock:
            reader = self._reader
        _retire_reader(reader, self._channel, self._fence)
        self._record_loss()


class StockLossAdopter:
    """Accept one moved endpoint; no raw FD, wire data, or renderer selector."""

    def __init__(self, *, origin_loop: asyncio.AbstractEventLoop, channel: object,
                 fence: object, notify_retired: Callable[[], None] | None = None,
                 enabled: bool = False):
        self._loop, self._channel, self._fence = origin_loop, channel, fence
        self._enabled = enabled
        self._lock = Lock()
        self._spent = False
        self._marker = ArmedStockLoss(_STOCK_LOADER_PRIVATE, original=origin_loop, channel=channel,
                                      fence=fence, notify_retired=notify_retired)
        self._notify_valid = callable(notify_retired)

    def _exact(self, channel, fence) -> bool:
        return (channel is self._channel and fence is self._fence and type(channel) is object
                and type(fence) is object and channel is not fence)

    def retire(self, *, channel: object, fence: object) -> bool:
        """Abort this exact pending lease from native timeout, loss, or cancel."""
        if not self._exact(channel, fence):
            return False
        with self._lock:
            self._spent = True
        self._marker._retire()
        return True

    def adopt(self, *, owned_endpoint: socket.socket, channel: object,
              fence: object) -> ArmedStockLoss | None:
        """The trusted caller moves ownership on entry, including on refusal."""
        if not self._exact(channel, fence):
            _close(owned_endpoint)
            return None
        with self._lock:
            first = not self._spent
            self._spent = True
        if not first:
            _close(owned_endpoint)
            return None  # stale offer must not retire a previously issued marker
        reader = None
        accepted = False
        try:
            if (self._enabled is not True or not self._notify_valid
                    or sys.platform != "linux" or getattr(sys, "frozen", False)
                    or os.uname().machine != "x86_64" or not _on_loop(self._loop)):
                return None
            _check_cancelled()
            reader = StockLossReader.open(endpoint=owned_endpoint, origin_loop=self._loop,
                                          channel=channel, fence=fence, enabled=True)
            _check_cancelled()
            armed = reader is not None and self._marker._arm_reader(reader)
            _check_cancelled()
            if not armed:
                return None
            accepted = True
            return self._marker
        except asyncio.CancelledError:
            raise
        except Exception:
            return None
        finally:
            if not accepted:
                _retire_reader(reader, channel, fence)
                _close(owned_endpoint)
                self._marker._retire()


# Stock join
# Private default-off constructor for the native stock pilot's #33 intake.
#
# The A supervisor passes the original one-use callback and calls prepare once.
# The native caller owns publication, no-poll revocation, and the actual fence.
# Neither the intake nor its existence is a producer, attachment, or Ready.

class StockProducerFactory:
    """Capture exact B scope, then construct one A-compatible intake."""

    def __init__(self, *, origin_loop: asyncio.AbstractEventLoop, view: object, fence: object,
                 config_sha256: str, current: Callable[[], bool] | None = None,
                 enabled: bool = False):
        self._loop, self._view, self._fence = origin_loop, view, fence
        self._config, self._current, self._enabled = config_sha256, current, enabled
        self._lock = Lock()
        self._spent = self._lost = False
        self._pending: tuple[ReferenceType[DesktopLeaseIntake], object] | None = None

    def _exact(self, view, fence) -> bool:
        return (view is self._view and fence is self._fence and type(view) is object
                and type(fence) is object and view is not fence)

    def invalidate(self, *, view: object, fence: object) -> bool:
        """Latch this exact local loss from any thread without an Owner call.

        The native source fences publication and independently wakes A. A
        still owns worker cleanup and the lifetime loss observer.
        """
        if not self._exact(view, fence):
            return False
        with self._lock:
            self._lost = True
            pending, self._pending = self._pending, None
        if pending is not None:
            weak_intake, offer_ref = pending
            intake = weak_intake()
            if intake is not None:
                intake.retire_pending(offer_ref, view=view, fence=fence)
        return True

    def __call__(self, *, offer_ref: object, origin_loop: asyncio.AbstractEventLoop,
                 view: object, fence: object, config_sha256: str,
                 take_offer: TakeOffer) -> DesktopLeaseIntake | None:
        """A's StockIntakeFactory ABI. The original A callback is not wrapped."""
        if (self._enabled is not True or not callable(self._current) or not callable(take_offer)
                or origin_loop is not self._loop or not self._exact(view, fence)
                or type(offer_ref) is not object or offer_ref is view or offer_ref is fence
                or type(config_sha256) is not str or type(self._config) is not str
                or config_sha256 != self._config):
            return None
        try:
            if asyncio.get_running_loop() is not self._loop:
                return None
            review_plan(config_sha256=self._config)
        except (Exception, asyncio.CancelledError):
            return None
        with self._lock:
            if self._spent or self._lost:
                return None
            self._spent = True
        issued = False
        try:
            # A checks intake._take by identity. A alone allows its original
            # closure to be used during prepare and spends it before current().
            intake = DesktopLeaseIntake(offer_ref=offer_ref, origin_loop=origin_loop,
                                        view=view, fence=fence, config_sha256=self._config,
                                        take_offer=take_offer, enabled=True)
            with self._lock:
                if self._lost:
                    return None
                self._pending = (ref(intake), offer_ref)
            if self._current() is not True:
                return None
            with self._lock:
                issued = not self._lost
            return intake if issued else None
        except (Exception, asyncio.CancelledError):
            return None
        finally:
            if not issued:
                self.invalidate(view=view, fence=fence)


# Stock launcher
# Opt-in Linux x86_64 stock GGUF load and idle Quit pilot.
#
# Source/interpreter-only (frozen sidecars rejected). For a trusted native
# registrar, never a renderer, CLI or public HTTP owner.
# No generation admission, automatic retry, UI registration or startup hook.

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
_STOCK_LAUNCHER_PRIVATE = object()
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
        if key is not _STOCK_LAUNCHER_PRIVATE:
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
        return LoadObservation(binding, s.facts, receipt.receipt_sha256, receipt.loaded_at,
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
    lease = StockLease(_STOCK_LAUNCHER_PRIVATE, selection)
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


# Stock bootstrap
# Private, source-only stock handoff. No native registration or automatic launch.
#
# The authenticated native caller owns the sole writer, exact selection, terminal
# fence and pre-attach deadline. It moves a socket, never an FD number from a
# client, and retains this bootstrap until retirement. No attachment, Ready or
# Quit can be inferred from a returned marker, task, EOF or timer.

@dataclass(frozen=True, slots=True, eq=False, repr=False)
class PendingStockLaunch:
    """Trusted host only. The armed reader is provisional, not an owner proof."""

    marker: ArmedStockLoss
    task: asyncio.Task[StockLease | None]


_INGRESS_SECRET = object()


@dataclass(frozen=True, slots=True, eq=False, repr=False, init=False)
class CommittedStockIngress:
    """Historical confirmation of one private Owner-loop ingress; not Ready."""

    _bootstrap: ReferenceType[StockBootstrap]

    def __init__(self, key, bootstrap):
        if key is not _INGRESS_SECRET:
            raise TypeError("Use the stock ingress confirmation boundary")
        object.__setattr__(self, "_bootstrap", ref(bootstrap))


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _HeldIngress:
    offer: PendingStockLaunch
    start: asyncio.Future[None]


def _duration(value) -> bool:
    return (type(value) in (int, float) and 0 < value <= TIMEOUT_MAX
            and math.isfinite(value))


class StockBootstrap:
    """One previously authorized host scope; construct before moving the reader.

    native_current rechecks the exact grant on the original loop. Both hooks
    must be nonblocking; seal_retired is a thread-safe fence/mailbox signal,
    never Registry or UI work. Retire explicitly after observing idle Quit.
    The local watchdog covers reception through supervisor arm only. It does
    not cap cold loading or replace native pre-attach or post-attach deadlines.
    """

    def __init__(self, *, origin_loop: asyncio.AbstractEventLoop, channel: object,
                 view: object, fence: object, snapshot: object, generation: int,
                 model: Path, stamp: tuple[int, ...], quit_token: object,
                 native_current: Callable[[], bool], seal_retired: Callable[[], None],
                 max_handoff_s: float, enabled: bool = False):
        handles = (channel, view, fence, snapshot, quit_token)
        if (not all(type(h) is object for h in handles) or len(set(handles)) != len(handles)
                or not callable(native_current) or not callable(seal_retired)
                or not _duration(max_handoff_s)):
            raise ValueError("Invalid private stock scope")
        self._loop, self._channel = origin_loop, channel
        self._native_current, self._seal_retired = native_current, seal_retired
        self._limit = max_handoff_s
        self._lock = Lock()
        self._spent = self._lost = self._bound = False
        self._deadline = 0.0
        self._watchdog: Timer | None = None
        self._inbound: socket.socket | None = None
        self._marker: ArmedStockLoss | None = None
        self._task: asyncio.Task[StockLease | None] | None = None
        self._held: _HeldIngress | None = None
        self._recorded: CommittedStockIngress | None = None
        self._taking = self._correlated = False
        self._selection = StockSelection(model, stamp, snapshot, view, fence, generation,
                                         self._current, self._bind, self._abort, quit_token)
        self._adopter = StockLossAdopter(
            origin_loop=origin_loop, channel=channel, fence=fence,
            notify_retired=self._on_loss, enabled=enabled)
        self._factory = StockProducerFactory(
            origin_loop=origin_loop, view=view, fence=fence, current=self._current,
            config_sha256=guard.CONFIG, enabled=enabled)
        self._enabled = enabled is True

    def _on_loss(self):
        # Called exactly once by the adopter, possibly on its reader thread.
        with self._lock:
            self._lost = True
            timer = self._watchdog
            inbound, self._inbound = self._inbound, None
            held, self._held = self._held, None
            self._recorded = None
        _close(inbound)
        if timer is not None:
            timer.cancel()
        try:
            self._seal_retired()
        finally:
            try:
                self._factory.invalidate(view=self._selection.view, fence=self._selection.fence)
            finally:
                if held is not None:
                    try:
                        self._loop.call_soon_threadsafe(held.offer.task.cancel, context=Context())
                    except RuntimeError:
                        pass  # The descriptor/fence are already closed if the loop is gone.

    def retire(self, *, channel: object, fence: object) -> bool:
        """The native owner can abort even before the launch task first runs."""
        return self._adopter.retire(channel=channel, fence=fence)

    def _abort(self):
        self.retire(channel=self._channel, fence=self._selection.fence)

    def _expire(self):
        # Neither the Owner loop nor an asyncio done callback need be running.
        with self._lock:
            if self._bound or self._lost:
                return
            self._lost = True
        self._abort()

    def _current(self):
        with self._lock:
            marker = self._marker
            if self._lost or marker is None or not _on_loop(self._loop):
                return False
        if self._native_current() is not True or not marker.current():
            return False
        with self._lock:
            return not self._lost and (self._bound or time.monotonic() < self._deadline)

    def _bind(self, notify):
        marker = self._marker
        if marker is None or not marker.arm_supervisor(notify) or not self._current():
            return False
        with self._lock:
            if (self._lost or self._bound or self._watchdog is None
                    or time.monotonic() >= self._deadline):
                return False
            self._bound = True
            timer = self._watchdog
        timer.cancel()
        return True

    async def _launch_after_accept(self, accepted: asyncio.Future[None], runtime, archive):
        # An eager task factory may enter here inside create_task(). Never
        # construct the launcher coroutine until the last checkpoint passed.
        await accepted
        if not self._current():
            return None
        _check_cancelled()
        return await launch_stock(selection=self._selection, runtime=runtime, archive=archive,
                                  intake_factory=self._factory, enabled=True)

    def _settled(self, task):
        if task.cancelled() or task.exception() is not None or task.result() is None:
            self._abort()

    def accept(self, *, owned_endpoint: socket.socket, channel: object, fence: object,
               runtime: Path, archive: Path, handoff_remaining_s: float) -> PendingStockLaunch | None:
        """Move the endpoint now, not inside a coroutine that may never start.

        Remaining time comes from the native budget; not a wall-clock timestamp.
        A duplicate or foreign offer can only lose its own incoming endpoint.
        """
        if self._reserve(owned_endpoint, channel, fence, handoff_remaining_s):
            return self._receive(runtime, archive, None)
        return None

    def post_from_thread(
        self, *, owned_endpoint: socket.socket, channel: object, fence: object,
        runtime: Path, archive: Path, handoff_remaining_s: float,
        retain: Callable[[PendingStockLaunch], bool],
        hold_for_confirmation: bool = False,
    ) -> None:
        """Move an already authenticated offer from a native loader thread.

        No queue ACK. Only the original loop may retain the provisional marker
        and task. Its nonblocking hook must refuse abandoned offers, never
        publish Ready. Holding for confirmation parks launch. The original loop
        may record the exact retained offer after this callback has returned,
        but recording does not release launch.
        The original caller must retire on abandonment or close its sole writer.
        No renderer or wire credentials are accepted.
        """
        if not self._reserve(owned_endpoint, channel, fence, handoff_remaining_s):
            return
        posted = False
        try:
            if (not callable(retain) or type(hold_for_confirmation) is not bool
                    or not self._loop.is_running()):
                return
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass  # dedicated loader thread, not an asyncio caller
            else:
                return
            self._loop.call_soon_threadsafe(self._receive_posted, runtime, archive,
                                            retain, hold_for_confirmation, context=Context())
            posted = True
        except Exception:
            return
        finally:
            if not posted:
                self._abort()

    def _held_live(self, held):
        offer = held.offer
        return (offer.marker is self._marker and offer.task is self._task
                and not held.start.done() and not offer.task.done()
                and not offer.task.cancelling() and self._current())

    def _receive_posted(self, runtime, archive, retain, hold):
        pending = self._receive(runtime, archive, retain, hold=hold)
        if type(pending) is not _HeldIngress:
            return
        staged = False
        try:
            if not self._held_live(pending):
                return
            with self._lock:
                if self._lost or self._held is not None or time.monotonic() >= self._deadline:
                    return
                self._held = pending
                staged = True
        except (Exception, asyncio.CancelledError):
            return
        finally:
            if not staged:
                self._abort()
                pending.offer.task.cancel()

    def take_confirmation(
        self, offer: PendingStockLaunch, *, channel: object, fence: object,
    ) -> CommittedStockIngress | None:
        """Consume the exact retained offer only after its original callback returned.

        Host-private historical confirmation does not resolve the launch gate.
        The original watchdog and retention still own the parked reader and task.
        """
        if (not _on_loop(self._loop) or channel is not self._channel
                or fence is not self._selection.fence):
            return None
        with self._lock:
            held = self._held
            if held is None or held.offer is not offer or self._taking or self._recorded is not None:
                return None
            self._taking = True
        try:
            _check_cancelled()
            if self._held_live(held):
                _check_cancelled()
                with self._lock:
                    if (self._held is held and self._recorded is None and not self._lost
                            and not held.start.done()
                            and not offer.task.cancelling() and not offer.task.done()
                            and time.monotonic() < self._deadline):
                        confirmation = CommittedStockIngress(_INGRESS_SECRET, self)
                        self._recorded = confirmation
                        return confirmation
        except (Exception, asyncio.CancelledError):
            pass
        finally:
            with self._lock:
                self._taking = False
        self._abort()
        return None

    def take_reader_correlation(
        self, confirmation: CommittedStockIngress, offer: PendingStockLaunch, *,
        channel: object, view: object, fence: object, snapshot: object, generation: int,
    ) -> int | None:
        """Take one current-scope kernel observation for the trusted native caller.

        This is not a wire ACK, a peer credential, a launch grant, or Ready.
        Both reader and retained task are still parked under the original
        deadline. The caller must independently recheck native peer, loss and
        cutoffs at its receiver; a past correlation cannot be reused as proof.
        """
        scope = self._selection
        if (not _on_loop(self._loop) or channel is not self._channel or fence is not scope.fence
                or view is not scope.view or snapshot is not scope.snapshot
                or type(generation) is not int or type(scope.generation) is not int
                or generation != scope.generation or generation <= 0
                or type(confirmation) is not CommittedStockIngress):
            return None
        with self._lock:
            held = self._held
            if (self._taking or self._correlated or held is None or held.offer is not offer
                    or self._recorded is not confirmation or confirmation._bootstrap() is not self):
                return None
            self._taking = True
        try:
            _check_cancelled()
            if self._held_live(held):
                cookie = offer.marker._retained_reader_cookie()
                if cookie is not None and self._held_live(held):
                    _check_cancelled()
                    with self._lock:
                        if (self._held is held and self._recorded is confirmation and not self._lost
                                and not held.start.done()
                                and not offer.task.cancelling() and not offer.task.done()
                                and time.monotonic() < self._deadline):
                            self._correlated = True
                            return cookie
        except (Exception, asyncio.CancelledError):
            pass
        finally:
            with self._lock:
                self._taking = False
        self._abort()  # the exact candidate could not produce current correlation
        return None

    def _current_frozen_reply(
        self, confirmation: CommittedStockIngress, offer: PendingStockLaunch,
    ) -> bool:
        """Recheck the exact still-parked correlation before its private reply."""
        if not _on_loop(self._loop) or type(confirmation) is not CommittedStockIngress:
            return False
        with self._lock:
            held = self._held
            if (not self._correlated or self._lost or held is None or held.offer is not offer
                    or self._recorded is not confirmation or confirmation._bootstrap() is not self):
                return False
        if not self._held_live(held):
            return False
        with self._lock:
            return (self._held is held and self._recorded is confirmation and not self._lost
                    and not held.start.done() and not offer.task.done()
                    and not offer.task.cancelling() and time.monotonic() < self._deadline)

    def _reserve(self, owned_endpoint, channel, fence, remaining):
        received = time.monotonic()
        # Spend synchronously. Never pin a moved socket in a queued Handle:
        # retirement and the same handoff timer can close it on a stalled loop.
        with self._lock:
            first = (channel is self._channel and fence is self._selection.fence
                     and not self._spent and not self._lost)
            if first:
                self._spent = True
                self._inbound = owned_endpoint
        if not first:
            _close(owned_endpoint)
            return False

        reserved = False
        try:
            if (not self._enabled or type(owned_endpoint) is not socket.socket
                    or not _duration(remaining) or remaining > self._limit):
                return False
            self._deadline = received + remaining
            delay = self._deadline - time.monotonic()
            if delay <= 0:
                return False
            timer = Timer(min(delay, remaining), self._expire)
            timer.daemon = True
            with self._lock:
                if self._lost:
                    return False
                self._watchdog = timer
            timer.start()
            reserved = True
            return True
        except Exception:
            return False
        finally:
            if not reserved:
                self._abort()

    def _receive(self, runtime, archive, retain, *, hold=False):
        pending = owned_endpoint = None
        try:
            with self._lock:
                if self._lost or not _on_loop(self._loop) or time.monotonic() >= self._deadline:
                    return None
            _check_cancelled()
            if self._native_current() is not True:
                return None
            _check_cancelled()
            with self._lock:
                if self._lost or time.monotonic() >= self._deadline:
                    return None
                owned_endpoint, self._inbound = self._inbound, None
            marker = self._adopter.adopt(
                owned_endpoint=owned_endpoint, channel=self._channel, fence=self._selection.fence)
            if marker is None:
                return None
            self._marker = marker
            if not self._current():
                return None
            _check_cancelled()
            accepted = self._loop.create_future()
            launch = self._launch_after_accept(accepted, runtime, archive)
            try:
                task = self._loop.create_task(launch)
            except BaseException:
                launch.close()
                raise
            self._task = task
            task.add_done_callback(self._settled)
            if not self._current() or task.cancelling() or task.done():
                return None
            _check_cancelled()
            offer = PendingStockLaunch(marker, task)
            if retain is not None:
                kept = retain(offer)
                if inspect.iscoroutine(kept):
                    kept.close()
                if (kept is not True or not self._current()
                        or task.cancelling() or task.done()):
                    return None
                _check_cancelled()
            if hold:
                pending = _HeldIngress(offer, accepted)
            else:
                accepted.set_result(None)
                pending = offer
            return pending
        except asyncio.CancelledError:
            if retain is None:
                raise
            return None
        except Exception:
            return None
        finally:
            if pending is None:
                _close(owned_endpoint)
                self._abort()
                if self._task is not None and not self._task.done():
                    self._task.cancel()


# Stock offer transport
# Private Linux x64 DF-A1 receiver. Framing is not native authority.

_FRAME = b"DF-A1"
_INT = struct.Struct("@i")
# Linux x86_64 UAPI constants, including those absent from CPython 3.12.
# include/linux/socket.h and include/uapi/asm-generic/socket.h.
_SCM_PIDFDS = (getattr(socket, "SCM_PIDFD", 4), getattr(socket, "SCM_PIDFD_THREAD", 5))
_SO_PASSPIDFDS = (getattr(socket, "SO_PASSPIDFD", 76),
                 getattr(socket, "SO_PASSPIDFD_THREAD", 86))


class OfferRejected(ValueError):
    pass


def _anonymous_connected(sock, kind):
    return (sock.getsockopt(socket.SOL_SOCKET, socket.SO_DOMAIN) == socket.AF_UNIX
            and sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == kind
            and sock.getsockopt(socket.SOL_SOCKET, socket.SO_PROTOCOL) == 0
            and sock.getsockname() == "" and sock.getpeername() == "")


def _pidfd_options_disabled(control):
    for option in _SO_PASSPIDFDS:
        try:
            if control.getsockopt(socket.SOL_SOCKET, option):
                return False
        except OSError as error:
            if error.errno != errno.ENOPROTOOPT:
                raise  # Older kernels do not implement these socket options.
    return True


def _consume_frame(payload, records, flags, address):
    received = []
    reader = None
    try:
        malformed = False
        # The kernel can install FDs even with empty data, truncation or extra rights.
        for level, kind, data in records:
            if level != socket.SOL_SOCKET or kind not in (socket.SCM_RIGHTS, *_SCM_PIDFDS):
                malformed = True
                continue
            malformed |= kind != socket.SCM_RIGHTS  # Reject pidfds but close them.
            remainder = len(data) % _INT.size
            malformed |= not data or bool(remainder)
            received.extend(fd for (fd,) in _INT.iter_unpack(data[:len(data) - remainder]))
        if (malformed or flags & ~socket.MSG_CMSG_CLOEXEC or address is not None
                or payload != _FRAME or len(received) != 1):
            raise OfferRejected("invalid native offer frame")

        raw = received[0]
        if os.get_inheritable(raw):
            raise OfferRejected("native offer must be CLOEXEC")

        # Shape-check through a separately owned socket wrapper. dup2 keeps the same
        # file description; all received raw FDs remain independently closable even
        # if allocation, duplication or socket inspection fails.
        reader, unused = socket.socketpair(
            socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_NONBLOCK,
        )
        unused.close()
        os.dup2(raw, reader.fileno(), inheritable=False)
        if reader.get_inheritable() or not _anonymous_connected(reader, socket.SOCK_STREAM):
            raise OfferRejected("expected an anonymous connected Unix stream")

        # Probe this EOF-only loss reader without consuming data or changing the
        # shared open-file flags. Alive now is not an even-later admission proof.
        try:
            reader.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        except BlockingIOError:
            pass
        else:
            raise OfferRejected("loss reader is retired or not idle")

        result, reader = reader, None
        return result
    except OSError:
        raise OfferRejected("invalid native offer descriptor") from None
    finally:
        if reader is not None:
            with suppress(OSError):
                reader.close()
        for fd in received:
            # Linux releases the FD even if close reports EINTR. Never retry by number.
            with suppress(OSError):
                os.close(fd)


def receive_one(control):
    """Return owned socket or None if no message. Invalid datagrams raise.

    Caller owns the control socket and must retire it after a decision. This
    checks framing, descriptor shape and current idle state. It does not
    authenticate the peer or establish the lease, deadline or future liveness.
    Only the sole, trusted owner of the control socket may call this function;
    it must not run concurrently with control option changes. The returned
    wrapper preserves the underlying file flags. Keep using MSG_DONTWAIT until
    the next owner explicitly configures nonblocking mode.
    """
    required = ("MSG_CMSG_CLOEXEC", "MSG_DONTWAIT", "MSG_PEEK", "SO_DOMAIN",
                "SO_PROTOCOL", "SOCK_NONBLOCK")
    if (sys.platform != "linux" or os.uname().machine != "x86_64"
            or not all(hasattr(socket, key) for key in required)):
        raise OfferRejected("unsupported native offer transport")
    try:
        if control.gettimeout() != 0.0 or not _anonymous_connected(control, socket.SOCK_DGRAM):
            raise OfferRejected("expected a private nonblocking Unix datagram socket")
        if not _pidfd_options_disabled(control):
            raise OfferRejected("unexpected pidfd receive option")
        packet = control.recvmsg(
            len(_FRAME), socket.CMSG_SPACE(2 * _INT.size),
            socket.MSG_CMSG_CLOEXEC | socket.MSG_DONTWAIT,
        )
    except BlockingIOError:
        return None
    except OSError:
        raise OfferRejected("native offer receive failed") from None
    return _consume_frame(*packet)


# Stock frozen ack
# Internal reply sink for an already authenticated packaged Owner session.
#
# There is deliberately no installed issuer or caller here. The future native
# entry must transfer only its exact post-R1 session, with exclusive control
# socket custody and the original native cutoff in the shared monotonic domain.
# A socket, document labels, this local object, a write, or the kernel cookie
# alone cannot authenticate a native source or admit a worker/renderer.

_SEAL = object()
_MARKER = b"DF-O1"


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _FrozenReplyBinding:
    loop: asyncio.AbstractEventLoop
    stock: StockBootstrap
    confirmation: CommittedStockIngress
    offer: PendingStockLaunch
    channel: object
    view: object
    fence: object
    snapshot: object
    generation: int
    tag: bytes
    not_after_ns: int


def _packaged_linux() -> bool:
    return (sys.platform == "linux" and getattr(sys, "frozen", False) is True
            and os.uname().machine == "x86_64")


class _FrozenReplySession:
    """Owned post-R1 control, already resecured CLOEXEC by the native entry.

    The seal is a local API boundary, not peer authentication. No production
    path may construct this object from raw descriptors, role flags, argv,
    environment, public IPC, or the historical stock confirmation.
    """
    __slots__ = ("_binding", "_control", "_lock")

    def __init__(self, seal, binding: _FrozenReplyBinding, *, owned_control: socket.socket):
        if seal is not _SEAL or type(binding) is not _FrozenReplyBinding:
            _close(owned_control)
            raise TypeError("A private scoped reply is required")
        self._binding = binding
        self._control = owned_control
        self._lock = Lock()

    def _take_control(self):
        with self._lock:
            control, self._control = self._control, None
        return control

    def close(self):
        _close(self._take_control())


def _emit_frozen_owner_reply(session: _FrozenReplySession | None) -> bool:
    """Attempt a single nonblocking transport reply. True only means written."""
    if type(session) is not _FrozenReplySession:
        return False
    control = session._take_control()
    binding = session._binding
    try:
        if (type(control) is not socket.socket or not _packaged_linux()
                or not _on_loop(binding.loop) or type(binding.stock) is not StockBootstrap
                or type(binding.tag) is not bytes or len(binding.tag) != 16
                or type(binding.not_after_ns) is not int
                or binding.not_after_ns <= time.monotonic_ns()):
            return False
        # A Python socket with a positive timeout can wait before send even
        # with MSG_DONTWAIT, so require an already nonblocking owned endpoint.
        if (control.gettimeout() != 0.0 or control.get_inheritable()
                or not _anonymous_connected(control, socket.SOCK_DGRAM)):
            return False
        _check_cancelled()
        cookie = binding.stock.take_reader_correlation(
            binding.confirmation, binding.offer, channel=binding.channel,
            view=binding.view, fence=binding.fence, snapshot=binding.snapshot,
            generation=binding.generation,
        )
        if type(cookie) is not int or not 0 < cookie < 1 << 64:
            return False
        packet = _MARKER + binding.tag + cookie.to_bytes(8, "big")
        if not binding.stock._current_frozen_reply(binding.confirmation, binding.offer):
            return False
        _check_cancelled()
        if binding.not_after_ns <= time.monotonic_ns():
            return False
        # No ancillary descriptors, retry, fallback or launch-gate release.
        # The native peer independently gives loss/expiry precedence if they
        # race this syscall, even if the datagram reaches its receive queue.
        return control.send(packet, socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL) == len(packet)
    except (Exception, asyncio.CancelledError):
        return False
    finally:
        _close(control)
