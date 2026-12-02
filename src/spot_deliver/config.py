"""Delivery config schema and loader.

Example `deliver.yaml`:

    graph: recorded_graphs/upper_office/downloaded_graph
    targets:
      lab_table:
        waypoint: waypoint_42        # annotation name or full waypoint id
        surface_height_m: 0.74       # above the ground Spot stands on; 0.0 = floor
        reach_m: 0.75                # hand x forward of the body when placing
        approach: {dx_m: 0.3, dyaw_deg: 0}   # optional body-frame nudge after arriving
      hall_floor:
        waypoint: waypoint_7
        surface_height_m: 0.0

`graph` is resolved relative to the YAML file if it isn't absolute and doesn't
exist relative to the current directory.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Optional

import yaml

MIN_HEIGHT_M, MAX_HEIGHT_M = 0.0, 1.1     # Spot arm can place from floor to ~1.1 m.
MIN_REACH_M, MAX_REACH_M = 0.5, 0.95


@dataclasses.dataclass(frozen=True)
class Approach:
    dx_m: float = 0.0
    dy_m: float = 0.0
    dyaw_deg: float = 0.0

    def is_noop(self) -> bool:
        return self.dx_m == 0.0 and self.dy_m == 0.0 and self.dyaw_deg == 0.0


@dataclasses.dataclass(frozen=True)
class Target:
    name: str
    waypoint: str
    surface_height_m: float
    reach_m: float = 0.75
    # Distance from the hand frame origin down to the bottom of the held object.
    # The hand is first brought to surface + object_offset_m + clearance.
    object_offset_m: float = 0.05
    approach: Approach = Approach()

    @property
    def is_floor(self) -> bool:
        return self.surface_height_m < 0.3


@dataclasses.dataclass(frozen=True)
class DeliverConfig:
    graph: Optional[Path]
    targets: dict[str, Target]

    def target(self, name: str) -> Target:
        if name not in self.targets:
            raise KeyError(f'no target named {name!r}; known: {sorted(self.targets)}')
        return self.targets[name]


def _validate(t: Target) -> None:
    if not t.waypoint:
        raise ValueError(f'{t.name}: waypoint is required')
    if not MIN_HEIGHT_M <= t.surface_height_m <= MAX_HEIGHT_M:
        raise ValueError(f'{t.name}: surface_height_m must be in '
                         f'[{MIN_HEIGHT_M}, {MAX_HEIGHT_M}], got {t.surface_height_m}')
    if not MIN_REACH_M <= t.reach_m <= MAX_REACH_M:
        raise ValueError(f'{t.name}: reach_m must be in [{MIN_REACH_M}, {MAX_REACH_M}], '
                         f'got {t.reach_m}')
    if not 0.0 <= t.object_offset_m <= 0.4:
        raise ValueError(f'{t.name}: object_offset_m must be in [0, 0.4], got {t.object_offset_m}')
    if abs(t.approach.dx_m) > 2.0 or abs(t.approach.dy_m) > 2.0:
        raise ValueError(f'{t.name}: approach dx_m/dy_m must be within ±2 m')


def parse(raw: dict, base_dir: Optional[Path] = None) -> DeliverConfig:
    if not isinstance(raw, dict) or not isinstance(raw.get('targets'), dict) or not raw['targets']:
        raise ValueError('config needs a non-empty top-level "targets" mapping')

    graph = None
    if raw.get('graph'):
        graph = Path(raw['graph'])
        if not graph.is_absolute() and not graph.exists() and base_dir is not None:
            graph = base_dir / graph

    targets: dict[str, Target] = {}
    for name, entry in raw['targets'].items():
        if not isinstance(entry, dict):
            raise ValueError(f'{name}: target must be a mapping')
        if 'surface_height_m' not in entry:
            raise ValueError(f'{name}: surface_height_m is required')
        appr = entry.get('approach') or {}
        t = Target(
            name=str(name),
            waypoint=str(entry.get('waypoint') or ''),
            surface_height_m=float(entry['surface_height_m']),
            reach_m=float(entry.get('reach_m', 0.75)),
            object_offset_m=float(entry.get('object_offset_m', 0.05)),
            approach=Approach(dx_m=float(appr.get('dx_m', 0.0)),
                              dy_m=float(appr.get('dy_m', 0.0)),
                              dyaw_deg=float(appr.get('dyaw_deg', 0.0))),
        )
        _validate(t)
        targets[t.name] = t
    return DeliverConfig(graph=graph, targets=targets)


def load(path: str | Path) -> DeliverConfig:
    path = Path(path)
    return parse(yaml.safe_load(path.read_text()), base_dir=path.parent)
