"""arm_studio: live arm workspace for Spot (FastAPI backend).

Observe by default (reads only). Motion endpoints need Control: the browser tab
that took control sends its token in the X-Control-Token header. One motion runs
at a time in a background worker; POST /api/stop is always allowed.

    PYTHONPATH=src python -m arm_studio.server SPOT_IP [--host 127.0.0.1] [--port 8090]
    PYTHONPATH=src python -m arm_studio.server --fake      # no robot, synthetic world
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import threading
import time
from pathlib import Path
from typing import Optional

import numpy as np
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from arm_studio import demo, detect, scan, tasks
from arm_studio.events import EventLog
from arm_studio.api_models import (AutoPickReq, CaptureReq, ClassesReq, ConstraintIn, ContactReq,
                                   DemoReq, DetectReq, GripperReq, JogReq, LoadMapReq,
                                   MoveReq, PickBoxReq, PickPixelReq, PixelReq, StandReq,
                                   TakeReq, WalkReq)
from arm_studio.motion import Busy, MotionRunner, Stopped
from utils import arm, grasp, walk
from utils.live_session import ControlError

LOG = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / 'static'
CAMERA_NAMES = ('hand', 'frontleft', 'frontright')   # robot_io.CAMERAS keys
TOKEN_HEADER = 'X-Control-Token'
GRIPPER_SETTLE_S = demo.GRIPPER_SETTLE_S   # wait after opening before retracting
DEFAULT_MAP_DIR = 'recorded_graphs/demo'
SHOULDER_X_M = 0.29         # arm base ahead of the body origin (sideways auto-heading)
NOMINAL_BODY_ABOVE_GROUND_M = 0.515   # measured: 0.515 at stand height 0, 0.364 at -0.15
SITTING_BELOW_M = 0.30      # body origin lower than this above ground -> sitting
BODY_HEIGHT_MIN, BODY_HEIGHT_MAX = -0.2, 0.2   # same range as StandReq (lower reads as sitting)


# --- helpers --------------------------------------------------------------------

class NoCacheStatic(StaticFiles):
    """Static files the browser must re-check on every load, so a reload always runs the
    current UI (a cached app.js / scene3d.js from an older version breaks the page)."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers['Cache-Control'] = 'no-cache'
        return resp


def _pose(p) -> dict:
    return {'x': p.x, 'y': p.y, 'z': p.z, 'qw': p.rot.w, 'qx': p.rot.x, 'qy': p.rot.y,
            'qz': p.rot.z, 'yaw': p.rot.to_yaw()}


def infer_constraint(q, body_yaw) -> tuple[str, float, Optional[str]]:
    """(mode, angle_deg, warning): orientation class, or the nearest of the two if 'other'."""
    mode, angle = arm.classify_orientation(q, body_yaw)
    if mode != 'other':
        return mode, angle, None
    m = q.to_matrix()
    axis = m[:, 0]
    if axis[2] < -math.sin(math.radians(45)):
        mode, v = 'top_down', m[:, 1]
    else:
        mode, v = 'sideways', axis
    angle = arm._wrap_deg(math.degrees(math.atan2(v[1], v[0]) - body_yaw))
    return mode, angle, f'hand orientation is neither top_down nor sideways; using {mode}'


def resolve_constraint(c: ConstraintIn, p_odom, odom_T_body) -> arm.Constraint:
    if c.angle_deg is not None:
        return arm.Constraint(c.mode, c.angle_deg)
    if c.mode == 'top_down':
        return arm.Constraint('top_down', 0.0)
    yaw = odom_T_body.rot.to_yaw()
    sx = odom_T_body.x + SHOULDER_X_M * math.cos(yaw)
    sy = odom_T_body.y + SHOULDER_X_M * math.sin(yaw)
    heading = math.atan2(p_odom[1] - sy, p_odom[0] - sx)
    return arm.Constraint('sideways', arm._wrap_deg(math.degrees(heading - yaw)))


