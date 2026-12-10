# CGAO Parameter Provenance, Engineering Safeguards, and Code Traceability

## 1. Purpose and scope boundary

This document serves as the companion provenance and traceability reference to
[`offload_sim_spec.md`](offload_sim_spec.md). It consolidates:

1. The `[TRACEABILITY]` comment anchor inventory across `edge_inference` source
   and script modules;
2. The provenance classification and interpretation bounds of all default
   engineering parameters;
3. Project-specific methodological safeguards enforced in runtime and
   evaluation code.

This document is **not** an additional requirements, verification, or project
status authority: [`requirements/edge.sdoc`](../../requirements/edge.sdoc)
remains the sole systems-engineering source of truth.

In the provenance tables below:

- **Literature / Domain Reference Range** requires an explicit published
  source, hardware platform, scenario, and SI unit.
- **Engineering Guardrail / Analytical Sweep Grid** denotes project interface
  constraints, evaluation protocol constants, or parametric analytical sweep
  settings. All exact numeric defaults listed in Section 3 belong to this
  second category unless explicitly replaced by measured platform data.

---

## 2. `[TRACEABILITY]` code anchor inventory

Across the `edge_inference` package, 8 source and script modules carry 12
plain-text `[TRACEABILITY]` comment blocks (`offload_sim.py` carries 5; the
remaining 7 modules carry 1 each):

| Module | Anchors | Scope and guarded behavior |
| --- | ---: | --- |
| [`src/offload_sim.py`](../src/offload_sim.py) | 5 | `SimulationConfig` defaults, `decide()` gating, `_validate()` frame join, `evaluate()` accuracy boundary, `simulate()` latency/energy accounting |
| [`src/benchmark.py`](../src/benchmark.py) | 1 | `run()` development-host Mean / P95 / P99 timing boundary |
| [`src/detector.py`](../src/detector.py) | 1 | Synchronous inference timing boundary |
| [`scripts/compress_pruning.py`](../scripts/compress_pruning.py) | 1 | Structured L1 filter ranking basis |
| [`scripts/quantize_int8.py`](../scripts/quantize_int8.py) | 1 | Train-only INT8 calibration reader boundary |
| [`scripts/prepare_codebrim.py`](../scripts/prepare_codebrim.py) | 1 | Image-level split after annotation and geometry validation |
| [`scripts/run_offloading_experiments.py`](../scripts/run_offloading_experiments.py) | 1 | Cached trace replay and incomplete-label interpretation boundary |
| [`scripts/plot_offloading_results.py`](../scripts/plot_offloading_results.py) | 1 | Non-dominated Pareto subset extraction over cached points |

Standard anchor schema:

```python
# [TRACEABILITY]
# Spec/Req: edge_inference/docs/offload_sim_spec.md section 4; EDG-REQ-0038
# Basis: arXiv:2210.06679v2 section 4.3.3; project analytical model
# Vault-ID: concept-20261124-cgao-model  # or: none (implementation-only script)
# Note: Independent-frame latency sum; queueing and retransmissions excluded.
```

> **Public-repo hygiene rule**: `[TRACEABILITY]` anchors must remain
> self-explanatory using public specification paths, StrictDoc requirement IDs,
> and public citations. They must never contain local absolute paths, private
> file paths, or unverified private drafts.

---

## 3. Default engineering parameters provenance table

When CLI flags are omitted, numerical benchmark defaults are loaded from
[`configs/baseline.yaml`](../configs/baseline.yaml). `sweep()` fixes the
bandwidth and threshold grid while retaining explicit `rtt_ms` and power
parameters (21 CGAO points, 1 All-Edge point, and 3 All-Cloud bandwidth
points).

