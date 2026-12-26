from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator


class EventBroadcaster:
    """Thread-safe in-process pub/sub for pushing Server-Sent Events (SSE) to connected UIs."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[asyncio.Queue[str | None]] = set()
        self._closed = False

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._closed = False

    def shutdown(self) -> None:
        """Immediately closes all open SSE connections so uvicorn --reload never hangs."""
        self._closed = True
        for q in list(self._subscribers):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass

    def publish(self, event: str = "update", data: dict[str, Any] | None = None) -> None:
        if self._closed:
            return
        payload = json.dumps({"event": event, **(data or {})})
        if self._loop is None or self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(self._fanout, payload)

    def _fanout(self, payload: str) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    async def subscribe(self) -> AsyncIterator[str]:
        q: asyncio.Queue[str | None] = asyncio.Queue(maxsize=64)
        self._subscribers.add(q)
        try:
            yield ": connected\n\n"
            while not self._closed:
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=15.0)
                    if payload is None:
                        break
                    yield f"data: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            self._subscribers.discard(q)


broadcaster = EventBroadcaster()
