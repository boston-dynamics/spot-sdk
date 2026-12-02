import json
import math

import numpy as np
import pytest
from bosdyn.client.math_helpers import Quat, SE3Pose

from arm_studio import tasks
from arm_studio.tasks import ArmTask, BodyTarget, ConstraintModel, TaskFile

SPEC_JSON = """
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
"""


def _task(name='t1'):
    return ArmTask(name=name, target=BodyTarget(forward_m=0.5, left_m=0.1, height_m=0.3),
                   constraint=ConstraintModel(mode='sideways', angle_deg=15.0))


def test_roundtrip_json(tmp_path):
    path = tmp_path / 'tasks.json'
    spec_tf = TaskFile.model_validate(json.loads(SPEC_JSON))
    assert spec_tf.tasks[0].name == 'lab_table_drop'
    assert spec_tf.tasks[0].waypoint is None

    tasks.save_tasks(str(path), spec_tf)
    assert tasks.load_tasks(str(path)) == spec_tf

    tf = TaskFile(tasks=[_task('a'), _task('b')])
    tasks.save_tasks(str(path), tf)
    text = path.read_text()
    assert text.startswith('{\n  "tasks"')
    assert tasks.load_tasks(str(path)) == tf
    assert not (tmp_path / 'tasks.json.tmp').exists()


def test_missing_file_empty(tmp_path):
    assert tasks.load_tasks(str(tmp_path / 'nope.json')) == TaskFile(tasks=[])


def test_to_from_odom_roundtrip():
    body = SE3Pose(2.0, 1.0, 0.5, Quat.from_yaw(math.pi / 2))
    ground_z = 0.1
    t = BodyTarget(forward_m=0.75, left_m=-0.2, height_m=0.74)
    p = tasks.to_odom(t, body, ground_z)
    assert p.shape == (3,)
    back = tasks.from_odom(p, body, ground_z)
    assert back.forward_m == pytest.approx(0.75)
    assert back.left_m == pytest.approx(-0.2)
    assert back.height_m == pytest.approx(0.74)


def test_to_odom_yaw():
    body = SE3Pose(0.0, 0.0, 0.5, Quat.from_yaw(math.pi / 2))
    p = tasks.to_odom(BodyTarget(forward_m=1.0, left_m=0.0, height_m=0.0), body, 0.0)
    assert np.allclose(p, [0.0, 1.0, 0.0], atol=1e-9)


def test_duplicate_names_rejected():
    with pytest.raises(ValueError):
        TaskFile(tasks=[_task('same'), _task('same')])
