"""Private Linux Desktop one-shot adapter. No listener, worker, or default registrar."""
from __future__ import annotations

from asyncio import CancelledError
from collections.abc import Callable
from dataclasses import dataclass, field
import re
from threading import Lock, get_ident
from typing import Literal
from weakref import WeakSet

from .owner import Attempt, Binding, Event, Owner, SubmissionUnconfirmed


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
_PRIVATE = object()
_MISSING = object()
_ADOPTION_LOCK = Lock()
_ADOPTED: WeakSet[Owner] = WeakSet()
_MODEL = re.compile(r"df-[0-9a-f]{64}\Z")


class DesktopSession:
    """Use open() with an externally verified lease; dispatch exactly one chat."""

    def __init__(self, key, lease: ExclusiveOwnerLease, current_exclusive: Guard):
        if key is not _PRIVATE:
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
                or type(lease.model_id) is not str or not _MODEL.fullmatch(lease.model_id)):
            return None
        # One adoption per exact local Owner, including failed activation.
        # No wait on host and no callbacks while this lock is held.
        with _ADOPTION_LOCK:
            if lease._spent or lease.owner in _ADOPTED:
                return None
            object.__setattr__(lease, "_spent", True)
            _ADOPTED.add(lease.owner)
        session = cls(_PRIVATE, lease, current_exclusive)
        if not session._current() or session._owner_turn() is not None:
            return None
        return session

    def _request(self, lease: ExclusiveOwnerLease, view: object) -> bool:
        return (lease is self._lease and view is lease.view and get_ident() == self._thread)

    def _owner_turn(self) -> object:
        # Read-only check of the two pinned 354f173 Owner fields. There is no
        # scoped Desktop accessor on that baseline. Missing fields fail closed;
        # this is defense in depth, not a substitute for trusted exclusivity.
        return getattr(self._lease.owner, "_active", _MISSING)

    def _binding_matches(self) -> bool:
        return getattr(self._lease.owner, "_binding", _MISSING) is self._lease.binding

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
                if (type(event) is not Event or event.handle is not attempt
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
