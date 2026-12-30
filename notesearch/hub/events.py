"""Live updates: what changed, sent to each person's open pages (Server-Sent Events).

An event says only which part changed ("items", "focus", "reviews", ...), never the data: the page asks for that the
usual way, so it reads only what its person may see. Events go to the person they belong to and no one else.

publish() can be called from any thread (request handlers, the review watcher, the Focus check). Each open stream
has a small queue; a stream that stops reading loses events rather than holding memory (the page then catches up the
next time anything changes, or when it reconnects).
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time

log = logging.getLogger(__name__)

PING_SECONDS = 20     # a comment line this often keeps proxies from closing a quiet stream
QUEUE_SIZE = 50


class Events:
    def __init__(self):
        self._subs: dict[int, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}
        self._lock = threading.Lock()
        self.arrived = threading.Event()  # messages came in (anyone's): the Focus check looks at once
        self._listeners: list = []  # fn(user, topic), told of every change too (Home Assistant over MQTT)

    def subscribe(self, user: int) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue]:
        sub = (asyncio.get_running_loop(), asyncio.Queue(QUEUE_SIZE))
        with self._lock:
            self._subs.setdefault(user, set()).add(sub)
        return sub

    def unsubscribe(self, user: int, sub) -> None:
        with self._lock:
            subs = self._subs.get(user)
            if subs:
                subs.discard(sub)
                if not subs:
                    del self._subs[user]

    def listeners(self, user: int) -> int:
        with self._lock:
            return len(self._subs.get(user, ()))

    def listen(self, fn) -> None:
        """fn(user, topic) is called for every change published (it must return quickly)."""
        self._listeners.append(fn)

    def publish(self, user: int, topic: str, origin: str = "") -> None:
        """Tell user's open pages that topic changed. origin: the page that made the change (it has already shown it)."""
        for fn in self._listeners:
            try:
                fn(user, topic)
            except Exception:
                log.exception("a change listener failed")
        event = {"topic": topic, "origin": origin[:64], "at": round(time.time(), 3)}
        with self._lock:
            subs = list(self._subs.get(user, ()))
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(_offer, queue, event)
            except RuntimeError:  # that stream's loop has closed
                self.unsubscribe(user, (loop, queue))

    async def stream(self, user: int, ping: float = PING_SECONDS):
        """The text/event-stream body for one open page."""
        sub = self.subscribe(user)
        try:
            yield "retry: 5000\nevent: hello\ndata: {}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(sub[1].get(), ping)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            self.unsubscribe(user, sub)


def _offer(queue: asyncio.Queue, event: dict) -> None:
    try:
        queue.put_nowait(event)
    except asyncio.QueueFull:
        pass


# What a successful change to the hub (POST, PUT, PATCH or DELETE) means for the pages: the first part of its path.
# Ingesting items is announced by its handler (only when something was added or changed).
TOPICS = {"notes": "notes", "reviews": "reviews", "review-rules": "reviews", "priorities": "focus", "ask": "ask",
          "day": "today", "links": "today", "me": "settings", "admin": "admin", "mqtt": "settings"}


def topic_of(method: str, path: str) -> str | None:
    if method in ("GET", "HEAD", "OPTIONS"):
        return None
    parts = path.strip("/").split("/")
    if parts[0] == "ingest":
        return {"status": "sources", "repos": "repos"}.get(parts[2] if len(parts) > 2 else "")
    if parts[0] == "priorities" and len(parts) > 1 and parts[1] in ("notify-test", "context"):
        return None
    return TOPICS.get(parts[0])
