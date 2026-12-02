"""Walk Spot to a pose in the odom frame (no GraphNav), RViz "2D goal pose" style.

Spot's own SE2 trajectory command does the walking, with its built-in obstacle
avoidance; there is no path planning, so goals are kept short (MAX_WALK_M) and
should be in view. Speed is capped. The body walks at normal stand height; the arm
keeps whatever it was doing (stowed, or holding a pose).
"""
from __future__ import annotations

import math
import threading
import time
from typing import Optional

from bosdyn.api import geometry_pb2
from bosdyn.api.basic_command_pb2 import SE2TrajectoryCommand
from bosdyn.client import frame_helpers
from bosdyn.client.math_helpers import SE3Pose
from bosdyn.client.robot_command import RobotCommandBuilder, RobotCommandClient

ODOM = frame_helpers.ODOM_FRAME_NAME

MAX_WALK_M = 3.0
MAX_SPEED_MPS = 0.5
MAX_YAW_RATE_RPS = math.radians(30)
POLL_S = 0.1


def wrap(a: float) -> float:
    return (a + math.pi) % (2 * math.pi) - math.pi


def walk_problem(x: float, y: float, odom_T_body: SE3Pose) -> Optional[str]:
    """None if the goal is acceptable, else a human-readable reason."""
    d = math.hypot(x - odom_T_body.x, y - odom_T_body.y)
    if d > MAX_WALK_M:
        return f'goal is {d:.2f} m away; max walk is {MAX_WALK_M:.1f} m'
    return None


def walk_timeout_s(dist_m: float, dyaw_rad: float) -> float:
    """Generous time budget: twice the capped-speed time, plus 5 s to start/settle."""
    return 5.0 + 2.0 * (dist_m / MAX_SPEED_MPS + abs(dyaw_rad) / MAX_YAW_RATE_RPS)


def walk_params():
    params = RobotCommandBuilder.mobility_params(body_height=0.0)
    params.vel_limit.CopyFrom(geometry_pb2.SE2VelocityLimit(
        max_vel=geometry_pb2.SE2Velocity(
            linear=geometry_pb2.Vec2(x=MAX_SPEED_MPS, y=MAX_SPEED_MPS),
            angular=MAX_YAW_RATE_RPS)))
    return params


def walk_to(robot, x: float, y: float, yaw: float, odom_T_body: SE3Pose, *,
            stop_event: Optional[threading.Event] = None) -> dict:
    """Walk to (x, y, yaw) in odom; block until at goal, stopped, or timed out."""
    problem = walk_problem(x, y, odom_T_body)
    if problem:
        raise ValueError(problem)
    cmd_client = robot.ensure_client(RobotCommandClient.default_service_name)
    dist = math.hypot(x - odom_T_body.x, y - odom_T_body.y)
    timeout = walk_timeout_s(dist, wrap(yaw - odom_T_body.rot.to_yaw()))
    cmd = RobotCommandBuilder.synchro_se2_trajectory_point_command(
        goal_x=x, goal_y=y, goal_heading=yaw, frame_name=ODOM, params=walk_params())
    end = time.time() + timeout
    cmd_id = cmd_client.robot_command(cmd, end_time_secs=end)
    stop_event = stop_event or threading.Event()
    while time.time() < end:
        if stop_event.wait(POLL_S):
            return {'ok': False, 'reason': 'stopped'}
        fb = cmd_client.robot_command_feedback(cmd_id)
        traj = (fb.feedback.synchronized_feedback.mobility_command_feedback
                .se2_trajectory_feedback)
        if traj.status == SE2TrajectoryCommand.Feedback.STATUS_AT_GOAL:
            return {'ok': True, 'reason': None}
    return {'ok': False, 'reason': f'did not reach the goal in {timeout:.0f} s (blocked?)'}
