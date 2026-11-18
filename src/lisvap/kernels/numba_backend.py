"""Numba backend: scalar helpers (and, later, parallel kernels).

The helpers reproduce the semantics of ``lisvap.utils.operators`` for one
float64 scalar. No fastmath is used so results match the NumPy backend.
"""
import numpy as np
from numba import njit

_TWO_PI = 2.0 * np.pi


@njit(cache=True)
def round16(x):
    """Round to 16 decimals (same as np.round(x, decimals=16))."""
    return np.rint(x * 1e16) / 1e16


@njit(cache=True)
def sin_deg(a):
    return np.sin(np.deg2rad(round16(a)))


@njit(cache=True)
def cos_deg(a):
    return np.cos(np.deg2rad(round16(a)))


@njit(cache=True)
def tan_deg(a):
    return np.tan(np.deg2rad(round16(a)))


@njit(cache=True)
def asin_deg(x):
    """Arcsin in degrees: NaN outside [-1, 1], positive angle (+2*pi if negative)."""
    if x < -1.0 or x > 1.0:
        return np.nan
    rad = np.arcsin(x)
    if rad < 0.0:
        rad += _TWO_PI
    return round16(np.rad2deg(rad))


@njit(cache=True)
def acos_deg(x):
    """Arccos in degrees: NaN outside [-1, 1], positive angle (+2*pi if negative)."""
    if x < -1.0 or x > 1.0:
        return np.nan
    rad = np.arccos(x)
    if rad < 0.0:
        rad += _TWO_PI
    return round16(np.rad2deg(rad))


@njit(cache=True)
def sqrt_r16(x):
    """Square root rounded to 16 decimals; NaN for negative input."""
    if x < 0.0:
        return np.nan
    return round16(np.sqrt(x))


@njit(cache=True)
def cover0(x):
    """Replace NaN with 0.0."""
    if np.isnan(x):
        return 0.0
    return x


# =============================================================================================
# Fused per-cell kernels
#
# Rules: scalar locals only inside the loops; no Singleton access; each output cell is written
# by the thread that owns its row. ``error_model='numpy'`` gives IEEE semantics for division by
# zero (inf/NaN, as NumPy does) instead of raising ZeroDivisionError. No fastmath.
# =============================================================================================
import threading

from numba import prange

import numba

# Integer codes (must match kernels/inputs.py)
_RAD_EFAS = 0
_RAD_GLOFAS = 1
_RAD_CORDEX = 2
_HUM_TDEW = 0
_HUM_RELH = 1
_HUM_EACT = 2
_HUM_CORDEX = 3
_WIND_DIRECT = 0
_WIND_UV = 1

# Final-meteo (NumPy-path style) inputs: ESat/EAct/Wind already derived by the caller.
_RAW = 0
_FINAL = 1

_NUMBA_CACHE_ERROR_MODEL = 'numpy'


class LisvapKernelError(RuntimeError):
    """A compiled kernel failed to compile or execute. The message names the failing kernel."""

    def __init__(self, kernel_name, cause):
        self.kernel_name = kernel_name
        self.cause = cause
        super().__init__("%s failed: %s: %s" % (kernel_name, type(cause).__name__, cause))


@njit(cache=True, error_model='numpy')
def _max0(x):
    """np.maximum(x, 0.0): NaN propagates."""
    if np.isnan(x):
        return np.nan
    if x > 0.0:
        return x
    return 0.0


