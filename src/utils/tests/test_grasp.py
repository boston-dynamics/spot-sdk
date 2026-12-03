import threading

import numpy as np
import pytest
from bosdyn.api import image_pb2, manipulation_api_pb2 as mpb, robot_state_pb2

from utils import grasp


class FakeManip:
    def __init__(self, states):
        self.requests = []
        self.overrides = []
        self.states = list(states)

    def manipulation_api_command(self, manipulation_api_request):
        self.requests.append(manipulation_api_request)
        return mpb.ManipulationApiResponse(manipulation_cmd_id=7)

    def grasp_override_command(self, grasp_override_request):
        self.overrides.append(grasp_override_request)
        return mpb.ApiGraspOverrideResponse()

    def manipulation_api_feedback_command(self, manipulation_api_feedback_request):
        assert manipulation_api_feedback_request.manipulation_cmd_id == 7
        s = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return mpb.ManipulationApiFeedbackResponse(current_state=s)


class FakeCmd:
    def __init__(self):
        self.cmds = []

    def robot_command(self, cmd, **kw):
        self.cmds.append(cmd)
        return 1


class FakeRobot:
    def __init__(self, states):
        self.manip, self.cmd = FakeManip(states), FakeCmd()

    def ensure_client(self, name):
        return {'manipulation': self.manip, 'robot-command': self.cmd}[name]


class Instant(threading.Event):
    def wait(self, timeout=None):
        return self.is_set()


def _align(params):
    c = params.allowable_orientation[0].vector_alignment_with_tolerance
    a, b = c.axis_on_gripper_ewrt_gripper, c.axis_to_align_with_ewrt_frame
    return (a.x, a.y, a.z), (b.x, b.y, b.z)


def test_constraints():
    p = mpb.GraspParams()
    grasp.add_constraint(p, 'top_down')
    assert p.grasp_params_frame_name == 'odom'
    assert _align(p) == ((1, 0, 0), (0, 0, -1))
    p = mpb.GraspParams()
    grasp.add_constraint(p, 'sideways')
    assert _align(p) == ((0, 0, 1), (0, 0, 1))
    p = mpb.GraspParams()
    grasp.add_constraint(p, None)
    assert len(p.allowable_orientation) == 0
    with pytest.raises(ValueError):
        grasp.add_constraint(mpb.GraspParams(), 'diagonal')


def test_ray_for_box_top_down():
    s, e = grasp.ray_for_box([1, 2, 0.8], [0.1, 0.1, 0.2], 'top_down', [0, 0])
    assert s == pytest.approx([1, 2, 0.8 + 0.1 + grasp.RAY_ABOVE_M])
    assert e == pytest.approx([1, 2, 0.7])


def test_ray_for_box_sideways_from_shoulder():
    s, e = grasp.ray_for_box([1.0, 1.0, 0.5], [0.1, 0.1, 0.2], 'sideways', [0.0, 1.0])
    assert s == pytest.approx([1.0 - grasp.RAY_BACK_M, 1.0, 0.5])
    assert e == pytest.approx([1.0 + grasp.RAY_PAST_M, 1.0, 0.5])


def test_pick_ray_success_goes_to_carry():
    robot = FakeRobot([mpb.MANIP_STATE_MOVING_TO_GRASP, mpb.MANIP_STATE_GRASP_SUCCEEDED])
    res = grasp.pick_ray(robot, [1, 0, 1.2], [1, 0, 0.7], 'top_down', stop_event=Instant())
    assert res['ok'] and res['state'] == 'grasp_succeeded'
    req = robot.manip.requests[0].pick_object_ray_in_world
    assert req.frame_name == 'odom'
    assert (req.ray_start_rt_frame.z, req.ray_end_rt_frame.z) == pytest.approx((1.2, 0.7))
    assert _align(req.grasp_params)[1] == (0, 0, -1)
    assert robot.cmd.cmds[0].synchronized_command.arm_command.HasField('named_arm_position_command')
    ov = robot.manip.overrides[0].carry_state_override.override_request
    assert ov == robot_state_pb2.ManipulatorState.CARRY_STATE_CARRIABLE


def test_pick_in_image_uses_the_clicked_shot():
    img = image_pb2.ImageResponse()
    img.shot.frame_name_image_sensor = 'hand_color_image_sensor'
    img.source.pinhole.intrinsics.focal_length.x = 550
    robot = FakeRobot([mpb.MANIP_STATE_GRASP_FAILED])
    res = grasp.pick_in_image(robot, img, 320, 240, 'sideways', stop_event=Instant())
    assert not res['ok'] and 'grasp_failed' in res['reason']
    req = robot.manip.requests[0].pick_object_in_image
    assert (req.pixel_xy.x, req.pixel_xy.y) == (320, 240)
    assert req.frame_name_image_sensor == 'hand_color_image_sensor'
    assert req.camera_model.intrinsics.focal_length.x == 550
    # No carry after a failed grasp; the grasp is cancelled with a stop.
    assert len(robot.cmd.cmds) == 1
    assert robot.cmd.cmds[0].full_body_command.HasField('stop_request')


def test_pick_stops():
    robot = FakeRobot([mpb.MANIP_STATE_MOVING_TO_GRASP])
    ev = Instant()
    ev.set()
    assert grasp.pick_ray(robot, [0, 0, 1], [0, 0, 0], None, stop_event=ev)['reason'] == 'stopped'


def test_pick_times_out(monkeypatch):
    t = [0.0]
    monkeypatch.setattr(grasp.time, 'time', lambda: t[0])

    class Tick(threading.Event):
        def wait(self, timeout=None):
            t[0] += 10
            return False

    robot = FakeRobot([mpb.MANIP_STATE_MOVING_TO_GRASP])
    res = grasp.pick_ray(robot, [0, 0, 1], [0, 0, 0], None, stop_event=Tick(), timeout_s=30)
    assert not res['ok'] and 'timed out' in res['reason']
    assert robot.cmd.cmds[-1].full_body_command.HasField('stop_request')
    assert np.isfinite(t[0])


def test_pick_gives_up_searching_and_cancels(monkeypatch):
    t = [0.0]
    monkeypatch.setattr(grasp.time, 'time', lambda: t[0])

    class Tick(threading.Event):
        def wait(self, timeout=None):
            t[0] += 1
            return False

    seen = []
    robot = FakeRobot([mpb.MANIP_STATE_SEARCHING_FOR_GRASP])
    res = grasp.pick_ray(robot, [0, 0, 1], [0, 0, 0], None, stop_event=Tick(),
                         on_state=seen.append)
    assert not res['ok'] and 'found nothing to grasp' in res['reason']
    assert 15 <= t[0] <= 17                     # gave up at SEARCH_TIMEOUT_S, not 45 s
    assert seen[0] == 'searching_for_grasp'
    assert robot.cmd.cmds[-1].full_body_command.HasField('stop_request')


def test_target_at_edge_of_view_is_not_a_failure():
    """Spot re-aims by itself in this state; cancelling there killed good grasps."""
    robot = FakeRobot([mpb.MANIP_STATE_GRASP_PLANNING_WAITING_DATA_AT_EDGE,
                       mpb.MANIP_STATE_GRASP_SUCCEEDED])
    res = grasp.pick_in_image(robot, image_pb2.ImageResponse(), 1, 2, None, stop_event=Instant())
    assert res['ok']
    req = robot.manip.requests[0].pick_object_in_image
    assert req.walk_gaze_mode == mpb.PICK_AUTO_WALK_AND_GAZE
    assert len(req.grasp_params.allowable_orientation) == 0
