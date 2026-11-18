"""NumPy backend: the reference Penman-Monteith / Hargreaves computation behind ``compute_et``.

The expressions are the ones used by ``LisvapModelDyn`` (``lisvapdynamic.py``), including the
PCRaster-like semantics of ``utils.operators``, but they read only ``StaticInputs`` and
``StepInputs``. This backend works on final meteo (``flags.raw_meteo`` False): ``step.esat``,
``step.eact`` and ``step.wind`` are already computed by ``readmeteo``.

Note: ``operators.scalar`` / ``operators.cover`` read ``MaskMapMetadata``; this is kept on purpose
to stay identical to the previous behaviour, so call from the main thread only.
"""
import numpy as np

from .inputs import (
    METHOD_HARGREAVES,
    RADIATION_GLOFAS,
    StaticInputs,
    StepInputs,
)
from ..utils.operators import maximum, cos, sin, ifthenelse, asin, scalar, cover, tan, sqr, sqrt, abs


def latent_heat_vaporization(tavg, use_fao_formula=True):
    """Latent heat of vaporization [MJ/kg]; ``tavg`` in Celsius."""
    if use_fao_formula:
        # https://www.fao.org/3/X0490E/x0490e0k.htm  Reference: Harrison (1963)
        return 2.501 - 0.002361 * tavg
    # source: STOWA 2010-37 p.9 eq 5.
    return 2.501 - 0.002375 * tavg


def _int_solar_height_main(static, day_length, declin):
    """Integral of solar height [s] over the day."""
    return 3600. * (day_length * sin(declin) * static.sin_lat
                    + (24. / static.pi) * cos(declin) * static.cos_lat
                    * sqrt(1 - sqr(tan(declin) * static.tan_lat)))


def _int_solar_height_north_pole(static, day_length, declin):
    """Integral of solar height [s] over the day at the north pole during summer solstice."""
    return 3600. * (day_length * sin(declin) * static.sin_lat)


def angot_radiation(static: StaticInputs, calendar_day: int):
    """Daily extra-terrestrial radiation (Angot) [J/m2/d]."""
    # solar declination [degrees]
    declin = -23.45 * cos((360. * (calendar_day + 10)) / 365.)
    # solar constant at top of the atmosphere [J/m2/s]
    solar_constant = static.av_solar_const * (1 + (0.033 * cos(360. * calendar_day / 365.)))
    bld = ((-sin(static.pd_ / 180.)) + sin(declin) * static.sin_lat) / (cos(declin) * static.cos_lat)
    asin_bld = asin(bld)
    tmp2 = ifthenelse(bld < 0, asin_bld - 360., asin_bld)
    abs_bld = abs(bld)
    # daylength [hour]; abs(bld) > 1. corrects the day length at higher altitudes to 24h
    day_length = ifthenelse(abs_bld > 1., scalar(24.), 12. + (24. / 180.) * tmp2)
    # Daylength equation can produce MV at high latitudes, set day length to 0 in that case
    day_length = cover(day_length, mv=0.0)
    # integral of solar height [s] over the day
    int_solar_height = ifthenelse(abs_bld > 1.,
                                  _int_solar_height_north_pole(static, day_length, declin),
                                  _int_solar_height_main(static, day_length, declin))
    # Integral of solar height cannot be negative, so truncate at 0
    int_solar_height = maximum(int_solar_height, scalar(0.0))
    int_solar_height = cover(int_solar_height, mv=0.0)
    # daily extra-terrestrial radiation (Angot radiation) [J/m2/d]
    return int_solar_height * solar_constant


def net_absorbed_radiation(static: StaticInputs, eact, tavg, solar_radiation, radiation_angot):
    """Net long-wave radiation term RN (Maidment, 1993): Rnl = AdjCC * StefBolt * EmNet."""
    EmNet = (0.56 - 0.079 * sqrt(eact))
    Rso = radiation_angot * static.rso_factor
    TransAtm_Allen = solar_radiation / Rso
    TransAtm_Allen = cover(TransAtm_Allen, mv=0)
    AdjCC = 1.8 * TransAtm_Allen - 0.35
    AdjCC = ifthenelse(AdjCC < 0, 0.05, AdjCC)
    AdjCC = ifthenelse(AdjCC > 1, 1, AdjCC)
    return static.stef_bolt * ((tavg + 273) ** 4) * EmNet * AdjCC


