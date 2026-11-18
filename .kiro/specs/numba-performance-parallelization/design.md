# Design Document

## Overview

This design reduces the per-timestep cost of LISVAP (about 7.5 s on `efas_1arcmin`) by replacing the chain of full-grid NumPy expressions in `lisvapdynamic.py` with a fused, per-cell Numba kernel that runs in parallel over grid rows. The existing NumPy implementation stays in place as the default backend and as the numerical reference.

Key decisions:

1. **Two interchangeable backends behind one function.** `compute_et(inputs) -> (ETRef, ESRef, EWRef)` is implemented by a NumPy backend (the current code, moved behind this interface) and a Numba backend. A small selector picks one at start-up.
2. **Kernel is pure.** The Numba kernel receives only float64 arrays and scalars. All Singleton access (`LisSettings`, `MaskMapMetadata`, `TimeProfiler`) happens on the main thread before the kernel is called. This keeps the `Singleton` metaclass lock semantics untouched and makes the kernel trivially thread-safe.
3. **Per-cell fusion.** Each cell is computed independently (no reductions, no cross-cell reads), so there are no full-grid temporaries, results are independent of thread count, and each output cell is written by exactly one thread.
4. **Operators re-implemented, not imported.** The PCRaster-compatible semantics of `operators.py` (16-decimal rounding, positive `asin`/`acos`, NaN outside the domain, `cover`) are re-implemented as small `@njit` scalar helpers and checked against `operators.py` by property tests.
5. **Numba is available, NumPy is the fallback.** Numba 0.68.1 is installed in the conda env `lisflood-lisvap` and pinned in `requirements.txt`. Verified env: Python 3.15.2, NumPy 2.5.4, Numba 0.68.1 (imports successfully). Numba stays an optional dependency: if it is missing, incompatible or fails to initialise, LISVAP logs one warning and runs the NumPy backend.

### Research findings that shape the design

- **Environment mismatch to resolve.** `requirements.txt` still pins `numpy==1.24.4` while the verified env uses NumPy 2.5.4, and `environment.yml` pins Python 3.8. The Numba pin (`0.68.1`) was added to `requirements.txt` only. The design assumes the working env (Python 3.15.2, NumPy 2.5.4). Before release, the three dependency files must be aligned on one Python/NumPy/Numba set. The supported Python and NumPy ranges for Numba 0.68.1 must be read from its release notes and recorded in the README and in the compatibility table in code (Requirement 7.3, 7.4). I did not verify those ranges here.
- **`TimeProfiler` uses `time.process_time()`.** This is CPU time summed over all threads, so it over-reports once the kernel runs on several threads. The benchmark and Profile_Report must use `time.perf_counter()` for wall-clock phases. `TimeProfiler` is left unchanged and is only called from the main thread.
- **`scalar()` is on the hot path** and calls `MaskMapMetadata.instance()` on every use, taking the metaclass lock. In the Numba backend the mask is passed in, so this call count inside the step is zero.
- **Static grids.** `Lat`, `Dem`, `FactorCanopy/Soil/Water`, albedos, `PD`, `StefBolt`, `AvSolarConst`, `Press0` do not change between steps. Terms derived only from them (`sin(Lat)`, `cos(Lat)`, `tan(Lat)` after 16-decimal rounding, `Rso` altitude factor, the `Psychro` altitude factor) can be computed once per run.
- **Rounding.** `np.round(x, 16)` on float64 multiplies by 1e16, rounds half to even, and divides. The kernel helper uses the same sequence (`np.rint(x * 1e16) / 1e16`) so values match.
- **No fast-math.** `fastmath` stays off so NaN handling, rounding and evaluation order stay close to NumPy, and results are bitwise stable across thread counts.

## Architecture

```mermaid
flowchart TD
    A[LisvapModelDyn.dynamic] --> B[Main thread: read meteo via readnetcdf]
    B --> C[StepInputs builder<br/>reads Singletons once, normalises to float64]
    C --> D{Backend selector}
    D -- numpy --> E[NumPy backend<br/>existing expressions + operators.py]
    D -- numba --> F[Numba backend<br/>prange over rows]
    F --> G[per-cell @njit helpers<br/>round16, asin, acos, sqrt, cover]
    E --> H[ETRef, ESRef, EWRef]
    F --> H
    H --> I[Output writers - main thread]
    J[Backend config<br/>env var / settings] --> D
    K[Numba import guard<br/>version check, cache dir check] --> D
```

