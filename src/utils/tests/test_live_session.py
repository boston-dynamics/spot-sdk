import pytest

from utils import live_session as ls
from utils.tests.fakes import (FakeEstopClient, FakeEstopEndpoint, FakeKeepAlive, FakeLeaseClient,
                               FakeRobot, make_endpoint_status)


@pytest.fixture(autouse=True)
def patched(monkeypatch):
    FakeKeepAlive.instances.clear()
    FakeEstopEndpoint.instances.clear()
    monkeypatch.setattr(ls, 'LeaseKeepAlive', FakeKeepAlive)
    monkeypatch.setattr(ls, 'EstopKeepAlive', FakeKeepAlive)
    monkeypatch.setattr(ls, 'EstopEndpoint', FakeEstopEndpoint)


def make(endpoints=()):
    lease, estop = FakeLeaseClient(), FakeEstopClient(endpoints)
    return ls.LiveSession(FakeRobot(), lease_client=lease, estop_client=estop), lease, estop


def test_starts_observe():
    s, lease, _ = make()
    assert s.mode == 'observe'
    assert 'take' not in lease.calls
    assert s.status()['mode'] == 'observe'


def test_take_and_release():
    s, lease, _ = make()
    tok = s.take_control()
    assert len(tok) == 32 and s.mode == 'control'
    s.require_control(tok)
    s.release(tok)
    assert lease.return_calls == 1
    assert s.mode == 'observe'
    assert FakeKeepAlive.instances[0].shut
    assert FakeKeepAlive.instances[0].kw['return_at_exit'] is False


def test_wrong_token_rejected():
    s, _, _ = make()
    with pytest.raises(ls.ControlError, match='not in control'):
        s.require_control(None)
    s.take_control()
    with pytest.raises(ls.ControlError, match='another tab'):
        s.require_control('x')
    with pytest.raises(ls.ControlError, match='another tab'):
        s.require_control(None)


def test_lease_stolen_drops_to_observe():
    s, lease, _ = make()
    tok = s.take_control()
    s.poll_lease()
    assert s.mode == 'control'
    lease.steal('bosdyn.android.spotapp')
    s.poll_lease()
    assert s.mode == 'observe'
    assert 'bosdyn.android.spotapp' in s.banner
    assert lease.return_calls == 0
    assert FakeKeepAlive.instances[0].shut
    with pytest.raises(ls.ControlError):
        s.require_control(tok)


def test_own_estop_refused_when_other_endpoint():
    s, lease, _ = make([make_endpoint_status('tablet')])
    with pytest.raises(ls.ControlError):
        s.take_control(own_estop=True)
    assert s.mode == 'observe' and 'take' not in lease.calls


def test_own_estop_registered_and_cut_on_shutdown():
    s, _, _ = make([make_endpoint_status('arm_studio')])
    tok = s.take_control(own_estop=True)
    assert s.own_estop and FakeEstopEndpoint.instances[0].forced
    ka = [k for k in FakeKeepAlive.instances if hasattr(k.args[0], 'forced')][0]
    assert ka.allowed
    s.release(tok)
    assert s.own_estop  # stays registered after release
    s.shutdown()
    assert ka.cut and ka.shut


def test_other_estop_endpoints_helper():
    st = FakeEstopClient([make_endpoint_status('arm_studio'), make_endpoint_status('old', 30.0),
                          make_endpoint_status('tablet', 1.0)]).get_status()
    assert ls.other_estop_endpoints(st, 'arm_studio', 9.0) == ['tablet']
    assert ls.other_estop_endpoints(FakeEstopClient().get_status(), 'arm_studio', 9.0) == []


def test_lease_owner_is_ours():
    assert ls.lease_owner_is_ours('arm_studio-host', 'arm_studio-host')
    assert ls.lease_owner_is_ours('arm_studio-host-abc', 'arm_studio-host')
    assert not ls.lease_owner_is_ours('bosdyn.android.spotapp', 'arm_studio-host')


def test_same_lease_stays_in_control():
    s, lease, _ = make()
    s.take_control()
    s.poll_lease()
    s.poll_lease()
    assert s.mode == 'control' and s.banner == ''


def test_stolen_by_same_client_name_prefix_still_detected():
    s, lease, _ = make()
    s.take_control()
    lease.steal('arm_studio-host-other')
    s.poll_lease()
    assert s.mode == 'observe' and 'arm_studio-host-other' in s.banner
    assert lease.return_calls == 0


def test_force_takeover_rotates_token():
    s, lease, _ = make()
    old = s.take_control()
    with pytest.raises(ls.ControlError, match='another tab'):
        s.take_control()
    new = s.take_control(force=True)
    assert new != old and s.mode == 'control'
    assert lease.calls.count('take') == 1
    with pytest.raises(ls.ControlError, match='another tab'):
        s.require_control(old)
    s.require_control(new)


def test_shutdown_returns_lease_once():
    s, lease, _ = make()
    s.take_control()
    s.shutdown()
    assert lease.return_calls == 1


def test_observe_mode_refreshes_lease_owner():
    s, lease, _ = make()
    lease.steal('bosdyn.android.spotapp')
    s.poll_lease()
    assert s.status()['lease_owner'] == 'bosdyn.android.spotapp'
    assert s.mode == 'observe'


@pytest.mark.parametrize('seq', [[1, 0], [1, 0, 3]])
def test_sublease_of_ours_stays_in_control(seq):
    s, lease, _ = make()
    s.take_control()
    lease.set_sequence(seq)
    s.poll_lease()
    assert s.mode == 'control' and s.banner == ''