def _penman_monteith(static: StaticInputs, step: StepInputs):
    flags = step.flags
    # difference between daily maximum and minimum temperature [deg C]
    DeltaT = 0
    if not flags.use_tavg:
        DeltaT = maximum(step.tmax - step.tmin, 0.0)
    # empirical constant in windspeed formula; if DeltaT is less than 12 degrees, BU=0.54
    BU = maximum(0.54 + 0.35 * ((DeltaT - 12) / 4), 0.54)

    # Vapour pressure deficit [mbar]
    VapPressDef = maximum(step.esat - step.eact, 0.0)

    # evaporative demand [mm/d]: canopy, bare soil, water surface
    EA = 0.26 * VapPressDef * (static.factor_canopy + BU * step.wind)
    EASoil = 0.26 * VapPressDef * (static.factor_soil + BU * step.wind)
    EAWater = 0.26 * VapPressDef * (static.factor_water + BU * step.wind)

    # It was decided to use only the FAO formula (JRC-5431)
    LatHeatVap = latent_heat_vaporization(step.tavg)

    RG = step.rg
    if flags.radiation_mode == RADIATION_GLOFAS:
        RN = step.rn_given
    else:
        radiation_angot = angot_radiation(static, step.calendar_day)
        RN = net_absorbed_radiation(static, step.eact, step.tavg, RG, radiation_angot)

    # psychrometric constant at sea level [mbar/deg C]
    Psychro0 = 0.00163 * (static.press0 / LatHeatVap)
    # Correction for altitude (FAO)
    Psychro = Psychro0 * static.psychro_alt

    # slope of saturated vapour pressure curve [mbar/deg C]
    Delta = (238.102 * 17.32491 * step.esat) / ((step.tavg + 238.102) ** 2)

    # net absorbed radiation [mm/d]: canopy, bare soil, water surface
    RNA = maximum(((1 - static.albedo_canopy) * RG - RN) / (static.mj_to_j * LatHeatVap), 0.0)
    RNASoil = maximum(((1 - static.albedo_soil) * RG - RN) / (static.mj_to_j * LatHeatVap), 0.0)
    RNAWater = maximum(((1 - static.albedo_water) * RG - RN) / (static.mj_to_j * LatHeatVap), 0.0)

    ETRef = ((Delta * RNA) + (Psychro * EA)) / (Delta + Psychro)
    ESRef = ((Delta * RNASoil) + (Psychro * EASoil)) / (Delta + Psychro)
    EWRef = ((Delta * RNAWater) + (Psychro * EAWater)) / (Delta + Psychro)
    return ETRef, ESRef, EWRef


def _hargreaves(static: StaticInputs, step: StepInputs):
    """ET0 = 0.0023 * Ra * (Tmean + 17.8) * sqrt(Tmax - Tmin); same value for ES0 and E0."""
    tmean = (step.tmax + step.tmin) / 2
    DeltaT = maximum(step.tmax - step.tmin, 0.0)
    Ra = angot_radiation(static, step.calendar_day)
    Ra_mm = Ra * 0.408 / 1e6  # J/m2/day -> mm/day
    ETRef = 0.0023 * (Ra_mm) * (maximum(tmean + 17.8, 0.0)) * sqrt(DeltaT)
    return ETRef, ETRef, ETRef


def compute_et(static: StaticInputs, step: StepInputs):
    """Return ``(ETRef, ESRef, EWRef)`` [mm/day] for one time step."""
    # Division by zero (e.g. Rso = 0 at polar night) and invalid values give inf/NaN by design;
    # the model handles them with ``cover``. Silence NumPy's RuntimeWarnings for them.
    with np.errstate(divide='ignore', invalid='ignore'):
        if step.flags.method == METHOD_HARGREAVES:
            return _hargreaves(static, step)
        return _penman_monteith(static, step)
