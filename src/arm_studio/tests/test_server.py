import json
import math
import threading

import numpy as np
import pytest
from bosdyn.client.math_helpers import Quat, SE3Pose
from fastapi.testclient import TestClient

from arm_studio import server
from arm_studio.fake import FakeRobotIO
from utils import live_session as ls
from utils.tests.fakes import (FakeEstopClient, FakeEstopEndpoint, FakeKeepAlive, FakeLeaseClient,
                               FakeRobot)

H = server.TOKEN_HEADER
IN_REACH = [0.7, 0.0, 0.8]          # body at odom origin, ground z = 0
TOP_DOWN = {'mode': 'top_down', 'angle_deg': 0}


@pytest.fixture(autouse=True)
def patched(monkeypatch):
    monkeypatch.setattr(ls, 'LeaseKeepAlive', FakeKeepAlive)
    monkeypatch.setattr(ls, 'EstopKeepAlive', FakeKeepAlive)
    monkeypatch.setattr(ls, 'EstopEndpoint', FakeEstopEndpoint)
    monkeypatch.setattr(server, 'GRIPPER_SETTLE_S', 0.0)


@pytest.fixture
def env(tmp_path):
    session = ls.LiveSession(FakeRobot(), lease_client=FakeLeaseClient(),
                             estop_client=FakeEstopClient())
    robot = FakeRobotIO()
    tasks_path = tmp_path / 'arm_tasks.json'
    app = server.create_app(session, robot, str(tasks_path))
    with TestClient(app) as client:
        yield client, app, robot, tasks_path
    robot.release_gate()


def take(client):
    r = client.post('/api/control/take', json={'own_estop': False})
    assert r.status_code == 200, r.text
    return {H: r.json()['token']}


def names(robot):
    return [c[0] for c in robot.calls]


def wait(app):
    assert app.state.motion.wait(5.0)


def test_motion_rejected_in_observe(env):
    client, _, robot, _ = env
    r = client.post('/api/arm/move', json={'target': IN_REACH, 'constraint': TOP_DOWN})
    assert r.status_code == 409
    assert 'not in control' in r.json()['detail']
    assert robot.calls == []


def test_motion_wrong_token(env):
    client, _, robot, _ = env
    take(client)
    r = client.post('/api/arm/move', json={'target': IN_REACH, 'constraint': TOP_DOWN},
                    headers={H: 'bad'})
    assert r.status_code == 409
    assert robot.calls == []


def test_motion_rejected_when_estopped(env):
    client, _, robot, _ = env
    hdr = take(client)
    robot.estopped = True
    r = client.post('/api/arm/move', json={'target': IN_REACH, 'constraint': TOP_DOWN},
                    headers=hdr)
    assert r.status_code == 409 and 'e-stop' in r.json()['detail']
    assert robot.calls == []


def test_move_out_of_reach_422(env):
    client, _, robot, _ = env
    hdr = take(client)
    r = client.post('/api/arm/move', json={'target': [1.5, 0.0, 0.8], 'constraint': TOP_DOWN},
                    headers=hdr)
    assert r.status_code == 422
    assert 'reach' in r.json()['detail']
    assert robot.calls == []


def test_move_ok_calls_move_to_target(env):
    client, app, robot, _ = env
    hdr = take(client)
    r = client.post('/api/arm/move', json={'target': IN_REACH, 'constraint': TOP_DOWN,
                                           'clearance_m': 0.12}, headers=hdr)
    assert r.status_code == 200, r.text
    wait(app)
    moves = [c for c in robot.calls if c[0] == 'move_to_target']
    assert len(moves) == 1
    kw = moves[0][1]
    assert kw['c'].mode == 'top_down'
    assert kw['clearance_m'] == pytest.approx(0.12)
    assert np.allclose(kw['p_odom'], IN_REACH)
    st = client.get('/api/state').json()
    assert st['motion']['name'] == 'move' and st['motion']['state'] == 'done'


def test_stop_in_observe_sets_flag_without_command(env):
    client, app, robot, _ = env
    r = client.post('/api/stop')
    assert r.status_code == 200
    assert 'tablet' in r.json()['note']
    assert app.state.motion.stop_event.is_set()
    assert 'stop' not in names(robot)


def test_stop_in_control_sends_stop(env):
    client, _, robot, _ = env
    take(client)
    assert client.post('/api/stop').status_code == 200
    assert 'stop' in names(robot)
    robot.stop_error = 'lease error'
    r = client.post('/api/stop')
    assert r.status_code == 502 and 'lease error' in r.json()['detail']


def test_release_when_stop_raises_still_releases(env):
    client, app, robot, _ = env
    hdr = take(client)
    lease = app.state.session.lease_client
    robot.gate = threading.Event()
    body = {'target': IN_REACH, 'constraint': TOP_DOWN}
    assert client.post('/api/arm/move', json=body, headers=hdr).status_code == 200
    assert robot.entered.wait(2.0)
    robot.stop_error = 'boom'
    r = client.post('/api/control/release', headers=hdr)
    assert r.status_code == 200
    assert client.get('/api/state').json()['mode'] == 'observe'
    assert lease.return_calls == 1
    assert app.state.motion.stop_event.is_set()