@njit(cache=True, error_model='numpy')
def _angot_cell(sin_lat, cos_lat, tan_lat, sin_pd, sin_d, cos_d, tan_d, pi, solar_constant):
    """Angot radiation [J/m2/d] for one cell (mirrors LisvapModelDyn.angot_radiation)."""
    bld = ((-sin_pd) + sin_d * sin_lat) / (cos_d * cos_lat)
    asin_bld = asin_deg(bld)
    if bld < 0.0:
        tmp2 = asin_bld - 360.0
    else:
        tmp2 = asin_bld
    abs_bld = abs(bld)
    if abs_bld > 1.0:
        day_length = 24.0
    else:
        day_length = 12.0 + (24.0 / 180.0) * tmp2
    day_length = cover0(day_length)
    if abs_bld > 1.0:
        ish = 3600.0 * (day_length * sin_d * sin_lat)
    else:
        t = tan_d * tan_lat
        ish = 3600.0 * (day_length * sin_d * sin_lat
                        + (24.0 / pi) * cos_d * cos_lat * sqrt_r16(1.0 - t * t))
    # maximum(ish, 0) then cover(0): negative and NaN become 0
    if not ish > 0.0:
        ish = 0.0
    return ish * solar_constant


@njit(parallel=True, cache=True, error_model='numpy')
def pm_kernel(mask, tavg, tmin, tmax, wind, wind_u, wind_v, tdew, relh, eact, esat, psurf, qair,
              rg_arr, rn_given,
              sin_lat, cos_lat, tan_lat, rso_factor, psychro_alt,
              factor_canopy, factor_soil, factor_water,
              albedo_canopy, albedo_soil, albedo_water, stef_bolt, press0, mj_to_j, pi,
              sin_pd, sin_d, cos_d, tan_d, solar_constant,
              radiation_mode, use_tavg, humidity_mode, wind_mode, meteo_kind,
              out_et, out_es, out_ew):
    """Fused Penman-Monteith kernel. Writes ETRef, ESRef, EWRef (NaN in masked cells)."""
    ny, nx = mask.shape
    for i in prange(ny):
        for j in range(nx):
            if mask[i, j]:
                out_et[i, j] = np.nan
                out_es[i, j] = np.nan
                out_ew[i, j] = np.nan
                continue

            ta = tavg[i, j]

            # ---- vapour pressures and wind -------------------------------------------------
            if meteo_kind == _FINAL:
                es = esat[i, j]
                ea = eact[i, j]
                w = wind[i, j]
            else:
                es = 6.10588 * np.exp((17.32491 * ta) / (ta + 238.102))
                if humidity_mode == _HUM_CORDEX:
                    ea = (psurf[i, j] * qair[i, j]) / 62.2
                elif humidity_mode == _HUM_TDEW:
                    td = tdew[i, j]
                    ea = 6.10588 * np.exp((17.32491 * td) / (td + 238.102))
                elif humidity_mode == _HUM_RELH:
                    ea = (relh[i, j] / 100) * es
                else:
                    ea = eact[i, j]
                if wind_mode == _WIND_UV:
                    wv = wind_v[i, j]
                    wu = wind_u[i, j]
                    w = sqrt_r16(wv * wv + wu * wu) * 0.749
                else:
                    w = wind[i, j] * 0.749

            # ---- evaporative demand --------------------------------------------------------
            if use_tavg:
                delta_t = 0.0
            else:
                delta_t = _max0(tmax[i, j] - tmin[i, j])
            bu = max_prop(0.54 + 0.35 * ((delta_t - 12) / 4), 0.54)
            vpd = _max0(es - ea)
            ea_can = 0.26 * vpd * (factor_canopy[i, j] + bu * w)
            ea_soil = 0.26 * vpd * (factor_soil[i, j] + bu * w)
            ea_wat = 0.26 * vpd * (factor_water[i, j] + bu * w)

            lat_heat = 2.501 - 0.002361 * ta

            # ---- radiation -----------------------------------------------------------------
            rg = rg_arr[i, j]
            if radiation_mode == _RAD_GLOFAS:
                rn = rn_given[i, j]
            else:
                angot = _angot_cell(sin_lat[i, j], cos_lat[i, j], tan_lat[i, j],
                                    sin_pd, sin_d, cos_d, tan_d, pi, solar_constant)
                em_net = 0.56 - 0.079 * sqrt_r16(ea)
                rso = angot * rso_factor[i, j]
                trans = cover0(rg / rso)
                adj_cc = 1.8 * trans - 0.35
                if adj_cc < 0.0:
                    adj_cc = 0.05
                if adj_cc > 1.0:
                    adj_cc = 1
                rn = stef_bolt * ((ta + 273) ** 4.0) * em_net * adj_cc

            psychro = 0.00163 * (press0 / lat_heat) * psychro_alt[i, j]
            delta = (238.102 * 17.32491 * es) / ((ta + 238.102) ** 2)

            rna_can = _max0(((1 - albedo_canopy) * rg - rn) / (mj_to_j * lat_heat))
            rna_soil = _max0(((1 - albedo_soil) * rg - rn) / (mj_to_j * lat_heat))
            rna_wat = _max0(((1 - albedo_water) * rg - rn) / (mj_to_j * lat_heat))

            den = delta + psychro
            out_et[i, j] = ((delta * rna_can) + (psychro * ea_can)) / den
            out_es[i, j] = ((delta * rna_soil) + (psychro * ea_soil)) / den
            out_ew[i, j] = ((delta * rna_wat) + (psychro * ea_wat)) / den


