"""Helpers shared by ``test_backend_fallback.py`` and ``test_backend_integration.py``.

Builds a short, self-contained EFAS run in a temporary directory (inputs are read from
``tests/data``; outputs never touch ``tests/data/output``) and a synthetic kernel scenario.
"""
import os
import re
import subprocess
import sys

import numpy as np

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(TESTS_DIR)
SRC_DIR = os.path.join(PROJECT_DIR, "src")
DATA_DIR = os.path.join(TESTS_DIR, "data")
EFAS_XML = os.path.join(DATA_DIR, "tests_efas.xml")

OUTPUT_NAMES = ("e0.nc", "es.nc", "et.nc", "tair.nc")


def make_efas_settings(tmp_path, step_end="04/01/1990 06:00", report_steps="1..3"):
    """Write a copy of the EFAS test settings that writes to ``tmp_path/out``.

    Returns ``(settings_path, out_dir)``. Inputs stay in ``tests/data``; the run is a few steps.
    """
    out_dir = os.path.join(str(tmp_path), "out")
    os.makedirs(out_dir, exist_ok=True)
    with open(EFAS_XML) as fh:
        text = fh.read()
    text = text.replace("$(SettingsDir)/output/efas", out_dir)
    text = text.replace("$(SettingsDir)/../../basemaps", os.path.join(PROJECT_DIR, "basemaps"))
    text = text.replace("$(SettingsDir)/input/efas", os.path.join(DATA_DIR, "input", "efas"))
    text = re.sub(r'(name="StepEnd" value=")[^"]*(")', r"\g<1>%s\g<2>" % step_end, text)
    text = re.sub(r'(name="ReportSteps" value=")[^"]*(")', r"\g<1>%s\g<2>" % report_steps, text)
    path = os.path.join(str(tmp_path), "settings.xml")
    with open(path, "w") as fh:
        fh.write(text)
    return path, out_dir


def output_files(out_dir):
    return sorted(f for f in os.listdir(out_dir) if f.endswith(".nc"))


def run_cli(settings_path, env_extra=None, timeout=600, prelude="", extra_args=()):
    """Run ``lisvap1.main`` in a fresh interpreter (``-v`` very quiet); returns CompletedProcess.

    ``prelude`` is Python source executed first (e.g. to make ``import numba`` fail).
    """
    env = dict(os.environ)
    for key in ("LISVAP_BACKEND", "LISVAP_NUM_THREADS", "NUMBA_CACHE_DIR", "NUMBA_NUM_THREADS"):
        env.pop(key, None)
    env["PYTHONPATH"] = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")
    env.update(env_extra or {})
    code = prelude + "import sys; sys.argv=['lisvap', %r, '-v'] + %r; import lisvap1; sys.exit(lisvap1.main())" % (settings_path, list(extra_args))
    return subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                          timeout=timeout, cwd=PROJECT_DIR)


def synthetic_inputs(ny=8, nx=6, method=0, raw_meteo=True, seed=0):
    """Small ``(static, step)`` pair of plain arrays (EFAS mode) for direct backend calls."""
    from lisvap.kernels import inputs as ki
    from lisvap.utils import operators as ops

    rng = np.random.default_rng(seed)
    shape = (ny, nx)
    mask = np.zeros(shape, dtype=bool)
    mask[0, 0] = True
    lat = rng.uniform(30, 60, shape)
    dem = rng.uniform(0, 1500, shape)
    ones = np.ones(shape)
    static = ki.StaticInputs(
        mask=mask, lat=lat, dem=dem,
        sin_lat=np.sin(np.deg2rad(lat)), cos_lat=np.cos(np.deg2rad(lat)), tan_lat=np.tan(np.deg2rad(lat)),
        rso_factor=0.75 + 2e-5 * dem, psychro_alt=((293 - 0.0065 * dem) / 293) ** 5.26,
        factor_canopy=ones * 1000.0, factor_soil=ones * 1000.0, factor_water=ones * 1000.0,
        albedo_canopy=0.23, albedo_soil=0.15, albedo_water=0.05, pd_=-0.83,
        av_solar_const=1370.0, stef_bolt=4.903e-3, press0=1013.0, mj_to_j=1e6, pi=np.pi)
    flags = ki.KernelFlags(method=method, raw_meteo=raw_meteo, humidity_mode=ki.HUMIDITY_EACT)
    step = ki.StepInputs(
        calendar_day=120, flags=flags, tavg=rng.uniform(5, 25, shape),
        tmin=rng.uniform(0, 10, shape), tmax=rng.uniform(15, 30, shape),
        wind=rng.uniform(0, 8, shape), eact=rng.uniform(5, 20, shape),
        esat=rng.uniform(10, 30, shape), rg=rng.uniform(5e6, 2.5e7, shape))
    return static, step


def load_settings(path):
    """Register ``LisSettings`` and ``FileNamesManager`` as ``lisvap1.main`` does."""
    from lisvap.utils import FileNamesManager, LisSettings
    settings = LisSettings(path)
    FileNamesManager(settings.binding.get("PathOut"))
    assert settings.valid()
    return settings
