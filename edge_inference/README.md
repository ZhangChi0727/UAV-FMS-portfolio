# EDGE: Bridge Inspection Model Compression & Offloading

The `edge_inference/` track covers **CODEBRIM** data hygiene auditing, `YOLOv8n` structured L1-norm pruning and static INT8 quantization, development-host ONNX profiling, and trace-driven **CGAO** offloading replay. See the [technical note](docs/technical_note_uav_edge_offloading.md) for full quantitative results and the [2026-11-24 evidence manifest](logs/evidence/2026-11-24/README.md) for the 18 SHA-256-verified run records. `EDG-REQ-0034`–`0041` are approved and implemented.

## Module Layout

* `configs/baseline.yaml`: CLI defaults for image size, warm-up, runs, and CPU threads.
* `src/detector.py`: ONNX raw `YOLOv8` detection-head adapter and Ultralytics adapter.
* `src/benchmark.py`: Stage timings (`preprocess`, `inference`, `postprocess`, `total`) on synthetic or ONNX inputs.
* `src/offload_sim.py`: Analytical offloading simulator (`All-Edge`, `All-Cloud`, `CGAO`) and `greedy-101point-v1` offline evaluator.
* `scripts/`: `prepare_codebrim.py`, `train_baseline.py`, `export_fp32_trace.py`, `compress_pruning.py`, `quantize_int8.py`, `eval_compression_variants.py`, `run_offloading_experiments.py`, `plot_offloading_results.py`.
* `data/` & `models/`: Local datasets and weights (not committed). Scratch outputs under `edge_inference/build/` are non-evidence artifacts.

## Quick Commands

Run from `edge_inference/` (or use `python -m edge_inference...` from repo root for figure reproduction):

```bash
# 1. Run EDGE unit tests (121 tests)
python -m pytest -q

# 2. Synthetic detector benchmark or actual ONNX model profiling
python -m src.benchmark --synthetic
python -m src.benchmark --model path/to/model.onnx --provider cpu --threads 4

# 3. Synthetic offloading replay (writes docs/offload-sim-synthetic.json)
python -m src.offload_sim --synthetic

# 4. Reproduce Pareto & savings figures from cached JSONs (from repo root)
python -m edge_inference.scripts.plot_offloading_results figures
```

## Measurement & Replay Scope

* **Hardware & Execution:** `CPU4` (`intra_op=4`) and `RTX 4060` CUDA measurements are development-host profiles rather than onboard Jetson/ARM or flight telemetry. `--imgsz` controls synthetic input size; raw `YOLOv8` ONNX output format is required.
* **Analytical Replay:** `offload_sim.py` sweeps 21 CGAO points plus `All-Edge` and 3 bandwidth-dependent `All-Cloud` points (25 records). Ground truth is restricted to the offline evaluator; `--alpha-roi` scales modeled transmitted bytes only. Because CODEBRIM XML annotations do not guarantee exhaustive negative coverage (`complete=false`), accuracy is reported as annotation-relative descriptive `mAP`.

## Environment Setup (Windows, Python 3.11)

From the repository root, create an isolated `.venv` with headless Ultralytics and a single `onnxruntime-gpu` distribution (supports both CUDA and CPU):

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt
.venv/Scripts/python.exe -m pip install torch==2.6.0 torchvision==0.21.0 --index-url https://download.pytorch.org/whl/cu124
.venv/Scripts/python.exe -m pip install -r edge_inference/requirements.txt -c requirements.txt torch==2.6.0 torchvision==0.21.0
.venv/Scripts/python.exe -m pip check
```

> **Windows Anaconda Note:** If using Anaconda Python 3.11.5 where older MSVC 14.29 DLLs shadow the system runtime (causing ORT DLL error `1114`), preload `msvcp140*.dll` from `%SystemRoot%/System32` via a `.venv`-local `sitecustomize.py` instead of modifying system DLLs.