@njit(cache=True, error_model='numpy')
def max_prop(a, b):
    """np.maximum(a, b) for scalars: NaN propagates."""
    if np.isnan(a) or np.isnan(b):
        return np.nan
    if a >= b:
        return a
    return b


@njit(parallel=True, cache=True, error_model='numpy')
def hargreaves_kernel(mask, tmin, tmax, sin_lat, cos_lat, tan_lat,
                      pi, sin_pd, sin_d, cos_d, tan_d, solar_constant,
                      out_et, out_es, out_ew):
    """Hargreaves kernel. ETRef is written to all three outputs (NaN in masked cells)."""
    ny, nx = mask.shape
    for i in prange(ny):
        for j in range(nx):
            if mask[i, j]:
                out_et[i, j] = np.nan
                out_es[i, j] = np.nan
                out_ew[i, j] = np.nan
                continue
            tx = tmax[i, j]
            tn = tmin[i, j]
            tmean = (tx + tn) / 2
            delta_t = _max0(tx - tn)
            ra = _angot_cell(sin_lat[i, j], cos_lat[i, j], tan_lat[i, j],
                             sin_pd, sin_d, cos_d, tan_d, pi, solar_constant)
            ra_mm = ra * 0.408 / 1e6
            et = 0.0023 * ra_mm * _max0(tmean + 17.8) * sqrt_r16(delta_t)
            out_et[i, j] = et
            out_es[i, j] = et
            out_ew[i, j] = et


@njit(parallel=True, cache=True)
def _probe_parallel(a):
    """Tiny parallel loop used to initialise the threading layer."""
    for i in prange(a.shape[0]):
        a[i] = i
    return a


# =============================================================================================
# Python wrapper
# =============================================================================================
_DUMMY = np.zeros((1, 1), dtype=np.float64)
_NUM_THREADS = None          # configured thread count (set_num_threads is thread-local in Numba)
_CALL_LOCK = threading.Lock()
_LAYER_LOCK = threading.Lock()
_LAYER_CHECKED = False
_SERIALISE_CALLS = True      # True until the threading layer is known to allow concurrent callers

# Threading layers that allow concurrent callers from several Python threads.
# 'workqueue' does not (concurrent parallel regions abort the process), so calls are serialised
# with a Python-side lock held outside the kernel.
_CONCURRENT_SAFE_LAYERS = ('tbb', 'omp')


def configure_threads(n):
    """Set the number of Numba threads (capped to the size of the launched pool).

    ``numba.set_num_threads`` is thread-local, so the value is also stored and re-applied in
    the calling thread before every kernel call. Returns the effective thread count.
    """
    global _NUM_THREADS
    n = int(n)
    if n < 1:
        raise ValueError("thread count must be >= 1, got %d" % n)
    n = min(n, numba.config.NUMBA_NUM_THREADS)
    numba.set_num_threads(n)
    _NUM_THREADS = n
    return n


