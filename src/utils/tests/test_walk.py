import math
import threading

import pytest
from bosdyn.api import robot_command_pb2
from bosdyn.api.basic_command_pb2 import SE2TrajectoryCommand
from bosdyn.client.math_helpers import Quat, SE3Pose

from utils import walk

S = SE2TrajectoryCommand.Feedback


class FakeCmd:
    def __init__(self, statuses):
        self.cmds, self.kw = [], []
        self.statuses = list(statuses)

    def robot_command(self, cmd, **kw):
        self.cmds.append(cmd)
        self.kw.append(kw)
        return 1

    def robot_command_feedback(self, cmd_id, **kw):
        r = robot_command_pb2.RobotCommandFeedbackResponse()
        st = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        (r.feedback.synchronized_feedback.mobility_command_feedback
         .se2_trajectory_feedback.status) = st
        return r


class FakeRobot:
    def __init__(self, cmd):
        self.cmd = cmd

    def ensure_client(self, name):
        return self.cmd


class Instant(threading.Event):
    def wait(self, timeout=None):
        return self.is_set()


BODY = SE3Pose(1.0, 2.0, 0.5, Quat.from_yaw(0.3))


def test_walk_problem_distance_cap():
    assert walk.walk_problem(3.9, 2.0, BODY) is None
    assert 'max walk' in walk.walk_problem(4.1, 2.0, BODY)


def test_walk_timeout_grows_with_distance_and_turn():
    assert walk.walk_timeout_s(0, 0) == 5.0
    assert walk.walk_timeout_s(1.0, 0) == pytest.approx(5 + 4)
    assert walk.walk_timeout_s(0, math.pi / 2) > walk.walk_timeout_s(0, 0.1)


def test_walk_params_speed_capped():
    p = walk.walk_params()
    assert p.vel_limit.max_vel.linear.x == pytest.approx(walk.MAX_SPEED_MPS)
    assert p.vel_limit.max_vel.angular == pytest.approx(walk.MAX_YAW_RATE_RPS)


def test_walk_to_sends_odom_goal_and_returns_at_goal():
    cmd = FakeCmd([S.STATUS_GOING_TO_GOAL, S.STATUS_AT_GOAL])
    res = walk.walk_to(FakeRobot(cmd), 2.0, 2.5, 1.0, BODY, stop_event=Instant())
    assert res == {'ok': True, 'reason': None}
    traj = cmd.cmds[0].synchronized_command.mobility_command.se2_trajectory_request
    assert traj.se2_frame_name == 'odom'
    pt = traj.trajectory.points[0].pose
    assert (pt.position.x, pt.position.y, pt.angle) == pytest.approx((2.0, 2.5, 1.0))
    assert 'end_time_secs' in cmd.kw[0]


def test_walk_to_stops_on_stop_event():
    cmd = FakeCmd([S.STATUS_GOING_TO_GOAL])
    ev = Instant()
    ev.set()
    assert walk.walk_to(FakeRobot(cmd), 2.0, 2.0, 0.0, BODY, stop_event=ev)['reason'] == 'stopped'


def test_walk_to_refuses_far_goal_without_command():
    cmd = FakeCmd([S.STATUS_AT_GOAL])
    with pytest.raises(ValueError, match='max walk'):
        walk.walk_to(FakeRobot(cmd), 10.0, 2.0, 0.0, BODY)
    assert cmd.cmds == []


def test_walk_to_times_out(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(walk.time, 'time', lambda: t[0])
    cmd = FakeCmd([S.STATUS_GOING_TO_GOAL])

    class Tick(threading.Event):
        def wait(self, timeout=None):
            t[0] += 1.0
            return False

    res = walk.walk_to(FakeRobot(cmd), 1.5, 2.0, 0.3, BODY, stop_event=Tick())
    assert not res['ok'] and 'did not reach' in res['reason']