Execution of one timestep with the Numba backend:

```mermaid
sequenceDiagram
    participant M as Main thread
    participant S as Singletons
    participant K as Numba kernel (N threads)
    M->>S: read settings, mask (once)
    M->>M: build StepInputs (float64 arrays, scalars)
    M->>K: compute_pm(inputs) / compute_hargreaves(inputs)
    par rows split by prange
        K->>K: cells of rows r0..r1
    and
        K->>K: cells of rows r2..r3
    end
    K-->>M: ETRef, ESRef, EWRef (or exception)
    M->>M: tp.timemeasure, write outputs
```

### Module layout

| Path | Purpose |
|---|---|
| `src/lisvap/kernels/__init__.py` | Public API: `select_backend()`, `compute_et()` |
| `src/lisvap/kernels/config.py` | Resolve backend and thread count from env/settings; validation; compatibility check |
| `src/lisvap/kernels/inputs.py` | `StepInputs` and `StaticInputs` builders (main thread only) |
| `src/lisvap/kernels/numpy_backend.py` | Current computation moved behind the same interface |
| `src/lisvap/kernels/numba_backend.py` | `@njit(parallel=True, cache=True)` kernels and scalar helpers; import guarded |
| `src/lisvap/utils/perf.py` | Wall-clock phase timer, statistics, speed-up and gate helpers (pure functions) |
| `tests/test_perf_timestep.py` | Benchmark updated for temp output dir, backends, thread sweep |

`numba_backend.py` is imported lazily inside a `try/except Exception` so a missing or broken Numba never breaks `import lisvap`.

## Components and Interfaces

### Backend and thread configuration (`config.py`)

```python
ACCEPTED_BACKENDS = ("numpy", "numba")
MAX_THREADS = 1024

def resolve_backend(env_value: str | None, option_value: str | None) -> str:
    """env wins over option; default 'numpy'; case-insensitive; raises ConfigError listing accepted values."""

def resolve_threads(env_value: str | None, option_value: str | None, cpu_count: int) -> int:
    """default max(1, cpu_count); raises ConfigError unless integer in 1..1024."""

def default_cpu_count() -> int:
    """len(os.sched_getaffinity(0)) when available, else os.cpu_count(); respects container affinity."""

def check_numba_compat(py: tuple, numpy: tuple, numba: tuple) -> list[str]:
    """Returns the unsupported components as 'name version' strings (empty when supported)."""
```

Environment variables (names are proposals, to be confirmed in the README):

- `LISVAP_BACKEND`: `numpy` (default) or `numba`.
- `LISVAP_NUM_THREADS`: integer 1..1024, default is available cores.

Validation runs before any input is read. Errors are printed to stderr and the process exits non-zero. When Numba is selected, the thread count is applied with `numba.set_num_threads(n)` (capped to the launched pool size, which is set via `NUMBA_NUM_THREADS` before import if `n` exceeds the default pool) and logged once at start-up.

### Backend selector (`__init__.py`)

```python
def select_backend(env, settings_option, logger) -> Backend:
    name = resolve_backend(...)
    if name == "numba":
        try:
            from . import numba_backend           # may raise ImportError or other Exception
            problems = check_numba_compat(...)
            if problems: raise RuntimeError(...)
            numba_backend.configure_threads(resolve_threads(...))
            logger.info("Numba backend, %d threads", n)
            return numba_backend
        except Exception as exc:
            logger.warning("Numba backend unavailable (%s); using NumPy backend", reason)
    return numpy_backend
```

Exactly one warning is logged per fallback. Thread-count validation errors are not swallowed: they stop the run (Requirement 6.6) and are raised before this `try`.

### Inputs (`inputs.py`)

Built on the main thread from `LisvapModelDyn` attributes and Singletons.

```python
@dataclass(frozen=True)
class StaticInputs:          # built once per run
    mask: np.ndarray         # bool, True = outside domain (from MaskMapMetadata)
    lat, dem: np.ndarray     # float64, C-contiguous
    sin_lat, cos_lat, tan_lat: np.ndarray   # after 16-decimal rounding
    rso_factor: np.ndarray   # 0.75 + 2e-5 * dem
    psychro_alt: np.ndarray  # ((293 - 0.0065*dem)/293) ** 5.26
    factor_canopy, factor_soil, factor_water: np.ndarray | float
    albedo_canopy, albedo_soil, albedo_water: float
    pd_, av_solar_const, stef_bolt, press0, mj_to_j: float

@dataclass(frozen=True)
class StepInputs:            # built every step
    calendar_day: int
    tavg, tmin, tmax: np.ndarray | None
    wind: np.ndarray | None                 # already 2 m or raw, see wind_mode
    wind_u, wind_v: np.ndarray | None
    tdew, relh, eact: np.ndarray | None
    rg: np.ndarray | None                   # Rgd or Rds
    rn_given: np.ndarray | None             # GLOFAS Rnl
    flags: KernelFlags                      # use_tavg, glofas, wind_uv, humidity_mode, ...
```

