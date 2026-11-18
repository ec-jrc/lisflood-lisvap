"""

Copyright 2019 European Union

Licensed under the EUPL, Version 1.2 or as soon they will be approved by the European Commission  subsequent versions of the EUPL (the "Licence");

You may not use this work except in compliance with the Licence.
You may obtain a copy of the Licence at:

https://joinup.ec.europa.eu/sites/default/files/inline-files/EUPL%20v1_2%20EN(1).txt

Unless required by applicable law or agreed to in writing, software distributed under the Licence is distributed on an "AS IS" basis,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the Licence for the specific language governing permissions and limitations under the Licence.

"""

# Opt-in performance benchmark and profile of one LISVAP timestep.
#
# It runs the real model (lisvapexe) over the efas_1arcmin domain (11 timesteps) once per
# configuration: the NumPy backend (the Baseline) and the Numba backend with 1, 2, 4 and 8
# threads. For every timestep it records wall-clock (time.perf_counter) durations of the read,
# compute and write phases, plus the compute-kernel call alone. The first timestep of every
# run is the warm-up (for Numba it includes JIT compilation or cache loading, reported
# separately as compile time) and is discarded; the remaining 10 timesteps are summarised.
#
# SKIPPED unless LISVAP_PERF=1; when skipped nothing is created. Run with:
#
#     LISVAP_PERF=1 PYTHONPATH=src python -m pytest tests/test_perf_timestep.py -s
#
# Environment variables:
#   LISVAP_PERF                    must be "1" to enable
#   LISVAP_PERF_MAX_STEP_SECONDS   optional positive number; the test fails if the median wall-clock
#                                  time per timestep of the best-performing configuration exceeds it.
#                                  Validated before any timestep runs.
#   LISVAP_PERF_REPORT             optional path where the Profile_Report is also written. By default
#                                  the report is written inside the temporary directory (removed at the
#                                  end) and always printed (use -s). Never written into tests/data.
#
# All model outputs go to a temporary directory outside tests/data, removed in a finally block.
# tests/data/output is hashed before and after and must be unchanged.

import hashlib
import os
import platform
import sys
import tempfile
import time

import pytest

# config_flags() in lisvap.utils inspects sys.argv[0:2] for the string 'test' to
# enable test-mode flags; ensure argv satisfies that even under pytest/stdin.
if len(sys.argv) < 2 or 'test' not in ' '.join(sys.argv[:2]):
    sys.argv = ['pytest', 'tests/test_perf_timestep']

current_dir = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(current_dir, 'data')
OUTPUT_DIR = os.path.join(DATA_DIR, 'output')
DOMAIN_XML = os.path.join(DATA_DIR, 'tests_efas_1arcmin.xml')
NUMBA_THREADS = (1, 2, 4, 8)
MIN_STEPS = 11            # first discarded as warm-up, 10 measured (Requirement 1.1, 1.5)
HOTSPOT_LIMIT = 0.05      # Requirement 1.4
_PERF_ENABLED = os.environ.get('LISVAP_PERF') == '1'


def _hash_tree(root):
    """SHA-256 over relative names and contents of every file below ``root``."""
    digest = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            digest.update(os.path.relpath(path, root).encode())
            with open(path, 'rb') as fh:
                for block in iter(lambda: fh.read(1 << 20), b''):
                    digest.update(block)
    return digest.hexdigest()


def _is_inside(path, parent):
    path, parent = os.path.realpath(path), os.path.realpath(parent)
    return os.path.commonpath([path, parent]) == parent


def _write_settings(tmp_root, out_dir):
    """Copy the efas_1arcmin settings, sending outputs to ``out_dir``; inputs stay in tests/data."""
    with open(DOMAIN_XML) as fh:
        text = fh.read()
    text = text.replace('$(SettingsDir)/output/efas_1arcmin', out_dir)
    text = text.replace('$(SettingsDir)', DATA_DIR)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(tmp_root, os.path.basename(out_dir) + '.xml')
    with open(path, 'w') as fh:
        fh.write(text)
    return path


def _versions():
    import numpy
    from importlib import metadata
    try:
        numba_version = metadata.version('numba')
    except metadata.PackageNotFoundError:
        numba_version = None
    return {'python': platform.python_version(), 'numpy': numpy.__version__, 'numba': numba_version}


class _Recorder(object):
    """Collects per-step wall-clock phase durations (seconds) while a run executes."""

    def __init__(self):
        self.steps = []
        self._cur = None
        self.last_kernel_args = None

    def begin(self):
        self._cur = {'read': 0.0, 'compute': 0.0, 'write': 0.0, 'kernel': 0.0, 'total': 0.0}

    def end(self):
        self.steps.append(self._cur)
        self._cur = None

    def add(self, key, seconds):
        if self._cur is not None:
            self._cur[key] += seconds


