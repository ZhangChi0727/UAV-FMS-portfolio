"""Gate 2A: fixed test decisions, physical JPEG inference, then offline replay.

Run from the repo root: python -m edge_inference.scripts.eval_roi_offloading
One development-host RTX 4060 session; no training, test-set sweeps or live link.
The immutable full-frame reference is for comparison only, never crop inference.
"""
from dataclasses import asdict
import hashlib
import json
import platform
import sys
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4

import cv2
import numpy as np
import onnxruntime as ort

from edge_inference.scripts.eval_compression_variants import as_inputs
from edge_inference.scripts.prepare_codebrim import CLASSES, EDGE, digest
from edge_inference.scripts.run_offloading_experiments import TRACES, CLOUD_HASH, checked
from edge_inference.src import offload_sim as sim
from edge_inference.src.detector import EdgeDefectDetector
from edge_inference.src.roi_cropper import (
    ROIConfig, build_roi_regions, encode_roi_crops, remap_crop_detections, fuse_edge_and_roi_detections,
)

DOC = EDGE / "docs"
DATA = EDGE / "data/codebrim_yolo"
MODEL = EDGE / "weights/yolov8n_fp32_baseline.onnx"
OUTPUT = DOC / "roi-offload-codebrim-results.json"
CHECKSUM = OUTPUT.with_name(OUTPUT.stem + "-sha256.json")
LEGACY = "ae4e1c38c1383920f187fb1089ed562e1355eee569f8ccc8b3f9ba655e5c90ef"
POLICY = sim.CGAOPolicy(tau_low=.15, tau=.35)
ROI = ROIConfig()
FUSION_IOU = .45


def _write_new(path, obj):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(obj, stream, separators=(",", ":"), allow_nan=False)
        stream.write("\n")


def _timed(fn, *args):
    start = perf_counter_ns()
    out = fn(*args)
    return out, (perf_counter_ns() - start) / 1e6


def _inputs():
    edge = checked(DOC / "trace-pruned_fp32-cpu4.json", TRACES["pruned_fp32"])
    cloud = checked(DOC / "fp32-test-trace.json", CLOUD_HASH)
    prior = checked(DOC / "offload-sim-codebrim-results.json", LEGACY)
    if any(edge[k] != cloud[k] for k in ("frames", "cloud_timings", "cloud_predictions", "ground_truth")):
        raise ValueError("reference frames/labels/detections/timings differ")
    ep, cp = edge["provenance"], cloud["provenance"]
    manifest = checked(DATA / "split_manifest.json", ep["split_manifest_sha256"])
    if (cp["split_manifest_sha256"] != ep["split_manifest_sha256"] or
            tuple(manifest["classes"]) != CLASSES or digest(MODEL) != cp["model_sha256"] or
            cp["gate_retention_floor"] != ep["confidence"] or ep["confidence"] != .15 or
            ep["iou"] != cp["nms_iou"] or cp["nms_iou"] != .45 or
            ep["variant"] != "pruned_fp32" or ep["provider"] != ["CPUExecutionProvider"] or
            ep["intra_threads"] != 4 or ep["inter_threads"] != 1):
        raise ValueError("cached model, split, class map, CPU4 or decoder contract mismatch")
    inp = as_inputs(edge)
    sim._validate(inp, sim.SimulationConfig())
    names = manifest["splits"]["test"]["files"]
    frames = {f["frame_id"]:f for f in edge["frames"]}
    if (len(names) != len(frames) or len(names) != 104 or
            {Path(n).stem for n in names} != set(frames) or
            set(names).intersection(manifest["splits"]["val"]["files"]) or
            sum(len(r.boxes) for r in inp.references.values()) != 864 or
            any(r.complete or r.has_ignore_regions for r in inp.references.values())):
        raise ValueError("test inventory or coverage mismatch")
    for n in names:
        m, f = manifest["images"][n], frames[Path(n).stem]
        if (Path(n).name != n or m["split"] != "test" or
                (m["width"], m["height"], m["image_sha256"]) !=
                (f["width"], f["height"], f["image_sha256"])):
            raise ValueError(f"prepared raster mismatch: {n}")
    return names, frames, inp, cp, prior


