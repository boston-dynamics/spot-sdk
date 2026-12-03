"""Thin adapter between the arm_studio server and a live Spot.

The server talks only to this interface, so tests and `--fake` swap in
`arm_studio.fake.FakeRobotIO` without touching bosdyn.
"""
from __future__ import annotations

import math

import numpy as np

from bosdyn.api import image_pb2, robot_state_pb2
from bosdyn.client import frame_helpers
from bosdyn.client.image import ImageClient, build_image_request
from bosdyn.client.math_helpers import SE3Pose
from bosdyn.client.robot_command import (RobotCommandBuilder, RobotCommandClient,
                                         block_until_arm_arrives)
from bosdyn.client.robot_state import RobotStateClient

from arm_studio import scan
from utils import arm, grasp, utils, walk

HAND_COLOR = 'hand_color_image'
MAX_SHOTS = 30            # camera shots kept per camera for picking by shot id

# Cameras offered in the UI: name -> (image source, rotate 90 deg clockwise for display).
# The front body cameras are mounted on their side; rotating makes them upright.
CAMERAS = {
    'hand': (HAND_COLOR, False),
    'frontleft': ('frontleft_fisheye_image', True),
    'frontright': ('frontright_fisheye_image', True),
}


# Depth aligned pixel-for-pixel with each camera's image (for "where is this box in 3D").
DEPTH_FOR = {
    'hand': 'hand_depth_in_hand_color_frame',
    'frontleft': 'frontleft_depth_in_visual_frame',
    'frontright': 'frontright_depth_in_visual_frame',
}
DEPTH_RANGE_M = (0.15, 4.0)


def depth_crop_points(depth_m, u0, v0, u1, v1, fx, fy, cx, cy):
    """Camera-frame xyz of every valid depth pixel in [u0, u1) x [v0, v1)."""
    h, w = depth_m.shape[:2]
    u0, u1 = max(0, int(u0)), min(w, int(math.ceil(u1)))
    v0, v1 = max(0, int(v0)), min(h, int(math.ceil(v1)))
    if u1 <= u0 or v1 <= v0:
        return np.zeros((0, 3))
    z = depth_m[v0:v1, u0:u1]
    vv, uu = np.mgrid[v0:v1, u0:u1]
    ok = np.isfinite(z) & (z > DEPTH_RANGE_M[0]) & (z < DEPTH_RANGE_M[1])
    z, uu, vv = z[ok], uu[ok], vv[ok]
    return np.column_stack([(uu - cx) * z / fx, (vv - cy) * z / fy, z])


