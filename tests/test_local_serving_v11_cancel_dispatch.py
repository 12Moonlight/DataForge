"""Private #15 origin fixture only. No production issuer, IPC, TCP or worker.

Script the *missing* trusted, exclusive registrar on the Owner loop. The real
Owner, LinuxHost, one-shot native parser and #55 observation still have to
agree. A scripted grant is not evidence of a click, a live peer or Stop.
"""
import asyncio
import sys
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import server
from dataforge_workbench.local_serving_v11.desktop_cancel_handoff import (
    CancelHandoff, Observation, _on,
)
from dataforge_workbench.local_serving_v11.owner import Cancel, _native_plan
import test_local_serving_v11_linux_host as wire


class _ScriptedIssuer:
    """One synthetic registration and one intent; no trust obtained from HTTP."""

    def __init__(self, owner, host, attempt):
        self.owner, self.host, self.attempt = owner, host, attempt
        self.view, self.fence, self.request = object(), object(), object()
        self.ever_http = self.retired = self.spent = False
        self.authorize = None
        self.ticket = None

    def _matches(self, view, fence, request):
        return (view is self.view and fence is self.fence and request is self.request
                and self.ever_http is False and not self.retired)

    def _eligible(self):
        o, h, t = self.owner, self.host, self.attempt
        now = o._clock()
        return (_on(h._loop) and not self.retired and self.ever_http is False
                and _native_plan(o._plan) and h._plan is o._plan and o._host is h
                and o._binding is t.binding and h._binding is t.binding and h._ready
                and o._active is t and h._active is t and o._cancel is None
                and not o._inside and not o._closing and not o._failed
                and o._nonblank and o._reason is None and now < min(o._deadline, o._total))

    def _attest(self, view, fence, request, ticket):
        return (self._matches(view, fence, request) and ticket is self.ticket
                and ticket.attempt is self.attempt)

    def issue(self, *, view, fence, request, enabled=False):
        if (enabled is not True or self.spent or not _on(self.host._loop)
                or not self._matches(view, fence, request)):
            return None
        self.spent = True  # before any reentrant policy or host callback
        if not callable(self.authorize) or not self._eligible():
            return None
        try:
            permitted = self.authorize()
        except (Exception, asyncio.CancelledError):
            return None
        # No await or external attestation between this check and cancellation.
        # In particular, never adopt a cancellation issued inside authorize().
        if (permitted is not True or not self._eligible()
                or not self._matches(view, fence, request)):
            return None
        self.owner.cancel(self.attempt)
        ticket = self.owner._cancel
        if (type(ticket) is not Cancel or ticket.attempt is not self.attempt
                or self.owner._failed or self.owner._requested_cancel is not True
                or not self._matches(view, fence, request)):
            return None
        self.ticket = ticket
        return CancelHandoff.bind(owner=self.owner, host=self.host, cancel=ticket,
                                  view=view, fence=fence, request=request,
                                  attest=self._attest, enabled=True)


