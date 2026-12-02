"""Fakes for Spot clients, shared by live_session and arm_studio server tests."""
from types import SimpleNamespace

from bosdyn.api import lease_pb2
from bosdyn.client.lease import Lease


class FakeRobot:
    client_name = 'arm_studio-host'

    def __init__(self):
        self.lease_wallet = SimpleNamespace(client_name=self.client_name)


class FakeLeaseClient:
    """Tracks the current body lease as a real Lease proto so Lease.compare works."""

    def __init__(self, owner='arm_studio-host'):
        self.calls = []
        self.owner = None
        self.proto = None
        self.return_calls = 0

    def _set(self, owner, seq):
        self.owner = owner
        self.proto = lease_pb2.Lease(resource='body', epoch='e', sequence=[seq],
                                     client_names=[owner] if owner else [])

    def take(self, resource='body', **kw):
        self.calls.append('take')
        self._set(FakeRobot.client_name, 1)
        return Lease(self.proto)

    def steal(self, owner, seq=2):
        """Another client (e.g. the tablet) takes the lease with a newer sequence."""
        self._set(owner, seq)

    def set_sequence(self, seq):
        """Simulate the keepalive/wallet producing a sub-lease of ours."""
        self.proto.ClearField('sequence')
        self.proto.sequence.extend(seq)

    def return_lease(self, lease, **kw):
        self.calls.append('return_lease')
        self.return_calls += 1
        self.owner = self.proto = None

    def list_leases(self, include_full_lease_info=False, **kw):
        self.calls.append('list_leases')
        res = lease_pb2.LeaseResource(resource='body')
        if self.proto is not None:
            res.lease.CopyFrom(self.proto)
            res.lease_owner.client_name = self.owner
        return [res]


def make_endpoint_status(name, age_s=0.5):
    secs = int(age_s)
    return SimpleNamespace(
        endpoint=SimpleNamespace(name=name),
        stop_level=4,
        time_since_valid_response=SimpleNamespace(seconds=secs, nanos=int((age_s - secs) * 1e9)))


class FakeEstopClient:
    def __init__(self, endpoints=()):
        self.endpoints = list(endpoints)

    def get_status(self, **kw):
        return SimpleNamespace(endpoints=self.endpoints)


class FakeKeepAlive:
    """Stand-in for LeaseKeepAlive / EstopKeepAlive."""
    instances = []

    def __init__(self, *a, **kw):
        self.args, self.kw = a, kw
        self.shut = False
        self.allowed = False
        self.cut = False
        self.hard_cut = False
        FakeKeepAlive.instances.append(self)

    def shutdown(self):
        self.shut = True

    def allow(self):
        self.allowed = True

    def settle_then_cut(self):
        self.cut = True

    def stop(self):
        self.hard_cut = True


class FakeEstopEndpoint:
    instances = []

    def __init__(self, client, name, estop_timeout=9.0, **kw):
        self.client, self.name, self.estop_timeout = client, name, estop_timeout
        self.forced = False
        FakeEstopEndpoint.instances.append(self)

    def force_simple_setup(self):
        self.forced = True
