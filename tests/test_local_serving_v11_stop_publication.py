"""A trusted R2 authority's observation may reenter HTTP-only Stop."""
import asyncio
import sys
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import server
import test_local_serving_v11_cancel_issue as dispatch


class _Listener:
    def __init__(self):
        self.sockets = (object(),)
        self.closes = 0

    def close(self):
        self.closes += 1
        self.sockets = ()

    async def wait_closed(self):
        pass


@unittest.skipUnless(sys.platform == "linux", "Linux R2 cleanup fixture")
class StopPublicationTests(unittest.IsolatedAsyncioTestCase):
    async def check_stop_reentry(self, factory):
        x = dispatch.IssueTests()
        x.addCleanup = self.addCleanup
        x.addAsyncCleanup = self.addAsyncCleanup
        await x.begin()
        loop = asyncio.get_running_loop()
        listener = _Listener()
        api = server.LocalServer(x.owner)
        api._loop = loop
        api._server = listener
        api._enabled = True
        api._active = server._Turn(b"fixture", x.turn)

        reentered = asyncio.Event()
        nested, retained = [], []
        original = x.authority.observe

        def observe(binding):
            if not nested:
                retained.append(api._stop_task)
                nested.append(asyncio.create_task(api.stop()))
                reentered.set()
            return original(binding)

        previous = loop.get_task_factory()
        loop.set_task_factory(factory)
        try:
            with patch.object(x.authority, "observe", side_effect=observe):
                first = asyncio.create_task(api.stop())
                await asyncio.wait_for(reentered.wait(), 2)
                await x.drain()
                self.assertEqual(await asyncio.wait_for(
                    asyncio.gather(first, *nested), 2), [True, True])
        finally:
            loop.set_task_factory(previous)
        self.assertEqual(listener.closes, 1)
        self.assertEqual(retained, [api._stop_task])
        self.assertFalse(x.authority.stops)

    async def test_default_tasks_publish_before_http_stop_reentry(self):
        await self.check_stop_reentry(None)

    @unittest.skipUnless(hasattr(asyncio, "eager_task_factory"), "Python 3.12 eager tasks")
    async def test_eager_tasks_publish_before_http_stop_reentry(self):
        await self.check_stop_reentry(asyncio.eager_task_factory)
