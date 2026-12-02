import json
import threading

import numpy as np
import pytest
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


def test_estop_endpoints_need_token(env):
    client, _, _, _ = env
    for a in ('settle', 'cut', 'allow'):
        r = client.post(f'/api/estop/{a}')
        assert r.status_code == 409 and 'not in control' in r.json()['detail']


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
