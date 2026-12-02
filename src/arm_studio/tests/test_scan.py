import numpy as np
from bosdyn.api import image_pb2
from bosdyn.client.math_helpers import SE3Pose

from arm_studio import scan


def test_voxel_dedups():
    pts = np.vstack([np.tile([1.0, 1.0, 0.5], (1000, 1)), [[2.0, 2.0, 0.5]]])
    out = scan.crop_and_voxel(pts, (0, 0), 0.0)
    assert out.shape == (2, 3) and out.dtype == np.float32


def test_crop_radius_and_z():
    pts = np.array([[7.0, 0, 0.5], [1.0, 0, 2.5], [1.0, 0, 0.5], [1.0, 0, -0.5]])
    out = scan.crop_and_voxel(pts, (0, 0), 0.0)
    assert out.shape == (1, 3)
    spread = np.stack([np.linspace(-3, 3, 100), np.zeros(100), np.full(100, 0.5)], 1)
    assert len(scan.crop_and_voxel(spread, (0, 0), 0.0, cap=10)) <= 10


def test_deproject_center():
    d = np.full((480, 640), 1.0)
    p = scan.deproject(d, 320, 240, 500, 500, 320, 240)
    assert np.allclose(p, [0, 0, 1])
    p = scan.deproject(d, 420, 240, 500, 500, 320, 240)
    assert abs(p[0] - 0.2) < 1e-6


def test_deproject_no_depth():
    d = np.zeros((480, 640))
    assert scan.deproject(d, 320, 240, 500, 500, 320, 240) is None
    d[238:243, 318] = 2.0
    p = scan.deproject(d, 320, 240, 500, 500, 320, 240)
    assert abs(p[2] - 2.0) < 1e-9


def depth_response(name, rows=10, cols=12, raw=2000, scale=1000.0, z_off=0.0):
    r = image_pb2.ImageResponse()
    r.source.name = name
    r.source.image_type = image_pb2.ImageSource.IMAGE_TYPE_DEPTH
    r.source.rows, r.source.cols = rows, cols
    r.source.depth_scale = scale
    pin = r.source.pinhole.intrinsics
    pin.focal_length.x = pin.focal_length.y = 10.0
    pin.principal_point.x, pin.principal_point.y = cols / 2, rows / 2
    r.shot.image.rows, r.shot.image.cols = rows, cols
    r.shot.image.pixel_format = image_pb2.Image.PIXEL_FORMAT_DEPTH_U16
    r.shot.image.format = image_pb2.Image.FORMAT_RAW
    r.shot.image.data = np.full((rows, cols), raw, np.uint16).tobytes()
    r.shot.frame_name_image_sensor = 'cam'
    r.shot.transforms_snapshot.child_to_parent_edge_map['odom'].parent_frame_name = ''
    e = r.shot.transforms_snapshot.child_to_parent_edge_map['cam']
    e.parent_frame_name = 'odom'
    e.parent_tform_child.position.z = z_off
    e.parent_tform_child.rotation.w = 1.0
    return r


class FakeImageClient:
    def get_image_from_sources(self, names, **kw):
        return [depth_response(n, z_off=0.0) for n in names if n == 'frontleft_depth']


class BadPC:
    def get_point_cloud_from_sources(self, names, **kw):
        raise RuntimeError('no lidar')

    def list_point_cloud_sources(self, **kw):
        raise RuntimeError('no lidar')


class FakeRobot:
    def ensure_client(self, name):
        return BadPC() if name == 'velodyne-point-cloud' else FakeImageClient()


def test_grab_scan_partial_failure():
    # Camera at odom origin looking down +z, depth 2 m: points at z=2, near body (0,0).
    body = SE3Pose(0, 0, 0, SE3Pose.from_matrix(np.eye(4)).rot)
    pts, counts, errors = scan.grab_scan(FakeRobot(), ['lidar', 'body'], body, 1.5)
    assert 'lidar' in errors and 'body' not in errors
    assert counts['body'] > 0 and counts['lidar'] == 0
    assert pts.shape[1] == 3 and len(pts) > 0


def test_point_from_hand_pixel():
    class IC:
        def get_image_from_sources(self, names, **kw):
            assert names == ['hand_depth_in_hand_color_frame']
            return [depth_response(names[0], z_off=1.0)]

    class R:
        def ensure_client(self, name):
            return IC()

    p = scan.point_from_hand_pixel(R(), 6, 5)
    assert np.allclose(p, [0, 0, 3.0])


def test_deproject_out_of_range():
    d = np.full((480, 640), 1.0)
    for u, v in [(-10, 240), (320, -10), (640, 240), (320, 480)]:
        assert scan.deproject(d, u, v, 500, 500, 320, 240) is None


class DupImageClient:
    def get_image_from_sources(self, names, **kw):
        return [depth_response(n) for n in names if n in ('frontleft_depth', 'hand_depth')]


class DupRobot:
    def ensure_client(self, name):
        return DupImageClient()


def test_grab_scan_combined_dedup_and_cap():
    body = SE3Pose(0, 0, 0, SE3Pose.from_matrix(np.eye(4)).rot)
    one, c1, _ = scan.grab_scan(DupRobot(), ['body'], body, 1.5)
    both, c2, _ = scan.grab_scan(DupRobot(), ['body', 'hand'], body, 1.5)
    assert c2['body'] > 0 and c2['hand'] > 0
    assert len(both) == len(one)  # identical points across sources deduped
    capped, _, _ = scan.grab_scan(DupRobot(), ['body', 'hand'], body, 1.5, cap=5)
    assert len(capped) <= 5
