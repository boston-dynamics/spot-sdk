"""Delivery orchestration: (localize) → (go to A) → load → GraphNav to B → place.

Reusable primitives come from src/utils/utils.py; arm logic lives in place.py.
"""

from __future__ import annotations

import contextlib
import logging
import math

from bosdyn.client import frame_helpers
from bosdyn.client.lease import LeaseClient, LeaseKeepAlive
from bosdyn.client.math_helpers import SE2Pose
from bosdyn.client.robot_state import RobotStateClient

from utils import utils

from . import place
from .config import DeliverConfig, Target

LOG = logging.getLogger(__name__)


@contextlib.contextmanager
def _own_estop(robot):
    """Register this process as the (only) software e-stop endpoint.

    Replaces the robot's e-stop configuration, like graphnav_viz Live mode. If
    this process dies the endpoint times out and the robot cuts power safely.
    """
    from bosdyn.client.estop import EstopClient, EstopEndpoint, EstopKeepAlive
    client = robot.ensure_client(EstopClient.default_service_name)
    endpoint = EstopEndpoint(client, name='spot_deliver', estop_timeout=9.0)
    endpoint.force_simple_setup()
    keepalive = EstopKeepAlive(endpoint)
    keepalive.allow()
    try:
        yield keepalive
    finally:
        try:
            keepalive.settle_then_cut()
        finally:
            keepalive.shutdown()


def _approach(robot, t: Target) -> None:
    """Nudge the body (dx, dy, dyaw in the current body frame) after arriving."""
    if t.approach.is_noop():
        return
    state = robot.ensure_client(RobotStateClient.default_service_name).get_robot_state()
    odom_T_body = frame_helpers.get_se2_a_tform_b(
        state.kinematic_state.transforms_snapshot, frame_helpers.ODOM_FRAME_NAME,
        frame_helpers.GRAV_ALIGNED_BODY_FRAME_NAME)
    delta = SE2Pose(t.approach.dx_m, t.approach.dy_m, math.radians(t.approach.dyaw_deg))
    LOG.info('Approach nudge: dx=%.2f dy=%.2f dyaw=%.0f deg', t.approach.dx_m,
             t.approach.dy_m, t.approach.dyaw_deg)
    utils.walk_to_pose(robot, odom_T_body * delta, frame_name=frame_helpers.ODOM_FRAME_NAME,
                       timeout_sec=15.0)


def deliver(hostname: str, cfg: DeliverConfig, target: Target, *, from_wp: str | None = None,
            skip_upload: bool = False, place_only: bool = False, nav_only: bool = False,
            no_load: bool = False, no_release: bool = False, own_estop: bool = False) -> dict:
    robot = utils.connect(hostname, client_name='SpotDeliver')
    estop_cm = _own_estop(robot) if own_estop else contextlib.nullcontext()
    with estop_cm:
        utils.check_estop(robot)
        lease_client = robot.ensure_client(LeaseClient.default_service_name)
        lease_client.take()
        with LeaseKeepAlive(lease_client, must_acquire=True, return_at_exit=True):
            utils.power_on(robot)
            utils.stand(robot)
            try:
                return _run(robot, cfg, target, from_wp=from_wp, skip_upload=skip_upload,
                            place_only=place_only, nav_only=nav_only, no_load=no_load,
                            no_release=no_release)
            except BaseException:
                LOG.error('Aborting: stopping motion (robot stays standing).')
                place.safe_stop(robot)
                raise


def _run(robot, cfg: DeliverConfig, target: Target, *, from_wp, skip_upload, place_only,
         nav_only, no_load, no_release) -> dict:
    if not place_only:
        if not skip_upload:
            if cfg.graph is None:
                raise ValueError('config has no "graph"; pass --skip-upload if the robot '
                                 'already has the map loaded.')
            LOG.info('Uploading graph %s ...', cfg.graph)
            LOG.info('Upload: %s', utils.upload_graph_from_disk(robot, cfg.graph))
        resp = utils.localize_fiducial_nearest(robot)
        LOG.info('Localized at waypoint %s', resp.waypoint_id)
        if from_wp:
            LOG.info('Navigating to pickup waypoint %s ...', from_wp)
            utils.navigate_to_waypoint(robot, from_wp)

    if not no_load and not nav_only:
        place.load_object(robot)

    if not place_only:
        LOG.info('Navigating to %s (%s) ...', target.name, target.waypoint)
        utils.navigate_to_waypoint(robot, target.waypoint)
        _approach(robot, target)

    if nav_only:
        return {'navigated': True}

    params = place.PlaceParams(surface_height_m=target.surface_height_m, reach_m=target.reach_m,
                               object_offset_m=target.object_offset_m)
    result = place.place_object(robot, params, release=not no_release)
    LOG.info('Place result: %s', result)
    return result
