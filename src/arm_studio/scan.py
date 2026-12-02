"""Live lidar/depth points (odom frame) for the browser 3D view, and hand-pixel targeting."""
import numpy as np

from bosdyn.client.frame_helpers import get_a_tform_b
from bosdyn.client.image import depth_image_to_pointcloud, _depth_image_data_to_numpy

SOURCES = {
    'lidar': ['velodyne-point-cloud'],
    'body': ['frontleft_depth', 'frontright_depth', 'left_depth', 'right_depth', 'back_depth'],
    'hand': ['hand_depth'],
}
LIDAR_SERVICE = 'velodyne-point-cloud'
HAND_COLOR_DEPTH = 'hand_depth_in_hand_color_frame'


def crop_and_voxel(pts, center_xy, ground_z, *, radius=6.0, z_lo=-0.2, z_hi=2.0, voxel=0.02,
                   cap=150_000):
    """Crop to a cylinder around center_xy and a z band above ground, voxel-dedup, cap."""
    pts = np.asarray(pts, dtype=np.float64).reshape(-1, 3)
    if len(pts) == 0:
        return np.zeros((0, 3), np.float32)
    pts = pts[np.all(np.isfinite(pts), axis=1)]
    dxy = pts[:, :2] - np.asarray(center_xy, dtype=np.float64)
    keep = (np.hypot(dxy[:, 0], dxy[:, 1]) <= radius) & (pts[:, 2] >= ground_z + z_lo) & (
        pts[:, 2] <= ground_z + z_hi)
    pts = pts[keep]
    if len(pts) == 0:
        return np.zeros((0, 3), np.float32)
    keys = np.floor(pts / voxel).astype(np.int64)
    _, idx = np.unique(keys, axis=0, return_index=True)
    pts = pts[np.sort(idx)]
    if len(pts) > cap:
        pts = pts[np.linspace(0, len(pts) - 1, cap).astype(np.int64)]
    return pts.astype(np.float32)


def deproject(depth_m, u, v, fx, fy, cx, cy, win=5):
    """Camera-frame xyz of pixel (u, v) using the median of valid depths in a win x win window."""
    h, w = depth_m.shape[:2]
    if not (0 <= u < w and 0 <= v < h):
        return None
    r = win // 2
    patch = depth_m[max(0, v - r):min(h, v + r + 1), max(0, u - r):min(w, u + r + 1)]
    valid = patch[np.isfinite(patch) & (patch > 0)]
    if valid.size == 0:
        return None
    z = float(np.median(valid))
    return np.array([(u - cx) * z / fx, (v - cy) * z / fy, z])


def _to_odom(points, snapshot, sensor_frame):
    odom_T_sensor = get_a_tform_b(snapshot, 'odom', sensor_frame)
    if odom_T_sensor is None:
        raise ValueError(f'no transform odom <- {sensor_frame}')
    return np.asarray(odom_T_sensor.transform_cloud(points))


def _lidar_points(robot):
    client = robot.ensure_client(LIDAR_SERVICE)
    name = SOURCES['lidar'][0]
    try:
        resp = client.get_point_cloud_from_sources([name])
    except Exception:
        sources = client.list_point_cloud_sources()
        if not sources:
            raise
        resp = client.get_point_cloud_from_sources([sources[0].name])
    out = []
    for r in resp:
        pc = r.point_cloud
        pts = np.frombuffer(pc.data, dtype=np.float32).reshape(-1, 3)
        out.append(_to_odom(pts, pc.source.transforms_snapshot, pc.source.frame_name_sensor))
    return np.vstack(out) if out else np.zeros((0, 3))


def _depth_points(robot, names):
    client = robot.ensure_client('image')
    out = []
    for r in client.get_image_from_sources(names):
        pts = depth_image_to_pointcloud(r, min_dist=0.1, max_dist=8.0)
        if len(pts):
            out.append(_to_odom(pts, r.shot.transforms_snapshot, r.shot.frame_name_image_sensor))
    return np.vstack(out) if out else np.zeros((0, 3))


def grab_scan(robot, sources, odom_T_body, ground_z_odom, cap=150_000):
    """Returns (points odom Nx3 float32, per-source counts, per-source errors)."""
    center = (odom_T_body.x, odom_T_body.y)
    chunks, counts, errors = [], {}, {}
    for group in sources:
        counts[group] = 0
        try:
            if group == 'lidar':
                pts = _lidar_points(robot)
            else:
                pts = _depth_points(robot, SOURCES[group])
            pts = crop_and_voxel(pts, center, ground_z_odom, cap=cap)
            counts[group] = len(pts)
            chunks.append(pts)
        except Exception as e:  # one source failing must not sink the scan
            errors[group] = f'{type(e).__name__}: {e}'
    allp = np.vstack(chunks) if chunks else np.zeros((0, 3), np.float32)
    # Dedup overlapping sources and enforce the cap on the combined cloud.
    allp = crop_and_voxel(allp, center, ground_z_odom, cap=cap)
    return allp, counts, errors


def point_from_hand_pixel(robot, u, v):
    """Odom xyz for hand-color pixel (u, v), or None if there is no depth there."""
    client = robot.ensure_client('image')
    r = client.get_image_from_sources([HAND_COLOR_DEPTH])[0]
    intr = r.source.pinhole.intrinsics
    depth = _depth_image_data_to_numpy(r).astype(np.float64) / r.source.depth_scale
    p = deproject(depth, int(round(u)), int(round(v)), intr.focal_length.x, intr.focal_length.y,
                  intr.principal_point.x, intr.principal_point.y)
    if p is None:
        return None
    return _to_odom(p.reshape(1, 3), r.shot.transforms_snapshot,
                    r.shot.frame_name_image_sensor)[0]
