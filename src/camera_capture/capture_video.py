"""Capture video from Spot's front (body) cameras and the hand camera, to
evaluate video quality and bandwidth before building a real streaming pipeline.

Spot's base SDK has NO continuous video stream. The ImageService serves single
frames that you poll. The only built-in "compression" is requesting JPEG frames
(`FORMAT_JPEG` + `quality_percent`) instead of raw — that is the equivalent of a
"compressed image topic". True H.264/WebRTC video is only available on the
*Spot CAM* payload, not the body or hand cameras.

This tool polls JPEG frames in a loop, records per-frame size / achieved FPS /
bandwidth so you can judge what a stream would cost, and stitches the frames into
an .mp4 per camera (plus a couple of sample stills) so you can eyeball quality.

Frames are buffered as their original (compressed) bytes and only decoded when
the video is written at the end, so even long max-FPS runs stay light on RAM and
the mp4 plays back at the actually-measured frame rate.

Usage (from repo root):

    source .venv/bin/activate && source .env
    PYTHONPATH=src python -m camera_capture.capture_video $SPOT_IP --preset both --seconds 10

    # Front body cameras only, JPEG quality 50, unthrottled (max FPS):
    PYTHONPATH=src python -m camera_capture.capture_video $SPOT_IP \
        --preset front --seconds 8 --fps 0 --quality 50
"""

from __future__ import annotations

import argparse
import os
import statistics
import sys
import time
from dataclasses import dataclass, field

import cv2  # top-level so VideoWriter codecs register once
import numpy as np

from bosdyn.api import image_pb2
from bosdyn.client.image import ImageClient, build_image_request

# Inherit the shared connect() (SDK + auth + time sync).
from utils.utils import connect

# Source presets. Front body cameras are grayscale fisheye; the hand camera is
# RGB color. (Spot also has back/left/right fisheye if you want full coverage.)
PRESETS = {
    'frontleft': ['frontleft_fisheye_image'],
    'front': ['frontleft_fisheye_image', 'frontright_fisheye_image'],
    'hand': ['hand_color_image'],
    'both': ['frontleft_fisheye_image', 'frontright_fisheye_image', 'hand_color_image'],
    'all': [
        'frontleft_fisheye_image', 'frontright_fisheye_image',
        'left_fisheye_image', 'right_fisheye_image', 'back_fisheye_image',
        'hand_color_image',
    ],
}

# The body fisheye cameras are mounted rotated, so raw frames come out sideways.
# These 90-degree rotations make the recorded video look upright. The hand camera
# is already upright. Pass rotate=False to record exactly what the API returns.
ROTATIONS = {
    'frontleft_fisheye_image': cv2.ROTATE_90_CLOCKWISE,
    'frontright_fisheye_image': cv2.ROTATE_90_CLOCKWISE,
    'right_fisheye_image': cv2.ROTATE_180,
}


@dataclass
class SourceStats:
    """Running stats + buffered (still-compressed) frames for one camera."""
    name: str
    frame_sizes: list = field(default_factory=list)   # bytes per frame (as received)
    images: list = field(default_factory=list)        # list of image_pb2.Image
    width: int = 0
    height: int = 0
    pixel_format: str = ''

    @property
    def n(self) -> int:
        return len(self.frame_sizes)

    def summary(self, wall_seconds: float) -> str:
        if self.n == 0:
            return f'  {self.name}: no frames captured'
        sizes = self.frame_sizes
        avg = statistics.mean(sizes)
        med = statistics.median(sizes)
        fps = self.n / wall_seconds if wall_seconds > 0 else 0.0
        mbps = (avg * 8 * fps) / 1e6  # bandwidth if you streamed these frames as-is
        return (
            f'  {self.name}: {self.width}x{self.height} {self.pixel_format}\n'
            f'      frames={self.n}  MAX_FPS={fps:.1f}\n'
            f'      frame size  avg={avg/1024:.1f}KB  med={med/1024:.1f}KB  '
            f'min={min(sizes)/1024:.1f}KB  max={max(sizes)/1024:.1f}KB\n'
            f'      stream bandwidth @{fps:.1f}fps ~ {mbps:.2f} Mbps'
        )


