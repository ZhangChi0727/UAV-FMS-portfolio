from copy import deepcopy
import numpy as np
import pytest
from src.runtime_monitor import (
    stl_always_upper, stl_bounded_recovery, GaussianCUSUM,
    BernoulliCUSUM, monitor_simulation_rows,
)
from src.offload_sim import simulate, synthetic_traces, SimulationConfig


def test_upper_margin():
    assert [stl_always_upper([1, x], 3) for x in (2, 3, 4)] == [1, 0, -1]


def test_recovery():
    assert stl_bounded_recovery([4, 4, 2], 3, 2) == 1
    assert stl_bounded_recovery([4, 4, 2], 3, 1) == -1
    assert stl_bounded_recovery([2, 4], 3, 3) == -1
    assert stl_bounded_recovery([1, 2], 3, 0) == 1
    assert stl_bounded_recovery([4, 3], 3, 1) == 0


def test_gaussian_step_reset():
    c = GaussianCUSUM(10, 2)
    assert all(c.step(10) == (0, False) for _ in range(20))
    assert [c.step(13)[1] for _ in range(5)] == [False]*4+[True]
    c.reset()
    assert c.step(10) == (0, False)


def test_bernoulli_shift():
    c = BernoulliCUSUM(.1, .35)
    # 确定性 10% / 35% 序列；不声称所有随机标称流都不误报。
    assert not any(c.step(e)[1] for e in ([1]+[0]*9)*10)
    assert any([c.step(e)[1] for e in ([1]*7+[0]*13)*10])
    c.reset()
    assert c.step(1)[0] == pytest.approx(np.log(3.5))
    c.reset()
    assert c.step(0) == (0, False)


def test_invalid_inputs():
    for signal in ([], [np.nan], [[1]]):
        with pytest.raises(ValueError):
            stl_always_upper(signal, 3)
    with pytest.raises(ValueError):
        stl_bounded_recovery([1], 3, -1)
    with pytest.raises(ValueError):
        GaussianCUSUM(0, 0)
    with pytest.raises(ValueError):
        BernoulliCUSUM(.3, .1)


def test_simulation_integration():
    rows = simulate(synthetic_traces(), SimulationConfig()).rows
    original = deepcopy(rows)
    limit = max(r["e2e_ms"] for r in rows)-1
    g, b = GaussianCUSUM(0, 1, k=0, h=.001), BernoulliCUSUM(.1, .35, h=.01)
    result = monitor_simulation_rows(rows, latency_limit_ms=limit,
                                     latency_cusum=g, offload_cusum=b)
    assert result["stl_latency_robustness"] == -1
    assert result["latency_violated"] is True
    assert result["latency_alarm_step"] == 0
    assert result["offload_alarm_step"] == next(i for i, r in enumerate(rows) if r["offload"])
    expected = min(max(limit-r["e2e_ms"] for r in rows[i:i+4])
                   for i, r in enumerate(rows) if r["e2e_ms"] > limit)
    assert result["stl_recovery_robustness"] == expected
    assert rows == original


def test_optional_detectors_and_first_alarm():
    rows = [dict(e2e_ms=x, offload=True) for x in (1, 2, 4)]
    r = monitor_simulation_rows(rows, latency_limit_ms=5)
    assert r["latency_alarm_step"] is r["offload_alarm_step"] is None
    r = monitor_simulation_rows(rows, latency_limit_ms=5,
                               latency_cusum=GaussianCUSUM(0, 1, 0, 3))
    assert r["latency_alarm_step"] == 1
