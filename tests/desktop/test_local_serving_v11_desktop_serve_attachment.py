from __future__ import annotations

import asyncio
from dataclasses import replace
from itertools import count
import os
import socket
import sys
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import desktop_serve_attachment as attach
from dataforge_workbench.local_serving_v11.desktop_pilot_producer import _claim_owner_route
from dataforge_workbench.local_serving_v11.entrypoint import ReviewSession, open_review, review_plan
from dataforge_workbench.local_serving_v11.linux_host import Receipt
from dataforge_workbench.local_serving_v11.owner import Binding, Observation
from dataforge_workbench.local_serving_v11.server import LocalServer


_BIRTHS = count(1)


class _ControlledAuthority:
    """Measured-fact fixture only; no native issuer, worker, or credentials."""

    def __init__(self, binding, facts, receipt):
        self.binding, self.facts, self.receipt = binding, facts, receipt
        self.stop_calls = 0
        self.live = True

    def observe(self, binding):
        if binding is self.binding and self.live:
            return Observation(binding, self.facts, self.receipt.receipt_sha256,
                               self.receipt.loaded_at, True, binding.process, binding.process, True, True)
        return None

    def worker_key(self, _):
        raise AssertionError("this fixture has no model worker credential")

    def admit(self, *_):
        raise AssertionError("a listener attachment never submits a prompt")

    def idle(self, *_):
        return False

    def stop(self, _):
        self.stop_calls += 1
        return False

    def poll_stop(self, _):
        return None


class DefaultOff(unittest.TestCase):
    def test_no_session_or_enabled_flag_can_open_an_attachment(self):
        self.assertIsNone(attach._attach_review_gateway())
        self.assertIsNone(attach._attach_review_gateway(enabled=True))


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64",
                     "private source-review gateway uses Linux x64")
