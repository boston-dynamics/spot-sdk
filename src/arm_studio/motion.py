"""Single-motion runner: one arm/body motion at a time with a shared STOP flag.

STOP bumps `stop_seq`. Request handlers read it before gating and pass it to
start/run_sync; if a STOP landed in between, the motion is refused (`Stopped`)
instead of the claim clearing the stop flag and running anyway.
"""
from __future__ import annotations

import logging
import threading

LOG = logging.getLogger(__name__)


def plain(x):
    """Motion results go out as JSON in /api/state: numpy scalars / arrays -> Python."""
    if isinstance(x, dict):
        return {k: plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [plain(v) for v in x]
    if hasattr(x, 'tolist'):           # numpy array or scalar
        return x.tolist()
    return x


class Busy(RuntimeError):
    pass


class Stopped(RuntimeError):
    pass


class MotionRunner:
    """One motion at a time, async (worker thread) or sync; shared STOP flag."""

    def __init__(self, log=None):
        self._log = log or (lambda level, text: None)   # (level, text), e.g. EventLog.add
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
        self._log('info', f'{name}: started')

    def _run(self, name, fn):
        exc = None
        try:
            result = plain(fn(self.stop_event))
            failed = result is False or (isinstance(result, dict) and result.get('ok') is False)
            state = 'stopped' if self.stop_event.is_set() else ('failed' if failed else 'done')
        except Exception as e:  # noqa: BLE001
            LOG.exception('motion %s failed', name)
            exc, result, state = e, {'ok': False, 'reason': f'{type(e).__name__}: {e}'}, 'failed'
        with self._lock:
            self.status = {'name': name, 'state': state, 'result': result}
        reason = result.get('reason') if isinstance(result, dict) else None
        if state == 'done':
            self._log('ok', f'{name}: done')
        elif state == 'stopped':
            self._log('warn', f'{name}: stopped')
        else:
            self._log('error', f'{name}: failed' + (f' — {reason}' if reason else ''))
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

    def set_detail(self, text: str) -> None:
        """Live progress of the running motion (e.g. the grasp stage), shown in the UI."""
        with self._lock:
            if self.status['state'] != 'running' or self.status.get('detail') == text:
                return
            self.status = {**self.status, 'detail': text}
            name = self.status['name']
        self._log('info', f"{name}: {text.replace('_', ' ')}")

    def wait(self, timeout=None) -> bool:
        return self._done.wait(timeout)
