"""Anonymous local IPC fixtures only; no launcher, network bind, model, or app."""
import asyncio
import gc
import os
import socket
import sys
from threading import Event, get_ident
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11 import desktop_stock_loss as L


class StockLossTests(unittest.TestCase):
    def setUp(self):
        if sys.platform != "linux" or os.uname().machine != "x86_64":
            self.skipTest("Private Linux x86_64 endpoint only")
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.channel, self.fence = object(), object()

    def scope(self):
        return dict(channel=self.channel, fence=self.fence)

    def on(self, fn, *args, loop=None, **opts):
        async def run():
            return fn(*args, **opts)
        return (loop or self.loop).run_until_complete(run())

    def pair(self, *, make_read_only=True):
        writer, endpoint = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(writer.close)
        self.addCleanup(endpoint.close)
        writer.shutdown(socket.SHUT_RD)
        if make_read_only:
            endpoint.shutdown(socket.SHUT_WR)
        return writer, endpoint

    def adopt(self, endpoint, **opts):
        args = dict(endpoint=endpoint, origin_loop=self.loop, **self.scope(), enabled=True)
        args.update(opts)
        reader = self.on(L.StockLossReader.open, **args)
        if reader is not None:
            self.addCleanup(reader.retire, **self.scope())
        return reader

    def test_default_off_wrong_scope_and_raw_integer_do_not_consume(self):
        _, endpoint = self.pair()
        self.assertIsNone(self.adopt(endpoint, enabled=False))
        self.assertIsNone(self.adopt(endpoint, fence=self.channel))
        self.assertIsNone(self.adopt(endpoint.fileno()))
        self.assertGreaterEqual(endpoint.fileno(), 0)

    def test_wrong_origin_loop_does_not_consume(self):
        _, endpoint = self.pair()
        other = asyncio.new_event_loop()
        self.addCleanup(other.close)
        self.assertIsNone(self.adopt(endpoint, origin_loop=other))
        self.assertGreaterEqual(endpoint.fileno(), 0)
        self.assertIsNotNone(self.adopt(endpoint))
        self.assertEqual(endpoint.fileno(), -1)

    def test_eof_before_arm_notifies_inline_once_and_refuses(self):
        writer, endpoint = self.pair()
        reader = self.adopt(endpoint)
        writer.close()
        original = get_ident()
        seen = []
        self.assertFalse(self.on(reader.arm_loss, lambda: seen.append(get_ident()), **self.scope()))
        self.assertFalse(self.on(reader.arm_loss, lambda: seen.append("duplicate"), **self.scope()))
        self.assertEqual(seen, [original])
        self.assertFalse(self.on(reader.current, **self.scope()))

    def test_eof_wakes_independently_with_original_loop_paused(self):
        writer, endpoint = self.pair()
        reader = self.adopt(endpoint)
        wake = Event()
        seen = []
        original = get_ident()

        def on_loss():
            seen.append(get_ident())
            wake.set()

        self.assertTrue(self.on(reader.arm_loss, on_loss, **self.scope()))
        self.assertFalse(self.loop.is_running())
        writer.close()
        self.assertTrue(wake.wait(2))
        self.assertEqual(len(seen), 1)
        self.assertNotEqual(seen[0], original)
        self.assertFalse(self.on(reader.current, **self.scope()))

    def test_spurious_payload_is_only_loss_and_not_a_command(self):
        writer, endpoint = self.pair()
        reader = self.adopt(endpoint)
        seen = Event()
        self.assertTrue(self.on(reader.arm_loss, seen.set, **self.scope()))
        writer.sendall(b"Q")
        self.assertTrue(seen.wait(2))
        self.assertFalse(self.on(reader.current, **self.scope()))

    def test_foreign_tokens_cannot_arm_or_retire_real_channel(self):
        _, endpoint = self.pair()
        reader = self.adopt(endpoint)
        wake = Event()
        self.assertFalse(self.on(reader.arm_loss, wake.set, channel=object(), fence=self.fence))
        self.assertFalse(reader.retire(channel=self.channel, fence=object()))
        self.assertFalse(wake.is_set())
        self.assertTrue(self.on(reader.arm_loss, wake.set, **self.scope()))
        self.assertTrue(self.on(reader.current, **self.scope()))
        self.assertTrue(reader.retire(**self.scope()))
        self.assertTrue(wake.is_set())

    def test_retired_before_arm_replays_only_exact_loss(self):
        _, endpoint = self.pair()
        reader = self.adopt(endpoint)
        seen = []
        self.assertTrue(reader.retire(**self.scope()))
        self.assertFalse(self.on(reader.arm_loss, lambda: seen.append(True), **self.scope()))
        self.assertFalse(self.on(reader.arm_loss, lambda: seen.append(False), **self.scope()))
        self.assertEqual(seen, [True])

    def test_watcher_start_failure_is_sticky_loss(self):
        _, endpoint = self.pair()
        reader = self.adopt(endpoint)
        seen = []
        with patch.object(L.Thread, "start", side_effect=RuntimeError):
            self.assertFalse(self.on(reader.arm_loss, lambda: seen.append(True), **self.scope()))
        self.assertEqual(seen, [True])
        self.assertFalse(self.on(reader.current, **self.scope()))

    def test_no_new_open_on_consumed_endpoint(self):
        _, endpoint = self.pair()
        first = self.adopt(endpoint)
        self.assertIsNotNone(first)
        self.assertIsNone(self.adopt(endpoint))
        self.assertTrue(first.retire(**self.scope()))

    def test_unarmed_abandoned_reader_releases_the_owned_descriptor(self):
        _, endpoint = self.pair()
        reader = self.on(L.StockLossReader.open, endpoint=endpoint, origin_loop=self.loop,
                         enabled=True, **self.scope())
        self.assertIsNotNone(reader)
        owned = reader._fd  # narrow fixture witness; never exposed by production methods
        self.assertEqual(endpoint.fileno(), -1)
        del reader
        gc.collect()
        with self.assertRaises(OSError):
            os.fstat(owned)


if __name__ == "__main__":
    unittest.main()
