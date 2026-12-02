# arm_studio Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A browser app that shows Spot's live surroundings, reads robot state while the tablet drives, and (when given control) moves the arm to clicked targets with a top-down/sideways gripper constraint, with captured/saved tasks.

**Architecture:** Shared arm math + motion primitives in `src/utils/arm.py` and a lease/e-stop session in `src/utils/live_session.py`; a FastAPI app `src/arm_studio/` (scan, tasks, server) with a vanilla-JS + three.js frontend. `spot_deliver/place.py` is refactored onto `utils/arm.py`.

**Tech Stack:** Python 3.12, bosdyn-client 5.1.4, FastAPI/uvicorn/pydantic v2, numpy, pytest + fastapi TestClient; three.js 0.160 via importmap (unpkg), no build step.

**Spec:** `docs/superpowers/specs/2026-12-01-arm-studio-design.md`

## Global Constraints

- Run everything from repo root with `source .venv/bin/activate && PYTHONPATH=src`.
- Tests: `PYTHONPATH=src python -m pytest src/<pkg>/tests` (no robot needed for any unit test).
- Commits: author is the user only. **No `Co-Authored-By` trailer** (user rule overrides harness attribution).
- Never import bosdyn robot clients at module import time in code paths that unit tests load without a robot; tests use fakes.
- Motion limits: arm ≤ 0.25 m/s, min move 1.5 s; contact speed 0.04 m/s; jog ≤ 0.05 m / 10° per call; hand target ≥ ground + 0.03 m; horizontal reach ≤ 0.95 m.
- Defaults: `clearance_m=0.10`, `object_offset_m=0.05`, `contact_n=8.0`, `overshoot_m=0.05`, crouch `-0.15` m when target height < 0.3 m.
- Server binds `127.0.0.1:8090` by default; `--host` to open it.
- Startup mode is Observe: no lease, no e-stop endpoint.

## Review Focus

1. Tablet re-takes the lease while the app is in Control → app must drop to Observe within ~1 s and reject motion (test in Task 3).
2. Second browser tab / missing or stale control token sends a motion → 409, no command sent (test in Task 6).
3. Clicked target out of reach or below ground+0.03 → Move refused with a reason, no command sent (test in Task 2 and Task 6).
4. Sensor source missing or failing (no Velodyne response, a depth source errors) → scan returns the other sources with per-source counts and an `errors` field, not a 500 (test in Task 4).
5. Hand-image click on a pixel with no depth (zeros in the 5×5 window) → 422 "no depth at pixel", not a garbage point (test in Task 4).

---

### Task 1: Commit existing work

**Files:** `src/spot_deliver/**`, `src/utils/utils.py`, `src/graphnav_viz/server.py`, `docs/superpowers/specs/2026-12-01-arm-studio-design.md`, this plan.

- [ ] **Step 1:** `PYTHONPATH=src python -m pytest -q src/spot_deliver/tests` → 19 passed.
- [ ] **Step 2:** Commit spot_deliver + utils localize helper + graphnav_viz refactor:
  `git add src/spot_deliver src/utils/utils.py src/graphnav_viz/server.py && git commit -m "Add spot_deliver: GraphNav A->B and force-contact placement"`
- [ ] **Step 3:** `git add docs/superpowers && git commit -m "Add arm_studio design and plan"`

---

### Task 2: `utils/arm.py` — constraint math + motion primitives; refactor `place.py`

**Files:**
- Create: `src/utils/arm.py`, `src/utils/tests/__init__.py` (empty), `src/utils/tests/test_arm.py`
- Modify: `src/spot_deliver/place.py` (import helpers from `utils.arm`; keep `PlaceParams`, `load_object`, `place_object`, `safe_stop` public names and behaviour; keep re-exported `ground_z_in_flat_body`, `descent_heights`, `hand_pose_flat_body`, `force_delta`, `GRIPPER_DOWN`, `MIN_HAND_ABOVE_GROUND_M` so existing tests pass unchanged)

