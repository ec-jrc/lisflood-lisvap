"""Concurrent invocation of the Numba backend from several Python threads.

Self-contained generators: inputs are built directly from the ``kernels.inputs`` dataclasses.
"""
import threading

import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

pytest.importorskip("numba")

from lisvap.kernels import numba_backend  # noqa: E402
from lisvap.kernels.inputs import (  # noqa: E402
    KernelFlags, StaticInputs, StepInputs,
    METHOD_HARGREAVES, METHOD_PENMAN_MONTEITH, RADIATION_EFAS, RADIATION_GLOFAS,
)

N_THREADS = 4
TIMEOUT_S = 60
RTOL = 1e-12


@st.composite
def scenarios(draw):
    rows = draw(st.integers(1, 12))
    cols = draw(st.integers(1, 12))
    seed = draw(st.integers(0, 2 ** 32 - 1))
    day = draw(st.integers(1, 366))
    method = draw(st.sampled_from([METHOD_PENMAN_MONTEITH, METHOD_HARGREAVES]))
    radiation = draw(st.sampled_from([RADIATION_EFAS, RADIATION_GLOFAS]))
    use_tavg = draw(st.booleans())
    nan_frac = draw(st.sampled_from([0.0, 0.1]))
    return rows, cols, seed, day, method, radiation, use_tavg, nan_frac


def build_inputs(rows, cols, seed, day, method, radiation, use_tavg, nan_frac):
    rng = np.random.default_rng(seed)
    shape = (rows, cols)

    def g(lo, hi):
        return np.ascontiguousarray(rng.uniform(lo, hi, shape))

    mask = rng.random(shape) < 0.2
    lat = g(-90.0, 90.0)
    dem = g(0.0, 3000.0)
    rad = np.deg2rad(lat)
    static = StaticInputs(
        mask=mask, lat=lat, dem=dem,
        sin_lat=np.sin(rad), cos_lat=np.cos(rad), tan_lat=np.tan(rad),
        rso_factor=0.75 + 2e-5 * dem,
        psychro_alt=((293 - 0.0065 * dem) / 293) ** 5.26,
        factor_canopy=g(0.0, 1.0), factor_soil=g(0.0, 1.0), factor_water=g(0.0, 1.0),
        albedo_canopy=0.23, albedo_soil=0.15, albedo_water=0.05,
        pd_=-0.409, av_solar_const=1370.0, stef_bolt=4.903e-3, press0=101.3,
        mj_to_j=1e6, pi=np.pi,
    )

    def maybe_nan(a):
        if nan_frac:
            a = a.copy()
            a[rng.random(shape) < nan_frac] = np.nan
        return a

    tmin = g(-10.0, 15.0)
    tmax = tmin + g(1.0, 15.0)
    flags = KernelFlags(method=method, radiation_mode=radiation, use_tavg=use_tavg,
                        raw_meteo=False)
    step = StepInputs(
        calendar_day=day, flags=flags,
        tavg=maybe_nan((tmin + tmax) / 2), tmin=maybe_nan(tmin), tmax=maybe_nan(tmax),
        wind=maybe_nan(g(0.1, 10.0)), eact=maybe_nan(g(0.2, 3.0)), esat=maybe_nan(g(0.5, 5.0)),
        rg=maybe_nan(g(1e6, 3e7)),
        rn_given=maybe_nan(g(-5e6, 0.0)) if radiation == RADIATION_GLOFAS else None,
    )
    return static, step


def _run_concurrently(static, step):
    results = [None] * N_THREADS
    errors = []
    barrier = threading.Barrier(N_THREADS, timeout=TIMEOUT_S)

    def worker(i):
        try:
            barrier.wait()
            results[i] = numba_backend.compute_et(static, step)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(N_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(TIMEOUT_S)
    if any(t.is_alive() for t in threads):
        pytest.fail("Deadlock: concurrent compute_et calls did not finish within %d s" % TIMEOUT_S)
    assert not errors, errors
    return results


# Feature: numba-performance-parallelization, Property 4: Concurrent kernel invocation matches sequential
# Validates: Requirements 5.7
@settings(max_examples=100, deadline=None, suppress_health_check=list(HealthCheck))
@given(scenarios())
def test_concurrent_matches_sequential(scenario):
    static, step = build_inputs(*scenario)
    expected = numba_backend.compute_et(static, step)
    for out in _run_concurrently(static, step):
        for got, ref in zip(out, expected):
            np.testing.assert_array_equal(np.isnan(got), np.isnan(ref))
            np.testing.assert_allclose(got, ref, rtol=RTOL, atol=0, equal_nan=True)
