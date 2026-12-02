# arm_studio

Browser workspace for Spot's arm (FastAPI backend, three.js frontend, no build
step). It shows the live hand pose and height, a point cloud of the scene and
the hand camera. You pick a target by clicking the cloud or the hand image,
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
| `--host` | `127.0.0.1` | bind address; `0.0.0.0` is an explicit opt-in |
| `--port` | `8090` | |
| `--tasks` | `./arm_tasks.json` | saved task file (a missing file is an empty list) |
| `--fake` | off | fake session and robot, `SPOT_IP` not needed |

Install the dependencies with `pip install -r src/arm_studio/requirements.txt`.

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
  stays registered until the server exits. On exit (Ctrl-C) the app does
  settle-then-cut: the robot sits and motor power is cut.

## Typical workflow

1. Observe: drive the arm with the tablet to a good pose and watch height and
   orientation in the Live panel, then Save (Capture) it as a task. Or:
2. Click the point cloud, or the hand-camera image, to set the target. Pick
   top-down or sideways and an angle (or leave "auto").
3. Take control, then Move. The hand stops at a hover point above the target
   (`clearance_m`, 10 cm by default).
4. Contact: descends along the hand axis until the force change exceeds
   `contact_n`. Open to release an object. Stow.

Jog buttons nudge the hand by 1, 2 or 5 cm (angle 5 degrees per step).

## Keyboard

| key | action |
|---|---|
| `Space` | STOP (once per press, not on auto-repeat; ignored while typing in a text field) |
| `W` / `S` | hand +x forward / back |
| `A` / `D` | hand +y left / right |
| `R` / `F` | hand up / down |
| `Q` / `E` | rotate -angle / +angle |

Jog keys need Control, do one jog per press (holding does not stream), and are
ignored while an input, select or textarea has focus or Ctrl/Alt/Meta is held.

## Safety

- STOP is pinned in the header and always visible. Space is STOP. `POST /api/stop`
  is always accepted. In Observe it only cancels any running motion; use the
  tablet to stop the robot.
- Motion needs Control, the tab's token, no e-stop, and no motion already running
  (one at a time).
- A sitting robot (body origin under 0.30 m above ground) refuses arm motions;
  use Stand first.
- Targets must be within 0.95 m horizontally of the body origin and at least
  0.03 m above the ground.
- Body height for arm commands follows the live body height, so crouching works.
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
PYTHONPATH=src python -m pytest -q src/arm_studio/tests src/utils/tests
```

## Tuning

To fill in after the on-robot run:

| value | where | default | tuned |
|---|---|---|---|
| `contact_n` | task / UI | 8 N | TBD |
| `object_offset_m` | task / UI | 0.05 m | TBD |
| `clearance_m` | task / UI | 0.10 m | TBD |
| `NOMINAL_BODY_ABOVE_GROUND_M` | `server.py` | 0.515 m (0.515 at stand 0, 0.364 at -0.15) | TBD |