def _timed(recorder, key, func):
    def wrapper(*args, **kwargs):
        t0 = time.perf_counter()
        try:
            return func(*args, **kwargs)
        finally:
            recorder.add(key, time.perf_counter() - t0)
    return wrapper


def _run_config(settings_path, backend, threads, recorder):
    """Run the whole model once with the given backend; fills ``recorder`` with per-step data."""
    from lisvap import kernels
    from lisvap.lisvapdynamic import LisvapModelDyn
    from lisvap.hydrological.readmeteo import ReadMeteo
    from lisvap.utils.output import OutputMap
    from lisvap.utils import LisSettings, FileNamesManager, TimeProfiler, cdf_flags
    from lisvap1 import lisvapexe

    orig_dynamic = LisvapModelDyn.dynamic
    orig_compute_ref = LisvapModelDyn.compute_reference_evaporation
    orig_read = ReadMeteo.dynamic
    orig_write = OutputMap.dynamic
    orig_kernel = kernels.compute_et

    def dynamic(self):
        recorder.begin()
        t0 = time.perf_counter()
        try:
            return orig_dynamic(self)
        finally:
            recorder.add('total', time.perf_counter() - t0)
            recorder.end()

    def kernel(static, step):
        recorder.last_kernel_args = (static, step)
        t0 = time.perf_counter()
        try:
            return orig_kernel(static, step)
        finally:
            recorder.add('kernel', time.perf_counter() - t0)

    saved_env = {k: os.environ.get(k) for k in ('LISVAP_BACKEND', 'LISVAP_NUM_THREADS')}
    os.environ['LISVAP_BACKEND'] = backend
    if threads is not None:
        os.environ['LISVAP_NUM_THREADS'] = str(threads)
    else:
        os.environ.pop('LISVAP_NUM_THREADS', None)
    LisvapModelDyn.dynamic = dynamic
    LisvapModelDyn.compute_reference_evaporation = _timed(recorder, 'compute', orig_compute_ref)
    ReadMeteo.dynamic = _timed(recorder, 'read', orig_read)
    OutputMap.dynamic = _timed(recorder, 'write', orig_write)
    kernels.compute_et = kernel
    try:
        settings = LisSettings(settings_path)
        FileNamesManager(settings.binding['PathOut'])
        TimeProfiler().reset()
        cdf_flags['all'] = 0
        cdf_flags['steps'] = 0
        cdf_flags['end'] = 0
        assert settings.valid(), 'settings did not validate for {}'.format(settings_path)
        lisvapexe(settings)
        active = kernels._ACTIVE.__name__.rsplit('.', 1)[-1]
        assert active == backend + '_backend', \
            'requested backend {!r} but {!r} was active (fallback)'.format(backend, active)
    finally:
        LisvapModelDyn.dynamic = orig_dynamic
        LisvapModelDyn.compute_reference_evaporation = orig_compute_ref
        ReadMeteo.dynamic = orig_read
        OutputMap.dynamic = orig_write
        kernels.compute_et = orig_kernel
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cdf_flags['all'] = 0
        cdf_flags['steps'] = 0
        cdf_flags['end'] = 0


def _hotspots(static, step, repeats=3):
    """Profile the NumPy backend on one timestep; return [(file, line, name, pct)] above 5 percent.

    Percentages are the share of the total profiled compute time (self time of each function
    defined in operators.py, lisvapdynamic.py or the NumPy backend that wraps those expressions).
    """
    import cProfile
    import pstats
    from lisvap.kernels import numpy_backend
    prof = cProfile.Profile()
    prof.enable()
    for _ in range(repeats):
        numpy_backend.compute_et(static, step)
    prof.disable()
    stats = pstats.Stats(prof).stats  # (cc, nc, tt, ct, callers)
    total = sum(v[2] for v in stats.values())
    rows = []
    for (fname, line, name), v in stats.items():
        base = os.path.basename(fname)
        if base in ('operators.py', 'lisvapdynamic.py', 'numpy_backend.py') and total > 0:
            share = v[2] / total
            if share > HOTSPOT_LIMIT:
                rows.append((fname, line, name, 100.0 * share))
    return sorted(rows, key=lambda r: -r[3])


def _fmt_ms(seconds):
    return '{:9.1f}'.format(1000.0 * seconds)


def _summaries(steps):
    """Per-metric Stats over the measured steps (first step discarded)."""
    from lisvap.utils.perf import summarize
    return {key: summarize([s[key] for s in steps], discard_first=True)
            for key in ('total', 'kernel', 'read', 'compute', 'write')}


