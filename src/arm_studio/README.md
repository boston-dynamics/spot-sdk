# arm_studio

Browser workspace for Spot's arm (FastAPI backend, three.js frontend, no build
step). It shows the live hand pose and height, a point cloud of the scene and
the hand camera, with a simple Spot model (body, legs bent to the real foot
positions, arm out to the hand). You place a marker by clicking the cloud or the
hand image (or with "Marker"), drag its arrows into place, and Commit it,
choose how the hand approaches (top-down or sideways), then Move, Contact, Open
and Stow. Poses can be saved as body-relative task files and replayed later.

## Run

```bash
source .venv/bin/activate && source .env

PYTHONPATH=src python -m arm_studio.server $SPOT_IP             # http://127.0.0.1:8090
PYTHONPATH=src python -m arm_studio.server --fake               # no robot, synthetic floor/box world
PYTHONPATH=src python -m arm_studio.server $SPOT_IP --host 0.0.0.0 --port 8090 --tasks ./arm_tasks.json
```

| flag | default | meaning |
|---|---|---|
| `--host` | `127.0.0.1` | bind address; `0.0.0.0` is an explicit opt-in (see the warning below) |
| `--port` | `8090` | |
| `--tasks` | `./arm_tasks.json` | saved task file (a missing file is an empty list) |
| `--fake` | off | fake session and robot, `SPOT_IP` not needed |

Install the dependencies with `pip install -r src/arm_studio/requirements.txt`.

> **Warning: there is no authentication.** With `--host 0.0.0.0` any client on
> the network can open the app, press Take control (or Take over) and move the
> robot. Only bind to a non-loopback address on a network you trust.

## Modes

The app starts in Observe. Reads (state, scan, hand image, saved tasks, capture
of the current pose) never need a lease.

| mode | lease | e-stop | allowed |
|---|---|---|---|
| Observe (default) | none | the tablet's, untouched | all reads, capture, edit tasks. The tablet can keep driving. |
| Control | taken, with keepalive | the tablet's, still active | all motion |
| Control + own e-stop | as above | this app registers as the e-stop (tick "own e-stop" before Take control) | as above, plus Settle then cut / Hard cut / Allow buttons |

- Release returns the lease so the tablet can take it back. If the tablet takes
  the lease, the app drops back to Observe on its own (polled every second).
- Only the browser tab that took control can move the robot; other tabs stay
  read-only. If that tab went away, "Take over" (force) rotates the token.
- Own e-stop is only offered when no other e-stop endpoint is checking in. It
  stays registered until the server exits. On exit (Ctrl-C) the app stops any
  running motion, returns the lease, then does settle-then-cut: the robot sits
  and motor power is cut.
- While the app is the e-stop, Settle then cut and Hard cut work from any tab
  and without Control (after Release or a lost lease the app may be the only
  e-stop). Allow (re-enable after a cut) needs Control.

## Typical workflow

1. Observe: drive the arm with the tablet to a good pose and watch height and
   orientation in the Live panel, then Save (Capture) it as a task. Or:
2. Press "Marker" (or click the point cloud or the hand-camera image) to get an
   orange marker sphere. Drag its arrows (red = forward, green = left, blue = up,
   1 cm snap) or type x / y / h, then Commit. Move stays disabled until you
   commit. Pick top-down or sideways and an angle (or leave "auto").
3. Take control, then Move. The hand stops at a hover point above the target
   (`clearance_m`, 10 cm by default).
4. Contact: descends along the hand axis until the force change exceeds
   `contact_n`. Open to release an object. Stow.

Jog buttons nudge the hand by 1, 2 or 5 cm (angle 5 degrees per step).

## Picking an object

Spot's own grasp service does the pick: it plans the grasp, walks closer if it
needs to, closes the gripper, and the arm goes to carry. "gripper: any" (the
default) lets Spot choose; top-down / sideways constrain it (about 10 degrees),
which can leave Spot with no grasp. The status line shows the live grasp stage;
Spot gives up after 15 s of searching (aim at the object, get closer, or use
"any"), and a failed or timed-out grasp is cancelled on the robot.
Two ways to point at the object:

- **Look down** (Body / arm panel, or next to the camera picker): the hand goes
  high in front of the body (0.75 m ahead, 0.25 m above the body origin) with
  its camera pitched 60 degrees down at the floor ahead, like the tablet's pick
  view, and the hand camera opens in "click = pick". Then click the object.
