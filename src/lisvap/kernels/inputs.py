"""Kernel inputs: ``KernelFlags``, ``StaticInputs`` and ``StepInputs``, plus their builders.

The builders read Singletons (``LisSettings``, ``MaskMapMetadata``) and model attributes, so they
must be called on the main thread only. The objects they return hold only float64 C-contiguous
arrays (NaN in missing cells), a bool mask, and plain Python scalars/ints, so backends and
kernels never need to touch a Singleton.
"""
from dataclasses import dataclass
from typing import Optional

import numpy as np

from ..utils import LisSettings, MaskMapMetadata
from ..utils.operators import cos, sin, tan

# --- integer codes for KernelFlags ---------------------------------------------------------
METHOD_PENMAN_MONTEITH = 0
METHOD_HARGREAVES = 1

RADIATION_EFAS = 0      # Rgd given, net radiation computed
RADIATION_GLOFAS = 1    # Rgd and net long-wave Rnl given
RADIATION_CORDEX = 2    # Rds given, net radiation computed

HUMIDITY_TDEW = 0
HUMIDITY_RELH = 1
HUMIDITY_EACT = 2
HUMIDITY_CORDEX = 3     # EAct = Psurf * Qair / 62.2

WIND_DIRECT = 0
WIND_UV = 1


@dataclass(frozen=True)
class KernelFlags:
    """Loop-invariant mode switches, as small integers/bools (kernel friendly)."""
    method: int = METHOD_PENMAN_MONTEITH
    radiation_mode: int = RADIATION_EFAS
    use_tavg: bool = False
    humidity_mode: int = HUMIDITY_EACT
    wind_mode: int = WIND_DIRECT
    # True: the step carries raw meteo (TAvg, Tdew/RelH/EAct or Psurf/Qair, Wind or WindU/WindV at
    # 10 m) and the backend derives ESat, EAct and the 2 m wind itself (Numba path).
    # False: ``esat``, ``eact`` and ``wind`` are already final (NumPy path).
    raw_meteo: bool = False


@dataclass(frozen=True)
class StaticInputs:
    """Inputs that do not change between time steps; built once per run."""
    mask: np.ndarray                 # bool, True = outside the model domain
    lat: np.ndarray
    dem: np.ndarray
    sin_lat: np.ndarray              # operators.sin(Lat), 16-decimal rounding included
    cos_lat: np.ndarray
    tan_lat: np.ndarray
    rso_factor: np.ndarray           # 0.75 + 2e-5 * Dem
    psychro_alt: np.ndarray          # ((293 - 0.0065 * Dem) / 293) ** 5.26
    factor_canopy: np.ndarray
    factor_soil: np.ndarray
    factor_water: np.ndarray
    albedo_canopy: float
    albedo_soil: float
    albedo_water: float
    pd_: float
    av_solar_const: float
    stef_bolt: float
    press0: float
    mj_to_j: float
    pi: float


@dataclass(frozen=True)
class StepInputs:
    """Inputs of one time step; built every step. Unused fields are None."""
    calendar_day: int
    flags: KernelFlags
    tavg: np.ndarray
    tmin: Optional[np.ndarray] = None
    tmax: Optional[np.ndarray] = None
    wind: Optional[np.ndarray] = None
    wind_u: Optional[np.ndarray] = None
    wind_v: Optional[np.ndarray] = None
    tdew: Optional[np.ndarray] = None
    relh: Optional[np.ndarray] = None
    eact: Optional[np.ndarray] = None
    esat: Optional[np.ndarray] = None
    psurf: Optional[np.ndarray] = None
    qair: Optional[np.ndarray] = None
    rg: Optional[np.ndarray] = None          # Rgd (EFAS, GLOFAS) or Rds (CORDEX)
    rn_given: Optional[np.ndarray] = None    # GLOFAS Rnl (sign already as used by the model)


# --- helpers ---------------------------------------------------------------------------------

def as_float64_grid(a, shape=None, name="array"):
    """C-contiguous float64 array; masked arrays are filled with NaN; scalars are broadcast to ``shape``."""
    if np.ma.isMaskedArray(a):
        a = np.ma.filled(a.astype(np.float64), np.nan)
    if shape is not None and np.ndim(a) == 0:
        # np.ascontiguousarray would turn a 0-d input into shape (1,), so broadcast first.
        return np.full(shape, float(a), dtype=np.float64)
    arr = np.ascontiguousarray(a, dtype=np.float64)
    if shape is not None and arr.shape != tuple(shape):
        raise ValueError("%s has shape %s, expected %s" % (name, arr.shape, tuple(shape)))
    return arr


def _optional_grid(a, shape, name):
    return None if a is None else as_float64_grid(a, shape, name)


def _as_scalar(a, name):
    arr = np.asarray(np.ma.filled(a, np.nan) if np.ma.isMaskedArray(a) else a, dtype=np.float64)
    if arr.ndim != 0:
        raise ValueError("%s must be a scalar constant, got an array of shape %s" % (name, arr.shape))
    return float(arr)


