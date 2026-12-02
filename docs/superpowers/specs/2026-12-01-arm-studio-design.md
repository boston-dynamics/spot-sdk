# arm_studio — live arm workspace for Spot (design)

Date: 2026-12-01 · Status: draft for approval

## Intent / why

The user is setting up manipulation demos (place an object on a table / floor, later
pick and other arm tasks) in rooms that are **not in any recorded GraphNav map**.
Today the only way to try an arm motion is to edit YAML and run a script
(`spot_deliver`), with no view of what the robot sees and no way to find the right
height except trial and error. They want a browser app where they can:

1. **See the room live** around Spot (lidar + depth), click a target, choose how the
   gripper is held, and send the arm there.
2. **Keep driving Spot with the tablet** while the app keeps reading robot state, so
   they can jog the arm by hand to find demo heights/poses and *capture* them.
3. Save the resulting arm tasks so they can later be attached to graph waypoints and
   run by the delivery flow (A → B → place).

Success today: stand Spot in front of a table, see the table in the 3D view, click the
tabletop, pick "top-down", press Move, and the gripper ends up just above the click;
or drive the arm with the tablet and read off its height above ground in the app.

## Goals

- Live 3D view of Spot's surroundings from its own sensors, no map required.
- Observe mode: read-only, coexists with the tablet holding the lease and the e-stop.
- Control mode: app takes the lease to command arm/body; one click hands it back.
- Click-to-target in the 3D scan and in the hand-camera image.
- End-effector **orientation constraint**: `top_down` or `sideways`, plus one angle.
- Ghost gripper preview at the target before anything moves.
- Arm actions: move to target, lower/push until contact, open/close gripper, jog,
  stow, stand/sit, body height, STOP.
- Live readout of hand pose (height above ground, distance in front, orientation class
  and angle), gripper %, holding flag, end-effector force, power, e-stop, lease owner.
- Capture the current hand pose (however it got there, incl. via tablet) as a target.
- Save/load named arm tasks to a JSON file; optional `waypoint` field for later graph use.

## Non-goals (this round)

- Walking the base to reach a target (if out of reach, the UI says so; the user moves
  Spot with the tablet or a future "step closer" button).
- Running tasks via GraphNav / integrating with `spot_deliver` (task file is designed
  to be consumable later).
- Migrating graphnav_viz onto the new shared session module (follow-up).
- Grasping / picking (ManipulationApi). Gripper just opens and closes.
- Arbitrary 6-DoF orientation entry.

## Anti-goals (failure even if it "works")

- The app silently displacing the tablet's e-stop. Default must leave the tablet as
  e-stop; taking over e-stop is an explicit opt-in.
- Any motion while in Observe mode, or any motion not triggered by a user click.
- Holding the lease after the user clicks Release (tablet must be able to re-take).
- Fast or unbounded arm motion: every move has a duration floor and speed cap.

## Constraints

- Robot: Spot with arm, Velodyne payload (`velodyne-point-cloud` service present),
  body depth cameras (`frontleft/frontright/left/right/back_depth`, 424×240),
  hand depth/colour (`hand_depth`, `hand_color_image`,
  `hand_depth_in_hand_color_frame` 640×480).
- Python 3.12, `bosdyn-client==5.1.4`; run as `PYTHONPATH=src python -m arm_studio.server $SPOT_IP`.
- Same stack as graphnav_viz: FastAPI + uvicorn backend, vanilla JS + three.js 0.160
  via importmap/CDN, no build step.
- Laptop on Spot's wifi (~3 ms RTT, but limited bandwidth): point clouds must be
  decimated and sent as binary float32.
- Follow `src/` conventions: shared primitives in `src/utils/`, tests under
  `src/arm_studio/tests/`, run with `PYTHONPATH=src`.

## Approaches considered

- **A. Standalone web app `src/arm_studio/` sharing a live-session module with
  graphnav_viz — chosen.** Clean arm-focused UI; works with no map; same stack the
  user already uses; saved tasks can later be read by graphnav_viz / spot_deliver.
- B. "Arm" tab inside graphnav_viz — fastest start, but graphnav_viz assumes a loaded
  graph and its offline/live UI is already crowded.
