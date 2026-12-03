import math

import numpy as np
import pytest
from fastapi.testclient import TestClient

from arm_studio import demo, fake, server
from arm_studio.detect import FakeDetector
from arm_studio.fake import FakeRobotIO
from arm_studio.tests.test_server import H, names, patched, take  # noqa: F401 (fixture)
from utils import live_session as ls
from utils.tests.fakes import FakeEstopClient, FakeLeaseClient, FakeRobot


# --- geometry -------------------------------------------------------------------------

def box_points(cx=1.5, cy=0.0, depth=0.4, width=0.5, top=0.6):
    xs, ys = np.meshgrid(np.arange(cx - depth / 2, cx + depth / 2, 0.02),
                         np.arange(cy - width / 2, cy + width / 2, 0.02))
    top_pts = np.column_stack([xs.ravel(), ys.ravel(), np.full(xs.size, top)])
    zs, ys = np.meshgrid(np.arange(0, top, 0.02), np.arange(cy - width / 2, cy + width / 2, 0.02))
    face = np.column_stack([np.full(zs.size, cx - depth / 2), ys.ravel(), zs.ravel()])
    floor = np.column_stack([np.full(50, cx - depth / 2 - 0.2), np.linspace(-0.2, 0.2, 50),
                             np.zeros(50)])
    return np.vstack([top_pts, face, floor])


def test_box_from_points_finds_top_centre_and_face():
    b = demo.box_from_points(box_points(), 0.0, (0.0, 0.0))
    assert b['top_z'] == pytest.approx(0.6, abs=0.01)
    assert b['center'][0] == pytest.approx(1.5, abs=0.03)
    assert b['center'][1] == pytest.approx(0.0, abs=0.03)
    assert b['near_dist'] == pytest.approx(1.3, abs=0.03)        # front face at x = 1.3
    assert b['dir'] == pytest.approx([1.0, 0.0], abs=0.01)


def test_box_from_points_needs_points_above_the_floor():
    floor_only = np.column_stack([np.linspace(1, 2, 200), np.zeros(200), np.zeros(200)])
    with pytest.raises(demo.DemoError, match='too few depth points'):
        demo.box_from_points(floor_only, 0.0, (0, 0))


def test_plan_place_on_top_and_on_floor():
    b = demo.box_from_points(box_points(), 0.0, (0.0, 0.0))
    top = demo.plan_place(b, 'box_top', 0.0, (0.0, 0.0))
    # Near face at x = 1.3: place 0.15 m in from it, stand 0.80 m before it.
    assert top['target'] == pytest.approx([1.45, 0.0, 0.6], abs=0.04)
    assert top['stand'] == pytest.approx((0.5, 0.0, 0.0), abs=0.04)
    floor = demo.plan_place(b, 'floor', 0.0, (0.0, 0.0))
    assert floor['target'] == pytest.approx([1.05, 0.0, 0.0], abs=0.04)


def test_plan_place_faces_the_box_from_any_side():
    b = demo.box_from_points(box_points(cx=0.0, cy=0.0) [:, [1, 0, 2]] + [0, 2.0, 0], 0.0,
                             (0.0, 0.0))
    plan = demo.plan_place(b, 'floor', 0.0, (0.0, 0.0))
    assert plan['stand'][2] == pytest.approx(math.pi / 2, abs=0.05)   # box to the left
    assert plan['target'][1] < b['center'][1]


# --- the sequence through the server (fake robot) ---------------------------------------

@pytest.fixture
def denv(tmp_path):
    session = ls.LiveSession(FakeRobot(), lease_client=FakeLeaseClient(),
                             estop_client=FakeEstopClient())
    robot = FakeRobotIO()
    robot.powered_on = True
    mapdir = tmp_path / 'demo_map'
    mapdir.mkdir()
    (mapdir / 'graph').write_bytes(b'')
    app = server.create_app(session, robot, str(tmp_path / 't.json'), detector=FakeDetector(),
                            map_dir=str(mapdir))
    with TestClient(app) as client:
        yield client, app, robot
    robot.release_gate()


def run_demo(client, app, hdr, **body):
    r = client.post('/api/demo/run', json=body, headers=hdr)
    assert r.status_code == 200, r.text
    assert app.state.motion.wait(5.0)
    return app.state.motion.status


def test_demo_needs_the_map(denv):
    client, _, _ = denv
    hdr = take(client)
    r = client.post('/api/demo/run', json={}, headers=hdr)
    assert r.status_code == 409 and 'load the map' in r.json()['detail']


def test_load_map(denv, tmp_path):
    client, _, robot = denv
    hdr = take(client)
    r = client.post('/api/demo/load_map', json={}, headers=hdr)
    assert r.status_code == 200, r.text
    assert r.json()['map']['localized'] and 'box' in r.json()['map']['named']
    assert client.get('/api/demo').json()['map']['loaded']
    bad = client.post('/api/demo/load_map', json={'dir': str(tmp_path / 'nope')}, headers=hdr)
    assert bad.status_code == 422


