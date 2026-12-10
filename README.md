# UAV FMS Portfolio

**A bounded research & engineering portfolio for single-UAV perception–communication–control co-design in bridge inspection—integrating a deterministic C++17/Python GNC foundation, onboard vision compression, and adaptive edge–cloud offloading.**

* **Scope & Final Boundary:** This repository is scoped to **single-UAV closed-loop edge perception and GNC co-design** under SWaP and wireless-link constraints, culminating in hardware-in-the-loop (HIL) latency/AoI-aware flight validation (Phase 4). Multi-UAV swarms and avionics protocol verification (`CL-TAV`) are maintained in separate repositories.
* **Current Status:** **Phases 1 & 2 Completed**; **Phase 3 In Progress** (**334 passed** in the development-host non-PyTorch logic regression baseline).

---

## Project Roadmap & Progress

| Phase | Scope & Engineering Rationale | Status | Milestones & Next Steps |
| :--- | :--- | :--- | :--- |
| **Phase 1: Deterministic Flight & GNC Foundation** | Establish the UAV simulation, `NED`/body & Hamilton quaternion contracts, attitude estimation, and C++17 cascaded control base | **Completed** | `321` GNC/integration pytest cases + `25/25` CTest entries (Debug & Release); [StrictDoc GNC](requirements/gnc.sdoc) |
| **Phase 2: Onboard Perception Compression** | Quantify single-device compute vs. accuracy trade-offs on **CODEBRIM** bridge-defect imagery (`1,040` audited images) | **Completed** | `YOLOv8n` L1 pruning (`-34.2%` params, `-25.7%` `CPU4` latency) & static INT8 (`2.50 MB`); Pareto frontier verified |
| **Phase 3: Adaptive Edge–Cloud Offloading** | Bridge onboard inference and wireless uplink limits via selective transmission | **In Progress** | **Done:** `CGAO` analytical replay (`11.0%` full-frame / `68.8%` ROI modeled savings), physical ROI replay, and development-host synthetic conformal/PI-ACI and STL/CUSUM verification (`92` logic tests);<br>**Next:** Physical replay of conformal fallback and lightweight VLM intent-driven partitioning |
| **Phase 4: Embedded HIL & Closed-Loop Co-Design** | Final repository milestone: deploy on embedded hardware and close the perception–control loop | **Planned** | `Jetson`-class TensorRT/ONNX profiling; couple perception latency / AoI bounds with UAV trajectory & hover control under `build/integration/` |

---

## Phases 2–3 Results: Bridge Defect Compression & CGAO (`CPU4` + CODEBRIM)

Using `1,040` audited CODEBRIM bridge-defect images (`832 / 104 / 104` split), structured L1-norm pruning reduces parameters by **34.2%** (`3.14M` → `2.06M`) and `CPU4` mean latency by **25.7%** (`60.76 ms` → `45.16 ms`), while `Pruned-INT8` shrinks model size by **80.4%** (`2.50 MB`).

| ONNX variant | Size (MB) | CPU4 mean (ms) | CPU4 P95 (ms) | Descriptive mAP@50 |
| :--- | ---: | ---: | ---: | ---: |
| FP32 baseline | 12.78 | 60.76 | 94.46 | 0.2997 |
| Pruned-FP32 | 8.48 | 45.16 | 66.01 | 0.2982 |
| Static INT8 | 3.59 | 60.86 | 78.26 | 0.2813 |
| Pruned-INT8 | 2.50 | 58.83 | 88.58 | 0.2805 |

All four variants form a non-dominated three-objective Pareto frontier across `mAP@50` (maximize), `CPU4 P95` latency (minimize), and ONNX size (minimize). With **Confidence-Gated Adaptive Offloading (`CGAO`, `[0.15, 0.35)`)**, `Pruned-FP32` offloaded `92 / 104` frames, restoring `crack` recall to the cloud baseline (`0.0902` → `0.1373`) while saving **11.0%** full-frame uplink bytes and **68.8%** modeled bytes under ROI payload scaling (`alpha_roi=0.35`).

* **Scope:** `CPU4` is a four-thread development-host profile (`20` warm-ups, `100` calls) paired with an `RTX 4060` CUDA reference; accuracy is reported as annotation-relative descriptive `mAP@50` (`864` XML class-box rows, `complete=false`), and network/energy metrics use the analytical model in [offload_sim_spec.md](edge_inference/docs/offload_sim_spec.md).

![Accuracy vs. Latency Frontiers](edge_inference/docs/figures/01-accuracy-latency-frontiers.svg)

