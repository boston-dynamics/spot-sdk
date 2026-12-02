import math

import pytest
from bosdyn.api import robot_state_pb2

from spot_deliver import place


def _state(body_z_above_ground=0.5, pitch=0.0, feet=True, add_gpe=False):
    s = robot_state_pb2.RobotState()
    snap = s.kinematic_state.transforms_snapshot
    # flat_body is the parent; body is pitched about y relative to it.
    snap.child_to_parent_edge_map['flat_body'].parent_frame_name = ''
    e = snap.child_to_parent_edge_map['body']
    e.parent_frame_name = 'flat_body'
    e.parent_tform_child.rotation.w = math.cos(pitch / 2)
    e.parent_tform_child.rotation.y = math.sin(pitch / 2)
    if feet:
        # Feet are on the ground: flat_body z = -h. Express them in body frame.
        from bosdyn.client.math_helpers import SE3Pose, Quat
        fb_T_body = SE3Pose(0, 0, 0, Quat(w=math.cos(pitch / 2), y=math.sin(pitch / 2)))
        body_T_fb = fb_T_body.inverse()
        for x, y in [(0.3, 0.15), (0.3, -0.15), (-0.3, 0.15), (-0.3, -0.15)]:
            px, py, pz = body_T_fb.transform_point(x, y, -body_z_above_ground)
            f = s.foot_state.add()
            f.foot_position_rt_body.x, f.foot_position_rt_body.y, f.foot_position_rt_body.z = px, py, pz
    if add_gpe:
        g = snap.child_to_parent_edge_map['gpe']
        g.parent_frame_name = 'flat_body'
        g.parent_tform_child.position.z = -body_z_above_ground
        g.parent_tform_child.rotation.w = 1.0
    return s


@pytest.mark.parametrize('pitch', [0.0, 0.2, -0.3])
def test_ground_from_feet_independent_of_pitch(pitch):
    assert place.ground_z_in_flat_body(_state(0.52, pitch)) == pytest.approx(-0.52, abs=1e-6)


def test_ground_falls_back_to_gpe():
    assert place.ground_z_in_flat_body(_state(0.4, feet=False, add_gpe=True)) == pytest.approx(-0.4)


def test_ground_raises_without_info():
    with pytest.raises(RuntimeError):
        place.ground_z_in_flat_body(_state(feet=False))


def test_descent_table():
    p = place.PlaceParams(surface_height_m=0.74, object_offset_m=0.05, clearance_m=0.1,
                          overshoot_m=0.05)
    z0, z1 = place.descent_heights(-0.5, p)
    assert z0 == pytest.approx(-0.5 + 0.74 + 0.05 + 0.1)
    assert z1 == pytest.approx(-0.5 + 0.74)


def test_descent_floor_clamped():
    p = place.PlaceParams(surface_height_m=0.0, object_offset_m=0.0, overshoot_m=0.05)
    _, z1 = place.descent_heights(-0.35, p)
    assert z1 == pytest.approx(-0.35 + place.MIN_HAND_ABOVE_GROUND_M)


def test_gripper_points_down():
    pose = place.hand_pose_flat_body(0.75, 0.0)
    # Hand +x axis expressed in flat_body should be -z.
    x, y, z = pose.rot.transform_point(1, 0, 0)
    assert (x, y, z) == pytest.approx((0, 0, -1), abs=1e-9)


def test_force_delta():
    from bosdyn.api import geometry_pb2
    assert place.force_delta(geometry_pb2.Vec3(x=3, y=4, z=1), (0, 0, 1)) == pytest.approx(5)