**Interfaces (Produces):**
```python
MODES = ('top_down', 'sideways')
MIN_HAND_ABOVE_GROUND_M = 0.03; MAX_REACH_M = 0.95; CROUCH_BELOW_M = 0.3; CROUCH_BODY_HEIGHT_M = -0.15
@dataclass(frozen=True) class Constraint: mode: str; angle_deg: float = 0.0
def ground_z_in_flat_body(robot_state) -> float                       # moved from place.py
def orientation_quat(c: Constraint, body_yaw: float) -> Quat           # world(odom)-frame hand rotation
def gripper_axis(q: Quat) -> np.ndarray                                # hand +x in parent frame, unit
def hover_and_final(p: np.ndarray, q: Quat, clearance_m: float, object_offset_m: float) -> tuple[np.ndarray, np.ndarray]
    # final = p - axis*object_offset_m ; hover = final - axis*clearance_m
def reach_problem(p_odom, odom_T_body: SE3Pose, ground_z_odom: float) -> str | None   # None = ok, else human reason
def classify_orientation(q: Quat, body_yaw: float, tol_deg: float = 15) -> tuple[str, float]  # ('top_down'|'sideways'|'other', angle_deg)
def force_delta(force, baseline) -> float                              # moved
def move_duration(dist_m: float) -> float                              # max(1.5, dist/0.25)
# robot-side (take a `robot`; use RobotCommandClient/RobotStateClient):
def stand_cmd_for(target_height_above_ground: float | None, current_body_height: float = 0.0)
def move_hand(robot, odom_T_hand: SE3Pose, *, body_height: float, seconds: float, gripper_open: bool | None = None, wait: bool = True) -> bool
def move_to_target(robot, p_odom, c: Constraint, *, clearance_m=0.10, object_offset_m=0.05) -> dict   # ends at hover
def contact_along_axis(robot, *, max_travel_m: float, contact_n: float = 8.0, speed_mps: float = 0.04, body_height: float = 0.0, stop_event=None) -> dict
    # returns {'contact': bool, 'max_force_delta_n': float, 'travel_m': float}
def jog(robot, dx=0.0, dy=0.0, dz=0.0, dangle_deg=0.0, *, body_height: float = 0.0) -> None  # flat_body deltas, clamped to 0.05 m / 10 deg
def set_gripper(robot, open_: bool) -> None
```
Angle conventions (from spec): `top_down` → hand +x = world −z, `angle_deg` = jaw rotation about world z relative to body yaw (0 = jaws open left/right). `sideways` → hand +x horizontal at yaw `body_yaw + angle_deg`, roll 0.

- [ ] **Step 1: Write failing tests** in `src/utils/tests/test_arm.py`:
  - `test_top_down_axis_points_down`: `gripper_axis(orientation_quat(Constraint('top_down', 30), body_yaw=0.7))` ≈ `(0,0,-1)`.
  - `test_top_down_angle_rotates_jaws`: hand +y in world for angle 0 vs 90 differ by 90° about z, and for angle 0 with body_yaw=0 hand +y ≈ `(0,±1,0)`.
  - `test_sideways_heading`: `gripper_axis(orientation_quat(Constraint('sideways', 90), body_yaw=0))` ≈ `(0,1,0)`; z component 0.
  - `test_hover_and_final_top_down`: p=(1,0,0.74), clearance 0.1, offset 0.05 → final z=0.79, hover z=0.89, x/y unchanged.
  - `test_hover_and_final_sideways`: angle 0 → final x = p.x−0.05, hover x = p.x−0.15.
  - `test_reach_problem`: target 1.2 m ahead → string containing "reach"; target 0.01 m above ground → string containing "ground"; 0.75 m ahead at 0.74 → None.
  - `test_classify_roundtrip`: for each mode and angles (−45, 0, 60): `classify_orientation(orientation_quat(c, 0.3), 0.3)` == `(c.mode, ≈angle)`; a 45°-tilted quat → `'other'`.
  - `test_move_duration`: 0.1 → 1.5; 1.0 → 4.0.
- [ ] **Step 2:** Run `PYTHONPATH=src python -m pytest src/utils/tests -q` → FAIL (ImportError).
- [ ] **Step 3:** Implement `src/utils/arm.py` per Interfaces. `contact_along_axis` = generalisation of `place_object` step 2: baseline from 10 samples at 20 Hz, command final pose = current hand + axis*max_travel_m (clamped to ground+0.03) over `max_travel_m/speed_mps`, poll 20 Hz, on |ΔF|>contact_n re-command hold at current pose; honour `stop_event.is_set()`.
- [ ] **Step 4:** Refactor `place.py`: `place_object` = `stand_cmd_for` + `move_hand` hover + `contact_along_axis(max_travel_m=clearance_m+overshoot_m)` + open/retract/stow, logging unchanged.
- [ ] **Step 5:** `PYTHONPATH=src python -m pytest -q src/utils/tests src/spot_deliver/tests` → all pass.
- [ ] **Step 6:** Commit `"utils.arm: gripper constraints and arm primitives; place.py uses them"`.

