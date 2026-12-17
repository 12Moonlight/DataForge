"""Real Python dispatch and handoff, scripted authority and synthetic R2 peer only."""
import asyncio
from dataclasses import replace
import sys
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import server
from dataforge_workbench.local_serving_v11.desktop_cancel_handoff import Observation
from dataforge_workbench.local_serving_v11.desktop_cancel_issue import CancelIntent, issue_cancel
from dataforge_workbench.local_serving_v11.linux_host import LinuxHost
from dataforge_workbench.local_serving_v11.owner import Owner

import test_local_serving_v11_cancel_handoff as passive
import test_local_serving_v11_linux_host as wire


@unittest.skipUnless(sys.platform == "linux", "Private Linux R2 dispatch")
class IssueTests(unittest.IsolatedAsyncioTestCase):
    async def begin(self, *, stock=False, visible=True):
        x = wire.LinuxHostTests()
        x.addCleanup = self.addCleanup
        await x.asyncSetUp()
        if stock:
            await x.prepare()
            x.ident = "chatcmpl-" + "b" * 32
        else:
            await x.prepare_r2()
            self.peer = x.peer
        self.authority = x.x
        self.owner, self.host = x.o, x.h
        self.now = 0.0
        self.owner._clock = lambda: self.now
        if not stock:
            self.host._native._clock = self.owner._clock
        self.reader = asyncio.StreamReader()
        self.connect = x.connect
        self.connect.return_value = self.reader, x.sink
        self.end = b'data: {"error":{"code":500,"message":"QA request cancelled","type":"server_error"}}\n\n'
        first = wire.event("Xin ", ident=x.ident)
        self.reader.feed_data(wire.response(first + self.end)[:-len(self.end)])
        self.turn = self.owner.start(wire.MODEL, wire.MESSAGES)
        self.addAsyncCleanup(self.close_reader, self.host._task)
        if visible:
            async with asyncio.timeout(2):
                while (event := self.owner.poll(self.turn)) is None:
                    await asyncio.sleep(.005)
            self.assertEqual(event.kind, "delta")
        self.scope = dict(view=object(), fence=object(), request=object())
        self.intent = CancelIntent(self.owner, self.host, self.turn, **self.scope,
                                   exclusive=True, ever_published_http=False)
        self.cancel = self.enterContext(patch.object(self.owner, "cancel", wraps=self.owner.cancel))

    async def close_reader(self, task):
        if not task.done():
            self.reader.feed_eof()
            await asyncio.wait_for(task, 2)

    def issue(self, current=None):
        return issue_cancel(self.intent, current=current or (lambda: self.intent), enabled=True)

    async def drain(self):
        self.cancel.assert_called_once_with(self.turn)
        await passive.CancelHandoffTests.drain(self)
        with self.assertRaises(BlockingIOError):
            self.peer.recv(160)

    async def test_one_new_cancel_then_consume_existing_owner_proof(self):
        await self.begin()
        current = lambda: self.intent
        self.assertIsNone(issue_cancel(self.intent, current=current))
        self.assertIsNone(issue_cancel(self.intent, current=current, enabled=1))
        self.assertIsNone(await asyncio.to_thread(self.issue))
        self.cancel.assert_not_called()
        self.assertIsNone(self.owner._cancel)
        gate = self.issue()
        self.assertIsNotNone(gate)
        self.assertIs(self.owner._cancel, self.host._native._ticket)
        self.assertFalse(self.owner.drained(self.turn))
        self.assertIsNone(self.issue())
        await self.drain()
        self.assertIs(gate.take(**self.scope), Observation.CLEANUP_OBSERVED)
        self.assertIsNone(gate.take(**self.scope))

    async def test_reject_foreign_routing_and_unprepared_sources(self):
        await self.begin()
        for override in (dict(exclusive=1), dict(ever_published_http=True),
                         dict(ever_published_http=0), dict(host=LinuxHost()),
                         dict(attempt=replace(self.turn)), dict(owner=Owner()),
                         dict(view=self.intent.fence), dict(request="not local")):
            row = replace(self.intent, **override)
            self.assertIsNone(issue_cancel(row, current=lambda: row, enabled=True))
        self.cancel.assert_not_called()
        self.assertIsNotNone(self.issue())
        await self.drain()

    async def test_copy_returned_by_authority_not_accepted_or_rearmed(self):
        await self.begin()
        self.assertIsNone(self.issue(lambda: replace(self.intent)))
        self.assertIsNone(self.issue())
        self.cancel.assert_not_called()

    async def test_reentrant_issue_cannot_duplicate_or_replace_the_first(self):
        await self.begin()
        nested = []

        def current():
            nested.append(self.issue())
            return self.intent

        gate = self.issue(current)
        await self.drain()
        self.assertIs(gate.take(**self.scope), Observation.CLEANUP_OBSERVED)
        self.assertTrue(nested)
        self.assertTrue(all(result is None for result in nested))

    def foreign_cancel(self):
        api = server.LocalServer(self.owner)
        api._active = server._Turn(b"", self.turn)
        api._cancel(api._active)
        return self.intent

    async def test_real_http_cancel_already_in_progress(self):
        await self.begin()
        self.foreign_cancel()
        self.assertIsNone(self.issue())
        await self.drain()
        self.assertIsNotNone(self.host.take_cancel_idle(self.owner, self.turn, enabled=True))

    async def test_real_http_cancel_during_authorization(self):
        await self.begin()
        self.assertIsNone(self.issue(self.foreign_cancel))
        await self.drain()
        self.assertIsNotNone(self.host.take_cancel_idle(self.owner, self.turn, enabled=True))

    async def test_retire_during_authorization_blocks_even_a_stale_reply(self):
        await self.begin()

        def stale():
            self.intent.retire()
            return self.intent

        self.assertIsNone(self.issue(stale))
        self.cancel.assert_not_called()

    async def test_original_deadline_not_extended_by_authorization(self):
        await self.begin()

        def late():
            self.now = self.owner._deadline
            self.owner._deadline += 1
            return self.intent

        self.assertIsNone(self.issue(late))
        self.cancel.assert_not_called()

    async def issue_at_turn_cutoff(self, *, total=False, early=False):
        await self.begin()
        if total:
            self.owner._total = self.owner._deadline - 1
        cutoff = min(self.owner._deadline, self.owner._total)

        def at_dispatch(turn):
            # Both authorization checks passed, but the loop may resume
            # at the cutoff before Owner accepts the cancellation.
            self.now = cutoff - .001 if early else cutoff
            Owner.cancel(self.owner, turn)

        self.cancel.side_effect = at_dispatch
        gate = self.issue()
        await self.drain()
        if early:
            self.assertIsNotNone(gate)
            self.assertIs(gate.take(**self.scope), Observation.CLEANUP_OBSERVED)
        else:
            self.assertIsNone(gate)
            self.assertIsNone(self.host.take_cancel_idle(self.owner, self.turn, enabled=True))
            self.assertEqual(self.owner.poll(self.turn).kind, "timeout")
        self.assertIsNone(self.issue())
        self.cancel.assert_called_once_with(self.turn)

    async def test_idle_cutoff_before_owner_accepts_cancel_only_drains(self):
        await self.issue_at_turn_cutoff()

    async def test_total_cutoff_before_owner_accepts_cancel_only_drains(self):
        await self.issue_at_turn_cutoff(total=True)

    async def test_cancel_just_before_turn_cutoff_keeps_evidence(self):
        await self.issue_at_turn_cutoff(early=True)

    async def test_revoke_at_post_send_observation_only_drains(self):
        await self.begin()
        observe = self.authority.observe

        def lose(binding):
            if self.host._native._ticket is not None:
                self.intent.retire()
            return observe(binding)

        with patch.object(self.authority, "observe", side_effect=lose):
            self.assertIsNone(self.issue())
        self.assertIsNone(self.issue())
        await self.drain()

    async def test_retire_from_another_thread_closes_handoff(self):
        await self.begin()
        gate = self.issue()
        await asyncio.to_thread(self.intent.retire)
        await self.drain()
        self.assertTrue(gate._retired)
        self.assertIsNone(gate.take(**self.scope))
        self.assertIsNotNone(self.host.take_cancel_idle(self.owner, self.turn, enabled=True))

    async def test_authority_failure_after_send_does_not_retry(self):
        await self.begin()

        def lost():
            if self.owner._cancel is not None:
                raise RuntimeError
            return self.intent

        self.assertIsNone(self.issue(lost))
        self.assertIsNone(self.issue())
        await self.drain()

    async def test_current_registration_changed_while_draining(self):
        await self.begin()
        live = self.intent
        gate = self.issue(lambda: live)
        live = replace(self.intent)
        await self.drain()
        self.assertIsNone(gate.take(**self.scope))

    async def test_no_quiet_reissue_after_ambiguous_dispatch(self):
        await self.begin()
        send = self.host.cancel

        def ambiguous(ticket):
            send(ticket)
            raise RuntimeError

        with patch.object(self.host, "cancel", side_effect=ambiguous):
            self.assertIsNone(self.issue())
        self.assertTrue(self.peer.recv(160).startswith(b"DF15/1 CANCEL "))
        self.assertTrue(self.owner._cleanup_failed)
        self.assertIsNone(self.issue())
        self.cancel.assert_called_once_with(self.turn)

    async def test_before_first_text_never_issues(self):
        await self.begin(visible=False)
        self.assertIsNone(self.issue())
        self.cancel.assert_not_called()

    async def test_no_cancellation_on_stock(self):
        await self.begin(stock=True)
        self.assertIsNone(self.issue())
        self.cancel.assert_not_called()
