# Requirements Document

## Introduction

LISVAP computes daily potential evapotranspiration (ETRef, ESRef, EWRef) per timestep over a full grid. The baseline performance measured with `tests/test_perf_timestep.py` (domain `efas_1arcmin`, run with `LISVAP_PERF=1`) is approximately 7.5 seconds of wall-clock time per timestep. The goal of this feature is to reduce that time by compiling and parallelizing the per-cell numerical kernels, evaluating Numba as the primary candidate, while keeping every output numerically equivalent to the current output.

Findings from the codebase investigation that ground these requirements:

- The per-timestep computation in `src/lisvap/lisvapdynamic.py` (Penman-Monteith, Hargreaves, Angot radiation, net absorbed radiation) is built from NumPy expression chains over full 2D float64 grids that use NaN for masked cells. Each sub-expression allocates a temporary grid.
- Operators in `src/lisvap/utils/operators.py` (`sin`, `cos`, `tan`, `asin`, `acos`, `sqrt`, `scalar`, `cover`, `defined`) each copy the input, round to 16 decimals through `np.round`, and apply boolean masks, adding further full-grid passes. These operators exist to reproduce PCRaster behaviour (positive angles, NaN for out-of-domain arguments, 16-decimal rounding).
- Singleton classes in `src/lisvap/utils/__init__.py` (`LisSettings`, `NetcdfMetadata`, `MaskMapMetadata`, `CutMap`, `TimeProfiler`, `FileNamesManager`) use the `Singleton` metaclass with a class-level `threading.Lock`. `MaskMapMetadata.instance().get_maskmap()` is called from `scalar()`, which is on the hot path. These objects hold Python state and cannot be accessed from Numba `nopython` code.
- The environment `lisflood-lisvap` currently has Python 3.15, NumPy 2.5.4 and netCDF4 1.7.5.1, and does not have Numba installed. `environment.yml` and `requirements.txt` pin Python 3.8 and NumPy 1.24.4. The machine has 8 CPU cores. Installing packages through pip from this host failed with an HTTP 407 proxy error.
- The meteorological input is read per timestep through `readnetcdf` and the outputs are written through `writenet`. The time spent in NetCDF input and output has not yet been separated from the time spent in the computation.

## Glossary

- **LISVAP**: The Python application in `src/lisvap` that computes potential evapotranspiration from meteorological inputs.
- **Timestep**: One model step that reads meteorological grids, computes ETRef, ESRef and EWRef, and writes the results.
- **Benchmark**: The opt-in test `tests/test_perf_timestep.py`, enabled with `LISVAP_PERF=1`, which reports wall-clock seconds per Timestep.
- **Baseline**: The per-Timestep wall-clock time of the current code, measured by the Benchmark on the same machine and domain before any change.
- **Reference_Outputs**: The NetCDF files in `tests/data/reference` and the outputs produced by the current implementation for each test domain.
- **Compute_Kernel**: A function that performs the per-cell numerical calculation of a Timestep (radiation, vapour pressure, Penman-Monteith, Hargreaves) on NumPy arrays.
- **Numba_Backend**: The implementation of the Compute_Kernel compiled with Numba, optionally with multi-threaded parallel loops.
- **NumPy_Backend**: The existing pure NumPy implementation of the Compute_Kernel.
- **Singleton_Registry**: The set of classes using the `Singleton` metaclass in `src/lisvap/utils/__init__.py`.
- **Mask**: The boolean array from `MaskMapMetadata` marking cells outside the model domain, represented as NaN in float64 grids.
- **Thread_Count**: The number of threads used by the Numba_Backend parallel loops.
- **Profile_Report**: A document listing the share of Timestep time spent in input reading, the Compute_Kernel and output writing.

## Requirements

### Requirement 1: Profile the Timestep
**User Story:** As a maintainer, I want a reproducible profile of where a Timestep spends its time, so that optimization effort targets the real bottlenecks.

#### Acceptance Criteria

