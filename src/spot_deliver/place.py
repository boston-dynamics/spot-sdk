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

from utils import arm
from utils.arm import force_delta, ground_z_in_flat_body  # noqa: F401  (re-exported)

LOG = logging.getLogger(__name__)

FLAT_BODY = frame_helpers.GRAV_ALIGNED_BODY_FRAME_NAME
ODOM = frame_helpers.ODOM_FRAME_NAME

# Gripper pointing straight down: +90 deg pitch about y maps hand +x to world -z.
GRIPPER_DOWN = Quat(w=math.cos(math.pi / 4), x=0.0, y=math.sin(math.pi / 4), z=0.0)

FLOOR_BODY_HEIGHT_M = arm.CROUCH_BODY_HEIGHT_M  # crouch so the arm can reach the floor
MIN_HAND_ABOVE_GROUND_M = arm.MIN_HAND_ABOVE_GROUND_M  # hard floor for the hand frame origin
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

def descent_heights(ground_z: float, p: PlaceParams) -> tuple[float, float]:
    """(z_start, z_end) for the hand frame in `flat_body`."""
    nominal = ground_z + p.surface_height_m + p.object_offset_m
    z_start = nominal + p.clearance_m
    z_end = max(nominal - p.overshoot_m, ground_z + MIN_HAND_ABOVE_GROUND_M)
    return z_start, z_end


def hand_pose_flat_body(reach_m: float, z: float) -> SE3Pose:
    return SE3Pose(reach_m, 0.0, z, GRIPPER_DOWN)


# --- Robot-side ---------------------------------------------------------------

def _clients(robot):
    return arm._clients(robot)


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
    body_height = FLOOR_BODY_HEIGHT_M if floor else 0.0
    # Stands at 0.0 (or crouches for low surfaces) regardless of the current height.
    stand_cmd = arm.stand_cmd_for(p.surface_height_m, current_body_height=0.0)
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
    if not arm.move_hand(robot, odom_T_fb * hand_pose_flat_body(p.reach_m, z_start),
                         body_height=body_height, seconds=3.0, gripper_open=False):
        raise RuntimeError('Arm could not reach the pre-place pose (out of reach?).')

    # 2. Slow descent with contact detection.
    res = arm.contact_along_axis(robot, max_travel_m=z_start - z_end, contact_n=p.contact_n,
                                 speed_mps=DESCENT_SPEED_MPS, body_height=body_height)
    contact, max_delta = res['contact'], res['max_force_delta_n']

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
    arm.move_hand(robot, odom_T_hand_now, body_height=body_height, seconds=0.5,
                  gripper_open=True if release else False, wait=False)
    time.sleep(1.2)
    up = SE3Pose(odom_T_hand_now.x, odom_T_hand_now.y, odom_T_hand_now.z + p.retract_m,
                 odom_T_hand_now.rot)
    arm.move_hand(robot, up, body_height=body_height, seconds=1.5)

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
