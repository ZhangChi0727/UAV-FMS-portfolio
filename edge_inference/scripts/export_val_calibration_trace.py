"""Export validation predictions for later calibration. No labels, test inference or fitting."""
from __future__ import annotations

import hashlib
import json
import platform
import re
import subprocess
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

from edge_inference.scripts.prepare_codebrim import CLASSES, EDGE, digest
from edge_inference.src.detector import EdgeDefectDetector

DATA = EDGE / "data/codebrim_yolo"
FREEZE = EDGE / "runs/yolov8n_pruned/variants-freeze.json"
# Published Day 2–3 model/split freeze. The current decoder is recorded separately.
FROZEN_SHA256 = "eee4e008ffc36732876e82aba9e1fe31c2c3fbba6524f8ba28901166038bb544"
FLOOR, IOU = 0.05, 0.45
OUT = EDGE / "docs/val-calibration-trace.json"


def admitted(manifest, expected_counts=(832, 104, 104)):
    """Compare IDs and both original and prepared digests across splits using metadata."""
    names_seen, hashes_seen = set(), set()
    for split, count in zip(("train", "val", "test"), expected_counts):
        names = manifest["splits"][split]["files"]
        if len(names) != count or len(set(names)) != count:
            raise ValueError(f"{split}: incorrect number or duplicate members")
        hashes = set()
        for name in names:
            if not re.fullmatch(r"image_[0-9]+\.jpg", name):
                raise ValueError(f"{split}: invalid filename {name!r}")
            row = manifest["images"][name]
            if (row["filename"], row["split"]) != (name, split):
                raise ValueError(f"{name}: inconsistent membership")
            for key in ("image_sha256", "source_image_sha256"):
                if not re.fullmatch("[0-9a-f]{64}", row[key]):
                    raise ValueError(f"{name}: invalid digest")
                hashes.add(row[key])
        if names_seen.intersection(names) or hashes_seen.intersection(hashes):
            raise ValueError(f"{split}: cross-split ID or content overlap")
        names_seen.update(names)
        hashes_seen.update(hashes)
    if names_seen != set(manifest["images"]) or tuple(manifest["classes"]) != CLASSES:
        raise ValueError("manifest inventory or class map mismatch")
    return tuple(manifest["splits"]["val"]["files"])