def graph_tform(graph, from_id: str, to_id: str) -> SE3Pose:
    """from_waypoint_T_to_waypoint by chaining edge transforms through the map graph."""
    from collections import deque
    adj = {}
    for e in graph.edges:
        t = SE3Pose.from_proto(e.from_tform_to)
        adj.setdefault(e.id.from_waypoint, []).append((e.id.to_waypoint, t))
        adj.setdefault(e.id.to_waypoint, []).append((e.id.from_waypoint, t.inverse()))
    seen = {from_id: SE3Pose.from_identity()}
    todo = deque([from_id])
    while todo:
        a = todo.popleft()
        if a == to_id:
            return seen[a]
        for b, t in adj.get(a, []):
            if b not in seen:
                seen[b] = seen[a] * t
                todo.append(b)
    raise RuntimeError(f'no path in the map from {from_id} to {to_id}')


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
        self._by_id = {}          # shot id -> (camera, ImageResponse), the last few
        self._next_id = 0
        self.held = None          # how the object was grasped (see _watch_grasp)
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
        return self.snapshot(name)[1]

    def snapshot(self, name) -> tuple[int, bytes]:
        """(shot id, JPEG for the UI, upright). The shot is kept so a click or a
        detection on exactly this frame can be grasped."""
        source, rotate = CAMERAS[name]
        r = self.image.get_image([build_image_request(source, quality_percent=75)])[0]
        self._shots[name] = r
        self._next_id += 1
        shot_id = self._next_id
        self._by_id[shot_id] = (name, r)
        # Per camera: the other cameras streaming must not push out a frozen detection frame.
        mine = [k for k, (cam, _) in self._by_id.items() if cam == name]
        for old in mine[:-MAX_SHOTS]:
            del self._by_id[old]
        return shot_id, self._jpeg(name, r, rotate)

    def _jpeg(self, name, r, rotate) -> bytes:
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

    def _watch_grasp(self, on_state):
        """Wrap on_state to remember the hand's tilt and height above the floor while the
        gripper closes (lowest seen), so the object can be put down upright. Assumes the
        object stood on the floor."""
        self.held = None

        def watch(name):
            if name in ('grasping_object', 'grasp_succeeded'):
                st = self.state()
                hand = st['odom_T_hand']
                above = hand.z - st['ground_z_odom']
                if self.held is None or above < self.held['above_m']:
                    self.held = {'above_m': above,
                                 'fb_R_hand': (st['odom_T_flat_body'].inverse() * hand).rot}
            if on_state:
                on_state(name)
        return watch

    def move_held_over(self, p_odom, *, body_height, clearance_m, stop_event=None) -> dict:
        return arm.move_held_over(self.robot, p_odom, self.held, body_height=body_height,
                                  clearance_m=clearance_m, stop_event=stop_event)

    def lower_held(self, *, max_travel_m, contact_n, body_height, stop_event) -> dict:
        return arm.contact_along_axis(self.robot, max_travel_m=max_travel_m, contact_n=contact_n,
                                      body_height=body_height, stop_event=stop_event,
                                      direction=(0.0, 0.0, -1.0))

    def back_off(self, dist_m, *, body_height) -> bool:
        """Back the open gripper out along its own axis (up, for a top-down grasp)."""
        h = self.state()['odom_T_hand']
        a = arm.gripper_axis(h.rot)
        return arm.move_hand(self.robot, SE3Pose(h.x - a[0] * dist_m, h.y - a[1] * dist_m,
                                                 h.z - a[2] * dist_m, h.rot),
                             body_height=body_height, seconds=1.5)

    def set_gripper(self, open_: bool) -> None:
        if open_:
            self.held = None
        arm.set_gripper(self.robot, open_)

    def retract(self, dz, *, body_height) -> None:
        now = self.state()['odom_T_hand']
        up = SE3Pose(now.x, now.y, now.z + dz, now.rot)
        arm.move_hand(self.robot, up, body_height=body_height, seconds=1.5)

    def _arm_named(self, cmd_fn, body_height) -> bool:
        cmd = cmd_fn(build_on_command=RobotCommandBuilder.synchro_stand_command(
            body_height=body_height))
        return bool(block_until_arm_arrives(self.cmd, self.cmd.robot_command(cmd), timeout_sec=6))

    def look_down(self, *, body_height, ahead: bool = False) -> bool:
        fb = self.state()['odom_T_flat_body']
        pose = (arm.look_down_pose(fb, arm.LOOK_AHEAD_HAND_M, arm.LOOK_AHEAD_PITCH_DEG)
                if ahead else arm.look_down_pose(fb))
        return arm.move_hand(self.robot, pose, body_height=body_height, seconds=2.0)

    def stow(self, *, body_height) -> bool:
        return self._arm_named(RobotCommandBuilder.arm_stow_command, body_height)

    def ready(self, *, body_height) -> bool:
        return self._arm_named(RobotCommandBuilder.arm_ready_command, body_height)

    def stand(self, height) -> None:
        self.cmd.robot_command(RobotCommandBuilder.synchro_stand_command(body_height=height))

    def pick_in_image(self, camera, u, v, mode, *, shot_id=None, stop_event=None,
                      on_state=None) -> dict:
        if shot_id is not None:
            cam, r = self._by_id.get(shot_id, (None, None))
            if r is None or cam != camera:
                raise ValueError(f'shot {shot_id} is too old or not from the {camera} camera')
        else:
            r = self._shots.get(camera)
        if r is None:
            raise ValueError(f'no {camera} image shown yet')
        ru, rv = unrotate_pixel(u, v, r.shot.image.rows, CAMERAS[camera][1])
        return grasp.pick_in_image(self.robot, r, ru, rv, mode, stop_event=stop_event,
                                   on_state=self._watch_grasp(on_state))

    def pick_ray(self, start, end, mode, *, stop_event=None, on_state=None) -> dict:
        return grasp.pick_ray(self.robot, start, end, mode, stop_event=stop_event,
                              on_state=self._watch_grasp(on_state))

    def points_in_box(self, camera, box, *, shot_id=None) -> np.ndarray:
        """Odom points from the camera's aligned depth inside a box of the displayed
        (upright) image. Depth is grabbed now: the robot is standing still."""
        cam_r = self._by_id.get(shot_id, (None, None))[1]
        if cam_r is None:
            cam_r = self._shots.get(camera)
        if cam_r is None:
            raise ValueError(f'no {camera} image shown yet')
        rows, cols = cam_r.shot.image.rows, cam_r.shot.image.cols
        rotate = CAMERAS[camera][1]
        x1, y1, x2, y2 = box
        corners = [unrotate_pixel(u, v, rows, rotate) for u, v in ((x1, y1), (x2, y2))]
        u0, u1 = sorted(c[0] for c in corners)
        v0, v1 = sorted(c[1] for c in corners)
        d = self.image.get_image_from_sources([DEPTH_FOR[camera]])[0]
        depth = scan._depth_image_data_to_numpy(d).astype(np.float64) / d.source.depth_scale
        sx, sy = depth.shape[1] / cols, depth.shape[0] / rows
        intr = d.source.pinhole.intrinsics
        pts = depth_crop_points(depth, u0 * sx, v0 * sy, u1 * sx, v1 * sy,
                                intr.focal_length.x, intr.focal_length.y,
                                intr.principal_point.x, intr.principal_point.y)
        if not len(pts):
            return pts
        return scan._to_odom(pts, d.shot.transforms_snapshot, d.shot.frame_name_image_sensor)

    # --- GraphNav ------------------------------------------------------------------

    def load_map(self, graph_dir) -> dict:
        """Upload a recorded map and localize on the nearest fiducial in view."""
        info = utils.upload_graph_from_disk(self.robot, graph_dir)
        utils.localize_fiducial_nearest(self.robot)
        return {**info, **self.map_status()}

    def map_status(self) -> dict:
        from bosdyn.client.graph_nav import GraphNavClient
        gn = self.robot.ensure_client(GraphNavClient.default_service_name)
        graph = gn.download_graph()
        names = sorted({w.annotations.name for w in graph.waypoints}) if graph else []
        loc = gn.get_localization_state().localization
        return {'loaded': bool(graph and graph.waypoints),
                'waypoints': len(graph.waypoints) if graph else 0,
                'named': [n for n in names if n and not n.startswith('waypoint_')],
                'localized': bool(loc.waypoint_id)}

    def odom_T_waypoint(self, waypoint) -> SE3Pose:
        """Where a map waypoint (name or id) is in odom now, via GraphNav localization."""
        from bosdyn.client.graph_nav import GraphNavClient
        gn = self.robot.ensure_client(GraphNavClient.default_service_name)
        graph = gn.download_graph()
        target = next((w.id for w in graph.waypoints
                       if waypoint in (w.id, w.annotations.name)), None) if graph else None
        if target is None:
            raise KeyError(f'waypoint {waypoint!r} is not in the loaded map')
        loc = gn.get_localization_state().localization
        if not loc.waypoint_id:
            raise RuntimeError('Spot is not localized on the map — Load map at the start')
        loc_T_body = SE3Pose.from_proto(loc.waypoint_tform_body)
        odom_T_body = self.state()['odom_T_body']
        return odom_T_body * loc_T_body.inverse() * graph_tform(graph, loc.waypoint_id, target)

    def navigate_to(self, waypoint, *, stop_event=None) -> bool:
        return utils.navigate_to_waypoint(self.robot, waypoint, stop_event=stop_event)

    def walk_to(self, x, y, yaw, *, stop_event=None) -> dict:
        return walk.walk_to(self.robot, x, y, yaw, self.state()['odom_T_body'],
                            stop_event=stop_event)

    def sit(self) -> None:
        self.cmd.robot_command(RobotCommandBuilder.synchro_sit_command())

    def power_on(self) -> None:
        self.robot.power_on(timeout_sec=20)

    def stop(self) -> None:
        self.cmd.robot_command(RobotCommandBuilder.stop_command())
