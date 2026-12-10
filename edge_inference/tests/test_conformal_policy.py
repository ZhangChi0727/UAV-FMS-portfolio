"""Development-host analytical tests; no hardware, network or flight measurements."""
from dataclasses import replace
import math

import pytest

from src.conformal_policy import (
    ConformalFallbackPolicy, PIACIController,
    calibrate_crc_threshold, calibrate_probability,
)
from src.offload_sim import (
    CGAOPolicy, Detection, FrameContext, ObservedFrameTrace,
    OffloadDecision, SimulationConfig, simulate, synthetic_traces,
)


def _detection(score, offset=0):
    return Detection((offset, offset, offset + 10, offset + 10), 'crack', score)


def _context(scores=(), *, risk=None, uq=None):
    return FrameContext('frame', tuple(_detection(p, i) for i, p in enumerate(scores)),
                        1000, 10., uq_radius=uq, frame_risk_score=risk)


def test_temperature_probability_scaling_and_domain_boundaries():
    for p in (0., .01, .5, .99, 1.):
        assert calibrate_probability(p, 1.) == pytest.approx(p, abs=1e-10)
        assert 0 <= calibrate_probability(p, 3.) <= 1
    assert calibrate_probability(.99, 3.) == pytest.approx(.8222558753999781)
    assert calibrate_probability(.5, 1e-8) == .5
    assert calibrate_probability(.99, 1e-8) == 1.
    for p, temperature in ((-.1, 1), (1.1, 1), (math.nan, 1), (.5, 0), (.5, math.inf)):
        with pytest.raises(ValueError):
            calibrate_probability(p, temperature)


def test_crc_threshold_monotonicity_and_manual_plus_one_correction():
    risks = [.125] * 10 + [.25] * 4 + [.5] * 3 + [.75] * 3
    uncertainty, local, roi = [-1.] * 20, [True] * 10 + [False] * 10, [False] * 20
    grid = (0., .25, .5, .75, 1.)

    def corrected(q):
        # Count misses independently of the calibrator; background frames are absent.
        misses = sum(not (hit or risk >= q) for risk, hit in zip(risks, local))
        return (misses + 1) / (len(risks) + 1)

    thresholds = []
    for budget in (.10, .25, .50):
        q = calibrate_crc_threshold(risks, uncertainty, local, roi, budget, grid_size=5)
        assert q == max(point for point in grid if corrected(point) <= budget)
        assert corrected(q) <= budget
        thresholds.append(q)
    assert thresholds == sorted(thresholds)
    assert thresholds[:2] == [.25, .5]
    assert corrected(.5) == pytest.approx(5 / 21)  # Four misses plus the finite-sample correction.


def test_crc_small_samples_empty_input_zero_budget_and_ties():
    assert calibrate_crc_threshold([], [], [], [], .1) == 0.
    assert calibrate_crc_threshold([.5] * 3, [-1.] * 3, [False] * 3, [False] * 3, .1) == 0.
    assert calibrate_crc_threshold([.5] * 3, [-1.] * 3, [True] * 3, [True] * 3, 0.) == 0.
    # Risk equal to q triggers full-frame recovery; three positives give a 1/4 floor.
    assert calibrate_crc_threshold([.5] * 3, [-1.] * 3, [False] * 3, [False] * 3,
                                   .25, grid_size=5) == .5
    assert calibrate_crc_threshold([0.] * 3, [.5] * 3, [False] * 3, [True] * 3,
                                   .25, grid_size=5) == .5  # ROI recovery also includes a threshold tie.
    # ROI preserves existing local hits even when its separate recovery flag is false.
    assert calibrate_crc_threshold([0.] * 3, [1.] * 3, [True] * 3, [False] * 3,
                                   .25, grid_size=5) == 1.
    for args in (([.1], [], [True], [False], .1),
                 ([.1], [-.5], [True], [False], .1),
                 ([math.nan], [-1], [True], [False], .1),
                 ([.1], [-1], [True], [False], -.1)):
        with pytest.raises(ValueError):
            calibrate_crc_threshold(*args)


def test_frame_risk_precedes_uq_and_empty_candidates_can_fall_back():
    policy = ConformalFallbackPolicy(q_hat=.5)
    assert policy.decide(_context((), risk=.5)).mode == 'full_frame'
    assert policy.decide(_context((), uq=.9)).mode == 'full_frame'
    assert policy.decide(_context((.99,), risk=.9, uq=.1)).mode == 'full_frame'
    # An explicit frame risk is authoritative; uq_radius is only its fallback.
    assert policy.decide(_context((), risk=.1, uq=.9)).mode == 'local'
    assert policy.decide(_context((), risk=.1)).offload is False
    for risk in (math.nan, -.1):
        with pytest.raises(ValueError):
            policy.decide(_context((), risk=risk))