- C. Desktop Open3D app — free point picking, but new GUI stack, no reuse, awkward
  next to the robot.

## Design

### Package layout

```
src/utils/live_session.py     # NEW shared: connection + lease/e-stop control modes
src/utils/arm.py              # NEW shared: orientation constraints, move/contact/jog primitives
src/spot_deliver/place.py     # refactored to call utils.arm (behaviour unchanged)
src/arm_studio/
  server.py                   # FastAPI app + CLI
  scan.py                     # lidar / depth / hand-depth → decimated odom-frame points
  tasks.py                    # task schema (pydantic) + JSON load/save
  static/index.html, app.js, scene3d.js, style.css
  tests/
  README.md
```

### Control model (lease + e-stop)

Robot-state, images and point clouds need **no lease**, so the app reads them at all times.

| Mode | Lease | E-stop | Allowed |
|---|---|---|---|
| **Observe** (startup default) | none held | tablet's (untouched) | all reads, capture pose, edit/save tasks |
| **Control** | `take()` + `LeaseKeepAlive` | tablet's (still active) | all motion endpoints |
| **Control + own e-stop** (opt-in checkbox, for no-tablet sessions) | as above | app registers endpoint via `force_simple_setup` (graphnav_viz pattern) and shows settle/cut/allow buttons | as above |

- **Verified on the robot 2026-12-01:** with the tablet as the only e-stop endpoint,
  a script that took the lease (no e-stop of its own) moved the arm normally. So plain
  Control works without touching the e-stop. graphnav_viz's comment ("without an
  active endpoint the robot reports estopped") only applies when *no* endpoint exists.
- Own e-stop lifecycle: once ticked, the app's endpoint stays registered until the
  server exits, independent of Take/Release, with a persistent banner "App is the
  e-stop". On shutdown: `settle_then_cut()` then keepalive shutdown (robot sits,
  power cut), same as `spot_deliver --own-estop`. The tablet re-registers its own
  e-stop when the user re-enables it there. The checkbox is only offered when no other
  e-stop endpoint is active.
- **Single controller:** "Take control" returns a control token stored by that browser
  tab. Motion endpoints require it (header `X-Control-Token`); other tabs and devices
  stay read-only and show "controlled by another tab". The server binds to `127.0.0.1`
  by default; `--host 0.0.0.0` is an explicit flag.
- "Take control" → `lease_client.take()`; "Release" → stop keepalive and `return_lease`
  so the tablet can take it back. Server also releases on shutdown.
- Lease loss detection: poll lease owner (`list_leases`) every 1 s; if someone else
  (tablet) takes it, drop to Observe and show a banner.
- Every motion endpoint returns 409 unless in Control and not e-stopped.
- `live_session.py` exposes `LiveSession(hostname, client_name)` with `observe()`,
  `take_control(own_estop: bool)`, `release()`, `status()`, plus clients and a lock.
  graphnav_viz keeps its own `RobotSession` for now.

### Frames

- Display frame = `odom` (stable while the robot stands or the tablet drives it short
  distances). Server sends `odom_T_body` with each state poll so the robot model moves.
- Ground height = mean foot z (`place.ground_z_in_flat_body`, moved to `utils.arm`),
  reported as `ground_z_odom`. "Height" in the UI always means above that ground.

### Live scan (`scan.py`, `GET /api/scan?sources=lidar,body,hand`)

- **lidar**: `PointCloudClient.get_point_cloud_from_sources(['velodyne-point-cloud'])`,
  decode float32 xyz, transform sensor → odom via the response's transforms snapshot.
