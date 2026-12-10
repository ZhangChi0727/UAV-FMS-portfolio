"""Synthetic replay: never load a dataset, detector, or encoder."""
from dataclasses import replace

import pytest

from src.offload_sim import (Detection, SimulationConfig, simulate,
                             simulate_physical_roi, synthetic_traces)
from src.roi_cropper import ROIConfig


def example():
    t = synthetic_traces()
    t = replace(t, references={k: replace(v, complete=False) for k, v in t.references.items()},
                edge_predictions={'s0': [Detection((20, 20, 30, 30), 'crack', .3)], 's1': []})
    crop = dict(frame_id='s0', width=100, height=100, region_xyxy=[20, 20, 30, 30],
                jpeg_quality=85, byte_length=5000, payload_sha256='ab'*32,
                decode_ms=2., timings_ms=dict(preprocess=2., inference=4., postprocess=1., total=8.),
                detections=[dict(bbox=[1, 2, 9, 6], class_id='crack', confidence=.99)], remap_ms=.2)
    raw = {'s0': dict(roi_mode='physical_crop', geometry_ms=.25, encode_ms=3., fusion_ms=.05,
                      crops=[crop]), 's1': dict(roi_mode='physical_crop', encode_ms=0., crops=[])}
    return t, raw


def replay(t, raw, **kwargs):
    return simulate_physical_roi(t, raw, SimulationConfig(**kwargs),
                                 roi_config=ROIConfig(min_crop_size=1, pad_ratio=0))


def test_physical_roi_measured_bytes_and_stages_do_not_imply_coverage():
    t, raw = example()
    p = replay(t, raw, bandwidth_mbps=20)
    assert p['roi_mode'] == 'physical_crop'
    assert p['summary']['bandwidth_saving'] == -.25  # 5,000 JPEG vs 4,000 full-frame bytes
    assert p['summary']['crop_count'] == 1
    r, local = p['rows']
    assert r['tx_ms'] == 2.
    assert r['e2e_ms'] == pytest.approx(10 + .25 + 3 + 2 + 20 + 2 + 8 + .2 + .05)
    assert local['e2e_ms'] == 10 and local['crop_count'] == 0
    assert r['selected_predictions'][0]['bbox'] == (21., 22., 29., 26.)
    assert not p['accuracy']['available'] and p['accuracy']['map50'] is None
    # The crop misses the reference. Copying the full-frame detection instead would match it.
    assert p['annotation_relative']['map50'] == 0
    assert p['annotation_relative']['per_class']['crack']['recall'] == 0
    assert p['annotation_relative']['complete'] is False
    slow = replay(t, raw, bandwidth_mbps=1)
    assert slow['rows'][0]['e2e_ms'] == pytest.approx(r['e2e_ms'] + 38)
    assert slow['annotation_relative'] == p['annotation_relative']


def test_empty_crop_result_not_missing_and_scaling_is_not_physical():
    t, raw = example()
    raw['s0']['crops'][0]['detections'] = []
    assert replay(t, raw)['rows'][0]['selected_predictions'] == []
    with pytest.raises(ValueError, match='alpha_roi'):
        replay(t, raw, alpha_roi=.35)
    analytical = simulate(t, SimulationConfig(alpha_roi=.35))
    assert not analytical.accuracy.available and analytical.accuracy.map50 is None
    assert analytical.rows[0]['transmitted_bytes'] == 350


def test_exact_remap_can_score_without_upgrading_incomplete_references():
    t, raw = example()
    refs = dict(t.references)
    refs['s0'] = replace(refs['s0'], boxes=(Detection((21., 22., 29., 26.), 'crack', 1.),))
    result = replay(replace(t, references=refs), raw)
    assert result['accuracy']['available'] is False
    scores = result['annotation_relative']
    assert scores['per_class']['crack'] == dict(support=1, ap50=1., ap50_95=1., recall=1.)
    assert scores['map50'] == scores['map50_95'] == .5  # crack found, spallation missed
    assert scores['per_class']['corrosion_stain']['recall'] is None


@pytest.mark.parametrize('where,key,value', [
    ('s0', 'roi_mode', 'analytical'),
    ('s0', 'crops', []),
    ('crop', 'width', 99),
    ('crop', 'frame_id', 's1'),
    ('crop', 'jpeg_quality', 95),
    ('crop', 'payload_sha256', '123'),
    ('crop', 'region_xyxy', [20, 20, 31, 30]),
    ('crop', 'detections', None),
    ('crop', 'byte_length', 0),
    ('crop', 'decode_ms', float('nan')),
    ('crop', 'timings_ms', {'inference': 4.}),
    ('s1', 'encode_ms', 1.),
])
def test_invalid_physical_crop_evidence_fails_closed(where, key, value):
    t, raw = example()
    (raw['s0']['crops'][0] if where == 'crop' else raw[where])[key] = value
    with pytest.raises(ValueError):
        replay(t, raw)