All arrays are converted to C-contiguous float64 with `np.ascontiguousarray(a, dtype=np.float64)`; masked arrays are converted with NaN fill. The kernel never sees Python objects.

To satisfy Requirement 3.4 (ESat, EAct and wind inside the kernel), `readmeteo.py` keeps reading raw grids (`TAvg`, `Tdew` or `RelH` or `EAct`, `WindU/WindV` or `Wind`) and skips its own ESat/EAct/Wind NumPy expressions when the Numba backend is active. The NumPy backend keeps the current behaviour.

### Numba kernels (`numba_backend.py`)

```python
@njit(cache=True, inline="always")
def round16(x): return np.rint(x * 1e16) / 1e16

@njit(cache=True)
def sin_deg(a):  return np.sin(np.deg2rad(round16(a)))   # likewise cos_deg, tan_deg

@njit(cache=True)
def asin_deg(x):   # NaN if x<-1 or x>1; +2*pi if rad<0; round16(rad2deg)
@njit(cache=True)
def acos_deg(x):   # same rules
@njit(cache=True)
def sqrt_r16(x):   # NaN if x<0; round16(sqrt)
@njit(cache=True)
def cover0(x):     # 0.0 if NaN

@njit(parallel=True, cache=True)
def pm_kernel(mask, tavg, tmin, tmax, wind, ..., out_et, out_es, out_ew):
    ny, nx = mask.shape
    for i in prange(ny):
        for j in range(nx):
            if mask[i, j]:
                out_et[i, j] = np.nan; ...; continue
            ...   # per-cell Penman-Monteith with scalar locals only

@njit(parallel=True, cache=True)
def hargreaves_kernel(...): ...
```

Design rules for the kernels:

- Only scalar locals inside the loop. The only arrays allocated are the three outputs, allocated by the Python wrapper with `np.empty` and filled by the kernel.
- Rows are the parallel axis. Each `(i, j)` is written by the thread that owns row `i` only. No shared scalar is mutated.
- Day-dependent scalars (`declin`, `solar_constant`) are computed once per step on the main thread with the same helpers as the NumPy path and passed in as scalars. Latitude-dependent terms come from `StaticInputs`.
- Per-cell Angot radiation, `day_length`, integral of solar height, `TransAtm_Allen`, `AdjCC`, `RN`, `ESat`, `EAct`, `Wind`, `BU`, `VapPressDef`, `Delta`, `Psychro`, `RNA*`, `EA*` and the three outputs follow the formulas in `lisvapdynamic.py` and `readmeteo.py` exactly, including `cover` semantics and the `abs(bld) > 1` branch.
- Branches such as GLOFAS (use given `Rnl`), EFAS (`Rgd`), CORDEX (`Rds`), `useTAvg`, humidity mode and wind mode are passed as integer/boolean scalars and checked per cell; they are loop-invariant so the compiler can hoist them.
- Hargreaves reuses the Angot helper and writes `ETRef` into all three outputs.
- Masked-cell handling: output is NaN where `mask` is true. Non-masked cells that yield NaN follow the same NaN rules as the NumPy path. Whether the NumPy path yields NaN for every masked cell (because `scalar()` re-applies NaN and `cover` could turn some masked intermediates into 0) is checked by the equivalence property; the kernel is aligned to the NumPy outcome, not to the intent.

### Error handling around the kernel

The wrapper calls the kernel in `try/except Exception`. On failure it raises `LisvapKernelError("<kernel name> failed: <cause>")`, which stops the run. Outputs are written only after the kernel returns, so previously written files are unchanged. Exceptions raised in parallel regions are propagated by Numba to the caller. No Singleton is touched in the failure path.

### Cache behaviour

`cache=True` writes compiled code to `__pycache__` next to the module. If that directory is not writable, Numba falls back to a user-wide cache directory, or raises at decoration time when none is usable. The guard checks `NUMBA_CACHE_DIR` (or the default) for write access once at start-up. If not writable, it logs one warning and sets a temporary cache directory, or disables caching, and continues. Values are identical with or without cache.

