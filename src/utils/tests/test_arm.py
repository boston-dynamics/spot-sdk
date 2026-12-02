import math

import numpy as np
import pytest
from bosdyn.client.math_helpers import Quat, SE3Pose

from utils import arm
from utils.arm import Constraint


def test_top_down_axis_points_down():
    q = arm.orientation_quat(Constraint('top_down', 30), body_yaw=0.7)
    assert arm.gripper_axis(q) == pytest.approx((0, 0, -1), abs=1e-9)


def _hand_z(q):
    return q.to_matrix()[:, 2]


def test_top_down_angle_rotates_jaws():
    # Jaws open along hand z.
    z0 = _hand_z(arm.orientation_quat(Constraint('top_down', 0), 0.0))
    z90 = _hand_z(arm.orientation_quat(Constraint('top_down', 90), 0.0))
    assert abs(z0[1]) == pytest.approx(1.0, abs=1e-9) and z0[0] == pytest.approx(0, abs=1e-9)
    assert z0[2] == pytest.approx(0, abs=1e-9)
    ang = math.atan2(z90[1], z90[0]) - math.atan2(z0[1], z0[0])
    assert math.cos(ang) == pytest.approx(0.0, abs=1e-9)
    assert abs(math.sin(ang)) == pytest.approx(1.0, abs=1e-9)
    assert z90[2] == pytest.approx(0, abs=1e-9)


def test_sideways_heading():
    a = arm.gripper_axis(arm.orientation_quat(Constraint('sideways', 90), body_yaw=0))
    assert a == pytest.approx((0, 1, 0), abs=1e-9)
    assert a[2] == pytest.approx(0, abs=1e-12)


def test_hover_and_final_top_down():
    q = arm.orientation_quat(Constraint('top_down'), 0.0)
    hover, final = arm.hover_and_final(np.array([1, 0, 0.74]), q, 0.1, 0.05)
    assert final == pytest.approx((1, 0, 0.79), abs=1e-9)
    assert hover == pytest.approx((1, 0, 0.89), abs=1e-9)


def test_hover_and_final_sideways():
    q = arm.orientation_quat(Constraint('sideways', 0), 0.0)
    hover, final = arm.hover_and_final(np.array([1, 0, 0.5]), q, 0.1, 0.05)
    assert final[0] == pytest.approx(0.95, abs=1e-9)
    assert hover[0] == pytest.approx(0.85, abs=1e-9)


def test_reach_problem():
    body = SE3Pose(0, 0, 0.5, Quat())
    ground = 0.0
    # Shoulder at (0.29, 0, 0.69): 1.2 m ahead at shoulder height is 0.91 m away -> fine.
    assert arm.reach_problem(np.array([1.2, 0, 0.69]), body, ground) is None
    assert 'reach' in arm.reach_problem(np.array([1.3, 0, 0.69]), body, ground)
    assert 'ground' in arm.reach_problem(np.array([0.75, 0, 0.01]), body, ground)
    assert arm.reach_problem(np.array([0.75, 0, 0.74]), body, ground) is None


@pytest.mark.parametrize('mode', arm.MODES)
@pytest.mark.parametrize('angle', [-45, 0, 60])
def test_classify_roundtrip(mode, angle):
    c = Constraint(mode, angle)
    got_mode, got_angle = arm.classify_orientation(arm.orientation_quat(c, 0.3), 0.3)
    assert got_mode == mode
    assert got_angle == pytest.approx(angle, abs=1e-6)


def test_classify_other():
    q = Quat.from_pitch(math.radians(45))  # axis 45 deg below horizontal
    assert arm.classify_orientation(q, 0.0)[0] == 'other'


def test_move_duration():
    assert arm.move_duration(0.1) == 1.5
    assert arm.move_duration(1.0) == pytest.approx(4.0)


def test_reach_floor_crouched():
    # Crouched (shoulder 0.56 m up): floor 0.9 m ahead of the body is 0.81 m from the shoulder.
    body = SE3Pose(0, 0, 0.37, Quat())
    assert arm.reach_problem(np.array([0.9, 0, 0.03]), body, 0.0) is None
    assert 'reach' in arm.reach_problem(np.array([1.2, 0, 0.03]), body, 0.0)


def test_reach_with_yaw_and_offset():
    # Facing +y: shoulder at (2, 1.29, 0.69).
    body = SE3Pose(2, 1, 0.5, Quat.from_yaw(math.pi / 2))
    assert arm.reach_problem(np.array([2, 2.25, 0.69]), body, 0.0) is None
    assert 'reach' in arm.reach_problem(np.array([2, 2.3, 0.69]), body, 0.0)


def test_reach_behind_is_farther():
    body = SE3Pose(0, 0, 0.5, Quat())
    assert 'reach' in arm.reach_problem(np.array([-0.75, 0, 0.69]), body, 0.0)


def test_clamp_jog_norm_and_angle():
    dx, dy, dz, da = arm.clamp_jog(0.05, 0.05, 0.05, 30)
    assert math.sqrt(dx * dx + dy * dy + dz * dz) == pytest.approx(0.05)
    assert da == 10.0
    assert arm.clamp_jog(0.01, 0, 0, -3) == (0.01, 0, 0, -3)
    assert arm.clamp_jog(0, 0, 0, -30)[3] == -10.0


def test_jog_target_ground_clamp():
    hand = SE3Pose(0.7, 0, -0.45, Quat())  # ground at -0.5 -> 0.05 above
    t = arm.jog_target(hand, -0.5, 0, 0, -0.05, 0)
    assert t.z == pytest.approx(-0.47)


def test_look_down_pose():
    import math as m
    body = SE3Pose(1.0, 2.0, 0.5, Quat.from_yaw(m.pi / 2))
    p = arm.look_down_pose(body)
    # 0.75 m ahead of a body facing +y, 0.25 m above the body origin.
    assert (p.x, p.y, p.z) == pytest.approx((1.0, 2.75, 0.75))
    axis = arm.gripper_axis(p.rot)              # camera looks along the hand x axis
    assert axis[2] == pytest.approx(-m.sin(m.radians(arm.LOOK_DOWN_PITCH_DEG)))
    assert axis[1] > 0                            # still facing forward (+y)
    assert arm.reach_problem([p.x, p.y, p.z], body, 0.0) is None
