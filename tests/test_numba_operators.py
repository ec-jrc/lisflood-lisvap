"""Property test: Numba scalar helpers match lisvap.utils.operators."""
import numpy as np
import pytest
from hypothesis import given, settings, strategies as st

pytest.importorskip("numba")

from lisvap.kernels import numba_backend as nb  # noqa: E402
from lisvap.utils import operators as ops  # noqa: E402

_SPECIALS = [np.nan, -1.0, 1.0, 0.0, -0.0]
_ADJACENT = [
    float(np.nextafter(v, d))
    for v in (-1.0, 1.0, 0.0)
    for d in (-np.inf, np.inf)
]

finite = st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False)
unit = st.floats(min_value=-1.5, max_value=1.5, allow_nan=False, allow_infinity=False)
special = st.sampled_from(_SPECIALS + _ADJACENT)

angles = st.one_of(finite, special)
ratios = st.one_of(unit, special)
any_float = st.one_of(finite, special)


def _same(actual, expected):
    a = np.float64(actual)
    e = np.float64(expected)
    if np.isnan(e):
        return bool(np.isnan(a))
    return a == e


def _arr(x):
    return np.array([x], dtype=np.float64)


# Feature: numba-performance-parallelization, Property 2: Operator helper equivalence
# **Validates: Requirements 4.4**
@settings(max_examples=200, deadline=None)
@given(a=angles, r=ratios, v=any_float)
def test_operator_helper_equivalence(a, r, v):
    with np.errstate(all="ignore"):
        assert _same(nb.round16(v), ops.round_decimals(_arr(v))[0])
        assert _same(nb.sin_deg(a), ops.sin(_arr(a))[0])
        assert _same(nb.cos_deg(a), ops.cos(_arr(a))[0])
        assert _same(nb.tan_deg(a), ops.tan(_arr(a))[0])
        assert _same(nb.asin_deg(r), ops.asin(_arr(r))[0])
        assert _same(nb.acos_deg(r), ops.acos(_arr(r))[0])
        assert _same(nb.sqrt_r16(v), ops.sqrt(_arr(v))[0])
        # cover(x, 0.0): NaN -> 0, others unchanged
        expected = 0.0 if np.isnan(v) else v
        assert _same(nb.cover0(v), expected)
