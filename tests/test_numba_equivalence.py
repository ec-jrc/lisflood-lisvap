"""Property tests: the Numba backend matches the NumPy backend.

Inputs are built directly from synthetic arrays (no model, no settings). ``operators.scalar`` and
``operators.cover`` (used by the NumPy backend) read ``MaskMapMetadata.instance()``, so every
example patches it with a mask matching the generated grid.
"""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

pytest.importorskip("numba")

from lisvap.kernels import inputs as ki  # noqa: E402
from lisvap.kernels import numba_backend, numpy_backend  # noqa: E402
from lisvap.utils import MaskMapMetadata, operators as ops  # noqa: E402
from lisvap.utils.perf import compare_arrays  # noqa: E402

F32 = np.float32

# Values at and next to the asin/acos/sqrt domain boundaries (float32, as meteo files are).
_BOUNDARY = np.array(
    [v for b in (-1.0, 0.0, 1.0) for v in (b, np.nextafter(F32(b), F32(-np.inf)),
                                           np.nextafter(F32(b), F32(np.inf)))], dtype=F32)


@contextmanager
def _mask_singleton(mask):
    """Make ``MaskMapMetadata.instance()`` return a maskmap equal to ``mask`` (True = masked)."""
    maskmap = np.ma.array(np.zeros(mask.shape), mask=mask.copy())
    fake = SimpleNamespace(get_maskmap=lambda: maskmap)
    with mock.patch.object(MaskMapMetadata, 'instance', staticmethod(lambda: fake)):
        yield


def _f64(a, mask):
    """float32 input promoted to float64, NaN in masked cells (as the readers deliver it)."""
    out = np.ascontiguousarray(np.asarray(a, dtype=F32), dtype=np.float64)
    out[mask] = np.nan
    return out


def _uniform(rng, shape, lo, hi, boundary_frac):
    """float32 values in [lo, hi]; a fraction of cells replaced by boundary values (if in range)."""
    a = rng.uniform(lo, hi, size=shape).astype(F32)
    pick = rng.random(shape) < boundary_frac
    b = rng.choice(_BOUNDARY, size=shape)
    ok = pick & (b >= lo) & (b <= hi)
    a[ok] = b[ok]
    return a


def _latitudes(rng, shape, day, boundary_frac):
    """Latitudes in [-90, 90] incl. endpoints, boundary values and the polar-circle limit."""
    lat = rng.uniform(-90.0, 90.0, size=shape).astype(F32)
    kind = rng.integers(0, 4, size=shape)
    declin = abs(-23.45 * np.cos(np.deg2rad(360.0 * (day + 10) / 365.0)))
    sign = np.where(rng.random(shape) < 0.5, -1.0, 1.0)
    polar = (sign * (90.0 - declin)).astype(F32)
    polar = np.nextafter(polar, rng.choice(np.array([-np.inf, np.inf], dtype=F32), size=shape))
    ends = np.where(rng.random(shape) < 0.5, F32(-90.0), F32(90.0))
    lat = np.where((kind == 0) & (rng.random(shape) < boundary_frac * 2), ends, lat)
    lat = np.where((kind == 1) & (rng.random(shape) < boundary_frac * 2), polar, lat)
    lat = np.where((kind == 2) & (rng.random(shape) < boundary_frac * 2), rng.choice(_BOUNDARY, size=shape), lat)
    return np.clip(lat, F32(-90.0), F32(90.0)).astype(F32)


@st.composite
def scenarios(draw):
    ny = draw(st.integers(1, 40))
    nx = draw(st.integers(1, 40))
    seed = draw(st.integers(0, 2 ** 32 - 1))
    mask_density = draw(st.sampled_from([0.0, 0.1, 0.5, 1.0]))
    return dict(
        ny=ny, nx=nx, seed=seed, mask_density=mask_density,
        day=draw(st.integers(1, 366)),
        boundary_frac=draw(st.sampled_from([0.0, 0.1, 0.5])),
        method=draw(st.sampled_from([ki.METHOD_PENMAN_MONTEITH, ki.METHOD_HARGREAVES])),
        radiation=draw(st.sampled_from([ki.RADIATION_EFAS, ki.RADIATION_GLOFAS, ki.RADIATION_CORDEX])),
        humidity=draw(st.sampled_from([ki.HUMIDITY_TDEW, ki.HUMIDITY_RELH, ki.HUMIDITY_EACT])),
        wind_mode=draw(st.sampled_from([ki.WIND_DIRECT, ki.WIND_UV])),
        use_tavg=draw(st.booleans()),
    )


