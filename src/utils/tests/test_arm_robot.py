"""Robot-side arm primitives against fake command/state clients (no robot, no gRPC)."""
import math
import threading
from types import SimpleNamespace

import pytest
from bosdyn.api import arm_command_pb2, robot_command_pb2, robot_state_pb2
from bosdyn.api.spot import robot_command_pb2 as spot_command_pb2
from bosdyn.client.math_helpers import Quat, SE3Pose

from utils import arm

Cart = arm_command_pb2.ArmCartesianCommand.Feedback
BODY_Z = 0.515          # body origin above ground; ground is odom z = 0


# --- fakes -----------------------------------------------------------------------

def make_state(hand: SE3Pose, body_z=BODY_Z, force=(0.0, 0.0, 0.0)):
    """odom (root) -> flat_body (z = body_z) -> body (identity); hand child of odom."""
    s = robot_state_pb2.RobotState()
    edges = s.kinematic_state.transforms_snapshot.child_to_parent_edge_map
    edges['odom'].parent_frame_name = ''
    fb = edges['flat_body']
    fb.parent_frame_name = 'odom'
    fb.parent_tform_child.position.z = body_z
    fb.parent_tform_child.rotation.w = 1.0
    b = edges['body']
    b.parent_frame_name = 'flat_body'
    b.parent_tform_child.rotation.w = 1.0
    h = edges['hand']
    h.parent_frame_name = 'odom'
    h.parent_tform_child.CopyFrom(hand.to_proto())
    for x, y in [(0.3, 0.15), (0.3, -0.15), (-0.3, 0.15), (-0.3, -0.15)]:
        f = s.foot_state.add()
        f.foot_position_rt_body.x, f.foot_position_rt_body.y = x, y
        f.foot_position_rt_body.z = -body_z
    fe = s.manipulator_state.estimated_end_effector_force_in_hand
    fe.x, fe.y, fe.z = force
    return s


class FakeCmdClient:
    def __init__(self):
        self.cmds = []
        self.status = Cart.STATUS_TRAJECTORY_COMPLETE

    def robot_command(self, cmd, **kw):
        self.cmds.append(cmd)
        return len(self.cmds)

    def robot_command_feedback(self, cmd_id, **kw):
        r = robot_command_pb2.RobotCommandFeedbackResponse()
        r.feedback.synchronized_feedback.arm_command_feedback.arm_cartesian_feedback.status = \
            self.status
        return r


class FakeStateClient:
    def __init__(self, hand, body_z=BODY_Z):
        self.hand, self.body_z = hand, body_z
        self.force_fn = lambda i: (0.0, 0.0, 0.0)
        self.on_read = None
        self.reads = 0

    def get_robot_state(self, **kw):
        self.reads += 1
        if self.on_read:
            self.on_read(self.reads)
        return make_state(self.hand, self.body_z, self.force_fn(self.reads))


class FakeSpot:
    def __init__(self, hand, body_z=BODY_Z):
        self.cmd = FakeCmdClient()
        self.state = FakeStateClient(hand, body_z)

    def ensure_client(self, name):
        return {'robot-command': self.cmd, 'robot-state': self.state}[name]


class InstantEvent(threading.Event):
    """wait() returns at once (no real 1.5 s stand wait in tests)."""

    def wait(self, timeout=None):
        return self.is_set()


class StopOnWait(threading.Event):
    """A stop flag that gets pressed while move_to_target waits for the stand."""

    def wait(self, timeout=None):
        self.set()
        return True


@pytest.fixture(autouse=True)
def fast_clock(monkeypatch):
    clock = SimpleNamespace(t=0.0)

    def sleep(s):
        clock.t += s
    monkeypatch.setattr(arm, 'time', SimpleNamespace(sleep=sleep, time=lambda: clock.t))


# --- command decoding ------------------------------------------------------------

def body_height(cmd):
    mob = cmd.synchronized_command.mobility_command
    assert mob.HasField('stand_request')
    params = spot_command_pb2.MobilityParams()
    mob.params.Unpack(params)
    return params.body_control.base_offset_rt_footprint.points[0].pose.position.z


def is_arm(cmd):
    return cmd.synchronized_command.HasField('arm_command')


def arm_pos(cmd):
    p = (cmd.synchronized_command.arm_command.arm_cartesian_command.pose_trajectory_in_task
         .points[0].pose.position)
    return p.x, p.y, p.z


TOP_DOWN = arm.orientation_quat(arm.Constraint('top_down'), 0.0)
TABLE = [0.7, 0.0, 0.74]


# --- move_to_target --------------------------------------------------------------

def test_move_to_target_stands_then_moves_arm():
    spot = FakeSpot(SE3Pose(0.55, 0, 0.45, Quat()))
    res = arm.move_to_target(spot, TABLE, arm.Constraint('top_down'), body_height=0.0)
    assert res['ok'] is True
    stand, move = spot.cmd.cmds
    assert not is_arm(stand) and body_height(stand) == pytest.approx(0.0)
    assert is_arm(move) and body_height(move) == pytest.approx(0.0)
    assert arm_pos(move) == pytest.approx((0.7, 0.0, 0.74 + 0.05 + 0.10))


def test_move_to_target_keeps_live_crouch():
    spot = FakeSpot(SE3Pose(0.55, 0, 0.3, Quat()), body_z=BODY_Z - 0.15)
    res = arm.move_to_target(spot, TABLE, arm.Constraint('top_down'), body_height=-0.15)
    assert res['ok'] is True and res['body_height'] == pytest.approx(-0.15)
    assert [body_height(c) for c in spot.cmd.cmds] == pytest.approx([-0.15, -0.15])


