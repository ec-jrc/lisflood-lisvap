# Implementation Plan: Numba Performance Parallelization

## Overview

The design uses Python, so all tasks are in Python. Work proceeds in this order: configuration and benchmark helpers (pure functions), the NumPy backend behind a common interface, the Numba operator helpers and fused kernels, then wiring into `lisvapdynamic.py` and `readmeteo.py`, and finally integration tests and the benchmark. The NumPy backend stays the default and the numerical reference.

Working environment: conda env `lisflood-lisvap` (Python 3.15.2, NumPy 2.5.4, Numba 0.68.1). Property tests use Hypothesis (already pinned in `requirements.txt`). Run tests with `pytest --run`-style single execution, never in watch mode.

## Tasks

- [x] 1. Backend configuration and dependency alignment
  - [x] 1.1 Create the `kernels` package skeleton and `config.py`
    - Create `src/lisvap/kernels/__init__.py` (empty public API placeholder) and `src/lisvap/kernels/config.py`
    - Implement `ACCEPTED_BACKENDS`, `MAX_THREADS`, `ConfigError`, `resolve_backend`, `resolve_threads`, `default_cpu_count` (prefers `os.sched_getaffinity`), `check_numba_compat`
    - Backend resolution: env wins over option, default `numpy`, case-insensitive, error lists `numpy` and `numba`
    - Thread resolution: default `max(1, cpu_count)`, integer 1..1024, error states the range 1 to 1024
    - Store the Numba support table (Python/NumPy ranges) as a constant; read the real ranges from the Numba 0.68.1 release notes and record them
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 7.4_

  - [x] 1.2 Align dependency declarations and document usage
    - Declare Numba `0.68.1` as an optional dependency in `setup.py` (extras), `requirements.txt` and `environment.yml`, all with the same `X.Y.Z`
    - Reconcile the Python/NumPy pins across the three files with the verified environment (Python 3.15.2, NumPy 2.5.4), or document the supported ranges explicitly
    - Update `README.md` with supported Python and NumPy `major.minor` ranges, and the name, accepted values and default of `LISVAP_BACKEND` and `LISVAP_NUM_THREADS`
    - _Requirements: 7.1, 7.2, 7.3_

  - [x] 1.3 Write property test for backend resolution
    - Create `tests/test_kernels_config.py`
    - **Property 6: Backend resolution**
    - **Validates: Requirements 6.1, 6.2, 6.3, 6.4**

  - [x] 1.4 Write property test for thread-count resolution
    - Add to `tests/test_kernels_config.py`
    - **Property 7: Thread-count resolution**
    - **Validates: Requirements 6.5, 6.6**

  - [x] 1.5 Write property test for compatibility fallback
    - Add to `tests/test_kernels_config.py`
    - **Property 8: Compatibility fallback**
    - **Validates: Requirements 7.4**

- [x] 2. Benchmark and profile helpers
  - [x] 2.1 Implement `src/lisvap/utils/perf.py`
    - `phase_timer` (based on `time.perf_counter`), `summarize` (median, min, max, spread, `discard_first`), `speedup`, `target_verdict` (30 percent target), `flag_slow_phases` (limit 0.25), `check_step_gate`, `parse_gate`, `compare_arrays`
    - Keep all functions pure and independent of Singletons
    - _Requirements: 1.1, 2.2, 2.5, 2.6, 4.8, 8.1, 8.5, 8.6_

  - [x] 2.2 Write property test for timing statistics
    - Create `tests/test_perf_utils.py`
    - **Property 9: Timing statistics**
    - **Validates: Requirements 1.1, 2.5**

  - [x] 2.3 Write property test for speed-up and target verdict
    - Add to `tests/test_perf_utils.py`
    - **Property 10: Speed-up and target verdict**
    - **Validates: Requirements 2.2, 2.6**

  - [x] 2.4 Write property test for slow phase flagging
    - Add to `tests/test_perf_utils.py`
    - **Property 11: Slow phase flagging**
    - **Validates: Requirements 8.1**

  - [x] 2.5 Write property test for the step-time gate
    - Add to `tests/test_perf_utils.py`
    - **Property 12: Step-time gate**
    - **Validates: Requirements 8.5**

  - [x] 2.6 Write property test for gate value parsing
    - Add to `tests/test_perf_utils.py`
    - **Property 13: Gate value parsing**
    - **Validates: Requirements 8.6**

  - [x] 2.7 Write property test for mismatch reporting
    - Add to `tests/test_perf_utils.py`
    - **Property 14: Mismatch reporting**
    - **Validates: Requirements 4.8**

- [x] 3. Checkpoint - Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

