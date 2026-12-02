"""Arm primitives for loading an object into the gripper and placing it at a height.

Placement strategy: bring the gripper (pointing down) above the nominal surface,
then descend slowly while watching the estimated end-effector force. The first
force spike above baseline is treated as contact; the arm holds there and the
gripper opens. If no contact is seen the object is released at the bottom of
the descent (nominal height minus a small overshoot).

All heights are relative to the ground Spot is standing on, estimated from the
foot positions in the gravity-aligned body frame (`flat_body`).
"""

from __future__ import annotations

import dataclasses
import logging
import math
import time
from typing import Optional

from bosdyn.client import frame_helpers
from bosdyn.client.math_helpers import Quat, SE3Pose
from bosdyn.client.robot_command import (RobotCommandBuilder, RobotCommandClient,
                                         block_until_arm_arrives)
from bosdyn.client.robot_state import RobotStateClient

LOG = logging.getLogger(__name__)

FLAT_BODY = frame_helpers.GRAV_ALIGNED_BODY_FRAME_NAME
ODOM = frame_helpers.ODOM_FRAME_NAME

# Gripper pointing straight down: +90 deg pitch about y maps hand +x to world -z.
GRIPPER_DOWN = Quat(w=math.cos(math.pi / 4), x=0.0, y=math.sin(math.pi / 4), z=0.0)

FLOOR_BODY_HEIGHT_M = -0.15      # crouch so the arm can reach the floor
MIN_HAND_ABOVE_GROUND_M = 0.03   # hard floor for the hand frame origin
DESCENT_SPEED_MPS = 0.04


@dataclasses.dataclass(frozen=True)
class PlaceParams:
    surface_height_m: float
    reach_m: float = 0.75
    object_offset_m: float = 0.05
    clearance_m: float = 0.10
    overshoot_m: float = 0.05
    contact_n: float = 8.0
    retract_m: float = 0.15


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


def descent_heights(ground_z: float, p: PlaceParams) -> tuple[float, float]:
    """(z_start, z_end) for the hand frame in `flat_body`."""
    nominal = ground_z + p.surface_height_m + p.object_offset_m
    z_start = nominal + p.clearance_m
    z_end = max(nominal - p.overshoot_m, ground_z + MIN_HAND_ABOVE_GROUND_M)
    return z_start, z_end


def hand_pose_flat_body(reach_m: float, z: float) -> SE3Pose:
    return SE3Pose(reach_m, 0.0, z, GRIPPER_DOWN)


def force_delta(force, baseline: tuple[float, float, float]) -> float:
    return math.sqrt((force.x - baseline[0]) ** 2 + (force.y - baseline[1]) ** 2 +
                     (force.z - baseline[2]) ** 2)


# --- Robot-side ---------------------------------------------------------------

def _clients(robot):
    return (robot.ensure_client(RobotCommandClient.default_service_name),
            robot.ensure_client(RobotStateClient.default_service_name))


def _force_baseline(state_client, samples: int = 10) -> tuple[float, float, float]:
    acc = [0.0, 0.0, 0.0]
    for _ in range(samples):
        f = state_client.get_robot_state().manipulator_state.estimated_end_effector_force_in_hand
        acc[0] += f.x
        acc[1] += f.y
        acc[2] += f.z
        time.sleep(0.05)
    return (acc[0] / samples, acc[1] / samples, acc[2] / samples)


def _move_hand(cmd_client, odom_T_hand: SE3Pose, stand_cmd, seconds: float,
               gripper_open: Optional[bool] = None):
    cmds = [stand_cmd, RobotCommandBuilder.arm_pose_command_from_pose(
        odom_T_hand.to_proto(), ODOM, seconds=seconds)]
    if gripper_open is True:
        cmds.append(RobotCommandBuilder.claw_gripper_open_command())
    elif gripper_open is False:
        cmds.append(RobotCommandBuilder.claw_gripper_close_command())
    return cmd_client.robot_command(RobotCommandBuilder.build_synchro_command(*cmds))


def load_object(robot, *, prompt: bool = True) -> bool:
    """Open the gripper, wait for the operator to insert the object, close, carry.

    Returns whether the robot reports holding an item.
    """
    cmd_client, state_client = _clients(robot)
    cmd_id = cmd_client.robot_command(RobotCommandBuilder.arm_ready_command())
    block_until_arm_arrives(cmd_client, cmd_id, timeout_sec=5)
    cmd_client.robot_command(RobotCommandBuilder.claw_gripper_open_command())
    time.sleep(1.0)
    if prompt:
        input('>>> Put the object in the gripper, then press Enter to close it... ')
    cmd_client.robot_command(RobotCommandBuilder.claw_gripper_close_command())
    time.sleep(1.5)
    holding = state_client.get_robot_state().manipulator_state.is_gripper_holding_item
    if not holding:
        LOG.warning('Robot does not report holding an item (thin objects may not register).')
    cmd_id = cmd_client.robot_command(RobotCommandBuilder.arm_carry_command())
    block_until_arm_arrives(cmd_client, cmd_id, timeout_sec=5)
    return holding


