import numpy as np

from arm_studio import detect


def test_best_of():
    dets = [{'name': 'cup', 'conf': 0.5}, {'name': 'bottle', 'conf': 0.9},
            {'name': 'cup', 'conf': 0.7}]
    assert detect.best_of(dets, None)['conf'] == 0.9
    assert detect.best_of(dets, 'cup')['conf'] == 0.7
    assert detect.best_of(dets, 'zebra') is None
    assert detect.best_of([], None) is None


def test_decode_gray_jpeg_gives_three_channels():
    import cv2
    ok, buf = cv2.imencode('.jpg', np.full((40, 30), 128, np.uint8))
    img = detect.decode_jpeg(buf.tobytes())
    assert img.shape == (40, 30, 3)


def test_parse_classes():
    assert detect.parse_classes(' Pliers,  food   package ,,cup, pliers') == ['pliers', 'food package', 'cup']
    import pytest
    with pytest.raises(ValueError):
        detect.parse_classes(' , ')


def test_best_of_min_conf():
    dets = [{'name': 'cup', 'conf': 0.08}, {'name': 'marker', 'conf': 0.3}]
    assert detect.best_of(dets, 'cup', 0.1) is None
    assert detect.best_of(dets, None, 0.1)['name'] == 'marker'
