"""Robot-free stand-ins for `--fake` mode and the server tests.

FakeRobotIO implements the RobotIO interface with a synthetic world: flat floor
(z = 0) and a 0.6 x 0.8 m box top at 0.74 m centred 0.8 m ahead of the body.
Motion calls are recorded in `calls` and the hand follows the last command.
"""
from __future__ import annotations

import threading
import time

import numpy as np
from bosdyn.client.math_helpers import Quat, SE3Pose

from arm_studio import scan
from utils import arm

BODY_Z = 0.515          # body origin above ground at stand height 0
SIT_Z = 0.15
BOX_CENTER = (0.8, 0.0)
BOX_SIZE = (0.6, 0.8)          # x (depth), y (width)
BOX_TOP = 0.74
STOW = (0.55, 0.0, 0.45)
READY = (0.75, 0.0, 0.75)
CARRY = (0.65, 0.0, 0.05)      # hand in the body frame after a pick (arm_carry)
WAYPOINTS = {'start': (-1.0, 0.0, 0.0), 'box': (0.0, 0.0, 0.0)}   # fake map: x, y, yaw


def _box_contains(x, y) -> bool:
    return (abs(x - BOX_CENTER[0]) <= BOX_SIZE[0] / 2 and
            abs(y - BOX_CENTER[1]) <= BOX_SIZE[1] / 2)


def _grid(x0, x1, y0, y1, step, z):
    xs, ys = np.meshgrid(np.arange(x0, x1 + 1e-9, step), np.arange(y0, y1 + 1e-9, step))
    return np.column_stack([xs.ravel(), ys.ravel(), np.full(xs.size, z)])


def synthetic_points() -> dict:
    floor = _grid(-3, 3, -3, 3, 0.05, 0.0)
    floor = floor[np.hypot(floor[:, 0], floor[:, 1]) <= 3.0]
    cx, cy = BOX_CENTER
    dx, dy = BOX_SIZE[0] / 2, BOX_SIZE[1] / 2
    top = _grid(cx - dx, cx + dx, cy - dy, cy + dy, 0.02, BOX_TOP)
    near = floor[np.hypot(floor[:, 0], floor[:, 1]) <= 1.5]
    return {'lidar': np.vstack([floor, top]), 'body': np.vstack([near, top]), 'hand': top}