def build_flags(settings=None, raw_meteo=False) -> KernelFlags:
    """Translate LISVAP options into KernelFlags. Main thread only."""
    settings = settings or LisSettings.instance()
    opt = settings.get_option
    if opt('GLOFAS'):
        radiation = RADIATION_GLOFAS
    elif opt('CORDEX'):
        radiation = RADIATION_CORDEX
    else:
        radiation = RADIATION_EFAS
    if opt('CORDEX'):
        humidity = HUMIDITY_CORDEX
    elif opt('useTDewMaps'):
        humidity = HUMIDITY_TDEW
    elif opt('useRelHumidityMaps'):
        humidity = HUMIDITY_RELH
    else:
        humidity = HUMIDITY_EACT
    return KernelFlags(
        method=METHOD_HARGREAVES if opt('useHargreaves') else METHOD_PENMAN_MONTEITH,
        radiation_mode=radiation,
        use_tavg=bool(opt('useTAvg')),
        humidity_mode=humidity,
        wind_mode=WIND_UV if opt('useWindUVMaps') else WIND_DIRECT,
        raw_meteo=bool(raw_meteo),
    )


def build_static_inputs(model) -> StaticInputs:
    """Build the per-run static inputs from the initialised model. Main thread only.

    Reads ``MaskMapMetadata.instance()`` exactly once; the mask is kept in the result.
    """
    maskmap = MaskMapMetadata.instance().get_maskmap()
    shape = maskmap.shape
    mask = np.ascontiguousarray(np.ma.getmaskarray(maskmap), dtype=np.bool_)

    lat = as_float64_grid(model.Lat, shape, 'Lat')
    dem = as_float64_grid(model.Dem, shape, 'Dem')
    # Same expressions (and operator semantics) as lisvapdynamic.py / net_absorbed_radiation.
    rso_factor = 0.75 + (2 * 10 ** -5 * dem)
    psychro_alt = ((293 - 0.0065 * dem) / 293) ** 5.26

    return StaticInputs(
        mask=mask,
        lat=lat,
        dem=dem,
        sin_lat=as_float64_grid(sin(lat), shape, 'sin_lat'),
        cos_lat=as_float64_grid(cos(lat), shape, 'cos_lat'),
        tan_lat=as_float64_grid(tan(lat), shape, 'tan_lat'),
        rso_factor=as_float64_grid(rso_factor, shape, 'rso_factor'),
        psychro_alt=as_float64_grid(psychro_alt, shape, 'psychro_alt'),
        factor_canopy=as_float64_grid(model.FactorCanopy, shape, 'FactorCanopy'),
        factor_soil=as_float64_grid(model.FactorSoil, shape, 'FactorSoil'),
        factor_water=as_float64_grid(model.FactorWater, shape, 'FactorWater'),
        albedo_canopy=_as_scalar(model.AlbedoCanopy, 'AlbedoCanopy'),
        albedo_soil=_as_scalar(model.AlbedoSoil, 'AlbedoSoil'),
        albedo_water=_as_scalar(model.AlbedoWater, 'AlbedoWater'),
        pd_=_as_scalar(model.PD, 'PD'),
        av_solar_const=_as_scalar(model.AvSolarConst, 'AvSolarConst'),
        stef_bolt=_as_scalar(model.StefBolt, 'StefBolt'),
        press0=_as_scalar(model.Press0, 'Press0'),
        mj_to_j=_as_scalar(model.MJtoJ, 'MJtoJ'),
        pi=_as_scalar(model.Pi, 'Pi'),
    )


def build_step_inputs(model, static: StaticInputs, flags: KernelFlags) -> StepInputs:
    """Build the inputs of the current step from model attributes. Main thread only.

    Does not read any Singleton. Only the fields needed by ``flags`` are converted.
    """
    shape = static.mask.shape

    def grid(attr):
        return _optional_grid(getattr(model, attr, None), shape, attr)

    hargreaves = flags.method == METHOD_HARGREAVES
    if hargreaves:
        return StepInputs(
            calendar_day=int(model.calendar_day), flags=flags,
            tavg=as_float64_grid(model.TAvg, shape, 'TAvg'),
            tmin=grid('TMin'), tmax=grid('TMax'),
        )

    rg = None
    if flags.radiation_mode == RADIATION_CORDEX:
        rg = grid('Rds')
    elif flags.radiation_mode in (RADIATION_EFAS, RADIATION_GLOFAS):
        rg = grid('Rgd')
    rn_given = grid('Rnl') if flags.radiation_mode == RADIATION_GLOFAS else None

    uv = flags.wind_mode == WIND_UV
    if flags.raw_meteo:
        # Raw meteo: the kernel derives ESat/EAct/Wind; pass only the inputs of the selected mode.
        h = flags.humidity_mode
        return StepInputs(
            calendar_day=int(model.calendar_day), flags=flags,
            tavg=as_float64_grid(model.TAvg, shape, 'TAvg'),
            tmin=grid('TMin'), tmax=grid('TMax'),
            wind=None if uv else grid('Wind'),
            wind_u=grid('WindU') if uv else None,
            wind_v=grid('WindV') if uv else None,
            tdew=grid('Tdew') if h == HUMIDITY_TDEW else None,
            relh=grid('RelH') if h == HUMIDITY_RELH else None,
            eact=grid('EAct') if h == HUMIDITY_EACT else None,
            psurf=grid('Psurf') if h == HUMIDITY_CORDEX else None,
            qair=grid('Qair') if h == HUMIDITY_CORDEX else None,
            rg=rg, rn_given=rn_given,
        )

    # Final meteo (NumPy path): ESat, EAct and the 2 m Wind are already computed by readmeteo.
    return StepInputs(
        calendar_day=int(model.calendar_day), flags=flags,
        tavg=as_float64_grid(model.TAvg, shape, 'TAvg'),
        tmin=grid('TMin'), tmax=grid('TMax'),
        wind=grid('Wind'),
        eact=grid('EAct'), esat=grid('ESat'),
        rg=rg, rn_given=rn_given,
    )