def place_object(robot, p: PlaceParams, *, release: bool = True) -> dict:
    """Place the held object at p.surface_height_m in front of the robot.

    With release=False the arm descends and reports contact but keeps the object
    (useful for a first dry test). Returns a dict describing what happened.
    """
    cmd_client, state_client = _clients(robot)
    floor = p.surface_height_m < 0.3
    stand_cmd = RobotCommandBuilder.synchro_stand_command(
        body_height=FLOOR_BODY_HEIGHT_M if floor else 0.0)
    cmd_client.robot_command(stand_cmd)
    time.sleep(1.5)

    state = state_client.get_robot_state()
    ground_z = ground_z_in_flat_body(state)
    odom_T_fb = frame_helpers.get_a_tform_b(
        state.kinematic_state.transforms_snapshot, ODOM, FLAT_BODY)
    z_start, z_end = descent_heights(ground_z, p)
    LOG.info('ground z in flat_body = %.3f m; hand descent %.3f -> %.3f (flat_body)',
             ground_z, z_start, z_end)

    # 1. Above the surface, gripper down. Keep it closed on the object.
    cmd_id = _move_hand(cmd_client, odom_T_fb * hand_pose_flat_body(p.reach_m, z_start),
                        stand_cmd, seconds=3.0, gripper_open=False)
    if not block_until_arm_arrives(cmd_client, cmd_id, timeout_sec=8):
        raise RuntimeError('Arm could not reach the pre-place pose (out of reach?).')

    # 2. Slow descent with contact detection.
    baseline = _force_baseline(state_client)
    LOG.info('force baseline (hand frame): %s', tuple(round(v, 2) for v in baseline))
    descent_s = max(1.0, (z_start - z_end) / DESCENT_SPEED_MPS)
    cmd_id = _move_hand(cmd_client, odom_T_fb * hand_pose_flat_body(p.reach_m, z_end),
                        stand_cmd, seconds=descent_s, gripper_open=False)
    contact, max_delta = False, 0.0
    deadline = time.time() + descent_s + 2.0
    while time.time() < deadline:
        st = state_client.get_robot_state()
        d = force_delta(st.manipulator_state.estimated_end_effector_force_in_hand, baseline)
        max_delta = max(max_delta, d)
        if d > p.contact_n:
            contact = True
            break
        fb = cmd_client.robot_command_feedback(cmd_id)
        cart = fb.feedback.synchronized_feedback.arm_command_feedback.arm_cartesian_feedback
        if cart.status in (cart.STATUS_TRAJECTORY_COMPLETE, cart.STATUS_TRAJECTORY_STALLED,
                           cart.STATUS_TRAJECTORY_CANCELLED):
            break
        time.sleep(0.05)

    st = state_client.get_robot_state()
    snap = st.kinematic_state.transforms_snapshot
    odom_T_hand_now = frame_helpers.get_a_tform_b(snap, ODOM, frame_helpers.HAND_FRAME_NAME)
    hand_z_fb = (frame_helpers.get_a_tform_b(snap, FLAT_BODY, frame_helpers.HAND_FRAME_NAME).z)
    height_est = hand_z_fb - ground_z - p.object_offset_m
    if contact:
        LOG.info('Contact detected (|dF| = %.1f N) at ~%.3f m above ground.', max_delta, height_est)
    else:
        LOG.warning('No contact detected (max |dF| = %.1f N); releasing at ~%.3f m above ground.',
                    max_delta, height_est)

    # 3. Hold where we are, open (or not), retract straight up, stow.
    _move_hand(cmd_client, odom_T_hand_now, stand_cmd, seconds=0.5,
               gripper_open=True if release else False)
    time.sleep(1.2)
    up = SE3Pose(odom_T_hand_now.x, odom_T_hand_now.y, odom_T_hand_now.z + p.retract_m,
                 odom_T_hand_now.rot)
    cmd_id = _move_hand(cmd_client, up, stand_cmd, seconds=1.5)
    block_until_arm_arrives(cmd_client, cmd_id, timeout_sec=4)

    if release:
        cmd_id = cmd_client.robot_command(RobotCommandBuilder.arm_stow_command(
            build_on_command=RobotCommandBuilder.synchro_stand_command()))
        block_until_arm_arrives(cmd_client, cmd_id, timeout_sec=6)
        cmd_client.robot_command(RobotCommandBuilder.claw_gripper_close_command())
    else:
        cmd_id = cmd_client.robot_command(RobotCommandBuilder.arm_carry_command(
            build_on_command=RobotCommandBuilder.synchro_stand_command()))
        block_until_arm_arrives(cmd_client, cmd_id, timeout_sec=6)

    return {'contact': contact, 'max_force_delta_n': max_delta,
            'height_est_m': height_est, 'released': release}


def safe_stop(robot) -> None:
    """Best-effort: stop motion, keep standing, leave the gripper as it is."""
    try:
        cmd_client, _ = _clients(robot)
        cmd_client.robot_command(RobotCommandBuilder.stop_command())
    except Exception:  # noqa: BLE001
        LOG.exception('safe_stop failed')
