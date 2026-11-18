"""Motion-enabled camera capture for video-quality / max-FPS evaluation.

Runs three 30s captures back-to-back, each measuring the MAX achievable frame
rate (unthrottled polling) for that camera set, while the robot moves:

  1. frontleft only   -- body pitches up/down a few times
  2. both front        -- body pitches up/down a few times
  3. hand camera       -- arm raised high above the body, gripper looking forward

Motion requires power, a lease, and an E-Stop. This script registers its OWN
software E-Stop endpoint with a keepalive (force_simple_setup) -- so it becomes
the sole E-Stop endpoint. Killing the script (Ctrl-C) drops the keepalive and
cuts motor power. Make sure no other E-Stop client needs to stay registered.

SAFETY: the robot stands, pitches, and extends the arm above its back. Keep the
area clear; you control the only E-Stop via this process. Ctrl-C to abort.

Usage (from repo root):

    source .venv/bin/activate && source .env
    PYTHONPATH=src python -m camera_capture.capture_motion $SPOT_IP \
        --seconds 30 --quality 75 --outdir camera_capture_motion
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time

from bosdyn import geometry
from bosdyn.api import basic_command_pb2, image_pb2
from bosdyn.client.estop import EstopClient, EstopEndpoint, EstopKeepAlive
from bosdyn.client.frame_helpers import GRAV_ALIGNED_BODY_FRAME_NAME
from bosdyn.client.image import ImageClient
from bosdyn.client.lease import LeaseClient, LeaseKeepAlive
from bosdyn.client.robot_command import (RobotCommandBuilder, RobotCommandClient,
                                         block_until_arm_arrives, blocking_stand)

from camera_capture.capture_video import capture_loop, write_outputs
from utils.utils import connect


def setup_estop(robot, name='CameraCaptureMotion', timeout_sec=9.0):
    """Ensure an E-Stop is in place. Returns a keepalive we own, or None.

    If the robot is NOT estopped, an endpoint is already registered and checking
    in (e.g. the BD tablet) — reuse it untouched and return None. Only if nothing
    is checking in do we register our own software endpoint (force_simple_setup
    can't run while motors are on anyway).
    """
    if not robot.is_estopped():
        print('  E-Stop already configured by another client (reusing it).')
        return None
    estop_client = robot.ensure_client(EstopClient.default_service_name)
    endpoint = EstopEndpoint(client=estop_client, name=name, estop_timeout=timeout_sec)
    endpoint.force_simple_setup()  # becomes the sole endpoint and checks in
    print('  Registered our own software E-Stop (Ctrl-C cuts power).')
    return EstopKeepAlive(endpoint)


def stand_pitch(cmd_client, pitch_rad=0.0, settle=1.5):
    """Send a stand command at the given body pitch (rad) and let it settle."""
    footprint_R_body = geometry.EulerZXY(yaw=0.0, roll=0.0, pitch=pitch_rad)
    cmd = RobotCommandBuilder.synchro_stand_command(footprint_R_body=footprint_R_body)
    cmd_client.robot_command(cmd)
    time.sleep(settle)


def pitch_loop(cmd_client, stop_event, up_rad=-0.5, settle=2.0):
    """Background thread: alternate looking up and level until stop_event is set.

    Negative pitch = nose/cameras up (matches utils.pitch_up convention).
    """
    look_up = True
    while not stop_event.is_set():
        stand_pitch(cmd_client, pitch_rad=up_rad if look_up else 0.0, settle=0.0)
        look_up = not look_up
        # Wait `settle`, but stay responsive to the stop event.
        stop_event.wait(settle)
    # Leave the body level on the way out.
    stand_pitch(cmd_client, pitch_rad=0.0, settle=0.0)


def raise_arm_forward(cmd_client, x=0.45, z=0.65, seconds=3.0):
    """Move the gripper high above the body, camera pointing forward (level)."""
    # Identity rotation in the gravity-aligned body frame -> hand x-axis (camera
    # bore) points forward and level. x forward, z up -> above the back.
    arm = RobotCommandBuilder.arm_pose_command(
        x, 0.0, z, 1.0, 0.0, 0.0, 0.0, GRAV_ALIGNED_BODY_FRAME_NAME, seconds)
    # Fully open so the gripper jaws swing clear of the hand camera's view.
    gripper = RobotCommandBuilder.claw_gripper_open_command()
    cmd = RobotCommandBuilder.build_synchro_command(gripper, arm)
    cmd_id = cmd_client.robot_command(cmd)
    block_until_arm_arrives(cmd_client, cmd_id, timeout_sec=seconds + 3.0)


def stow_arm(cmd_client):
    gripper = RobotCommandBuilder.claw_gripper_close_command()
    cmd_client.robot_command(gripper)
    time.sleep(0.5)
    cmd_id = cmd_client.robot_command(RobotCommandBuilder.arm_stow_command())
    block_until_arm_arrives(cmd_client, cmd_id, timeout_sec=5.0)


def run_pitch_scenario(image_client, cmd_client, sources, seconds, quality, label,
                       pixel_format=None):
    """Capture `sources` at max FPS while the body pitches up/down."""
    print(f'\n--- Scenario: {label} ({sources}) — pitching up/down ---')
    stop = threading.Event()
    thread = threading.Thread(target=pitch_loop, args=(cmd_client, stop), daemon=True)
    thread.start()
    try:
        stats, wall = capture_loop(image_client, sources, seconds, fps=0.0,
                                   quality=quality, pixel_format=pixel_format)
    finally:
        stop.set()
        thread.join(timeout=5.0)
    return stats, wall


def run_hand_scenario(image_client, cmd_client, seconds, quality):
    """Raise the arm high/forward, then capture the hand camera at max FPS."""
    print('\n--- Scenario: hand (arm raised high, looking forward) ---')
    stand_pitch(cmd_client, pitch_rad=0.0, settle=1.0)
    raise_arm_forward(cmd_client)
    try:
        stats, wall = capture_loop(image_client, ['hand_color_image'], seconds,
                                   fps=0.0, quality=quality)
    finally:
        stow_arm(cmd_client)
    return stats, wall


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('hostname', nargs='?', default=os.environ.get('SPOT_IP'),
                   help='Spot hostname/IP (default: $SPOT_IP)')
    p.add_argument('--seconds', type=float, default=30.0, help='Per-scenario duration (default: 30)')
    p.add_argument('--quality', type=float, default=75.0, help='JPEG quality percent (default: 75)')
    p.add_argument('--outdir', default='camera_capture_motion', help='Output directory')
    p.add_argument('--container', choices=['mp4', 'avi'], default='mp4',
                   help='Video container/codec: mp4 (mp4v) or avi (XVID) (default: mp4)')
    p.add_argument('--no-arm', action='store_true', help='Skip the hand/arm scenario')
    p.add_argument('--color', action='store_true',
                   help='Capture the front fisheye cameras in color (RGB) instead of '
                        'grayscale (the hand camera is always color)')
    args = p.parse_args(argv)

    if not args.hostname:
        p.error('No hostname given and $SPOT_IP is not set.')

    print(f'Connecting to {args.hostname} ...')
    robot = connect(args.hostname, client_name='CameraCaptureMotion')
    assert robot.has_arm(), 'Robot has no arm; the hand scenario needs one (use --no-arm).'

    image_client = robot.ensure_client(ImageClient.default_service_name)
    cmd_client = robot.ensure_client(RobotCommandClient.default_service_name)
    lease_client = robot.ensure_client(LeaseClient.default_service_name)

    print('Setting up E-Stop ...')
    estop_keepalive = setup_estop(robot)

    # Take the lease (the tablet may hold it; we're driving now).
    print('Taking body lease ...')
    lease_client.take()

    results = {}
    i_powered_on = False
    try:
        with LeaseKeepAlive(lease_client, must_acquire=False, return_at_exit=True):
            if not robot.is_powered_on():
                print('Powering on motors ...')
                robot.power_on(timeout_sec=20)
                assert robot.is_powered_on(), 'Power on failed.'
                i_powered_on = True
            else:
                print('Motors already on.')
            print('Standing ...')
            blocking_stand(cmd_client, timeout_sec=10)

            front_pf = image_pb2.Image.PIXEL_FORMAT_RGB_U8 if args.color else None

            # Scenario 1: front-left only, with pitch.
            s1, w1 = run_pitch_scenario(image_client, cmd_client,
                                        ['frontleft_fisheye_image'], args.seconds,
                                        args.quality, 'frontleft', pixel_format=front_pf)
            results['1_frontleft'] = (s1, w1, ['frontleft_fisheye_image'])

            # Scenario 2: both front cameras, with pitch.
            s2, w2 = run_pitch_scenario(
                image_client, cmd_client,
                ['frontleft_fisheye_image', 'frontright_fisheye_image'],
                args.seconds, args.quality, 'both front', pixel_format=front_pf)
            results['2_bothfront'] = (
                s2, w2, ['frontleft_fisheye_image', 'frontright_fisheye_image'])

            # Scenario 3: hand camera, arm raised.
            if not args.no_arm:
                s3, w3 = run_hand_scenario(image_client, cmd_client, args.seconds, args.quality)
                results['3_hand'] = (s3, w3, ['hand_color_image'])

            # Leave the body level and standing, as we found it.
            stand_pitch(cmd_client, pitch_rad=0.0, settle=1.0)
            if i_powered_on:
                print('\nWe powered on; powering off ...')
                robot.power_off(cut_immediately=False, timeout_sec=20)
            else:
                print('\nLeaving robot standing (it was already powered on).')
    except KeyboardInterrupt:
        print('\nInterrupted.', file=sys.stderr)
    finally:
        if estop_keepalive is not None:
            estop_keepalive.shutdown()

    # Stats + outputs (after power-down, using buffered frames).
    print('\n========== MAX-FPS RESULTS ==========')
    for key in sorted(results):
        stats, wall, sources = results[key]
        print(f'\n[{key}]  ({wall:.1f}s)')
        for s in sources:
            print(stats[s].summary(wall))
        write_outputs(stats, sources, wall, os.path.join(args.outdir, key), label=key,
                      container=args.container)

    print('\nDone. Videos + sample stills under:', args.outdir)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
