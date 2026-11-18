"""Integration tests for the Numba backend wiring (Requirements 3.1, 3.2, 3.8, 5.1, 5.5, 5.8,
6.4, 6.6, 6.7, 6.9, 6.10, 7.1 to 7.5, 8.2, 8.3).

* kernel error path: the failing kernel is named, no output file is created and the Singleton
  state is unchanged;
* Singleton usage: kernels never touch a Singleton; static inputs are built once per run;
  ``TimeProfiler.timemeasure`` runs on the main thread only;
* kernel cache: a second process does not recompile; an unwritable cache directory gives one
  warning and identical output;
* allocation: the Numba backend allocates about three output grids per step;
* dependency declarations: one Numba ``X.Y.Z`` in setup.py, requirements.txt and environment.yml,
  and the README documents versions and variables.
"""
import os
import re
import subprocess
import sys
import threading
import tracemalloc

import numpy as np
import pytest

pytest.importorskip("numba")

from lisvap import kernels  # noqa: E402
from lisvap.kernels import numba_backend  # noqa: E402
from lisvap.kernels.numba_backend import LisvapKernelError  # noqa: E402
from lisvap.utils import MaskMapMetadata, Singleton, TimeProfiler  # noqa: E402

from tests._backend_helpers import (PROJECT_DIR, SRC_DIR, load_settings, make_efas_settings,  # noqa: E402
                                    output_files, run_cli, synthetic_inputs)

ENV = kernels.ENV_BACKEND
ENV_T = kernels.ENV_THREADS


def _singleton_state():
    return dict(Singleton._current), set(Singleton._instances)


def _assert_same_state(before, after):
    cur_before, keys_before = before
    cur_after, keys_after = after
    assert keys_before == keys_after
    assert cur_before.keys() == cur_after.keys()
    assert all(cur_after[k] is cur_before[k] for k in cur_before)


def _read_outputs(out_dir):
    from netCDF4 import Dataset
    data = {}
    for name in ("e0", "es", "et"):
        with Dataset(os.path.join(out_dir, name + ".nc")) as nc:
            data[name] = np.ma.filled(nc.variables[name][:].astype(np.float64), np.nan)
    return data


@pytest.fixture
def restore_backend(monkeypatch):
    """Undo backend selection, thread settings and writer flags changed by an in-process run."""
    from lisvap.utils import cdf_flags
    monkeypatch.setattr(kernels, "_ACTIVE", kernels._ACTIVE)
    import numba
    threads = numba.get_num_threads()
    yield
    numba.set_num_threads(threads)
    numba_backend._NUM_THREADS = None
    for key in ("all", "steps", "end"):
        cdf_flags[key] = 0


# =========================================================================== kernel error path

@pytest.mark.parametrize("method, kernel", [(0, "pm_kernel"), (1, "hargreaves_kernel")])
def test_kernel_exception_names_the_kernel_and_leaves_singletons_unchanged(monkeypatch, method, kernel):
    static, step = synthetic_inputs(method=method)
    before = _singleton_state()

    def boom(*args):
        raise ValueError("injected failure")

    monkeypatch.setattr(numba_backend, kernel, boom)
    with pytest.raises(LisvapKernelError) as info:
        numba_backend.compute_et(static, step)
    assert kernel in str(info.value)
    assert info.value.kernel_name == kernel
    assert isinstance(info.value.__cause__, ValueError)
    _assert_same_state(before, _singleton_state())


def test_kernel_error_in_run_writes_no_output_and_keeps_singletons(tmp_path, monkeypatch, restore_backend):
    import lisvap1

    path, out_dir = make_efas_settings(tmp_path)
    settings = load_settings(path)
    monkeypatch.setenv(ENV, "numba")
    monkeypatch.setenv(ENV_T, "2")
    seen = {}

    def boom(*args):
        seen["before"] = _singleton_state()
        raise ArithmeticError("injected failure")

    monkeypatch.setattr(numba_backend, "pm_kernel", boom)
    with pytest.raises(LisvapKernelError) as info:
        lisvap1.lisvapexe(settings)
    assert "pm_kernel" in str(info.value)
    _assert_same_state(seen["before"], _singleton_state())
    assert output_files(out_dir) == []


# ============================================================================= Singleton usage