1. WHEN the Benchmark is run for the `efas_1arcmin` domain, THE Benchmark SHALL report the Baseline as the median wall-clock time in seconds per Timestep, with a resolution of 0.001 seconds, computed over at least 10 consecutive Timesteps after discarding the first Timestep as warm-up.
2. WHEN the Profile_Report is produced for one Timestep, THE LISVAP SHALL report separate wall-clock durations in seconds for input reading, the Compute_Kernel and output writing, and the three durations SHALL sum to at least 95 percent of the total Timestep wall-clock time.
3. WHEN the Profile_Report is produced, THE Profile_Report SHALL record the Python version, NumPy version, Numba version, Thread_Count and CPU core count used for the measurement.
4. WHEN the Profile_Report is produced, THE Profile_Report SHALL list each NumPy expression or operator in `operators.py` and `lisvapdynamic.py` that contributes more than 5 percent of the Compute_Kernel time, giving for each its source file, line number and percentage of Compute_Kernel time.
5. IF the Benchmark or the Profile_Report cannot be produced because an input file is missing, a version cannot be determined or fewer than 11 Timesteps are available, THEN THE LISVAP SHALL terminate with a non-zero exit status, report an error identifying the cause, and leave any previously stored Baseline unchanged.
6. WHEN the Benchmark is run 5 times on the same machine with the same configuration, THE Benchmark SHALL produce Baseline values whose spread (maximum minus minimum, divided by the median) does not exceed 10 percent.

### Requirement 2: Evaluate Numba with Measurements
**User Story:** As a maintainer, I want the investigation of Numba to produce a measured decision, so that adopting it is justified by data.

#### Acceptance Criteria

1. WHEN the benchmark is executed, THE LISVAP SHALL run the NumPy_Backend, a single-threaded Numba_Backend (Thread_Count of 1) and a multi-threaded Numba_Backend on the `efas_1arcmin` domain using the same input data for every backend.
2. WHEN the comparison runs, THE benchmark SHALL report, for each backend and Thread_Count configuration, the per-Timestep Compute_Kernel time in milliseconds, the per-Timestep wall-clock time in milliseconds and the speed-up factor relative to the Baseline, expressed as Baseline wall-clock time divided by the configuration wall-clock time, rounded to 2 decimal places.
3. WHEN the comparison runs, THE benchmark SHALL exclude Numba compilation time from the steady-state timings by running at least 1 warm-up Timestep per Numba_Backend configuration before measurement, and SHALL report the compilation time in seconds separately for each Numba_Backend configuration.
4. WHEN the comparison runs, THE benchmark SHALL report timings for each of the Thread_Count values 1, 2, 4 and 8 for the Numba_Backend.
5. WHEN the comparison runs, THE benchmark SHALL report, for each configuration, the median of the timings of at least 5 repeated Timesteps, and SHALL also report the minimum and maximum of those timings.
6. IF the median per-Timestep wall-clock time of the best-performing Numba_Backend configuration is not at least 30 percent lower than the Baseline median per-Timestep wall-clock time, THEN THE Profile_Report SHALL state that the 30 percent target was not met, report the measured reduction as a percentage, and list the remaining bottlenecks ranked by their share of per-Timestep wall-clock time.
7. IF a backend configuration fails to run or produces an error during the comparison, THEN THE benchmark SHALL mark that configuration as failed in the report with an indication of the failure cause, continue running the remaining configurations, and terminate with a non-zero exit status.

### Requirement 3: Compiled and Parallel Compute Kernel
**User Story:** As a user, I want a faster Compute_Kernel, so that long simulations finish sooner.

#### Acceptance Criteria