- [x] 4. Inputs, NumPy backend and backend selector
  - [x] 4.1 Implement `src/lisvap/kernels/inputs.py`
    - Define `KernelFlags`, `StaticInputs` and `StepInputs`, plus builders that run on the main thread only
    - `StaticInputs` holds the mask, Lat, Dem, rounded sin/cos/tan of latitude, Rso altitude factor, Psychro altitude factor, canopy/soil/water factors and albedos, and scalar constants; built once per run
    - Convert all arrays with `np.ascontiguousarray(a, dtype=np.float64)`; masked arrays use NaN fill
    - Read the Mask once through `MaskMapMetadata.instance()` and keep it in `StaticInputs`
    - _Requirements: 4.5, 5.1, 5.2, 8.2, 8.3_

  - [x] 4.2 Implement `src/lisvap/kernels/numpy_backend.py`
    - Move the current Penman-Monteith, Hargreaves, Angot and net radiation expressions from `lisvapdynamic.py` behind `compute_et(static, step) -> (ETRef, ESRef, EWRef)`
    - Keep behaviour identical, including `operators.py` usage
    - _Requirements: 4.1, 4.2, 4.3, 4.6_

  - [x] 4.3 Implement the backend selector in `src/lisvap/kernels/__init__.py`
    - `select_backend` and `compute_et` as in the design; lazy guarded import of `numba_backend` inside `try/except Exception`
    - Thread and backend validation run before the `try` so `ConfigError` stops the run (non-zero exit, message on stderr, before any input is read)
    - Log exactly one warning per fallback (import failure, unsupported versions, failed initialisation); log the thread count once at start-up
    - Check cache directory writability once; on failure log one warning and continue without disk cache
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.6, 6.7, 6.8, 6.10, 7.2, 7.4, 7.5_

  - [x] 4.4 Wire the backend interface into `lisvapdynamic.py` and `readmeteo.py`
    - Call `select_backend` at start-up and `compute_et` per timestep, building `StaticInputs` once and `StepInputs` on the main thread each step
    - When the Numba backend is active, `readmeteo.py` passes raw TAvg, Tdew/RelH/EAct and Wind/WindU/WindV grids and skips its own ESat/EAct/Wind NumPy expressions; the NumPy path keeps current behaviour
    - Call `TimeProfiler.timemeasure` only from the main thread, outside kernel calls; use wall-clock phases for the Profile_Report
    - Write outputs only after the kernel returns
    - _Requirements: 3.4, 5.2, 5.5, 8.2, 8.3_

- [x] 5. Numba backend
  - [x] 5.1 Implement scalar helpers in `src/lisvap/kernels/numba_backend.py`
    - `round16`, `sin_deg`, `cos_deg`, `tan_deg`, `asin_deg`, `acos_deg`, `sqrt_r16`, `cover0` with `@njit(cache=True)`; no fastmath
    - Reproduce `operators.py` semantics: 16-decimal rounding, positive `asin`/`acos` (add 2*pi if negative), NaN outside the domain, `cover` replaces NaN with 0
    - _Requirements: 4.4, 4.5_

  - [x] 5.2 Write property test for operator helper equivalence
    - Create `tests/test_numba_operators.py` (use `pytest.importorskip("numba")`)
    - **Property 2: Operator helper equivalence**
    - **Validates: Requirements 4.4**

  - [x] 5.3 Implement the fused kernels and wrapper in `numba_backend.py`
    - `pm_kernel` and `hargreaves_kernel` with `@njit(parallel=True, cache=True)`, `prange` over rows, scalar locals only, outputs allocated by the Python wrapper with `np.empty`
    - Compute Angot radiation, net absorbed radiation, ESat, EAct (TDew, RelH, EAct, CORDEX), wind from U/V, and all mode branches (GLOFAS, EFAS, CORDEX, `useTAvg`, `abs(bld) > 1`) per cell
    - NaN output where the mask is true; align masked-cell behaviour with the NumPy outcome
    - Day-dependent scalars (`declin`, `solar_constant`) computed once per step on the main thread and passed in
    - Add `configure_threads(n)` using `numba.set_num_threads`, `LisvapKernelError` naming the failing kernel, and the wrapper `compute_et` that catches kernel exceptions and re-raises without touching any Singleton
    - Check the threading layer supports concurrent callers; fall back to `NUMBA_THREADING_LAYER` or a Python-side lock as described in the design
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 4.1, 4.2, 4.3, 4.5, 5.1, 5.3, 5.8, 3.8_

  - [x] 5.4 Write property test for backend equivalence
    - Create `tests/test_numba_equivalence.py`
    - Hypothesis generators: grids of 1..40 rows/columns, random masks, latitude in [-90, 90] including endpoints, boundary values (-1, 0, 1 and `np.nextafter` neighbours), day 1..366, all methods and input modes, float32 inputs; `max_examples >= 100`
    - **Property 1: Backend equivalence**
    - **Validates: Requirements 3.3, 3.4, 3.5, 4.1, 4.2, 4.3, 4.5, 4.9**

  - [x] 5.5 Write property test for thread-count invariance
    - Add to `tests/test_numba_equivalence.py`
    - Compare byte-identical outputs for thread counts 1, 2, 4 and 8
    - **Property 3: Thread-count invariance**
    - **Validates: Requirements 3.6, 4.7, 5.3**

  - [x] 5.6 Write property test for concurrent kernel invocation
    - Create `tests/test_numba_concurrency.py`
    - At least 4 Python threads released by a `threading.Barrier`, 60 s timeout failing with a deadlock message, relative tolerance 1e-12
    - **Property 4: Concurrent kernel invocation matches sequential**
    - **Validates: Requirements 5.7**