def test_kernels_never_touch_a_singleton(monkeypatch):
    """Any Singleton access during a kernel call would raise; the Numba backend must not."""
    static, step = synthetic_inputs()
    hstatic, hstep = synthetic_inputs(method=1)
    expected = numba_backend.compute_et(static, step)  # warm-up (compile) outside the patch

    def forbidden(*args, **kwargs):
        raise AssertionError("Singleton accessed during a kernel call")

    monkeypatch.setattr(Singleton, "__call__", forbidden)
    monkeypatch.setattr(Singleton, "instance", forbidden)
    for (s, st) in ((static, step), (hstatic, hstep)):
        out = numba_backend.compute_et(s, st)
        assert len(out) == 3 and all(a.shape == s.mask.shape for a in out)
    again = numba_backend.compute_et(static, step)
    for a, b in zip(expected, again):
        np.testing.assert_array_equal(a, b)


def test_singleton_calls_per_step_and_main_thread_profiling(tmp_path, monkeypatch, restore_backend):
    """Run 3 steps with the Numba backend and spy on Singleton access and the profiler."""
    import lisvap1
    from lisvap import lisvapdynamic

    path, _out = make_efas_settings(tmp_path)  # 3 steps
    settings = load_settings(path)
    monkeypatch.setenv(ENV, "numba")
    monkeypatch.setenv(ENV_T, "2")

    state = {"in_kernel": False, "mask_calls": 0, "in_static": False}
    mask_calls_in_kernel, mask_calls_in_static = [], []
    static_calls, step_calls, kernel_calls = [], [], []
    timemeasure_threads = []
    timemeasure_in_kernel = []

    orig_instance = Singleton.instance

    def spy_instance(cls):
        if cls is MaskMapMetadata:
            state["mask_calls"] += 1
        return orig_instance(cls)

    monkeypatch.setattr(Singleton, "instance", spy_instance)

    orig_compute = numba_backend.compute_et

    def spy_compute(static, step):
        start = state["mask_calls"]
        state["in_kernel"] = True
        try:
            return orig_compute(static, step)
        finally:
            state["in_kernel"] = False
            mask_calls_in_kernel.append(state["mask_calls"] - start)
            kernel_calls.append(threading.current_thread())

    monkeypatch.setattr(numba_backend, "compute_et", spy_compute)

    orig_static = lisvapdynamic.build_static_inputs

    def spy_static(model):
        start = state["mask_calls"]
        static_calls.append(1)
        try:
            return orig_static(model)
        finally:
            mask_calls_in_static.append(state["mask_calls"] - start)

    monkeypatch.setattr(lisvapdynamic, "build_static_inputs", spy_static)

    orig_step = lisvapdynamic.build_step_inputs

    def spy_step(*args, **kwargs):
        step_calls.append(1)
        return orig_step(*args, **kwargs)

    monkeypatch.setattr(lisvapdynamic, "build_step_inputs", spy_step)

    orig_tm = TimeProfiler.timemeasure

    def spy_tm(self, name):
        timemeasure_threads.append(threading.current_thread())
        timemeasure_in_kernel.append(state["in_kernel"])
        return orig_tm(self, name)

    monkeypatch.setattr(TimeProfiler, "timemeasure", spy_tm)

    lisvap1.lisvapexe(settings)

    assert kernels.raw_meteo_active()
    assert len(step_calls) == 3 and len(kernel_calls) == 3
    assert len(static_calls) == 1, "static inputs must be built once per run"
    assert mask_calls_in_static == [1], "the mask is read once through MaskMapMetadata.instance()"
    assert mask_calls_in_kernel == [0, 0, 0], "no Singleton access inside the kernel call"
    assert timemeasure_threads, "the profiler should have been used"
    assert all(t is threading.main_thread() for t in timemeasure_threads)
    assert not any(timemeasure_in_kernel)
    assert all(t is threading.main_thread() for t in kernel_calls)


# ====================================================================================== cache

_CACHE_SCRIPT = """
import json, sys
sys.path.insert(0, {project!r})
from tests._backend_helpers import synthetic_inputs
from lisvap.kernels import numba_backend as nb
for method in (0, 1):
    static, step = synthetic_inputs(method=method)
    nb.compute_et(static, step)
out = {{}}
for name in ('pm_kernel', 'hargreaves_kernel'):
    stats = getattr(nb, name).stats
    out[name] = [len(stats.cache_hits), len(stats.cache_misses)]
print(json.dumps(out))
"""