def decode_image(img) -> np.ndarray:
    """Decode an image_pb2.Image (JPEG or raw) into a BGR uint8 array."""
    if img.format == image_pb2.Image.FORMAT_JPEG:
        buf = np.frombuffer(img.data, dtype=np.uint8)
        decoded = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
    else:  # FORMAT_RAW
        if img.pixel_format == image_pb2.Image.PIXEL_FORMAT_RGB_U8:
            decoded = np.frombuffer(img.data, dtype=np.uint8).reshape(img.rows, img.cols, 3)
            decoded = cv2.cvtColor(decoded, cv2.COLOR_RGB2BGR)
        else:  # greyscale u8
            decoded = np.frombuffer(img.data, dtype=np.uint8).reshape(img.rows, img.cols)
    if decoded is None:
        raise ValueError('Failed to decode frame')
    if decoded.ndim == 2:
        decoded = cv2.cvtColor(decoded, cv2.COLOR_GRAY2BGR)
    return decoded


def capture_loop(image_client, sources, seconds, fps=0.0, quality=75.0,
                 image_format=image_pb2.Image.FORMAT_JPEG, pixel_format=None):
    """Poll the given sources for `seconds`. fps<=0 means unthrottled (max FPS).

    pixel_format (image_pb2.Image.PixelFormat) forces a format on every source,
    e.g. PIXEL_FORMAT_RGB_U8 to pull the front fisheye cameras in color. None
    leaves each source at its default (grayscale for the fronts).

    Returns (stats_by_source: dict[str, SourceStats], wall_seconds: float).
    """
    requests = [build_image_request(s, quality_percent=quality, image_format=image_format,
                                    pixel_format=pixel_format)
                for s in sources]
    stats = {s: SourceStats(name=s) for s in sources}
    period = 1.0 / fps if fps and fps > 0 else 0.0

    start = time.time()
    end = start + seconds
    next_tick = start
    while time.time() < end:
        for resp in image_client.get_image(requests):
            st = stats[resp.source.name]
            img = resp.shot.image
            st.images.append(img)
            st.frame_sizes.append(len(img.data))
            st.width, st.height = img.cols, img.rows
            st.pixel_format = image_pb2.Image.PixelFormat.Name(img.pixel_format)
        if period > 0:
            next_tick += period
            sleep = next_tick - time.time()
            if sleep > 0:
                time.sleep(sleep)
    return stats, time.time() - start


# Container -> (fourcc codec, file extension). MP4 uses MPEG-4 Part 2; AVI uses
# XVID (good compression, very compatible).
CONTAINERS = {
    'mp4': ('mp4v', '.mp4'),
    'avi': ('XVID', '.avi'),
}


def write_video(stats: SourceStats, path: str, fps: float, rotate: bool = True,
                fourcc: str = 'mp4v') -> bool:
    """Decode buffered frames and write a video at the given fps."""
    if not stats.images:
        return False
    rot = ROTATIONS.get(stats.name) if rotate else None
    first = decode_image(stats.images[0])
    if rot is not None:
        first = cv2.rotate(first, rot)
    h, w = first.shape[:2]
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*fourcc), max(fps, 1.0), (w, h))
    if not writer.isOpened():
        return False
    for img in stats.images:
        frame = decode_image(img)
        if rot is not None:
            frame = cv2.rotate(frame, rot)
        if frame.shape[:2] != (h, w):
            frame = cv2.resize(frame, (w, h))
        writer.write(frame)
    writer.release()
    return True