- [x] 6. Singleton thread safety
  - [x] 6.1 Write property test for Singleton uniqueness under concurrent construction
    - Create `tests/test_singleton_concurrency.py`
    - Cover every `Singleton_Registry` class; N threads (2 <= N <= 64, at least 8 in the fixed example) released by a barrier; 30 s timeout failing with a deadlock message; distinct arguments yield distinct instances
    - Do not modify the `Singleton` metaclass or its lock
    - **Property 5: Singleton uniqueness under concurrent construction**
    - **Validates: Requirements 5.4, 5.6**

- [x] 7. Checkpoint - Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

- [x] 8. Integration tests and benchmark
  - [x] 8.1 Run the existing suites against both backends
    - Parametrize `tests_efas.py`, `tests_glofas.py`, `tests_cordex.py`, `tests_hargreaves.py`, `tests_relative_humidity.py`, `tests_masked_array_preservation.py` and `tests_masked_array_perf.py` (via a shared fixture or `conftest.py`) over backend `numpy` and `numba`, with no added skips
    - Numba runs skip only when Numba is not installed
    - _Requirements: 4.6_

  - [x] 8.2 Write unit and integration tests for fallback, errors, caching and Singleton usage
    - Fallback: monkeypatch `import numba` to fail, unsupported versions, failing `set_num_threads`; assert exactly one warning and the NumPy backend
    - Invalid backend or thread value: non-zero exit, stderr message, before input is read
    - Kernel error path: injected exception names the kernel, no output file created, Singleton state unchanged
    - Singleton usage: patch `Singleton.__call__`/`instance` to raise during the kernel; spy on `MaskMapMetadata.instance` calls per step (0 inside `scalar`) and on the static-input builder (called once over several steps); assert `TimeProfiler.timemeasure` runs on the main thread only
    - Cache: run a subprocess twice and check no recompilation; run with an unwritable `NUMBA_CACHE_DIR` and check one warning and equal output
    - Allocation: `tracemalloc` peak is about three output grids
    - Dependency smoke test: the same Numba `X.Y.Z` in `setup.py`, `requirements.txt` and `environment.yml`; README lists versions and variables
    - _Requirements: 3.1, 3.2, 3.8, 5.1, 5.5, 5.8, 6.4, 6.6, 6.7, 6.9, 6.10, 7.1, 7.2, 7.3, 7.4, 7.5, 8.2, 8.3_

  - [x] 8.3 Update the benchmark `tests/test_perf_timestep.py`
    - Skip unless `LISVAP_PERF == "1"` and create nothing when skipped
    - Create a `tempfile.TemporaryDirectory` outside `tests/data`, redirect outputs there, remove it in a `finally`; report a failure with path and OS error if it cannot be created; hash `tests/data/output` before and after
    - Run the NumPy backend and Numba with threads 1, 2, 4 and 8; at least 1 warm-up step per Numba configuration, compile time reported separately, at least 5 repeats (10 steps for the Baseline, first discarded)
    - Report median, min, max, kernel ms, wall ms, speed-up, versions, thread count and core count; write the Profile_Report with read, compute and write phases, hotspots above 5 percent and the 30 percent verdict
    - Mark failed configurations with the cause, continue the rest, and fail at the end; honour `LISVAP_PERF_MAX_STEP_SECONDS` through `parse_gate` and `check_step_gate` before any step runs
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 3.7, 8.1, 8.4, 8.5, 8.6, 9.1, 9.2, 9.3, 9.4, 9.5, 9.6_

- [x] 9. Final checkpoint - Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Properties 1 to 4 need Numba and skip when it is missing; all other properties run without Numba
- Hardware-dependent targets (5x kernel, 3x step, 2.5 s at 8 threads) are reported by the benchmark and gated only when `LISVAP_PERF_MAX_STEP_SECONDS` is set
- Env var names `LISVAP_BACKEND` and `LISVAP_NUM_THREADS` are proposals from the design and are confirmed in the README (task 1.2)

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "2.1"] },
    { "id": 1, "tasks": ["1.3", "2.2", "4.1", "5.1", "6.1"] },
    { "id": 2, "tasks": ["1.4", "2.3", "4.2", "5.2", "5.3"] },
    { "id": 3, "tasks": ["1.5", "2.4", "4.3", "5.4"] },
    { "id": 4, "tasks": ["2.5", "4.4", "5.5", "5.6"] },
    { "id": 5, "tasks": ["2.6", "8.1", "8.2"] },
    { "id": 6, "tasks": ["2.7", "8.3"] }
  ]
}
```
