"""The pick-and-place demo: pick the cup, GraphNav to the box, place on / in front of it,
GraphNav back to the start.

The sequence talks only to the RobotIO interface (so --fake and the tests run it) plus
two callbacks from the server: `detect(camera)` (a fresh frame + YOLO) and
`body_height()` (live stand height). Pure geometry (finding the box in a depth crop,
planning where to stand and place) is separate and unit-tested.

The box position can be taught once (`teach_box`, gripper empty: the hand camera is
blocked by the cup after the grasp) and is then saved beside the map, relative to the
box waypoint; runs use it instead of detecting the box with a cup in hand.

Steps (each shows as the motion detail and in the Log window):
  1. look down, detect "cup", grasp it (Spot's grasp service), carry
     (skipped when Spot is already holding something, so a failed run can be resumed)
  2. GraphNav to the box waypoint
  3. the taught box position, or else detect "box" in the front cameras (then the hand
     camera); depth pixels give the box in 3D: top height, centre, nearest face
  4. walk (odom, short) so the arm can reach the place point
  5. place: hover above the point, lower until contact, open, retract, stow
  6. GraphNav back to the start waypoint (optional)
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Optional

import numpy as np

from arm_studio import detect
from utils import arm

PlaceMode = Literal['box_top', 'floor']

OVERSHOOT_M = 0.05          # place: contact travel = clearance + overshoot
RETRACT_M = 0.15
GRIPPER_SETTLE_S = 1.2      # wait after opening before retracting (as in spot_deliver)

FLOOR_GAP_M = 0.25          # floor place: this far in front of the box face nearest Spot
TOP_INSET_M = 0.15          # box top: this far in from the near edge (or the middle, if closer)
# Body centre to box face: near enough for the tilted arm, far enough that the carried
# object stays clear. Spot stops up to ~7 cm short of the goal (measured).
STAND_FROM_FACE_M = {'box_top': 0.80, 'floor': 1.05}
PLACE_OVERSHOOT_M = 0.08    # lower at most clearance + this
WALK_SKIP_M = 0.10          # already this close to the stand pose: don't walk
NEAR_ENOUGH_M = 0.15        # a blocked approach walk that got this close is fine
ABOVE_GROUND_M = 0.03       # depth points lower than this are floor, not box
MIN_BOX_POINTS = 30
BOX_SHRINK = 0.15           # use the inner part of the detection box (edges hit the floor)
CAMERAS_FOR_BOX = ('frontleft', 'frontright', 'hand')
TEACH_CAMERAS = ('hand', 'frontleft', 'frontright')
BOX_FILE = 'demo_box.json'          # in the map folder


class DemoError(RuntimeError):
    """A step failed in a way the operator can act on; the message says what."""


@dataclass
class DemoParams:
    place: PlaceMode = 'box_top'
    return_to_start: bool = True
    clearance_m: float = 0.10
    contact_n: float = 8.0
    min_conf: float = 0.15
    grip: Optional[str] = None        # let Spot choose (a top-down grasp is wrong for a cup)
    object_name: str = 'cup'
    box_name: str = 'box'
    start_waypoint: str = 'start'
    box_waypoint: str = 'box'


# --- geometry ----------------------------------------------------------------------

def shrink_box(box, frac: float = BOX_SHRINK):
    x1, y1, x2, y2 = box
    dx, dy = (x2 - x1) * frac / 2, (y2 - y1) * frac / 2
    return [x1 + dx, y1 + dy, x2 - dx, y2 - dy]


def box_from_points(pts, ground_z: float, robot_xy) -> dict:
    """The box seen in a depth crop (odom points): top height, top centre, direction from
    the robot, and the distance from the robot to the box face nearest it."""
    pts = np.asarray(pts, float).reshape(-1, 3)
    pts = pts[np.all(np.isfinite(pts), axis=1)]
    pts = pts[pts[:, 2] > ground_z + ABOVE_GROUND_M]
    if len(pts) < MIN_BOX_POINTS:
        raise DemoError(f'too few depth points on the box ({len(pts)}); is it in view and '
                        'within ~3 m?')
    top_z = float(np.percentile(pts[:, 2], 95))
    top = pts[pts[:, 2] > top_z - 0.04]
    cx, cy = (float(v) for v in np.median(top[:, :2], axis=0))
    r = np.asarray(robot_xy, float)
    d = np.array([cx, cy]) - r
    n = float(np.hypot(*d))
    if n < 1e-6:
        raise DemoError('box centre is at the robot; bad depth')
    d /= n
    near = float(np.percentile((pts[:, :2] - r) @ d, 5))
    return {'center': [cx, cy, top_z], 'top_z': top_z, 'height_m': top_z - ground_z,
            'dir': d.tolist(), 'dist': n, 'near_dist': near, 'points': int(len(pts))}


def box_from_saved(center, face, ground_z: float, robot_xy) -> dict:
    """Same shape as box_from_points, from a taught top centre and nearest-face point
    (both odom)."""
    c, f = np.asarray(center, float), np.asarray(face, float)
    r = np.asarray(robot_xy, float)
    d = c[:2] - r
    n = float(np.hypot(*d))
    if n < 1e-6:
        raise DemoError('taught box centre is at the robot')
    d /= n
    return {'center': c.tolist(), 'top_z': float(c[2]), 'height_m': float(c[2]) - ground_z,
            'dir': d.tolist(), 'dist': n, 'near_dist': float((f[:2] - r) @ d), 'points': 0}


def load_box(map_dir) -> Optional[dict]:
    f = Path(map_dir) / BOX_FILE
    return json.loads(f.read_text()) if f.is_file() else None


def save_box(map_dir, box: dict) -> Path:
    f = Path(map_dir) / BOX_FILE
    f.write_text(json.dumps(box, indent=2) + '\n')
    return f


def plan_place(box: dict, mode: PlaceMode, ground_z: float, robot_xy) -> dict:
    """{'target': odom xyz to place at, 'stand': (x, y, yaw) to walk to first}."""
    r = np.asarray(robot_xy, float)
    d = np.asarray(box['dir'], float)
    yaw = math.atan2(d[1], d[0])
    face = r + d * box['near_dist']                   # box face point nearest the robot
    if mode == 'box_top':
        inset = min(TOP_INSET_M, max(0.0, box['dist'] - box['near_dist']))
        target = np.array([*(face + d * inset), box['top_z']])
    elif mode == 'floor':
        target = np.array([*(face - d * FLOOR_GAP_M), ground_z])
    else:
        raise ValueError(f'unknown place mode {mode!r}')
    stand = face - d * STAND_FROM_FACE_M[mode]
    return {'target': target.tolist(), 'stand': (float(stand[0]), float(stand[1]), yaw)}


# --- shared place step (also used by saved "place" tasks) -------------------------------

def place_held(robot, p, c, *, body_height: float, clearance_m: float, object_offset_m: float,
               contact_n: float, stop, settle_s: float = GRIPPER_SETTLE_S,
               live_body_height: Optional[Callable[[], float]] = None) -> dict:
    """Hover over p, lower until contact, open, retract, stow. {'ok', 'reason', 'steps'}."""
    steps = {'move': robot.move_to_target(p, c, body_height=body_height,
                                          clearance_m=clearance_m,
                                          object_offset_m=object_offset_m, stop_event=stop)}
    if not steps['move'].get('ok'):
        return {'ok': False, 'reason': steps['move'].get('reason'), 'steps': steps}
    if stop.is_set():
        return {'ok': False, 'reason': 'stopped', 'steps': steps}
    # Height move just commanded (crouch or kept); live state may still lag it.
    bh = steps['move'].get('body_height')
    if bh is None:
        bh = live_body_height() if live_body_height else body_height
    steps['contact'] = robot.contact_along_axis(
        max_travel_m=clearance_m + OVERSHOOT_M, contact_n=contact_n, body_height=bh,
        stop_event=stop)
    if stop.is_set():
        return {'ok': False, 'reason': 'stopped', 'steps': steps}
    robot.set_gripper(True)
    if stop.wait(settle_s):
        return {'ok': False, 'reason': 'stopped', 'steps': steps}
    robot.retract(RETRACT_M, body_height=bh)
    if stop.is_set():
        return {'ok': False, 'reason': 'stopped', 'steps': steps}
    robot.stow(body_height=bh)
    return {'ok': True, 'reason': None, 'steps': steps}


def place_as_grasped(robot, p, *, body_height: float, clearance_m: float, contact_n: float,
                     stop, settle_s: float = GRIPPER_SETTLE_S) -> dict:
    """Put a picked object down at p with the tilt it was grasped at (so it stays upright):
    over, straight down until contact, open, back out, stow."""
    steps = {'move': robot.move_held_over(p, body_height=body_height, clearance_m=clearance_m,
                                          stop_event=stop)}
    stopped = {'ok': False, 'reason': 'stopped', 'steps': steps}
    if stop.is_set():
        return stopped
    if not steps['move'].get('ok'):
        return {'ok': False, 'reason': steps['move'].get('reason'), 'steps': steps}
    bh = steps['move']['body_height']
    steps['contact'] = robot.lower_held(max_travel_m=clearance_m + PLACE_OVERSHOOT_M,
                                        contact_n=contact_n, body_height=bh, stop_event=stop)
    if stop.is_set():
        return stopped
    robot.set_gripper(True)
    if stop.wait(settle_s):
        return stopped
    robot.back_off(RETRACT_M, body_height=bh)
    if stop.is_set():
        return stopped
    robot.stow(body_height=bh)
    return {'ok': True, 'reason': None, 'steps': steps}


# --- the sequence -------------------------------------------------------------------

def _center(box):
    x1, y1, x2, y2 = box
    return (x1 + x2) / 2, (y1 + y2) / 2


def _has_object(st) -> bool:
    """Holding sensor, or jaws kept apart by something (a light cup may not trip the sensor)."""
    return bool(st.get('holding')) or st.get('gripper_open_pct', 0.0) > 5.0


PICK_TRIES = 2              # one retry: look down again, detect again, grasp again


def pick_object(robot, *, name: Optional[str], camera: str = 'hand', min_conf: float,
                grip: Optional[str], stop, detect_fn, body_height: Callable[[], float],
                stage: Callable[[str], None], log: Callable[[str, str], None],
                tries: int = PICK_TRIES, step: str = '') -> dict:
    """Look down (hand camera), detect, grasp the most confident `name` (any object if
    None), retrying the whole thing once. {'ok', 'reason', 'picked', 'detection'}."""
    what = name or 'object'
    reason = None
    for attempt in range(1, tries + 1):
        again = '' if attempt == 1 else f' (try {attempt}/{tries})'
        if camera == 'hand':
            stage(f'{step}looking down for the {what}{again}')
            if not robot.look_down(body_height=body_height()):
                raise DemoError('arm did not reach the look-down pose')
            if stop.is_set():
                return {'ok': False, 'reason': 'stopped'}
        res = detect_fn(camera)
        best = detect.best_of(res['detections'], name, min_conf)
        if best is None:
            reason = (f'no {what} seen by the {camera} camera above {min_conf:.2f}'
                      + (' — put it ~1 m in front of Spot' if camera == 'hand' else ''))
            if attempt < tries:
                log('warn', f'pick: {reason}; looking again')
                continue
            raise DemoError(reason)
        u, v = _center(best['box'])
        log('info', f"pick: {best['name']} {best['conf']:.2f} at ({u:.0f}, {v:.0f}){again}")
        stage(f"{step}picking the {best['name']}{again}")
        r = robot.pick_in_image(camera, u, v, grip, shot_id=res['shot_id'], stop_event=stop,
                                on_state=lambda st_: stage(f'{step}pick: {st_}{again}'))
        if stop.is_set():
            return {'ok': False, 'reason': 'stopped'}
        if r.get('ok') and _has_object(robot.state()):
            return {'ok': True, 'reason': None, 'picked': best, 'detection': res}
        reason = r.get('reason') if not r.get('ok') else 'grasp reported success but the gripper is empty'
        if attempt < tries:
            log('warn', f'pick: {reason}; trying again')
    raise DemoError(f'pick failed: {reason}')


def _detect_box(robot, p: DemoParams, detect_fn, cameras, *, first_body_hit: bool):
    """(camera, detection, frame) of the most confident box, or DemoError."""
    found = None
    for cam in cameras:
        res = detect_fn(cam)
        best = detect.best_of(res['detections'], p.box_name, p.min_conf)
        if best and (found is None or best['conf'] > found[1]['conf']):
            found = (cam, best, res)
        if first_body_hit and found and cam != 'hand' and found[0] == cam:
            break                     # a body camera sees it: no need to move the hand
    if found is None:
        raise DemoError(f"no {p.box_name} seen by the {', '.join(cameras)} cameras above "
                        f'{p.min_conf:.2f}')
    return found


def _measure_box(robot, found) -> dict:
    cam, best, res = found
    pts = robot.points_in_box(cam, shrink_box(best['box']), shot_id=res['shot_id'])
    st = robot.state()
    body = st['odom_T_body']
    return {**box_from_points(pts, st['ground_z_odom'], (body.x, body.y)),
            'camera': cam, 'conf': best['conf']}


def teach_box(robot, p: DemoParams, *, stop, detect_fn, body_height: Callable[[], float],
              stage: Callable[[str], None], log: Callable[[str, str], None]) -> dict:
    """GraphNav to the box waypoint, look at the box, measure it, return it in the
    waypoint's frame (save with save_box). The gripper must be empty."""
    if robot.state().get('holding'):
        raise DemoError('empty the gripper first: Teach box uses the hand camera')
    stage(f'teach: GraphNav to "{p.box_waypoint}"')
    if not robot.navigate_to(p.box_waypoint, stop_event=stop):
        return {'ok': False, 'reason': 'stopped'}
    stage('teach: looking at the box')
    if not robot.look_down(body_height=body_height(), ahead=True):
        raise DemoError('arm did not reach the look-ahead pose')
    if stop.is_set():
        return {'ok': False, 'reason': 'stopped'}
    box = _measure_box(robot, _detect_box(robot, p, detect_fn, TEACH_CAMERAS,
                                          first_body_hit=False))
    st = robot.state()
    b = st['odom_T_body']
    face = np.array([b.x, b.y]) + np.asarray(box['dir']) * box['near_dist']
    w_T_odom = robot.odom_T_waypoint(p.box_waypoint).inverse()
    saved = {'waypoint': p.box_waypoint,
             'center_w': list(w_T_odom.transform_point(*box['center'])),
             'face_w': list(w_T_odom.transform_point(face[0], face[1], st['ground_z_odom'])),
             'height_m': round(box['height_m'], 3), 'camera': box['camera'],
             'conf': box['conf'], 'taught_at': time.strftime('%Y-%m-%d %H:%M:%S')}
    log('ok', f"teach: {p.box_name} {box['conf']:.2f} in {box['camera']}: top "
              f"{box['height_m']:.2f} m high, {box['dist']:.2f} m away")
    stage('teach: stowing')
    robot.stow(body_height=body_height())
    return {'ok': True, 'reason': None, 'box': saved}