def val_image(name, info):
    root = (DATA / "images/val").resolve(strict=True)
    path = (root / name).resolve(strict=True)
    if path != root / name or info["split"] != "val":
        raise ValueError("image path or split mismatch")
    # Hash and decode the same bytes. Prepared images are already normalized to
    # XML stored-raster coordinates; do not transform their boxes by EXIF.
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != info["image_sha256"]:
        raise ValueError(f"{name}: image hash mismatch")
    frame = cv2.imdecode(np.frombuffer(payload, np.uint8),
                         cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
    if frame is None or info["prepared_exif_orientation"] != 1 or frame.shape[:2] != (
            info["height"], info["width"]):
        raise ValueError(f"{name}: prepared geometry mismatch")
    return frame, len(payload)


def profile(model, provider, expected_hash):
    if digest(model) != expected_hash:
        raise ValueError(f"changed model {model.name}")
    detector = EdgeDefectDetector(model, provider=provider, threads=4, confidence=FLOOR, iou=IOU)
    detector.session.disable_fallback()
    opts = detector.session.get_session_options()
    eps = detector.session.get_providers()
    providers = detector.session.get_provider_options()
    if provider == "cpu":
        if eps != ["CPUExecutionProvider"] or (opts.intra_op_num_threads, opts.inter_op_num_threads) != (4, 1):
            raise RuntimeError("expected CPU4")
    elif eps[0] != "CUDAExecutionProvider" or providers[eps[0]].get("use_tf32") != "0":
        raise RuntimeError("expected FP32 CUDA EP (TF32 disabled)")
    return detector, dict(model=model.name, model_sha256=expected_hash, precision="FP32",
                          selected_providers=eps, provider_options=providers,
                          intra_op_threads=opts.intra_op_num_threads, inter_op_threads=opts.inter_op_num_threads)


def predictions(output, width, height):
    records = []
    for det in output["detections"]:
        cid, score = det["class_id"], det["confidence"]
        x1, y1, x2, y2 = det["xyxy"]
        if not (0 <= cid < len(CLASSES) and FLOOR <= score <= 1 and
                0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
            raise ValueError("invalid detection")
        records.append(dict(bbox=[x1, y1, x2, y2], class_id=CLASSES[cid], confidence=score))
    return records


def main():
    sidecar = OUT.with_name(OUT.stem + "-sha256.json")
    if OUT.exists() or sidecar.exists():
        raise FileExistsError("refusing to replace a calibration trace or digest")
    if digest(FREEZE) != FROZEN_SHA256:
        raise ValueError("variants freeze hash mismatch")
    freeze = json.loads(FREEZE.read_text(encoding="utf-8"))
    manifest_path = DATA / "split_manifest.json"
    if digest(manifest_path) != freeze["manifest"]:
        raise ValueError("split manifest hash mismatch")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    names = admitted(manifest)
    gpu = subprocess.check_output(["nvidia-smi", "--query-gpu=index,name,driver_version",
                                   "--format=csv,noheader"], text=True).strip()
    if len(gpu.splitlines()) != 1 or "RTX 4060" not in gpu:
        raise RuntimeError(f"expected single RTX 4060 device, got {gpu!r}")
    cv2.setNumThreads(4)
    edge, edge_meta = profile(EDGE / "weights/yolov8n_pruned_fp32.onnx", "cpu", freeze["models"]["pruned_fp32"])
    cloud, cloud_meta = profile(EDGE / "weights/yolov8n_fp32_baseline.onnx", "cuda", freeze["models"]["fp32_baseline"])
    record = dict(schema="val-calibration-trace-v1", split="val", frame_count=len(names),
                  gate_retention_floor=FLOOR, nms_iou=IOU, class_map=CLASSES, host_type="development-host",
                  provenance=dict(split_manifest_sha256=freeze["manifest"], variants_freeze_sha256=FROZEN_SHA256,
                                  detector_sha256=digest(EDGE / "src/detector.py"), script_sha256=digest(__file__),
                                  host=platform.node(), cpu=platform.processor(), gpu=gpu, ort=ort.__version__,
                                  opencv=cv2.__version__, opencv_threads=cv2.getNumThreads(),
                                  coordinates="half-open xyxy, original prepared raster pixels",
                                  scope="Predictions only; validation has prior development use. No coverage claim, labels or test scoring.",
                                  timing="Decoded BGR to detections; no warmup, not a benchmark."),
                  edge_profile=edge_meta, cloud_profile=cloud_meta, frames=[],
                  edge_predictions={}, edge_timings={}, cloud_predictions={}, cloud_timings={})
    for name in names:
        info = manifest["images"][name]
        frame, size = val_image(name, info)
        fid = Path(name).stem
        h, w = frame.shape[:2]
        record["frames"].append(dict(frame_id=fid, split="val", width=w, height=h, payload_bytes=size,
                                     image_sha256=info["image_sha256"], source_image_sha256=info["source_image_sha256"]))
        for key, detector in (("edge", edge), ("cloud", cloud)):
            result = detector.infer(frame)
            record[key+"_predictions"][fid] = predictions(result, w, h)
            record[key+"_timings"][fid] = dict(sample_id=f"val:{key}:{fid}", **result["timings_ms"])
    # Publish only after the complete pass; never silently overwrite an existing run.
    with OUT.open("x", encoding="utf-8") as stream:
        json.dump(record, stream, allow_nan=False, indent=2)
        stream.write("\n")
    identity = digest(OUT)
    with sidecar.open("x", encoding="utf-8") as stream:
        json.dump({"file": OUT.name, "sha256": identity}, stream)
        stream.write("\n")
    print(f"{OUT.name}: frames={len(names)} split=val test_overlap=0 floor={FLOOR} sha256={identity}")


if __name__ == "__main__":
    main()
