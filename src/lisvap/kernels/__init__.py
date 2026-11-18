"""Compute kernels and backend selection for LISVAP.

Public API: ``select_backend()`` picks the backend once at start-up and ``compute_et()`` runs
the selected backend for one time step.

``import lisvap.kernels`` never imports Numba: ``numba_backend`` is imported lazily inside
``select_backend`` and only when the Numba backend is requested.

Command line (``--backend=``, ``--num-threads=``) overrides the environment variables, which
override the defaults. Environment variables: ``LISVAP_BACKEND`` (``numpy`` | ``numba``, default ``numpy``) and
``LISVAP_NUM_THREADS`` (integer 1..1024, default: cores available to the process).
"""
import atexit
import logging
import os
import re
import shutil
import sys
import tempfile
from typing import Mapping, Optional

from .config import (
    ConfigError,
    check_numba_compat,
    default_cpu_count,
    resolve_backend,
    resolve_threads,
)

__all__ = ["select_backend", "select_backend_or_exit", "compute_et", "raw_meteo_active", "ConfigError",
           "ENV_BACKEND", "ENV_THREADS"]

ENV_BACKEND = "LISVAP_BACKEND"
ENV_THREADS = "LISVAP_NUM_THREADS"

_LOGGER_NAME = "lisvap"
_ACTIVE = None  # backend module chosen by select_backend()


def _version_tuple(text) -> tuple:
    parts = []
    for piece in str(text).split(".")[:3]:
        match = re.match(r"\d+", piece)
        if not match:
            break
        parts.append(int(match.group()))
    return tuple(parts)


def _is_writable_dir(path: str) -> bool:
    """True if ``path`` exists (or can be created) and a file can be created in it."""
    try:
        os.makedirs(path, exist_ok=True)
        with tempfile.TemporaryFile(dir=path):
            pass
        return True
    except OSError:
        return False


def _cache_dir_candidate(env: Mapping[str, str]) -> str:
    """Directory Numba would use first for ``cache=True`` (NUMBA_CACHE_DIR or __pycache__)."""
    configured = env.get("NUMBA_CACHE_DIR")
    if configured:
        return configured
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "__pycache__")


def _ensure_cache_dir(env: Mapping[str, str], logger: logging.Logger) -> None:
    """Check the kernel cache location once, before numba_backend is imported.

    If it is not writable, log one warning and redirect Numba to a throw-away temporary
    directory, so nothing persists on disk after the run and values are unchanged.
    """
    candidate = _cache_dir_candidate(env)
    if _is_writable_dir(candidate):
        return
    tmp = tempfile.mkdtemp(prefix="lisvap_numba_cache_")
    atexit.register(shutil.rmtree, tmp, True)
    os.environ["NUMBA_CACHE_DIR"] = tmp
    numba_mod = sys.modules.get("numba")
    if numba_mod is not None:  # config already read from the environment
        numba_mod.config.CACHE_DIR = tmp
    logger.warning("Numba kernel cache location %r is not writable; "
                   "continuing without a persistent disk cache", candidate)


def _prepare_thread_pool(threads: int) -> None:
    """Make the launched Numba pool large enough, if Numba has not been imported yet."""
    if "numba" not in sys.modules and "NUMBA_NUM_THREADS" not in os.environ \
            and threads > default_cpu_count():
        os.environ["NUMBA_NUM_THREADS"] = str(threads)


def _load_numba_backend(threads: int, logger: logging.Logger):
    """Import and initialise the Numba backend; return ``(module, effective_threads)``.

    Any failure propagates as an exception with a human-readable message.
    """
    import numba  # noqa: WPS433 (lazy, guarded import)
    import numpy

    problems = check_numba_compat(
        tuple(sys.version_info[:3]), _version_tuple(numpy.__version__),
        _version_tuple(numba.__version__))
    if problems:
        raise _Unsupported("unsupported versions: " + ", ".join(problems))
    from . import numba_backend
    effective = numba_backend.configure_threads(threads)
    numba_backend.threading_layer_serialises()  # runs the tiny parallel probe once
    return numba_backend, effective


class _Unsupported(RuntimeError):
    """Installed Python/NumPy/Numba combination is not supported."""


def select_backend(env: Optional[Mapping[str, str]] = None,
                   backend_option: Optional[str] = None,
                   threads_option: Optional[str] = None,
                   logger: Optional[logging.Logger] = None):
    """Choose the backend once at start-up and return its module.

    Raises ``ConfigError`` (before anything is imported or any input is read) for an invalid
    backend or thread count. When Numba is selected but unusable, logs exactly one warning
    and returns the NumPy backend.
    """
    global _ACTIVE
    env = os.environ if env is None else env
    logger = logger or logging.getLogger(_LOGGER_NAME)

    # Validation first: ConfigError must stop the run and is never swallowed below.
    name = resolve_backend(env.get(ENV_BACKEND), backend_option)
    threads = resolve_threads(env.get(ENV_THREADS), threads_option, default_cpu_count())

    if name == "numba":
        try:
            _ensure_cache_dir(env, logger)
            _prepare_thread_pool(threads)
            module, effective = _load_numba_backend(threads, logger)
        except _Unsupported as exc:
            logger.warning("Numba backend unavailable (%s); using NumPy backend", exc)
        except ImportError as exc:
            logger.warning("Numba backend unavailable (Numba could not be loaded: %s); "
                           "using NumPy backend", exc)
        except Exception as exc:  # noqa: B902 (any init failure falls back)
            logger.warning("Numba backend unavailable (Numba could not be loaded: "
                           "initialisation failed: %s); using NumPy backend", exc)
        else:
            logger.info("Numba backend, %d threads", effective)
            _ACTIVE = module
            return module

    from . import numpy_backend
    _ACTIVE = numpy_backend
    return numpy_backend


def select_backend_or_exit(*args, **kwargs):
    """Like ``select_backend`` but on ``ConfigError`` print to stderr and exit non-zero."""
    try:
        return select_backend(*args, **kwargs)
    except ConfigError as exc:
        print("Error: %s" % exc, file=sys.stderr)
        sys.exit(2)


def raw_meteo_active() -> bool:
    """True when the active backend is Numba, i.e. readmeteo must pass raw meteo grids."""
    backend = _ACTIVE
    return backend is not None and backend.__name__.rsplit(".", 1)[-1] == "numba_backend"


def compute_et(static, step):
    """Return ``(ETRef, ESRef, EWRef)`` using the selected backend (NumPy if none selected)."""
    backend = _ACTIVE
    if backend is None:
        from . import numpy_backend
        backend = numpy_backend
    return backend.compute_et(static, step)
