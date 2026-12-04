"""Durable per-session event sequencing, fan-out, and replay."""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from . import protocol
from .store import Store

EventCallback = Callable[[dict[str, Any]], None]


class EventHub:
    def __init__(self, store: Store) -> None:
        self.store = store
        self._lock = threading.RLock()
        self._next_seq: dict[str, int] = {}
        self._subscribers: dict[str, dict[int, EventCallback]] = defaultdict(dict)
        self._next_subscriber = 0

    def publish(
        self,
        session_id: str,
        turn_id: str,
        name: str,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Keep the allocation and insert in one critical section: no gaps in the
        # committed per-session sequence, even with two active worker threads.
        with self._lock:
            if session_id not in self._next_seq:
                self._next_seq[session_id] = self.store.last_seq(session_id) + 1
            seq = self._next_seq[session_id]
            event = protocol.event(seq, turn_id, name, data, session_id=session_id)
            self.store.append_event(session_id, event)
            self._next_seq[session_id] = seq + 1
            subscribers = list(self._subscribers.get(session_id, {}).values())
        # Transport callbacks enqueue without blocking. The per-session runtime
        # lock keeps normal agent events ordered; replay itself is atomic above.
        for callback in subscribers:
            try:
                callback(dict(event))
            except Exception:
                # A disconnected client must never interrupt an agent turn.
                continue
        return event

    emit = publish

    def subscribe_replay(
        self, session_id: str, after_seq: int, callback: EventCallback
    ) -> tuple[list[dict[str, Any]], Callable[[], None]]:
        """Atomically capture the backlog and register for subsequent events."""
        with self._lock:
            backlog = self.store.list_events(session_id, after_seq)
            unsubscribe = self.subscribe(session_id, callback)
        return backlog, unsubscribe

    def subscribe(self, session_id: str, callback: EventCallback) -> Callable[[], None]:
        with self._lock:
            token = self._next_subscriber
            self._next_subscriber += 1
            self._subscribers[session_id][token] = callback

        def unsubscribe() -> None:
            with self._lock:
                callbacks = self._subscribers.get(session_id)
                if callbacks is not None:
                    callbacks.pop(token, None)
                    if not callbacks:
                        self._subscribers.pop(session_id, None)

        return unsubscribe

    def replay(self, session_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        return self.store.list_events(session_id, after_seq)

    def last_seq(self, session_id: str) -> int:
        return self.store.last_seq(session_id)


EventBus = EventHub


class EventManager(EventHub):
    """Compatibility name for the process-wide session event manager."""


def replay(store: Store, session_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
    return EventHub(store).replay(session_id, after_seq)
