"""Server-side event log shown in the UI's Log window (shared by every tab).

Each event: {'id': int, 't': unix seconds, 'level': 'info'|'ok'|'warn'|'error', 'text': str}.
Kept in memory, newest last, bounded.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque

LOG = logging.getLogger('arm_studio.events')
MAX_EVENTS = 300
LEVELS = ('info', 'ok', 'warn', 'error')


class EventLog:
    def __init__(self, maxlen: int = MAX_EVENTS):
        self._lock = threading.Lock()
        self._events: deque = deque(maxlen=maxlen)
        self.last_id = 0

    def add(self, level: str, text: str) -> None:
        if level not in LEVELS:
            level = 'info'
        with self._lock:
            self.last_id += 1
            self._events.append({'id': self.last_id, 't': time.time(), 'level': level,
                                 'text': text})
        LOG.log(logging.WARNING if level in ('warn', 'error') else logging.INFO, text)

    def since(self, after: int) -> list[dict]:
        with self._lock:
            return [e for e in self._events if e['id'] > after]