class GatewayAttachmentTests(unittest.IsolatedAsyncioTestCase):
    async def _session(self, receipt=None):
        binding = Binding(object(), object(), object(), object(), 1)
        digest = "1" * 64
        facts = review_plan(config_sha256=digest)
        if receipt is None:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            # Controlled worker birth distinct for each independently assigned fixture.
            birth = next(_BIRTHS)
            receipt = Receipt(pid=os.getpid(), start_ticks=birth, port=listener.getsockname()[1],
                              listener_inode=os.fstat(listener.fileno()).st_ino,
                              model_alias="fixture", loaded_at=1, max_tokens=1,
                              receipt_sha256="2" * 64, model_path="/fixture.gguf")
        # Only listener socket state is real. This is not a worker or packaged test.
        authority = _ControlledAuthority(binding, facts, receipt)
        with patch("dataforge_workbench.local_serving_v11.linux_host._probe", return_value=(object(),)):
            session = await open_review(binding=binding, receipt=receipt, authority=authority,
                                        config_sha256=digest, enable_http=True)
        self.addAsyncCleanup(session.stop_http)
        return session, binding, authority

    def _attach(self, session, binding):
        return attach._attach_review_gateway(session, owner=session.owner, binding=binding, enabled=True)

    async def test_exact_http_stop_closes_real_socket_and_leaves_owner_alive(self):
        session, binding, authority = await self._session()
        gateway = self._attach(session, binding)
        self.assertIsNotNone(gateway)
        port = session._server._server.sockets[0].getsockname()[1]
        with self.assertRaises(OSError):
            attach._port_available(port)
        receipt = await gateway.stop_http(gateway.epoch)
        self.assertIsNotNone(receipt)
        self.assertIs(receipt.epoch, gateway.epoch)
        self.assertEqual(receipt.port, port)
        self.assertIsNone(session.base_url)
        self.assertIsNotNone(session.owner.discover())
        self.assertEqual(authority.stop_calls, 0)
        self.assertIsNone(await gateway.stop_http(gateway.epoch))

    async def test_http_stop_receipt_does_not_turn_unobserved_worker_into_exit_proof(self):
        session, binding, authority = await self._session()
        gateway = self._attach(session, binding)
        self.assertIsNotNone(gateway)
        endpoint = session._server._server.sockets[0]
        port = endpoint.getsockname()[1]
        worker = authority.receipt
        original = session._server._stop_once

        async def lose_observation_before_close(deadline, published):
            await published
            self.assertTrue(session._server._server.is_serving())
            authority.live = False
            self.assertIsNone(session.owner.discover())
            return await original(deadline, published)

        with patch.object(session._server, "_stop_once", side_effect=lose_observation_before_close):
            closed = await gateway.stop_http(gateway.epoch)
        self.assertIs(type(closed), attach._ListenerRelease)
        self.assertIs(closed.epoch, gateway.epoch)
        self.assertEqual(closed.port, port)
        self.assertEqual(endpoint.fileno(), -1)
        attach._port_available(port)
        self.assertIs(session.owner._host._receipt, worker)
        self.assertIsNone(session.owner.discover())
        self.assertEqual(authority.stop_calls, 0)
        self.assertIsNone(session.owner._shutdown_task)
        with self.assertRaises(OSError):
            attach._port_available(worker.port)

    async def test_foreign_epoch_and_foreign_loop_cannot_spend_either_listener(self):
        first, one, _ = await self._session()
        second, two, _ = await self._session()
        a, b = self._attach(first, one), self._attach(second, two)
        self.assertIsNotNone(a)
        self.assertIsNotNone(b)
        self.assertIsNone(await a.stop_http(b.epoch))
        result = await asyncio.to_thread(lambda: asyncio.run(a.stop_http(a.epoch)))
        self.assertIsNone(result)
        self.assertIsNotNone(first.base_url)
        self.assertIsNotNone(second.base_url)
        self.assertIsNotNone(await a.stop_http(a.epoch))
        self.assertIsNotNone(second.base_url)
        self.assertIsNotNone(await b.stop_http(b.epoch))

    async def test_unmatched_owner_binding_and_lost_worker_do_not_claim_listener(self):
        first, one, authority = await self._session()
        second, two, _ = await self._session()
        self.assertIsNone(attach._attach_review_gateway(first, owner=second.owner, binding=one, enabled=True))
        self.assertIsNone(self._attach(first, two))
        authority.live = False
        self.assertIsNone(self._attach(first, one))
        self.assertIsNotNone(first.base_url)

    async def test_existing_owner_route_and_second_attach_are_exclusive(self):
        session, binding, _ = await self._session()
        self.assertTrue(_claim_owner_route(session.owner))
        self.assertIsNone(self._attach(session, binding))
        other, second, _ = await self._session()
        owner = self._attach(other, second)
        self.assertIsNotNone(owner)
        self.assertIsNone(self._attach(other, second))
        self.assertFalse(_claim_owner_route(other.owner))
        self.assertIsNotNone(await owner.stop_http(owner.epoch))

    async def test_same_owner_cannot_rebind_a_second_listener(self):
        session, binding, _ = await self._session()
        owner = self._attach(session, binding)
        self.assertIsNotNone(owner)
        other = LocalServer(session.owner)
        await other.start()
        self.addAsyncCleanup(other.stop)
        self.assertIsNone(self._attach(ReviewSession(session.owner, other), binding))
        self.assertIsNotNone(other.base_url)

    async def test_two_verified_owner_wrappers_cannot_attach_same_measured_worker(self):
        first, one, native = await self._session()
        second, two, _ = await self._session(native.receipt)
        self.assertIsNot(first.owner, second.owner)
        self.assertIsNot(one.process, two.process)
        self.assertNotEqual(first.base_url, second.base_url)
        attached = self._attach(first, one)
        self.assertIsNotNone(attached)
        self.assertIsNone(self._attach(second, two))
        self.assertIsNotNone(await attached.stop_http(attached.epoch))
        # This is an attachment/producer claim, not a global network guard:
        # the trusted runner continues owning the unadopted raw review listener.
        self.assertIsNotNone(second.base_url)
        self.assertIsNone(self._attach(second, two))

    async def test_missing_and_ambiguous_measured_worker_cannot_adopt(self):
        session, binding, _ = await self._session()
        host = session.owner._host
        receipt = host._receipt
        host._receipt = None
        self.assertIsNone(self._attach(session, binding))
        host._receipt = replace(receipt, start_ticks=True)
        self.assertIsNone(self._attach(session, binding))
        host._receipt = receipt
        self.assertIsNotNone(self._attach(session, binding))

    async def test_attachment_rechecks_exact_host_and_receipt_after_observation(self):
        session, binding, authority = await self._session()
        host = session.owner._host
        original = authority.observe

        def swapped(observed):
            result = original(observed)
            host._receipt = replace(host._receipt)
            return result

        with patch.object(authority, "observe", side_effect=swapped):
            self.assertIsNone(self._attach(session, binding))
        self.assertIsNotNone(session.base_url)

    async def test_stop_rechecks_original_host_and_receipt_after_await(self):
        session, binding, _ = await self._session()
        gateway = self._attach(session, binding)
        self.assertIsNotNone(gateway)
        original = session._server.stop

        async def close_then_replace():
            closed = await original()
            session.owner._host = object()
            return closed

        with patch.object(session._server, "stop", side_effect=close_then_replace):
            self.assertIsNone(await gateway.stop_http(gateway.epoch))
        self.assertIsNone(session.base_url)

    async def test_cancelled_stop_waiter_never_publishes_or_retries_release(self):
        session, binding, _ = await self._session()
        gateway = self._attach(session, binding)
        self.assertIsNotNone(gateway)
        gate = asyncio.Event()
        started = asyncio.Event()
        original = session._server._stop_once

        async def held(deadline, published):
            started.set()
            await gate.wait()
            return await original(deadline, published)

        with patch.object(session._server, "_stop_once", side_effect=held):
            waiter = asyncio.create_task(gateway.stop_http(gateway.epoch))
            try:
                await asyncio.wait_for(started.wait(), 2)
                waiter.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiter
                self.assertIsNone(await gateway.stop_http(gateway.epoch))
            finally:
                gate.set()
            self.assertTrue(await session.stop_http())
        self.assertIsNone(session.base_url)
        self.assertIsNotNone(session.owner.discover())

    async def test_port_taken_after_close_cannot_publish_release(self):
        session, binding, _ = await self._session()
        gateway = self._attach(session, binding)
        self.assertIsNotNone(gateway)
        available = attach._port_available
        observed = []

        def taken(port):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as competitor:
                competitor.bind(("127.0.0.1", port))
                competitor.listen()
                observed.append(port)
                available(port)

        with patch.object(attach, "_port_available", side_effect=taken):
            self.assertIsNone(await gateway.stop_http(gateway.epoch))
        self.assertEqual(len(observed), 1)
        self.assertIsNone(session.base_url)
        self.assertIsNone(await gateway.stop_http(gateway.epoch))
