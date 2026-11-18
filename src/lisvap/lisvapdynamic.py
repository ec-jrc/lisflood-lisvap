# -*- coding: utf-8 -*-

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

import sys
import datetime
import cftime

from .utils.operators import exp, maximum, cos, sin, ifthenelse, asin, acos, scalar, cover, tan, sqr, sqrt, abs
from .utils import LisSettings, TimeProfiler, DynamicModel
from . import kernels
from .kernels.inputs import build_flags, build_static_inputs, build_step_inputs


class LisvapModelDyn(DynamicModel):

    def __init__(self):
        """ init part of the initial part
            defines the mask map and the outlet points
            initialization of the hydrological modules
        """
        # super(LisvapModelDyn, self).__init__()
        self.gregorian_calendars_id = [u'standard', u'gregorian', u'proleptic_gregorian']
        self.calendar_day_start_gregorian = None
        self.calendar_date = None
        self.calendar_day = None
        self.time_since_start = None
        self.ETRef = None
        self.ESRef = None
        self.EWRef = None
        # Kernel inputs: static ones are built once per run (lazily, at the first step)
        self.static_inputs = None
        self.kernel_flags = None

    def int_solar_height_main(self, day_length, declin):
        """
            integral of solar height [s] over the day
        """
        return 3600. * (day_length * sin(declin) * sin(self.Lat) + (24./self.Pi) * cos(declin) * cos(self.Lat) * sqrt(1 - sqr(tan(declin) * tan(self.Lat))))

    def int_solar_height_north_pole(self, day_length, declin):
        """
            integral of solar height [s] over the day in the north pole during summer solstice
        """
        return 3600. * (day_length * sin(declin) * sin(self.Lat))

    def latent_heat_vaporization(self, use_fao_formula=True):
        """
        latent heat of vaporization [MJ/kg]
        TAvg in Celsius
        Note: Mega Joule (10^6)
        use FAO formula Ref: Harrison (1963)
        else use STOWA formula Ref: STOWA 2010-37 p.9 eq 5.
        """
        if use_fao_formula:
            # https://www.fao.org/3/X0490E/x0490e0k.htm
            # Reference: Harrison (1963)
            LatHeatVap = 2.501 - 0.002361 * self.TAvg
        else:
            # source: STOWA 2010-37 p.9 eq 5.
            # See JIRA issue: https://efascom.smhi.se/jira/browse/JRC-5431
            LatHeatVap = 2.501 - 0.002375 * self.TAvg
        return LatHeatVap

    def angot_radiation(self):
        """
        ANGOT RADIATION
        """
        # solar declination [degrees]
        declin = -23.45 * cos((360. * (self.calendar_day + 10)) / 365.)
        # solar constant at top of the atmosphere [J/m2/s]
        solar_constant = self.AvSolarConst * (1 + (0.033 * cos(360. * self.calendar_day / 365.)))
        bld = ((-sin(self.PD / 180.)) + sin(declin) * sin(self.Lat)) / (cos(declin) * cos(self.Lat))
        asin_bld = asin(bld)
        tmp2 = ifthenelse(bld < 0, asin_bld-360., asin_bld)
        abs_bld = abs(bld)
        # daylength [hour]
        # abs(bld) > 1. corrects the day length at higher altitudes to 24h
        day_length = ifthenelse(abs_bld > 1., scalar(24.), 12. + (24. / 180.) * tmp2)
        # Daylength equation can produce MV at high latitudes, this statements sets day length to 0 in that case  
        day_length = cover(day_length, mv=0.0)
        # integral of solar height [s] over the day
        # abs(bld) > 1. allows correcting the integral of solar height at higher altitudes (north pole)
        int_solar_height = ifthenelse(abs_bld > 1., self.int_solar_height_north_pole(day_length, declin), self.int_solar_height_main(day_length, declin))
        # Integral of solar height cannot be negative, so truncate at 0
        int_solar_height = maximum(int_solar_height, scalar(0.0))
        int_solar_height = cover(int_solar_height, mv=0.0)
        # daily extra-terrestrial radiation (Angot radiation) [J/m2/d]
        radiation_angot = int_solar_height * solar_constant
        return radiation_angot

    def net_absorbed_radiation(self, solar_radiation, radiation_angot):
        """
        Net absorbed radiation is calculated for three reference surfaces:

        1. Reference vegetation canopy
        2. Bare soil surface
        3. Open water surface

        Rnl (Maidment, 1993)
        Rnl = f * sigma * epsilon
        Rnl = AdjCC *stefBoltz*EmNet
        """

        EmNet = (0.56 - 0.079 * sqrt(self.EAct))
        Rso = radiation_angot * (0.75 + (2 * 10 ** -5 * self.Dem))
        TransAtm_Allen = solar_radiation / Rso
        TransAtm_Allen = cover(TransAtm_Allen, mv=0)
        AdjCC = 1.8 * TransAtm_Allen - 0.35
        AdjCC = ifthenelse(AdjCC < 0, 0.05, AdjCC)
        AdjCC = ifthenelse(AdjCC > 1, 1, AdjCC)

        # Net emissivity
        RN = self.StefBolt * ((self.TAvg + 273)**4) * EmNet * AdjCC
        return RN

    # =========== DYNAMIC ====================================================

    def convert_calendar_date_to_gregorian(self, init_t_cal):
        """
        Convert calendar_day_start to the default gregorian calendar.
        The calculation of the day of the year need to be done using
        the gregorian calendar for the angot equation.
        """
        calendar_date_gregorian = self.calendar_date
        if (isinstance(self.calendar_date, cftime.datetime) and
            not init_t_cal in self.gregorian_calendars_id):
            if self.calendar_day_start_gregorian is None:
                self.calendar_day_start_gregorian = datetime.datetime(year=self.calendar_date.year,
                                                                      month=self.calendar_date.month,
                                                                      day=self.calendar_date.day,
                                                                      hour=self.calendar_date.hour,
                                                                      minute=self.calendar_date.minute,
                                                                      second=self.calendar_date.second)
            calendar_date_gregorian = (self.calendar_day_start_gregorian +
                                       datetime.timedelta(seconds=(self.currentTimeStep()-1) * self.DtSec))
        return calendar_date_gregorian

    def dynamic(self):
        """ Dynamic part of LISVAP
            calls the dynamic part of the hydrological modules
        """
        tp = TimeProfiler.instance()
        settings = LisSettings.instance()
        # CM: get time for operation "Start dynamic"
        tp.timemeasure('Start dynamic')
        # CM: date corresponding to the model time step (yyyy-mm-dd hh:mm:ss)
        self.calendar_date = self.calendar_day_start + datetime.timedelta(seconds=(self.currentTimeStep()) * self.DtSec)

        # To get the day of the year we need to convert to gregorian whatever calendar type (360_day, no_leap) so the
        # radiation is calculated for the full range 1..365
        calendar_date_gregorian = self.convert_calendar_date_to_gregorian(settings.binding['internal.time.calendar'])
        # CM: day of the year corresponding to the model time step
        self.calendar_day = int(calendar_date_gregorian.strftime("%j"))

        # CM: model time step
        i = self.currentTimeStep()
        self.time_since_start = self.currentTimeStep() - self.firstTimeStep() + 1

        if settings.flags['loud']:
            print("%-6i %10s" % (self.currentTimeStep(), self.calendar_date.strftime("%d/%m/%Y %H:%M")))
        elif not settings.flags['checkfiles']:
            if settings.flags['quiet'] and not settings.flags['veryquiet']:
                sys.stdout.write(".")
            elif not settings.flags['quiet'] and not(settings.flags['veryquiet']):
                sys.stdout.write("\r%d" % i)
                sys.stdout.flush()

        # ************************************************************
        self.readmeteo_module.dynamic()
        tp.timemeasure('Read meteo')  # 1. timing after read input maps

        if settings.flags['checkfiles']:
            return  # if check then finish here

        """ Here it starts with meteorological modules:
        """

        # Hargreaves or Penman-Monteith, computed by the selected backend (NumPy or Numba).
        # Inputs are built on the main thread; outputs are written only after the kernel returns.
        self.compute_reference_evaporation()

        # ************************************************************
        # ***** WRITING RESULTS: TIME SERIES AND MAPS ****************
        # ************************************************************
        self.output_module.dynamic()

        tp.timemeasure('All')  # 10 timing after all


    def compute_reference_evaporation(self):
        """Calculate ET0, ES0, E0 (Penman-Monteith, or Hargreaves if ``useHargreaves``).

        ``StaticInputs`` are built once per run and ``StepInputs`` at every step, both on the
        main thread. The backend receives plain arrays and scalars only.
        """
        if self.static_inputs is None:
            self.kernel_flags = build_flags(raw_meteo=kernels.raw_meteo_active())
            self.static_inputs = build_static_inputs(self)
        step = build_step_inputs(self, self.static_inputs, self.kernel_flags)
        self.ETRef, self.ESRef, self.EWRef = kernels.compute_et(self.static_inputs, step)