- **body**: the 5 body depth sources → `depth_image_to_pointcloud`, sensor → odom.
- **hand**: `hand_depth` → points in odom.
- Combine, crop to a 6 m radius box around the body (z from ground −0.2 to +2.0 m),
  voxel-downsample at 2 cm (numpy), cap ~150k points. Response: binary float32
  `[x,y,z,...]` plus per-source counts in headers (`X-Counts`), and a per-point source
  byte array or colour-by-height on the client (builder's call).
- Client: "Refresh scan" button + "Auto (every 2 s)" toggle; source checkboxes.

### Hand camera (`GET /api/hand_image`, `POST /api/target/from_pixel`)

- JPEG of `hand_color_image`, refreshed ~2 Hz while the panel is open.
- Click on image → server fetches `hand_depth_in_hand_color_frame` (same timestamp as
  near as possible), reads depth at pixel (median of 5×5, ignoring zeros), deprojects
  with pinhole intrinsics, transforms to odom → becomes the target point.

### Targets and orientation constraint (`utils/arm.py`)

A target = point `p_odom` + `constraint {mode: top_down|sideways, angle_deg}`.

- `top_down`: gripper +x = world −z; `angle_deg` = jaw rotation about world z,
  measured from body heading (0 = jaws open left/right as seen from the robot).
- `sideways`: gripper +x horizontal; `angle_deg` = heading of the gripper relative to
  body heading (0 = straight ahead; default = direction from shoulder to target, so
  "auto" fills it in). Jaws horizontal (roll 0).
- `orientation_quat(mode, angle, body_yaw)` is pure and unit-tested.
- **Approach offset**: hand first goes to a pre-pose `clearance_m` (default 0.10)
  back along the gripper axis (above for top-down, behind for sideways), then the
  final move / contact phase runs along the gripper axis.
- **Hand frame vs. object**: `object_offset_m` (default 0.05; measured as ~0.04 m to
  fingertips in today's floor test) shifts the hand target back along the gripper axis
  so the *object bottom / fingertip* lands at the clicked point.
- **Where Move stops:** Move ends at the *hover* pose, `clearance_m` back along the
  gripper axis from the click (above it for top-down, in front of it for sideways).
  Only Contact (or a jog) closes the last gap, so the hand never ends a Move pressed
  into the surface. A task's `height_m` is the **surface height**, the same meaning as
  `spot_deliver`'s `surface_height_m`. The `place` action is hover, then Contact with
  `max_travel_m = clearance_m + overshoot_m` (0.05), matching `place_object`.
- **Reach check** (client + server): horizontal distance from body origin to target
  ≤ 0.95 m, and target height ≥ ground + 0.03 m; otherwise Move is disabled with a reason.
- Body height: target height < 0.3 m above ground → crouch −0.15 m (as in spot_deliver).

### Arm actions (all require Control)

| Endpoint | Behaviour |
|---|---|
| `POST /api/arm/move` `{target, constraint, clearance_m, object_offset_m}` | unstow if needed → pre-pose → target. Duration from distance at ≤ 0.25 m/s, min 1.5 s. |
| `POST /api/arm/contact` `{max_travel_m, contact_n}` | move along gripper axis at 4 cm/s until \|ΔF\| > `contact_n` (default 8 N) or `max_travel_m` (default 0.15); hold. Generalises `place_object`'s descent. |
| `POST /api/arm/jog` `{dx,dy,dz (m), dangle_deg}` | relative move in flat_body, ≤ 5 cm / 10° per click, keeps current constraint. Buttons + keyboard (WASD/RF/QE). |
| `POST /api/gripper` `{open: bool}` | claw open/close. |
| `POST /api/arm/stow`, `/api/arm/ready` | named positions. |
| `POST /api/body/stand` `{height}`, `/api/body/sit`, `/api/power_on` | body. |
| `POST /api/stop` | `stop_command()`; also bound to Space. Always visible. |

Arm commands are built on a synchro stand command carrying the current body height so
the body doesn't pop up (same pattern as `spot_deliver/place.py`). One motion at a
time: a new motion request while one runs returns 409 (except STOP).

### Live state (`GET /api/state`, polled at 5 Hz)

`mode`, lease owner, e-stop states, motor power, battery, `odom_T_body`, `ground_z_odom`,
hand pose in odom and as {height above ground, forward, left, orientation class
(`top_down` within 15°, `sideways` within 15°, else `other`) + angle}, gripper open %,
`is_gripper_holding_item`, end-effector force (and |ΔF| vs. a baseline taken at the
last motion start), current motion status.

### Capture & tasks (`tasks.py`)

- "Capture current pose" → creates a target from the live hand pose: point (with
  `object_offset_m` applied forward along gripper axis), constraint inferred from the
  orientation class (if `other`, nearest of the two, with a warning).
- Task JSON (`--tasks` path, default `./arm_tasks.json`):

```json
{"tasks": [{
  "name": "lab_table_drop",
  "frame": "body_relative",
  "target": {"forward_m": 0.75, "left_m": 0.0, "height_m": 0.74},
  "constraint": {"mode": "top_down", "angle_deg": 0},
  "clearance_m": 0.10, "object_offset_m": 0.05, "contact_n": 8.0,
  "action": "place",
  "waypoint": null,
  "notes": ""
}]}
```

- Stored **body-relative** (forward/left in flat_body, height above ground) so a task
  replays when Spot stands at a similar spot, and maps 1:1 onto `spot_deliver` targets
  later. Loading a task places its target in the current odom frame relative to the
  robot's current pose.
- `action`: `place` (move → contact → open → retract → stow) or `pose` (move only).
  "Run task" button executes it.

### UI layout (text sketch)

```
┌ top bar: [Observe ● | Take control] [own e-stop ☐]  Power ● E-stop ● Battery 97%  lease: tablet  [■ STOP] ┐
├──────────────────────────── 3D view (odom) ──────────────────────┬──── side panel ──────────────┤
│ point cloud (colour by height), Spot model, hand axes,           │ Live: height 0.74 m  fwd 0.71 │
│ ghost gripper at target, reach circle on the ground              │ orient top_down 3°  grip 0%   │
│ click = set target                                               │ force |ΔF| 1.2 N  holding no  │
│ [Refresh scan] [Auto ☐] sources ☑lidar ☑body ☐hand               │ Target: x y h  [Capture]      │
├──────────────────────────────────────────────────────────────────┤ Constraint (•)top-down ( )side│
│ hand camera image (click = target)                               │ angle [ 0 ]°  clearance 0.10  │
└──────────────────────────────────────────────────────────────────┤ [Move] [Contact] [Open][Close]│
                                                                   │ Jog ↑↓←→ R/F Q/E  step 2cm    │
                                                                   │ [Stand] [Crouch] [Sit] [Stow] │
                                                                   │ Tasks: list [Save] [Run] [Del]│
                                                                   └───────────────────────────────┘
```

### Testing

- Unit (no robot): `orientation_quat` for both modes and angles; pre-pose/offset
  math; reach check; ground estimate (move existing tests); voxel downsample + crop;
  pixel deprojection with a synthetic depth image; task schema round-trip and
  body-relative ↔ odom conversion; mode gating (FastAPI TestClient with a fake session
  → motion endpoints 409 in Observe).
- `spot_deliver` tests keep passing after the refactor.
- On robot, in order: Observe with tablet driving (readouts track the tablet's arm
  moves) → scan shows the table → Take control → Move top-down above tabletop →
  Contact → Open → Release (tablet re-takes) → sideways move toward a wall/box →
  capture + save + reload + run task.

## Decided by the user

- Approach A (standalone app, shared code in `src/utils/`).
- Constraint = end-effector orientation: top-down or sideways.
- Live scan in an unmapped room; click to target.
- Tablet can keep driving while the app reads state; used to find demo heights.

## Calls made by Claude (please check)

- Observe as default mode; tablet stays the e-stop unless "own e-stop" is ticked.
- Display in `odom`; tasks stored body-relative.
- One angle per constraint (top-down jaw rotation / sideways heading); no free 6-DoF.
- Hand-camera click targeting included in v1.
- No base walking to reach targets in v1; graphnav_viz migration to the shared
  session deferred.
- Move stops at hover height; Contact closes the gap. Task `height_m` = surface height.
- Own e-stop stays registered until the app exits, then sits and cuts power.
- One controlling browser tab (token); server on localhost unless `--host` is given.
- `spot_deliver` (from this session, uncommitted) is refactored onto `utils/arm.py`
  now, with its 19 tests as the guard. It gets committed first as its own commit
  before the arm_studio work starts.

## Left to the builder

Robot mesh vs. simple box model; colour scheme; exact voxel size/point cap after
measuring wifi throughput; keyboard bindings; file split inside `static/`.
