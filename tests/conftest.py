"""Run the existing integration suites against both kernel backends (Requirement 4.6).

The suites listed in ``BACKEND_PARAMETRIZED_MODULES`` are parametrized (class scope, so it
wraps ``setup_class`` where the model runs) over the ``numpy`` and ``numba`` backends. The
fixture sets ``LISVAP_BACKEND`` (which ``lisvapexe`` reads through ``select_backend_or_exit``),
selects the backend explicitly, and asserts that the requested backend is really active.
Numba runs are skipped only when Numba is not installed.
"""
import importlib.util
import os

import pytest

BACKEND_PARAMETRIZED_MODULES = {
    "tests_efas", "tests_glofas", "tests_cordex", "tests_hargreaves",
    "tests_relative_humidity", "tests_masked_array_preservation", "tests_masked_array_perf",
}
BACKENDS = ("numpy", "numba")


def pytest_generate_tests(metafunc):
    if metafunc.module.__name__.rsplit(".", 1)[-1] in BACKEND_PARAMETRIZED_MODULES \
            and "lisvap_backend" in metafunc.fixturenames:
        metafunc.parametrize("lisvap_backend", BACKENDS, indirect=True, scope="class")


@pytest.fixture(scope="class", autouse=True)
def lisvap_backend(request):
    backend = getattr(request, "param", None)
    if backend is None:  # module not parametrized: leave the environment untouched
        yield None
        return
    if backend == "numba" and importlib.util.find_spec("numba") is None:
        pytest.skip("Numba is not installed")

    from lisvap import kernels

    saved_env = os.environ.get(kernels.ENV_BACKEND)
    saved_active = kernels._ACTIVE
    os.environ[kernels.ENV_BACKEND] = backend
    try:
        module = kernels.select_backend()
        active = kernels._ACTIVE.__name__.rsplit(".", 1)[-1]
        assert active == backend + "_backend", \
            "requested backend {!r} but active backend is {!r}".format(backend, active)
        assert module is kernels._ACTIVE
        assert kernels.raw_meteo_active() == (backend == "numba")
        yield backend
        # The model run (setup_class) re-selects from the same env; it must still match.
        assert kernels._ACTIVE.__name__.rsplit(".", 1)[-1] == backend + "_backend"
    finally:
        if saved_env is None:
            os.environ.pop(kernels.ENV_BACKEND, None)
        else:
            os.environ[kernels.ENV_BACKEND] = saved_env
        kernels._ACTIVE = saved_active
