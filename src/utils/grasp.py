"""Pick an object with Spot's own grasp service (ManipulationApi).

Two ways to point at the object:
- pick_in_image: a pixel in a camera image (hand or body camera), as in the SDK's
  arm_grasp example. The image response must be the one the pixel was clicked on
  (its transforms snapshot ties the pixel to the world).
- pick_ray: a ray in odom through the object, used for the 3D ghost object marker.

Spot plans the grasp, walks closer if needed, and closes the gripper. The gripper
can be constrained top-down (gripper +x points down) or sideways (hand z stays up,
matching utils.arm "sideways"). On success the object is declared carriable (Spot
otherwise refuses carry) and the arm goes to carry.
"""
from __future__ import annotations

import threading
import time
from typing import Optional

import numpy as np
from bosdyn.api import geometry_pb2, manipulation_api_pb2 as mpb, robot_state_pb2
from bosdyn.client import frame_helpers
from bosdyn.client.manipulation_api_client import ManipulationApiClient
from bosdyn.client.robot_command import RobotCommandBuilder, RobotCommandClient

ODOM = frame_helpers.ODOM_FRAME_NAME

CONSTRAINT_TOL_RAD = 0.17          # ~10 deg, as in the SDK example
PICK_TIMEOUT_S = 45.0
SEARCH_TIMEOUT_S = 15.0            # give up if Spot is still looking for a grasp after this
POLL_S = 0.25
RAY_ABOVE_M = 0.4                  # top-down ray starts this far above the box top
RAY_BACK_M = 0.6                   # sideways ray starts this far before the box centre
RAY_PAST_M = 0.3                   # ...and ends this far past it

DONE_OK = {mpb.MANIP_STATE_GRASP_SUCCEEDED}
SEARCHING = {mpb.MANIP_STATE_SEARCHING_FOR_GRASP, mpb.MANIP_STATE_ATTEMPTING_RAYCASTING,
             mpb.MANIP_STATE_UNKNOWN,
             # Target at the edge of the view: Spot re-aims and retargets by itself.
             mpb.MANIP_STATE_GRASP_PLANNING_WAITING_DATA_AT_EDGE}
DONE_FAIL = {mpb.MANIP_STATE_GRASP_FAILED, mpb.MANIP_STATE_GRASP_PLANNING_NO_SOLUTION,
             mpb.MANIP_STATE_GRASP_FAILED_TO_RAYCAST_INTO_MAP}


def state_name(s) -> str:
    return mpb.ManipulationFeedbackState.Name(s).replace('MANIP_STATE_', '').lower()


def add_constraint(params: mpb.GraspParams, mode: Optional[str]) -> None:
    """mode: 'top_down', 'sideways', or None (let Spot choose)."""
    params.grasp_params_frame_name = ODOM
    if mode is None:
        return
    if mode == 'top_down':
        on_gripper, in_world = (1, 0, 0), (0, 0, -1)     # gripper axis points down
    elif mode == 'sideways':
        on_gripper, in_world = (0, 0, 1), (0, 0, 1)      # hand z up: gripper level
    else:
        raise ValueError(f'unknown grasp mode {mode!r}')
    c = params.allowable_orientation.add().vector_alignment_with_tolerance
    c.axis_on_gripper_ewrt_gripper.CopyFrom(geometry_pb2.Vec3(x=on_gripper[0], y=on_gripper[1],
                                                              z=on_gripper[2]))
    c.axis_to_align_with_ewrt_frame.CopyFrom(geometry_pb2.Vec3(x=in_world[0], y=in_world[1],
                                                               z=in_world[2]))
    c.threshold_radians = CONSTRAINT_TOL_RAD


def ray_for_box(center, size, mode: str, shoulder_xy) -> tuple[np.ndarray, np.ndarray]:
    """(start, end) in odom for a ghost box (center xyz, size dx dy dz).

    top_down: straight down through the box centre, from above its top.
    sideways / None: horizontal at mid-height, from the arm base side through the centre.
    """
    c = np.asarray(center, float)
    half_h = float(size[2]) / 2
    if mode == 'top_down':
        return c + [0, 0, half_h + RAY_ABOVE_M], c - [0, 0, half_h]
    d = c[:2] - np.asarray(shoulder_xy, float)
    n = float(np.hypot(*d))
    d = d / n if n > 1e-6 else np.array([1.0, 0.0])
    d3 = np.array([d[0], d[1], 0.0])
    return c - d3 * RAY_BACK_M, c + d3 * RAY_PAST_M


