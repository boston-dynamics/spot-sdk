"""Saved arm-task file schema and body-relative <-> odom conversion.

A task target is stored body-relative: forward/left in the gravity-aligned
flat_body frame (x forward, y left) and height_m as the surface height above
the ground Spot stands on. This lets a task replay when Spot stands at a
similar spot.
"""
import json
import os
from typing import Literal, Optional

import numpy as np
from bosdyn.client.math_helpers import SE3Pose
from pydantic import BaseModel, model_validator


class BodyTarget(BaseModel):
    forward_m: float
    left_m: float
    height_m: float


class ConstraintModel(BaseModel):
    mode: Literal['top_down', 'sideways']
    angle_deg: float = 0.0


class ArmTask(BaseModel):
    name: str
    frame: Literal['body_relative'] = 'body_relative'
    target: BodyTarget
    constraint: ConstraintModel
    clearance_m: float = 0.10
    object_offset_m: float = 0.05
    contact_n: float = 8.0
    action: Literal['place', 'pose'] = 'place'
    waypoint: Optional[str] = None
    notes: str = ''


class TaskFile(BaseModel):
    tasks: list[ArmTask] = []

    @model_validator(mode='after')
    def _unique_names(self):
        names = [t.name for t in self.tasks]
        dups = sorted({n for n in names if names.count(n) > 1})
        if dups:
            raise ValueError(f'duplicate task names: {dups}')
        return self


def load_tasks(path: str) -> TaskFile:
    """Load a task file. A missing file yields an empty TaskFile."""
    if not os.path.exists(path):
        return TaskFile(tasks=[])
    with open(path, 'r', encoding='utf-8') as f:
        return TaskFile.model_validate_json(f.read())


def save_tasks(path: str, tf: TaskFile) -> None:
    """Atomically write a task file (temp file + replace), 2-space JSON."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(json.dumps(tf.model_dump(mode='json'), indent=2) + '\n')
    os.replace(tmp, path)


def to_odom(t: BodyTarget, odom_T_flat_body: SE3Pose, ground_z_odom: float) -> np.ndarray:
    """Body-relative target -> odom-frame point (x, y, z)."""
    x, y, _ = odom_T_flat_body.transform_point(t.forward_m, t.left_m, 0.0)
    return np.array([x, y, ground_z_odom + t.height_m], dtype=float)


def from_odom(p_odom, odom_T_flat_body: SE3Pose, ground_z_odom: float) -> BodyTarget:
    """Odom-frame point -> body-relative target (inverse of to_odom)."""
    p = np.asarray(p_odom, dtype=float).reshape(3)
    fwd, left, _ = odom_T_flat_body.inverse().transform_point(p[0], p[1], p[2])
    return BodyTarget(forward_m=float(fwd), left_m=float(left),
                      height_m=float(p[2] - ground_z_odom))