def test_move_to_target_low_target_crouches():
    spot = FakeSpot(SE3Pose(0.55, 0, 0.45, Quat()))
    res = arm.move_to_target(spot, [0.7, 0, 0.1], arm.Constraint('top_down'), body_height=0.1)
    assert res['body_height'] == pytest.approx(arm.CROUCH_BODY_HEIGHT_M)
    assert [body_height(c) for c in spot.cmd.cmds] == pytest.approx([-0.15, -0.15])


def test_move_to_target_stop_during_stand_wait_sends_no_arm_command():
    spot = FakeSpot(SE3Pose(0.55, 0, 0.45, Quat()))
    res = arm.move_to_target(spot, TABLE, arm.Constraint('top_down'), body_height=0.0,
                             stop_event=StopOnWait())
    assert res == {'ok': False, 'reason': 'stopped', 'body_height': 0.0}
    assert len(spot.cmd.cmds) == 1 and not is_arm(spot.cmd.cmds[0])


def test_move_to_target_stop_before_arm_command():
    spot = FakeSpot(SE3Pose(0.55, 0, 0.45, Quat()))
    stop = InstantEvent()
    spot.state.on_read = lambda n: stop.set() if n == 2 else None   # after the stand wait
    res = arm.move_to_target(spot, TABLE, arm.Constraint('top_down'), body_height=0.0,
                             stop_event=stop)
    assert res['reason'] == 'stopped'
    assert not any(is_arm(c) for c in spot.cmd.cmds)


def test_move_to_target_already_stopped_sends_nothing():
    spot = FakeSpot(SE3Pose(0.55, 0, 0.45, Quat()))
    stop = threading.Event()
    stop.set()
    res = arm.move_to_target(spot, TABLE, arm.Constraint('top_down'), body_height=0.0,
                             stop_event=stop)
    assert res['reason'] == 'stopped' and spot.cmd.cmds == []


# --- contact_along_axis ----------------------------------------------------------

def test_contact_detected_then_hold():
    spot = FakeSpot(SE3Pose(0.7, 0, 0.5, TOP_DOWN))
    spot.cmd.status = Cart.STATUS_IN_PROGRESS
    spot.state.force_fn = lambda n: (0.0, 0.0, 20.0) if n > 14 else (0.0, 0.0, 0.0)
    res = arm.contact_along_axis(spot, max_travel_m=0.15, contact_n=8.0, body_height=0.0)
    assert res['contact'] is True and res['max_force_delta_n'] == pytest.approx(20.0)
    travel, hold = spot.cmd.cmds
    assert arm_pos(travel) == pytest.approx((0.7, 0.0, 0.35))
    assert arm_pos(hold) == pytest.approx((0.7, 0.0, 0.5))      # holds where the hand is


def test_contact_stop_sends_no_hold():
    spot = FakeSpot(SE3Pose(0.7, 0, 0.5, TOP_DOWN))
    spot.cmd.status = Cart.STATUS_IN_PROGRESS
    stop = threading.Event()
    spot.state.on_read = lambda n: stop.set() if n == 13 else None   # mid-descent
    res = arm.contact_along_axis(spot, max_travel_m=0.15, body_height=0.0, stop_event=stop)
    assert res['contact'] is False
    assert len(spot.cmd.cmds) == 1          # the travel command only: STOP stays last


def test_contact_stop_during_baseline_sends_nothing():
    spot = FakeSpot(SE3Pose(0.7, 0, 0.5, TOP_DOWN))
    stop = threading.Event()
    spot.state.on_read = lambda n: stop.set() if n == 3 else None
    res = arm.contact_along_axis(spot, max_travel_m=0.15, body_height=0.0, stop_event=stop)
    assert res['contact'] is False and spot.cmd.cmds == []


def test_contact_end_clamped_above_ground():
    spot = FakeSpot(SE3Pose(0.7, 0, 0.1, TOP_DOWN))
    arm.contact_along_axis(spot, max_travel_m=0.25, body_height=0.0)
    assert arm_pos(spot.cmd.cmds[0])[2] == pytest.approx(arm.MIN_HAND_ABOVE_GROUND_M)


def test_contact_end_point_helper():
    import numpy as np
    end = arm.contact_end_point(np.array([0.7, 0, 0.1]), np.array([0, 0, -1.0]), 0.25, -0.1)
    assert end == pytest.approx((0.7, 0, -0.1 + arm.MIN_HAND_ABOVE_GROUND_M))
    end = arm.contact_end_point(np.array([0.5, 0, 0.6]), np.array([1.0, 0, 0]), 0.2, 0.0)
    assert end == pytest.approx((0.7, 0, 0.6))


# --- jog -------------------------------------------------------------------------

def test_jog_clamps_translation():
    spot = FakeSpot(SE3Pose(0.6, 0, 0.6, TOP_DOWN))
    arm.jog(spot, dx=0.2, body_height=-0.1)
    (cmd,) = spot.cmd.cmds
    assert arm_pos(cmd) == pytest.approx((0.6 + arm.JOG_MAX_M, 0.0, 0.6))
    assert body_height(cmd) == pytest.approx(-0.1)


def test_jog_keeps_hand_above_ground():
    spot = FakeSpot(SE3Pose(0.6, 0, 0.05, TOP_DOWN))
    arm.jog(spot, dz=-0.05)
    assert arm_pos(spot.cmd.cmds[0])[2] == pytest.approx(arm.MIN_HAND_ABOVE_GROUND_M)


def test_jog_unreachable_raises_without_command():
    spot = FakeSpot(SE3Pose(1.25, 0, 0.6, TOP_DOWN))   # past the arm base + 0.98 m after +5 cm
    with pytest.raises(ValueError, match='reach'):
        arm.jog(spot, dx=0.05)
    assert spot.cmd.cmds == []