def _run(robot, request: mpb.ManipulationApiRequest, stop_event, timeout_s, on_state) -> dict:
    manip = robot.ensure_client(ManipulationApiClient.default_service_name)
    cmd = robot.ensure_client(RobotCommandClient.default_service_name)
    resp = manip.manipulation_api_command(manipulation_api_request=request)
    cmd_id = resp.manipulation_cmd_id
    stop_event = stop_event or threading.Event()
    start = time.time()
    end = start + timeout_s
    last = mpb.MANIP_STATE_UNKNOWN

    def give_up(reason):
        # A grasp left running keeps searching / moving on the robot: cancel it.
        cmd.robot_command(RobotCommandBuilder.stop_command())
        return {'ok': False, 'reason': reason, 'state': state_name(last)}

    while time.time() < end:
        if stop_event.wait(POLL_S):
            return {'ok': False, 'reason': 'stopped', 'state': state_name(last)}
        fb = manip.manipulation_api_feedback_command(
            manipulation_api_feedback_request=mpb.ManipulationApiFeedbackRequest(
                manipulation_cmd_id=cmd_id))
        last = fb.current_state
        if on_state:
            on_state(state_name(last))
        if last in DONE_OK:
            # Spot marks a fresh grasp "not carriable" and then refuses carry / stow.
            # Declare it carriable (not stowable: a held object could hit the body).
            manip.grasp_override_command(grasp_override_request=mpb.ApiGraspOverrideRequest(
                carry_state_override=mpb.ApiGraspedCarryStateOverride(
                    override_request=robot_state_pb2.ManipulatorState.CARRY_STATE_CARRIABLE)))
            cmd.robot_command(RobotCommandBuilder.arm_carry_command())
            return {'ok': True, 'reason': None, 'state': state_name(last)}
        if last in DONE_FAIL:
            return give_up(f'grasp failed: {state_name(last)}')
        if last in SEARCHING and time.time() - start > SEARCH_TIMEOUT_S:
            return give_up(f'Spot found nothing to grasp there in {SEARCH_TIMEOUT_S:.0f} s — '
                           'aim right at the object, get closer, or use gripper "any"')
    return give_up(f'grasp timed out after {timeout_s:.0f} s ({state_name(last)})')


def pick_in_image(robot, image_response, u: float, v: float, mode: Optional[str], *,
                  stop_event=None, timeout_s: float = PICK_TIMEOUT_S, on_state=None) -> dict:
    """Grasp what is at pixel (u, v) of `image_response` (an ImageResponse)."""
    grasp = mpb.PickObjectInImage(
        pixel_xy=geometry_pb2.Vec2(x=float(u), y=float(v)),
        transforms_snapshot_for_camera=image_response.shot.transforms_snapshot,
        frame_name_image_sensor=image_response.shot.frame_name_image_sensor,
        camera_model=image_response.source.pinhole,
        walk_gaze_mode=mpb.PICK_AUTO_WALK_AND_GAZE)
    add_constraint(grasp.grasp_params, mode)
    return _run(robot, mpb.ManipulationApiRequest(pick_object_in_image=grasp), stop_event,
                timeout_s, on_state)


def pick_ray(robot, start, end, mode: Optional[str], *, stop_event=None,
             timeout_s: float = PICK_TIMEOUT_S, on_state=None) -> dict:
    """Grasp the first object Spot finds along the ray start -> end (odom)."""
    grasp = mpb.PickObjectRayInWorld(
        ray_start_rt_frame=geometry_pb2.Vec3(x=float(start[0]), y=float(start[1]),
                                             z=float(start[2])),
        ray_end_rt_frame=geometry_pb2.Vec3(x=float(end[0]), y=float(end[1]), z=float(end[2])),
        frame_name=ODOM)
    add_constraint(grasp.grasp_params, mode)
    return _run(robot, mpb.ManipulationApiRequest(pick_object_ray_in_world=grasp), stop_event,
                timeout_s, on_state)
