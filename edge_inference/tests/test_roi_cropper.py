"""EDG-REQ-0042: geometry and payload tests; no model, network, or dataset."""
from dataclasses import FrozenInstanceError
from itertools import permutations

import cv2
import numpy as np
import pytest

from src.offload_sim import Detection
from src.roi_cropper import (
    ROIConfig, build_roi_regions, encode_roi_crops, fuse_edge_and_roi_detections,
    remap_crop_detections,
)


def test_default_config_and_empty_inputs():
    config = ROIConfig()
    assert (config.pad_ratio, config.min_crop_size, config.merge_iou_threshold,
            config.jpeg_quality) == (0.25, 128, 0.2, 85)
    with pytest.raises(FrozenInstanceError):
        config.pad_ratio = 0
    assert build_roi_regions([], 100, 80, config) == []
    assert encode_roi_crops(np.zeros((80, 100, 3), np.uint8), [], 85) == []
    assert remap_crop_detections([], (0, 0, 50, 40), 100, 80) == []


@pytest.mark.parametrize('box,frame,expected', [
    ((1, 1, 3, 3), (200, 150), (0, 0, 128, 128)),
    ((198, 148, 200, 150), (200, 150), (72, 22, 200, 150)),
    ((4, 4, 6, 6), (23, 17), (0, 0, 23, 17)),
])
def test_minimum_crop_size_at_frame_boundaries(box, frame, expected):
    assert build_roi_regions([box], *frame, ROIConfig()) == [expected]


def test_padding_uses_each_axis_and_rounds_outward():
    # 10 by 6 box: grow each side by 2.5 and 1.5 pixels, respectively.
    cfg = ROIConfig(min_crop_size=1, pad_ratio=.25)
    assert build_roi_regions([(16.25, 12.75, 26.25, 18.75)], 64, 32, cfg) == [
        (13, 11, 29, 21)]


def test_merge_iou_boundary_shared_edge_and_point_contact():
    cfg = ROIConfig(min_crop_size=1, pad_ratio=0, merge_iou_threshold=.5)
    a = (0, 0, 6, 4)
    b = (2, 0, 8, 4)  # IoU exactly 1/2, not just positive overlap
    c = (8, 1, 10, 4)  # shares a nonzero-length edge with b
    d = (10, 4, 12, 6)  # corner only
    for boxes in permutations([a, b, c, d]):
        got = build_roi_regions(boxes, 20, 20, cfg)
        assert set(got) == {(0, 0, 10, 4), d}
        assert got == build_roi_regions([a, b, c, d], 20, 20, cfg)
    assert len(build_roi_regions([a, (3, 0, 9, 4)], 20, 20, cfg)) == 2


def test_jpeg_bytes_decode_to_the_named_crop_without_mutation():
    image = np.zeros((32, 80, 3), dtype=np.uint8)
    regions = [(4, 2, 28, 18), (48, 8, 80, 32)]
    colors = [(18, 210, 82), (176, 12, 32)]
    for (x1, y1, x2, y2), color in zip(regions, colors):
        image[y1:y2, x1:x2] = color
    before = image.copy()
    payloads = encode_roi_crops(image, regions, 85)
    assert len(payloads) == len(regions)
    for crop, region, color in zip(payloads, regions, colors):
        assert crop.region_xyxy == region and isinstance(crop.jpeg_bytes, bytes)
        assert crop.byte_length == len(crop.jpeg_bytes) > 0
        assert crop.jpeg_bytes.startswith(b'\xff\xd8')
        decoded = cv2.imdecode(np.frombuffer(crop.jpeg_bytes, np.uint8), cv2.IMREAD_COLOR)
        x1, y1, x2, y2 = region
        assert decoded.shape == (y2 - y1, x2 - x1, 3)
        np.testing.assert_allclose(decoded.mean(axis=(0, 1)), color, rtol=0, atol=3)
    np.testing.assert_array_equal(image, before)


def test_remap_preserves_fractional_pixels_and_clips_to_encoded_raster():
    region = (71, 43, 101, 63)
    rel = Detection((2.25, 1.5, 6.75, 9), 'crack', .4)
    clipped = Detection((-1, 3, 40, 24), 'spallation', .75)
    invisible = Detection((31, 5, 36, 10), 'crack', .9)
    # A crop-local box wholly beyond x=30 has no supporting pixels; the
    # larger original frame is not a valid clipping extent for that box.
    inputs = [rel, clipped, invisible]
    got = remap_crop_detections(inputs, region, 150, 100)
    assert set(got) == {Detection((73.25, 44.5, 77.75, 52), 'crack', .4),
                        Detection((71, 46, 101, 63), 'spallation', .75)}
    assert got == remap_crop_detections(inputs[::-1], region, 150, 100)
    assert inputs == [rel, clipped, invisible]


def test_fusion_replaces_owned_candidates_and_keeps_outside_edge_detections():
    region = (10, 0, 40, 48)
    # Half-open ownership: the first centre is at x=10, the second at x=40.
    inside = Detection((8, 20, 12, 24), 'crack', .25)
    outside = Detection((38, 20, 42, 24), 'crack', .95)
    cloud = Detection((10, 10, 25, 30), 'crack', .9)
    duplicate = Detection((11, 10, 26, 30), 'crack', .55)
    other_class = Detection(cloud.bbox, 'efflorescence', .8)
    edge = [inside, outside]
    remote = [duplicate, cloud, other_class]
    assert fuse_edge_and_roi_detections(edge, [], [region], .5) == [outside]
    result = fuse_edge_and_roi_detections(edge, remote, [region], .5)
    assert len(result) == 3 and set(result) == {outside, cloud, other_class}
    assert result == fuse_edge_and_roi_detections(edge[::-1], remote[::-1], [region], .5)
    assert edge == [inside, outside] and remote == [duplicate, cloud, other_class]


@pytest.mark.parametrize('invalid', [
    dict(pad_ratio=float('nan')), dict(min_crop_size=0),
    dict(merge_iou_threshold=1.5), dict(jpeg_quality=101),
])
def test_invalid_configuration_is_rejected(invalid):
    with pytest.raises(ValueError):
        ROIConfig(**invalid)


def test_invalid_geometry_is_not_silently_encoded_or_remapped():
    with pytest.raises(ValueError):
        build_roi_regions([(0, 0, float('nan'), 8)], 20, 20, ROIConfig())
    with pytest.raises(ValueError):
        encode_roi_crops(np.zeros((16, 20, 3), np.uint8), [(-1, 0, 7, 8)], 85)
    with pytest.raises(ValueError):
        remap_crop_detections([Detection((9, 1, 3, 7), 'crack', .4)], (0, 0, 10, 10), 20, 20)