def test_local_roi_full_routes_use_temperature_and_raw_retention_floor():
    raw = ConformalFallbackPolicy(.15, temperature=1.)
    calibrated = ConformalFallbackPolicy(.15, temperature=3.)
    frame = _context((.99,), risk=.01)
    assert raw.decide(frame).mode == 'local'
    roi = calibrated.decide(frame)
    assert roi.offload and roi.mode == 'roi' and roi.roi_boxes == (frame.edge_detections[0].bbox,)
    assert calibrated.decide(replace(frame, frame_risk_score=.2)).mode == 'full_frame'
    floor = ConformalFallbackPolicy(.5, tau_low=.15)
    assert floor.decide(_context((.149,), risk=.1)).mode == 'local'
    assert floor.decide(_context((.15,), risk=.1)).mode == 'roi'
    assert floor.decide(_context((.5,), risk=.1)).mode == 'roi'  # Inclusive uncertainty threshold.
    for kwargs in ({'q_hat': -.1}, {'q_hat': .5, 'temperature': 0}, {'q_hat': .5, 'tau_low': -.1}):
        with pytest.raises(ValueError):
            ConformalFallbackPolicy(**kwargs)


def test_pi_controller_step_window_eviction_clipping_and_reset():
    pi, pure = PIACIController(kp=.2), PIACIController(kp=0.)
    for _ in range(10):  # Steady interval followed by a step to repeated misses.
        pi.step(0)
        pure.step(0)
    pi_step, pure_step = [pi.step(1) for _ in range(10)], [pure.step(1) for _ in range(10)]
    assert next(i for i, a in enumerate(pi_step, 1) if a <= .05) == 3
    assert next(i for i, a in enumerate(pure_step, 1) if a <= .05) == 7
    assert all(0 <= a <= 1 for a in pi_step + pure_step)
    controller = PIACIController(alpha_target=.1, gamma=.05, kp=.2, window=3)
    assert controller.integral == controller.alpha_eff == .1
    assert controller.step(1) == 0.
    assert controller.integral == pytest.approx(.055)
    controller.step(0)
    controller.step(0)
    assert controller.step(0) == pytest.approx(.09)  # The initial miss has left the window.
    assert controller.integral == pytest.approx(.07)
    for _ in range(250):
        controller.step(1)
    assert controller.integral == controller.alpha_eff == 0.
    for _ in range(250):
        controller.step(0)
    assert controller.integral == controller.alpha_eff == 1.
    controller.reset()
    fresh = PIACIController(alpha_target=.1, gamma=.05, kp=.2, window=3)
    assert controller.integral == controller.alpha_eff == .1
    assert controller.step(0) == fresh.step(0)  # Reset clears the proportional history as well.
    with pytest.raises(ValueError):
        controller.step(2)
    with pytest.raises(ValueError):
        PIACIController(gamma=math.inf)


def test_simulation_full_frame_preserves_bytes_accuracy_and_edge_cost():
    traces = synthetic_traces()
    risk_frames = tuple(ObservedFrameTrace(**vars(f), frame_risk_score=.9) for f in traces.frames)
    uq_frames = tuple(ObservedFrameTrace(**vars(f), uq_radius=.9) for f in traces.frames)

    class FullFrameCGAO(CGAOPolicy):
        def decide(self, context):
            return OffloadDecision(True, (), 'explicit full override', 'full_frame')

    for frames, policy in ((risk_frames, ConformalFallbackPolicy(.5)),
                           (uq_frames, ConformalFallbackPolicy(.5)),
                           (traces.frames, FullFrameCGAO())):
        result = simulate(replace(traces, frames=frames),
                          SimulationConfig(policy=policy, alpha_roi=.2, bandwidth_mbps=1))
        assert [row['offload'] for row in result.rows] == [True, True]
        assert [row['transmitted_bytes'] for row in result.rows] == [1000, 3000]
        assert [row['edge_ms'] for row in result.rows] == [10, 10]
        assert [row['e2e_ms'] for row in result.rows] == [40, 56]
        assert [row['energy_mj'] for row in result.rows] == [124, 172]
        assert result.accuracy.available and result.accuracy.map50 == pytest.approx(1.)


def test_mixed_roi_accounting_accuracy_suppression_and_legacy_compatibility():
    traces = synthetic_traces()

    class MixedPolicy:
        def decide(self, context):
            if context.frame_id == 's0':
                return OffloadDecision(True, (context.edge_detections[0].bbox,), 'ROI proxy', 'roi')
            return OffloadDecision(True, (), 'full frame', 'full_frame')

    for alpha, expected in ((.5, [500, 3000]), (1., [1000, 3000])):
        result = simulate(traces, SimulationConfig(policy=MixedPolicy(), alpha_roi=alpha, bandwidth_mbps=1))
        assert [row['transmitted_bytes'] for row in result.rows] == expected
        assert [row['tx_ms'] for row in result.rows] == pytest.approx([8 * expected[0] / 1000, 24])
        assert not result.accuracy.available and result.accuracy.map50 is None
        assert 'ROI' in result.accuracy.reason
    legacy = simulate(traces, SimulationConfig(policy='cgao', alpha_roi=.5, bandwidth_mbps=1))
    assert [row['transmitted_bytes'] for row in legacy.rows] == [500, 0]
    assert not legacy.accuracy.available
    assert simulate(traces, SimulationConfig(policy='cgao', alpha_roi=1.)).accuracy.available
    cloud = simulate(traces, SimulationConfig(policy='all_cloud', alpha_roi=.5))
    assert [row['transmitted_bytes'] for row in cloud.rows] == [1000, 3000]
    assert [row['edge_ms'] for row in cloud.rows] == [0, 0]
    assert cloud.accuracy.available