---

### Task 3: `utils/live_session.py` — Observe/Control, token, own e-stop, lease watch

**Files:** Create `src/utils/live_session.py`, `src/utils/tests/test_live_session.py`

**Interfaces (Produces):**
```python
class ControlError(RuntimeError): ...
class LiveSession:
    def __init__(self, robot, *, lease_client=None, estop_client=None, client_name='arm_studio')
        # robot already connected (utils.connect); clients injectable for tests
    lock: threading.RLock
    @property mode -> str                         # 'observe' | 'control'
    own_estop: bool
    def take_control(self, own_estop: bool = False) -> str   # returns token (secrets.token_hex(16)); idempotent for same caller is NOT required
    def release(self, token: str) -> None
    def require_control(self, token: str | None) -> None    # raises ControlError('not in control'|'controlled by another tab')
    def poll_lease(self) -> None                  # if mode=='control' and body lease owner != us → drop to observe, set self.banner
    def status(self) -> dict                      # {'mode','own_estop','lease_owner','banner'}
    def shutdown(self) -> None                    # release lease; if own_estop: settle_then_cut() then keepalive.shutdown()
```
- Own e-stop: `EstopEndpoint(..., name='arm_studio', estop_timeout=9.0).force_simple_setup()` + `EstopKeepAlive.allow()`; refuse (`ControlError`) if another e-stop endpoint is registered (`estop_client.get_status()` has endpoints with name ≠ 'arm_studio' not timed out). Stays registered after `release`.
- Lease: `take()` + `LeaseKeepAlive(lease_client, must_acquire=False, return_at_exit=True)`; `release` → `keepalive.shutdown()` then `lease_client.return_lease(lease)`.
- Background thread in `start_watch()` calls `poll_lease()` every 1 s.

- [ ] **Step 1: Failing tests** with a `FakeLeaseClient` (records take/return, `list_leases()` returns owner names) and `FakeEstopClient`:
  - `test_starts_observe`: `mode=='observe'`, no take called.
  - `test_take_and_release`: token returned; `require_control(token)` ok; `release(token)` → `return_lease` called, mode observe.
  - `test_wrong_token_rejected`: `require_control('x')` raises with "another tab"; `require_control(None)` in observe raises "not in control".
  - `test_lease_stolen_drops_to_observe`: after take, fake owner becomes `'bosdyn.android.spotapp'`; `poll_lease()` → mode observe, banner mentions "tablet" or the owner name.
  - `test_own_estop_refused_when_other_endpoint`: fake estop status with active endpoint `'tablet'` → `take_control(own_estop=True)` raises.
  (Patch `LeaseKeepAlive`/`EstopEndpoint`/`EstopKeepAlive` via monkeypatch on the module.)
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `"utils.live_session: observe/control modes with lease watch"`.

---

### Task 4: `arm_studio/scan.py` — live points + pixel deprojection

**Files:** Create `src/arm_studio/__init__.py`, `src/arm_studio/scan.py`, `src/arm_studio/tests/__init__.py`, `src/arm_studio/tests/test_scan.py`

**Interfaces (Produces):**
```python
SOURCES = {'lidar': ['velodyne-point-cloud'],
           'body': ['frontleft_depth','frontright_depth','left_depth','right_depth','back_depth'],
           'hand': ['hand_depth']}
def crop_and_voxel(pts: np.ndarray, center_xy, ground_z, *, radius=6.0, z_lo=-0.2, z_hi=2.0, voxel=0.02, cap=150_000) -> np.ndarray  # (N,3) float32
def deproject(depth_m: np.ndarray, u: int, v: int, fx, fy, cx, cy, win: int = 5) -> np.ndarray | None  # camera-frame xyz; None if no valid depth
def grab_scan(robot, sources: list[str], odom_T_body, ground_z_odom) -> tuple[np.ndarray, dict[str,int], dict[str,str]]
    # points in odom, per-source counts, per-source errors; never raises for a single source failure
def point_from_hand_pixel(robot, u: int, v: int) -> np.ndarray | None   # odom xyz via hand_depth_in_hand_color_frame
```
lidar via `PointCloudClient('velodyne-point-cloud')` (`bosdyn.client.point_cloud`), float32 xyz, sensor→odom with `get_a_tform_b(snapshot, 'odom', source.frame_name_sensor)`; depth via `bosdyn.client.image.depth_image_to_pointcloud` then sensor→odom with the image's transforms snapshot.