def run(robot, p: DemoParams, *, stop, detect_fn, body_height: Callable[[], float],
        stage: Callable[[str], None], log: Callable[[str, str], None],
        settle_s: float = GRIPPER_SETTLE_S, saved_box: Optional[dict] = None) -> dict:
    out: dict = {'place': p.place}

    def stopped():
        return {**out, 'ok': False, 'reason': 'stopped'}

    # 1. pick the object
    if robot.state().get('holding'):
        if not robot.held:
            raise DemoError('already holding something this app did not pick up, so it cannot '
                            'be put down upright: open the gripper and start again')
        log('info', f'demo: already holding something; skipping the {p.object_name} pick')
    else:
        r = pick_object(robot, name=p.object_name, camera='hand', min_conf=p.min_conf,
                        grip=p.grip, stop=stop, detect_fn=detect_fn, body_height=body_height,
                        stage=stage, log=log, step='1/5 ')
        if stop.is_set():
            return stopped()
        out['picked'] = r['picked']

    # 2. go to the box
    stage(f'2/5 GraphNav to "{p.box_waypoint}"')
    if not robot.navigate_to(p.box_waypoint, stop_event=stop):
        return stopped()

    # 3. where is the box (in 3D)
    st = robot.state()
    body = st['odom_T_body']
    if saved_box:
        stage(f'3/5 using the taught {p.box_name} position')
        t = robot.odom_T_waypoint(saved_box['waypoint'])
        box = box_from_saved(t.transform_point(*saved_box['center_w']),
                             t.transform_point(*saved_box['face_w']),
                             st['ground_z_odom'], (body.x, body.y))
        out['box'] = {**box, 'taught': True}
        log('info', f"demo: taught {p.box_name}: top {box['height_m']:.2f} m high, "
                    f"{box['dist']:.2f} m away")
    else:
        stage(f'3/5 looking for the {p.box_name}')
        box = _measure_box(robot, _detect_box(robot, p, detect_fn, CAMERAS_FOR_BOX,
                                              first_body_hit=True))
        out['box'] = box
        log('info', f"demo: {p.box_name} {box['conf']:.2f} in {box['camera']}: top "
                    f"{box['height_m']:.2f} m high, {box['dist']:.2f} m away "
                    f"({box['points']} depth points)")
        st = robot.state()
        body = st['odom_T_body']

    # 4. walk into reach
    plan = plan_place(box, p.place, st['ground_z_odom'], (body.x, body.y))
    out['target'] = plan['target']
    sx, sy, syaw = plan['stand']
    if math.hypot(sx - body.x, sy - body.y) > WALK_SKIP_M:
        stage('4/5 stepping up to the box')
        w = robot.walk_to(sx, sy, syaw, stop_event=stop)
        if stop.is_set():
            return stopped()
        if not w.get('ok'):
            b = robot.state()['odom_T_body']
            miss = math.hypot(sx - b.x, sy - b.y)
            if miss > NEAR_ENOUGH_M:
                raise DemoError(f"could not step up to the box ({w.get('reason')}; "
                                f'{miss:.2f} m short)')
            log('warn', f'demo: stopped {miss:.2f} m short of the stand pose; placing anyway')

    # 5. place
    where = f'on the {p.box_name}' if p.place == 'box_top' else f'on the floor in front of the {p.box_name}'
    stage(f'5/5 placing {where}')
    r = place_as_grasped(robot, plan['target'], body_height=body_height(),
                         clearance_m=p.clearance_m, contact_n=p.contact_n, stop=stop,
                         settle_s=settle_s)
    out['place_steps'] = r.get('steps')
    if stop.is_set():
        return stopped()
    if not r['ok']:
        raise DemoError(f"place failed: {r['reason']}")
    contact = (r['steps'].get('contact') or {}).get('contact')
    log('ok' if contact else 'warn',
        f'demo: placed {where}' + ('' if contact else ' (no contact felt; released at the end '
                                   'of the descent)'))

    # 6. back to the start
    if p.return_to_start:
        stage(f'GraphNav back to "{p.start_waypoint}"')
        if not robot.navigate_to(p.start_waypoint, stop_event=stop):
            return stopped()
    return {**out, 'ok': True, 'reason': None}