def test_sitting_blocks_arm_motions(env):
    client, app, robot, _ = env
    hdr = take(client)
    assert client.post('/api/body/sit', headers=hdr).status_code == 200
    wait(app)
    robot.calls.clear()
    assert client.get('/api/state').json()['sitting'] is True
    for path, body in [('/api/arm/stow', None), ('/api/arm/ready', None),
                       ('/api/arm/jog', {'dx': 0.01}), ('/api/gripper', {'open': True}),
                       ('/api/arm/contact', {}),
                       ('/api/arm/move', {'target': IN_REACH, 'constraint': TOP_DOWN})]:
        r = client.post(path, json=body, headers=hdr)
        assert r.status_code == 409 and 'sitting' in r.json()['detail'], path
    assert robot.calls == []
    # Standing again re-enables them.
    assert client.post('/api/body/stand', json={'height': 0.0}, headers=hdr).status_code == 200
    wait(app)
    assert client.post('/api/arm/stow', headers=hdr).status_code == 200


def test_arm_motions_use_live_body_height(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.body_z = 0.364            # tablet crouched the robot to -0.15
    assert client.post('/api/arm/jog', json={'dz': 0.01}, headers=hdr).status_code == 200
    assert client.post('/api/arm/contact', json={}, headers=hdr).status_code == 200
    wait(app)
    by = dict(robot.calls)
    assert by['jog']['body_height'] == pytest.approx(-0.15, abs=0.01)
    assert by['contact_along_axis']['body_height'] == pytest.approx(-0.15, abs=0.01)
    assert client.get('/api/state').json()['body_height'] == pytest.approx(-0.15, abs=0.01)


def test_second_motion_while_running_409(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.gate = threading.Event()
    body = {'target': IN_REACH, 'constraint': TOP_DOWN}
    assert client.post('/api/arm/move', json=body, headers=hdr).status_code == 200
    assert robot.entered.wait(2.0)
    r = client.post('/api/arm/move', json=body, headers=hdr)
    assert r.status_code == 409 and 'running' in r.json()['detail']
    assert client.post('/api/gripper', json={'open': True}, headers=hdr).status_code == 409
    # STOP still works while a motion runs and sets the stop flag.
    assert client.post('/api/stop').status_code == 200
    assert app.state.motion.stop_event.is_set()
    robot.release_gate()
    wait(app)
    assert names(robot).count('move_to_target') == 1


def test_contact_passes_stop_event(env):
    client, app, robot, _ = env
    hdr = take(client)
    r = client.post('/api/arm/contact', json={'max_travel_m': 0.1, 'contact_n': 6}, headers=hdr)
    assert r.status_code == 200, r.text
    wait(app)
    kw = [c for c in robot.calls if c[0] == 'contact_along_axis'][0][1]
    assert kw['stop_event'] is app.state.motion.stop_event
    assert kw['max_travel_m'] == pytest.approx(0.1) and kw['contact_n'] == pytest.approx(6)


def test_jog_unreachable_422(env):
    client, _, robot, _ = env
    hdr = take(client)
    robot.jog_error = 'target is 1.00 m horizontally from the body; max reach is 0.95 m'
    r = client.post('/api/arm/jog', json={'dx': 0.05}, headers=hdr)
    assert r.status_code == 422 and 'reach' in r.json()['detail']


def test_state_reports_hand_and_mode(env):
    client, _, _, _ = env
    st = client.get('/api/state').json()
    assert st['mode'] == 'observe'
    assert st['ground_z_odom'] == pytest.approx(0.0)
    assert st['hand']['orientation'] in ('top_down', 'sideways', 'other')
    assert 'height_m' in st['hand'] and 'forward_m' in st['hand']
    assert st['motion']['state'] == 'idle'


def test_scan_binary_with_headers(env):
    client, _, _, _ = env
    r = client.get('/api/scan?sources=lidar,hand')
    assert r.status_code == 200
    pts = np.frombuffer(r.content, dtype='<f4').reshape(-1, 3)
    assert len(pts) > 0
    counts = json.loads(r.headers['X-Counts'])
    assert set(counts) == {'lidar', 'hand'}
    assert json.loads(r.headers['X-Errors']) == {}
    assert client.get('/api/scan?sources=bogus').status_code == 422


def test_from_pixel(env):
    client, _, robot, _ = env
    r = client.post('/api/target/from_pixel', json={'u': 320, 'v': 240})
    assert r.status_code == 200 and len(r.json()['p_odom']) == 3
    robot.no_depth = True
    assert client.post('/api/target/from_pixel', json={'u': 1, 'v': 1}).status_code == 422


def test_state_you_control_tracks_token(env):
    client, _, _, _ = env
    assert client.get('/api/state').json()['you_control'] is False
    hdr = take(client)
    assert client.get('/api/state', headers=hdr).json()['you_control'] is True
    assert client.get('/api/state').json()['you_control'] is False
    r = client.post('/api/control/take', json={'force': True})
    new = {H: r.json()['token']}
    assert client.get('/api/state', headers=hdr).json()['you_control'] is False
    assert client.get('/api/state', headers=new).json()['you_control'] is True


def test_release_returns_to_observe(env):
    client, _, _, _ = env
    hdr = take(client)
    assert client.post('/api/control/release', headers={H: 'bad'}).status_code == 409
    assert client.post('/api/control/release', headers=hdr).status_code == 200
    assert client.get('/api/state').json()['mode'] == 'observe'


def test_capture_and_run_task(env):
    client, app, robot, tasks_path = env
    robot.set_hand_top_down([0.7, 0.1, 0.9])
    r = client.post('/api/tasks/capture', json={'name': 'table'})
    assert r.status_code == 200, r.text
    t = r.json()['task']
    assert t['constraint']['mode'] == 'top_down'
    # object_offset applied forward along the gripper axis (down) -> surface lower than hand.
    assert t['target']['height_m'] == pytest.approx(0.85, abs=1e-6)
    assert t['target']['forward_m'] == pytest.approx(0.7, abs=1e-6)
    assert [x['name'] for x in client.get('/api/tasks').json()['tasks']] == ['table']
    assert json.loads(tasks_path.read_text())['tasks'][0]['name'] == 'table'
    assert client.post('/api/tasks/capture', json={'name': 'table'}).status_code == 409

    assert client.post('/api/tasks/table/run').status_code == 409   # observe
    hdr = take(client)
    assert client.post('/api/tasks/nope/run', headers=hdr).status_code == 404
    assert client.post('/api/tasks/table/run', headers=hdr).status_code == 200
    wait(app)
    seq = names(robot)
    assert seq == ['move_to_target', 'contact_along_axis', 'set_gripper', 'retract', 'stow']
    contact = robot.calls[1][1]
    assert contact['max_travel_m'] == pytest.approx(0.10 + 0.05)
    assert robot.calls[2][1] == {'open_': True}
    assert robot.calls[3][1]['dz'] == pytest.approx(0.15)


def test_put_tasks_and_bad_file(env):
    client, _, _, tasks_path = env
    tf = {'tasks': [{'name': 'a', 'target': {'forward_m': 0.6, 'left_m': 0, 'height_m': 0.5},
                     'constraint': {'mode': 'sideways', 'angle_deg': 0}, 'action': 'pose'}]}
    assert client.put('/api/tasks', json=tf).status_code == 200
    assert json.loads(tasks_path.read_text())['tasks'][0]['action'] == 'pose'
    tasks_path.write_text('{not json')
    r = client.get('/api/tasks')
    assert r.status_code == 500 and 'detail' in r.json()


def test_estop_allow_needs_token_settle_cut_need_own_estop(env):
    client, _, _, _ = env
    r = client.post('/api/estop/allow')
    assert r.status_code == 409 and 'not in control' in r.json()['detail']
    for a in ('settle', 'cut'):
        r = client.post(f'/api/estop/{a}')
        assert r.status_code == 409 and r.json()['detail'] == 'app is not the e-stop'


def test_estop_endpoints_409_when_not_own_estop(env):
    client, _, _, _ = env
    hdr = take(client)
    for a in ('settle', 'cut', 'allow'):
        r = client.post(f'/api/estop/{a}', headers=hdr)
        assert r.status_code == 409 and r.json()['detail'] == 'app is not the e-stop'


def test_estop_endpoints_call_keepalive(env):
    client, app, _, _ = env
    FakeKeepAlive.instances.clear()
    r = client.post('/api/control/take', json={'own_estop': True})
    assert r.status_code == 200, r.text
    hdr = {H: r.json()['token']}
    ka = app.state.session._estop_keepalive
    assert client.get('/api/state').json()['estop_cut'] is False
    assert client.post('/api/estop/settle', headers=hdr).status_code == 200
    assert ka.cut and not ka.hard_cut
    assert client.get('/api/state').json()['estop_cut'] is True
    assert client.post('/api/estop/cut', headers=hdr).status_code == 200
    assert ka.hard_cut
    ka.allowed = False
    assert client.post('/api/estop/allow', headers=hdr).status_code == 200
    assert ka.allowed
    assert client.get('/api/state').json()['estop_cut'] is False


# --- final-review fixes -----------------------------------------------------------

def test_move_passes_stop_event_and_honours_stop(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.gate = threading.Event()
    body = {'target': IN_REACH, 'constraint': TOP_DOWN}
    assert client.post('/api/arm/move', json=body, headers=hdr).status_code == 200
    assert robot.entered.wait(2.0)
    hand_before = robot.hand
    assert client.post('/api/stop').status_code == 200
    robot.release_gate()
    wait(app)
    kw = [c for c in robot.calls if c[0] == 'move_to_target'][0][1]
    assert kw['stop_event'] is app.state.motion.stop_event
    assert robot.move_saw_stop is True
    assert robot.hand is hand_before
    st = client.get('/api/state').json()['motion']
    assert st['state'] == 'stopped' and st['result']['reason'] == 'stopped'


def test_stop_between_gate_and_claim_prevents_motion(env):
    client, app, robot, _ = env
    hdr = take(client)
    real_state = robot.state

    def state_then_stop():      # STOP lands while the handler is between gate and claim
        app.state.motion.request_stop()
        return real_state()
    robot.state = state_then_stop
    r = client.post('/api/arm/move', json={'target': IN_REACH, 'constraint': TOP_DOWN},
                    headers=hdr)
    assert r.status_code == 409 and 'STOP' in r.json()['detail']
    assert 'move_to_target' not in names(robot)
    assert app.state.motion.stop_event.is_set()
    robot.state = real_state
    r = client.post('/api/arm/jog', json={'dx': 0.01}, headers=hdr)
    assert r.status_code == 200      # a fresh request after the STOP is fine


def test_stop_endpoint_bumps_stop_seq(env):
    client, app, _, _ = env
    seq = app.state.motion.stop_seq
    client.post('/api/stop')
    assert app.state.motion.stop_seq == seq + 1


def own_estop_take(client):
    FakeKeepAlive.instances.clear()
    r = client.post('/api/control/take', json={'own_estop': True})
    assert r.status_code == 200, r.text
    return {H: r.json()['token']}


def test_own_estop_cut_and_settle_work_after_release(env):
    client, app, robot, _ = env
    hdr = own_estop_take(client)
    ka = app.state.session._estop_keepalive
    assert client.post('/api/control/release', headers=hdr).status_code == 200
    assert client.post('/api/estop/settle').status_code == 200
    assert ka.cut
    assert client.post('/api/estop/cut').status_code == 200
    assert ka.hard_cut
    # Allow stays token-gated.
    ka.allowed = False
    r = client.post('/api/estop/allow')
    assert r.status_code == 409 and not ka.allowed
    hdr = take(client)
    assert client.post('/api/estop/allow', headers=hdr).status_code == 200 and ka.allowed


def test_own_estop_cut_works_when_take_failed_after_registration(env):
    client, app, _, _ = env
    session = app.state.session

    def boom(*a, **kw):
        raise RuntimeError('lease take failed')
    session.lease_client.take = boom
    r = client.post('/api/control/take', json={'own_estop': True})
    assert r.status_code == 502 and 'lease take failed' in r.json()['detail']
    assert session.own_estop and session.mode == 'observe'
    assert client.post('/api/estop/cut').status_code == 200
    assert session._estop_keepalive.hard_cut


def test_estop_cut_stops_running_motion(env):
    client, app, robot, _ = env
    hdr = own_estop_take(client)
    robot.gate = threading.Event()
    body = {'target': IN_REACH, 'constraint': TOP_DOWN}
    assert client.post('/api/arm/move', json=body, headers=hdr).status_code == 200
    assert robot.entered.wait(2.0)
    assert client.post('/api/estop/cut').status_code == 200
    assert app.state.motion.stop_event.is_set()
    robot.release_gate()
    wait(app)


def test_contact_rejects_other_orientation(env):
    client, _, robot, _ = env
    hdr = take(client)
    robot.hand = SE3Pose(0.6, 0.0, 0.6, Quat.from_pitch(math.radians(45)))
    r = client.post('/api/arm/contact', json={}, headers=hdr)
    assert r.status_code == 422 and 'orientation' in r.json()['detail']
    assert 'contact_along_axis' not in names(robot)


def test_contact_rejects_unreachable_end(env):
    client, _, robot, _ = env
    hdr = take(client)
    robot.hand = SE3Pose(1.15, 0.0, 0.6, Quat())       # sideways, pointing +x; end 1.35 m out
    r = client.post('/api/arm/contact', json={'max_travel_m': 0.2}, headers=hdr)
    assert r.status_code == 422 and 'reach' in r.json()['detail']
    assert 'contact_along_axis' not in names(robot)
    # Top-down near the floor: the end is clamped above ground, so it is allowed.
    robot.set_hand_top_down([0.7, 0.0, 0.15])
    r = client.post('/api/arm/contact', json={'max_travel_m': 0.25}, headers=hdr)
    assert r.status_code == 200, r.text


def test_contact_max_travel_capped(env):
    client, _, _, _ = env
    hdr = take(client)
    r = client.post('/api/arm/contact', json={'max_travel_m': 0.3}, headers=hdr)
    assert r.status_code == 422


def test_move_uses_live_crouch_for_table_target(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.body_z = 0.364            # crouched (-0.15) by the tablet
    r = client.post('/api/arm/move', json={'target': IN_REACH, 'constraint': TOP_DOWN},
                    headers=hdr)
    assert r.status_code == 200, r.text
    wait(app)
    kw = [c for c in robot.calls if c[0] == 'move_to_target'][0][1]
    assert kw['body_height'] == pytest.approx(-0.15, abs=0.01)
    res = client.get('/api/state').json()['motion']['result']
    assert res['body_height'] == pytest.approx(-0.15, abs=0.01)


def test_run_task_passes_body_height_and_stop_event(env):
    client, app, robot, _ = env
    robot.set_hand_top_down([0.7, 0.1, 0.9])
    assert client.post('/api/tasks/capture', json={'name': 't'}).status_code == 200
    hdr = take(client)
    robot.body_z = 0.364
    assert client.post('/api/tasks/t/run', headers=hdr).status_code == 200
    wait(app)
    kw = [c for c in robot.calls if c[0] == 'move_to_target'][0][1]
    assert kw['body_height'] == pytest.approx(-0.15, abs=0.01)
    assert kw['stop_event'] is app.state.motion.stop_event
    contact = [c for c in robot.calls if c[0] == 'contact_along_axis'][0][1]
    assert contact['body_height'] == pytest.approx(-0.15, abs=0.01)


def test_stand_height_range(env):
    client, _, _, _ = env
    hdr = take(client)
    assert client.post('/api/body/stand', json={'height': -0.25}, headers=hdr).status_code == 422
    assert client.post('/api/body/stand', json={'height': -0.2}, headers=hdr).status_code == 200


def test_sit_stows_unstowed_arm_first(env):
    client, app, robot, _ = env
    hdr = take(client)
    assert client.post('/api/arm/ready', headers=hdr).status_code == 200
    wait(app)
    robot.calls.clear()
    assert client.post('/api/body/sit', headers=hdr).status_code == 200
    wait(app)
    assert names(robot) == ['stow', 'sit']
    assert robot.calls[0][1]['body_height'] == pytest.approx(0.0, abs=0.01)
    robot.calls.clear()
    # Already stowed (and sitting): no extra stow.
    assert client.post('/api/body/stand', json={'height': 0.0}, headers=hdr).status_code == 200
    wait(app)
    robot.calls.clear()
    assert client.post('/api/body/sit', headers=hdr).status_code == 200
    wait(app)
    assert names(robot) == ['sit']


def test_sit_not_sent_when_stow_fails(env):
    client, app, robot, _ = env
    hdr = take(client)
    assert client.post('/api/arm/ready', headers=hdr).status_code == 200
    wait(app)
    robot.stow_ok = False
    robot.calls.clear()
    assert client.post('/api/body/sit', headers=hdr).status_code == 200
    wait(app)
    assert names(robot) == ['stow']
    st = client.get('/api/state').json()['motion']
    assert st['state'] == 'failed' and 'stow' in st['result']['reason']


def test_shutdown_stops_busy_motion_before_session_shutdown(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.gate = threading.Event()
    body = {'target': IN_REACH, 'constraint': TOP_DOWN}
    assert client.post('/api/arm/move', json=body, headers=hdr).status_code == 200
    assert robot.entered.wait(2.0)
    robot.stop_error = 'boom'           # a failing stop must not block the shutdown
    server.shutdown(app, robot)
    assert app.state.motion.stop_event.is_set()
    assert 'stop' in names(robot)
    assert app.state.session.mode == 'observe'
    robot.release_gate()
    wait(app)


# --- walk -----------------------------------------------------------------------------

def test_walk_needs_control(env):
    client, _, robot, _ = env
    r = client.post('/api/body/walk', json={'x': 1.0, 'y': 0.0, 'yaw': 0.0})
    assert r.status_code == 409
    assert 'walk_to' not in names(robot)


def test_walk_needs_power_and_standing(env):
    client, _, robot, _ = env
    hdr = take(client)
    r = client.post('/api/body/walk', json={'x': 1.0, 'y': 0.0, 'yaw': 0.0}, headers=hdr)
    assert r.status_code == 409 and 'Power on' in r.json()['detail']
    robot.powered_on = True
    robot.sit()
    r = client.post('/api/body/walk', json={'x': 1.0, 'y': 0.0, 'yaw': 0.0}, headers=hdr)
    assert r.status_code == 409 and 'sitting' in r.json()['detail']
    assert 'walk_to' not in names(robot)


def test_walk_refuses_far_goal(env):
    client, _, robot, _ = env
    hdr = take(client)
    robot.powered_on = True
    r = client.post('/api/body/walk', json={'x': 3.5, 'y': 0.0, 'yaw': 0.0}, headers=hdr)
    assert r.status_code == 422 and 'max walk' in r.json()['detail']
    assert 'walk_to' not in names(robot)


def test_walk_moves_body_and_hand(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.powered_on = True
    hand0 = robot.hand
    r = client.post('/api/body/walk', json={'x': 1.0, 'y': 0.5, 'yaw': math.pi / 2},
                    headers=hdr)
    assert r.status_code == 200, r.text
    wait(app)
    st = client.get('/api/state').json()
    assert st['motion']['name'] == 'walk'
    b = st['odom_T_body']
    assert (b['x'], b['y'], b['yaw']) == pytest.approx((1.0, 0.5, math.pi / 2))
    # Hand stays at the same place relative to the body: was 0.55 ahead -> now +y.
    h = st['hand']['odom']
    assert (h['x'], h['y'], h['z']) == pytest.approx((1.0, 0.5 + hand0.x, hand0.z))


def test_stop_during_walk(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.powered_on = True
    robot.gate = threading.Event()
    r = client.post('/api/body/walk', json={'x': 1.0, 'y': 0.0, 'yaw': 0.0}, headers=hdr)
    assert r.status_code == 200
    assert robot.entered.wait(2.0)
    assert client.post('/api/stop', headers=hdr).status_code == 200
    robot.release_gate()
    wait(app)
    assert 'stop' in names(robot)
    assert client.get('/api/state').json()['odom_T_body']['x'] == pytest.approx(0.0)


# --- pick -----------------------------------------------------------------------------

BOX = {'center': [0.9, 0.0, 0.79], 'size': [0.08, 0.08, 0.1], 'mode': 'top_down'}


def test_camera_images(env):
    client, _, _, _ = env
    for name in ('hand', 'frontleft', 'frontright'):
        r = client.get(f'/api/camera/{name}')
        assert r.status_code == 200 and r.headers['content-type'] == 'image/jpeg'
    assert client.get('/api/camera/back').status_code == 404


def test_pick_needs_control_power_standing(env):
    client, _, robot, _ = env
    body = {'camera': 'hand', 'u': 10, 'v': 20}
    assert client.post('/api/pick/pixel', json=body).status_code == 409
    hdr = take(client)
    r = client.post('/api/pick/pixel', json=body, headers=hdr)
    assert r.status_code == 409 and 'Power on' in r.json()['detail']
    robot.powered_on = True
    robot.sit()
    r = client.post('/api/pick/box', json=BOX, headers=hdr)
    assert r.status_code == 409 and 'sitting' in r.json()['detail']
    assert not {'pick_in_image', 'pick_ray'} & set(names(robot))


def test_pick_pixel_passes_camera_and_mode(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.powered_on = True
    r = client.post('/api/pick/pixel', json={'camera': 'frontleft', 'u': 100, 'v': 200,
                                             'mode': 'top_down'}, headers=hdr)
    assert r.status_code == 200, r.text
    wait(app)
    call = dict(robot.calls)['pick_in_image']
    assert (call['camera'], call['u'], call['v'], call['mode']) == ('frontleft', 100, 200, 'top_down')
    st = client.get('/api/state').json()
    assert st['holding'] and st['motion']['state'] == 'done'


def test_pick_box_sends_ray_through_box(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.powered_on = True
    assert client.post('/api/pick/box', json=BOX, headers=hdr).status_code == 200
    wait(app)
    call = dict(robot.calls)['pick_ray']
    assert call['start'][:2] == pytest.approx([0.9, 0.0])
    assert call['start'][2] > 0.84 and call['end'][2] == pytest.approx(0.74)
    # Sideways: horizontal ray from the arm-base side, through the box centre.
    side = dict(BOX, mode='sideways')
    robot.calls.clear()
    assert client.post('/api/pick/box', json=side, headers=hdr).status_code == 200
    wait(app)
    call = dict(robot.calls)['pick_ray']
    assert call['start'][2] == call['end'][2] == pytest.approx(0.79)
    assert call['start'][0] < 0.9 < call['end'][0]


def test_pick_box_any_gripper_aims_down_and_reports_stage(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.powered_on = True
    assert client.post('/api/pick/box', json=dict(BOX, mode=None), headers=hdr).status_code == 200
    wait(app)
    call = dict(robot.calls)['pick_ray']
    assert call['mode'] is None
    assert call['start'][:2] == pytest.approx(call['end'][:2])     # vertical ray
    robot.gate = threading.Event()
    robot.entered.clear()
    client.post('/api/pick/pixel', json={'camera': 'hand', 'u': 1, 'v': 2}, headers=hdr)
    assert robot.entered.wait(2.0)
    assert client.get('/api/state').json()['motion']['detail'] == 'searching_for_grasp'
    robot.release_gate()
    wait(app)


def test_pick_box_validation(env):
    client, _, robot, _ = env
    hdr = take(client)
    robot.powered_on = True
    bad = [dict(BOX, size=[0.0, 0.1, 0.1]), dict(BOX, center=[0.9, 0.0, -0.3]),
           dict(BOX, center=[5.0, 0.0, 0.79])]
    for b in bad:
        assert client.post('/api/pick/box', json=b, headers=hdr).status_code == 422, b
    assert 'pick_ray' not in names(robot)


def test_failed_pick_reports_reason(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.powered_on = True
    robot.pick_result = {'ok': False, 'reason': 'grasp failed: grasp_planning_no_solution',
                         'state': 'grasp_planning_no_solution'}
    client.post('/api/pick/box', json=BOX, headers=hdr)
    wait(app)
    m = client.get('/api/state').json()['motion']
    assert m['state'] == 'failed' and 'no_solution' in m['result']['reason']
    assert not client.get('/api/state').json()['holding']


def test_stop_during_pick(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.powered_on = True
    robot.gate = threading.Event()
    assert client.post('/api/pick/box', json=BOX, headers=hdr).status_code == 200
    assert robot.entered.wait(2.0)
    client.post('/api/stop', headers=hdr)
    robot.release_gate()
    wait(app)
    assert client.get('/api/state').json()['motion']['state'] == 'stopped'
    assert 'stop' in names(robot)


def test_unrotate_pixel():
    from arm_studio.robot_io import unrotate_pixel
    assert unrotate_pixel(10, 20, 480, False) == (10, 20)
    # 640x480 raw rotated clockwise -> 480 wide, 640 tall. Displayed top-left (0, 0)
    # is raw bottom-left (0, 479); displayed top-right (479, 0) is raw top-left.
    assert unrotate_pixel(0, 0, 480, True) == (0, 479)
    assert unrotate_pixel(479, 0, 480, True) == (0, 0)
    assert unrotate_pixel(0, 639, 480, True) == (639, 479)



def test_shots_kept_per_camera(monkeypatch):
    """Front cameras streaming must not expire a frozen hand-camera detection frame."""
    from arm_studio import robot_io

    class Img:
        def get_image(self, reqs):
            from bosdyn.api import image_pb2
            r = image_pb2.ImageResponse()
            r.shot.image.format = image_pb2.Image.FORMAT_JPEG
            return [r]

    class Robot:
        def ensure_client(self, name):
            return Img() if name == 'image' else object()

    monkeypatch.setattr(robot_io.RobotIO, '_jpeg', lambda self, name, r, rotate: b'')
    io = robot_io.RobotIO(Robot())
    hand_id, _ = io.snapshot('hand')
    for _ in range(robot_io.MAX_SHOTS * 3):
        io.snapshot('frontleft')
        io.snapshot('frontright')
    assert io._by_id[hand_id][0] == 'hand'
    assert sum(1 for cam, _ in io._by_id.values() if cam == 'frontleft') == robot_io.MAX_SHOTS

def test_look_down(env):
    client, app, robot, _ = env
    hdr = take(client)
    assert client.post('/api/arm/look_down').status_code == 409          # no control
    r = client.post('/api/arm/look_down', headers=hdr)
    assert r.status_code == 200, r.text
    wait(app)
    st = client.get('/api/state').json()
    assert st['motion']['name'] == 'look_down' and st['motion']['state'] == 'done'
    assert st['hand']['height_m'] == pytest.approx(0.515 + 0.25)
    assert 'look_down' in names(robot)


# --- event log, stow refusals ------------------------------------------------------------

def log_texts(client, after=0):
    return [e['text'] for e in client.get(f'/api/log?after={after}').json()['events']]


def test_log_records_motion_and_refusals(env):
    client, app, robot, _ = env
    assert client.post('/api/arm/stow').status_code == 409                # no control
    hdr = take(client)
    client.post('/api/arm/look_down', headers=hdr)
    wait(app)
    texts = log_texts(client)
    assert any(t.startswith('arm/stow:') and 'not in control' in t for t in texts)
    assert 'control taken' in texts
    assert 'look_down: started' in texts and 'look_down: done' in texts
    last = client.get('/api/state').json()['log_last']
    client.post('/api/stop', headers=hdr)
    assert log_texts(client, after=last) == ['STOP pressed']


def test_stow_refused_while_holding_not_stowable(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.holding, robot.carry_state = True, 'not_carriable'
    r = client.post('/api/arm/stow', headers=hdr)
    assert r.status_code == 409 and 'Open the gripper' in r.json()['detail']
    robot.stowed = False
    r = client.post('/api/body/sit', headers=hdr)
    assert r.status_code == 409 and 'Open the gripper' in r.json()['detail']
    assert 'stow' not in names(robot) and 'sit' not in names(robot)
    # Open clears "holding"; then stow works.
    assert client.post('/api/gripper', json={'open': True}, headers=hdr).status_code == 200
    assert client.post('/api/arm/stow', headers=hdr).status_code == 200
    wait(app)
    assert client.get('/api/state').json()['motion']['state'] == 'done'


def test_stow_not_arriving_is_failed(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.stow_ok = False
    client.post('/api/arm/stow', headers=hdr)
    wait(app)
    m = client.get('/api/state').json()['motion']
    assert m['state'] == 'failed' and 'did not reach the stowed pose' in m['result']['reason']
    assert any('stow: failed' in t for t in log_texts(client))


def test_pick_logs_stages_and_leaves_object_carriable(env):
    client, app, robot, _ = env
    hdr = take(client)
    robot.powered_on = True
    client.post('/api/pick/box', json=BOX, headers=hdr)
    wait(app)
    texts = log_texts(client)
    assert 'pick: searching for grasp' in texts and 'pick: done' in texts
    assert client.get('/api/state').json()['holding']
    assert robot.carry_state == 'carriable'


# --- detection ------------------------------------------------------------------------

@pytest.fixture
def denv(env):
    from arm_studio.detect import FakeDetector
    client, app, robot, path = env
    app.state.detector = FakeDetector()
    return client, app, robot, path


def test_detect_returns_boxes_and_frozen_frame(denv):
    client, _, _, _ = denv
    r = client.post('/api/detect', json={'camera': 'frontleft'})
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d['width'], d['height']) == (480, 640)            # front camera shown upright
    # Every detection is returned, with its confidence (the UI filters by its slider).
    assert [(x['name'], x['conf']) for x in d['detections']] == [
        ('bottle', 0.9), ('cup', 0.5), ('box', 0.3), ('marker', 0.07)]
    img = client.get(d['image'])
    assert img.status_code == 200 and img.headers['content-type'] == 'image/jpeg'
    assert any(t.startswith('detect frontleft: bottle 0.90') for t in log_texts(client))
    assert client.get('/api/shot/99999.jpg').status_code == 404


def test_pick_pixel_with_shot_id(denv):
    client, app, robot, _ = denv
    hdr = take(client)
    robot.powered_on = True
    d = client.post('/api/detect', json={'camera': 'hand'}).json()
    r = client.post('/api/pick/pixel', json={'camera': 'hand', 'u': 5, 'v': 6,
                                             'shot_id': d['shot_id']}, headers=hdr)
    assert r.status_code == 200
    wait(app)
    assert dict(robot.calls)['pick_in_image']['shot_id'] == d['shot_id']


def test_auto_pick_picks_most_confident_of_class(denv):
    client, app, robot, _ = denv
    hdr = take(client)
    robot.powered_on = True
    r = client.post('/api/pick/auto', json={'camera': 'hand', 'name': 'cup'}, headers=hdr)
    assert r.status_code == 200, r.text
    wait(app)
    call = dict(robot.calls)['pick_in_image']
    # cup box in a 640x480 image: x 64..128, y 288..384 -> centre (96, 336).
    assert (call['u'], call['v']) == pytest.approx((96, 336))
    assert call['shot_id'] == app.state.motion.status['result']['detection']['shot_id']
    assert names(robot)[0] == 'look_down'            # no manual steps needed
    assert client.get('/api/state').json()['holding']
    r = client.post('/api/pick/auto', json={'camera': 'hand', 'name': 'zebra'}, headers=hdr)
    wait(app)
    assert 'no zebra seen' in app.state.motion.status['result']['reason']
    # The faint marker (0.07) is below the default 0.10 minimum.
    r = client.post('/api/pick/auto', json={'camera': 'hand', 'name': 'marker'}, headers=hdr)
    wait(app)
    assert 'above 0.10' in app.state.motion.status['result']['reason']


def test_auto_pick_needs_control(denv):
    client, _, robot, _ = denv
    r = client.post('/api/pick/auto', json={'camera': 'hand'})
    assert r.status_code == 409
    assert 'pick_in_image' not in names(robot)


def test_detect_without_ml_packages_is_503(env, monkeypatch):
    client, app, _, _ = env
    from arm_studio import detect as det

    class NoML(det.Detector):
        def _load(self):
            raise det.DetectorUnavailable('object detection needs torch + ultralytics')

    app.state.detector = NoML()
    r = client.post('/api/detect', json={'camera': 'hand'})
    assert r.status_code == 503 and 'ultralytics' in r.json()['detail']


def test_live_detect_is_not_logged(denv):
    client, _, _, _ = denv
    last = client.get('/api/state').json()['log_last']
    for _ in range(3):
        assert client.post('/api/detect', json={'camera': 'hand', 'live': True}).status_code == 200
    assert log_texts(client, after=last) == []
    client.post('/api/detect', json={'camera': 'hand'})
    assert log_texts(client, after=last)[0].startswith('detect hand:')


def test_detect_classes_get_and_set(denv):
    client, _, _, _ = denv
    assert 'cup' in client.get('/api/detect/classes').json()['classes']
    r = client.put('/api/detect/classes', json={'classes': ' Pliers, marker,,cup , marker'})
    assert r.status_code == 200 and r.json()['classes'] == ['pliers', 'marker', 'cup']
    assert 'look for: pliers, marker, cup' in log_texts(client)
    assert client.put('/api/detect/classes', json={'classes': ' , '}).status_code == 422
