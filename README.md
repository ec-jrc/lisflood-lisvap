# Lisflood OS

This repository hosts source code of LISVAP model.
Go to [Lisflood OS page](https://ec-jrc.github.io/lisflood/) for more information.

Other useful resources

| **Project**         | **Documentation**                                         | **Source code**                                              |
| ------------------- | --------------------------------------------------------- | ------------------------------------------------------------ |
| Lisflood            | [Model docs](https://ec-jrc.github.io/lisflood-model/)    | https://github.com/ec-jrc/lisflood-code                      |
|                     | [User guide](https://ec-jrc.github.io/lisflood-code/)     |                                                              |
| Lisvap              | [Docs](https://ec-jrc.github.io/lisflood-lisvap/)         | https://github.com/ec-jrc/lisflood-lisvap (this repository)  |
| Calibration tool    | [Docs](https://ec-jrc.github.io/lisflood-calibration/)    | https://github.com/ec-jrc/lisflood-calibration               |
| Lisflood Utilities  |                                                           | https://github.com/ec-jrc/lisflood-utilities                 |
| Lisflood Usecases   |                                                           | https://github.com/ec-jrc/lisflood-usecases                  |



## LISVAP

LISVAP is a model that produce Evaporation timeseries maps that can be used as input to Water Balance/Flood simulation models.

Reference values for potential evapotranspiration and evaporation are estimated using the Penman-Monteith equation (Supit et al., 1994, Supit & Van Der Goot, 2003)


### Requirements and optional Numba backend

| Component | Supported range | Verified with |
| --------- | --------------- | ------------- |
| Python    | 3.10 to 3.15    | 3.15.2        |
| NumPy     | 1.22 to 2.5     | 2.5.4         |
| Numba (optional) | 0.68.1   | 0.68.1        |

The ranges follow the requirements declared by Numba 0.68.1 (Python >=3.10, NumPy >=1.22 and <2.6). Numba is optional: install it with `pip install "lisflood-lisvap[numba]"` (or `pip install numba==0.68.1`). If Numba is missing or incompatible, LISVAP runs the NumPy backend.

Environment variables:

| Variable | Accepted values | Default |
| -------- | --------------- | ------- |
| `LISVAP_BACKEND` | `numpy`, `numba` | `numpy` |
| `LISVAP_NUM_THREADS` | integer from 1 to 1024 (used by the `numba` backend) | number of available CPU cores |

Command line options override the environment variables, which override the defaults:

| Option | Overrides | Accepted values |
| ------ | --------- | --------------- |
| `--backend=NAME` | `LISVAP_BACKEND` | `numpy`, `numba` |
| `--num-threads=N` | `LISVAP_NUM_THREADS` | integer from 1 to 1024 |

Examples:

    lisvap settings.xml --backend=numba --num-threads=8
    LISVAP_BACKEND=numba LISVAP_NUM_THREADS=8 lisvap settings.xml

For full documentation, please visit the [official documentation](https://ec-jrc.github.io/lisflood-lisvap/) website.

This software is part of Lisflood Open source/Nexus Initiative and it's released under the EUPL 1.2 license.
Source code and test cases are available in the [LISVAP GitHub repository](https://github.com/ec-jrc/lisflood-lisvap/)
JRC - European Commission

(C) 2019
