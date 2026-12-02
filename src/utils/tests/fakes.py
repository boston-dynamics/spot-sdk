"""Fakes for Spot clients, shared by live_session and arm_studio server tests."""
from types import SimpleNamespace


class FakeRobot:
    client_name = 'arm_studio-host'

    def __init__(self):
        self.lease_wallet = SimpleNamespace(client_name=self.client_name)


class FakeLeaseClient:
    def __init__(self, owner='arm_studio-host'):
        self.owner = owner
        self.calls = []

    def take(self, resource='body', **kw):
        self.calls.append('take')
        self.owner = FakeRobot.client_name
        return SimpleNamespace(resource=resource)

    def return_lease(self, lease, **kw):
        self.calls.append('return_lease')
        self.owner = None

    def list_leases(self, include_full_lease_info=False, **kw):
        self.calls.append('list_leases')
        owner = (SimpleNamespace(client_name=self.owner, user_name='u')
                 if self.owner else SimpleNamespace(client_name='', user_name=''))
        return [SimpleNamespace(resource='body', lease_owner=owner)]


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
        FakeKeepAlive.instances.append(self)

    def shutdown(self):
        self.shut = True

    def allow(self):
        self.allowed = True

    def settle_then_cut(self):
        self.cut = True


class FakeEstopEndpoint:
    instances = []

    def __init__(self, client, name, estop_timeout=9.0, **kw):
        self.client, self.name, self.estop_timeout = client, name, estop_timeout
        self.forced = False
        FakeEstopEndpoint.instances.append(self)

    def force_simple_setup(self):
        self.forced = True