1. WHERE the Numba_Backend is enabled, THE LISVAP SHALL compute ETRef, ESRef and EWRef for the Penman-Monteith method using a fused per-cell compiled kernel that allocates no full-grid temporary arrays inside the Compute_Kernel, other than the three output arrays ETRef, ESRef and EWRef.
2. WHERE the Numba_Backend is enabled, THE LISVAP SHALL compute ETRef, ESRef and EWRef for the Hargreaves method using a compiled per-cell kernel that allocates no full-grid temporary arrays inside the Compute_Kernel, other than the three output arrays.
3. WHERE the Numba_Backend is enabled, THE LISVAP SHALL compute the Angot radiation and the net absorbed radiation inside the compiled kernel.
4. WHERE the Numba_Backend is enabled, THE LISVAP SHALL compute the saturated vapour pressure, the actual vapour pressure from dew point or relative humidity, and the wind speed from U and V components inside the compiled kernel.
5. WHERE the Numba_Backend is enabled, THE LISVAP SHALL produce ETRef, ESRef and EWRef values for each valid cell that satisfy the numerical equivalence tolerance defined in Requirement 4 for the same inputs.
6. WHERE the Numba_Backend is enabled, WHILE the Thread_Count is greater than 1, THE LISVAP SHALL distribute grid rows across the configured number of threads using parallel loops.
7. WHERE the Numba_Backend is enabled, WHILE the Thread_Count is 8 on the 8-core reference machine, THE LISVAP SHALL reduce the median Compute_Kernel time per Timestep by at least 5 times compared with the NumPy_Backend, measured over at least 10 Timesteps on the same input data and excluding the first-call compilation time.
8. IF the Numba_Backend is enabled and the compiled kernel fails to compile or execute, THEN THE LISVAP SHALL stop the run with an error message identifying the failing kernel and SHALL leave previously written output files unchanged.

### Requirement 4: Numerical Equivalence
**User Story:** As a maintainer, I want the new results to match the current results, so that no scientific output changes.

#### Acceptance Criteria

1. WHEN the Numba_Backend processes the same inputs as the NumPy_Backend, THE Numba_Backend SHALL produce ETRef, ESRef and EWRef values for which |Numba − NumPy| ≤ 1e-9 × max(|NumPy|, 1e-12) in every non-masked cell where both values are finite.
2. WHEN the Numba_Backend processes the same inputs as the NumPy_Backend, THE Numba_Backend SHALL produce NaN in exactly the same cells as the NumPy_Backend, with zero cells differing in NaN status for ETRef, ESRef and EWRef.
3. WHEN the Numba_Backend processes the same inputs as the NumPy_Backend, THE Numba_Backend SHALL produce the same mask as the NumPy_Backend, with zero cells differing in masked status, and SHALL leave masked cells unmodified.
4. THE Numba_Backend SHALL reproduce the PCRaster-compatible behaviour of the operators in `operators.py`, including 16-decimal rounding of angles, positive angle results from `asin` and `acos`, NaN for arguments outside the valid range of `asin` (−1 to 1), `acos` (−1 to 1) and `sqrt` (less than 0), and `cover` substituting 0 for NaN.
5. THE Numba_Backend SHALL use float64 arithmetic for all intermediate values.
6. WHEN the test suites `tests_efas.py`, `tests_glofas.py`, `tests_cordex.py`, `tests_hargreaves.py`, `tests_relative_humidity.py`, `tests_masked_array_preservation.py` and `tests_masked_array_perf.py` run with the Numba_Backend, THE LISVAP SHALL pass the same assertions against the Reference_Outputs as with the NumPy_Backend, with zero failed and zero additional skipped tests.
7. WHEN the Numba_Backend processes the efas_1arcmin domain with Thread_Count values of 1 and 8, THE Numba_Backend SHALL produce bitwise identical output for the two Thread_Count values, with NaN cells at identical positions.
8. IF the Numba_Backend produces a value outside the tolerance of criterion 1 or a NaN mismatch relative to the NumPy_Backend in any test, THEN THE LISVAP SHALL fail the test and report the variable name and the number of mismatching cells.
9. THE LISVAP SHALL include a property-based test that compares the Numba_Backend and the NumPy_Backend over at least 100 randomly generated grids per run, each containing masked cells, latitudes from −90 to 90 degrees inclusive, and values at the boundaries of the `asin`, `acos` and `sqrt` domains (−1, 1 and 0, and the adjacent representable float64 values on each side).

### Requirement 5: Thread Safety with Singletons
**User Story:** As a maintainer, I want parallel code to respect the thread-safe Singleton design, so that parallelization introduces no data races or deadlocks.

