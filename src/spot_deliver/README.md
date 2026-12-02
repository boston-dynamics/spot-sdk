# spot_deliver

Carry an object in Spot's gripper from waypoint A to waypoint B on a recorded
GraphNav map, then put it down on a table or on the floor.

1. Upload the graph and localize on the nearest recorded fiducial.
2. Optional: GraphNav to the pickup waypoint (`--from`).
3. Open the gripper, wait for Enter while the operator puts the object in, close, carry.
4. GraphNav to the target waypoint, then an optional body-frame "approach" nudge.
5. With the gripper pointing down, move the hand above `surface_height_m`. Then
   descend at 4 cm/s until the end-effector force jumps by more than 8 N (contact).
   Open the gripper, retract, stow.

Heights are measured from the ground under Spot's feet. Floor targets
(`surface_height_m < 0.3`) crouch the body by 15 cm so the arm can reach.

## Config

See [`deliver.example.yaml`](deliver.example.yaml). Copy it next to your graph
(for example `recorded_graphs/<graph>/deliver.yaml`). To find waypoint names or
ids, click a waypoint in `graphnav_viz`. The waypoint's recorded heading is the
direction Spot faces when it arrives, so record it facing the table, or use
`approach.dyaw_deg`/`dx_m`.

| key | default | meaning |
|---|---|---|
| `waypoint` | required | annotation name or full id |
| `surface_height_m` | required | 0.0 = floor, ~0.74 = desk |
| `reach_m` | 0.75 | hand distance in front of the body (0.5–0.95) |
| `object_offset_m` | 0.05 | hand frame origin to bottom of the held object |
| `approach` | none | `{dx_m, dy_m, dyaw_deg}` body-frame move after arrival |

## Run

```bash
source .venv/bin/activate && source .env

# 1. Arm only, in open space, no navigation. --no-release keeps the object.
PYTHONPATH=src python -m spot_deliver.cli $SPOT_IP --config deliver.yaml --to hall_floor --place-only --no-release
PYTHONPATH=src python -m spot_deliver.cli $SPOT_IP --config deliver.yaml --to hall_floor --place-only

# 2. Navigation only: check that the arrival pose faces the table.
PYTHONPATH=src python -m spot_deliver.cli $SPOT_IP --config deliver.yaml --to lab_table --nav-only

# 3. Full delivery.
PYTHONPATH=src python -m spot_deliver.cli $SPOT_IP --config deliver.yaml --from waypoint_3 --to lab_table
```

**E-stop:** by default the tablet stays the e-stop. The script takes the lease
from the tablet, which keeps working as the e-stop. Use `--own-estop` only when
no tablet is connected. It replaces the e-stop configuration, and when the
script exits the robot sits and cuts power.

On any error or Ctrl-C, the script sends a stop command. The robot keeps
standing and the gripper is not opened.

## Tests

```bash
PYTHONPATH=src python -m pytest src/spot_deliver/tests
```
