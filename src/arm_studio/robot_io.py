"""Thin adapter between the arm_studio server and a live Spot.

The server talks only to this interface, so tests and `--fake` swap in
`arm_studio.fake.FakeRobotIO` without touching bosdyn.
"""
from __future__ import annotations

from bosdyn.api import image_pb2, robot_state_pb2
from bosdyn.client import frame_helpers
from bosdyn.client.image import ImageClient, build_image_request
from bosdyn.client.math_helpers import SE3Pose
from bosdyn.client.robot_command import (RobotCommandBuilder, RobotCommandClient,
                                         block_until_arm_arrives)
from bosdyn.client.robot_state import RobotStateClient

from arm_studio import scan
from utils import arm, grasp, walk

HAND_COLOR = 'hand_color_image'

# Cameras offered in the UI: name -> (image source, rotate 90 deg clockwise for display).
# The front body cameras are mounted on their side; rotating makes them upright.
CAMERAS = {
    'hand': (HAND_COLOR, False),
    'frontleft': ('frontleft_fisheye_image', True),
    'frontright': ('frontright_fisheye_image', True),
}


def unrotate_pixel(u, v, raw_rows, rotated: bool):
    """Displayed pixel -> raw image pixel (undo a 90 deg clockwise display rotation)."""
    if not rotated:
        return u, v
    return v, raw_rows - 1 - u


def _decode(r):
    import cv2  # lazy, as in utils.utils
    import numpy as np
    data = np.frombuffer(r.shot.image.data, np.uint8)
    if r.shot.image.format == image_pb2.Image.FORMAT_RAW:
        rows, cols = r.shot.image.rows, r.shot.image.cols
        return data.reshape(rows, cols, -1) if data.size != rows * cols else data.reshape(rows, cols)
    return cv2.imdecode(data, cv2.IMREAD_UNCHANGED)