- [ ] **Step 1: Failing tests:**
  - `test_voxel_dedups`: 1000 copies of one point + one far point inside radius → 2 points.
  - `test_crop_radius_and_z`: points at 7 m and at ground+2.5 m removed; cap respected (cap=10 on 100 spread points → ≤10).
  - `test_deproject_center`: 480×640 depth all 1.0 m, fx=fy=500, cx=320, cy=240, pixel (320,240) → (0,0,1); pixel (420,240) → x≈0.2.
  - `test_deproject_no_depth`: zeros around pixel → None; mixed zeros and 2.0 → z≈2.0 (median ignores zeros).
  - `test_grab_scan_partial_failure`: fake robot whose point-cloud client raises and image client returns one synthetic depth image → points from body only, `errors['lidar']` set, `counts['body']>0`.
- [ ] **Step 2–4:** fail → implement → pass.
- [ ] **Step 5:** Commit `"arm_studio.scan: live lidar/depth points and hand-pixel targeting"`.

---

### Task 5: `arm_studio/tasks.py` — task schema + body-relative conversion

**Files:** Create `src/arm_studio/tasks.py`, `src/arm_studio/tests/test_tasks.py`

**Interfaces (Produces):** pydantic v2 models matching the spec JSON exactly:
```python
class BodyTarget(BaseModel): forward_m: float; left_m: float; height_m: float
class ConstraintModel(BaseModel): mode: Literal['top_down','sideways']; angle_deg: float = 0.0
class ArmTask(BaseModel): name: str; frame: Literal['body_relative'] = 'body_relative'; target: BodyTarget;
    constraint: ConstraintModel; clearance_m: float = 0.10; object_offset_m: float = 0.05; contact_n: float = 8.0;
    action: Literal['place','pose'] = 'place'; waypoint: str | None = None; notes: str = ''
class TaskFile(BaseModel): tasks: list[ArmTask] = []
def load_tasks(path) -> TaskFile            # missing file → empty
def save_tasks(path, tf: TaskFile) -> None  # atomic write (tmp + replace), 2-space JSON
def to_odom(t: BodyTarget, odom_T_flat_body: SE3Pose, ground_z_odom: float) -> np.ndarray
def from_odom(p_odom, odom_T_flat_body: SE3Pose, ground_z_odom: float) -> BodyTarget
```
`height_m` is the surface height above ground (spec).

- [ ] **Step 1: Failing tests:** `test_roundtrip_json` (save→load equal, spec example parses), `test_missing_file_empty`, `test_to_from_odom_roundtrip` with a body pose at (2,1,0.5) yaw 90°, `test_to_odom_yaw` (forward 1 at yaw 90° → odom +y), `test_duplicate_names_rejected` (TaskFile validator).
- [ ] **Step 2–4:** fail → implement → pass.
- [ ] **Step 5:** Commit `"arm_studio.tasks: body-relative task file"`.

---

### Task 6: `arm_studio/server.py` — API + gating

**Files:** Create `src/arm_studio/server.py`, `src/arm_studio/tests/test_server.py`

**Interfaces:**
- Consumes: `LiveSession` (Task 3), `utils.arm` (Task 2), `scan` (Task 4), `tasks` (Task 5).
- Produces: `create_app(session, robot, tasks_path) -> FastAPI` and `main()` (`python -m arm_studio.server SPOT_IP [--host 127.0.0.1] [--port 8090] [--tasks ./arm_tasks.json] [--fake]`). `--fake` (SPOT_IP optional) runs with the Task 3/6 fakes and a synthetic scan (floor plane + 0.74 m box 0.8 m ahead) for UI work without a robot.

Endpoints (spec tables): `GET /api/state`, `GET /api/scan?sources=lidar,body,hand` (binary float32 body, headers `X-Counts`, `X-Errors` as JSON), `GET /api/hand_image` (JPEG), `POST /api/target/from_pixel {u,v}` → `{p_odom}` or 422, `POST /api/control/take {own_estop}` → `{token}`, `POST /api/control/release`, `POST /api/arm/move`, `/api/arm/contact`, `/api/arm/jog`, `/api/gripper`, `/api/arm/stow`, `/api/arm/ready`, `/api/body/stand {height}`, `/api/body/sit`, `/api/power_on`, `POST /api/stop` (no token needed, always allowed), `GET/PUT /api/tasks`, `POST /api/tasks/capture {name}`, `POST /api/tasks/{name}/run`. Static files from `static/`.
- Motion endpoints: `session.require_control(request.headers.get('X-Control-Token'))` → 409 on `ControlError`; 409 if robot estopped; 409 if a motion is running (one worker thread + `threading.Event` for STOP); `move` checks `arm.reach_problem` → 422 with reason. Motions run in a background thread; `/api/state` reports `motion: {name, state, result}`.
- `main()`: `utils.connect`, `LiveSession(robot).start_watch()`, uvicorn; `session.shutdown()` on exit.