@unittest.skipUnless(sys.platform == "linux", "Synthetic private R2 Linux path")
class CancelDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def begin(self, *, visible=True, stock=False, terminal=False):
        x = self.x = wire.LinuxHostTests()
        x.addCleanup = self.addCleanup
        await x.asyncSetUp()
        if stock:
            await x.prepare()
            x.ident = "chatcmpl-" + "b" * 32
        else:
            await x.prepare_r2()
        self.now = 0.0
        x.o._clock = lambda: self.now
        if not stock:
            x.h._native._clock = x.o._clock
        self.reader = asyncio.StreamReader()
        x.connect.return_value = self.reader, x.sink
        first = wire.event("Xin ", ident=x.ident)
        self.end = b'data: {"error":{"code":500,"message":"QA request cancelled","type":"server_error"}}\n\n'
        if terminal:
            self.reader.feed_data(wire.response(first + wire.event(reason="stop", ident=x.ident) + wire.DONE))
            self.reader.feed_eof()
        else:
            self.reader.feed_data(wire.response(first + self.end)[:-len(self.end)])
        x.turn = x.o.start(wire.MODEL, wire.MESSAGES)
        self.task = x.h._task
        self.addAsyncCleanup(self.close_fixture)
        if visible:
            async with asyncio.timeout(2):
                while (event := x.o.poll(x.turn)) is None:
                    await asyncio.sleep(.005)
            self.assertEqual(event.kind, "delta")
        if terminal:
            await asyncio.wait_for(asyncio.shield(self.task), 2)
            self.assertIsNone(x.o.poll(x.turn))
            self.assertEqual(x.o._reason, "stop")
        self.issue = _ScriptedIssuer(x.o, x.h, x.turn)
        self.issue.authorize = lambda: True  # explicit synthetic intent, not a user grant
        self.scope = dict(view=self.issue.view, fence=self.issue.fence, request=self.issue.request)
        self.cancel = self.enterContext(patch.object(x.o, "cancel", wraps=x.o.cancel))

    async def close_fixture(self):
        if not self.task.done():
            self.reader.feed_eof()
            await asyncio.wait_for(self.task, 2)

    def dispatch(self):
        return self.issue.issue(**self.scope, enabled=True)

    async def drain_one(self):
        x = self.x
        self.cancel.assert_called_once_with(x.turn)
        packet = x.peer.recv(160)
        self.assertTrue(packet.startswith(f"DF15/1 CANCEL 0 11 {x.ident} ".encode()))
        with self.assertRaises(BlockingIOError):
            x.peer.recv(160)
        suffix = packet.removeprefix(b"DF15/1 CANCEL ")
        x.peer.send(b"DF15/1 CANCEL_APPLIED " + suffix)
        x.peer.send(b"DF15/1 QUIESCENT " + suffix)
        x.o.tick()
        x.o.tick()
        self.assertFalse(x.o.drained(x.turn))
        self.reader.feed_data(self.end)
        self.reader.feed_eof()
        await asyncio.wait_for(self.task, 2)
        x.o.tick()
        self.assertTrue(x.o.drained(x.turn))
        self.assertEqual(x.connect.call_count, 1)

    def http_cleanup(self):
        # Use the actual HTTP cancellation path on an inert server/turn.
        http = server.LocalServer(self.x.o)
        http._active = server._Turn(b"", self.x.turn)
        http._cancel(http._active)
        return True

    async def test_exact_new_request_only_once_after_authorized_reentry(self):
        await self.begin()
        self.assertIsNone(self.issue.issue(**self.scope))
        self.assertIsNone(self.issue.issue(**self.scope, enabled=1))
        for name in self.scope:
            self.assertIsNone(self.issue.issue(**{**self.scope, name: object()}, enabled=True))
        self.assertIsNone(await asyncio.to_thread(self.dispatch))
        self.cancel.assert_not_called()
        nested = []

        def reenter():
            nested.append(self.dispatch())
            return True

        self.issue.authorize = reenter
        gate = self.dispatch()
        self.assertEqual(nested, [None])
        self.assertIsNotNone(gate)
        self.assertIs(self.issue.ticket, self.x.o._cancel)
        self.assertIsNone(self.dispatch())
        await self.drain_one()
        self.assertIs(gate.take(**self.scope), Observation.CLEANUP_OBSERVED)
        self.assertIsNone(gate.take(**self.scope))

    async def assert_foreign_cleanup(self):
        ticket = self.x.o._cancel
        await self.drain_one()
        # #48 can hold a valid *cleanup* even though this request never issued it.
        idle = self.x.h.take_cancel_idle(self.x.o, self.x.turn, enabled=True)
        self.assertIs(idle.cancellation, ticket)
        self.assertIsNone(self.issue.ticket)

    async def test_preexisting_http_cancel_cannot_be_adopted(self):
        await self.begin()
        self.http_cleanup()
        self.assertTrue(self.x.o._requested_cancel)
        self.assertIsNone(self.dispatch())
        await self.assert_foreign_cleanup()

    async def test_http_cancel_inside_authorization_cannot_be_adopted(self):
        await self.begin()
        self.issue.authorize = self.http_cleanup
        self.assertIsNone(self.dispatch())
        await self.assert_foreign_cleanup()

    async def test_loss_before_issuance(self):
        await self.begin()

        def lose():
            self.issue.retired = True
            return True

        self.issue.authorize = lose
        self.assertIsNone(self.dispatch())
        self.assertIsNone(self.dispatch())
        self.cancel.assert_not_called()

    async def test_registration_replaced_inside_authorization(self):
        await self.begin()

        def replace_view():
            self.issue.view = object()
            return True

        self.issue.authorize = replace_view
        self.assertIsNone(self.dispatch())
        self.cancel.assert_not_called()

    async def test_loss_in_host_after_send_allows_only_cleanup(self):
        await self.begin()
        observe = self.x.x.observe

        def lose(binding):
            if self.x.h._native._ticket is not None:
                self.issue.retired = True
            return observe(binding)

        with patch.object(self.x.x, "observe", side_effect=lose):
            self.assertIsNone(self.dispatch())
        self.assertTrue(self.issue.retired)
        await self.drain_one()
        self.assertIsNone(self.issue.ticket)

    async def test_unconfirmed_host_after_send_never_reissues(self):
        await self.begin()
        observe = self.x.x.observe

        def unavailable(binding):
            return observe(binding) if self.x.h._native._ticket is None else None

        with patch.object(self.x.x, "observe", side_effect=unavailable):
            self.assertIsNone(self.dispatch())
        self.assertTrue(self.x.peer.recv(160).startswith(b"DF15/1 CANCEL "))
        self.assertTrue(self.x.o._cleanup_failed)
        self.assertFalse(self.x.o.drained(self.x.turn))
        self.assertIsNone(self.issue.ticket)
        self.assertIsNone(self.dispatch())
        self.cancel.assert_called_once_with(self.x.turn)

    async def test_loss_while_draining_retires_observation(self):
        await self.begin()
        gate = self.dispatch()
        self.issue.retired = True
        await self.drain_one()
        self.assertIsNone(gate.take(**self.scope))

    async def test_deadline_crossed_in_authorization(self):
        await self.begin()

        def late():
            self.now = self.x.o._deadline
            return True

        self.issue.authorize = late
        self.assertIsNone(self.dispatch())
        self.cancel.assert_not_called()

    async def test_already_published_http_never_eligible(self):
        await self.begin()
        self.issue.ever_http = True
        self.assertIsNone(self.dispatch())
        self.cancel.assert_not_called()

    async def test_not_explicitly_granted_never_rearms(self):
        await self.begin()
        self.issue.authorize = lambda: 1
        self.assertIsNone(self.dispatch())
        self.issue.authorize = lambda: True
        self.assertIsNone(self.dispatch())
        self.cancel.assert_not_called()

    async def test_no_nonblank_delta_yet(self):
        await self.begin(visible=False)
        self.assertIsNone(self.dispatch())
        self.cancel.assert_not_called()

    async def test_no_cancel_after_terminal_reason(self):
        await self.begin(terminal=True)
        self.assertIsNone(self.dispatch())
        self.cancel.assert_not_called()

    async def test_stock_path_never_eligible(self):
        await self.begin(stock=True)
        self.assertIsNone(self.dispatch())
        self.cancel.assert_not_called()
