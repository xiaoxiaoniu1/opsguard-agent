# OpsGuard-Agent Architecture & Engineering Contract

## 1. System Overview & Module Boundaries
OpsGuard-Agent is a 100% pure-Python AIOps diagnosis (`diagnose` / OpenRCA 1.0), code repair (`code_fix` / Gemma 4 & SWE-bench), and offline Dual-Gate self-evolution (`OpsHarness`) harness.

- `agent/core/`: Execution loop, hooks, run context, verification, remediation gating, and code ACI (`code_aci.py`). Never import benchmark evaluators (`eval/` or `scripts/server/`) from `agent/core/`.
- `agent/agents/`: Production `diagnose.py`, `code_fix.py`, and role prompts.
- `agent/integrations/`: Read-only telemetry adapters (`openrca_adapter.py`, `ops_tools.py`) and repair workspace tools (`fix_tools.py`). `openrca_adapter.py` must enforce strict task-window cutoffs (`[t_start, t_end]`, with pre-window baseline `[t_start - normal_window_s, t_start)` only when `profiles=True` for `metrics`) and never read labels or future samples (`> t_end`).
- `agent/evolution/`: `miner.py`, `proposer.py`, `gate.py` (`DualGateVerifier`), `registry.py` (`SkillRegistry`), and `schemas.py`. Only `dev` / `dev_50` runs may enter mining or proposal generation (`DataLeakageError` enforced); `val` / `val_35` is strictly zero-regression gate-only; `test_250` / `holdout_99` never enters policy selection.
- `eval/`: Benchmark scorers and suite aggregation (`openrca_runner.py`, `grader.py`, `aggregate.py`, `multi_run.py`, `report_suite.py`). Keep frozen JSON canonical digest encodings and legacy aliases (`_VERSION`, `_digest`, `_id`, `_aggregate`) intact.
- `scripts/server/`: Server drivers (`common.py`, `run_openrca_ablation.py`, `gemma_matrix.py`, `run_swebench_eval.py`) supporting both local vLLM loopback ports (`18100..18110`) and explicitly configured OpenAI-compatible external endpoints (`--api-base`).
- `gemma4/`: Declarative Kaggle submission packages (`C0`, `v3`..`v8`) and trajectory analyzer (`gemma4/eval/`). Never embed `{` or `}` inside ADK prompt markdown files.

## 2. Mandatory Invariants & Security Hygiene
1. **Zero Embedded Credentials**: `tests/test_stage5_report_suite.py::test_no_embedded_credentials_across_repository` scans every tracked and untracked source/doc file in the repository. Never place literal credential assignments, bearer strings, or placeholder assignments matching credential regexes anywhere in code, tests, comments, or docs; read authentication values strictly via `os.getenv(...)`.
2. **Determinism & Atomic Checkpoints**: Manifest hashes, split manifests (`seed=20261222` -> `50 / 35 / 250`), and content-addressed `SkillRegistry` snapshots (`v-<sha256>`) must remain deterministic and atomic (`NamedTemporaryFile` + `replace`).
3. **Backward Compatibility with Existing Suite**: Every public function signature, `SimpleNamespace` driver test fixture (always access optional new CLI attributes via `getattr(args, name, default)`), and structured summary key expected by `tests/` must remain backward-compatible.

## 3. Verification Commands
Run the full local test gate using the repository virtual environment:

```bash
.venv/bin/python -m pytest -q tests gemma4/eval
```
