"""EDG-REQ-0042 collection boundary: the detector sees the decoded wire bytes."""
import hashlib
from pathlib import Path
import sys

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from edge_inference.scripts import eval_roi_offloading as driver


def test_collector_infers_the_retained_lossy_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(driver, "EDGE", tmp_path)
    image = np.random.default_rng(384).integers(0, 256, (200, 240, 3), dtype=np.uint8)
    local = (driver.sim.Detection((90, 90, 110, 110), "crack", .25),)
    frame = dict(frame_id="synthetic", width=240, height=200)
    decision = driver.POLICY.decide(driver.sim.FrameContext("synthetic", local, 20000, 1.))
    observed = []

    class SpyDetector:
        def infer(self, pixels):
            observed.append(pixels.copy())
            return dict(detections=[dict(xyxy=[1, 2, 11, 12], confidence=.75, class_id=1)],
                        timings_ms=dict(preprocess=1., inference=2., postprocess=1., total=4.))

    row = driver._crop_frame(image, frame, decision, local, SpyDetector(), tmp_path)
    crop, = row["crops"]
    data = (tmp_path / crop["payload_path"]).read_bytes()
    assert len(data) == crop["byte_length"] and hashlib.sha256(data).hexdigest() == crop["payload_sha256"]
    x1,y1,x2,y2 = crop["region_xyxy"]
    pixels, = observed
    np.testing.assert_array_equal(pixels, cv2.imdecode(np.frombuffer(data,np.uint8),cv2.IMREAD_COLOR))
    assert not np.array_equal(pixels, image[y1:y2,x1:x2])
    assert crop["remapped_detections"] == row["fused_detections"] == [
        dict(bbox=(x1+1,y1+2,x1+11,y1+12), confidence=.75, class_id="spallation")]


def test_collector_does_no_codec_or_detector_work_for_local_decision(tmp_path):
    decision = driver.sim.OffloadDecision(False)
    frame = dict(frame_id="local", width=200, height=150)
    row = driver._crop_frame(None, frame, decision, (), None, tmp_path)
    assert row["crops"] == [] and not list(tmp_path.iterdir())
    assert row["encode_ms"] == row["geometry_ms"] == row["fusion_ms"] == 0
