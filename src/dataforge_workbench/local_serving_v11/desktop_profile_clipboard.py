"""Private Desktop clipboard completion orchestration; no installed provider.

Only the trusted host may inject the native authority and clipboard sink.
A local gesture marker or matching acknowledgement does not authenticate the
native producer. The existing completion operation is evidence-only; the separate
private copy operation admits a profile only for an enrolled profile provider.
"""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from threading import Event, Lock
from types import CoroutineType

from .desktop_profile_copy import CopyReceiptGate, _CopyOffer, _GestureMarker
from .entrypoint import ReviewSession
from .server import LocalServer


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