def test_demo_box_top(denv):
    client, app, robot = denv
    hdr = take(client)
    client.post('/api/demo/load_map', json={}, headers=hdr)
    st = run_demo(client, app, hdr, place='box_top')
    assert st['state'] == 'done', st
    calls = names(robot)
    order = ['look_down', 'pick_in_image', 'navigate_to', 'points_in_box', 'move_held_over',
             'lower_held', 'set_gripper', 'back_off', 'stow', 'navigate_to']
    it = iter(calls)
    assert all(c in it for c in order), calls                  # in this order
    nav = [kw['waypoint'] for n, kw in robot.calls if n == 'navigate_to']
    assert nav == ['box', 'start']
    target = st['result']['target']
    assert target == pytest.approx([fake.BOX_CENTER[0] - fake.BOX_SIZE[0] / 2 + demo.TOP_INSET_M, 0.0, fake.BOX_TOP],
                                   abs=0.05)
    assert not robot.holding
    assert (robot.body_x, robot.body_y) == fake.WAYPOINTS['start'][:2]


def test_demo_floor_without_return(denv):
    client, app, robot = denv
    hdr = take(client)
    client.post('/api/demo/load_map', json={}, headers=hdr)
    st = run_demo(client, app, hdr, place='floor', return_to_start=False)
    assert st['state'] == 'done', st
    x, y, z = st['result']['target']
    face = fake.BOX_CENTER[0] - fake.BOX_SIZE[0] / 2
    assert (x, z) == pytest.approx((face - demo.FLOOR_GAP_M, 0.0), abs=0.05)
    nav = [kw['waypoint'] for n, kw in robot.calls if n == 'navigate_to']
    assert nav == ['box']


def test_demo_skips_pick_when_holding(denv):
    client, app, robot = denv
    hdr = take(client)
    client.post('/api/demo/load_map', json={}, headers=hdr)
    robot.holding = True                       # picked with the tablet: tilt unknown
    st = run_demo(client, app, hdr)
    assert st['state'] == 'failed' and 'open the gripper' in st['result']['reason']
    robot.held = {'above_m': 0.08, 'fb_R_hand': robot.hand.rot}
    st = run_demo(client, app, hdr)
    assert st['state'] == 'done', st
    assert 'pick_in_image' not in names(robot)


def test_demo_failed_pick_stops_before_walking(denv):
    client, app, robot = denv
    hdr = take(client)
    client.post('/api/demo/load_map', json={}, headers=hdr)
    robot.pick_result = {'ok': False, 'reason': 'grasp failed: grasp_failed', 'state': 'x'}
    st = run_demo(client, app, hdr)
    assert st['state'] == 'failed' and 'pick failed' in st['result']['reason']
    assert 'navigate_to' not in names(robot)


def test_demo_no_box_points(denv):
    client, app, robot = denv
    hdr = take(client)
    client.post('/api/demo/load_map', json={}, headers=hdr)
    robot.box_points_override = np.zeros((0, 3))
    st = run_demo(client, app, hdr)
    assert st['state'] == 'failed' and 'too few depth points' in st['result']['reason']
    assert 'move_held_over' not in names(robot)


def test_demo_adds_cup_and_box_to_look_for(denv):
    client, app, robot = denv
    hdr = take(client)
    client.post('/api/demo/load_map', json={}, headers=hdr)
    client.put('/api/detect/classes', json={'classes': 'pliers'})
    run_demo(client, app, hdr)
    assert app.state.detector.classes == ['pliers', 'cup', 'box']


def test_demo_stop(denv):
    client, app, robot = denv
    hdr = take(client)
    client.post('/api/demo/load_map', json={}, headers=hdr)
    robot.gate = __import__('threading').Event()
    r = client.post('/api/demo/run', json={}, headers=hdr)
    assert r.status_code == 200
    assert robot.entered.wait(2.0)                     # inside the pick
    client.post('/api/stop')
    robot.release_gate()
    assert app.state.motion.wait(5.0)
    assert app.state.motion.status['state'] == 'stopped'
    assert 'navigate_to' not in names(robot)


# --- taught box ------------------------------------------------------------------------

