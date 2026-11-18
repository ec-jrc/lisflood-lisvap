"""Property tests for backend and thread configuration (lisvap.kernels.config)."""
import pytest
from hypothesis import given, settings, strategies as st

from lisvap.kernels.config import ACCEPTED_BACKENDS, ConfigError, resolve_backend


def _case_variant(name):
    """Strategy: any upper/lower case variation of an accepted backend name."""
    return st.tuples(*[st.booleans() for _ in name]).map(
        lambda flags: "".join(c.upper() if f else c.lower() for c, f in zip(name, flags))
    )


valid_backend = st.sampled_from(ACCEPTED_BACKENDS).flatmap(
    lambda n: _case_variant(n).map(lambda v: (n, v))
)
arbitrary_text = st.text(max_size=20)
maybe = lambda s: st.one_of(st.none(), s)  # noqa: E731


# Feature: numba-performance-parallelization, Property 6: Backend resolution
# **Validates: Requirements 6.1, 6.2, 6.3, 6.4**
@settings(max_examples=200, deadline=None)
@given(
    env=maybe(st.one_of(valid_backend.map(lambda t: t[1]), arbitrary_text)),
    option=maybe(st.one_of(valid_backend.map(lambda t: t[1]), arbitrary_text)),
)
def test_backend_resolution(env, option):
    # Option (command line) wins over environment; default is numpy when neither is set.
    effective = option if option is not None else env
    if effective is None:
        assert resolve_backend(env, option) == "numpy"
        return
    normalized = effective.strip().lower()
    if normalized in ACCEPTED_BACKENDS:
        assert resolve_backend(env, option) == normalized
    else:
        with pytest.raises(ConfigError) as exc:
            resolve_backend(env, option)
        message = str(exc.value)
        assert "numpy" in message and "numba" in message


@settings(max_examples=100, deadline=None)
@given(pair=valid_backend, other=maybe(arbitrary_text))
def test_backend_option_wins_and_case_insensitive(pair, other):
    name, variant = pair
    # A valid option value is used regardless of the env value (even an invalid one).
    assert resolve_backend(other, variant) == name


def test_backend_resolution_examples():
    assert resolve_backend(None, None) == "numpy"
    assert resolve_backend(None, "NumBa") == "numba"
    assert resolve_backend("numpy", "numba") == "numba"
    assert resolve_backend("numpy", None) == "numpy"
    with pytest.raises(ConfigError, match="numpy.*numba"):
        resolve_backend("cuda", None)


# ---------------------------------------------------------------------------
# Thread-count resolution
# ---------------------------------------------------------------------------
from lisvap.kernels.config import MAX_THREADS, resolve_threads  # noqa: E402

_valid_threads = st.integers(min_value=1, max_value=MAX_THREADS)
_invalid_int = st.one_of(
    st.integers(max_value=0), st.integers(min_value=MAX_THREADS + 1)
)
_non_numeric = st.text(max_size=10).filter(
    lambda s: not (s.strip()[1:] if s.strip()[:1] in "+-" else s.strip()).isdigit()
    or not s.strip().isascii()
)
_thread_text = st.one_of(
    _valid_threads.map(str), _invalid_int.map(str), _non_numeric
)


# Feature: numba-performance-parallelization, Property 7: Thread-count resolution
# **Validates: Requirements 6.5, 6.6**
@settings(max_examples=200, deadline=None)
@given(
    env=maybe(_thread_text),
    option=maybe(_thread_text),
    cpu_count=st.integers(min_value=0, max_value=4096),
)
def test_thread_count_resolution(env, option, cpu_count):
    effective = option if option is not None else env
    if effective is None:
        assert resolve_threads(env, option, cpu_count) == max(1, cpu_count)
        return
    text = effective.strip()
    body = text[1:] if text[:1] in "+-" else text
    is_int = bool(body) and body.isascii() and body.isdigit()
    if is_int and 1 <= int(text) <= MAX_THREADS:
        assert resolve_threads(env, option, cpu_count) == int(text)
    else:
        with pytest.raises(ConfigError) as exc:
            resolve_threads(env, option, cpu_count)
        message = str(exc.value)
        assert "1" in message and str(MAX_THREADS) in message


# ---------------------------------------------------------------------------
# Numba compatibility check
# ---------------------------------------------------------------------------
from lisvap.kernels import config as _cfg  # noqa: E402
from lisvap.kernels.config import check_numba_compat  # noqa: E402

_version = st.tuples(
    st.integers(min_value=0, max_value=5),
    st.integers(min_value=0, max_value=40),
    st.integers(min_value=0, max_value=20),
)


# Feature: numba-performance-parallelization, Property 8: Compatibility fallback
# **Validates: Requirements 7.4**
@settings(max_examples=200, deadline=None)
@given(py=_version, np_v=_version, nb=_version)
def test_compatibility_fallback(py, np_v, nb):
    def supported(version, ranges):
        return any(lo <= tuple(version[:2]) < hi for lo, hi in ranges)

    expected = []
    if not supported(py, _cfg.NUMBA_SUPPORT_TABLE["python"]):
        expected.append("python " + ".".join(map(str, py)))
    if not supported(np_v, _cfg.NUMBA_SUPPORT_TABLE["numpy"]):
        expected.append("numpy " + ".".join(map(str, np_v)))
    if not supported(nb, (_cfg.NUMBA_SUPPORTED_NUMBA,)):
        expected.append("numba " + ".".join(map(str, nb)))

    result = check_numba_compat(py, np_v, nb)
    assert result == expected
    assert (result == []) == (len(expected) == 0)