#### Acceptance Criteria

1. THE Compute_Kernel compiled by Numba SHALL receive all required inputs as NumPy arrays and scalar arguments, and SHALL NOT read from, write to, or construct any instance of the Singleton_Registry.
2. WHEN a Timestep starts, THE LISVAP SHALL read all values needed by the Numba_Backend from `LisSettings`, `MaskMapMetadata` and the other Singleton_Registry members on the main thread, before invoking the Numba_Backend.
3. WHILE the Numba_Backend is executing a Compute_Kernel, THE Numba_Backend SHALL write each output cell from exactly one thread and SHALL NOT write to any array or scalar that is shared between threads, other than the output cells assigned to that thread.
4. THE LISVAP SHALL keep the `Singleton` metaclass lock semantics unchanged, so that when N threads (2 ≤ N ≤ 64) concurrently construct a Singleton_Registry class for the first time with identical arguments, all N calls return the same single instance and the constructor body executes exactly once.
5. WHEN `TimeProfiler.timemeasure` is called, THE LISVAP SHALL call it only from the main thread and only outside Numba_Backend parallel regions.
6. THE LISVAP SHALL include a test that constructs each Singleton_Registry class concurrently from at least 8 threads released simultaneously by a barrier, and verifies that all threads receive the same instance (identity comparison) for each distinct set of arguments, and that distinct sets of arguments yield distinct instances. IF any thread does not complete within 30 seconds, THEN THE test SHALL fail with a timeout indicating a possible deadlock.
7. THE LISVAP SHALL include a test that runs the Numba_Backend from at least 4 Python threads at the same time on identical inputs, and verifies that every thread's output arrays are equal to the output of a sequential run within a relative tolerance of 1e-12 (NaN positions identical). IF any thread does not complete within 60 seconds, THEN THE test SHALL fail with a timeout indicating a possible deadlock.
8. IF a Compute_Kernel raises an exception in any thread, THEN THE Numba_Backend SHALL propagate the exception to the calling thread, and THE LISVAP SHALL NOT leave any Singleton_Registry instance in a modified state as a result of the failure.

### Requirement 6: Backend and Thread Control
**User Story:** As a user, I want to control the backend and thread count, so that I can run LISVAP on shared machines and in containers.

#### Acceptance Criteria

1. WHEN LISVAP starts, THE LISVAP SHALL read the backend selection from a configuration option or environment variable whose accepted values are exactly "numpy" and "numba", and SHALL use the NumPy_Backend for "numpy" and the Numba_Backend for "numba".
2. IF both the configuration option and the environment variable are set to different values, THEN THE LISVAP SHALL use the environment variable value.
3. IF no backend is specified, THEN THE LISVAP SHALL use the NumPy_Backend.
4. IF the backend value is not "numpy" or "numba" (case-insensitive), THEN THE LISVAP SHALL stop before processing any input, exit with a non-zero status, and write an error message to stderr that lists the accepted values "numpy" and "numba".
5. WHEN LISVAP starts, THE LISVAP SHALL read the Thread_Count from a configuration option or environment variable, using a default equal to the number of CPU cores available to the process (respecting container and affinity limits), with a minimum of 1.
6. IF the Thread_Count is not an integer in the range 1 to 1024, THEN THE LISVAP SHALL stop before processing any input, exit with a non-zero status, and write an error message to stderr stating that the accepted values are integers from 1 to 1024.
7. IF the Numba package cannot be imported while the Numba_Backend is selected, THEN THE LISVAP SHALL use the NumPy_Backend, log exactly one warning message that names the import failure reason, and continue processing without exiting.
8. WHEN the Numba_Backend is active, THE LISVAP SHALL log the Thread_Count at start-up, before the first time step is processed.
9. WHERE Numba is installed and the Numba_Backend is active, THE LISVAP SHALL cache compiled kernels on disk so that a second run with unchanged code and inputs performs no kernel recompilation.
10. IF the compiled kernel cache location is not writable, THEN THE LISVAP SHALL log one warning message, continue processing without the disk cache, and produce the same output values as with the cache.