![Energy and Byte Savings](edge_inference/docs/figures/02-energy-and-byte-savings.svg)

---

## Repository Structure

```text
edge_inference/           CODEBRIM audit, YOLOv8n pruning/INT8 quantization, CGAO offloading & plots
  ├── docs/               Technical note, offloading spec, and SVG figures
  ├── logs/evidence/      18 SHA-256-verified run records (2026-11-24)
  ├── scripts/            Data prep, pruning, quantization, and experiment replay scripts
  └── src/                Detector adapters, ONNX profiler, and offloading simulator
gnc_baseline/             Deterministic simulation, attitude estimation, C++17 controller & Python bindings
requirements/             StrictDoc .sdoc requirements (GNC-REQ-0001..0030, EDG-REQ-0034..0046)
systems_engineering/      Generated engineering reports
```

## Architecture, Evidence & Traceability

- **EDGE (`edge_inference/`):** [Module guide](edge_inference/README.md), [Technical Note](edge_inference/docs/technical_note_uav_edge_offloading.md), [Offloading Spec](edge_inference/docs/offload_sim_spec.md), and [18 SHA-256-verified run records](edge_inference/logs/evidence/2026-11-24/README.md).
- [conformal_policy.py](edge_inference/src/conformal_policy.py): temperature scaling, CRC three-state full-frame fallback, and causal sliding-window PI-ACI (`EDG-REQ-0043–0044`); development-host pure-logic and synthetic-trace verification.
- [runtime_monitor.py](edge_inference/src/runtime_monitor.py): STL robustness/bounded recovery and Gaussian/Bernoulli CUSUM drift detection (`EDG-REQ-0045–0046`); development-host offline/synthetic-trace verification.
- **GNC (`gnc_baseline/`):** Simulation, attitude estimation, and cascaded control sharing explicit `NED`/body, SI-unit, and scalar-first Hamilton quaternion contracts.
- **Traceability (`requirements/`):** [StrictDoc requirements index](requirements/README.md) · [offline requirements view](overview.html#requirements) (`EDG-REQ-0034`–`0046`; lifecycle and implementation states listed individually).

## Verification and reproduction

Build each track independently. The root CMake presets build only GNC, under
`gnc_baseline/build/{debug,release}/`. EDGE temporary work goes under
`edge_inference/build/`; its datasets, model weights and retained runs stay separate.
Reserve root `build/integration/<experiment>/<run-id>/` for future experiments
that actually combine tracks. Running both test suites does not require an integration build.

Current non-PyTorch logic regression: **334 passed** (GNC simulation/estimation/integration 242 + EDGE offloading/physical-replay/conformal/runtime-monitor 92), on the development host. Historical full build verification: **442 pytest cases passed** (simulation 25, estimation 52, control 79, integration 165, EDGE 121) and **25/25 CTest entries passed in both Debug and Release**, including four C++ mutation tests and the Python binding/adapter suite. The configurations repeat the same tests, and the binding suite overlaps the pytest count.

From the repository root, in Bash with Python 3.11 and the project dependencies active:

```bash
# C++17 compiler and Ninja required. Use the binding built for this Python.
for preset in gnc-controller-debug gnc-controller-release; do
  cmake --preset "$preset" -DPython3_EXECUTABLE="$(python -c 'import sys; print(sys.executable)')" || exit 1
  cmake --build --preset "$preset" || exit 1
  ctest --preset "$preset" --output-on-failure || exit 1
done

# Each pytest invocation runs in its own track, not at the repository root.
(cd gnc_baseline/simulation && python -m pytest -q)
(cd gnc_baseline/estimation && python -m pytest -q)
(cd gnc_baseline/control && python -m pytest -q)
(cd gnc_baseline/integration && python -m pytest -q)
(cd edge_inference && python -m pytest -q)

# Check the committed offline view without rewriting it.
python requirements/render_overview.py --check
```

To verify the three-objective frontier **with the retained hash-matched JSONs** (four CPU4 profiles and the replay result), run:

```bash
python -m edge_inference.scripts.plot_offloading_results pareto
```

This reads cached results; it neither trains a model nor runs inference.
See the [Day 3–4 experiment log](edge_inference/logs/2026-11-24_day3_4_offloading_simulation_and_traceability.md) for the provenance of the replay and figures.

For GNC imports outside the checkout, run `python -m pip install -e . --no-build-isolation --no-deps` in an environment with NumPy, setuptools and wheel.
Import from `gnc_baseline.simulation`, `gnc_baseline.estimation`, `gnc_baseline.control` or
`gnc_baseline.integration`. The native binding is `gnc_controller`; there are no legacy import aliases.