def _crop_frame(image, frame, decision, local, detector, folder):
    """Real collection only; disk I/O, hashing and serialization are outside stage timers."""
    fid, w, h = frame["frame_id"], frame["width"], frame["height"]
    record = dict(roi_mode="physical_crop", offload=decision.offload, roi_boxes=decision.roi_boxes,
                  geometry_ms=0., encode_ms=0., fusion_ms=0., crops=[])
    if not decision.offload:
        return record
    regions, record["geometry_ms"] = _timed(build_roi_regions, decision.roi_boxes, w, h, ROI)
    encoded, record["encode_ms"] = _timed(encode_roi_crops, image, regions, ROI.jpeg_quality)
    if not encoded:
        raise ValueError(f"{fid}: offloaded frame has no physical payload")
    mapped = []
    for index, payload in enumerate(encoded):
        r, jpeg, size = payload
        sha = hashlib.sha256(jpeg).hexdigest()
        path = folder / f"{fid}-{index}-{sha}.jpg"
        with path.open("xb") as stream:
            stream.write(jpeg)
        # [TRACEABILITY] EDG-REQ-0042: infer the *decoded wire bytes*, not the source slice.
        decoded, decode_ms = _timed(cv2.imdecode, np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if decoded is None or decoded.shape != (r[3]-r[1], r[2]-r[0], 3):
            raise ValueError(f"{fid}: decoded JPEG does not match physical region")
        prediction = detector.infer(decoded)
        dets = [sim.Detection(tuple(b["xyxy"]), CLASSES[b["class_id"]], b["confidence"])
                for b in prediction["detections"]]
        restored, remap_ms = _timed(remap_crop_detections, dets, r, w, h)
        mapped.extend(restored)
        record["crops"].append(dict(
            frame_id=fid, width=w, height=h, region_xyxy=r, jpeg_quality=ROI.jpeg_quality,
            byte_length=size, payload_sha256=sha, payload_path=path.relative_to(EDGE).as_posix(),
            decode_ms=decode_ms, timings_ms=prediction["timings_ms"], remap_ms=remap_ms,
            detections=list(map(asdict, dets)), remapped_detections=list(map(asdict, restored))))
    fused, record["fusion_ms"] = _timed(fuse_edge_and_roi_detections, local, mapped, regions, FUSION_IOU)
    record["fused_detections"] = list(map(asdict, fused))
    return record


def _collect(names, frames, inp, cp, folder, journal):
    import torch
    gpu = torch.cuda.get_device_name(0)
    if gpu != cp["gpu"] or "RTX 4060" not in gpu:
        raise RuntimeError(f"expected historical RTX 4060 reference, got {gpu}")
    cv2.setNumThreads(4)
    detector = EdgeDefectDetector(MODEL, provider="cuda", threads=4, confidence=.15, iou=.45)
    detector.session.disable_fallback()
    providers = detector.session.get_providers()
    opts = detector.session.get_provider_options()
    if providers[0] != "CUDAExecutionProvider" or opts[providers[0]].get("use_tf32") != "0":
        raise RuntimeError("CUDA FP32 no-TF32 session is required")
    warm = np.full((640, 640, 3), 114, np.uint8)
    for _ in range(20):
        detector.infer(warm)
    rows = {}
    for name in names:
        fid = Path(name).stem
        f, local = frames[fid], inp.edge_predictions[fid]
        decision = POLICY.decide(sim.FrameContext(fid, tuple(local), f["payload_bytes"], inp.edge_timings[fid].total))
        path = DATA / "images/test" / name
        data = path.read_bytes()
        if len(data) != f["payload_bytes"] or hashlib.sha256(data).hexdigest() != f["image_sha256"]:
            raise ValueError(f"{fid}: prepared file identity mismatch")
        image = None
        if decision.offload:
            # Same prepared JPEG/MPO first view and orientation handling as cv2.imread.
            image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            if image is None or image.shape != (f["height"], f["width"], 3):
                raise ValueError(f"{fid}: image not in cached full-frame pixel coordinates")
        rows[fid] = _crop_frame(image, f, decision, local, detector, folder)
        print(json.dumps({"event":"frame_complete","frame_id":fid,**rows[fid]},allow_nan=False),
              file=journal, flush=True)
    return rows, dict(gpu=gpu, providers=providers, provider_options=opts, warmup=20,
                      warmup_input="synthetic 640x640 uint8 BGR fill=114", opencv_threads=cv2.getNumThreads())


def main():
    if OUTPUT.exists() or CHECKSUM.exists():
        raise FileExistsError("refusing to overwrite physical ROI result or checksum")
    names, frames, inp, cp, prior = _inputs()
    folder = EDGE / "runs" / "physical_roi_gate2" / uuid4().hex
    folder.mkdir(parents=True, exist_ok=False)
    print("Gate 2A attempt:", folder, flush=True)
    with (folder / "events.jsonl").open("x", encoding="utf-8") as journal:
        print(json.dumps(dict(event="started",test_count=len(names),roi=asdict(ROI),tau=.35,
                              cloud_model_sha256=cp["model_sha256"])), file=journal, flush=True)
        rows, runtime = _collect(names, frames, inp, cp, folder, journal)
        # [TRACEABILITY] EDG-REQ-0042: replay verified physical records at three link rates;
        # no new detector calls, never substitute the paired full-frame predictions.
        replays = {b: sim.simulate_physical_roi(inp, rows, sim.SimulationConfig(policy=POLICY, bandwidth_mbps=b),
                                               roi_config=ROI, fusion_iou=FUSION_IOU)
                   for b in (20,5,1)}
        group = prior["primary"]["pruned_fp32"]
        baselines = {key: row["annotation_relative"] for key, row in [
            ("all_edge", group["baselines"]["all_edge"]), ("all_cloud", group["baselines"]["all_cloud"][0])]}
        controls = {}
        for label, grid in [("analytical_alpha_0.35",prior["roi"]["pruned_fp32"]), ("full_payload",group)]:
            controls[label] = {int(p["config"]["bandwidth_mbps"]):p["summary"] for p in grid["cgao"]
                               if p["config"]["tau"] == POLICY.tau}
        selected = [fid for fid,r in rows.items() if r["offload"]]
        sent = sum(c["byte_length"] for row in rows.values() for c in row["crops"])
        original = sum(frames[fid]["payload_bytes"] for fid in selected)
        total = sum(f["payload_bytes"] for f in frames.values())
        if len(selected)!=92 or total!=552473351 or original!=491928860:
            raise ValueError("unexpected departure from frozen full-payload decision population")
        n = len(names)
        k = len(selected)
        crops = sum(len(row["crops"]) for row in rows.values())
        inventory = dict(n_frames=n, offloaded_frames=k, crops=crops, total_bytes=total, sent_bytes=sent,
                         offloaded_full_bytes=original, mean_roi_bytes_per_offload=sent/k,
                         mean_full_bytes_per_offload=original/k, mean_crops_per_offload=crops/k,
                         mean_roi_bytes_all_frames=sent/n, mean_full_bytes_all_frames=total/n,
                         mean_crops_all_frames=crops/n, bandwidth_saving=1-sent/total)
        out = dict(host_type="development-host", roi_mode="physical_crop", split="test", complete=False,
                   source_hashes=dict(pruned_trace=TRACES["pruned_fp32"], cloud_trace=CLOUD_HASH,
                                      cloud_model=cp["model_sha256"],split_manifest=cp["split_manifest_sha256"],
                                      previous_results=LEGACY,
                                      **{str(p.relative_to(EDGE).as_posix()):digest(p) for p in (
                                          Path(__file__).resolve(), EDGE/"src/roi_cropper.py",
                                          EDGE/"src/offload_sim.py",EDGE/"src/detector.py")}),
                   runtime=dict(host=platform.node(), platform=platform.platform(), opencv=cv2.__version__,
                                onnxruntime=ort.__version__, command=sys.argv,
                                trace="cached development-host CPU4 edge; measured RTX 4060 crop reference",
                                **runtime),
                   timing_scope="One serial bundle RTT; bandwidth, RTT and TX energy modeled. "
                                "Original image load, evidence writes and hashing excluded.",
                   config=dict(tau_low=.15,tau=.35,cloud_score_floor=.15,nms_iou=.45,fusion_iou=FUSION_IOU,
                               roi=asdict(ROI)), inventory=inventory, physical_frames=rows, replays=replays,
                   baseline_annotation_relative=baselines, legacy_controls=controls,
                   journal=(folder/"events.jsonl").relative_to(EDGE).as_posix())
        _write_new(OUTPUT, out)
        checksum = digest(OUTPUT)
        _write_new(CHECKSUM,dict(file=OUTPUT.name,sha256=checksum))
        print(json.dumps({"event":"complete","output_sha256":checksum}),file=journal,flush=True)
    print(json.dumps(inventory), flush=True)
    print(OUTPUT.name,checksum,flush=True)


if __name__ == "__main__":
    main()
