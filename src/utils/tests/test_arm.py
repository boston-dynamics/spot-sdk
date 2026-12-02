import math

import numpy as np
import pytest
from bosdyn.client.math_helpers import Quat, SE3Pose

from utils import arm
from utils.arm import Constraint


def _hand_y(q):
    return q.to_matrix()[:, 1]


def test_top_down_axis_points_down():
    q = arm.orientation_quat(Constraint('top_down', 30), body_yaw=0.7)
    assert arm.gripper_axis(q) == pytest.approx((0, 0, -1), abs=1e-9)


def test_top_down_angle_rotates_jaws():
    y0 = _hand_y(arm.orientation_quat(Constraint('top_down', 0), 0.0))
    y90 = _hand_y(arm.orientation_quat(Constraint('top_down', 90), 0.0))
    assert abs(y0[1]) == pytest.approx(1.0, abs=1e-9) and y0[0] == pytest.approx(0, abs=1e-9)
    ang = math.atan2(y90[1], y90[0]) - math.atan2(y0[1], y0[0])
    assert math.cos(ang) == pytest.approx(math.cos(math.pi / 2), abs=1e-9)
    assert abs(math.sin(ang)) == pytest.approx(1.0, abs=1e-9)
    assert y90[2] == pytest.approx(0, abs=1e-9)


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
    assert 'reach' in arm.reach_problem(np.array([1.2, 0, 0.5]), body, ground)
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
