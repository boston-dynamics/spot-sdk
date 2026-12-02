"""Deliver a held object to a target and place it at the target's height.

    PYTHONPATH=src python -m spot_deliver.cli $SPOT_IP --config deliver.yaml --to lab_table \\
        [--from waypoint_3] [--skip-upload] [--place-only] [--nav-only] [--no-release]

Start with `--place-only` in open space to test the arm before driving anywhere.
"""

from __future__ import annotations

import argparse
import sys

from bosdyn.client.util import add_base_arguments, setup_logging

from . import app, config


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    add_base_arguments(parser)
    parser.add_argument('--config', required=True, help='Path to deliver YAML.')
    parser.add_argument('--to', required=True, dest='target', help='Target name in the config.')
    parser.add_argument('--from', dest='from_wp', default=None,
                        help='Waypoint (name or id) to walk to first and load the object there.')
    parser.add_argument('--skip-upload', action='store_true',
                        help='Robot already has the graph; only localize.')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--place-only', action='store_true',
                      help='No GraphNav at all: load and place right where the robot stands.')
    mode.add_argument('--nav-only', action='store_true',
                      help='Navigate (and approach) only; no arm motion.')
    parser.add_argument('--no-load', action='store_true',
                        help='Object is already in the gripper; skip the open/close prompt.')
    parser.add_argument('--no-release', action='store_true',
                        help='Descend and detect contact but keep holding the object.')
    parser.add_argument('--own-estop', action='store_true',
                        help='Register this process as the software e-stop (replaces the '
                             "tablet's). Power is cut (after sitting) when the script exits.")
    options = parser.parse_args()
    setup_logging(options.verbose)

    cfg = config.load(options.config)
    target = cfg.target(options.target)
    app.deliver(options.hostname, cfg, target, from_wp=options.from_wp,
                skip_upload=options.skip_upload, place_only=options.place_only,
                nav_only=options.nav_only, no_load=options.no_load,
                no_release=options.no_release, own_estop=options.own_estop)
    return 0


if __name__ == '__main__':
    sys.exit(main())
