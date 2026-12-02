"""Observe/Control session for a live Spot, used by the arm_studio server.

Observe: no lease, no e-stop endpoint (the tablet keeps both). Control: we hold
the body lease (with keepalive) and optionally our own software e-stop endpoint.
A control token gates motion endpoints so only the tab that took control can
move the robot. A background watcher drops to Observe if the lease is taken.
"""
from __future__ import annotations

import logging
import secrets
import threading

from bosdyn.client.estop import EstopClient, EstopEndpoint, EstopKeepAlive
from bosdyn.client.lease import LeaseClient, LeaseKeepAlive

LOG = logging.getLogger(__name__)

ESTOP_NAME = 'arm_studio'
ESTOP_TIMEOUT_S = 9.0


class ControlError(RuntimeError):
    pass


def _duration_s(d) -> float:
    return d.seconds + d.nanos / 1e9


def other_estop_endpoints(status, own_name: str, timeout_s: float) -> list[str]:
    """Names of registered e-stop endpoints, not ours, that are still checking in."""
    return [e.endpoint.name for e in status.endpoints
            if e.endpoint.name != own_name and _duration_s(e.time_since_valid_response) < timeout_s]


def lease_owner_is_ours(owner_name: str, own_client_name: str) -> bool:
    return bool(owner_name) and owner_name.startswith(own_client_name)


class LiveSession:
    def __init__(self, robot, *, lease_client=None, estop_client=None, client_name=ESTOP_NAME,
                 own_client_name: str | None = None):
        self.robot = robot
        self.lease_client = lease_client or robot.ensure_client(LeaseClient.default_service_name)
        self.estop_client = estop_client or robot.ensure_client(EstopClient.default_service_name)
        self.client_name = client_name
        self.own_client_name = own_client_name or robot.client_name
        self.lock = threading.RLock()
        self._mode = 'observe'
        self._token: str | None = None
        self._lease = None
        self._lease_keepalive = None
        self._estop_endpoint = None
        self._estop_keepalive = None
        self.own_estop = False
        self.banner = ''
        self.lease_owner = ''
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def mode(self) -> str:
        return self._mode

    def take_control(self, own_estop: bool = False) -> str:
        with self.lock:
            if self._mode == 'control':
                raise ControlError('controlled by another tab')
            if own_estop and not self.own_estop:
                status = self.estop_client.get_status()
                others = other_estop_endpoints(status, self.client_name, ESTOP_TIMEOUT_S)
                if others:
                    raise ControlError(
                        'another e-stop endpoint is active: ' + ', '.join(others))
                self._estop_endpoint = EstopEndpoint(
                    self.estop_client, name=self.client_name, estop_timeout=ESTOP_TIMEOUT_S)
                self._estop_endpoint.force_simple_setup()
                self._estop_keepalive = EstopKeepAlive(self._estop_endpoint)
                self._estop_keepalive.allow()
                self.own_estop = True
            self._lease = self.lease_client.take()
            self._lease_keepalive = LeaseKeepAlive(
                self.lease_client, must_acquire=False, return_at_exit=True)
            self._token = secrets.token_hex(16)
            self._mode = 'control'
            self.banner = ''
            return self._token

    def release(self, token: str) -> None:
        with self.lock:
            if self._mode != 'control' or token != self._token:
                raise ControlError('controlled by another tab' if self._mode == 'control'
                                   else 'not in control')
            self._release_lease(return_it=True)

    def _release_lease(self, return_it: bool) -> None:
        ka, lease = self._lease_keepalive, self._lease
        self._lease_keepalive = self._lease = None
        self._token = None
        self._mode = 'observe'
        if ka is not None:
            try:
                ka.shutdown()
            except Exception:  # noqa: BLE001
                LOG.exception('lease keepalive shutdown failed')
        if return_it and lease is not None:
            try:
                self.lease_client.return_lease(lease)
            except Exception:  # noqa: BLE001
                LOG.exception('return_lease failed')

    def require_control(self, token: str | None) -> None:
        with self.lock:
            if self._mode != 'control':
                raise ControlError('not in control')
            if token is None or token != self._token:
                raise ControlError('controlled by another tab')

    def poll_lease(self) -> None:
        with self.lock:
            try:
                resources = self.lease_client.list_leases()
            except Exception:  # noqa: BLE001
                LOG.warning('list_leases failed', exc_info=True)
                return
            owner = ''
            for r in resources:
                if r.resource == 'body':
                    owner = r.lease_owner.client_name
                    break
            self.lease_owner = owner
            if self._mode == 'control' and not lease_owner_is_ours(owner, self.own_client_name):
                # We no longer hold the lease: don't return it, just stop the keepalive.
                self._release_lease(return_it=False)
                self.banner = f'Control lost: lease taken by {owner or "unknown"}'

    def status(self) -> dict:
        with self.lock:
            return {'mode': self._mode, 'own_estop': self.own_estop,
                    'lease_owner': self.lease_owner, 'banner': self.banner}

    def start_watch(self, interval_s: float = 1.0) -> None:
        if self._thread is not None:
            return

        def loop():
            while not self._stop.wait(interval_s):
                self.poll_lease()

        self._thread = threading.Thread(target=loop, daemon=True, name='live-session-watch')
        self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        with self.lock:
            if self._mode == 'control':
                self._release_lease(return_it=True)
            if self._estop_keepalive is not None:
                try:
                    self._estop_keepalive.settle_then_cut()
                except Exception:  # noqa: BLE001
                    LOG.exception('settle_then_cut failed')
                try:
                    self._estop_keepalive.shutdown()
                except Exception:  # noqa: BLE001
                    LOG.exception('estop keepalive shutdown failed')
                self._estop_keepalive = None
                self.own_estop = False
