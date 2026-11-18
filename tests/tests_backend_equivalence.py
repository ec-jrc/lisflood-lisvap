"""Full-model comparison of the NumPy and Numba backends on the EFAS test data.

The whole EFAS test period (14 daily steps, 950 x 1000 grid) is run twice through the real
command line entry point, once with ``--backend=numpy`` and once with ``--backend=numba``, each
in a fresh interpreter. The NetCDF outputs (e0, es, et, tair) are then compared with each other,
not with the stored reference.

Values are compared as stored in the files (packed int16, no scale/offset applied):
* missing-value cells must be identical;
* at most ``MAX_DIFF_UNITS`` packing unit may differ in any cell (a rounding-boundary flip of a
  value that differs by less than 1e-9 relative between backends);
* at most ``MAX_DIFF_FRACTION`` of the valid cells may differ at all.
On the reference machine the outputs are byte-identical.

Outputs go to a temporary directory; ``tests/data/output`` is not touched.
"""
import importlib.util
import os

import numpy as np
import pytest

from tests._backend_helpers import make_efas_settings, output_files, run_cli

pytestmark = pytest.mark.skipif(importlib.util.find_spec("numba") is None,
                                reason="Numba is not installed")

STEP_END = "15/01/1990 06:00"   # full EFAS test period
REPORT_STEPS = "1..14"
N_STEPS = 14
VARIABLES = ("e0", "es", "et", "tair")
MAX_DIFF_UNITS = 1
MAX_DIFF_FRACTION = 1e-4

# Printed by the child process at exit so the test can check which backend really ran.
_REPORT_ACTIVE = (
    "import atexit, sys\n"
    "def _report():\n"
    "    from lisvap import kernels\n"
    "    name = kernels._ACTIVE.__name__.rsplit('.', 1)[-1] if kernels._ACTIVE else 'none'\n"
    "    sys.stderr.write('ACTIVE_BACKEND=%s\\n' % name)\n"
    "atexit.register(_report)\n"
)


def _run(tmp_path, backend):
    settings, out_dir = make_efas_settings(tmp_path / backend, step_end=STEP_END,
                                           report_steps=REPORT_STEPS)
    result = run_cli(settings, prelude=_REPORT_ACTIVE, timeout=1800,
                     extra_args=["--backend=" + backend, "--num-threads=4"])
    assert result.returncode == 0, "%s run failed:\n%s" % (backend, result.stderr)
    assert "ACTIVE_BACKEND=%s_backend" % backend in result.stderr, \
        "requested %s but another backend ran:\n%s" % (backend, result.stderr)
    assert "Numba backend unavailable" not in result.stderr
    return out_dir


def _read_raw(path, name):
    """Stored (packed) values and the missing-value mask of variable ``name``."""
    from netCDF4 import Dataset
    with Dataset(path) as nc:
        var = nc.variables[name]
        var.set_auto_maskandscale(False)
        raw = np.asarray(var[:])
        fill = getattr(var, "_FillValue", None)
        missing = getattr(var, "missing_value", fill)
        attrs = {k: getattr(var, k) for k in ("scale_factor", "add_offset") if hasattr(var, k)}
    if np.issubdtype(raw.dtype, np.floating):
        is_missing = np.isnan(raw)
    else:
        is_missing = np.zeros(raw.shape, dtype=bool)
    for value in {fill, missing} - {None}:
        is_missing |= raw == value
    return raw, is_missing, attrs, str(var.dtype)


@pytest.fixture(scope="module")
def outputs(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("backend_equivalence")
    return {backend: _run(tmp_path, backend) for backend in ("numpy", "numba")}


def test_both_backends_write_the_same_files(outputs):
    expected = sorted(v + ".nc" for v in VARIABLES)
    assert output_files(outputs["numpy"]) == expected
    assert output_files(outputs["numba"]) == expected


@pytest.mark.parametrize("variable", VARIABLES)
def test_numba_output_matches_numpy_output(outputs, variable):
    ref, ref_missing, ref_attrs, ref_dtype = _read_raw(
        os.path.join(outputs["numpy"], variable + ".nc"), variable)
    got, got_missing, got_attrs, got_dtype = _read_raw(
        os.path.join(outputs["numba"], variable + ".nc"), variable)

    assert ref.shape == got.shape and ref.shape[0] == N_STEPS, (ref.shape, got.shape)
    assert ref_dtype == got_dtype and ref_attrs == got_attrs

    for step in range(N_STEPS):
        r_miss, g_miss = ref_missing[step], got_missing[step]
        assert np.array_equal(r_miss, g_miss), \
            "%s step %d: missing cells differ (numpy %d, numba %d)" % (
                variable, step + 1, int(r_miss.sum()), int(g_miss.sum()))
        valid = ~r_miss
        diff = np.abs(ref[step][valid].astype(np.float64) - got[step][valid].astype(np.float64))
        n_diff = int(np.count_nonzero(diff))
        max_diff = float(diff.max()) if diff.size else 0.0
        assert max_diff <= MAX_DIFF_UNITS, \
            "%s step %d: max difference %g packing units (limit %d), %d cell(s) differ" % (
                variable, step + 1, max_diff, MAX_DIFF_UNITS, n_diff)
        assert n_diff <= MAX_DIFF_FRACTION * max(valid.sum(), 1), \
            "%s step %d: %d of %d valid cells differ (limit %.4f%%)" % (
                variable, step + 1, n_diff, int(valid.sum()), MAX_DIFF_FRACTION * 100)