def write_outputs(stats_by_source, sources, wall, outdir, rotate=True, label='',
                  container='mp4'):
    """Write one video + one sample still per source; print the paths."""
    os.makedirs(outdir, exist_ok=True)
    fourcc, ext = CONTAINERS[container]
    print(f'\n=== Output files{(" " + label) if label else ""} ===')
    for s in sources:
        st = stats_by_source[s]
        if not st.images:
            continue
        fps = st.n / wall if wall > 0 else 1.0
        vid = os.path.join(outdir, f'{s}{ext}')
        if write_video(st, vid, fps, rotate=rotate, fourcc=fourcc):
            print(f'  video: {vid}  ({st.n} frames @ {fps:.1f}fps)')
        still = os.path.join(outdir, f'{s}_sample.jpg')
        mid = decode_image(st.images[len(st.images) // 2])
        rot = ROTATIONS.get(s) if rotate else None
        if rot is not None:
            mid = cv2.rotate(mid, rot)
        cv2.imwrite(still, mid)
        print(f'  still: {still}')


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('hostname', nargs='?', default=os.environ.get('SPOT_IP'),
                   help='Spot hostname/IP (default: $SPOT_IP)')
    p.add_argument('--preset', choices=sorted(PRESETS), default='both',
                   help='Camera set to capture (default: both = front + hand)')
    p.add_argument('--sources', nargs='+', help='Explicit image sources (overrides --preset)')
    p.add_argument('--seconds', type=float, default=10.0, help='Capture duration (default: 10)')
    p.add_argument('--fps', type=float, default=15.0,
                   help='Target poll rate; 0 = unthrottled / max FPS (default: 15)')
    p.add_argument('--quality', type=float, default=75.0,
                   help='JPEG quality percent, 0-100 (default: 75)')
    p.add_argument('--format', choices=['jpeg', 'raw'], default='jpeg',
                   help='Request compressed JPEG or raw frames (default: jpeg)')
    p.add_argument('--color', action='store_true',
                   help='Force RGB pixel format on every source (front fisheye cams '
                        'support color if requested explicitly)')
    p.add_argument('--no-rotate', action='store_true',
                   help='Do not auto-rotate the fisheye sources')
    p.add_argument('--outdir', default='camera_capture_out', help='Output directory')
    p.add_argument('--container', choices=sorted(CONTAINERS), default='mp4',
                   help='Video container/codec: mp4 (mp4v) or avi (XVID) (default: mp4)')
    args = p.parse_args(argv)

    if not args.hostname:
        p.error('No hostname given and $SPOT_IP is not set.')

    sources = args.sources or PRESETS[args.preset]
    img_format = (image_pb2.Image.FORMAT_JPEG if args.format == 'jpeg'
                  else image_pb2.Image.FORMAT_RAW)

    print(f'Connecting to {args.hostname} ...')
    robot = connect(args.hostname, client_name='CameraCapture')
    image_client = robot.ensure_client(ImageClient.default_service_name)

    available = {s.name for s in image_client.list_image_sources()}
    missing = [s for s in sources if s not in available]
    if missing:
        print(f'WARNING: sources not advertised by the robot: {missing}', file=sys.stderr)
        sources = [s for s in sources if s in available]
    if not sources:
        print(f'No valid sources. Available: {sorted(available)}', file=sys.stderr)
        return 1

    fps_label = 'max (unthrottled)' if args.fps <= 0 else str(args.fps)
    print(f'Capturing {sources}')
    print(f'  format={args.format} quality={args.quality} target_fps={fps_label} '
          f'duration={args.seconds}s')

    pixel_format = image_pb2.Image.PIXEL_FORMAT_RGB_U8 if args.color else None

    try:
        stats, wall = capture_loop(image_client, sources, args.seconds,
                                   fps=args.fps, quality=args.quality,
                                   image_format=img_format, pixel_format=pixel_format)
    except KeyboardInterrupt:
        print('\nInterrupted.')
        return 1

    print(f'\n=== Capture stats ({wall:.1f}s wall) ===')
    for s in sources:
        print(stats[s].summary(wall))

    write_outputs(stats, sources, wall, args.outdir, rotate=not args.no_rotate,
                  container=args.container)

    print('\nNote: this is polled stills, not a real video stream. For low-latency '
          'H.264 streaming use the Spot CAM payload (bosdyn.client.spot_cam / WebRTC).')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
