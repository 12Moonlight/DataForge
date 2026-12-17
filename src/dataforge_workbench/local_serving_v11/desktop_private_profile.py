"""Private host profile transfer. Public Copy never contains a credential.

No desktop startup or renderer path constructs a recipient authorizer. A
future host adapter must bind an OS-authenticated client incarnation to the
actual private channel, not infer it from a PID, label, display or HTTP IP.
"""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
import json
import re
from threading import Event, Lock
from types import CoroutineType
from weakref import WeakSet

from .entrypoint import ReviewSession
from .owner import Owner
from .server import LocalServer, _ProfileCopyScope

_MAX_OFFER_SECONDS = 5
_PUBLIC_URL = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1")
_MODEL = re.compile(r"df-[0-9a-f]{64}")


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
        if not _MODEL.fullmatch(model[0]) or not _public_current(server, scope):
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
class _Pending:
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
                    or not start < recipient.cutoff <= start + _MAX_OFFER_SECONDS
                    or not self._current(recipient)):
                return None
            self._spent.add(gesture)
            material = self._server._prepare_native_profile()
            if material is None:
                return None
            reservation, profile = material
            del material
            pending = self._pending = _Pending(recipient, _TransferOffer(), reservation)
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