| Parameter / Entry | Default Value | Classification & Source | Interpretation Scope & Guardrail |
| --- | --- | --- | --- |
| `SimulationConfig.policy` | `cgao` | Engineering Guardrail / Analytical Sweep Grid | Legal policies: `all_edge`, `all_cloud`, `cgao` |
| `bandwidth_mbps` | `5.0` (single); `[1.0, 5.0, 20.0]` (`sweep()`) | Engineering Guardrail / Analytical Sweep Grid (`offload_sim_spec.md` §6) | $B > 0$ (decimal Mbps); not a measured under-bridge LoS/NLoS radio trace |
| `rtt_ms` | `20.0 ms` | Engineering Guardrail / Analytical Sweep Grid (`offload_sim_spec.md` §4, §6) | Added separately from uplink serialization and remote inference; caller-overridable |
| `compute_power_w` | `10.0 W` | Engineering Guardrail / Analytical Sweep Grid (`offload_sim_spec.md` §5) | Parametric dynamic compute power; excludes idle, camera, avionics, and propulsion |
| `tx_power_w` | `3.0 W` | Engineering Guardrail / Analytical Sweep Grid (`offload_sim_spec.md` §5) | Parametric radio TX power; excludes RX and RTT waiting power |
| `tau_low` | `0.15` | Engineering Guardrail / Analytical Sweep Grid (`offload_sim_spec.md` §3) | Inclusive lower bound; requires `tau_low < tau` |
| `tau` | `0.5` (single); `[0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85]` (`sweep()`) | Engineering Guardrail / Analytical Sweep Grid | API permits `[0.25, 0.95]`; single-run default `0.5` is outside the 7-point sweep grid |
| `alpha_roi` | `1.0` | Engineering Guardrail / Analytical Sweep Grid (`offload_sim_spec.md` §3) | $0 < \alpha \le 1$; default `1.0` denotes full-frame transmission |
| `gate_retention_floor` | `0.15` | Engineering Guardrail / Analytical Sweep Grid (`TraceInputs`) | Must satisfy `gate_retention_floor <= tau_low` for CGAO; trace generation must match declaration |
| `trace_kind` | `synthetic_not_measured` | Engineering Guardrail / Analytical Sweep Grid (`TraceInputs`) | Also supports `development_host_trace`; provenance tag must never be stripped |
| `warmup` / `warmup_runs` | `20` | Engineering Guardrail / Analytical Sweep Grid (`baseline.yaml`) | Excluded from summary statistics; CLI `--warmup` overridable |
| `runs` / `benchmark_runs` | `100` | Engineering Guardrail / Analytical Sweep Grid (`baseline.yaml`) | CLI `--runs` overridable; 100 samples provide limited statistical support for P99 tails |
| `imgsz` | `640` | Engineering Guardrail / Analytical Sweep Grid (`baseline.yaml`) | CLI synthetic input size; actual ONNX spatial input is governed by model tensor shape |
| `cpu_threads` / `threads` | `4` | Engineering Guardrail / Analytical Sweep Grid (`baseline.yaml`, `detector.py`) | Constrained desktop CPU reference (`inter_op_num_threads=1`); not onboard ARM hardware |
| `provider` / `backend` | `cpu` / `onnx` | Engineering Guardrail / Analytical Sweep Grid | Also supports `cuda` / `ultralytics`; benchmark defaults to ONNX path |
| Detector `confidence` | `0.25` | Engineering Guardrail / Analytical Sweep Grid (`detector.py`) | ONNX retains `score >= confidence`; CGAO `0.15` gating requires lower-floor trace generation |
| NMS IoU (`iou`) | `0.45` | Engineering Guardrail / Analytical Sweep Grid (`detector.py`) | Class-wise ONNX NMS; field name is `iou` (not `nms_iou`) |
| Letterbox padding / scale | `114`; pixel `/ 255.0` | Engineering Guardrail / Analytical Sweep Grid (`letterbox_tensor`) | Decoded BGR → RGB, NCHW `float32` |
| CUDA `use_tf32` | `0` | Engineering Guardrail / Analytical Sweep Grid (`detector.py`) | Explicit FP32 baseline execution option on ONNX CUDA path |
| Synthetic input seed | `0` | Engineering Guardrail / Analytical Sweep Grid (`benchmark.py`) | Fixed synthetic image for timing plumbing only; provides no accuracy evidence |
| `recall_confidence` / `recall_iou` | `0.25` / `0.5` | Engineering Guardrail / Analytical Sweep Grid (`EvaluationConfig`) | Evaluation operating point, strictly separated from gate retention floor |
| AP IoU / recall grids | `0.50:0.05:0.95`; `0:0.01:1` | Engineering Guardrail / Analytical Sweep Grid (`evaluate()`) | 10 IoU thresholds × 101 interpolated recall points |
| Evaluator version | `greedy-101point-v1` | Engineering Guardrail / Analytical Sweep Grid (`EvaluationConfig`) | Deterministic project evaluator (see COCO parity disclosure in Section 4) |