def body_height_from_state(st) -> tuple[float, bool]:
    """(stand body_height to build arm commands on, sitting) from live body z above ground."""
    above = st['odom_T_body'].z - st['ground_z_odom']
    h = min(BODY_HEIGHT_MAX, max(BODY_HEIGHT_MIN, above - NOMINAL_BODY_ABOVE_GROUND_M))
    return h, above < SITTING_BELOW_M


# --- app ------------------------------------------------------------------------

def create_app(session, robot, tasks_path: str, detector=None,
               map_dir: str = DEFAULT_MAP_DIR) -> FastAPI:
    """`session`: utils.live_session.LiveSession; `robot`: RobotIO or FakeRobotIO;
    `detector`: detect.Detector (default, loads YOLO on first use) or FakeDetector."""
    app = FastAPI(title='arm_studio')
    app.state.detector = detector or detect.Detector()
    shot_jpegs: dict[int, bytes] = {}           # recent detection frames, by shot id
    events = EventLog()
    app.state.events = events
    motion = MotionRunner(log=events.add)
    app.state.motion = motion

    @app.exception_handler(HTTPException)
    async def log_refusals(request: Request, exc: HTTPException):
        # Every refused or failed action shows up in the Log window with its reason
        # (reads are not logged: a failing state poll would flood it).
        if request.method != 'GET':
            name = request.url.path.removeprefix('/api/')
            events.add('error' if exc.status_code >= 500 else 'warn', f'{name}: {exc.detail}')
        return await http_exception_handler(request, exc)

    @app.get('/api/log')
    def get_log(after: int = 0):
        return {'events': events.since(after), 'last': events.last_id}
    app.state.session = session
    app.state.force_baseline = (0.0, 0.0, 0.0)
    tasks_lock = threading.Lock()

    def _state() -> dict:
        try:
            return robot.state()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'robot state failed: {type(e).__name__}: {e}') from e

    def _gate(request: Request) -> int:
        """409 unless this tab controls an un-e-stopped, idle robot. Returns the STOP
        sequence read *before* the checks, for _start/_sync to compare at claim time."""
        seq = motion.stop_seq
        try:
            session.require_control(request.headers.get(TOKEN_HEADER))
        except ControlError as e:
            raise HTTPException(409, str(e)) from e
        try:
            estopped = robot.is_estopped()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'e-stop check failed: {e}') from e
        if estopped:
            raise HTTPException(409, 'robot is e-stopped')
        if motion.busy():
            raise HTTPException(409, f"motion {motion.status['name']!r} is running")
        return seq

    def _baseline():
        try:
            app.state.force_baseline = tuple(robot.state()['force'])
        except Exception:  # noqa: BLE001
            LOG.warning('force baseline read failed', exc_info=True)

    def _start(name, fn, seq):
        _baseline()
        try:
            motion.start(name, fn, seq=seq)
        except (Busy, Stopped) as e:
            raise HTTPException(409, str(e)) from e
        return {'ok': True, 'motion': name}

    def _sync(name, fn, seq):
        try:
            motion.run_sync(name, fn, seq=seq)
        except (Busy, Stopped) as e:
            raise HTTPException(409, str(e)) from e
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'{name} failed: {type(e).__name__}: {e}') from e
        return {'ok': True}

    def _arm_ready(request: Request) -> tuple[dict, float, int]:
        """Gate an arm motion; 409 if sitting. Returns (state, live body_height, stop seq)."""
        seq = _gate(request)
        st = _state()
        h, sitting = body_height_from_state(st)
        if sitting:
            raise HTTPException(409, 'robot is sitting — stand first')
        return st, h, seq

    def _reach_check(p, st, what='target'):
        problem = arm.reach_problem(p, st['odom_T_body'], st['ground_z_odom'])
        if problem:
            raise HTTPException(422, problem if what == 'target' else f'{what}: {problem}')

    # --- reads ---------------------------------------------------------------------

    @app.get('/api/state')
    def get_state(request: Request):
        st = _state()
        try:
            session.require_control(request.headers.get(TOKEN_HEADER))
            you_control = True
        except ControlError:
            you_control = False
        body, hand, fb = st['odom_T_body'], st['odom_T_hand'], st['odom_T_flat_body']
        ground = st['ground_z_odom']
        yaw = body.rot.to_yaw()
        mode, angle = arm.classify_orientation(hand.rot, yaw)
        rel = tasks.from_odom([hand.x, hand.y, hand.z], fb, ground)
        f = st['force']
        b = app.state.force_baseline
        bh, sitting = body_height_from_state(st)
        return {
            **session.status(), 'you_control': you_control,
            'estopped': st['estopped'], 'estop_states': st['estop_states'],
            'powered_on': st['powered_on'], 'battery_pct': st['battery_pct'],
            'odom_T_body': _pose(body), 'ground_z_odom': ground,
            'feet_body': [list(f) for f in st.get('feet_body', [])],
            'body_height': bh, 'sitting': sitting,
            'hand': {'odom': _pose(hand), 'height_m': rel.height_m, 'forward_m': rel.forward_m,
                     'left_m': rel.left_m, 'orientation': mode, 'angle_deg': angle},
            'gripper_open_pct': st['gripper_open_pct'], 'holding': st['holding'],
            'force': {'x': f[0], 'y': f[1], 'z': f[2],
                      'delta': math.sqrt(sum((f[i] - b[i]) ** 2 for i in range(3)))},
            'motion': dict(motion.status),
            'log_last': events.last_id,
        }

    @app.get('/api/scan')
    def get_scan(sources: str = 'lidar,body,hand'):
        groups = [s.strip() for s in sources.split(',') if s.strip()]
        bad = [g for g in groups if g not in scan.SOURCES]
        if bad or not groups:
            raise HTTPException(422, f'unknown sources {bad}; expected {sorted(scan.SOURCES)}')
        try:
            pts, counts, errors = robot.scan(groups)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'scan failed: {type(e).__name__}: {e}') from e
        return Response(np.asarray(pts, dtype='<f4').tobytes(),
                        media_type='application/octet-stream',
                        headers={'X-Counts': json.dumps(counts), 'X-Errors': json.dumps(errors)})

    @app.get('/api/hand_image')
    def get_hand_image():
        try:
            data = robot.hand_image()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'hand image failed: {type(e).__name__}: {e}') from e
        return Response(data, media_type='image/jpeg', headers={'Cache-Control': 'no-store'})

    @app.get('/api/camera/{name}')
    def get_camera(name: str):
        if name not in CAMERA_NAMES:
            raise HTTPException(404, f'unknown camera {name!r}; expected {sorted(CAMERA_NAMES)}')
        try:
            data = robot.camera_image(name)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'{name} image failed: {type(e).__name__}: {e}') from e
        return Response(data, media_type='image/jpeg', headers={'Cache-Control': 'no-store'})

    @app.post('/api/target/from_pixel')
    def post_from_pixel(req: PixelReq):
        try:
            p = robot.point_from_pixel(req.u, req.v)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'depth lookup failed: {type(e).__name__}: {e}') from e
        if p is None:
            raise HTTPException(422, 'no depth at that pixel')
        return {'p_odom': [float(v) for v in p]}

    # --- control -------------------------------------------------------------------

    @app.post('/api/control/take')
    def post_take(req: TakeReq):
        try:
            token = session.take_control(own_estop=req.own_estop, force=req.force)
            events.add('info', 'control taken' + (' (this app is the e-stop)' if req.own_estop else '')
                       + (' from another tab' if req.force else ''))
            return {'token': token}
        except ControlError as e:
            raise HTTPException(409, str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'take control failed: {type(e).__name__}: {e}') from e

    @app.post('/api/control/release')
    def post_release(request: Request):
        try:
            session.require_control(request.headers.get(TOKEN_HEADER))
        except ControlError as e:
            raise HTTPException(409, str(e)) from e
        busy = motion.busy()
        motion.request_stop()       # also refuses a motion gated just before the release
        if busy:
            try:
                robot.stop()
            except Exception:  # noqa: BLE001 -- releasing the lease matters more
                LOG.exception('stop before release failed')
        try:
            session.release(request.headers.get(TOKEN_HEADER))
        except ControlError as e:
            raise HTTPException(409, str(e)) from e
        events.add('info', 'control released (lease returned)')
        return {'ok': True}

    @app.post('/api/stop')
    def post_stop():
        motion.request_stop()
        events.add('warn', 'STOP pressed')
        if session.mode != 'control':
            # No lease: a robot_command would fail. The tablet holds the lease and the stop.
            return {'ok': True, 'note': 'not in control — use the tablet to stop'}
        try:
            robot.stop()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'stop failed: {type(e).__name__}: {e}') from e
        return {'ok': True}

    def _estop(action: str, request: Request):
        """settle/cut need only that this app is the e-stop (it may be the only one, e.g.
        after Release or a lost lease); allow also needs the control token."""
        try:
            if action == 'allow':
                session.require_control(request.headers.get(TOKEN_HEADER))
            elif session.own_estop:
                motion.request_stop()   # the cut ends any motion; don't let it continue
            session.estop_action(action)
            events.add('warn' if action != 'allow' else 'info', f'e-stop: {action}')
        except ControlError as e:
            raise HTTPException(409, str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'estop {action} failed: {type(e).__name__}: {e}') from e
        return {'ok': True}

    @app.post('/api/estop/settle')
    def post_estop_settle(request: Request):
        return _estop('settle', request)

    @app.post('/api/estop/cut')
    def post_estop_cut(request: Request):
        return _estop('cut', request)

    @app.post('/api/estop/allow')
    def post_estop_allow(request: Request):
        return _estop('allow', request)

    # --- motion --------------------------------------------------------------------

    @app.post('/api/arm/move')
    def post_move(req: MoveReq, request: Request):
        st, bh, seq = _arm_ready(request)
        p = np.asarray(req.target, dtype=float)
        _reach_check(p, st)
        c = resolve_constraint(req.constraint, p, st['odom_T_body'])
        return _start('move', lambda stop: robot.move_to_target(
            p, c, body_height=bh, clearance_m=req.clearance_m,
            object_offset_m=req.object_offset_m, stop_event=stop), seq)

    @app.post('/api/arm/contact')
    def post_contact(req: ContactReq, request: Request):
        st, bh, seq = _arm_ready(request)
        hand = st['odom_T_hand']
        mode, _ = arm.classify_orientation(hand.rot, st['odom_T_body'].rot.to_yaw())
        if mode == 'other':
            raise HTTPException(422, 'hand orientation is neither top_down nor sideways; '
                                     'Move to a target first')
        end = arm.contact_end_point([hand.x, hand.y, hand.z], arm.gripper_axis(hand.rot),
                                    req.max_travel_m, st['ground_z_odom'])
        _reach_check(end, st, what='contact end point')
        return _start('contact', lambda stop: robot.contact_along_axis(
            max_travel_m=req.max_travel_m, contact_n=req.contact_n,
            body_height=bh, stop_event=stop), seq)

    @app.post('/api/arm/jog')
    def post_jog(req: JogReq, request: Request):
        _, bh, seq = _arm_ready(request)
        return _sync('jog', lambda stop: robot.jog(req.dx, req.dy, req.dz, req.dangle_deg,
                                                   body_height=bh), seq)

    @app.post('/api/gripper')
    def post_gripper(req: GripperReq, request: Request):
        _, _, seq = _arm_ready(request)
        return _sync('gripper', lambda stop: robot.set_gripper(req.open), seq)

    def _stow_block(st) -> Optional[str]:
        """Spot refuses to stow while holding an object it has not been told is stowable."""
        if st.get('holding') and st.get('carry_state') != 'carriable_and_stowable':
            return ("Spot won't stow while holding an object — Open the gripper first "
                    '(hold the object if it is real)')
        return None

    def _arrived(ok, what):
        return {'ok': bool(ok), 'reason': None if ok else f'arm did not reach the {what} pose'}

    @app.post('/api/arm/stow')
    def post_stow(request: Request):
        st, bh, seq = _arm_ready(request)
        why = _stow_block(st)
        if why:
            raise HTTPException(409, why)
        return _start('stow', lambda stop: _arrived(robot.stow(body_height=bh), 'stowed'), seq)

    @app.post('/api/arm/look_down')
    def post_look_down(request: Request):
        _, bh, seq = _arm_ready(request)

        return _start('look_down', lambda stop: _arrived(robot.look_down(body_height=bh),
                                                          'look-down'), seq)

    @app.post('/api/arm/ready')
    def post_ready(request: Request):
        _, bh, seq = _arm_ready(request)
        return _start('ready', lambda stop: _arrived(robot.ready(body_height=bh), 'ready'), seq)

    @app.post('/api/body/stand')
    def post_stand(req: StandReq, request: Request):
        seq = _gate(request)
        return _start('stand', lambda stop: robot.stand(req.height), seq)

    def _body_ready(request: Request) -> tuple[dict, int]:
        """Gate a walk / pick: control, idle, motors on, standing."""
        seq = _gate(request)
        st = _state()
        if not st['powered_on']:
            raise HTTPException(409, 'motors are off — Power on first')
        if body_height_from_state(st)[1]:
            raise HTTPException(409, 'robot is sitting — stand first')
        return st, seq

    @app.post('/api/pick/pixel')
    def post_pick_pixel(req: PickPixelReq, request: Request):
        _, seq = _body_ready(request)
        return _start('pick', lambda stop: robot.pick_in_image(
            req.camera, req.u, req.v, req.mode, shot_id=req.shot_id, stop_event=stop,
            on_state=motion.set_detail), seq)

    # --- detection -------------------------------------------------------------------

    def _detect(camera: str, log: bool = True) -> dict:
        try:
            shot_id, jpeg = robot.snapshot(camera)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'{camera} image failed: {type(e).__name__}: {e}') from e
        img = detect.decode_jpeg(jpeg)
        t0 = time.time()
        try:
            dets = app.state.detector.detect(img)
        except detect.DetectorUnavailable as e:
            raise HTTPException(503, str(e)) from e
        ms = (time.time() - t0) * 1000
        shot_jpegs[shot_id] = jpeg
        while len(shot_jpegs) > 30:          # the last 30 detection frames (~2 s of live)
            del shot_jpegs[next(iter(shot_jpegs))]
        if log:
            summary = ', '.join(f"{d['name']} {d['conf']:.2f}" for d in dets[:6]) or 'nothing'
            events.add('info', f'detect {camera}: {summary} ({ms:.0f} ms)')
        h, w = img.shape[:2]
        return {'shot_id': shot_id, 'camera': camera, 'width': w, 'height': h,
                'image': f'/api/shot/{shot_id}.jpg', 'detections': dets, 'ms': round(ms)}

    @app.get('/api/detect/classes')
    def get_classes():
        d = app.state.detector
        return {'classes': d.classes, 'open_vocab': bool(getattr(d, 'open_vocab', False)),
                'model': d.model_name}

    @app.put('/api/detect/classes')
    def put_classes(req: ClassesReq):
        try:
            classes = app.state.detector.set_classes(req.classes)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        events.add('info', f"look for: {', '.join(classes)}")
        return get_classes()

    @app.post('/api/detect')
    def post_detect(req: DetectReq):
        return _detect(req.camera, log=not req.live)

    @app.get('/api/shot/{shot_id}.jpg')
    def get_shot(shot_id: int):
        if shot_id not in shot_jpegs:
            raise HTTPException(404, 'shot is too old')
        return Response(shot_jpegs[shot_id], media_type='image/jpeg',
                        headers={'Cache-Control': 'no-store'})

    @app.post('/api/pick/auto')
    def post_pick_auto(req: AutoPickReq, request: Request):
        """Look down (hand camera), detect, pick the most confident `name`; one retry."""
        _, seq = _body_ready(request)

        def run(stop):
            try:
                return demo.pick_object(
                    robot, name=req.name, camera=req.camera, min_conf=req.min_conf, grip=req.mode,
                    stop=stop, detect_fn=_demo_detect, body_height=_live_body_height,
                    stage=motion.set_detail, log=events.add)
            except demo.DemoError as e:
                return {'ok': False, 'reason': str(e)}
        return _start('auto_pick', run, seq)

    @app.post('/api/pick/box')
    def post_pick_box(req: PickBoxReq, request: Request):
        if not all(0.01 <= s <= 1.0 for s in req.size):
            raise HTTPException(422, 'object size must be 1 cm .. 1 m on each side')
        st, seq = _body_ready(request)
        center = np.asarray(req.center, float)
        if center[2] - req.size[2] / 2 < st['ground_z_odom'] - 0.05:
            raise HTTPException(422, 'object box is below the ground')
        if walk.walk_problem(center[0], center[1], st['odom_T_body']):
            raise HTTPException(422, f'object is more than {walk.MAX_WALK_M:.0f} m away')
        shoulder = arm.shoulder_odom(st['odom_T_body'])
        # Gripper "any": aim straight down through the box (sees the top, like a click).
        start, end = grasp.ray_for_box(center, req.size, req.mode or 'top_down', shoulder[:2])
        return _start('pick', lambda stop: robot.pick_ray(start, end, req.mode, stop_event=stop,
                                                          on_state=motion.set_detail), seq)

    @app.post('/api/body/walk')
    def post_walk(req: WalkReq, request: Request):
        st, seq = _body_ready(request)
        problem = walk.walk_problem(req.x, req.y, st['odom_T_body'])
        if problem:
            raise HTTPException(422, problem)
        return _start('walk', lambda stop: robot.walk_to(req.x, req.y, req.yaw,
                                                         stop_event=stop), seq)

    @app.post('/api/body/sit')
    def post_sit(request: Request):
        seq = _gate(request)
        st = _state()
        bh, sitting = body_height_from_state(st)
        stow_first = not sitting and not st.get('arm_stowed', True)
        if stow_first and _stow_block(st):
            raise HTTPException(409, f'cannot sit with the arm out: {_stow_block(st)}')

        def run(stop):
            # Sitting with the arm out can put the hand into the ground: stow first.
            if stow_first:
                if not robot.stow(body_height=bh):
                    return {'ok': False, 'reason': 'stow failed; not sitting'}
                if stop.is_set():
                    return {'ok': False, 'reason': 'stopped'}
            robot.sit()
            return {'ok': True, 'stowed_first': stow_first}
        return _start('sit', run, seq)

    @app.post('/api/power_on')
    def post_power_on(request: Request):
        seq = _gate(request)
        return _start('power_on', lambda stop: robot.power_on(), seq)

    # --- tasks ---------------------------------------------------------------------

    def _load() -> tasks.TaskFile:
        try:
            return tasks.load_tasks(tasks_path)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, f'cannot load {tasks_path}: {type(e).__name__}: {e}') from e

    @app.get('/api/tasks')
    def get_tasks():
        with tasks_lock:
            return _load().model_dump(mode='json')

    @app.put('/api/tasks')
    def put_tasks(tf: tasks.TaskFile):
        with tasks_lock:
            tasks.save_tasks(tasks_path, tf)
        return {'ok': True, 'count': len(tf.tasks)}

    @app.post('/api/tasks/capture')
    def post_capture(req: CaptureReq):
        st = _state()
        hand = st['odom_T_hand']
        mode, angle, warning = infer_constraint(hand.rot, st['odom_T_body'].rot.to_yaw())
        p = np.array([hand.x, hand.y, hand.z]) + arm.gripper_axis(hand.rot) * req.object_offset_m
        task = tasks.ArmTask(
            name=req.name, target=tasks.from_odom(p, st['odom_T_flat_body'], st['ground_z_odom']),
            constraint=tasks.ConstraintModel(mode=mode, angle_deg=round(angle, 1)),
            clearance_m=req.clearance_m, object_offset_m=req.object_offset_m,
            contact_n=req.contact_n, action=req.action, notes=req.notes)
        with tasks_lock:
            tf = _load()
            if any(t.name == req.name for t in tf.tasks):
                if not req.overwrite:
                    raise HTTPException(409, f'task {req.name!r} already exists')
                tf.tasks = [t for t in tf.tasks if t.name != req.name]
            tf.tasks.append(task)
            tasks.save_tasks(tasks_path, tf)
        return {'task': task.model_dump(mode='json'), 'warning': warning}

    @app.post('/api/tasks/{name}/run')
    def post_run_task(name: str, request: Request):
        st, bh0, seq = _arm_ready(request)
        with tasks_lock:
            task = next((t for t in _load().tasks if t.name == name), None)
        if task is None:
            raise HTTPException(404, f'no task {name!r}')
        p = tasks.to_odom(task.target, st['odom_T_flat_body'], st['ground_z_odom'])
        _reach_check(p, st)
        c = arm.Constraint(task.constraint.mode, task.constraint.angle_deg)

        def run(stop):
            if task.action == 'pose':
                steps = {'move': robot.move_to_target(p, c, body_height=bh0,
                                                      clearance_m=task.clearance_m,
                                                      object_offset_m=task.object_offset_m,
                                                      stop_event=stop)}
                ok = bool(steps['move'].get('ok')) and not stop.is_set()
                return {'ok': ok, 'reason': None if ok else steps['move'].get('reason'),
                        'steps': steps}
            return demo.place_held(robot, p, c, body_height=bh0, clearance_m=task.clearance_m,
                                   object_offset_m=task.object_offset_m,
                                   contact_n=task.contact_n, stop=stop,
                                   settle_s=GRIPPER_SETTLE_S,
                                   live_body_height=_live_body_height)
        return _start(f'task:{name}', run, seq)

    def _live_body_height() -> float:
        return body_height_from_state(robot.state())[0]

    # --- demo: pick the cup, GraphNav to the box, place, come back --------------------

    app.state.map_dir = map_dir

    def _map_status() -> dict:
        try:
            return robot.map_status()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f'map status failed: {type(e).__name__}: {e}') from e

    def _saved_box():
        try:
            return demo.load_box(app.state.map_dir)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, f'cannot read the taught box: {type(e).__name__}: {e}') from e

    @app.get('/api/demo')
    def get_demo():
        return {'map_dir': app.state.map_dir, 'map': _map_status(), 'box': _saved_box()}

    def _demo_gate(request: Request) -> tuple[dict, int]:
        st, seq = _body_ready(request)
        m = _map_status()
        if not (m['loaded'] and m['localized']):
            raise HTTPException(409, 'load the map first (Spot localizes on the tag at the start)')
        p = demo.DemoParams()
        missing = [w for w in (p.start_waypoint, p.box_waypoint) if w not in m['named']]
        if missing:
            raise HTTPException(409, f"map has no waypoint {', '.join(map(repr, missing))}")
        d = app.state.detector
        want = [c for c in (p.object_name, p.box_name) if c not in d.classes]
        if want and getattr(d, 'open_vocab', False):
            d.set_classes(list(d.classes) + want)
            events.add('info', f"look for: added {', '.join(want)}")
        return st, seq

    @app.post('/api/demo/teach_box')
    def post_teach_box(request: Request):
        st, seq = _demo_gate(request)
        if st.get('holding'):
            raise HTTPException(409, 'empty the gripper first: Teach box uses the hand camera')
        map_dir = app.state.map_dir

        def run(stop):
            try:
                r = demo.teach_box(robot, demo.DemoParams(min_conf=0.10), stop=stop,
                                   detect_fn=_demo_detect, body_height=_live_body_height,
                                   stage=motion.set_detail, log=events.add)
            except demo.DemoError as e:
                return {'ok': False, 'reason': str(e)}
            if r.get('ok'):
                f = demo.save_box(map_dir, r['box'])
                events.add('ok', f'teach: box saved to {f}')
            return r
        return _start('teach_box', run, seq)

    @app.post('/api/demo/load_map')
    def post_load_map(req: LoadMapReq, request: Request):
        seq = _gate(request)
        d = Path(req.dir or app.state.map_dir)
        if not (d / 'graph').is_file():
            raise HTTPException(422, f'no GraphNav map in {d} (expected {d}/graph)')
        info = {}

        def run(stop):
            info.update(robot.load_map(d))
        _sync('load_map', run, seq)
        app.state.map_dir = str(d)
        events.add('ok', f"map {d.name}: {info.get('waypoints')} waypoints, localized "
                         f"({', '.join(info.get('named', []))})")
        return {'map_dir': str(d), 'map': info}

    def _demo_detect(camera: str) -> dict:
        try:
            return _detect(camera)
        except HTTPException as e:
            raise demo.DemoError(e.detail) from e

    @app.post('/api/demo/run')
    def post_demo_run(req: DemoReq, request: Request):
        _, seq = _demo_gate(request)
        p = demo.DemoParams(place=req.place, return_to_start=req.return_to_start,
                            min_conf=req.min_conf, grip=req.grip)
        saved = _saved_box()
        events.add('info', f"demo: place {'on the box' if p.place == 'box_top' else 'on the floor'}"
                           f"{', then back to start' if p.return_to_start else ''}"
                           f"{'' if saved else ' (no taught box: detecting it with the front cameras)'}")

        def run(stop):
            try:
                return demo.run(robot, p, stop=stop, detect_fn=_demo_detect,
                                body_height=_live_body_height, stage=motion.set_detail,
                                log=events.add, settle_s=GRIPPER_SETTLE_S, saved_box=saved)
            except demo.DemoError as e:
                return {'ok': False, 'reason': str(e)}
        return _start('demo', run, seq)

    if STATIC_DIR.is_dir():
        # UI files are served under a prefix that changes every server start, so the browser
        # can never mix a cached module from an older version with new ones (that silently
        # breaks the page). index.html itself is always revalidated and points at the prefix.
        build = f'/ui/{int(time.time() * 1000)}'

        @app.get('/', include_in_schema=False)
        def index():
            html = (STATIC_DIR / 'index.html').read_text()
            html = html.replace('href="style.css"', f'href="{build}/style.css"')
            html = html.replace('src="app.js"', f'src="{build}/app.js"')
            return HTMLResponse(html, headers={'Cache-Control': 'no-cache'})

        app.mount(build, NoCacheStatic(directory=str(STATIC_DIR)), name='ui')
        app.mount('/', NoCacheStatic(directory=str(STATIC_DIR), html=True), name='static')
    return app