def _build(sc):
    """Return (mask, static, step_raw, step_final) from a scenario description."""
    rng = np.random.default_rng(sc['seed'])
    shape = (sc['ny'], sc['nx'])
    bf = sc['boundary_frac']
    mask = rng.random(shape) < sc['mask_density']

    lat = _f64(_latitudes(rng, shape, sc['day'], bf), mask)
    dem = _f64(_uniform(rng, shape, -100.0, 4000.0, bf), mask)
    with np.errstate(all='ignore'):
        sin_lat, cos_lat, tan_lat = ops.sin(lat), ops.cos(lat), ops.tan(lat)
        static = ki.StaticInputs(
            mask=mask, lat=lat, dem=dem, sin_lat=sin_lat, cos_lat=cos_lat, tan_lat=tan_lat,
            rso_factor=0.75 + (2 * 10 ** -5 * dem),
            psychro_alt=((293 - 0.0065 * dem) / 293) ** 5.26,
            factor_canopy=_f64(_uniform(rng, shape, 100.0, 3000.0, 0.0), mask),
            factor_soil=_f64(_uniform(rng, shape, 100.0, 3000.0, 0.0), mask),
            factor_water=_f64(_uniform(rng, shape, 100.0, 3000.0, 0.0), mask),
            albedo_canopy=float(rng.uniform(0.0, 0.5)),
            albedo_soil=float(rng.uniform(0.0, 0.5)),
            albedo_water=float(rng.uniform(0.0, 0.2)),
            pd_=-0.83, av_solar_const=1370.0, stef_bolt=4.903e-3, press0=1013.0,
            mj_to_j=1e6, pi=3.14159265358979323846,
        )

    def g(lo, hi, frac=bf):
        return _f64(_uniform(rng, shape, lo, hi, frac), mask)

    flags_kw = dict(method=sc['method'], radiation_mode=sc['radiation'], use_tavg=sc['use_tavg'],
                    humidity_mode=sc['humidity'], wind_mode=sc['wind_mode'])
    day = sc['day']
    tavg = g(-40.0, 45.0)

    if sc['method'] == ki.METHOD_HARGREAVES:
        flags = ki.KernelFlags(**flags_kw)
        tmin = tavg - _f64(_uniform(rng, shape, -2.0, 20.0, bf), mask)
        tmax = tavg + _f64(_uniform(rng, shape, -2.0, 20.0, bf), mask)
        step = ki.StepInputs(calendar_day=day, flags=flags, tavg=tavg, tmin=tmin, tmax=tmax)
        return mask, static, step, step

    if sc['radiation'] == ki.RADIATION_CORDEX:
        flags_kw['humidity_mode'] = ki.HUMIDITY_CORDEX
    tmin = tavg - g(-2.0, 20.0)
    tmax = tavg + g(-2.0, 20.0)
    rg = g(0.0, 4e7)
    rn_given = g(-2e7, 2e7) if sc['radiation'] == ki.RADIATION_GLOFAS else None

    kw = dict(calendar_day=day, tavg=tavg, tmin=tmin, tmax=tmax, rg=rg, rn_given=rn_given)
    uv = sc['wind_mode'] == ki.WIND_UV
    wind = wind_u = wind_v = None
    if uv:
        wind_u, wind_v = g(-30.0, 30.0), g(-30.0, 30.0)
    else:
        wind = g(0.0, 40.0)
    raw_extra = dict(wind=wind, wind_u=wind_u, wind_v=wind_v)

    hum = flags_kw['humidity_mode']
    with np.errstate(all='ignore'):
        esat = 6.10588 * np.exp((17.32491 * tavg) / (tavg + 238.102))
        tdew = relh = eact_in = psurf = qair = None
        if hum == ki.HUMIDITY_TDEW:
            tdew = g(-50.0, 40.0)
            eact = 6.10588 * np.exp((17.32491 * tdew) / (tdew + 238.102))
        elif hum == ki.HUMIDITY_RELH:
            relh = g(0.0, 110.0)
            eact = (relh / 100) * esat
        elif hum == ki.HUMIDITY_EACT:
            eact_in = g(-1.0, 70.0, max(bf, 0.1))
            eact = eact_in
        else:
            psurf, qair = g(50.0, 110.0), g(0.0, 1.0)
            eact = (psurf * qair) / 62.2
        raw_extra.update(tdew=tdew, relh=relh, eact=eact_in, psurf=psurf, qair=qair)
        # Final meteo as readmeteo delivers it to the NumPy backend.
        if uv:
            wind_final = ops.sqrt(ops.sqr(wind_v) + ops.sqr(wind_u)) * 0.749
        else:
            wind_final = wind * 0.749

    step_raw = ki.StepInputs(flags=ki.KernelFlags(raw_meteo=True, **flags_kw), **kw, **raw_extra)
    step_final = ki.StepInputs(flags=ki.KernelFlags(raw_meteo=False, **flags_kw), **kw,
                               wind=wind_final, eact=eact, esat=esat)
    return mask, static, step_raw, step_final


