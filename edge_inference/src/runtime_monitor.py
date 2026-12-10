"""有限轨迹 STL 裕度与在线上侧 CUSUM；不改变模拟器记录。"""
import numpy as np


def _signal(signal, limit):
    x = np.asarray(signal, dtype=float)
    if x.ndim != 1 or not x.size or not np.all(np.isfinite(x)) or not np.isfinite(limit):
        raise ValueError("需要非空有限一维信号与有限上界")
    return x


def stl_always_upper(signal, limit: float) -> float:
    return float(np.min(limit - _signal(signal, limit)))


def stl_bounded_recovery(signal, limit: float, horizon: int) -> float:
    x = _signal(signal, limit)
    if isinstance(horizon, bool) or not isinstance(horizon, (int, np.integer)) or horizon < 0:
        raise ValueError("horizon 必须是非负整数")
    violations = np.flatnonzero(x > limit)
    # 轨迹尾部截断窗口，不假设尚未观察到的未来已经恢复。
    return float(min((np.max(limit-x[t:t+horizon+1]) for t in violations),
                     default=np.min(limit-x)))


class GaussianCUSUM:
    def __init__(self, mu0: float, sigma: float, k: float = .5, h: float = 5.):
        if not np.all(np.isfinite([mu0, sigma, k, h])) or sigma <= 0 or k < 0 or h <= 0:
            raise ValueError("参数需有限，sigma/h > 0，k >= 0")
        self.mu0, self.sigma, self.k, self.h = mu0, sigma, k, h
        self.reset()

    def reset(self):
        self.s = 0.

    def step(self, x: float) -> tuple[float, bool]:
        if not np.isfinite(x):
            raise ValueError("观测必须有限")
        self.s = max(0., self.s + (x-self.mu0)/self.sigma-self.k)
        return float(self.s), bool(self.s >= self.h)


class BernoulliCUSUM:
    def __init__(self, p0: float, p1: float, h: float = 4.):
        if not 0 < p0 < p1 < 1 or not np.isfinite(h) or h <= 0:
            raise ValueError("需要 0 < p0 < p1 < 1 且有限 h > 0")
        self.h = h
        self.increments = (np.log((1-p1)/(1-p0)), np.log(p1/p0))
        self.reset()

    def reset(self):
        self.s = 0.

    def step(self, err_t: int) -> tuple[float, bool]:
        if err_t not in (0, 1):
            raise ValueError("指示量只能为 0 或 1")
        self.s = max(0., self.s + self.increments[int(err_t)])
        return float(self.s), bool(self.s >= self.h)


def monitor_simulation_rows(rows, *, latency_limit_ms: float, recovery_horizon: int = 3,
                            latency_cusum: GaussianCUSUM | None = None,
                            offload_cusum: BernoulliCUSUM | None = None) -> dict:
    """零基首次报警索引；读取 rows，推进传入检测器状态，不自动 reset。"""
    rows = tuple(rows)
    latency = _signal([r["e2e_ms"] for r in rows], latency_limit_ms)
    offload = [r["offload"] for r in rows]
    if any(e not in (0, 1) for e in offload):
        raise ValueError("offload 必须为二值")
    recovery = stl_bounded_recovery(latency, latency_limit_ms, recovery_horizon)
    robustness = stl_always_upper(latency, latency_limit_ms)
    alarms = []
    for detector, values in ((latency_cusum, latency), (offload_cusum, offload)):
        first = None
        if detector is not None:
            for i, value in enumerate(values):
                _, alarm = detector.step(value)
                if alarm and first is None:
                    first = i
        alarms.append(first)
    return dict(stl_latency_robustness=robustness, stl_recovery_robustness=recovery,
                latency_violated=robustness < 0, latency_alarm_step=alarms[0],
                offload_alarm_step=alarms[1])