def shutdown(app, robot) -> None:
    """Server exit: stop a running motion (needs the lease), then release the session."""
    motion = app.state.motion
    busy = motion.busy()
    motion.request_stop()
    if busy:
        try:
            robot.stop()
        except Exception:  # noqa: BLE001 -- releasing the session matters more
            LOG.exception('stop on shutdown failed')
    app.state.session.shutdown()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('hostname', nargs='?', help='Spot IP (optional with --fake)')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8090)
    parser.add_argument('--tasks', default='./arm_tasks.json')
    parser.add_argument('--map', default=DEFAULT_MAP_DIR,
                        help='recorded GraphNav map for the demo (default: %(default)s)')
    parser.add_argument('--fake', action='store_true',
                        help='no robot: fake session + synthetic floor/box world')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    if args.fake:
        from arm_studio.fake import FakeRobotIO, make_fake_session
        session, robot = make_fake_session(), FakeRobotIO(delay_s=1.0)
        detector = detect.FakeDetector()
    else:
        if not args.hostname:
            parser.error('SPOT_IP is required unless --fake is given')
        from arm_studio.robot_io import RobotIO
        from utils import utils
        from utils.live_session import LiveSession
        spot = utils.connect(args.hostname, client_name='arm_studio')
        session, robot = LiveSession(spot), RobotIO(spot)
        detector = detect.Detector()
    session.start_watch(1.0)
    import uvicorn
    app = create_app(session, robot, args.tasks, detector=detector, map_dir=args.map)
    try:
        uvicorn.run(app, host=args.host, port=args.port)
    finally:
        shutdown(app, robot)


if __name__ == '__main__':
    main()
