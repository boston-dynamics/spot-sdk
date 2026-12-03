"""Shared arm layer: gripper orientation constraints and arm motion primitives.

Pure math (orientation_quat, hover_and_final, reach_problem, ...) is unit tested.
Robot-side functions mirror the robot-tested patterns from spot_deliver.place.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import threading
import time
from typing import Optional

import numpy as np
from bosdyn.client import frame_helpers
from bosdyn.client.math_helpers import Quat, SE3Pose
from bosdyn.client.robot_command import (RobotCommandBuilder, RobotCommandClient,
                                         block_until_arm_arrives)
from bosdyn.client.robot_state import RobotStateClient

LOG = logging.getLogger(__name__)

FLAT_BODY = frame_helpers.GRAV_ALIGNED_BODY_FRAME_NAME
ODOM = frame_helpers.ODOM_FRAME_NAME

MODES = ('top_down', 'sideways')
MIN_HAND_ABOVE_GROUND_M = 0.03   # hard floor for the hand frame origin
# Arm reach: a sphere around the arm base (shoulder). Boston Dynamics quotes ~0.98 m
# reach; the shoulder sits ~0.29 m ahead of and ~0.19 m above the body origin
# (approximate). The robot's own IK has the final word: it refuses poses it can't reach.
MAX_REACH_M = 0.98
SHOULDER_IN_BODY_M = (0.29, 0.0, 0.19)
CROUCH_BELOW_M = 0.3             # targets lower than this -> crouch
CROUCH_BODY_HEIGHT_M = -0.15
STAND_SETTLE_S = 1.5             # wait after the stand/crouch before reading the pose

# "Look down" (like the tablet's pick view): hand high in front of the body, hand camera
# pitched down at the floor ~1.2 m ahead of the body centre. Body-relative (flat_body).
LOOK_DOWN_HAND_M = (0.75, 0.0, 0.25)
LOOK_DOWN_PITCH_DEG = 60.0
# Look-ahead view (demo "Teach box"): hand just past the body nose, camera 30 deg down, so
# it sees a box or cabinet 0.8-2 m ahead without reaching toward it.
LOOK_AHEAD_HAND_M = (0.55, 0.0, 0.30)
LOOK_AHEAD_PITCH_DEG = 30.0

JOG_MAX_M = 0.05
JOG_MAX_DEG = 10.0


@dataclasses.dataclass(frozen=True)
class Constraint:
    mode: str
    angle_deg: float = 0.0


# --- Pure helpers (unit tested) ----------------------------------------------

def ground_z_in_flat_body(robot_state) -> float:
    """Ground height in `flat_body`, from the mean z of the feet.

    Falls back to the ground-plane-estimate frame (`gpe`) if foot state is missing.
    """
    snap = robot_state.kinematic_state.transforms_snapshot
    fb_T_body = frame_helpers.get_a_tform_b(snap, FLAT_BODY, frame_helpers.BODY_FRAME_NAME)
    feet = list(robot_state.foot_state)
    if fb_T_body is not None and feet:
        zs = [fb_T_body.transform_point(f.foot_position_rt_body.x,
                                        f.foot_position_rt_body.y,
                                        f.foot_position_rt_body.z)[2] for f in feet]
        return sum(zs) / len(zs)
    fb_T_gpe = frame_helpers.get_a_tform_b(snap, FLAT_BODY, frame_helpers.GROUND_PLANE_FRAME_NAME)
    if fb_T_gpe is not None:
        return fb_T_gpe.z
    raise RuntimeError('Cannot estimate ground height: no foot state and no gpe frame.')


def force_delta(force, baseline) -> float:
    return math.sqrt((force.x - baseline[0]) ** 2 + (force.y - baseline[1]) ** 2 +
                     (force.z - baseline[2]) ** 2)


def _wrap_deg(a: float) -> float:
    return (a + 180.0) % 360.0 - 180.0


def orientation_quat(c: Constraint, body_yaw: float) -> Quat:
    """World (odom) frame hand rotation for a constraint.

    top_down: hand +x = world -z; angle_deg = jaw rotation about world z relative to
    body yaw (0 = jaws, which open along hand z, point left/right). sideways: hand +x horizontal at yaw
    body_yaw + angle_deg, roll 0.
    """
    if c.mode not in MODES:
        raise ValueError(f'unknown mode {c.mode!r}; expected one of {MODES}')
    yaw = Quat.from_yaw(body_yaw + math.radians(c.angle_deg))
    if c.mode == 'top_down':
        # pitch +90 points hand +x down; roll +90 about hand x then puts the jaw-opening
        # axis (hand z) along body left/right at angle 0.
        return yaw * Quat.from_pitch(math.pi / 2) * Quat.from_roll(math.pi / 2)
    return yaw


def gripper_axis(q: Quat) -> np.ndarray:
    """Hand +x expressed in the parent frame (unit vector)."""
    return np.array(q.to_matrix()[:, 0], dtype=float)


def hover_and_final(p: np.ndarray, q: Quat, clearance_m: float,
                    object_offset_m: float) -> tuple[np.ndarray, np.ndarray]:
    """final = p - axis*object_offset ; hover = final - axis*clearance."""
    axis = gripper_axis(q)
    p = np.asarray(p, dtype=float)
    final = p - axis * object_offset_m
    hover = final - axis * clearance_m
    return hover, final


def reach_problem(p_odom, odom_T_body: SE3Pose, ground_z_odom: float) -> Optional[str]:
    """None if the target is reachable, else a human-readable reason."""
    p = np.asarray(p_odom, dtype=float)
    # 1e-9: a point clamped to exactly ground + MIN (contact_end_point) must not fail on rounding.
    if p[2] - ground_z_odom < MIN_HAND_ABOVE_GROUND_M - 1e-9:
        return (f'target is {p[2] - ground_z_odom:.2f} m above ground; hand must stay '
                f'at least {MIN_HAND_ABOVE_GROUND_M:.2f} m above the ground')
    s = shoulder_odom(odom_T_body)
    dist = float(np.linalg.norm(p - s))
    if dist > MAX_REACH_M:
        return (f'target is {dist:.2f} m from the arm base; '
                f'max reach is {MAX_REACH_M:.2f} m')
    return None


def shoulder_odom(odom_T_body: SE3Pose) -> np.ndarray:
    """Arm base in odom (body yaw only; body pitch/roll are small while standing)."""
    yaw = odom_T_body.rot.to_yaw()
    sx, sy, sz = SHOULDER_IN_BODY_M
    c, s = math.cos(yaw), math.sin(yaw)
    return np.array([odom_T_body.x + c * sx - s * sy, odom_T_body.y + s * sx + c * sy,
                     odom_T_body.z + sz])


def classify_orientation(q: Quat, body_yaw: float, tol_deg: float = 15) -> tuple[str, float]:
    """('top_down'|'sideways'|'other', angle_deg) -- inverse of orientation_quat."""
    m = q.to_matrix()
    axis = m[:, 0]
    tol = math.radians(tol_deg)
    if axis[2] < -math.cos(tol):
        hand_y = m[:, 1]
        psi = math.atan2(hand_y[1], hand_y[0])
        return 'top_down', _wrap_deg(math.degrees(psi - body_yaw))
    if abs(axis[2]) < math.sin(tol):
        psi = math.atan2(axis[1], axis[0])
        return 'sideways', _wrap_deg(math.degrees(psi - body_yaw))
    return 'other', 0.0


def contact_end_point(start_p, axis, max_travel_m: float, ground_z: float) -> np.ndarray:
    """End of a contact advance: start + axis*max_travel, z kept >= ground + MIN_HAND_ABOVE_GROUND_M."""
    end = np.asarray(start_p, dtype=float) + np.asarray(axis, dtype=float) * max_travel_m
    end[2] = max(end[2], ground_z + MIN_HAND_ABOVE_GROUND_M)
    return end


def move_duration(dist_m: float) -> float:
    return max(1.5, dist_m / 0.25)


# --- Robot-side ---------------------------------------------------------------

def _clients(robot):
    return (robot.ensure_client(RobotCommandClient.default_service_name),
            robot.ensure_client(RobotStateClient.default_service_name))


def stand_cmd_for(target_height_above_ground: Optional[float], current_body_height: float = 0.0):
    """Synchro stand command; crouches when the target is low."""
    if target_height_above_ground is not None and target_height_above_ground < CROUCH_BELOW_M:
        h = CROUCH_BODY_HEIGHT_M
    else:
        h = current_body_height
    return RobotCommandBuilder.synchro_stand_command(body_height=h)


def _force_baseline(state_client, samples: int = 10) -> tuple[float, float, float]:
    acc = [0.0, 0.0, 0.0]
    for _ in range(samples):
        f = state_client.get_robot_state().manipulator_state.estimated_end_effector_force_in_hand
        acc[0] += f.x
        acc[1] += f.y
        acc[2] += f.z
        time.sleep(0.05)
    return (acc[0] / samples, acc[1] / samples, acc[2] / samples)


def _send_hand(cmd_client, odom_T_hand: SE3Pose, body_height: float, seconds: float,
               gripper_open: Optional[bool]):
    cmds = [RobotCommandBuilder.synchro_stand_command(body_height=body_height),
            RobotCommandBuilder.arm_pose_command_from_pose(
                odom_T_hand.to_proto(), ODOM, seconds=seconds)]
    if gripper_open is True:
        cmds.append(RobotCommandBuilder.claw_gripper_open_command())
    elif gripper_open is False:
        cmds.append(RobotCommandBuilder.claw_gripper_close_command())
    return cmd_client.robot_command(RobotCommandBuilder.build_synchro_command(*cmds))


def move_hand(robot, odom_T_hand: SE3Pose, *, body_height: float, seconds: float,
              gripper_open: Optional[bool] = None, wait: bool = True) -> bool:
    """Command the hand to a pose in odom. Returns arrival (True if wait=False)."""
    cmd_client, _ = _clients(robot)
    cmd_id = _send_hand(cmd_client, odom_T_hand, body_height, seconds, gripper_open)
    if not wait:
        return True
    return bool(block_until_arm_arrives(cmd_client, cmd_id, timeout_sec=seconds + 3.0))


def _hand_in_odom(state) -> SE3Pose:
    return frame_helpers.get_a_tform_b(
        state.kinematic_state.transforms_snapshot, ODOM, frame_helpers.HAND_FRAME_NAME)


def _stopped(stop_event) -> bool:
    return stop_event is not None and stop_event.is_set()


def move_to_target(robot, p_odom, c: Constraint, *, body_height: float,
                   clearance_m: float = 0.10, object_offset_m: float = 0.05,
                   stop_event=None) -> dict:
    """Move to the hover pose above/before the target. Ends at hover.

    `body_height` is the current stand height; it is kept unless the target is lower
    than CROUCH_BELOW_M above ground (then the robot crouches). A set `stop_event`
    ends the move before any further command is sent ({'ok': False, 'reason': 'stopped'}).
    """
    cmd_client, state_client = _clients(robot)
    p = np.asarray(p_odom, dtype=float)
    state = state_client.get_robot_state()
    snap = state.kinematic_state.transforms_snapshot
    odom_T_fb = frame_helpers.get_a_tform_b(snap, ODOM, FLAT_BODY)
    ground_odom = odom_T_fb.transform_point(0.0, 0.0, ground_z_in_flat_body(state))[2]
    height = float(p[2] - ground_odom)
    bh = CROUCH_BODY_HEIGHT_M if height < CROUCH_BELOW_M else body_height
    stopped = {'ok': False, 'reason': 'stopped', 'body_height': bh}

    if _stopped(stop_event):
        return stopped
    cmd_client.robot_command(stand_cmd_for(height, current_body_height=body_height))
    if stop_event is None:
        time.sleep(STAND_SETTLE_S)
    elif stop_event.wait(STAND_SETTLE_S):
        return stopped
    state = state_client.get_robot_state()
    snap = state.kinematic_state.transforms_snapshot
    odom_T_body = frame_helpers.get_a_tform_b(snap, ODOM, frame_helpers.BODY_FRAME_NAME)
    odom_T_fb = frame_helpers.get_a_tform_b(snap, ODOM, FLAT_BODY)
    ground_odom = odom_T_fb.transform_point(0.0, 0.0, ground_z_in_flat_body(state))[2]

    problem = reach_problem(p, odom_T_body, ground_odom)
    if problem:
        return {'ok': False, 'reason': problem}
    q = orientation_quat(c, odom_T_body.rot.to_yaw())
    hover, final = hover_and_final(p, q, clearance_m, object_offset_m)
    cur = _hand_in_odom(state)
    dist = float(np.linalg.norm(hover - np.array([cur.x, cur.y, cur.z])))
    if _stopped(stop_event):
        return stopped
    arrived = move_hand(robot, SE3Pose(hover[0], hover[1], hover[2], q), body_height=bh,
                        seconds=move_duration(dist))
    return {'ok': bool(arrived), 'reason': None if arrived else 'arm did not arrive at hover',
            'hover': hover.tolist(), 'final': final.tolist(), 'body_height': bh}


# With the hand tilted, the wrist is what runs out of reach, not the hand. Measured on the
# robot: the arm stalled with the wrist 0.735 m from the shoulder (links allow 0.749).
MAX_WRIST_REACH_M = 0.72
WRIST_TO_HAND_M = 0.196


def tilted_reach_problem(odom_T_hand: SE3Pose, odom_T_body: SE3Pose, ground_z: float) -> Optional[str]:
    """reach_problem for a full hand pose: also checks the wrist."""
    hand = np.array([odom_T_hand.x, odom_T_hand.y, odom_T_hand.z])
    wrist = hand - gripper_axis(odom_T_hand.rot) * WRIST_TO_HAND_M
    d = float(np.linalg.norm(wrist - shoulder_odom(odom_T_body)))
    if d > MAX_WRIST_REACH_M:
        return (f'place point is about {d - MAX_WRIST_REACH_M:.2f} m too far for the arm at this '
                'gripper angle')
    return reach_problem(hand, odom_T_body, ground_z)


def held_over_pose(p_odom, held: dict, odom_T_flat_body: SE3Pose, clearance_m: float) -> SE3Pose:
    """Hand pose that holds a grasped object upright, clearance_m above surface point p.

    held: {'above_m': hand height above the surface the object stood on when grasped,
    'fb_R_hand': hand rotation in flat_body then}. Same tilt as at the grasp = upright.
    """
    rot = odom_T_flat_body.rot * held['fb_R_hand']
    return SE3Pose(float(p_odom[0]), float(p_odom[1]),
                   float(p_odom[2]) + held['above_m'] + clearance_m, rot)


def move_held_over(robot, p_odom, held: dict, *, body_height: float, clearance_m: float = 0.10,
                   stop_event=None) -> dict:
    """Carry a grasped object to just above surface point p: up first, then across, so it
    does not hit the side of a box."""
    cmd_client, state_client = _clients(robot)

    def frames():
        s = state_client.get_robot_state()
        snap = s.kinematic_state.transforms_snapshot
        fb = frame_helpers.get_a_tform_b(snap, ODOM, FLAT_BODY)
        return s, fb, fb.transform_point(0.0, 0.0, ground_z_in_flat_body(s))[2]

    _, _, ground = frames()
    height = float(p_odom[2] - ground)
    bh = CROUCH_BODY_HEIGHT_M if height < CROUCH_BELOW_M else body_height
    stopped = {'ok': False, 'reason': 'stopped', 'body_height': bh}
    if _stopped(stop_event):
        return stopped
    cmd_client.robot_command(stand_cmd_for(height, current_body_height=body_height))
    if (stop_event or threading.Event()).wait(STAND_SETTLE_S):
        return stopped
    s, odom_T_fb, ground = frames()
    goal = held_over_pose(p_odom, held, odom_T_fb, clearance_m)
    odom_T_body = frame_helpers.get_a_tform_b(s.kinematic_state.transforms_snapshot, ODOM,
                                              frame_helpers.BODY_FRAME_NAME)
    problem = tilted_reach_problem(goal, odom_T_body, ground)
    if problem:
        return {'ok': False, 'reason': problem, 'body_height': bh}
    cur = _hand_in_odom(s)
    up = SE3Pose(cur.x, cur.y, max(cur.z, goal.z), goal.rot)
    for pose, dist in ((up, up.z - cur.z),
                       (goal, math.dist((up.x, up.y, up.z), (goal.x, goal.y, goal.z)))):
        if _stopped(stop_event):
            return stopped
        if not move_hand(robot, pose, body_height=bh, seconds=move_duration(dist)):
            return {'ok': False, 'reason': 'arm did not reach the pose above the place point',
                    'body_height': bh}
    return {'ok': True, 'reason': None, 'body_height': bh}


def contact_along_axis(robot, *, max_travel_m: float, contact_n: float = 8.0,
                       speed_mps: float = 0.04, body_height: float = 0.0,
                       stop_event=None, direction=None) -> dict:
    """Advance the hand along its +x axis (or `direction`, a unit vector in odom) until
    force contact or max travel.

    On contact or the end of the trajectory the hand holds where it is. A set
    `stop_event` ends it without any further command, so STOP stays the last one.
    """
    cmd_client, state_client = _clients(robot)
    baseline = _force_baseline(state_client)
    LOG.info('force baseline (hand frame): %s', tuple(round(v, 2) for v in baseline))

    state = state_client.get_robot_state()
    snap = state.kinematic_state.transforms_snapshot
    start = _hand_in_odom(state)
    odom_T_fb = frame_helpers.get_a_tform_b(snap, ODOM, FLAT_BODY)
    ground_odom = odom_T_fb.transform_point(0.0, 0.0, ground_z_in_flat_body(state))[2]
    axis = gripper_axis(start.rot) if direction is None else np.asarray(direction, float)
    start_p = np.array([start.x, start.y, start.z])
    end_p = contact_end_point(start_p, axis, max_travel_m, ground_odom)
    travel = float(np.linalg.norm(end_p - start_p))
    seconds = max(1.0, travel / speed_mps)
    if _stopped(stop_event):       # STOP during the ~0.5 s baseline: send nothing
        return {'contact': False, 'max_force_delta_n': 0.0, 'travel_m': 0.0, 'stopped': True}
    cmd_id = _send_hand(cmd_client, SE3Pose(end_p[0], end_p[1], end_p[2], start.rot),
                        body_height, seconds, None)

    contact, max_delta = False, 0.0
    deadline = time.time() + seconds + 2.0
    while time.time() < deadline:
        if _stopped(stop_event):
            break
        st = state_client.get_robot_state()
        d = force_delta(st.manipulator_state.estimated_end_effector_force_in_hand, baseline)
        max_delta = max(max_delta, d)
        if d > contact_n:
            contact = True
            break
        fb = cmd_client.robot_command_feedback(cmd_id)
        cart = fb.feedback.synchronized_feedback.arm_command_feedback.arm_cartesian_feedback
        if cart.status in (cart.STATUS_TRAJECTORY_COMPLETE, cart.STATUS_TRAJECTORY_STALLED,
                           cart.STATUS_TRAJECTORY_CANCELLED):
            break
        time.sleep(0.05)

    now = _hand_in_odom(state_client.get_robot_state())
    stopped = _stopped(stop_event)
    if not stopped:
        # Hold at the current pose (ends the advance). Never after STOP: STOP stays last.
        _send_hand(cmd_client, now, body_height, 0.5, None)
    moved = float(np.linalg.norm(np.array([now.x, now.y, now.z]) - start_p))
    return {'contact': contact, 'max_force_delta_n': max_delta, 'travel_m': moved,
            'stopped': stopped}


def clamp_jog(dx: float, dy: float, dz: float, dangle_deg: float) -> tuple[float, float, float, float]:
    """Clamp the translation vector norm to JOG_MAX_M and the angle to JOG_MAX_DEG."""
    n = math.sqrt(dx * dx + dy * dy + dz * dz)
    if n > JOG_MAX_M:
        k = JOG_MAX_M / n
        dx, dy, dz = dx * k, dy * k, dz * k
    return dx, dy, dz, max(-JOG_MAX_DEG, min(JOG_MAX_DEG, dangle_deg))


def jog_target(fb_T_hand: SE3Pose, ground_fb: float, dx: float, dy: float, dz: float,
               dangle_deg: float) -> SE3Pose:
    """New hand pose in flat_body: clamped delta, rotated about z, z kept above ground."""
    dx, dy, dz, dangle_deg = clamp_jog(dx, dy, dz, dangle_deg)
    z = max(fb_T_hand.z + dz, ground_fb + MIN_HAND_ABOVE_GROUND_M)
    return SE3Pose(fb_T_hand.x + dx, fb_T_hand.y + dy, z,
                   Quat.from_yaw(math.radians(dangle_deg)) * fb_T_hand.rot)


def jog(robot, dx: float = 0.0, dy: float = 0.0, dz: float = 0.0, dangle_deg: float = 0.0, *,
        body_height: float = 0.0) -> None:
    """Nudge the hand by flat_body deltas (vector clamped to 0.05 m, 10 deg about z).

    Raises ValueError if the result is unreachable.
    """
    cmd_client, state_client = _clients(robot)
    state = state_client.get_robot_state()
    snap = state.kinematic_state.transforms_snapshot
    odom_T_fb = frame_helpers.get_a_tform_b(snap, ODOM, FLAT_BODY)
    odom_T_body = frame_helpers.get_a_tform_b(snap, ODOM, frame_helpers.BODY_FRAME_NAME)
    fb_T_hand = frame_helpers.get_a_tform_b(snap, FLAT_BODY, frame_helpers.HAND_FRAME_NAME)
    ground_fb = ground_z_in_flat_body(state)
    odom_T_new = odom_T_fb * jog_target(fb_T_hand, ground_fb, dx, dy, dz, dangle_deg)
    ground_odom = odom_T_fb.transform_point(0.0, 0.0, ground_fb)[2]
    problem = reach_problem(np.array([odom_T_new.x, odom_T_new.y, odom_T_new.z]),
                            odom_T_body, ground_odom)
    if problem:
        raise ValueError(problem)
    _send_hand(cmd_client, odom_T_new, body_height, 0.6, None)


def set_gripper(robot, open_: bool) -> None:
    cmd_client, _ = _clients(robot)
    cmd = (RobotCommandBuilder.claw_gripper_open_command() if open_
           else RobotCommandBuilder.claw_gripper_close_command())
    cmd_client.robot_command(cmd)


def look_down_pose(odom_T_flat_body: SE3Pose, hand_m=LOOK_DOWN_HAND_M,
                   pitch_deg: float = LOOK_DOWN_PITCH_DEG) -> SE3Pose:
    """Hand pose in odom for the look-down view (see LOOK_DOWN_*; LOOK_AHEAD_* for the
    look-ahead view)."""
    half = math.radians(pitch_deg) / 2
    fb_T_hand = SE3Pose(*hand_m, Quat(w=math.cos(half), x=0.0, y=math.sin(half), z=0.0))
    return odom_T_flat_body * fb_T_hand