def _check_threading_layer():
    """Run a tiny parallel loop once and decide whether concurrent callers need a lock."""
    global _LAYER_CHECKED, _SERIALISE_CALLS
    if _LAYER_CHECKED:
        return
    with _LAYER_LOCK:
        if _LAYER_CHECKED:
            return
        _probe_parallel(np.zeros(8, dtype=np.int64))
        try:
            layer = numba.threading_layer()
        except Exception:
            layer = 'unknown'
        _SERIALISE_CALLS = layer not in _CONCURRENT_SAFE_LAYERS
        _LAYER_CHECKED = True


def threading_layer_serialises():
    """True when calls are serialised by a Python-side lock (threading layer not concurrent-safe)."""
    _check_threading_layer()
    return _SERIALISE_CALLS


def _arr(a):
    return _DUMMY if a is None else a


def _day_scalars(static, calendar_day):
    """Day-dependent scalars, computed once per call on the calling (main) thread."""
    declin = -23.45 * cos_deg((360. * (calendar_day + 10)) / 365.)
    solar_constant = static.av_solar_const * (1 + (0.033 * cos_deg(360. * calendar_day / 365.)))
    return (float(sin_deg(static.pd_ / 180.)), float(sin_deg(declin)), float(cos_deg(declin)),
            float(tan_deg(declin)), float(solar_constant))


def _run(name, fn, args):
    """Call a kernel; wrap failures in LisvapKernelError. Touches no Singleton."""
    try:
        if _NUM_THREADS is not None:
            numba.set_num_threads(_NUM_THREADS)
        if threading_layer_serialises():
            with _CALL_LOCK:
                fn(*args)
        else:
            fn(*args)
    except LisvapKernelError:
        raise
    except Exception as exc:
        raise LisvapKernelError(name, exc) from exc


def compute_et(static, step):
    """Compute (ETRef, ESRef, EWRef) with the fused Numba kernels.

    ``static``/``step`` are the plain-data inputs from ``kernels.inputs``; no Singleton is read.
    """
    flags = step.flags
    shape = static.mask.shape
    out_et = np.empty(shape, dtype=np.float64)
    out_es = np.empty(shape, dtype=np.float64)
    out_ew = np.empty(shape, dtype=np.float64)

    sin_pd, sin_d, cos_d, tan_d, solar_constant = _day_scalars(static, step.calendar_day)

    if flags.method == 1:  # Hargreaves
        name = 'hargreaves_kernel'
        args = (static.mask, step.tmin, step.tmax, static.sin_lat, static.cos_lat, static.tan_lat,
                static.pi, sin_pd, sin_d, cos_d, tan_d, solar_constant,
                out_et, out_es, out_ew)
        _run(name, hargreaves_kernel, args)
        return out_et, out_es, out_ew

    name = 'pm_kernel'
    meteo_kind = _RAW if flags.raw_meteo else _FINAL
    use_tavg = bool(flags.use_tavg)
    args = (static.mask, step.tavg,
            _arr(step.tmin), _arr(step.tmax),
            _arr(step.wind), _arr(step.wind_u), _arr(step.wind_v),
            _arr(step.tdew), _arr(step.relh), _arr(step.eact), _arr(step.esat),
            _arr(step.psurf), _arr(step.qair),
            _arr(step.rg), _arr(step.rn_given),
            static.sin_lat, static.cos_lat, static.tan_lat, static.rso_factor, static.psychro_alt,
            static.factor_canopy, static.factor_soil, static.factor_water,
            static.albedo_canopy, static.albedo_soil, static.albedo_water,
            static.stef_bolt, static.press0, static.mj_to_j, static.pi,
            sin_pd, sin_d, cos_d, tan_d, solar_constant,
            int(flags.radiation_mode), use_tavg, int(flags.humidity_mode), int(flags.wind_mode),
            int(meteo_kind),
            out_et, out_es, out_ew)
    _run(name, pm_kernel, args)
    return out_et, out_es, out_ew