- **Camera click.** The Cameras panel shows the hand, front-right and front-left
  cameras side by side, live (front cameras upright; front-right comes first
  because the front cameras are cross-eyed: front-right sees the left side).
  Click a view to make it the active camera (outlined); clicks, Detect and Auto
  pick use the active one. Untick "all cameras" to show only the active one.
  Set "click = pick", click the object. Body cameras can only pick; "click =
  marker" needs the hand camera's depth.
- **Ghost object.** In the Object panel, "On scan" then click the top of the
  object in the scan (or "In front" for one on the floor 0.8 m ahead). Set its
  size in cm (the top stays put), drag its arrows to fit the scan, then Pick.
  Spot aims along a ray through the box: straight down for top-down, horizontally
  from the arm side for sideways. "Use as target" instead sets the Move target
  to the box top, for the manual route (Move, Contact, Close).

Pick needs Control, motors on, and standing; STOP / Space cancels. The status
line shows `pick done` / `failed` with Spot's reason (for example
`grasp_planning_no_solution`), and Live "holding" shows the result.

## Object detection (YOLO)

Runs on this machine's GPU with YOLOE-11L, an open-vocabulary model: it looks
for whatever you type in **look for** (comma separated, e.g. `pliers, marker, cup,
food package`; Set or Enter). This matters for objects outside the 80 COCO classes
and for top-down views, where confidences are low (0.15-0.7 is normal), so every
detection is listed with its confidence; **min conf** (default 0.10) sets which get
boxes and which Auto pick may choose (dimmed ones can still be clicked).
In the Cameras panel:

- **Detect** grabs a fresh frame from the chosen camera, finds objects, and
  freezes the view with labelled boxes. Click a box (or its "Pick ..." button) and
  Spot grasps it, using exactly that frame. **Live** resumes the camera.
- **Auto pick** detects, then picks the most confident object of the class in the
  list ("any object" = the most confident of all).

Detections and auto picks are written to the Log window. Expect ~20-25 ms per
frame on an RTX 3070 (the first call loads the model, ~5 s); live detect runs at
~10-13 fps, limited by the camera over wifi. Carpet and other textures can give
weak false positives, so check the confidence.

Install (once, into the repo `.venv`; needs an NVIDIA driver with CUDA 12):

```bash
pip install torch==2.5.1 torchvision==0.20.1 --index-url https://download.pytorch.org/whl/cu121
pip install ultralytics
```

The weights (`yoloe-11l-seg.pt`, 70 MB, plus the `mobileclip_blt.ts` text
encoder, 570 MB) download to `~/.cache/arm_studio/` on first use; ultralytics also
pip-installs its `clip` package the first time. `detect.Detector(model=...)` takes
any ultralytics model, e.g. `yolo11n.pt` (COCO only, the class list is ignored).
Without these packages the rest of the app works; Detect answers 503. `--fake`
uses a stand-in detector (a bottle and a cup in every image).

## Demo: pick the cup, place at the box, come back

A one-button sequence on a recorded GraphNav map (Demo card, top of the side panel).

**Record the map once** (you drive with the tablet; recording only watches):

```bash
PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP status        # map on robot? tags in view?
PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP start         # at the start, tag in view
PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP waypoint start
#   ...walk to ~0.8 m in front of the box, facing it...
PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP waypoint box
#   ...walk back to the start...
PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP stop
PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP optimize      # shortcuts + anchoring
PYTHONPATH=src python -m utils.graphnav_record $SPOT_IP download recorded_graphs/demo
```

**Teach the box once** (after Load map, gripper empty): **Teach box** GraphNavs to the
`box` waypoint, raises the hand to look ahead (0.55 m forward, camera 30 deg down),
detects "box" in the hand and front cameras, measures it with depth, saves it to
`<map>/demo_box.json` relative to the `box` waypoint, and stows. Runs then use the saved
position: with the cup in hand the hand camera is blocked. Re-teach if the box moves.

**Run it:** Spot standing at the start (tag in view), cup ~1 m in front. Take control,
**Load map** (uploads `recorded_graphs/demo`, or `--map DIR`, and localizes on the tag),
choose **on the box** or **floor in front**, then **Run demo**:

1. look down, detect "cup", grasp it (skipped if Spot is already holding something,
   so a run that failed later can be resumed)
2. GraphNav to waypoint `box`
3. the taught box position; if none was taught, detect "box" in the front cameras (then
   the hand camera), and the camera's aligned depth inside the box gives its top height,
   centre and the face nearest Spot
4. step (odom walk) to 0.80 m (box) / 1.05 m (floor) from the box face, so the carried
   object stays clear of it
5. place with the tilt the object was grasped at (so it stays upright): lift, move over
   the point (0.15 m in from the near edge, or the floor 0.25 m in front of the box),
   lower until contact, open, back out, stow