@pytest.mark.skipif(not _PERF_ENABLED,
                    reason='performance benchmark; set LISVAP_PERF=1 to enable')
def test_timestep_throughput():
    import warnings
    warnings.filterwarnings('ignore')

    from lisvap.kernels.config import default_cpu_count
    from lisvap.utils.perf import (
        check_step_gate, flag_slow_phases, parse_gate, speedup, target_verdict,
    )

    # Requirement 8.6: validate the gate before anything is created or any step runs.
    try:
        gate = parse_gate(os.environ.get('LISVAP_PERF_MAX_STEP_SECONDS'))
    except ValueError as exc:
        pytest.fail(str(exc), pytrace=False)

    # Requirement 9.1/9.4: temporary output directory outside tests/data.
    try:
        tmp = tempfile.TemporaryDirectory(prefix='lisvap_perf_')
    except OSError as exc:
        pytest.fail('cannot create the temporary output directory under {!r}: {}'.format(
            tempfile.gettempdir(), exc), pytrace=False)

    failures = []
    lines = []
    try:
        assert not _is_inside(tmp.name, DATA_DIR), \
            'temporary directory {} must be outside tests/data'.format(tmp.name)
        hash_before = _hash_tree(OUTPUT_DIR) if os.path.isdir(OUTPUT_DIR) else None

        versions = _versions()
        cores = os.cpu_count()
        usable = default_cpu_count()
        configs = [('numpy', 'numpy', None)] + \
                  [('numba-{}t'.format(n), 'numba', n) for n in NUMBA_THREADS]
        results = {}   # label -> dict(steps, stats, compile_s)
        failed = {}    # label -> cause
        numpy_args = None

        for label, backend, threads in configs:
            if backend == 'numba' and versions['numba'] is None:
                failed[label] = 'Numba is not installed'
                continue
            recorder = _Recorder()
            try:
                path = _write_settings(tmp.name, os.path.join(tmp.name, 'out_' + label))
                _run_config(path, backend, threads, recorder)
                if len(recorder.steps) < MIN_STEPS:
                    raise RuntimeError('only {} timesteps were computed, at least {} are needed'.format(
                        len(recorder.steps), MIN_STEPS))
                stats = _summaries(recorder.steps)
                compile_s = None
                if backend == 'numba':
                    # Warm-up step = compile (or cache load) + one steady-state kernel call.
                    compile_s = max(0.0, recorder.steps[0]['kernel'] - stats['kernel'].median)
                results[label] = {'steps': recorder.steps, 'stats': stats, 'compile_s': compile_s,
                                  'threads': threads}
                if backend == 'numpy':
                    numpy_args = recorder.last_kernel_args
            except BaseException as exc:  # noqa: B902 (any failure marks only this configuration)
                if isinstance(exc, KeyboardInterrupt):
                    raise
                failed[label] = '{}: {}'.format(type(exc).__name__, exc)

        # ---- report -------------------------------------------------------------------------
        lines.append('================ LISVAP Profile_Report ================')
        lines.append('domain          : efas_1arcmin')
        lines.append('python          : {}'.format(versions['python']))
        lines.append('numpy           : {}'.format(versions['numpy']))
        lines.append('numba           : {}'.format(versions['numba'] or 'not installed'))
        lines.append('CPU cores       : {} (usable by this process: {})'.format(cores, usable))
        base = results.get('numpy')
        if base is None:
            failures.append('Baseline (numpy) failed: {}'.format(failed.get('numpy', 'unknown')))
        lines.append('')
        lines.append('{:<10} {:>7} {:>9} {:>9} {:>9} {:>10} {:>10} {:>8} {:>10}'.format(
            'config', 'threads', 'med ms', 'min ms', 'max ms', 'kernel ms', 'wall ms', 'speedup',
            'compile s'))
        for label, backend, threads in configs:
            if label in failed:
                lines.append('{:<10} FAILED: {}'.format(label, failed[label]))
                failures.append('configuration {} failed: {}'.format(label, failed[label]))
                continue
            res = results[label]
            wall, kern = res['stats']['total'], res['stats']['kernel']
            sp = speedup(base['stats']['total'].median, wall.median) if base else float('nan')
            lines.append('{:<10} {:>7} {} {} {} {} {} {:>8.2f} {:>10}'.format(
                label, threads if threads is not None else 1, _fmt_ms(wall.median), _fmt_ms(wall.min),
                _fmt_ms(wall.max), _fmt_ms(kern.median), _fmt_ms(wall.median), sp,
                '-' if res['compile_s'] is None else '{:.3f}'.format(res['compile_s'])))
        lines.append('(med/min/max: per-timestep wall-clock over {} measured steps, first step discarded; '
                     'kernel ms: median of the compute-kernel call)'.format(
                         base['stats']['total'].n if base else 'n/a'))

        if base:
            b = base['stats']['total']
            lines.append('')
            lines.append('Baseline (numpy) median per timestep: {:.3f} s, spread (max-min)/median: {:.1%}'.format(
                b.median, b.spread))

        # Phases for every successful configuration
        lines.append('')
        lines.append('Phase wall-clock per timestep (median ms): read / compute / write / coverage')
        for label, res in results.items():
            st = res['stats']
            covered = (st['read'].median + st['compute'].median + st['write'].median)
            cov = covered / st['total'].median if st['total'].median else 0.0
            lines.append('{:<10} {} {} {}   {:.1%} of step wall-clock'.format(
                label, _fmt_ms(st['read'].median), _fmt_ms(st['compute'].median),
                _fmt_ms(st['write'].median), cov))

        # Hotspots (Requirement 1.4)
        if numpy_args is not None:
            try:
                rows = _hotspots(*numpy_args)
                lines.append('')
                lines.append('Hotspots above 5% of NumPy compute-kernel time (self time):')
                for fname, line, name, pct in rows:
                    lines.append('  {}:{} {:<28} {:5.1f}%'.format(
                        os.path.relpath(fname, os.path.dirname(current_dir)), line, name, pct))
                if not rows:
                    lines.append('  none')
            except Exception as exc:  # noqa: B902
                lines.append('Hotspot profile failed: {}: {}'.format(type(exc).__name__, exc))

        # Verdict and remaining bottlenecks (Requirement 2.6, 8.1)
        numba_ok = {k: v for k, v in results.items() if k != 'numpy'}
        best_label = None
        if base and numba_ok:
            best_label = min(numba_ok, key=lambda k: numba_ok[k]['stats']['total'].median)
            best = numba_ok[best_label]
            verdict = target_verdict(base['stats']['total'].median, best['stats']['total'].median)
            lines.append('')
            if verdict.met:
                lines.append('30% target MET: {} reduces the median step time by {:.1f}% (target {:.0f}%).'.format(
                    best_label, verdict.reduction_pct, verdict.target_pct))
            else:
                lines.append('30% target NOT MET: best configuration {} reduces the median step time by '
                             '{:.1f}% (target {:.0f}%).'.format(best_label, verdict.reduction_pct,
                                                               verdict.target_pct))
            st = best['stats']
            phases = {'read': st['read'].median, 'compute': st['compute'].median,
                      'write': st['write'].median}
            phases['other'] = max(0.0, st['total'].median - sum(phases.values()))
            total = sum(phases.values())
            lines.append('Remaining bottlenecks of {} by share of step wall-clock:'.format(best_label))
            for name, sec in sorted(phases.items(), key=lambda kv: -kv[1]):
                lines.append('  {:<8} {:8.1f} ms  {:5.1f}%'.format(name, 1000 * sec, 100 * sec / total))
            slow = flag_slow_phases(phases)
            lines.append('Phases above 25% of the step: {}'.format(', '.join(slow) if slow else 'none'))
            kernel_x = base['stats']['kernel'].median / best['stats']['kernel'].median \
                if best['stats']['kernel'].median > 0 else float('nan')
            lines.append('Kernel speed-up of best configuration vs NumPy: {:.2f}x (target 5x at 8 threads); '
                         'step median {:.3f} s (target 2.5 s at 8 threads)'.format(
                             kernel_x, best['stats']['total'].median))
            # Requirement 8.5: gate on the best-performing configuration.
            if gate is not None:
                try:
                    check_step_gate(best['stats']['total'].median, gate)
                except AssertionError as exc:
                    failures.append(str(exc))

        # Requirement 9.2/9.3: tests/data/output must be untouched.
        hash_after = _hash_tree(OUTPUT_DIR) if os.path.isdir(OUTPUT_DIR) else None
        if hash_before != hash_after:
            failures.append('tests/data/output was modified during the benchmark')
        lines.append('tests/data/output unchanged: {}'.format(hash_before == hash_after))
        lines.append('=======================================================')

        report = '\n'.join(lines)
        report_path = os.environ.get('LISVAP_PERF_REPORT') or os.path.join(tmp.name, 'Profile_Report.txt')
        if _is_inside(report_path, DATA_DIR):
            failures.append('LISVAP_PERF_REPORT must not point inside tests/data')
        else:
            try:
                with open(report_path, 'w') as fh:
                    fh.write(report + '\n')
            except OSError as exc:
                failures.append('cannot write Profile_Report to {!r}: {}'.format(report_path, exc))
        print('\n\n' + report)
    finally:
        tmp.cleanup()

    assert not failures, 'benchmark failed:\n  ' + '\n  '.join(failures)
