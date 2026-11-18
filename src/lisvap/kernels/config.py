"""Backend and thread-count configuration, and Numba compatibility check.

Pure functions with no Numba import, so they work when Numba is missing.
"""
import os
from typing import Dict, List, Optional, Sequence, Tuple

ACCEPTED_BACKENDS = ("numpy", "numba")
DEFAULT_BACKEND = "numpy"
MIN_THREADS = 1
MAX_THREADS = 1024

# Supported versions for the pinned Numba release, as half-open ranges
# [min, max) over (major, minor). Source: Numba "Version support information"
# table (https://numba.readthedocs.io/en/stable/user/installing.html), row 0.68.1
# (released 2026-10-26): Python 3.10.x <= version < 3.16;
# NumPy 1.22 <= version < 1.27 and 2.0 <= version < 2.6.
NUMBA_SUPPORT_VERSION = "0.68.1"
NUMBA_SUPPORT_TABLE: Dict[str, Tuple[Tuple[Tuple[int, int], Tuple[int, int]], ...]] = {
    "python": (((3, 10), (3, 16)),),
    "numpy": (((1, 22), (1, 27)), ((2, 0), (2, 6))),
}
# Numba itself: any version in the table's own release line is accepted.
NUMBA_SUPPORTED_NUMBA = ((0, 68), (0, 69))


class ConfigError(ValueError):
    """Invalid backend or thread configuration."""


def resolve_backend(env_value: Optional[str], option_value: Optional[str]) -> str:
    """Precedence: option (command line) > environment > default 'numpy'; case-insensitive.

    Raises ConfigError listing the accepted values when the effective value is invalid.
    """
    if option_value is not None:
        raw = option_value
    elif env_value is not None:
        raw = env_value
    else:
        return DEFAULT_BACKEND
    value = str(raw).strip().lower()
    if value not in ACCEPTED_BACKENDS:
        raise ConfigError(
            "Invalid backend %r: accepted values are %s"
            % (raw, ", ".join('"%s"' % b for b in ACCEPTED_BACKENDS))
        )
    return value


def default_cpu_count() -> int:
    """Cores available to this process (respects affinity/container limits)."""
    getter = getattr(os, "sched_getaffinity", None)
    if getter is not None:
        try:
            return len(getter(0))
        except OSError:
            pass
    return os.cpu_count() or 1


def _parse_int(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    body = text[1:] if text[:1] in "+-" else text
    if not (body.isascii() and body.isdigit()):
        return None
    return int(text)


def resolve_threads(env_value: Optional[str], option_value: Optional[str], cpu_count: int) -> int:
    """Default max(1, cpu_count); otherwise an integer in 1..1024.

    Precedence: option (command line) > environment > default. Raises ConfigError stating the accepted range.
    """
    if option_value is not None:
        raw = option_value
    elif env_value is not None:
        raw = env_value
    else:
        return max(1, cpu_count)
    number = _parse_int(raw)
    if number is None or not (MIN_THREADS <= number <= MAX_THREADS):
        raise ConfigError(
            "Invalid thread count %r: accepted values are integers from %d to %d"
            % (raw, MIN_THREADS, MAX_THREADS)
        )
    return number


def _in_ranges(version: Sequence[int], ranges) -> bool:
    key = tuple(version[:2])
    return any(lo <= key < hi for lo, hi in ranges)


def _fmt(version: Sequence[int]) -> str:
    return ".".join(str(p) for p in version)


def check_numba_compat(py: tuple, numpy: tuple, numba: tuple) -> List[str]:
    """Return 'name version' for each unsupported component (empty when all supported)."""
    problems = []
    if not _in_ranges(py, NUMBA_SUPPORT_TABLE["python"]):
        problems.append("python " + _fmt(py))
    if not _in_ranges(numpy, NUMBA_SUPPORT_TABLE["numpy"]):
        problems.append("numpy " + _fmt(numpy))
    if not _in_ranges(numba, (NUMBA_SUPPORTED_NUMBA,)):
        problems.append("numba " + _fmt(numba))
    return problems
