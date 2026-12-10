"""Independent-frame analytical replay; no model, dataset or network execution.

Evaluator v1: class-wise, score-descending greedy one-to-one IoU matching;
ties use sorted frame ID then prediction index (GT ties use annotation index).
AP is the mean interpolated precision at 101 recall points, without maxDets,
area ranges, crowd or ignore-region support. This is not the COCO API evaluator.
Defaults are synthetic demonstration settings, not test-tuned operating points.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field, replace
import hashlib
import json
import math
from numbers import Real
from pathlib import Path
from typing import Literal, Mapping, Protocol, Sequence

import numpy as np

Policy = Literal['all_edge', 'all_cloud', 'cgao']
CLASSES = ('crack', 'spallation', 'efflorescence', 'exposed_bar', 'corrosion_stain')
CAVEATS = (
    'Analytical simulation, not hardware, network, battery or flight measurements.',
    'Independent frames: no queuing, overlap, loss, retries, deadlines or control dynamics.',
    'Energy excludes idle/RX, encoding, camera, avionics, propulsion and cloud wall-power.',
    'CPU/GPU profiles are development-host references, not onboard/cloud-service measurements.',
)


@dataclass(frozen=True)
class Detection:
    bbox: tuple[float, float, float, float]
    class_id: str
    confidence: float


@dataclass(frozen=True)
class FrameTrace:
    frame_id: str
    width: int
    height: int
    payload_bytes: int


@dataclass(frozen=True)
class ObservedFrameTrace(FrameTrace):
    """Optional observations available at decision time; absent from legacy traces."""
    aoi_ms: float | None = None
    uq_radius: float | None = None
    frame_risk_score: float | None = None


@dataclass(frozen=True)
class FrameContext:
    frame_id: str
    edge_detections: tuple[Detection, ...]
    payload_bytes: int
    edge_latency_ms: float
    aoi_ms: float | None = None
    uq_radius: float | None = None
    frame_risk_score: float | None = None

    def __post_init__(self):
        # Legacy traces may use lists for both the detections and bbox coordinates.
        object.__setattr__(self, 'edge_detections', tuple(
            Detection(tuple(d.bbox), d.class_id, d.confidence) for d in self.edge_detections))


@dataclass(frozen=True)
class OffloadDecision:
    offload: bool
    roi_boxes: tuple[tuple[float, float, float, float], ...] = ()
    reason: str = ""
    mode: Literal['local', 'roi', 'full_frame'] | None = None


class OffloadingPolicy(Protocol):
    def decide(self, context: FrameContext) -> OffloadDecision: ...


class AllEdgePolicy:
    def decide(self, context: FrameContext) -> OffloadDecision:
        return OffloadDecision(False, reason='local only')


class AllCloudPolicy:
    def decide(self, context: FrameContext) -> OffloadDecision:
        return OffloadDecision(True, reason='direct uplink')


@dataclass(frozen=True)
class CGAOPolicy:
    tau_low: float = 0.15
    tau: float = 0.5

    def __post_init__(self):
        _validate_band(self.tau_low, self.tau)

    def decide(self, context: FrameContext) -> OffloadDecision:
        # [TRACEABILITY] Spec/Req: offload_sim_spec §3.2; Literature Basis: confidence-gated scheduling.
        # Vault-ID: concept-20261124-cgao-model; Analytical/Engineering Scope: any retained score
        # in the half-open interval triggers uplink; no future cloud output or label is visible.
        boxes = tuple(d.bbox for d in context.edge_detections if self.tau_low <= d.confidence < self.tau)
        return OffloadDecision(bool(boxes), boxes, 'in band' if boxes else 'no in-band candidate')


@dataclass(frozen=True)
class StageTiming:
    preprocess: float
    inference: float
    postprocess: float
    total: float
    sample_id: str


@dataclass(frozen=True)
class ReferenceFrame:
    width: int
    height: int
    boxes: tuple[Detection, ...]  # confidence validated but not used as a GT weight
    complete: bool = True
    has_ignore_regions: bool = False


@dataclass(frozen=True)
class EvaluationConfig:
    classes: tuple[str, ...] = CLASSES
    recall_confidence: float = 0.25
    recall_iou: float = 0.5
    version: str = 'greedy-101point-v1'


@dataclass(frozen=True)
class TraceInputs:
    frames: Sequence[FrameTrace]
    edge_predictions: Mapping[str, Sequence[Detection]]
    cloud_predictions: Mapping[str, Sequence[Detection]]
    edge_timings: Mapping[str, StageTiming]
    cloud_timings: Mapping[str, StageTiming]
    references: Mapping[str, ReferenceFrame] | None = None
    provenance: dict = field(default_factory=dict)
    trace_kind: Literal['synthetic_not_measured', 'development_host_trace'] = 'synthetic_not_measured'
    gate_retention_floor: float = 0.15


@dataclass(frozen=True)
class SimulationConfig:
    policy: Policy | OffloadingPolicy = 'cgao'
    # [TRACEABILITY] Spec/Req: offload_sim_spec §3–5; EDG-REQ-0038 (stage timings only).
    # Literature Basis: resource-scheduling context; Vault-ID: lit-20261124-uav-edge-resource-survey.
    # Analytical/Engineering Scope: bandwidth, RTT and power are scenario inputs, not measured constants.
    bandwidth_mbps: float = 5.0
    rtt_ms: float = 20.0
    tau_low: float = 0.15
    tau: float = 0.5
    alpha_roi: float = 1.0
    compute_power_w: float = 10.0
    tx_power_w: float = 3.0
    evaluation: EvaluationConfig = field(default_factory=EvaluationConfig)


@dataclass(frozen=True)
class AccuracyResult:
    available: bool
    map50: float | None
    map50_95: float | None
    per_class_recall: dict[str, float | None]
    support: dict[str, int]
    reason: str | None
    protocol: dict


@dataclass(frozen=True)
class SimulationResult:
    config: dict
    rows: list[dict]
    summary: dict
    accuracy: AccuracyResult
    metadata: dict


def _number(value, name, low=0.0, high=math.inf):
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f'{name}: expected finite number in [{low}, {high}]')


def _positive_int(value, name):
    if type(value) is not int or value <= 0:
        raise ValueError(f'{name}: expected positive integer')


def _ids(mapping, expected, name):
    if set(mapping) != expected:
        raise ValueError(f'{name} frame_id mismatch: missing={sorted(expected-set(mapping), key=str)}, '
                         f'extra={sorted(set(mapping)-expected, key=str)}')


def _detection(d, width, height, classes, name):
    if (not isinstance(d, Detection) or not isinstance(d.bbox, (tuple, list))
            or len(d.bbox) != 4):
        raise ValueError(f'{name}: invalid Detection/bbox')
    for value in d.bbox:
        _number(value, f'{name}.bbox')
    x1, y1, x2, y2 = d.bbox
    if not (x1 < x2 <= width and y1 < y2 <= height):
        raise ValueError(f'{name}.bbox: outside frame or degenerate box')
    if d.class_id not in classes:
        raise ValueError(f'{name}.class_id: unknown class {d.class_id!r}')
    _number(d.confidence, f'{name}.confidence', high=1)


def _evaluation_config(config):
    if (not config.classes or any(not isinstance(c, str) or not c for c in config.classes)
            or len(set(config.classes)) != len(config.classes)):
        raise ValueError('evaluation.classes: unique nonempty names required')
    _number(config.recall_confidence, 'recall_confidence', high=1)
    _number(config.recall_iou, 'recall_iou', high=1)
    if config.version != 'greedy-101point-v1':
        raise ValueError('unsupported evaluator version')


def _validate_band(tau_low, tau):
    _number(tau_low, 'tau_low', high=1)
    _number(tau, 'tau', low=0.25, high=0.95)
    if tau_low >= tau:
        raise ValueError('tau_low must be less than tau')


def _strategy(policy, tau_low, tau):
    _validate_band(tau_low, tau)
    if isinstance(policy, str):
        if policy == 'all_edge':
            return AllEdgePolicy()
        if policy == 'all_cloud':
            return AllCloudPolicy()
        if policy == 'cgao':
            return CGAOPolicy(tau_low, tau)
    elif callable(getattr(policy, 'decide', None)):
        return policy
    raise ValueError('policy: unknown policy')


def decide(edge_detections: Sequence[Detection], *, policy: Policy,
           tau_low: float = 0.15, tau: float = 0.5) -> bool:
    """Legacy confidence-only wrapper for the three named policies."""
    if not isinstance(policy, str):
        raise ValueError('policy: unknown policy')
    strategy = _strategy(policy, tau_low, tau)
    for d in edge_detections:
        if not isinstance(d, Detection):
            raise ValueError('edge_detections: expected Detection')
        _number(d.confidence, 'edge_detections.confidence', high=1)
    return strategy.decide(FrameContext('', tuple(edge_detections), 0, 0.0)).offload


def _validate(traces, config, strategy=None):
    _evaluation_config(config.evaluation)
    if strategy is None:
        strategy = _strategy(config.policy, config.tau_low, config.tau)
    for key in ('bandwidth_mbps', 'rtt_ms', 'compute_power_w', 'tx_power_w'):
        _number(getattr(config, key), key)
    if config.bandwidth_mbps == 0:
        raise ValueError('bandwidth_mbps must be positive')
    _number(config.alpha_roi, 'alpha_roi', high=1)
    if config.alpha_roi == 0:
        raise ValueError('alpha_roi must be positive')
    _number(traces.gate_retention_floor, 'gate_retention_floor', high=1)
    if isinstance(strategy, CGAOPolicy) and traces.gate_retention_floor > strategy.tau_low:
        raise ValueError('gate_retention_floor exceeds tau_low; missing gate candidates')
    if traces.trace_kind not in ('synthetic_not_measured', 'development_host_trace'):
        raise ValueError('trace_kind: unsupported provenance label')
    if not traces.frames:
        raise ValueError('frames: empty trace')
    frames = {}
    for f in traces.frames:
        if not isinstance(f, FrameTrace):
            raise ValueError('frames.frame_id: expected FrameTrace')
        if not isinstance(f.frame_id, str) or not f.frame_id.strip():
            raise ValueError('frame_id: missing/nonempty string required')
        if f.frame_id in frames:
            raise ValueError(f'frame_id {f.frame_id}: duplicate')
        for key in ('width', 'height', 'payload_bytes'):
            _positive_int(getattr(f, key), f'{f.frame_id}.{key}')
        if isinstance(f, ObservedFrameTrace):
            for key in ('aoi_ms', 'uq_radius'):
                if getattr(f, key) is not None:
                    _number(getattr(f, key), f'{f.frame_id}.{key}')
            if f.frame_risk_score is not None:
                _number(f.frame_risk_score, f'{f.frame_id}.frame_risk_score', high=1)
        frames[f.frame_id] = f
    # [TRACEABILITY] Spec/Req: offload_sim_spec §2; Literature Basis: latency-aware perception.
    # Vault-ID: lit-20261124-perception-control-latency; Analytical/Engineering Scope:
    # frame IDs bind observations, never infer a missing timing or payload.
    for name in ('edge_predictions', 'cloud_predictions', 'edge_timings', 'cloud_timings'):
        _ids(getattr(traces, name), set(frames), name)
    for fid, f in frames.items():
        for name in ('edge_predictions', 'cloud_predictions'):
            for d in getattr(traces, name)[fid]:
                _detection(d, f.width, f.height, config.evaluation.classes, f'{fid}.{name}')
        for name in ('edge_timings', 'cloud_timings'):
            t = getattr(traces, name)[fid]
            if not isinstance(t, StageTiming) or not isinstance(t.sample_id, str) or not t.sample_id:
                raise ValueError(f'{fid}.{name}.sample_id: required')
            for key in ('preprocess', 'inference', 'postprocess', 'total'):
                _number(getattr(t, key), f'{fid}.{name}.{key}')
    if traces.references:
        _ids(traces.references, set(frames), 'references')
        for fid, ref in traces.references.items():
            if not isinstance(ref, ReferenceFrame):
                raise ValueError(f'{fid}.references: expected ReferenceFrame')
            if (ref.width, ref.height) != (frames[fid].width, frames[fid].height):
                raise ValueError(f'{fid}.references: dimensions mismatch')
    # Reject metadata that cannot be retained in strict JSON.
    try:
        json.dumps(traces.provenance, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise ValueError('provenance: must be finite JSON metadata') from exc
    return frames


def _iou(a, b):
    overlap = max(0, min(a[2], b[2])-max(a[0], b[0])) * max(0, min(a[3], b[3])-max(a[1], b[1]))
    area_a = (a[2]-a[0])*(a[3]-a[1])
    area_b = (b[2]-b[0])*(b[3]-b[1])
    return overlap / (area_a + area_b - overlap)


def _matches(predictions, references, cls, threshold, score_floor=0.0):
    ranked = sorted(((-d.confidence, fid, index, d) for fid in sorted(predictions)
                     for index, d in enumerate(predictions[fid])
                     if d.class_id == cls and d.confidence >= score_floor), key=lambda x: x[:3])
    used = {fid: set() for fid in references}
    hits = []
    for _, fid, _, detection in ranked:
        candidates = [(index, _iou(detection.bbox, gt.bbox))
                      for index, gt in enumerate(references[fid].boxes)
                      if gt.class_id == cls and index not in used[fid]]
        best = max(candidates, key=lambda item: (item[1], -item[0]), default=None)
        hit = best is not None and best[1] >= threshold
        if hit:
            used[fid].add(best[0])
        hits.append(int(hit))
    return np.asarray(hits, dtype=float)


def _class_metrics(predictions, references, cls, count, config, grid):
    """Shared greedy-v1 arithmetic. The caller decides which claims coverage allows."""
    aps = []
    for threshold in grid:
        hits = _matches(predictions, references, cls, threshold)
        tp = np.cumsum(hits)
        recall = tp/count
        precision = tp/np.arange(1, len(hits)+1)
        aps.append(float(np.mean([np.max(precision[recall >= r], initial=0.0)
                                  for r in np.linspace(0, 1, 101)])))
    recall = float(_matches(predictions, references, cls, config.recall_iou,
                            config.recall_confidence).sum()/count)
    return aps, recall


def evaluate(predictions: Mapping[str, Sequence[Detection]],
             references: Mapping[str, ReferenceFrame] | None,
             config: EvaluationConfig = EvaluationConfig()) -> AccuracyResult:
    _evaluation_config(config)
    protocol = {**asdict(config), 'ap': '101-point interpolated precision; all retained scores',
                'matching': 'greedy score-descending; frame_id/index tie-break; one-to-one',
                'iou_grid': [round(0.5 + i*0.05, 2) for i in range(10)],
                'limitations': 'No crowd/ignore/area/maxDets support; not COCO API parity.'}
    support = dict.fromkeys(config.classes, 0)
    recalls = dict.fromkeys(config.classes, None)
    def unavailable(reason):
        return AccuracyResult(False, None, None, recalls, support, reason, protocol)
    if not references:
        return unavailable('missing ground truth; latency-only evaluation')
    _ids(predictions, set(references), 'predictions/references')
    for fid, ref in references.items():
        if not isinstance(fid, str) or not fid.strip():
            raise ValueError('references.frame_id: missing ID')
        if not isinstance(ref, ReferenceFrame):
            raise ValueError(f'{fid}.references: expected ReferenceFrame')
        _positive_int(ref.width, f'{fid}.width')
        _positive_int(ref.height, f'{fid}.height')
        if type(ref.complete) is not bool or type(ref.has_ignore_regions) is not bool:
            raise ValueError(f'{fid}.references: coverage flags must be boolean')
        for d in ref.boxes:
            _detection(d, ref.width, ref.height, config.classes, f'{fid}.ground_truth')
            support[d.class_id] += 1
        for d in predictions[fid]:
            _detection(d, ref.width, ref.height, config.classes, f'{fid}.predictions')
    # [TRACEABILITY] Spec/Req: offload_sim_spec §6; Literature Basis: offline detection matching.
    # Vault-ID: concept-20261124-cgao-model; Analytical/Engineering Scope: strict accuracy
    # requires coverage, unlike a descriptive comparison to supplied rows.
    if any(not r.complete or r.has_ignore_regions for r in references.values()):
        return unavailable('incomplete labels or unsupported ignore regions; accuracy unavailable')
    if not any(support.values()):
        return unavailable('no ground-truth class support')
    ap_by_class = []
    for cls, count in support.items():
        if not count:
            continue
        aps, recalls[cls] = _class_metrics(predictions, references, cls, count, config, protocol['iou_grid'])
        ap_by_class.append(aps)
    return AccuracyResult(True, float(np.mean([a[0] for a in ap_by_class])),
                          float(np.mean(ap_by_class)), recalls, support, None, protocol)


def simulate(traces: TraceInputs, config: SimulationConfig) -> SimulationResult:
    strategy = _strategy(config.policy, config.tau_low, config.tau)
    frames = _validate(traces, config, strategy)
    direct = isinstance(strategy, AllCloudPolicy)
    gated = isinstance(strategy, CGAOPolicy)
    rows, selected = [], {}
    roi_proxy_used = False
    for fid in sorted(frames):
        f = frames[fid]
        edge, cloud = traces.edge_timings[fid], traces.cloud_timings[fid]
        edge_ms = 0.0 if direct else edge.total
        context = FrameContext(fid, () if direct else traces.edge_predictions[fid],
                               f.payload_bytes, edge_ms, getattr(f, 'aoi_ms', None),
                               getattr(f, 'uq_radius', None), getattr(f, 'frame_risk_score', None))
        decision = strategy.decide(context)
        if not isinstance(decision, OffloadDecision) or type(decision.offload) is not bool:
            raise ValueError(f'{fid}.policy: expected OffloadDecision with boolean offload')
        if (decision.mode not in (None, 'local', 'roi', 'full_frame')
                or decision.mode is not None and decision.offload != (decision.mode != 'local')):
            raise ValueError(f'{fid}.policy: mode conflicts with offload')
        offload = decision.offload
        # Explicit full-frame decisions override CGAO inheritance and ROI byte proxies.
        roi_proxy = decision.mode == 'roi' or (gated and decision.mode is None)
        scale = config.alpha_roi if roi_proxy else 1.0
        roi_proxy_used |= ((offload and decision.mode == 'roi')
                           or (gated and decision.mode is None and config.alpha_roi != 1))
        sent = f.payload_bytes*scale if offload else 0.0
        # [TRACEABILITY] Spec/Req: offload_sim_spec §4–5; Literature Basis: resource and latency accounting.
        # Vault-ID: lit-20261124-uav-edge-resource-survey; Analytical/Engineering Scope:
        # Bytes to bits, Mbps to ms; W times ms gives mJ. No measured network or battery.
        tx_ms = 8*sent/(1000*config.bandwidth_mbps)
        rtt_ms, cloud_ms = (config.rtt_ms, cloud.total) if offload else (0.0, 0.0)
        latency = edge_ms + tx_ms + rtt_ms + cloud_ms
        energy = config.compute_power_w*edge_ms + config.tx_power_w*tx_ms
        _number(latency, f'{fid}.e2e_ms')
        _number(energy, f'{fid}.energy_mj')
        selected[fid] = traces.cloud_predictions[fid] if offload else traces.edge_predictions[fid]
        rows.append(dict(frame_id=fid, offload=offload, payload_bytes=f.payload_bytes,
                         transmitted_bytes=sent, edge_sample_id=edge.sample_id,
                         cloud_sample_id=cloud.sample_id, edge_profile_total_ms=edge.total,
                         cloud_profile_total_ms=cloud.total, edge_ms=edge_ms, tx_ms=tx_ms,
                         rtt_ms=rtt_ms, cloud_ms=cloud_ms, e2e_ms=latency, energy_mj=energy,
                         prediction_source='cloud' if offload else 'edge',
                         selected_predictions=[asdict(d) for d in selected[fid]]))
    times = [r['e2e_ms'] for r in rows]
    total_bytes = sum(f.payload_bytes for f in frames.values())
    sent_bytes = math.fsum(r['transmitted_bytes'] for r in rows)
    count = sum(r['offload'] for r in rows)
    summary = dict(n=len(rows), offload_count=count, offload_ratio=count/len(rows),
                   input_bytes=total_bytes, transmitted_bytes=sent_bytes,
                   bandwidth_saving=1-sent_bytes/total_bytes,
                   latency_ms={'mean': float(np.mean(times)),
                               'p95': float(np.percentile(times, 95, method='linear')),
                               'p99': float(np.percentile(times, 99, method='linear'))},
                   mean_energy_mj=math.fsum(r['energy_mj']/len(rows) for r in rows))
    accuracy = evaluate(selected, traces.references, config.evaluation)
    caveats = list(CAVEATS)
    if roi_proxy_used:
        accuracy = replace(accuracy, available=False, map50=None, map50_95=None,
                           per_class_recall=dict.fromkeys(config.evaluation.classes, None),
                           reason='ROI byte-scaling only; no matching ROI prediction/timing traces')
        caveats.append('ROI is communication sensitivity only; full-frame predictions retained, not ROI accuracy.')
    fingerprint = hashlib.sha256(json.dumps(asdict(traces), sort_keys=True,
                                             allow_nan=False).encode()).hexdigest()
    # Never deepcopy/serialize an injected object (it may hold a model or lock).
    if gated:
        recorded = replace(config, policy='cgao', tau_low=strategy.tau_low, tau=strategy.tau)
    else:
        name = ('all_cloud' if direct else 'all_edge' if isinstance(strategy, AllEdgePolicy)
                else f'{type(strategy).__module__}.{type(strategy).__qualname__}')
        recorded = replace(config, policy=name)
    return SimulationResult(asdict(recorded), rows, summary, accuracy,
                            dict(host_type='development-host', trace_kind=traces.trace_kind,
                                 output_kind='analytical_simulation', input_sha256=fingerprint,
                                 units={'latency': 'ms', 'energy': 'mJ', 'payload': 'Bytes',
                                        'bandwidth': 'Mbps', 'power': 'W', 'ratios_and_accuracy': 'fraction'},
                                 provenance=traces.provenance, caveats=caveats))


def _physical_scores(predictions, refs, config, strict):
    """Descriptive scoring never changes ground-truth coverage flags."""
    if not refs or any(r.has_ignore_regions for r in refs.values()):
        return None
    by_class = {}
    for cls, count in strict.support.items():
        if not count:
            by_class[cls] = dict(support=0, ap50=None, ap50_95=None, recall=None)
            continue
        aps, recall = _class_metrics(predictions, refs, cls, count, config, strict.protocol['iou_grid'])
        by_class[cls] = dict(support=count, ap50=aps[0], ap50_95=float(np.mean(aps)), recall=recall)
    supported = [row for row in by_class.values() if row['support']]
    return dict(disclosure="Descriptive matching to supplied annotations only; not field accuracy.",
                complete=all(r.complete for r in refs.values()), protocol=strict.protocol,
                per_class=by_class,
                map50=float(np.mean([r['ap50'] for r in supported])) if supported else None,
                map50_95=float(np.mean([r['ap50_95'] for r in supported])) if supported else None)


def _ms(record, key, optional=False):
    value = record.get(key, 0.0) if optional else record.get(key)
    _number(value, key)
    return float(value)


def _crop_observation(crop, frame, region, quality, classes):
    from .roi_cropper import remap_crop_detections

    if not isinstance(crop, Mapping):
        raise ValueError(f'{frame.frame_id}: missing crop record')
    for key, expected in (('frame_id', frame.frame_id), ('width', frame.width),
                          ('height', frame.height), ('jpeg_quality', quality)):
        if type(crop.get(key)) is not type(expected) or crop[key] != expected:
            raise ValueError(f'{frame.frame_id}: crop {key} mismatch')
    rect = crop.get('region_xyxy')
    if (not isinstance(rect, (tuple, list)) or any(type(c) is not int for c in rect)
            or tuple(rect) != region):
        raise ValueError(f'{frame.frame_id}: crop region/order mismatch')
    sha = crop.get('payload_sha256')
    if not isinstance(sha, str) or len(sha) != 64 or any(c not in '0123456789abcdef' for c in sha):
        raise ValueError(f'{frame.frame_id}: invalid crop payload_sha256')
    _positive_int(crop.get('byte_length'), 'byte_length')
    timing = crop.get('timings_ms')
    if not isinstance(timing, Mapping):
        raise ValueError(f'{frame.frame_id}: crop timings_ms missing')
    for key in ('preprocess', 'inference', 'postprocess', 'total'):
        _ms(timing, key)
    entries = crop.get('detections')
    if not isinstance(entries, (list, tuple)):
        raise ValueError(f'{frame.frame_id}: crop detections missing')
    predictions = []
    for item in entries:
        if not isinstance(item, Mapping):
            raise ValueError(f'{frame.frame_id}: invalid crop detection')
        d = Detection(item.get('bbox'), item.get('class_id'), item.get('confidence'))
        _detection(d, region[2]-region[0], region[3]-region[1], classes, 'crop-local')
        predictions.append(d)
    return (remap_crop_detections(predictions, region, frame.width, frame.height),
            crop['byte_length'], _ms(crop, 'decode_ms'), timing['total'], _ms(crop, 'remap_ms', True))


# [TRACEABILITY] Spec/Req: EDG-REQ-0042; offload_sim_spec §§3,7. Explicit
# opt-in: legacy full-frame simulate/sweep configuration and result schemas stay intact.
def simulate_physical_roi(traces: TraceInputs, physical_frames: Mapping[str, dict],
                          config: SimulationConfig, *, roi_config=None, fusion_iou=0.45) -> dict:
    """Replay actual crop observations; never impute a missing crop from the full frame.

    physical_frames includes one tagged record per frame (even locally accepted ones).
    Expected rectangles are independently rebuilt from the policy-visible candidates.
    Each emitted crop has JPEG identity, crop-local detections and detector timings.
    """
    from .roi_cropper import ROIConfig, build_roi_regions, fuse_edge_and_roi_detections

    cfg = ROIConfig() if roi_config is None else roi_config
    strategy = _strategy(config.policy, config.tau_low, config.tau)
    if not isinstance(strategy, CGAOPolicy) or config.alpha_roi != 1.0:
        raise ValueError('physical_crop requires CGAO without analytical alpha_roi scaling')
    _number(fusion_iou, 'fusion_iou', high=1)
    frames = _validate(traces, config, strategy)
    _ids(physical_frames, set(frames), 'physical_frames')
    rows, selected = [], {}
    for fid in sorted(frames):
        frame, record = frames[fid], physical_frames[fid]
        edge, local = traces.edge_timings[fid], traces.edge_predictions[fid]
        decision = strategy.decide(FrameContext(fid, tuple(local), frame.payload_bytes, edge.total))
        regions = build_roi_regions(decision.roi_boxes, frame.width, frame.height, cfg)
        if not isinstance(record, Mapping) or record.get('roi_mode') != 'physical_crop':
            raise ValueError(f'{fid}: expected physical_crop')
        crops = record.get('crops')
        if not isinstance(crops, (list, tuple)) or len(crops) != len(regions):
            raise ValueError(f'{fid}: missing or extra crop record')
        encode = _ms(record, 'encode_ms')
        geometry, fusion = (_ms(record, k, True) for k in ('geometry_ms', 'fusion_ms'))
        if not decision.offload and (encode or geometry or fusion):
            raise ValueError(f'{fid}: crop work on locally accepted frame')
        sent, decode, detector, remap = 0, 0., 0., 0.
        mapped = []
        for region, crop in zip(regions, crops, strict=True):
            ds, length, dec, det, rem = _crop_observation(
                crop, frame, region, cfg.jpeg_quality, config.evaluation.classes)
            mapped.extend(ds)
            sent += length
            decode += dec
            detector += det
            remap += rem
        selected[fid] = (fuse_edge_and_roi_detections(local, mapped, regions, fusion_iou)
                         if decision.offload else local)
        tx = 8*sent/(1000*config.bandwidth_mbps)
        rtt = config.rtt_ms if decision.offload else 0.
        elapsed = edge.total + geometry + encode + tx + rtt + decode + detector + remap + fusion
        energy = config.compute_power_w*edge.total + config.tx_power_w*tx
        _number(elapsed, f'{fid}.e2e_ms')
        _number(energy, f'{fid}.energy_mj')
        rows.append(dict(frame_id=fid, offload=decision.offload, crop_count=len(crops),
                         payload_bytes=frame.payload_bytes, transmitted_bytes=sent,
                         edge_sample_id=edge.sample_id, edge_ms=edge.total, geometry_ms=geometry,
                         encode_ms=encode, tx_ms=tx, rtt_ms=rtt, decode_ms=decode,
                         crop_detector_ms=detector, remap_ms=remap, fusion_ms=fusion,
                         e2e_ms=elapsed, energy_mj=energy,
                         prediction_source='edge_and_physical_roi' if decision.offload else 'edge',
                         selected_predictions=[asdict(d) for d in selected[fid]]))
    n = len(rows)
    sent = sum(r['transmitted_bytes'] for r in rows)
    total = sum(r['payload_bytes'] for r in rows)
    offloaded = [r for r in rows if r['offload']]
    count = len(offloaded)
    time = [r['e2e_ms'] for r in rows]
    summary = dict(n=n, offload_count=count, offload_ratio=count/n, transmitted_bytes=sent,
                   input_bytes=total, bandwidth_saving=1-sent/total,
                   mean_roi_bytes_all_frames=sent/n, mean_full_frame_bytes_all_frames=total/n,
                   mean_roi_bytes_offloaded=sent/count if count else None,
                   mean_full_frame_bytes_offloaded=(sum(r['payload_bytes'] for r in offloaded)/count
                                                    if count else None),
                   crop_count=sum(r['crop_count'] for r in rows),
                   mean_crop_count_all_frames=sum(r['crop_count'] for r in rows)/n,
                   mean_crop_count_offloaded=sum(r['crop_count'] for r in rows)/count if count else None,
                   latency_ms=dict(mean=float(np.mean(time)), p95=float(np.percentile(time, 95)),
                                   p99=float(np.percentile(time, 99))),
                   mean_energy_mj=math.fsum(r['energy_mj']/n for r in rows))
    strict = evaluate(selected, traces.references, config.evaluation)
    return dict(roi_mode='physical_crop',
                config=asdict(replace(config, policy='cgao', tau_low=strategy.tau_low, tau=strategy.tau)),
                rows=rows, summary=summary, accuracy=asdict(strict),
                annotation_relative=_physical_scores(selected, traces.references, config.evaluation, strict),
                metadata=dict(host_type='development-host', trace_kind=traces.trace_kind,
                              roi_config=asdict(cfg), fusion_iou=fusion_iou,
                              network_model='One RTT per offloaded frame bundle; sequential crops; no return bytes.',
                              energy_model='Only edge detector compute and modeled TX energy, excluding codec, geometry, fusion and cloud.',
                              trace_source='Measured JPEG lengths; CPU4 edge and RTX 4060 crop times for development_host_trace only.'))


def sweep(traces: TraceInputs, config: SimulationConfig = SimulationConfig()) -> dict:
    """21 CGAO points + two baseline families; cloud retains all three bandwidths."""
    bandwidths = (1.0, 5.0, 20.0)
    taus = (0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85)
    base = config  # Default RTT is 20 ms; preserve explicit caller settings.
    return {'baselines': {
        'all_edge': asdict(simulate(traces, replace(base, policy='all_edge', bandwidth_mbps=1.0))),
        'all_cloud': [asdict(simulate(traces, replace(base, policy='all_cloud', bandwidth_mbps=b)))
                      for b in bandwidths]},
        'cgao': [asdict(simulate(traces, replace(base, policy='cgao', bandwidth_mbps=b, tau=t)))
                 for b in bandwidths for t in taus],
        'grid_note': '21 CGAO points; 2 baseline families (1 edge + 3 bandwidth-dependent cloud runs).'}


def synthetic_traces() -> TraceInputs:
    frames = (FrameTrace('s0', 100, 100, 1000), FrameTrace('s1', 100, 100, 3000))
    edge = {'s0': (Detection((0, 0, 10, 10), 'crack', 0.3),), 's1': ()}
    cloud = {'s0': (Detection((0, 0, 10, 10), 'crack', 0.9),),
             's1': (Detection((20, 20, 30, 30), 'spallation', 0.9),)}
    return TraceInputs(frames, edge, cloud,
                       {f.frame_id: StageTiming(1, 8, 1, 10, f'edge-{f.frame_id}') for f in frames},
                       {f.frame_id: StageTiming(0.5, 1, 0.5, 2, f'cloud-{f.frame_id}') for f in frames},
                       {fid: ReferenceFrame(100, 100, boxes) for fid, boxes in cloud.items()},
                       provenance={'source': 'literal synthetic fixture v1; no model or dataset',
                                   'edge_profile': 'analytical CPU-4 reference, not measured',
                                   'cloud_profile': 'analytical RTX4060 reference, not measured',
                                   'timing_mapping': 'fixed sample IDs; no random draws',
                                   'split': 'synthetic demonstration only'})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--synthetic', action='store_true')
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parents[1] /
                        'docs/offload-sim-synthetic.json')
    parser.add_argument('--alpha-roi', type=float, default=1.0)
    args = parser.parse_args(argv)
    if not args.synthetic:
        parser.error('only --synthetic is supported; no dataset access')
    result = sweep(synthetic_traces(), SimulationConfig(alpha_roi=args.alpha_roi))
    result.update(host_type='development-host', trace_kind='synthetic_not_measured',
                  output_kind='analytical_simulation')
    encoded = json.dumps(result, indent=2, allow_nan=False) + '\n'
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(encoded, encoding='utf-8')
    print(f'Wrote {args.output}; synthetic_not_measured; development-host; analytical_simulation')


if __name__ == '__main__':
    main()
