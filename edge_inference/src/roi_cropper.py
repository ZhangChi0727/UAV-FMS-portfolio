"""Physical image crops for civil inspection. Coordinates are half-open pixel xyxy.

No image resizing, detector, policy, filesystem or network is involved here.
Crop detections must already be in decoded-crop pixels (not model input pixels).
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import math
from numbers import Integral, Real
from typing import NamedTuple

import numpy as np

from .offload_sim import Detection

Region = tuple[int, int, int, int]
Box = tuple[float, float, float, float]


def _int(value, name, low=1, high=None) -> int:
    if (isinstance(value, bool) or not isinstance(value, Integral)
            or value < low or (high is not None and value > high)):
        raise ValueError(f'{name}: invalid integer {value!r}')
    return int(value)


def _real(value, name, low=-math.inf, high=math.inf) -> float:
    if (isinstance(value, bool) or not isinstance(value, Real)
            or not math.isfinite(value) or not low <= value <= high):
        raise ValueError(f'{name}: invalid finite number {value!r}')
    return float(value)


@dataclass(frozen=True)
class ROIConfig:
    pad_ratio: float = 0.25
    min_crop_size: int = 128
    merge_iou_threshold: float = 0.2
    jpeg_quality: int = 85

    def __post_init__(self):
        _real(self.pad_ratio, 'pad_ratio', 0)
        _int(self.min_crop_size, 'min_crop_size')
        _real(self.merge_iou_threshold, 'merge_iou_threshold', 0, 1)
        _int(self.jpeg_quality, 'jpeg_quality', 0, 100)


class EncodedROI(NamedTuple):
    region_xyxy: Region
    jpeg_bytes: bytes
    byte_length: int


def _box(values: Sequence[float]) -> Box:
    x1, y1, x2, y2 = (_real(v, 'bbox') for v in values)
    if x1 >= x2 or y1 >= y2:
        raise ValueError('bbox: expected a nonempty xyxy box')
    return x1, y1, x2, y2


def _region(values: Region, width=None, height=None) -> Region:
    x1, y1, x2, y2 = (_int(v, 'region coordinate', 0) for v in values)
    if (x1 >= x2 or y1 >= y2 or (width is not None and x2 > width)
            or (height is not None and y2 > height)):
        raise ValueError('region: expected a nonempty crop within the frame')
    return x1, y1, x2, y2


def _clip(box, width, height):
    x1, y1, x2, y2 = box
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(width, x2), min(height, y2)
    return (x1, y1, x2, y2) if x1 < x2 and y1 < y2 else None


def _interval(lo, hi, limit, cfg):
    span = min(limit, max(cfg.min_crop_size, (hi - lo) * (1 + 2 * cfg.pad_ratio)))
    start = min(max(0, (lo + hi - span) / 2), limit - span)
    return math.floor(start), min(limit, math.ceil(start + span))


def _overlap(a, b):
    return (min(a[2], b[2]) - max(a[0], b[0]),
            min(a[3], b[3]) - max(a[1], b[1]))


def _iou(a, b):
    dx, dy = _overlap(a, b)
    if dx <= 0 or dy <= 0:
        return 0.
    intersection = dx * dy
    areas = (a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1])
    return intersection / (areas - intersection)


def _join(a, b, threshold):
    dx, dy = _overlap(a, b)
    if (dx == 0 and dy > 0) or (dy == 0 and dx > 0):
        return True  # Shared edge segment, not a single corner.
    return dx > 0 and dy > 0 and _iou(a, b) >= threshold


# [TRACEABILITY] Spec/Req: EDG-REQ-0042; offload_sim_spec §3. Candidates come
# from the policy, not the evaluator; convert to raster indices only after padding.
def build_roi_regions(boxes: Iterable[Sequence[float]], image_width: int, image_height: int,
                      config: ROIConfig = ROIConfig()) -> list[Region]:
    """Pad each visible candidate per side; shift inward before rounding outward.

    A frame smaller than the minimum uses its full extent along that axis.
    Merge to a fixed point: a bounding union can qualify for another merge.
    Lexicographic pair order makes the result independent of detector ordering.
    """
    width, height = _int(image_width, 'image_width'), _int(image_height, 'image_height')
    regions = []
    for raw in boxes:
        box = _clip(_box(raw), width, height)
        if box is None:
            continue
        x1, x2 = _interval(box[0], box[2], width, config)
        y1, y2 = _interval(box[1], box[3], height, config)
        regions.append((x1, y1, x2, y2))
    regions = sorted(set(regions))
    while True:
        pair = next(((i, j) for i, a in enumerate(regions) for j in range(i+1, len(regions))
                     if _join(a, regions[j], config.merge_iou_threshold)), None)
        if pair is None:
            return regions
        i, j = pair
        b, a = regions.pop(j), regions.pop(i)
        regions.append((min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])))
        regions.sort()


# [TRACEABILITY] Spec/Req: EDG-REQ-0042; offload_sim_spec §7. Return the
# exact bytes to decode for detection and to count as transmission payload.
def encode_roi_crops(image_bgr: np.ndarray, regions: Iterable[Region],
                     jpeg_quality: int) -> list[EncodedROI]:
    import cv2

    quality = _int(jpeg_quality, 'jpeg_quality', 0, 100)
    if (not isinstance(image_bgr, np.ndarray) or image_bgr.dtype != np.uint8
            or image_bgr.ndim != 3 or image_bgr.shape[2] != 3 or image_bgr.size == 0):
        raise ValueError('image_bgr: expected nonempty uint8 H x W x 3 raster')
    height, width = image_bgr.shape[:2]
    encoded = []
    for raw in regions:
        region = _region(raw, width, height)
        x1, y1, x2, y2 = region
        ok, buf = cv2.imencode('.jpg', image_bgr[y1:y2, x1:x2],
                               [cv2.IMWRITE_JPEG_QUALITY, quality])
        if not ok or buf is None or not buf.size:
            raise ValueError(f'JPEG encoding failed for {region}')
        data = buf.tobytes()
        encoded.append(EncodedROI(region, data, len(data)))
    return encoded


def _detection(d):
    if not isinstance(d, Detection) or not isinstance(d.class_id, str) or not d.class_id.strip():
        raise ValueError('expected Detection with a nonempty class name')
    return Detection(_box(d.bbox), d.class_id, _real(d.confidence, 'confidence', 0, 1))


def _priority(d):
    return -d.confidence, d.class_id, d.bbox


def remap_crop_detections(crop_detections: Iterable[Detection], region_xyxy: Region,
                          image_width: int, image_height: int) -> list[Detection]:
    """Clip to the crop's visible pixels, then translate; never round subpixel boxes."""
    width, height = _int(image_width, 'image_width'), _int(image_height, 'image_height')
    x, y, right, bottom = _region(region_xyxy, width, height)
    mapped = []
    for raw in crop_detections:
        d = _detection(raw)
        box = _clip(d.bbox, right-x, bottom-y)
        if box is not None:  # A translated, crop-clipped box is also in-frame.
            a, b, c, e = box
            mapped.append(Detection((x+a, y+b, x+c, y+e), d.class_id, d.confidence))
    return sorted(mapped, key=_priority)


def fuse_edge_and_roi_detections(edge_detections: Iterable[Detection],
                                 remapped_roi_detections: Iterable[Detection],
                                 regions: Iterable[Region], iou_threshold: float) -> list[Detection]:
    """Replace local detections whose centers are in the half-open transmitted area.

    Cloud is authoritative inside the ROI even when it returns no detections.
    Outside it, preserve local results without NMS. Resolve overlapping cloud
    predictions by same-class NMS in descending confidence, then bbox order.
    """
    threshold = _real(iou_threshold, 'iou_threshold', 0, 1)
    crops = [_region(r) for r in regions]

    def inside(d):
        a, b, c, e = d.bbox
        x, y = (a+c)/2, (b+e)/2
        return any(l <= x < r and t <= y < bot for l, t, r, bot in crops)

    local = [d for d in map(_detection, edge_detections) if not inside(d)]
    cloud = sorted((d for d in map(_detection, remapped_roi_detections) if inside(d)), key=_priority)
    kept = []
    for d in cloud:
        overlaps = (_iou(d.bbox, k.bbox) for k in kept if k.class_id == d.class_id)
        if not any(v > 0 and v >= threshold for v in overlaps):
            kept.append(d)
    return sorted(local + kept, key=_priority)