class FakeRobotIO:
    def __init__(self, delay_s: float = 0.0):
        self.delay_s = delay_s
        self.calls: list[tuple[str, dict]] = []
        self.estopped = False
        self.powered_on = False
        self.no_depth = False
        self.jog_error: str | None = None
        self.stop_error: str | None = None          # tests: make stop() raise
        self.gate: threading.Event | None = None     # tests: block move_to_target
        self.move_saw_stop = False                   # move_to_target saw a set stop_event
        self.stow_ok = True                          # tests: make stow() report failure
        self.stowed = True
        self.entered = threading.Event()
        self.gripper_open = False
        self.holding = False
        self.carry_state = 'carriable_and_stowable'
        self.pick_result = {'ok': True, 'reason': None, 'state': 'grasp_succeeded'}
        self.body_z = BODY_Z
        self.body_x = self.body_y = self.body_yaw = 0.0
        self.hand = SE3Pose(*STOW, Quat())
        self.held = None
        self.map_loaded = False
        self.localized = False
        self.box_points_override = None              # tests: what points_in_box returns
        self._lock = threading.Lock()

    # --- test helpers ----------------------------------------------------------

    def set_hand_top_down(self, p, angle_deg=0.0):
        q = arm.orientation_quat(arm.Constraint('top_down', angle_deg), 0.0)
        self.hand = SE3Pose(p[0], p[1], p[2], q)
        self.stowed = False

    def release_gate(self):
        if self.gate is not None:
            self.gate.set()

    def _rec(self, name, **kw):
        with self._lock:
            self.calls.append((name, kw))
        if self.delay_s:
            time.sleep(self.delay_s)

    # --- reads -------------------------------------------------------------------

    def state(self) -> dict:
        body = SE3Pose(self.body_x, self.body_y, self.body_z, Quat.from_yaw(self.body_yaw))
        return {
            'odom_T_body': body, 'odom_T_flat_body': body, 'odom_T_hand': self.hand,
            'ground_z_odom': 0.0,
            'feet_body': [(sx * 0.32, sy * 0.17, -self.body_z) for sx in (1, -1) for sy in (1, -1)],
            'gripper_open_pct': 100.0 if self.gripper_open else 0.0, 'holding': self.holding, 'carry_state': self.carry_state,
            'arm_stowed': self.stowed,
            'force': (0.0, 0.0, 0.0), 'powered_on': self.powered_on,
            'estopped': self.estopped,
            'estop_states': [{'name': 'fake', 'estopped': self.estopped}],
            'battery_pct': 87.0,
        }

    def is_estopped(self) -> bool:
        return self.estopped

    def scan(self, sources):
        pts = synthetic_points()
        chunks, counts = [], {}
        for g in sources:
            p = scan.crop_and_voxel(pts[g], (0.0, 0.0), 0.0)
            counts[g] = len(p)
            chunks.append(p)
        allp = np.vstack(chunks) if chunks else np.zeros((0, 3))
        return scan.crop_and_voxel(allp, (0.0, 0.0), 0.0), counts, {}

    def hand_image(self) -> bytes:
        return self.camera_image('hand')

    def snapshot(self, name) -> tuple[int, bytes]:
        self._shot_id = getattr(self, '_shot_id', 0) + 1
        return self._shot_id, self.camera_image(name)

    def camera_image(self, name) -> bytes:
        import cv2  # lazy
        h, w = (480, 640) if name == 'hand' else (640, 480)    # front cams shown upright
        img = np.full((h, w, 3), 90, np.uint8)
        cv2.rectangle(img, (60, 60), (w - 60, h - 60), (40, 120, 200), -1)
        cv2.putText(img, f'FAKE {name.upper()}', (80, h // 2), cv2.FONT_HERSHEY_SIMPLEX, 1.0,
                    (255, 255, 255), 2)
        return cv2.imencode('.jpg', img)[1].tobytes()

    def point_from_pixel(self, u, v):
        if self.no_depth:
            return None
        x = BOX_CENTER[0] + (240 - v) / 480 * BOX_SIZE[0]
        y = BOX_CENTER[1] + (320 - u) / 640 * BOX_SIZE[1]
        return np.array([x, y, BOX_TOP])

    # --- motion ------------------------------------------------------------------

    def move_to_target(self, p_odom, c, *, body_height, clearance_m, object_offset_m,
                       stop_event=None) -> dict:
        self._rec('move_to_target', p_odom=np.asarray(p_odom, float), c=c,
                  body_height=body_height, clearance_m=clearance_m,
                  object_offset_m=object_offset_m, stop_event=stop_event)
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(10.0)
        bh = arm.CROUCH_BODY_HEIGHT_M if p_odom[2] < arm.CROUCH_BELOW_M else body_height
        if stop_event is not None and stop_event.is_set():
            self.move_saw_stop = True
            return {'ok': False, 'reason': 'stopped', 'body_height': bh}
        q = arm.orientation_quat(c, 0.0)
        hover, final = arm.hover_and_final(np.asarray(p_odom, float), q, clearance_m,
                                           object_offset_m)
        self.hand = SE3Pose(hover[0], hover[1], hover[2], q)
        self.stowed = False
        self.body_z = BODY_Z + bh   # move_to_target stands/crouches first
        return {'ok': True, 'reason': None, 'hover': hover.tolist(), 'final': final.tolist(),
                'body_height': bh}

    def contact_along_axis(self, *, max_travel_m, contact_n, body_height, stop_event) -> dict:
        self._rec('contact_along_axis', max_travel_m=max_travel_m, contact_n=contact_n,
                  body_height=body_height, stop_event=stop_event)
        h = self.hand
        axis = arm.gripper_axis(h.rot)
        travel = max_travel_m
        if axis[2] < -0.9:  # descending: stop at the surface (fingertips ~5 cm past hand)
            surface = BOX_TOP if _box_contains(h.x, h.y) else 0.0
            travel = min(max_travel_m, max(0.0, (h.z - 0.05 - surface) / -axis[2]))
        p = np.array([h.x, h.y, h.z]) + axis * travel
        self.hand = SE3Pose(p[0], p[1], p[2], h.rot)
        contact = travel < max_travel_m - 1e-9
        return {'contact': contact, 'max_force_delta_n': contact_n + 1 if contact else 0.5,
                'travel_m': travel}

    def jog(self, dx, dy, dz, dangle_deg, *, body_height) -> None:
        self._rec('jog', dx=dx, dy=dy, dz=dz, dangle_deg=dangle_deg, body_height=body_height)
        if self.jog_error:
            raise ValueError(self.jog_error)
        new = arm.jog_target(self.hand, 0.0, dx, dy, dz, dangle_deg)
        problem = arm.reach_problem([new.x, new.y, new.z], self.state()['odom_T_body'], 0.0)
        if problem:
            raise ValueError(problem)
        self.hand = new
        self.stowed = False

    def set_gripper(self, open_: bool) -> None:
        self._rec('set_gripper', open_=open_)
        self.gripper_open = open_
        if open_:
            self.holding, self.carry_state = False, 'carriable_and_stowable'
            self.held = None

    def retract(self, dz, *, body_height) -> None:
        self._rec('retract', dz=dz, body_height=body_height)
        h = self.hand
        self.hand = SE3Pose(h.x, h.y, h.z + dz, h.rot)

    def look_down(self, *, body_height, ahead: bool = False) -> bool:
        self._rec('look_down', body_height=body_height, ahead=ahead)
        body = SE3Pose(self.body_x, self.body_y, self.body_z, Quat.from_yaw(self.body_yaw))
        self.hand = arm.look_down_pose(body)
        self.stowed = False
        return True

    def stow(self, *, body_height) -> bool:
        self._rec('stow', body_height=body_height)
        if not self.stow_ok:
            return False
        self.hand = SE3Pose(*STOW, Quat())
        self.gripper_open = False
        self.stowed = True
        return True

    def ready(self, *, body_height) -> bool:
        self._rec('ready', body_height=body_height)
        self.hand = SE3Pose(*READY, Quat())
        self.stowed = False
        return True

    def stand(self, height) -> None:
        self._rec('stand', height=height)
        self.body_z = BODY_Z + height

    def _picked(self, stop_event, on_state=None):
        if on_state:
            on_state('searching_for_grasp')
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(10.0)
        if stop_event is not None and stop_event.is_set():
            return {'ok': False, 'reason': 'stopped', 'state': 'moving_to_grasp'}
        if self.pick_result['ok']:
            self.holding, self.gripper_open, self.stowed = True, False, False
            self.carry_state = 'carriable'        # utils.grasp overrides to carriable
            self.held = {'above_m': 0.08, 'fb_R_hand': Quat.from_pitch(0.8)}
            body = SE3Pose(self.body_x, self.body_y, self.body_z, Quat.from_yaw(self.body_yaw))
            self.hand = body * SE3Pose(*CARRY, Quat())
        return dict(self.pick_result)

    def pick_in_image(self, camera, u, v, mode, *, shot_id=None, stop_event=None,
                      on_state=None) -> dict:
        self._rec('pick_in_image', camera=camera, u=u, v=v, mode=mode, shot_id=shot_id)
        return self._picked(stop_event, on_state)

    def pick_ray(self, start, end, mode, *, stop_event=None, on_state=None) -> dict:
        self._rec('pick_ray', start=np.asarray(start, float), end=np.asarray(end, float),
                  mode=mode)
        return self._picked(stop_event, on_state)

    def walk_to(self, x, y, yaw, *, stop_event=None) -> dict:
        """Teleport the body (and the hand with it) to the goal."""
        self._rec('walk_to', x=x, y=y, yaw=yaw, stop_event=stop_event)
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(10.0)
        if stop_event is not None and stop_event.is_set():
            return {'ok': False, 'reason': 'stopped'}
        old = SE3Pose(self.body_x, self.body_y, self.body_z, Quat.from_yaw(self.body_yaw))
        body_T_hand = old.inverse() * self.hand
        self.body_x, self.body_y, self.body_yaw = x, y, yaw
        self.body_z = BODY_Z
        new = SE3Pose(x, y, self.body_z, Quat.from_yaw(yaw))
        self.hand = new * body_T_hand
        return {'ok': True, 'reason': None}

    def move_held_over(self, p_odom, *, body_height, clearance_m, stop_event=None) -> dict:
        self._rec('move_held_over', p_odom=np.asarray(p_odom, float), clearance_m=clearance_m)
        st = self.state()
        pose = arm.held_over_pose(p_odom, self.held, st['odom_T_flat_body'], clearance_m)
        problem = arm.tilted_reach_problem(pose, st['odom_T_body'], 0.0)
        if problem:
            return {'ok': False, 'reason': problem}
        self.hand, self.stowed = pose, False
        return {'ok': True, 'reason': None, 'body_height': body_height}

    def lower_held(self, *, max_travel_m, contact_n, body_height, stop_event) -> dict:
        self._rec('lower_held', max_travel_m=max_travel_m)
        return {'contact': True, 'travel_m': max_travel_m / 2}

    def back_off(self, dist_m, *, body_height) -> bool:
        self._rec('back_off', dist_m=dist_m)
        return True

    def points_in_box(self, camera, box, *, shot_id=None):
        """The synthetic box (top + the face toward the origin) plus some floor."""
        self._rec('points_in_box', camera=camera, box=box, shot_id=shot_id)
        if self.box_points_override is not None:
            return self.box_points_override
        cx, cy = BOX_CENTER
        dx, dy = BOX_SIZE[0] / 2, BOX_SIZE[1] / 2
        top = _grid(cx - dx, cx + dx, cy - dy, cy + dy, 0.04, BOX_TOP)
        zs, ys = np.meshgrid(np.arange(0.0, BOX_TOP, 0.04), np.arange(cy - dy, cy + dy, 0.04))
        face = np.column_stack([np.full(zs.size, cx - dx), ys.ravel(), zs.ravel()])
        floor = _grid(cx - dx - 0.3, cx - dx, cy - dy, cy + dy, 0.05, 0.0)
        return np.vstack([top, face, floor])

    def load_map(self, graph_dir) -> dict:
        self._rec('load_map', graph_dir=str(graph_dir))
        self.map_loaded = self.localized = True
        return {'waypoints': 3, 'edges': 2, **self.map_status()}

    def map_status(self) -> dict:
        return {'loaded': self.map_loaded, 'waypoints': 3 if self.map_loaded else 0,
                'named': sorted(WAYPOINTS) if self.map_loaded else [],
                'localized': self.localized}

    def odom_T_waypoint(self, waypoint) -> SE3Pose:
        if not self.localized:
            raise RuntimeError('Spot is not localized on the map — Load map at the start')
        x, y, yaw = WAYPOINTS[waypoint]
        return SE3Pose(x, y, 0.0, Quat.from_yaw(yaw))

    def navigate_to(self, waypoint, *, stop_event=None) -> bool:
        """Teleport to the fake waypoint (like walk_to)."""
        self._rec('navigate_to', waypoint=waypoint)
        if waypoint not in WAYPOINTS:
            raise KeyError(f'Waypoint {waypoint!r} not found in uploaded graph.')
        if stop_event is not None and stop_event.is_set():
            return False
        x, y, yaw = WAYPOINTS[waypoint]
        old = SE3Pose(self.body_x, self.body_y, self.body_z, Quat.from_yaw(self.body_yaw))
        body_T_hand = old.inverse() * self.hand
        self.body_x, self.body_y, self.body_yaw = x, y, yaw
        self.hand = SE3Pose(x, y, self.body_z, Quat.from_yaw(yaw)) * body_T_hand
        return True

    def sit(self) -> None:
        self._rec('sit')
        self.body_z = SIT_Z

    def power_on(self) -> None:
        self._rec('power_on')
        self.powered_on = True

    def stop(self) -> None:
        with self._lock:
            self.calls.append(('stop', {}))
        if self.stop_error:
            raise RuntimeError(self.stop_error)


def make_fake_session():
    """A real LiveSession wired to fake lease/e-stop clients (patches keepalive classes)."""
    from utils import live_session as ls
    from utils.tests.fakes import (FakeEstopClient, FakeEstopEndpoint, FakeKeepAlive,
                                   FakeLeaseClient, FakeRobot)
    ls.LeaseKeepAlive = FakeKeepAlive
    ls.EstopKeepAlive = FakeKeepAlive
    ls.EstopEndpoint = FakeEstopEndpoint
    return ls.LiveSession(FakeRobot(), lease_client=FakeLeaseClient(),
                          estop_client=FakeEstopClient())

