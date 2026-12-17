"""Opt-in API 1.1 transport. Use on the same asyncio loop as the injected Owner.

Call await LocalServer(owner).start(), issue_key() once per trusted client and
await stop() on disable. stop() never stops the shared worker or Desktop. Its
result covers this listener and its own HTTP turns only. A False result needs
owner attention, not an automatic retry or a synthetic cancellation ACK.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, fields
import json
import math
import re
import secrets
from threading import Event as ThreadEvent
import socket
from types import CoroutineType

from . import _http
from .owner import Busy, Event, Owner, SubmissionUnconfirmed, Unavailable, UnknownModel


_LOOPBACK = "127.0.0.1"
_POLL = 0.01


@dataclass(frozen=True, slots=True)
class Deadlines:
    """Host-only seconds; clients cannot increase budgets or request retries."""

    read: float = 5
    first_token: float = 60
    idle: float = 30
    total: float = 180
    write: float = 5
    cleanup: float = 5

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) not in (int, float) or not (0 < value <= 3600 and math.isfinite(value)):
                raise ValueError("invalid deadline")


@dataclass(slots=True, eq=False, repr=False)
class _Turn:
    credential: bytes
    handle: object


# Fingerprints only; never evict a once-disclosed native bearer on this listener.
_NATIVE_PROFILE_BUDGET = 64


class _ProfileTicket:
    __slots__ = ()


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ProfileGrant:
    ticket: _ProfileTicket
    source: Owner
    model: tuple[str, int]
    source_lost: ThreadEvent | None = None


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _ProfileCopyScope:
    loop: asyncio.AbstractEventLoop
    listener: asyncio.Server
    source: Owner
    base: str


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _PendingNativeProfile:
    scope: _ProfileCopyScope
    model: tuple[str, int]
    key: bytes


class LocalServer:
    """One listener epoch. No implicit backend, environment or shared token."""

    def __init__(self, owner: Owner, *, deadlines: Deadlines = Deadlines()):
        if owner is None or type(deadlines) is not Deadlines:
            raise ValueError("owner and deadlines required")
        self._owner, self._limits = owner, deadlines
        self._server = self._maintenance = self._loop = None
        self._lock = asyncio.Lock()
        self._connections = {}
        self._keys = set()
        self._profile_grants: dict[bytes, _ProfileGrant] = {}
        self._native_pending: _PendingNativeProfile | None = None
        self._native_fingerprints: set[bytes] = set()
        self._copying_profile = False
        self._active = self._draining = None
        self._enabled = self._fault = False
        self._stop_task = self._stopped = None
        self.base_url = None

    async def start(self):
        async with self._lock:
            if self._server is not None or self._stop_task is not None:
                raise RuntimeError("new listener required")
            self._loop = asyncio.get_running_loop()
            self._server = await asyncio.start_server(
                self._accept, _LOOPBACK, 0, family=socket.AF_INET, start_serving=False,
                backlog=8, limit=_http.HEAD_LIMIT, reuse_address=False)
            try:
                sock, = self._server.sockets
                ip, port = sock.getsockname()
                if ip != _LOOPBACK or not 1 <= port <= 65535:
                    raise RuntimeError("unexpected binding")
                self._authority = f"{ip}:{port}"
                if self._stop_task is not None:
                    raise RuntimeError("listener disabled during start")
                await self._server.start_serving()
                if self._stop_task is not None:
                    raise RuntimeError("listener disabled during start")
                self.base_url = f"http://{self._authority}/v1"
                self._enabled = True
                self._maintenance = asyncio.create_task(self._maintain())
                return self
            except BaseException:
                self._server.close()
                await self._server.wait_closed()
                raise

    def _can_issue(self):
        return (self._enabled and self._loop is asyncio.get_running_loop()
                and len(self._keys) < 16)

    def _new_credential(self):
        if not self._can_issue():
            raise RuntimeError("credential issuance unavailable")
        token = secrets.token_hex(32)
        key = _http.fingerprint(token)
        if key in self._keys or key in self._native_fingerprints:
            raise RuntimeError("credential collision")
        return token, key

    def issue_key(self):
        if self._copying_profile:
            raise RuntimeError("credential issuance unavailable")
        token, key = self._new_credential()
        self._keys.add(key)
        return token

    def copy_connection_profile(self, write_text):
        """Give one transient profile only to an explicit trusted host sink.

        The synchronous sink must return exactly True to acknowledge the copy.
        The key is unusable on refusal, error, or changed listener/model. The
        return value is only this listener's revocation handle, not the text.
        """
        if not self._copying_profile and callable(write_text):
            self._copying_profile = True
            try:
                ticket = self._copy_profile(write_text)
                if ticket is not None:
                    return ticket
            except (Exception, asyncio.CancelledError):
                pass  # do not expose the sink's exception or its payload
            finally:
                self._copying_profile = False
        raise RuntimeError("connection profile unavailable")

    def _profile_copy_current(self, scope: _ProfileCopyScope) -> bool:
        return (self._loop is scope.loop and self._server is scope.listener
                and self._owner is scope.source and self._can_issue()
                and self.base_url == scope.base == f"http://{self._authority}/v1"
                and scope.listener.is_serving())

    def _prepare_profile(self):
        # Exact Owner latches the original Binding and receipt; the original
        # asyncio.Server, not its port/URL alone, must still be serving.
        source, listener, loop = self._owner, self._server, self._loop
        if type(source) is not Owner or listener is None or loop is None:
            return None
        scope = _ProfileCopyScope(loop, listener, source, f"http://{self._authority}/v1")
        if not self._profile_copy_current(scope):
            return None
        model = self._current_model()
        if not self._profile_copy_current(scope):
            return None
        token, key = self._new_credential()
        profile = json.dumps(
            {"base_url": scope.base, "model": model[0], "api_key": token},
            separators=(",", ":"), ensure_ascii=True,
        )
        return scope, model, key, profile

    def _profile_observation_current(self, scope, model):
        return (self._profile_copy_current(scope) and self._current_model() == model
                and self._profile_copy_current(scope))

    def _commit_observed_profile(self, scope, model, key, *, source_lost=None):
        # Caller must first re-observe the exact loaded model. No observer,
        # native provider or sink callback may run inside this transition.
        if (not self._profile_copy_current(scope) or key in self._keys
                or (source_lost is not None and source_lost.is_set())):
            return None
        ticket = _ProfileTicket()
        self._profile_grants[key] = _ProfileGrant(ticket, scope.source, model, source_lost)
        try:
            self._keys.add(key)
        except BaseException:
            self._profile_grants.pop(key, None)
            raise
        return ticket

    def _has_native_profile_budget(self):
        return (self._native_pending is None and not self._copying_profile
                and len(self._native_fingerprints) < _NATIVE_PROFILE_BUDGET)

    def _prepare_native_profile(self):
        if not self._has_native_profile_budget():
            return None
        material = self._prepare_profile()
        if material is None or not self._has_native_profile_budget():
            return None
        scope, model, key, profile = material
        pending = _PendingNativeProfile(scope, model, key)
        # Burn the fingerprint before disclosing the pending profile. Even if
        # the write succeeded but its acknowledgement failed, it may already
        # be held by the clipboard. Revocation and abandonment never unburn it.
        self._native_fingerprints.add(key)
        self._native_pending = pending
        return pending, profile

    def _commit_native_profile(self, pending, *, source_lost):
        if self._native_pending is not pending:
            return None
        self._native_pending = None
        return self._commit_observed_profile(
            pending.scope, pending.model, pending.key, source_lost=source_lost,
        )

    def _discard_native_profile(self, pending):
        if self._loop is asyncio.get_running_loop() and self._native_pending is pending:
            self._native_pending = None

    def _copy_profile(self, write_text):
        prepared = self._prepare_profile()
        if prepared is None:
            return None
        scope, model, key, profile = prepared
        copied = write_text(profile)
        if type(copied) is CoroutineType:
            copied.close()  # a synchronous-only sink must not leave an unawaited coroutine
        if copied is not True or not self._profile_observation_current(scope, model):
            return None
        return self._commit_observed_profile(scope, model, key)

    def _profile_ticket_enrolled(self, ticket):
        return (self._loop is asyncio.get_running_loop() and type(ticket) is _ProfileTicket
                and any(grant.ticket is ticket for grant in self._profile_grants.values()))

    def revoke_connection_profile(self, ticket):
        if self._loop is not asyncio.get_running_loop():
            raise RuntimeError("use the listener loop")
        if type(ticket) is _ProfileTicket:
            key = next((key for key, grant in self._profile_grants.items()
                        if grant.ticket is ticket), None)
            if key is not None:
                return self._revoke_key(key)
        return False

    def revoke(self, token):
        if self._loop is not asyncio.get_running_loop():
            raise RuntimeError("use the listener loop")
        try:
            key = _http.fingerprint(token)
        except _http.Reject:
            return False
        return self._revoke_key(key)

    def _revoke_key(self, key):
        if key not in self._keys:
            return False
        self._keys.remove(key)
        self._profile_grants.pop(key, None)
        if self._active is not None and self._active.credential == key:
            self._cancel(self._active)
        return True

    def _authorized(self, key):
        if not self._enabled or key not in self._keys:
            return False
        grant = self._profile_grants.get(key)
        return grant is None or grant.source_lost is None or not grant.source_lost.is_set()

    def _fail_closed(self):
        self._enabled, self._fault = False, True
        self._keys.clear()
        self._profile_grants.clear()
        self._native_pending = None
        self._server.close()

    def _cancel(self, turn):
        if self._active is not turn:
            return
        self._active = None
        self._draining = turn.handle
        try:
            self._owner.cancel(turn.handle)
        except Exception:
            self._fail_closed()

    def _tick(self):
        if self._active is not None or self._draining is not None:
            self._owner.tick()
        if self._draining is not None and self._owner.drained(self._draining) is True:
            self._draining = None

    async def _maintain(self):
        try:
            while self._enabled:
                self._tick()
                await asyncio.sleep(_POLL)
        except Exception:
            self._fail_closed()
            if self._active is not None:
                self._cancel(self._active)

    async def stop(self) -> bool:
        """Join HTTP-only cleanup. Keep the listener loop alive until it settles.

        A cancelled caller leaves the same bounded operation running. Disabling
        this listener never calls Owner.shutdown() or stops Desktop work.
        """
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("use the listener loop")
        if self._stop_task is None:
            # Seal admission and retain the job before *any* cancellable wait,
            # including a concurrent start() holding the lifecycle lock.
            self._loop = loop
            self._enabled = False
            self.base_url = None
            self._keys.clear()
            self._profile_grants.clear()
            self._native_pending = None
            deadline = loop.time() + self._limits.cleanup
            # Publish the exact cleanup task before eager Stop can call Owner.
            published = loop.create_future()
            self._stop_task = loop.create_task(self._stop_once(deadline, published))
            published.set_result(None)
        return await asyncio.shield(self._stop_task)

    async def _stop_once(self, deadline, published):
        try:
            await published
            if self._server is not None:
                self._server.close()
            async with asyncio.timeout_at(deadline):
                async with self._lock:
                    if self._active is not None:
                        self._cancel(self._active)
                    pending = list(self._connections)
                    if self._maintenance is not None:
                        pending.append(self._maintenance)
                    for writer in self._connections.values():
                        writer.transport.abort()
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    if self._server is not None:
                        await self._server.wait_closed()
                    while self._draining is not None:
                        self._tick()
                        if self._draining is not None:
                            await asyncio.sleep(_POLL)
            # A synchronous host callback may itself have crossed the bound.
            self._stopped = (self._loop.time() < deadline and not self._fault
                             and (self._server is None or not self._server.sockets)
                             and not self._connections)
        except (Exception, asyncio.CancelledError):
            # Latch an unconfirmed outcome even when no caller remains.
            self._stopped = False
        return self._stopped

    def _accept(self, reader, writer):
        if (not self._enabled or len(self._connections) >= 8
                or (writer.get_extra_info("peername") or (None,))[0] != _LOOPBACK):
            writer.transport.abort()
            return
        task = asyncio.create_task(self._handle(reader, writer))
        self._connections[task] = writer
        task.add_done_callback(self._retire)

    def _retire(self, task):
        writer = self._connections.pop(task)
        if not writer.is_closing():
            writer.transport.abort()
        if not task.cancelled() and task.exception() is not None:
            self._fail_closed()

    async def _handle(self, reader, writer):
        response = _http.Response(writer, self._limits.write)
        try:
            try:
                async with asyncio.timeout(self._limits.read):
                    request = await _http.receive(reader, self._authority, self._authorized)
            except TimeoutError:
                return await response.error(408, "request_timeout")
            except _http.Reject as exc:
                return await response.error(exc.status, exc.code)

            # One request per socket. Watch disconnects even before first text.
            gone = asyncio.create_task(reader.read(1))
            try:
                await asyncio.sleep(0)
                if not gone.done() and self._authorized(request.credential):
                    await self._route(request, response, gone)
            except _http.Reject as exc:
                await response.error(exc.status, exc.code)
            finally:
                gone.cancel()
                await asyncio.gather(gone, return_exceptions=True)
        except (OSError, TimeoutError):
            pass  # peer gone or write stalled; never retry a partial response
        finally:
            writer.close()
            try:
                async with asyncio.timeout(self._limits.write):
                    await writer.wait_closed()
            except (OSError, TimeoutError):
                writer.transport.abort()

    def _current_model(self):
        observed = self._owner.discover()
        if observed is None:
            raise Unavailable
        model, created = observed
        if (type(model) is not str or not re.fullmatch(r"df-[0-9a-f]{64}", model)
                or model == "df-" + "0" * 64 or type(created) is not int
                or not 0 <= created < 2**53):
            raise Unavailable
        return model, created

    async def _route(self, req, response, gone):
        grant = self._profile_grants.get(req.credential)
        try:
            model, created = self._current_model()
        except Exception:
            if grant is not None:
                self._revoke_key(req.credential)
                raise _http.Reject(401, "invalid_api_key") from None
            raise _http.Reject(503, "model_not_ready") from None
        if not self._authorized(req.credential):
            raise _http.Reject(401, "invalid_api_key")
        if grant is not None and (grant.source is not self._owner or grant.model != (model, created)):
            self._revoke_key(req.credential)
            raise _http.Reject(401, "invalid_api_key")
        if req.model is None:
            return await response.send(200, {"object": "list", "data": [
                {"id": model, "object": "model", "created": created, "owned_by": "local"}]})
        try:
            if req.model != model:
                raise UnknownModel
            if self._draining is not None:
                self._tick()
            if self._active is not None or self._draining is not None:
                raise Busy
            handle = self._owner.start(model, req.messages)
            if handle is None:
                raise RuntimeError
        except Busy:
            raise _http.Reject(429, "busy") from None
        except UnknownModel:
            raise _http.Reject(404, "model_not_found") from None
        except SubmissionUnconfirmed as exc:
            # Dispatch may have reached the backend; never guess or retry it.
            self._draining = exc.handle
            raise _http.Reject(503, "dispatch_unconfirmed") from None
        except Unavailable:
            raise _http.Reject(503, "model_not_ready") from None
        except Exception:
            self._fail_closed()
            raise _http.Reject(503, "host_unavailable") from None

        turn = self._active = _Turn(req.credential, handle)
        try:
            await self._produce(turn, req, response, gone)
        finally:
            self._cancel(turn)  # exact identity; no-op on terminal or prior revoke

    async def _produce(self, turn, req, response, gone):
        start = self._loop.time()
        deadline = start + self._limits.first_token
        end = start + self._limits.total
        pieces, size, nonblank = [], 0, False
        while self._active is turn and self._authorized(turn.credential) and not gone.done():
            if self._loop.time() >= min(deadline, end):
                raise _http.Reject(504, "timeout")
            try:
                event = self._owner.poll(turn.handle)
            except Exception:
                raise _http.Reject(502, "incomplete_response") from None
            if self._active is not turn or not self._authorized(turn.credential):
                return
            if self._loop.time() >= min(deadline, end):
                raise _http.Reject(504, "timeout")
            if event is None:
                await asyncio.wait([gone], timeout=_POLL)
                continue
            if (type(event) is not Event or event.handle is not turn.handle
                    or type(event.text) is not str or type(event.kind) is not str):
                raise _http.Reject(502, "incomplete_response")
            if event.kind == "timeout":
                raise _http.Reject(504, "timeout")
            if event.kind in ("stop", "length") and not event.text and nonblank:
                # A reason without this exact turn's confirmed idle is not terminal.
                if self._owner.drained(turn.handle) is not True:
                    raise _http.Reject(502, "incomplete_response")
                self._active = None
                text = None if req.stream else "".join(pieces)
                return await response.completion(req, text, event.kind)
            text = event.text
            if (event.kind != "delta" or not text or len(text) > _http.BODY_LIMIT
                    or "\x00" in text or len(pieces) >= 4096):
                raise _http.Reject(502, "incomplete_response")
            try:
                size += len(text.encode("utf-8"))
            except UnicodeError:
                raise _http.Reject(502, "incomplete_response") from None
            if size > _http.BODY_LIMIT:
                raise _http.Reject(502, "incomplete_response")
            pieces.append(text)
            nonblank |= bool(text.strip())
            deadline = self._loop.time() + self._limits.idle
            if req.stream:
                await response.completion(req, text)
            await asyncio.sleep(0)
