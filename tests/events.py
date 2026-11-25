#!/usr/bin/env python3
"""Tests for events.EventBus (no server needed)."""

import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import asyncio
import threading
import unittest

from events import EventBus


def _run(coro_fn):
    def wrapper(self):
        # runtests.py calls us from inside a running loop; use a worker thread
        # so asyncio.run gets a fresh one.
        err = []
        def target():
            try:
                asyncio.run(coro_fn(self))
            except BaseException as e:
                err.append(e)
        t = threading.Thread(target=target)
        t.start(); t.join()
        if err:
            raise err[0]
    wrapper.__name__ = coro_fn.__name__
    return wrapper


class TestEventBus(unittest.TestCase):
    @_run
    async def test_publish_subscribe(self):
        bus = EventBus()
        q = bus.subscribe()
        bus.publish('pacs', 42)
        self.assertEqual(await asyncio.wait_for(q.get(), 1), ('pacs', '42'))

    @_run
    async def test_fanout_and_unsubscribe(self):
        bus = EventBus()
        a, b = bus.subscribe(), bus.subscribe()
        bus.unsubscribe(b)
        bus.publish('request_changed', 1)
        self.assertEqual(a.qsize(), 1)
        self.assertEqual(b.qsize(), 0)

    @_run
    async def test_overflow_drops_oldest(self):
        bus = EventBus(maxsize=3)
        q = bus.subscribe()
        for i in range(5):
            bus.publish('pacs', i)
        got = [q.get_nowait()[1] for _ in range(q.qsize())]
        self.assertEqual(got, ['2', '3', '4'])

    @_run
    async def test_publish_from_thread(self):
        bus = EventBus()
        q = bus.subscribe()
        t = threading.Thread(target=bus.publish, args=('pacs', 7))
        t.start(); t.join()
        self.assertEqual(await asyncio.wait_for(q.get(), 1), ('pacs', '7'))

    @_run
    async def test_close_all(self):
        bus = EventBus()
        q = bus.subscribe()
        bus.close_all()
        self.assertTrue(bus.is_close(await asyncio.wait_for(q.get(), 1)))

    def test_publish_without_subscribers(self):
        EventBus().publish('pacs', 1)   # no loop yet: must not raise


if __name__ == '__main__':
    unittest.main()