class RobotIO:
    def __init__(self, robot):
        self.robot = robot
        self._shots = {}          # camera name -> last ImageResponse shown in the UI
        self.cmd = robot.ensure_client(RobotCommandClient.default_service_name)
        self.state_client = robot.ensure_client(RobotStateClient.default_service_name)
        self.image = robot.ensure_client(ImageClient.default_service_name)

    # --- reads ---------------------------------------------------------------

    def state(self) -> dict:
        rs = self.state_client.get_robot_state()
        snap = rs.kinematic_state.transforms_snapshot
        odom_T_fb = frame_helpers.get_a_tform_b(snap, arm.ODOM, arm.FLAT_BODY)
        m = rs.manipulator_state
        f = m.estimated_end_effector_force_in_hand
        estops = [{'name': e.name,
                   'estopped': e.state == robot_state_pb2.EStopState.STATE_ESTOPPED}
                  for e in rs.estop_states]
        return {
            'odom_T_body': frame_helpers.get_a_tform_b(snap, arm.ODOM,
                                                       frame_helpers.BODY_FRAME_NAME),
            'odom_T_flat_body': odom_T_fb,
            'odom_T_hand': frame_helpers.get_a_tform_b(snap, arm.ODOM,
                                                       frame_helpers.HAND_FRAME_NAME),
            # Foot positions in the body frame, in the robot's order (FL, FR, HL, HR).
            'feet_body': [(f.foot_position_rt_body.x, f.foot_position_rt_body.y,
                           f.foot_position_rt_body.z) for f in rs.foot_state],
            'ground_z_odom': odom_T_fb.transform_point(
                0.0, 0.0, arm.ground_z_in_flat_body(rs))[2],
            'gripper_open_pct': m.gripper_open_percentage,
            'holding': m.is_gripper_holding_item,
            # 'not_carriable' | 'carriable' | 'carriable_and_stowable' | 'unknown'
            'carry_state': robot_state_pb2.ManipulatorState.CarryState.Name(m.carry_state)
            .removeprefix('CARRY_STATE_').lower(),
            # Unknown counts as not stowed: an extra stow before sitting is harmless.
            'arm_stowed': m.stow_state == robot_state_pb2.ManipulatorState.STOWSTATE_STOWED,
            'force': (f.x, f.y, f.z),
            'powered_on': rs.power_state.motor_power_state == robot_state_pb2.PowerState.STATE_ON,
            'estopped': any(e['estopped'] for e in estops),
            'estop_states': estops,
            'battery_pct': (rs.battery_states[0].charge_percentage.value
                            if rs.battery_states else None),
        }

    def is_estopped(self) -> bool:
        return bool(self.robot.is_estopped())

    def scan(self, sources):
        st = self.state()
        return scan.grab_scan(self.robot, sources, st['odom_T_body'], st['ground_z_odom'])

    def hand_image(self) -> bytes:
        return self.camera_image('hand')

    def camera_image(self, name) -> bytes:
        """JPEG for the UI (upright); remembers the shot so a click can be grasped."""
        source, rotate = CAMERAS[name]
        r = self.image.get_image([build_image_request(source, quality_percent=75)])[0]
        self._shots[name] = r
        if r.shot.image.format == image_pb2.Image.FORMAT_JPEG and not rotate:
            return r.shot.image.data
        import cv2
        img = _decode(r)
        if rotate:
            img = cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
        ok, buf = cv2.imencode('.jpg', img)
        if not ok:
            raise RuntimeError(f'could not encode {name} image')
        return buf.tobytes()

    def point_from_pixel(self, u, v):
        return scan.point_from_hand_pixel(self.robot, u, v)

    # --- motion --------------------------------------------------------------

    def move_to_target(self, p_odom, c, *, body_height, clearance_m, object_offset_m,
                       stop_event=None) -> dict:
        return arm.move_to_target(self.robot, p_odom, c, body_height=body_height,
                                  clearance_m=clearance_m, object_offset_m=object_offset_m,
                                  stop_event=stop_event)

    def contact_along_axis(self, *, max_travel_m, contact_n, body_height, stop_event) -> dict:
        return arm.contact_along_axis(self.robot, max_travel_m=max_travel_m, contact_n=contact_n,
                                      body_height=body_height, stop_event=stop_event)

    def jog(self, dx, dy, dz, dangle_deg, *, body_height) -> None:
        arm.jog(self.robot, dx, dy, dz, dangle_deg, body_height=body_height)

    def set_gripper(self, open_: bool) -> None:
        arm.set_gripper(self.robot, open_)

    def retract(self, dz, *, body_height) -> None:
        now = self.state()['odom_T_hand']
        up = SE3Pose(now.x, now.y, now.z + dz, now.rot)
        arm.move_hand(self.robot, up, body_height=body_height, seconds=1.5)

    def _arm_named(self, cmd_fn, body_height) -> bool:
        cmd = cmd_fn(build_on_command=RobotCommandBuilder.synchro_stand_command(
            body_height=body_height))
        return bool(block_until_arm_arrives(self.cmd, self.cmd.robot_command(cmd), timeout_sec=6))

    def look_down(self, *, body_height) -> bool:
        pose = arm.look_down_pose(self.state()['odom_T_flat_body'])
        return arm.move_hand(self.robot, pose, body_height=body_height, seconds=2.0)

    def stow(self, *, body_height) -> bool:
        return self._arm_named(RobotCommandBuilder.arm_stow_command, body_height)

    def ready(self, *, body_height) -> bool:
        return self._arm_named(RobotCommandBuilder.arm_ready_command, body_height)

    def stand(self, height) -> None:
        self.cmd.robot_command(RobotCommandBuilder.synchro_stand_command(body_height=height))

    def pick_in_image(self, camera, u, v, mode, *, stop_event=None, on_state=None) -> dict:
        r = self._shots.get(camera)
        if r is None:
            raise ValueError(f'no {camera} image shown yet')
        ru, rv = unrotate_pixel(u, v, r.shot.image.rows, CAMERAS[camera][1])
        return grasp.pick_in_image(self.robot, r, ru, rv, mode, stop_event=stop_event,
                                   on_state=on_state)

    def pick_ray(self, start, end, mode, *, stop_event=None, on_state=None) -> dict:
        return grasp.pick_ray(self.robot, start, end, mode, stop_event=stop_event,
                              on_state=on_state)

    def walk_to(self, x, y, yaw, *, stop_event=None) -> dict:
        return walk.walk_to(self.robot, x, y, yaw, self.state()['odom_T_body'],
                            stop_event=stop_event)

    def sit(self) -> None:
        self.cmd.robot_command(RobotCommandBuilder.synchro_sit_command())

    def power_on(self) -> None:
        self.robot.power_on(timeout_sec=20)

    def stop(self) -> None:
        self.cmd.robot_command(RobotCommandBuilder.stop_command())