### Benchmark and profile helpers (`utils/perf.py`)

Pure functions so they can be tested without running the model:

```python
def phase_timer() -> contextmanager        # perf_counter based
def summarize(durations: list[float], discard_first: bool) -> Stats   # median, min, max, spread
def speedup(baseline_s: float, config_s: float) -> float             # round(b / c, 2)
def target_verdict(baseline_s: float, best_s: float, target=0.30) -> Verdict  # met flag, reduction %
def flag_slow_phases(phase_seconds: dict, limit=0.25) -> list[str]
def check_step_gate(measured_s: float, limit_s: float) -> None       # raises AssertionError with both values
def parse_gate(value: str | None) -> float | None                    # None when unset, raises on invalid
def compare_arrays(name, ref, test, rtol=1e-9, floor=1e-12) -> Mismatch | None
```

The benchmark test:

- Skips unless `LISVAP_PERF == "1"` (exact string) and creates nothing in that case.
- Creates a `tempfile.TemporaryDirectory` outside `tests/data`, redirects model outputs there, and removes it in a `finally`.
- Runs: NumPy backend, Numba with threads 1, 2, 4 and 8. Each Numba configuration does at least one warm-up step and reports compile time separately. At least 5 repeats per configuration (at least 10 steps for the Baseline, first discarded). Reports median, min, max, kernel ms, wall ms, speed-up.
- A failed configuration is recorded with its cause, remaining configurations run, and the test fails at the end.
- Records Python, NumPy, Numba versions, thread count and core count.

## Data Models

- **Grid**: 2D `float64`, C-contiguous, shape `(ny, nx)`. Masked cells are NaN. Input float32 grids from NetCDF are converted to float64 before the kernel (Requirement 4.5).
- **Mask**: 2D `bool`, shape `(ny, nx)`, True outside the model domain.
- **KernelFlags**: small integer codes: `method` (PM / Hargreaves), `radiation_mode` (GLOFAS given Rnl / EFAS Rgd / CORDEX Rds), `use_tavg`, `humidity_mode` (TDew / RelH / EAct / CORDEX Psurf+Qair), `wind_mode` (direct / UV).
- **Stats**: `median`, `min`, `max`, `spread = (max - min) / median`, rounded to 0.001 s for reporting.
- **ProfileReport**: dict with `versions` (python, numpy, numba), `threads`, `cpu_count`, `phases` (read, compute, write in seconds), `hotspots` (file, line, percent), `compile_seconds` per configuration, `configs` (kind, threads, kernel_ms, wall_ms, speedup, median/min/max, status/cause), `verdict`.

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system-essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Backend equivalence

*For any* generated grid (with masked cells, latitudes from -90 to 90 inclusive, and values at and adjacent to the `asin`, `acos` and `sqrt` domain boundaries), any calendar day, any method (Penman-Monteith or Hargreaves) and any input mode (EFAS, GLOFAS, CORDEX; TDew, RelH or EAct; direct or U/V wind), the Numba backend and the NumPy backend produce ETRef, ESRef and EWRef with NaN in exactly the same cells, the same mask, unmodified masked cells, and `|Numba - NumPy| <= 1e-9 * max(|NumPy|, 1e-12)` in every cell where both are finite. Inputs given as float32 are processed in float64.

**Validates: Requirements 3.3, 3.4, 3.5, 4.1, 4.2, 4.3, 4.5**

### Property 2: Operator helper equivalence

*For any* float64 scalar, including NaN, -1, 1, 0 and their adjacent representable values, the kernel helpers `round16`, `sin_deg`, `cos_deg`, `tan_deg`, `asin_deg`, `acos_deg`, `sqrt_r16` and `cover0` return the same value (NaN in the same place) as the corresponding functions in `operators.py`.

**Validates: Requirements 4.4**

### Property 3: Thread-count invariance

*For any* generated grid and input mode, running the Numba backend with thread counts 1, 2, 4 and 8 produces byte-identical ETRef, ESRef and EWRef arrays, with NaN at identical positions.

**Validates: Requirements 3.6, 4.7, 5.3**

### Property 4: Concurrent kernel invocation matches sequential

*For any* generated grid, running the Numba backend from at least 4 Python threads at the same time on identical inputs gives, in every thread, outputs equal to a sequential run within relative tolerance 1e-12 with NaN positions identical.