def _run_cache_script(cache_dir):
    env = dict(os.environ, PYTHONPATH=SRC_DIR, NUMBA_CACHE_DIR=str(cache_dir), NUMBA_NUM_THREADS="2")
    result = subprocess.run([sys.executable, "-c", _CACHE_SCRIPT.format(project=PROJECT_DIR)],
                            env=env, capture_output=True, text=True, timeout=600, cwd=PROJECT_DIR)
    assert result.returncode == 0, result.stderr
    import json
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_second_process_loads_kernels_from_cache_without_recompiling(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    first = _run_cache_script(cache)
    assert any(f.endswith((".nbi", ".nbc")) for _, _, fs in os.walk(cache) for f in fs)
    assert first["pm_kernel"][1] >= 1 and first["hargreaves_kernel"][1] >= 1  # compiled (misses)
    second = _run_cache_script(cache)
    for kernel in ("pm_kernel", "hargreaves_kernel"):
        hits, misses = second[kernel]
        assert hits >= 1 and misses == 0, "%s was recompiled: %s" % (kernel, second)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores permissions")
def test_unwritable_cache_dir_gives_one_warning_and_equal_output(tmp_path):
    good_path, good_out = make_efas_settings(tmp_path / "good")
    bad_path, bad_out = make_efas_settings(tmp_path / "bad")
    cache_ok = tmp_path / "cache_ok"
    cache_ok.mkdir()
    readonly = tmp_path / "readonly"
    readonly.mkdir()
    readonly.chmod(0o500)
    try:
        if os.access(readonly, os.W_OK):
            pytest.skip("directory permissions are not enforced here")
        good = run_cli(good_path, {ENV: "numba", ENV_T: "2", "NUMBA_CACHE_DIR": str(cache_ok)})
        bad = run_cli(bad_path, {ENV: "numba", ENV_T: "2", "NUMBA_CACHE_DIR": str(readonly / "cache")})
    finally:
        readonly.chmod(0o700)
    assert good.returncode == 0, good.stderr
    assert bad.returncode == 0, bad.stderr
    assert good.stderr.count("not writable") == 0
    assert bad.stderr.count("not writable") == 1
    assert "Numba backend unavailable" not in bad.stderr  # still the Numba backend
    a, b = _read_outputs(good_out), _read_outputs(bad_out)
    for name in a:
        np.testing.assert_array_equal(a[name], b[name])


# ================================================================================== allocation

@pytest.mark.parametrize("method", [0, 1])
def test_step_allocates_about_three_output_grids(method):
    ny, nx = 800, 600
    static, step = synthetic_inputs(ny=ny, nx=nx, method=method)
    numba_backend.compute_et(static, step)  # warm-up: compile and caches
    grid = ny * nx * 8
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        base, _ = tracemalloc.get_traced_memory()
        out = numba_backend.compute_et(static, step)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    used = peak - base
    assert all(a.nbytes == grid for a in out)
    assert 3 * grid * 0.99 <= used <= 3 * grid * 1.05 + 65536, \
        "peak %.2f grids, expected about 3" % (used / grid)


# ========================================================================= dependency smoke test

def _read(name):
    with open(os.path.join(PROJECT_DIR, name), encoding="utf-8") as fh:
        return fh.read()


def test_numba_version_is_pinned_identically_everywhere():
    pins = {
        "setup.py": re.findall(r"numba\s*==\s*(\d+\.\d+\.\d+)", _read("setup.py")),
        "requirements.txt": re.findall(r"^numba\s*==\s*(\d+\.\d+\.\d+)\s*$", _read("requirements.txt"), re.M),
        "environment.yml": re.findall(r"^\s*-\s*numba\s*==?\s*(\d+\.\d+\.\d+)\s*$", _read("environment.yml"), re.M),
    }
    for name, found in pins.items():
        assert len(found) == 1, "%s must pin Numba exactly once as X.Y.Z, found %r" % (name, found)
    assert len({v[0] for v in pins.values()}) == 1, pins
    version = pins["setup.py"][0]
    import numba
    assert numba.__version__ == version
    assert "numba" in _read("setup.py").split("extras_require", 1)[1].split("\n", 1)[0]


def test_readme_lists_versions_and_variables():
    readme = _read("README.md")
    version = re.search(r"numba\s*==\s*(\d+\.\d+\.\d+)", _read("requirements.txt")).group(1)
    assert version in readme
    assert re.search(r"Python\s*\|\s*\d+\.\d+ to \d+\.\d+", readme)
    assert re.search(r"NumPy\s*\|\s*\d+\.\d+ to \d+\.\d+", readme)
    for variable in ("LISVAP_BACKEND", "LISVAP_NUM_THREADS"):
        assert variable in readme
    assert "numpy" in readme and "numba" in readme
    assert "1 to 1024" in readme