6. GraphNav back to `start` (untick "walk back to start" to stay)

Every step shows in the motion line and the Log; STOP / Space stops the whole run. A step
that fails stops the run there with the reason. The pick assumes the
object stands on the floor.

## Walking (no GraphNav)

"Walk goal" (bottom left of the 3D view), then press on the floor where the robot
should stand and drag towards where it should face; release. A see-through body
shows the goal and the bar reads `fwd / left / turn` from the robot. Go walks
there in the odom frame with Spot's own walk command (built-in obstacle avoidance
on, no path planning). Esc or Cancel drops the goal.

- Goals more than 3 m away are refused (dashed ring). Speed is capped at
  0.5 m/s and 30 deg/s; the walk gives up after twice the expected time.
- The robot walks at normal stand height; the arm keeps its current pose.
- Needs Control, motors on, and standing. STOP / Space halts it.

## Keyboard

| key | action |
|---|---|
| `Space` | STOP (once per press, not on auto-repeat; ignored while typing in a text field) |
| `Esc` | drop the walk goal |
| `W` / `S` | hand forward / back (body heading, gravity-aligned `flat_body` x) |
| `A` / `D` | hand left / right (`flat_body` y) |
| `R` / `F` | hand up / down (`flat_body` z) |
| `Q` / `E` | rotate the hand about vertical by -angle / +angle |

Jog steps are in the gravity-aligned body frame, not along the hand's own axes.

Jog keys need Control, do one jog per press (holding does not stream), and are
ignored while an input, select or textarea has focus or Ctrl/Alt/Meta is held.

## Safety

- STOP is pinned in the header and always visible. Space is STOP. `POST /api/stop`
  is always accepted. In Observe it only cancels any running motion; use the
  tablet to stop the robot.
- Motion needs Control, the tab's token, no e-stop, and no motion already running
  (one at a time). STOP is honoured from the first moment of a Move or task run
  (including the stand/crouch wait), and a STOP pressed while a request is being
  checked cancels that request too.
- A sitting robot (body origin under 0.30 m above ground) refuses arm motions;
  use Stand first.
- Targets must be within 0.95 m horizontally of the body origin and at least
  0.03 m above the ground.
- Contact needs the hand top-down or sideways, travels at most 0.25 m, and its
  end point must pass the same reach check (it is kept 0.03 m above the ground).
- Body height for arm commands (Move, Contact, Jog, Stow, tasks) follows the live
  body height, so crouching works. Move still crouches to -0.15 for targets
  lower than 0.30 m. Stand height is limited to -0.2 .. 0.2 m.
- Sit with the arm out stows it first (and does not sit if the stow fails).
- Own e-stop cuts motor power when the server exits.

## Task file

`arm_tasks.json` (2-space JSON, written atomically):

```json
{
  "tasks": [
    {
      "name": "table_place",
      "frame": "body_relative",
      "target": {"forward_m": 0.71, "left_m": 0.05, "height_m": 0.74},
      "constraint": {"mode": "top_down", "angle_deg": 0.0},
      "clearance_m": 0.10,
      "object_offset_m": 0.05,
      "contact_n": 8.0,
      "action": "place",
      "waypoint": null,
      "notes": ""
    }
  ]
}
```

| key | meaning |
|---|---|
| `target` | `forward_m`/`left_m` in the gravity-aligned body frame (x forward, y left); `height_m` above the ground under Spot |
| `constraint` | `mode` is `top_down` or `sideways`; `angle_deg` is relative to the body heading |
| `clearance_m` | hover height before contact |
| `object_offset_m` | hand frame origin to the tip of the held object |
| `contact_n` | force change that counts as contact |
| `action` | `place` (move, contact, open, retract, stow) or `pose` (move to the hover pose only, no contact or stow) |
| `waypoint` | optional GraphNav waypoint note, not used by the app |

Task names must be unique. Targets are body-relative, so a task replays
wherever Spot stands at a similar spot relative to the surface. The
conversion to odom happens at run time from the live body pose and ground height.

## Tests

```bash
PYTHONPATH=src python -m pytest -q src/arm_studio/tests src/utils/tests src/spot_deliver/tests
```

## Tuning

To fill in after the on-robot run:

| value | where | default | tuned |
|---|---|---|---|
| `contact_n` | task / UI | 8 N | TBD |
| `object_offset_m` | task / UI | 0.05 m | TBD |
| `clearance_m` | task / UI | 0.10 m | TBD |
| `NOMINAL_BODY_ABOVE_GROUND_M` | `server.py` | 0.515 m (0.515 at stand 0, 0.364 at -0.15) | TBD |