- [ ] **Step 1: Failing tests** with TestClient, fake session (real `LiveSession` with fake clients from Task 3 test helpers — move them to `src/utils/tests/fakes.py`) and a fake robot module where `arm.*` motion functions are monkeypatched to record calls:
  - `test_motion_rejected_in_observe`: `POST /api/arm/move` → 409, recorder empty.
  - `test_motion_wrong_token`: take control, send with token `'bad'` → 409.
  - `test_move_out_of_reach_422`: valid token, target 1.5 m ahead → 422, reason contains "reach", recorder empty.
  - `test_move_ok_calls_move_to_target`: valid token, in-reach target → 200, recorder has one `move_to_target` with mode `top_down`.
  - `test_stop_always_allowed`: in observe, `POST /api/stop` → 200 and stop recorded.
  - `test_second_motion_while_running_409`.
  - `test_capture_and_run_task`: capture with fake hand pose → task appears in `GET /api/tasks` and file on disk.
- [ ] **Step 2–4:** fail → implement → pass.
- [ ] **Step 5:** Commit `"arm_studio.server: API with control gating"`.

---

### Task 7: Frontend

**Files:** Create `src/arm_studio/static/index.html`, `app.js`, `scene3d.js`, `style.css`

Layout and controls exactly as the spec's UI sketch. Specifics the implementer can't infer:
- Poll `/api/state` at 5 Hz; scan on "Refresh scan" or every 2 s when Auto is ticked; hand image at 2 Hz while its panel is open.
- Store the control token in `sessionStorage` (per tab) and send as `X-Control-Token`. Motion buttons disabled unless `state.mode=='control'` and this tab has the token; show "controlled by another tab" otherwise.
- 3D: three.js scene in odom, z up (copy camera/OrbitControls setup from `graphnav_viz/static/map3d.js`), points coloured by height above `ground_z_odom`, box model for body from `odom_T_body`, axes at hand pose, ghost gripper (box + axis line) at target using `orientation_quat` logic mirrored in JS, reach circle radius 0.95 m on the ground around the body. Click on cloud → nearest point under cursor (Raycaster `params.Points.threshold = 0.03`) → target.
- Keyboard (only when this tab controls): Space = STOP (always), W/S ±x, A/D ±y, R/F ±z, Q/E ∓angle; step selector 1/2/5 cm.
- Move/Contact buttons show the server's 409/422 `detail` text inline.
- E-stop banner when `own_estop`, lease-stolen banner from `state.banner`.

- [ ] **Step 1:** Implement. **Step 2:** `PYTHONPATH=src python -m arm_studio.server --help` works; with a fake-session dev flag `--fake` (serves state from Task 6 fakes, synthetic scan of a plane + box) open `http://127.0.0.1:8090`, verify in the browser (Claude in Chrome) that the cloud renders, clicking sets a ghost gripper, Move is disabled in Observe, Take control enables it, and a second tab shows read-only.
- [ ] **Step 3:** Commit `"arm_studio: browser UI"`.

---

### Task 8: Docs + on-robot verification

**Files:** Create `src/arm_studio/README.md`, `src/arm_studio/requirements.txt` (bosdyn-client>=5.1.4, fastapi, uvicorn, numpy, pydantic>=2); modify CLAUDE.md (local, uncommitted) custom-packages list.

- [ ] **Step 1:** README: run command, modes table, safety notes, task file format.
- [ ] **Step 2: On robot (user present, tablet in hand)**, in the spec's order: Observe while tablet drives arm (height/orientation readouts track) → scan shows table → Take control → Move top-down above tabletop → Contact → Open → Release (tablet re-takes; app shows Observe) → sideways Move toward a box → Capture + Save + reload + Run task. Record any tuning (contact_n, offsets) in README.
- [ ] **Step 3:** Commit `"arm_studio: README"`.