### Requirement 7: Installation and Compatibility
**User Story:** As a user, I want installation to work in the project environment, so that I can use the faster backend.

#### Acceptance Criteria

1. THE LISVAP SHALL declare Numba as an optional dependency in `setup.py`, `requirements.txt` and `environment.yml`, each pinned to the same single exact version (format `X.Y.Z`) that is compatible with the pinned Python and NumPy versions.
2. WHEN LISVAP is installed in an environment where Numba is not installed, THE LISVAP SHALL complete installation with exit code 0 and, when run, SHALL use the NumPy_Backend and produce no import errors or exceptions related to Numba.
3. THE LISVAP documentation SHALL list the minimum and maximum supported Python versions (`major.minor`), the minimum and maximum supported NumPy versions (`major.minor`) for the Numba_Backend, and the name, accepted values and default value of each environment variable that controls backend selection.
4. IF the installed Python version or NumPy version is not supported by the installed Numba, THEN THE LISVAP SHALL use the NumPy_Backend, complete the run without terminating, and write one warning-level log entry that contains the name and installed version of each unsupported component.
5. IF Numba is installed but fails to import or initialize, THEN THE LISVAP SHALL use the NumPy_Backend, complete the run without terminating, and write one warning-level log entry that states Numba could not be loaded.

### Requirement 8: Whole-Timestep Optimization
**User Story:** As a maintainer, I want to optimize the remaining per-Timestep costs, so that the whole Timestep gets faster and not only the Compute_Kernel.

#### Acceptance Criteria

1. IF the Profile_Report shows that input reading or output writing exceeds 25 percent of the Timestep wall-clock time after the Compute_Kernel optimization, THEN THE LISVAP SHALL document, for each exceeding phase, the measured percentage, the identified cause, and one candidate mitigation in the Profile_Report.
2. WHEN a Timestep starts, THE LISVAP SHALL obtain the Mask once through `MaskMapMetadata.instance()` and pass it to the Compute_Kernel, so that `MaskMapMetadata.instance()` is called 0 times inside `scalar` during that Timestep.
3. THE LISVAP SHALL compute full-grid values that do not change between Timesteps once per run and reuse them in every Timestep.
4. WHEN the Benchmark measures per-Timestep wall-clock time with the Numba_Backend on `efas_1arcmin` with Thread_Count 8, THE Benchmark SHALL report a median value of at most 2.5 seconds, which is at least 3 times lower than the Baseline of 7.5 seconds.
5. WHEN the Benchmark runs with `LISVAP_PERF_MAX_STEP_SECONDS` set to a positive number of seconds, THE Benchmark SHALL fail if the measured per-Timestep wall-clock time exceeds that value, and the failure message SHALL state both the measured and the configured values.
6. IF `LISVAP_PERF_MAX_STEP_SECONDS` is set to a value that is not a positive number, THEN THE Benchmark SHALL fail before running any Timestep with an error indicating the value is invalid.

### Requirement 9: Repeatable Benchmark
**User Story:** As a maintainer, I want the benchmark and tests to run without side effects on committed data, so that performance runs are repeatable.

#### Acceptance Criteria

1. WHEN the Benchmark starts a run, THE Benchmark SHALL create a new, empty temporary directory outside the repository's `tests/data` tree and write all model outputs to that directory.
2. WHEN the Benchmark run finishes, whether it passes or fails, THE Benchmark SHALL leave every file under `tests/data/output` with the same content and modification time as before the run.
3. WHEN the Benchmark run finishes, whether it passes or fails, THE Benchmark SHALL delete the temporary directory and all files in it.
4. IF the temporary output directory cannot be created or written to, THEN THE Benchmark SHALL stop before running the model and report a failure whose message contains the directory path and the operating system permission error. The failure SHALL leave `tests/data/output` unchanged.
5. IF `LISVAP_PERF` is not set to the exact value `1`, THEN THE Benchmark SHALL be reported as skipped and SHALL NOT run the model or create any output directory.
6. WHERE `LISVAP_PERF` is set to `1`, THE Benchmark SHALL run.