---

## 4. Project-specific engineering safeguards

The following safeguards are explicitly enforced in code to prevent data
leakage, invalid accuracy extrapolation, and non-deterministic scoring:

| Safeguard | Implementation Entry | Enforced Behavior & Rationale |
| --- | --- | --- |
| **Decision visibility isolation** | `offload_sim.decide()` | Accepts only edge detections, policy, and thresholds; receives no ground truth, cloud predictions, or future timings |
| **Gate retention floor** | `offload_sim._validate()` | Raises an error if `gate_retention_floor > tau_low` under CGAO; metadata cannot recover detections already discarded upstream |
| **ROI accuracy suppression** | `offload_sim.simulate()` | When `policy == "cgao"` and `alpha_roi != 1.0`, sets `available=False`, `mAP=None`, `per_class_recall=None` to prevent reusing full-frame accuracy as ROI accuracy |
| **Deterministic matching** | `offload_sim._matches()` | Sorts per class by descending score (tie-break by `frame_id` and prediction index); 1-to-1 greedy match to highest-IoU unmatched GT |
| **101-point evaluator** | `offload_sim.evaluate()` | Averages maximum precision at 101 recall points across 10 IoU thresholds, aggregating only over classes with GT support |
| **COCO parity disclosure** | `offload_sim.evaluate()` | Does not implement `maxDets`, area ranges, `crowd`, or `ignore` flags; similarity in IoU grid does not imply exact pycocotools parity |
| **Unavailable accuracy reporting** | `offload_sim.evaluate()` | Missing GT, zero class support, incomplete labels, or ignore regions return an explicit unavailability reason rather than `0.0` or `1.0` |
| **Trace join & SI unit checks** | `_validate()` / `simulate()` | Enforces non-empty unique `frame_id`, matched prediction/timing ID sets, valid geometry, finite non-negative numbers, and explicit units (`ms`, `mJ`, `Bytes`, `Mbps`, `W`) |
| **Provenance & content hashing** | `result.metadata` / `benchmark.main` | Records `development-host`, `trace_kind`, config, `input_sha256` (serialized trace content hash), and model/config SHA-256 |

---

## 5. Module-to-requirement traceability summary

| Responsibility | Code Symbols & Public Docs | StrictDoc Requirement Links |
| --- | --- | --- |
| Frame gating & analytical cost | [`src/offload_sim.py`](../src/offload_sim.py) (`decide`, `simulate`, `sweep`); [`offload_sim_spec.md`](offload_sim_spec.md) §3–§6 | Cost-analysis input for `EDG-REQ-0038`; trade-off study link to `EDG-REQ-0041` |
| Stage timing & host constraints | [`src/benchmark.py`](../src/benchmark.py) (`run`, `main`); [`configs/baseline.yaml`](../configs/baseline.yaml) | `EDG-REQ-0038`, `EDG-REQ-0040` |
| Detection preprocessing & retention | [`src/detector.py`](../src/detector.py) (`EdgeDefectDetector`, `letterbox_tensor`) | `EDG-REQ-0034`, `EDG-REQ-0035` |
| Accuracy metrics & interpretation | [`src/offload_sim.py`](../src/offload_sim.py) (`evaluate`, `_matches`) | Research traceability to `EDG-REQ-0041` |
