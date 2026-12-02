"""Single-motion runner: one arm/body motion at a time with a shared STOP flag.

STOP bumps `stop_seq`. Request handlers read it before gating and pass it to
start/run_sync; if a STOP landed in between, the motion is refused (`Stopped`)
instead of the claim clearing the stop flag and running anyway.
"""
from __future__ import annotations

import logging
import threading

LOG = logging.getLogger(__name__)


class Busy(RuntimeError):
    pass


class Stopped(RuntimeError):
    pass


class MotionRunner:
    """One motion at a time, async (worker thread) or sync; shared STOP flag."""

    def __init__(self):
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._done.set()
        self.stop_event = threading.Event()
        self.stop_seq = 0
        self.status = {'name': None, 'state': 'idle', 'result': None}

    def busy(self) -> bool:
        with self._lock:
            return self.status['state'] == 'running'

    def request_stop(self) -> None:
        """STOP: flag the running motion and refuse any motion gated before now."""
        with self._lock:
            self.stop_seq += 1
            self.stop_event.set()

    def _claim(self, name, seq):
        with self._lock:
            if self.status['state'] == 'running':
                raise Busy(f"motion {self.status['name']!r} is running")
            if seq != self.stop_seq:
                raise Stopped(f'STOP pressed while {name!r} was being prepared; not started')
            self.stop_event.clear()
            self._done.clear()
            self.status = {'name': name, 'state': 'running', 'result': None}

    def _run(self, name, fn):
        exc = None
        try:
            result = fn(self.stop_event)
            failed = isinstance(result, dict) and result.get('ok') is False
            state = 'stopped' if self.stop_event.is_set() else ('failed' if failed else 'done')
        except Exception as e:  # noqa: BLE001
            LOG.exception('motion %s failed', name)
            exc, result, state = e, {'ok': False, 'reason': f'{type(e).__name__}: {e}'}, 'failed'
        with self._lock:
            self.status = {'name': name, 'state': state, 'result': result}
        self._done.set()
        return exc

    def start(self, name, fn, *, seq: int) -> None:
        self._claim(name, seq)
        threading.Thread(target=self._run, args=(name, fn), daemon=True,
                         name=f'motion-{name}').start()

    def run_sync(self, name, fn, *, seq: int) -> None:
        self._claim(name, seq)
        exc = self._run(name, fn)
        if exc is not None:
            raise exc

    def wait(self, timeout=None) -> bool:
        return self._done.wait(timeout)
