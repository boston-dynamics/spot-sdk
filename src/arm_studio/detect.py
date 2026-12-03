"""Object detection on camera images (ultralytics, on this machine's GPU).

Default model: YOLOE-11L, open vocabulary: it looks for the classes you type
("pliers, marker, cup"), which matters for everyday objects that are not in the
80 COCO classes, and for top-down views. A plain COCO model (e.g. yolo11n.pt) also
works; then the class list is ignored.

Detections are in the pixel frame of the image the UI shows (front body cameras are
already rotated upright), so a box centre can be sent straight to a pick. All
detections down to REPORT_CONF are returned; the UI filters by its own slider.

ultralytics / torch are imported lazily: the rest of arm_studio (and its tests, and
--fake mode, which uses FakeDetector) runs without them.
"""
from __future__ import annotations

import contextlib
import threading
from pathlib import Path
from typing import Optional

import numpy as np

DEFAULT_MODEL = 'yoloe-11l-seg.pt'    # open-vocabulary; ~70 MB + 570 MB text encoder (once)
DEFAULT_CLASSES = ['bottle', 'cup', 'can', 'marker', 'pen', 'pliers', 'scissors', 'tool',
                   'box', 'food package', 'phone', 'remote control', 'ball', 'toy']
WEIGHTS_DIR = Path.home() / '.cache' / 'arm_studio'
REPORT_CONF = 0.05                    # everything above this is returned (UI shows confidence)
IMG_SIZE = 640
MAX_CLASSES = 40


class DetectorUnavailable(RuntimeError):
    pass


def decode_jpeg(data: bytes) -> np.ndarray:
    import cv2
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)   # gray -> 3 channels
    if img is None:
        raise ValueError('could not decode image')
    return img


def parse_classes(text_or_list) -> list[str]:
    """'pliers, marker,, Cup ' -> ['pliers', 'marker', 'cup'] (deduplicated, in order)."""
    items = text_or_list.split(',') if isinstance(text_or_list, str) else list(text_or_list)
    out = []
    for s in items:
        s = ' '.join(str(s).strip().lower().split())
        if s and s not in out:
            out.append(s)
    if not out:
        raise ValueError('give at least one class to look for')
    if len(out) > MAX_CLASSES:
        raise ValueError(f'at most {MAX_CLASSES} classes')
    return out


def best_of(detections: list[dict], name: Optional[str], min_conf: float = 0.0) -> Optional[dict]:
    """Most confident detection (>= min_conf), optionally only of class `name`."""
    cands = [d for d in detections if name in (None, '', d['name']) and d['conf'] >= min_conf]
    return max(cands, key=lambda d: d['conf'], default=None)


@contextlib.contextmanager
def _weights_dir(path: Path):
    """Point ultralytics' asset lookup (e.g. the text encoder) at `path`, in memory only:
    the user's ultralytics settings file is not rewritten."""
    from ultralytics.utils import SETTINGS
    old = SETTINGS.get('weights_dir')
    dict.__setitem__(SETTINGS, 'weights_dir', path)
    try:
        yield
    finally:
        dict.__setitem__(SETTINGS, 'weights_dir', old)


class Detector:
    def __init__(self, model: str = DEFAULT_MODEL, classes=None):
        self.model_name = model
        self.classes = parse_classes(classes or DEFAULT_CLASSES)
        self._model = None
        self._applied = None               # class list the loaded model is set to
        self._lock = threading.Lock()      # one inference / class change at a time
        self.device = None

    @property
    def open_vocab(self) -> bool:
        name = Path(self.model_name).name.lower()
        return name.startswith('yoloe') or 'world' in name

    def _load(self):
        if self._model is not None:
            return self._model
        try:
            import torch
            import ultralytics
        except ImportError as e:
            raise DetectorUnavailable(
                'object detection needs torch + ultralytics in this venv '
                '(see src/arm_studio/README.md, "Object detection")') from e
        path = Path(self.model_name)
        if not path.is_absolute():
            WEIGHTS_DIR.mkdir(parents=True, exist_ok=True)
            path = WEIGHTS_DIR / path.name           # ultralytics downloads it here once
        self.device = 0 if torch.cuda.is_available() else 'cpu'
        name = path.name.lower()
        if name.startswith('yoloe'):
            self._model = ultralytics.YOLOE(str(path))
        elif 'world' in name:
            self._model = ultralytics.YOLOWorld(str(path))
        else:
            self._model = ultralytics.YOLO(str(path))
        return self._model

    def _apply_classes(self, model):
        if not self.open_vocab or self._applied == self.classes:
            return
        with _weights_dir(WEIGHTS_DIR):     # text encoder is downloaded / found there
            if Path(self.model_name).name.lower().startswith('yoloe'):
                model.set_classes(self.classes, model.get_text_pe(self.classes))
            else:
                model.set_classes(self.classes)
        self._applied = list(self.classes)

    def set_classes(self, classes) -> list[str]:
        with self._lock:
            self.classes = parse_classes(classes)
            return self.classes

    def detect(self, img: np.ndarray) -> list[dict]:
        """[{name, cls, conf, box: [x1, y1, x2, y2]}] in img pixels, most confident first."""
        with self._lock:
            model = self._load()
            self._apply_classes(model)
            res = model.predict(img, conf=REPORT_CONF, imgsz=IMG_SIZE, device=self.device,
                                verbose=False)[0]
        out = []
        for xyxy, conf, cls in zip(res.boxes.xyxy.tolist(), res.boxes.conf.tolist(),
                                   res.boxes.cls.tolist()):
            out.append({'name': res.names[int(cls)], 'cls': int(cls), 'conf': round(conf, 3),
                        'box': [round(v, 1) for v in xyxy]})
        return sorted(out, key=lambda d: -d['conf'])


class FakeDetector:
    """--fake / tests: a bottle, a cup, a box and a faint marker in any image."""
    model_name = 'fake'
    device = 'none'
    open_vocab = True

    def __init__(self):
        self.classes = list(DEFAULT_CLASSES)

    def set_classes(self, classes) -> list[str]:
        self.classes = parse_classes(classes)
        return self.classes

    def detect(self, img: np.ndarray) -> list[dict]:
        h, w = img.shape[:2]
        return [{'name': 'bottle', 'cls': 0, 'conf': 0.9,
                 'box': [w * 0.4, h * 0.3, w * 0.6, h * 0.7]},
                {'name': 'cup', 'cls': 1, 'conf': 0.5,
                 'box': [w * 0.1, h * 0.6, w * 0.2, h * 0.8]},
                {'name': 'box', 'cls': 8, 'conf': 0.3,
                 'box': [w * 0.3, h * 0.1, w * 0.7, h * 0.3]},
                {'name': 'marker', 'cls': 3, 'conf': 0.07,
                 'box': [w * 0.7, h * 0.4, w * 0.73, h * 0.55]}]
