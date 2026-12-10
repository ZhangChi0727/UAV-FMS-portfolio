"""Observation-only conformal routing and a causal, clipped PI-ACI controller."""
from collections import deque
from dataclasses import dataclass, field
import math

import numpy as np

from .offload_sim import FrameContext, OffloadDecision


def calibrate_probability(confidence: float, temperature: float) -> float:
    """Scale log-odds; T > 1 pulls probabilities toward 0.5."""
    if (not np.isfinite([confidence, temperature]).all()
            or not 0 <= confidence <= 1 or temperature <= 0):
        raise ValueError('confidence must be in [0, 1]; temperature must be positive and finite')
    p = float(np.clip(confidence, 1e-12, 1 - 1e-12))
    z = (math.log(p) - math.log1p(-p)) / temperature
    tail = math.exp(-abs(z))  # Stable sigmoid for either sign, including very small T.
    return 1 / (1 + tail) if z >= 0 else tail / (1 + tail)


def calibrate_crc_threshold(frame_risks, max_uncertainties, local_hits, roi_hits,
                            alpha_target: float, grid_size: int = 1001) -> float:
    """Calibrate on positive frames only; full-frame recovery has zero modeled loss.

    Uncertainties use calibrated candidates surviving tau_low; -1 denotes no box.
    ROI retains local hits. Independent calibration/test positives must be exchangeable.
    Empty data or a budget below the +1 floor returns the strictest grid point q=0,
    without a finite-sample certificate. q=0 forces full upload only with observed risk.
    """
    arrays = [np.asarray(a, dtype=float) for a in
              (frame_risks, max_uncertainties, local_hits, roi_hits)]
    if any(a.ndim != 1 for a in arrays) or len({a.size for a in arrays}) != 1:
        raise ValueError('calibration arrays must be one-dimensional and aligned')
    risks, uncertainty, local, roi = arrays
    if (not np.isfinite(alpha_target) or not 0 <= alpha_target <= 1
            or not isinstance(grid_size, int) or grid_size < 2
            or not np.isfinite(np.concatenate(arrays)).all()
            or np.any((risks < 0) | (risks > 1))
            or np.any((uncertainty != -1) & ((uncertainty < 0) | (uncertainty > 1)))
            or not np.isin(local, [0, 1]).all() or not np.isin(roi, [0, 1]).all()):
        raise ValueError('invalid risk, uncertainty, hit indicator, budget or grid size')
    n = risks.size
    if n == 0 or alpha_target < 1 / (n + 1):
        return 0.0
    grid = np.linspace(0, 1, grid_size)  # Fixed before observing calibration outcomes.
    local, roi = local.astype(bool), roi.astype(bool)
    loss = np.where(risks[:, None] >= grid, False,
                    np.where(uncertainty[:, None] >= grid,
                             ~(local | roi)[:, None], ~local[:, None]))
    corrected = (loss.sum(axis=0) + 1) / (n + 1)  # Denominator counts positive frames only.
    feasible = np.flatnonzero(corrected <= alpha_target)
    return float(grid[feasible[-1]]) if feasible.size else 0.0


@dataclass(frozen=True)
class ConformalFallbackPolicy:
    q_hat: float
    temperature: float = 1.0
    tau_low: float = 0.15

    def __post_init__(self):
        if (not np.isfinite([self.q_hat, self.temperature, self.tau_low]).all()
                or not 0 <= self.q_hat <= 1 or self.temperature <= 0
                or not 0 <= self.tau_low <= 1):
            raise ValueError('q_hat/tau_low must be in [0, 1]; temperature must be positive')

    def decide(self, context: FrameContext) -> OffloadDecision:
        risk = context.frame_risk_score if context.frame_risk_score is not None else context.uq_radius
        if risk is not None and (not np.isfinite(risk) or risk < 0):
            raise ValueError('frame risk must be finite and nonnegative')
        if risk is not None and risk >= self.q_hat:
            return OffloadDecision(True, (), 'conformal_full_frame_fallback', 'full_frame')
        calibrated = ((d, calibrate_probability(d.confidence, self.temperature))
                      for d in context.edge_detections)
        boxes = tuple(d.bbox for d, p in calibrated
                      if d.confidence >= self.tau_low and 1 - p >= self.q_hat)
        if boxes:
            return OffloadDecision(True, boxes, 'conformal_roi_offload', 'roi')
        return OffloadDecision(False, (), 'local_accept', 'local')


@dataclass
class PIACIController:
    """Clipped PI control; step observes the current error and returns NEXT-frame alpha."""
    alpha_target: float = 0.10
    gamma: float = 0.01
    kp: float = 0.20
    window: int = 10
    integral: float = field(init=False)
    alpha_eff: float = field(init=False)
    _errors: deque = field(init=False, repr=False)

    def __post_init__(self):
        if (not np.isfinite([self.alpha_target, self.gamma, self.kp]).all()
                or not 0 <= self.alpha_target <= 1 or self.gamma <= 0 or self.kp < 0
                or not isinstance(self.window, int) or self.window < 1):
            raise ValueError('invalid target, positive integral gain, nonnegative kp or window')
        self.reset()

    def reset(self):
        self.integral = self.alpha_eff = float(self.alpha_target)
        self._errors = deque(maxlen=self.window)

    def step(self, err_t: int) -> float:
        if err_t not in (0, 1):
            raise ValueError('err_t must be 0 or 1')
        self.integral = float(np.clip(self.integral + self.gamma*(self.alpha_target - err_t), 0, 1))
        self._errors.append(int(err_t))  # Only revealed errors enter the causal rolling window.
        # P acts on the recent error mean; no derivative of the binary error signal.
        proportional = self.kp*(self.alpha_target - sum(self._errors)/len(self._errors))
        self.alpha_eff = float(np.clip(self.integral + proportional, 0, 1))
        return self.alpha_eff
