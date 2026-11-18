"""Fallback to the NumPy backend and configuration errors (Requirements 6.4, 6.6, 6.7, 7.4, 7.5).

* Numba import failure, unsupported versions and a failing ``set_num_threads`` each give exactly
  one warning and the NumPy backend.
* An invalid backend or thread count stops the run: non-zero exit, message on stderr, and no
  input is read.
"""
import logging
import os
import sys

import numpy as np
import pytest

from lisvap import kernels
from lisvap.kernels import ConfigError, select_backend

from tests._backend_helpers import make_efas_settings, output_files, run_cli

ENV = kernels.ENV_BACKEND
ENV_T = kernels.ENV_THREADS


class _Records(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def warnings(self):
        return [r for r in self.records if r.levelno == logging.WARNING]


@pytest.fixture
def logger():
    log = logging.getLogger("test_backend_fallback")
    log.setLevel(logging.DEBUG)
    log.propagate = False
    handler = _Records()
    log.addHandler(handler)
    yield log, handler
    log.removeHandler(handler)


@pytest.fixture
def keep_state(monkeypatch):
    """Restore the active backend and the Numba thread settings after the test."""
    monkeypatch.setattr(kernels, "_ACTIVE", kernels._ACTIVE)
    numba = pytest.importorskip("numba")
    threads = numba.get_num_threads()
    original_set = numba.set_num_threads  # tests may patch it; the same monkeypatch undoes later
    yield numba
    original_set(threads)
    backend = sys.modules.get("lisvap.kernels.numba_backend")
    if backend is not None:
        backend._NUM_THREADS = None


def _is_numpy(module):
    return module.__name__.rsplit(".", 1)[-1] == "numpy_backend"


# --------------------------------------------------------------------------- fallback paths

def test_numba_selected_without_problems_logs_no_warning(keep_state, logger):
    log, handler = logger
    module = select_backend(env={ENV: "numba", ENV_T: "2"}, logger=log)
    assert module.__name__.rsplit(".", 1)[-1] == "numba_backend"
    assert handler.warnings() == []
    infos = [r for r in handler.records if r.levelno == logging.INFO]
    assert len(infos) == 1 and "thread" in infos[0].getMessage()


def test_numba_import_failure_gives_one_warning_and_numpy(monkeypatch, keep_state, logger):
    log, handler = logger
    monkeypatch.setitem(sys.modules, "numba", None)  # `import numba` -> ImportError
    module = select_backend(env={ENV: "numba"}, logger=log)
    assert _is_numpy(module) and _is_numpy(kernels._ACTIVE)
    assert len(handler.warnings()) == 1
    assert "NumPy backend" in handler.warnings()[0].getMessage()


@pytest.mark.parametrize("component, attr, bad", [
    ("numba", "numba", "0.99.0"),
    ("numpy", "numpy", "3.0.0"),
])
def test_unsupported_version_gives_one_warning_and_numpy(monkeypatch, keep_state, logger,
                                                         component, attr, bad):
    log, handler = logger
    monkeypatch.setattr(__import__(attr), "__version__", bad)
    module = select_backend(env={ENV: "numba"}, logger=log)
    assert _is_numpy(module)
    warnings = handler.warnings()
    assert len(warnings) == 1
    assert "unsupported" in warnings[0].getMessage() and component in warnings[0].getMessage()


def test_unsupported_python_gives_one_warning_and_numpy(monkeypatch, keep_state, logger):
    log, handler = logger
    monkeypatch.setattr(kernels, "check_numba_compat", lambda py, np_, nb: ["python 3.9.0"])
    module = select_backend(env={ENV: "numba"}, logger=log)
    assert _is_numpy(module)
    assert len(handler.warnings()) == 1


def test_failing_set_num_threads_gives_one_warning_and_numpy(monkeypatch, keep_state, logger):
    log, handler = logger

    def broken(_n):
        raise RuntimeError("cannot set threads")

    monkeypatch.setattr(keep_state, "set_num_threads", broken)
    module = select_backend(env={ENV: "numba", ENV_T: "2"}, logger=log)
    assert _is_numpy(module)
    warnings = handler.warnings()
    assert len(warnings) == 1
    assert "cannot set threads" in warnings[0].getMessage()


def test_numpy_selection_logs_nothing(logger):
    log, handler = logger
    assert _is_numpy(select_backend(env={}, logger=log))
    assert handler.records == []


# ------------------------------------------------------------------------ configuration errors

@pytest.mark.parametrize("env", [
    {ENV: "cuda"}, {ENV: ""}, {ENV: "numba,numpy"},
    {ENV_T: "0"}, {ENV_T: "1025"}, {ENV_T: "-3"}, {ENV_T: "abc"}, {ENV_T: "2.5"}, {ENV_T: ""},
    {ENV: "numba", ENV_T: "0"},
])
def test_invalid_config_raises_before_anything_is_imported(monkeypatch, logger, env):
    log, handler = logger
    monkeypatch.setattr(kernels, "_ACTIVE", kernels._ACTIVE)
    # Numba must not even be touched: make an import attempt fail loudly.
    monkeypatch.setitem(sys.modules, "numba", None)
    with pytest.raises(ConfigError):
        select_backend(env=env, logger=log)
    assert handler.records == []  # no fallback warning: the error is not swallowed


@pytest.mark.parametrize("env, expected", [
    ({ENV: "cuda"}, ["numpy", "numba"]),
    ({ENV_T: "0"}, ["1", "1024"]),
    ({ENV_T: "1025"}, ["1", "1024"]),
])
def test_invalid_config_message_states_accepted_values(env, expected):
    with pytest.raises(ConfigError) as info:
        select_backend(env=env)
    for text in expected:
        assert text in str(info.value)


def test_select_backend_or_exit_exits_nonzero_with_stderr_message(capsys, monkeypatch):
    monkeypatch.setenv(ENV, "cuda")
    with pytest.raises(SystemExit) as info:
        kernels.select_backend_or_exit()
    assert info.value.code not in (0, None)
    err = capsys.readouterr().err
    assert "cuda" in err and "numpy" in err and "numba" in err


@pytest.mark.parametrize("env", [{ENV: "cuda"}, {ENV_T: "0"}, {ENV_T: "5000"}])
def test_invalid_config_stops_lisvapexe_before_input_is_read(tmp_path, monkeypatch, capsys, env):
    """``lisvapexe`` exits non-zero before the first input file is opened."""
    import lisvap1
    from lisvap.utils import LisSettings

    path, out_dir = make_efas_settings(tmp_path)
    settings = LisSettings(path)
    for key in (ENV, ENV_T):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(kernels, "_ACTIVE", kernels._ACTIVE)
    opened = []
    monkeypatch.setattr(lisvap1, "setup_calendar", lambda *a, **k: opened.append("calendar"))
    monkeypatch.setattr(lisvap1, "iter_open_netcdf", lambda *a, **k: opened.append("open"))
    with pytest.raises(SystemExit) as info:
        lisvap1.lisvapexe(settings)
    assert info.value.code not in (0, None)
    assert opened == []
    assert output_files(out_dir) == []
    assert capsys.readouterr().err.strip() != ""


@pytest.mark.parametrize("env, needle", [
    ({ENV: "cuda"}, "numpy"),
    ({ENV_T: "0"}, "1024"),
    ({ENV_T: "many"}, "1024"),
])
def test_cli_invalid_config_exit_code_stderr_and_no_output(tmp_path, env, needle):
    path, out_dir = make_efas_settings(tmp_path)
    result = run_cli(path, env)
    assert result.returncode != 0
    assert needle in result.stderr
    assert "Start date" not in result.stdout  # the run never reached the first step
    assert output_files(out_dir) == []


# ------------------------------------------------------------------- end-to-end fallback (CLI)

def _read_outputs(out_dir):
    from netCDF4 import Dataset
    data = {}
    for name in ("e0", "es", "et"):
        with Dataset(os.path.join(out_dir, name + ".nc")) as nc:
            data[name] = np.ma.filled(nc.variables[name][:].astype(np.float64), np.nan)
    return data


def test_cli_numba_import_failure_falls_back_with_one_warning_and_same_output(tmp_path):
    base_path, base_out = make_efas_settings(tmp_path / "base")
    fb_path, fb_out = make_efas_settings(tmp_path / "fallback")
    assert run_cli(base_path, {ENV: "numpy"}).returncode == 0

    result = run_cli(fb_path, {ENV: "numba"}, prelude="import sys; sys.modules['numba'] = None; ")
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("Numba backend unavailable") == 1
    base, fallback = _read_outputs(base_out), _read_outputs(fb_out)
    for name in base:
        np.testing.assert_array_equal(base[name], fallback[name])


# ------------------------------------------------------------- command line options (precedence)

def test_cli_options_override_env_which_overrides_default():
    import lisvap1
    assert lisvap1.parse_backend_args(["-v", "--backend=numba", "--num-threads", "3"]) == ("numba", "3")
    assert lisvap1.parse_backend_args(["-v"]) == (None, None)
    assert _is_numpy(select_backend(env={ENV: "numba"}, backend_option="numpy"))
    with pytest.raises(ConfigError):
        select_backend(env={ENV_T: "2"}, threads_option="0")  # option wins, and is invalid


def test_cli_option_overrides_env_var(tmp_path):
    path, out_dir = make_efas_settings(tmp_path)
    # valid env, invalid option: the option wins, so the run is rejected before reading input
    bad = run_cli(path, {ENV: "numpy"}, extra_args=["--backend=cuda"])
    assert bad.returncode != 0 and "cuda" in bad.stderr
    assert output_files(out_dir) == []
    # invalid env, valid option: the option wins, so the run succeeds
    ok = run_cli(path, {ENV: "cuda"}, extra_args=["--backend=numpy", "--num-threads=2"])
    assert ok.returncode == 0, ok.stderr