**Validates: Requirements 5.7**

### Property 5: Singleton uniqueness under concurrent construction

*For any* Singleton_Registry class, any thread count N with 2 <= N <= 64, and any set of constructor arguments, when N threads released by a barrier construct the class with identical arguments, all N calls return the same instance and the constructor body runs exactly once. Distinct argument sets yield distinct instances.

**Validates: Requirements 5.4, 5.6**

### Property 6: Backend resolution

*For any* pair (environment value, option value) where each is unset or a string, and *for any* case variation of the accepted values: if the environment value is set and valid, it is used; otherwise if the option is set and valid, it is used; if neither is set, `numpy` is used; if the effective value is not `numpy` or `numba` (case-insensitive), resolution fails with an error message that lists `numpy` and `numba`.

**Validates: Requirements 6.1, 6.2, 6.3, 6.4**

### Property 7: Thread-count resolution

*For any* core count `n >= 0` and any candidate thread value (integer, non-integer string, out-of-range integer), an unset value resolves to `max(1, n)`, a value that is an integer in 1..1024 resolves to itself, and any other value fails with an error that states the accepted range 1 to 1024.

**Validates: Requirements 6.5, 6.6**

### Property 8: Compatibility fallback

*For any* tuple of (Python version, NumPy version, Numba version) and support table, `check_numba_compat` returns an empty list exactly when all three are supported, and otherwise returns one entry for each unsupported component containing its name and installed version.

**Validates: Requirements 7.4**

### Property 9: Timing statistics

*For any* list of at least 5 positive durations, `summarize` returns `min <= median <= max`, values that match the list, and when `discard_first` is set the first element does not influence the result.

**Validates: Requirements 1.1, 2.5**

### Property 10: Speed-up and target verdict

*For any* positive baseline time and positive configuration time, `speedup` equals `round(baseline / configuration, 2)`, and `target_verdict` reports the 30 percent target as met if and only if the best time is at least 30 percent lower than the baseline, with the reported reduction equal to `(baseline - best) / baseline * 100`.

**Validates: Requirements 2.2, 2.6**

### Property 11: Slow phase flagging

*For any* mapping of phase durations with a positive total, `flag_slow_phases` returns exactly the phases whose share of the total exceeds 25 percent.

**Validates: Requirements 8.1**

### Property 12: Step-time gate

*For any* positive measured time and positive limit, `check_step_gate` raises if and only if the measured time exceeds the limit, and the message contains both the measured and the configured values.

**Validates: Requirements 8.5**

### Property 13: Gate value parsing

*For any* string, `parse_gate` returns a positive finite float if the string is a positive finite number, and otherwise raises an error that states the value is invalid. An unset value returns None.

**Validates: Requirements 8.6**

### Property 14: Mismatch reporting

*For any* reference array and any test array that differs from it in exactly k cells beyond tolerance or NaN status, `compare_arrays` returns a mismatch containing the variable name and the count k; when no cell differs it returns no mismatch.

**Validates: Requirements 4.8**

## Error Handling

| Situation | Behaviour | Requirement |
|---|---|---|
| Backend value not `numpy`/`numba` | Exit non-zero before reading input; stderr lists accepted values | 6.4 |
| Thread count not integer 1..1024 | Exit non-zero before reading input; stderr states accepted range | 6.6 |
| Numba import fails or initialises badly | One warning with the reason; NumPy backend; run continues | 6.7, 7.5 |
| Python/NumPy unsupported by installed Numba | One warning naming each component and version; NumPy backend | 7.4 |
| Numba not installed | NumPy backend, no import error | 7.2 |
| Kernel compile/run failure | `LisvapKernelError` naming the kernel; run stops; earlier outputs untouched; no Singleton modified | 3.8, 5.8 |
| Cache dir not writable | One warning; continue without disk cache; same values | 6.10 |
| Benchmark: missing input, version unknown, fewer than 11 steps | Non-zero exit with cause; stored Baseline unchanged | 1.5 |
| Benchmark: backend configuration fails | Marked failed with cause; others continue; non-zero exit at end | 2.7 |
| `LISVAP_PERF_MAX_STEP_SECONDS` invalid | Fail before any step | 8.6 |
| Benchmark temp dir not creatable | Stop before the model; message has path and OS error; `tests/data/output` unchanged | 9.4 |

Thread-safety rules enforced by design:

- The kernel signature carries only arrays and scalars, so no Singleton can be reached from a Numba thread.
- Singletons are read on the main thread at step start (`StepInputs` builder). `TimeProfiler.timemeasure` is called only from the main thread, outside parallel regions.
- The `Singleton` metaclass and its class-level `threading.Lock` are not modified.
- Concurrent callers of the Numba backend from several Python threads are safe because each call allocates its own outputs and the kernels hold no global mutable state. Numba's threading layer must be one that supports concurrent callers (`workqueue` does not); the concurrency test (Property 4) detects this. If it fails, set `NUMBA_THREADING_LAYER` to `omp` or `tbb` where available, or serialise calls with a module-level lock held on the Python side (never inside the kernel).

## Testing Strategy

Property-based testing applies to this feature: the compute kernel, operator helpers, config resolution and the benchmark statistics are pure functions with large input spaces.

**Library:** Hypothesis (already pinned in `requirements.txt` as `hypothesis==6.170.15`). No custom property-testing framework.

**Property tests**

- One Hypothesis test per property above, each with `@settings(max_examples=100)` or more.
- Each test carries a tag comment, for example `# Feature: numba-performance-parallelization, Property 1: Backend equivalence`.
- Grid generators draw small shapes (for example 1..40 rows and columns), random masks, latitude in [-90, 90] including the endpoints, and inject boundary values (-1, 1, 0 and `np.nextafter` neighbours) into the arguments of `asin`, `acos` and `sqrt` by choosing inputs that produce them (for example `bld` close to +/-1 via latitude and day). Calendar day is drawn from 1..366.
- Property 4 and Property 5 use `threading.Barrier` and a 60 s and 30 s timeout respectively, failing with a deadlock message when exceeded.
- Properties 1 to 4 require Numba and are skipped with `pytest.importorskip("numba")` when it is not installed. All other properties run without Numba.

**Unit and integration tests (example-based)**

- Existing suites `tests_efas.py`, `tests_glofas.py`, `tests_cordex.py`, `tests_hargreaves.py`, `tests_relative_humidity.py`, `tests_masked_array_preservation.py`, `tests_masked_array_perf.py` run twice (backend `numpy` and `numba`) against the Reference_Outputs, with no extra skips.
- Fallback tests: monkeypatch `import numba` to fail, check one warning and NumPy backend; same for unsupported versions and a failing `set_num_threads`.
- Singleton usage tests: patch `Singleton.__call__`/`instance` to raise while the kernel runs (Requirement 5.1); spy on `MaskMapMetadata.instance` calls per step (Requirement 8.2); spy on static-input builder call count over several steps (Requirement 8.3); check `TimeProfiler.timemeasure` is called on the main thread only (Requirement 5.5).
- Error path: inject an exception into the kernel, check the error names the kernel and that no output file is created and Singleton state is unchanged (Requirements 3.8, 5.8).
- Cache tests: run a subprocess twice and check no recompilation on the second run; run with an unwritable `NUMBA_CACHE_DIR` and check one warning and equal output (Requirements 6.9, 6.10).
- Allocation check for Requirements 3.1 and 3.2: run the wrapper under `tracemalloc` and check that the peak is about three output grids (a structural example test, not a property).
- Dependency smoke test: parse `setup.py`, `requirements.txt`, `environment.yml` and check the same `X.Y.Z` Numba version is declared; check README lists supported versions and variables (Requirements 7.1, 7.3).

**Opt-in performance tests (`LISVAP_PERF=1`)**

- Baseline over at least 10 steps after discarding the first; spread across 5 runs at most 10 percent (Requirements 1.1, 1.6).
- Thread sweep 1, 2, 4, 8; compute speed-up of at least 5 times at 8 threads on the 8-core reference machine; median step time at most 2.5 s at 8 threads (Requirements 3.7, 8.4). These depend on hardware and are reported, not gated, unless `LISVAP_PERF_MAX_STEP_SECONDS` is set.
- Temporary output directory is created outside `tests/data`, removed afterwards, and `tests/data/output` is hashed before and after (Requirements 9.1 to 9.3). With `LISVAP_PERF` not equal to `1` the test is skipped without creating anything (Requirement 9.5).

**What I could not verify while writing this design:** the supported Python and NumPy ranges of Numba 0.68.1, whether the NumPy path yields NaN for every masked cell in every mode (Property 1 will settle this), and the achievable 5x kernel and 3x step speed-ups. The step target also depends on how much of the 7.5 s is NetCDF read/write, which Requirement 1.2 measures first.