def test_teach_box_then_run_uses_it_without_detecting(denv):
    client, app, robot = denv
    hdr = take(client)
    client.post('/api/demo/load_map', json={}, headers=hdr)
    r = client.post('/api/demo/teach_box', headers=hdr)
    assert r.status_code == 200, r.text
    assert app.state.motion.wait(5.0)
    st = app.state.motion.status
    assert st['state'] == 'done', st
    assert ('look_down', {'body_height': 0.0, 'ahead': True}) in robot.calls
    saved = client.get('/api/demo').json()['box']
    assert saved['waypoint'] == 'box'
    assert saved['height_m'] == pytest.approx(fake.BOX_TOP, abs=0.03)
    assert robot.stowed

    # Run: no box detection or depth after the grasp; same place target as detected.
    robot.calls.clear()
    st = run_demo(client, app, hdr, place='box_top', return_to_start=False)
    assert st['state'] == 'done', st
    assert 'points_in_box' not in names(robot)
    assert st['result']['box']['taught']
    assert st['result']['target'] == pytest.approx(
        [fake.BOX_CENTER[0] - fake.BOX_SIZE[0] / 2 + demo.TOP_INSET_M, 0.0, fake.BOX_TOP], abs=0.05)


def test_taught_box_follows_the_waypoint(denv, monkeypatch):
    """Saved relative to the box waypoint: if the map puts it elsewhere in odom (another
    session), the box moves with it."""
    client, app, robot = denv
    hdr = take(client)
    client.post('/api/demo/load_map', json={}, headers=hdr)
    client.post('/api/demo/teach_box', headers=hdr)
    assert app.state.motion.wait(5.0)
    monkeypatch.setitem(fake.WAYPOINTS, 'box', (1.0, 2.0, math.pi / 2))
    st = run_demo(client, app, hdr, place='box_top', return_to_start=False)
    assert st['state'] == 'done', st
    # Place point was 0.65 m ahead of the waypoint: now 0.65 m along +y from (1, 2).
    assert st['result']['target'][:2] == pytest.approx([1.0, 2.65], abs=0.05)


def test_teach_box_needs_an_empty_gripper(denv):
    client, app, robot = denv
    hdr = take(client)
    client.post('/api/demo/load_map', json={}, headers=hdr)
    robot.holding = True
    r = client.post('/api/demo/teach_box', headers=hdr)
    assert r.status_code == 409 and 'empty the gripper' in r.json()['detail']


def test_graph_tform_chains_edges():
    from bosdyn.api.graph_nav import map_pb2
    from bosdyn.client.math_helpers import Quat, SE3Pose
    from arm_studio.robot_io import graph_tform
    g = map_pb2.Graph()
    for a, b, (x, yaw) in (('A', 'B', (1.0, math.pi / 2)), ('C', 'B', (2.0, 0.0))):
        e = g.edges.add()
        e.id.from_waypoint, e.id.to_waypoint = a, b
        e.from_tform_to.CopyFrom(SE3Pose(x, 0, 0, Quat.from_yaw(yaw)).to_proto())
    t = graph_tform(g, 'A', 'C')            # A->B (1 m, turn left), then B->C = inverse(C->B)
    assert (t.x, t.y) == pytest.approx((1.0, -2.0), abs=1e-6)
    with pytest.raises(RuntimeError):
        graph_tform(g, 'A', 'Z')


def test_failed_grasp_is_retried_once(denv):
    client, app, robot = denv
    hdr = take(client)
    robot.pick_result = {'ok': False, 'reason': 'grasp failed', 'state': 'x'}
    client.post('/api/pick/auto', json={'camera': 'hand', 'name': 'cup'}, headers=hdr)
    assert app.state.motion.wait(5.0)
    assert names(robot) == ['look_down', 'pick_in_image'] * 2
    assert app.state.motion.status['state'] == 'failed'


def test_held_object_is_put_down_with_the_tilt_it_was_grasped_at():
    from bosdyn.client.math_helpers import Quat, SE3Pose
    from utils import arm
    held = {'above_m': 0.07, 'fb_R_hand': Quat.from_pitch(0.8)}
    fb = SE3Pose(1, 2, 0.5, Quat.from_yaw(1.2))           # body has turned since the grasp
    pose = arm.held_over_pose([1.5, 2.5, 0.52], held, fb, 0.10)
    assert pose.z == pytest.approx(0.52 + 0.07 + 0.10)
    assert pose.rot.to_matrix()[2] == pytest.approx(Quat.from_pitch(0.8).to_matrix()[2])


def test_box_top_is_in_reach_with_the_gripper_tilt_seen_on_the_robot():
    """2026-12-02: gripper 67 deg down, 0.52 m box, Spot 7 cm short of its goal. Standing
    0.95 m from the face the arm stalled; the plan must leave it in reach."""
    from bosdyn.client.math_helpers import Quat, SE3Pose
    from utils import arm
    body = SE3Pose(0, 0, 0.517, Quat())
    held = {'above_m': 0.14, 'fb_R_hand': Quat.from_pitch(math.radians(67))}

    def problem(stand):
        face = stand + 0.07
        pose = arm.held_over_pose([face + demo.TOP_INSET_M, 0, 0.519], held, body, 0.10)
        return arm.tilted_reach_problem(pose, body, 0.0)
    assert 'too far' in problem(0.95)
    assert problem(demo.STAND_FROM_FACE_M['box_top']) is None
