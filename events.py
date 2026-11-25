"""In-process pub/sub for the /api/events SSE stream.

Invalidation hints only ({type, request_id}); never patient data. Each
subscriber owns a bounded asyncio.Queue; on overflow the oldest event is
dropped (a hint lost is harmless — the client's poll is the fallback).
"""
import asyncio
import logging
from typing import Optional, Set, Tuple

logger = logging.getLogger(__name__)

QUEUE_MAXSIZE = 100
_CLOSE = object()   # sentinel: ends the subscriber's stream


class EventBus:
    def __init__(self, maxsize: int = QUEUE_MAXSIZE) -> None:
        self._maxsize = maxsize
        self._subs: Set[asyncio.Queue] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def subscribe(self) -> asyncio.Queue:
        """Must be called from the event loop thread."""
        self._loop = asyncio.get_running_loop()
        q = asyncio.Queue(maxsize=self._maxsize)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    @staticmethod
    def _put(q: asyncio.Queue, item) -> None:
        while True:
            try:
                q.put_nowait(item)
                return
            except asyncio.QueueFull:
                try:
                    q.get_nowait()   # drop oldest
                except asyncio.QueueEmpty:
                    pass

    def _deliver(self, item) -> None:
        for q in list(self._subs):
            self._put(q, item)

    def _dispatch(self, item) -> None:
        loop = self._loop
        if loop is None or not self._subs:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._deliver(item)
        else:
            try:
                loop.call_soon_threadsafe(self._deliver, item)
            except RuntimeError:   # loop closed
                pass

    def publish(self, event_type: str, request_id) -> None:
        """Safe from the loop thread or any other thread."""
        self._dispatch((event_type, str(request_id)))

    def close_all(self) -> None:
        """Push the close sentinel to every subscriber (shutdown)."""
        self._dispatch(_CLOSE)

    @staticmethod
    def is_close(item) -> bool:
        return item is _CLOSE


event_bus = EventBus()