def _snapshot(obj):
    return {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in vars(obj).items()
            if k != 'flags'}


def _unchanged(before, obj):
    for k, v in before.items():
        now = getattr(obj, k)
        if isinstance(v, np.ndarray):
            assert np.array_equal(v, now, equal_nan=True), "input %s was modified" % k
        else:
            assert v == now


# Feature: numba-performance-parallelization, Property 1: Backend equivalence
# **Validates: Requirements 3.3, 3.4, 3.5, 4.1, 4.2, 4.3, 4.5, 4.9**
@settings(max_examples=150, deadline=None, suppress_health_check=list(HealthCheck))
@given(sc=scenarios())
def test_backend_equivalence(sc):
    mask, static, step_raw, step_final = _build(sc)
    before_static, before_raw = _snapshot(static), _snapshot(step_raw)

    with np.errstate(all='ignore'), _mask_singleton(mask):
        ref = numpy_backend.compute_et(static, step_final)
    with np.errstate(all='ignore'):
        got = numba_backend.compute_et(static, step_raw)

    for name, r, t in zip(('ETRef', 'ESRef', 'EWRef'), ref, got):
        r, t = np.asarray(r), np.asarray(t)
        assert t.shape == mask.shape and t.dtype == np.float64
        # masked cells are NaN in the output
        assert np.all(np.isnan(t[mask])), "%s: masked cells not NaN" % name
        mismatch = compare_arrays(name, r, t)
        assert mismatch is None, "%s differs in %d cell(s) for %r" % (name, mismatch.count, sc)

    # the Numba backend never modifies its inputs (masked cells included)
    _unchanged(before_static, static)
    _unchanged(before_raw, step_raw)


def _as_bytes(a):
    """Raw bytes of a float64 array: distinguishes NaN payloads/positions and -0.0 from 0.0."""
    return np.ascontiguousarray(a, dtype=np.float64).view(np.uint64).tobytes()


# Feature: numba-performance-parallelization, Property 3: Thread-count invariance
# **Validates: Requirements 3.6, 4.7, 5.3**
@settings(max_examples=100, deadline=None, suppress_health_check=list(HealthCheck))
@given(sc=scenarios())
def test_thread_count_invariance(sc):
    mask, static, step_raw, _ = _build(sc)
    previous = numba_backend._NUM_THREADS
    results = {}
    try:
        for n in (1, 2, 4, 8):
            numba_backend.configure_threads(n)
            with np.errstate(all='ignore'):
                out = numba_backend.compute_et(static, step_raw)
            results[n] = tuple(_as_bytes(o) for o in out)
    finally:
        numba_backend.configure_threads(previous if previous else 1)

    base = results[1]
    for n in (2, 4, 8):
        for name, b1, bn in zip(('ETRef', 'ESRef', 'EWRef'), base, results[n]):
            assert b1 == bn, "%s differs between 1 and %d threads for %r" % (name, n, sc)
