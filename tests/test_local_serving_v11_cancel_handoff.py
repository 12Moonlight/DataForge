"""Source-only R2 handoff. No TCP, subprocess, worker, model, renderer or IPC."""
import asyncio
from dataclasses import replace
import socket
import sys
import unittest
from unittest.mock import AsyncMock, patch

from dataforge_workbench.local_serving_v11 import owner as linux_host
from dataforge_workbench.local_serving_v11.desktop_lifecycle import (
    CancelHandoff, Observation,
)
from dataforge_workbench.local_serving_v11.owner import Cancel, Idle, Owner, _NATIVE_R2
from test_local_serving_v11_linux_host import MESSAGES, MODEL, PINS, Runner, Sink, event, response


@unittest.skipUnless(sys.platform == "linux", "Private Linux QA only")
class CancelHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        x = Runner()
        build, commit, archive, count, manifest, executable = _NATIVE_R2
        x.p = replace(x.p, runtime_build=build, runtime_commit=commit, archive_sha256=archive,
                      manifest_members=count, manifest_sha256=manifest, executable_sha256=executable)
        x.obs = replace(x.obs, facts=replace(x.p))
        self.enterContext(patch.object(linux_host, "_probe", return_value=PINS))
        self.enterContext(patch.object(linux_host.os, "uname",
                                       return_value=type("Linux", (), {"machine": "x86_64"})))
        self.reader = asyncio.StreamReader()
        self.connect = self.enterContext(patch.object(
            asyncio, "open_connection", new_callable=AsyncMock))
        self.connect.return_value = (self.reader, Sink())
        channel, self.peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        for sock in (channel, self.peer):
            self.addCleanup(sock.close)
            sock.setblocking(False)
        self.host = await linux_host.LinuxHost.prepare(x.b, x.p, x.r, x, native_channel=channel)
        self.now = 0.0
        clock = lambda: self.now
        self.host._native._clock = clock
        self.owner = Owner(x.b, x.p, self.host, clock=clock)
        ident = "chatcmpl-" + "a" * 32
        self.peer.send(f"DF15/1 ACTIVE 0 11 {ident}".encode())
        self.end = b'data: {"error":{"code":500,"message":"QA request cancelled","type":"server_error"}}\n\n'
        self.reader.feed_data(response(event("Xin ", ident=ident) + self.end)[:-len(self.end)])
        self.turn = self.owner.start(MODEL, MESSAGES)
        async with asyncio.timeout(2):
            while (delta := self.owner.poll(self.turn)) is None:
                await asyncio.sleep(.005)
        self.assertEqual(delta.kind, "delta")
        # The fixture, never the projection, requests cancellation.
        self.owner.cancel(self.turn)
        self.ticket = self.owner._cancel
        self.scope = dict(view=object(), fence=object(), request=object())
        self.authorized = True

    def attest(self, view, fence, request, cancel):
        return (self.authorized and view is self.scope["view"] and fence is self.scope["fence"]
                and request is self.scope["request"] and cancel is self.ticket)

    def bind(self, **opts):
        args = dict(host=self.host, owner=self.owner, cancel=self.ticket,
                    enabled=True, attest=self.attest, **self.scope)
        args.update(opts)
        return CancelHandoff.bind(**args)

    async def drain(self):
        packet = self.peer.recv(160)
        self.assertTrue(packet.startswith(b"DF15/1 CANCEL "))
        suffix = packet.removeprefix(b"DF15/1 CANCEL ")
        self.peer.send(b"DF15/1 CANCEL_APPLIED " + suffix)
        self.peer.send(b"DF15/1 QUIESCENT " + suffix)
        self.owner.tick()
        self.owner.tick()
        self.assertFalse(self.owner.drained(self.turn))
        self.reader.feed_data(self.end)
        self.reader.feed_eof()
        await asyncio.wait_for(self.host._task, 2)
        self.owner.tick()
        self.assertTrue(self.owner.drained(self.turn))
        self.assertEqual(self.connect.call_count, 1)

    def trace_take(self, after=None):
        # Exercise the real accessor even for fault injection. Never create
        # proof or flag a request on behalf of the Owner.
        consume = linux_host.LinuxHost.take_cancel_idle
        seen = []

        def tracked(*args, **kwargs):
            ack = consume(*args, **kwargs)
            result = ack if after is None else after(ack)
            seen.append(ack)
            return result

        def check_consumed():
            # Assertions inside the accessor could be swallowed by fail-closed handling.
            self.assertEqual(len(seen), 1)
            self.assertIs(type(seen[0]), Idle)
            self.assertIs(seen[0].cancellation, self.ticket)
            self.assertIs(seen[0].quiescent, True)

        if after is not None:
            self.addCleanup(check_consumed)
        return self.enterContext(patch.object(
            linux_host.LinuxHost, "take_cancel_idle", side_effect=tracked))

    async def test_original_owner_accepted_idle_once_without_driving_owner(self):
        gate = self.bind()
        self.assertIsNotNone(gate)
        await self.drain()
        with patch.object(self.owner, "tick", side_effect=AssertionError), \
                patch.object(self.owner, "cancel", side_effect=AssertionError):
            self.assertIs(gate.take(**self.scope), Observation.CLEANUP_OBSERVED)
            self.assertIsNone(gate.take(**self.scope))
        self.assertIsNone(self.host.take_cancel_idle(self.owner, self.turn, enabled=True))

    async def test_wrong_scope_cannot_consume_or_retire_the_original(self):
        take = self.trace_take()
        self.assertIsNone(self.bind(enabled=False))
        self.assertIsNone(self.bind(enabled=1))
        self.assertIsNone(self.bind(cancel=Cancel(self.turn)))
        self.assertIsNone(self.bind(owner=Owner()))
        gate = self.bind()
        self.assertIsNone(self.bind())
        await self.drain()
        for name in self.scope:
            self.assertIsNone(gate.take(**{**self.scope, name: object()}))
        self.assertFalse(gate.retire(view=object(), fence=self.scope["fence"]))
        self.assertIsNone(await asyncio.to_thread(gate.take, **self.scope))
        take.assert_not_called()
        self.assertIs(gate.take(**self.scope), Observation.CLEANUP_OBSERVED)
        self.assertIsNone(gate.take(**self.scope))
        take.assert_called_once_with(self.host, self.owner, self.turn, enabled=True)

    async def test_unattested_caller_cleanup_cannot_gain_intent_later(self):
        take = self.trace_take()
        self.authorized = False
        self.assertIsNone(self.bind())
        self.authorized = True
        self.assertIsNone(self.bind())
        await self.drain()
        take.assert_not_called()

    async def test_early_take_is_spent_and_does_not_drive_owner(self):
        take = self.trace_take()
        gate = self.bind()
        with patch.object(self.owner, "tick", side_effect=AssertionError):
            self.assertIsNone(gate.take(**self.scope))
        await self.drain()
        self.assertIsNone(gate.take(**self.scope))
        take.assert_not_called()

    async def test_exact_expiration_before_consumption(self):
        take = self.trace_take()
        gate = self.bind()
        await self.drain()
        self.now = self.owner._cancel_by
        self.assertIsNone(gate.take(**self.scope))
        take.assert_not_called()

    async def test_final_check_rejects_deadline_crossed_inside_take(self):
        def late(ack):
            self.now = self.owner._cancel_by
            return ack

        take = self.trace_take(late)
        gate = self.bind()
        await self.drain()
        self.now = self.owner._cancel_by - .001
        self.assertIsNone(gate.take(**self.scope))
        self.assertIsNone(gate.take(**self.scope))
        take.assert_called_once()

    async def test_loss_during_take_is_terminal(self):
        reentry = []

        def loss(ack):
            reentry.append(gate.take(**self.scope))
            reentry.append(gate.retire(view=self.scope["view"], fence=self.scope["fence"]))
            return ack

        take = self.trace_take(loss)
        gate = self.bind()
        await self.drain()
        self.assertIsNone(gate.take(**self.scope))
        self.assertIsNone(gate.take(**self.scope))
        take.assert_called_once()
        self.assertEqual(reentry, [None, True])

    async def test_copy_of_exact_cancel_does_not_qualify(self):
        take = self.trace_take(lambda ack: replace(ack, cancellation=replace(self.ticket)))
        gate = self.bind()
        await self.drain()
        self.assertIsNone(gate.take(**self.scope))
        self.assertIsNone(gate.take(**self.scope))
        take.assert_called_once()

    async def test_drained_history_does_not_recreate_a_consumed_receipt(self):
        gate = self.bind()
        await self.drain()
        ack = self.host.take_cancel_idle(self.owner, self.turn, enabled=True)
        self.assertIs(ack.cancellation, self.ticket)
        self.assertTrue(self.owner.drained(self.turn))
        self.assertIsNone(gate.take(**self.scope))
        self.assertIsNone(gate.take(**self.scope))

    async def test_retired_from_another_thread_before_ack_is_not_revived(self):
        take = self.trace_take()
        gate = self.bind()
        self.assertTrue(await asyncio.to_thread(
            gate.retire, view=self.scope["view"], fence=self.scope["fence"]))
        await self.drain()
        self.assertIsNone(gate.take(**self.scope))
        take.assert_not_called()

    async def test_intent_revoked_after_native_take_cannot_be_regranted(self):
        def revoke(ack):
            self.authorized = False
            return ack

        take = self.trace_take(revoke)
        gate = self.bind()
        await self.drain()
        self.assertIsNone(gate.take(**self.scope))
        self.authorized = True
        self.assertIsNone(gate.take(**self.scope))
        take.assert_called_once()
