"""Property-based tests for lisvap.utils.perf helpers."""
import statistics

from hypothesis import given, settings, strategies as st

from lisvap.utils.perf import summarize

durations_st = st.lists(
    st.floats(min_value=1e-6, max_value=1e4, allow_nan=False, allow_infinity=False),
    min_size=5, max_size=50)


# Feature: numba-performance-parallelization, Property 9: Timing statistics
# **Validates: Requirements 1.1, 2.5**
@settings(max_examples=100, deadline=None)
@given(durations=durations_st, first=st.floats(min_value=1e-6, max_value=1e6),
       discard_first=st.booleans())
def test_summarize_timing_statistics(durations, first, discard_first):
    stats = summarize(durations, discard_first=discard_first)
    used = durations[1:] if discard_first else durations

    assert stats.min <= stats.median <= stats.max
    assert stats.min == min(used)
    assert stats.max == max(used)
    assert stats.median == statistics.median(used)
    assert stats.n == len(used)

    # Changing the first element must not affect the result when discarded.
    if discard_first:
        altered = [first] + durations[1:]
        assert summarize(altered, discard_first=True) == stats


# Feature: numba-performance-parallelization, Property 10: Speed-up and target verdict
# **Validates: Requirements 2.2, 2.6**
@settings(max_examples=100, deadline=None)
@given(baseline=st.floats(min_value=1e-6, max_value=1e4, allow_nan=False, allow_infinity=False),
       config=st.floats(min_value=1e-6, max_value=1e4, allow_nan=False, allow_infinity=False),
       best=st.floats(min_value=1e-6, max_value=1e4, allow_nan=False, allow_infinity=False))
def test_speedup_and_target_verdict(baseline, config, best):
    from hypothesis import assume
    from lisvap.utils.perf import speedup, target_verdict

    assert speedup(baseline, config) == round(baseline / config, 2)

    verdict = target_verdict(baseline, best)
    expected_reduction = (baseline - best) / baseline * 100.0
    assert abs(verdict.reduction_pct - expected_reduction) <= 1e-9 * max(1.0, abs(expected_reduction))

    # Avoid floating-point ambiguity exactly at the 30 percent boundary.
    assume(abs(expected_reduction - 30.0) > 1e-6)
    assert verdict.met == (expected_reduction >= 30.0)


# Feature: numba-performance-parallelization, Property 11: Slow phase flagging
# **Validates: Requirements 8.1**
@settings(max_examples=100, deadline=None)
@given(phases=st.dictionaries(
    st.text(min_size=1, max_size=10),
    st.floats(min_value=1e-6, max_value=1e4, allow_nan=False, allow_infinity=False),
    min_size=1, max_size=10))
def test_flag_slow_phases(phases):
    from hypothesis import assume
    from lisvap.utils.perf import flag_slow_phases

    total = sum(phases.values())
    assume(total > 0)
    # Avoid floating-point ambiguity exactly at the 25 percent boundary.
    assume(all(abs(sec / total - 0.25) > 1e-9 for sec in phases.values()))

    flagged = flag_slow_phases(phases)
    expected = {name for name, sec in phases.items() if sec / total > 0.25}
    assert set(flagged) == expected
    assert len(flagged) == len(expected)


# Feature: numba-performance-parallelization, Property 12: Step-time gate
# **Validates: Requirements 8.5**
@settings(max_examples=100, deadline=None)
@given(measured=st.floats(min_value=0, max_value=1e6, allow_nan=False, allow_infinity=False),
       limit=st.floats(min_value=1e-6, max_value=1e6, allow_nan=False, allow_infinity=False))
def test_check_step_gate(measured, limit):
    import pytest
    from lisvap.utils.perf import check_step_gate

    if measured > limit:
        with pytest.raises(AssertionError) as exc:
            check_step_gate(measured, limit)
        assert str(measured) in str(exc.value)
        assert str(limit) in str(exc.value)
    else:
        check_step_gate(measured, limit)


# Feature: numba-performance-parallelization, Property 13: Gate value parsing
# **Validates: Requirements 8.6**
_valid_gate_st = st.floats(min_value=1e-9, max_value=1e9, allow_nan=False,
                           allow_infinity=False).map(repr)
_invalid_gate_st = st.one_of(
    st.text(),
    st.sampled_from(['', ' ', 'abc', 'nan', 'inf', '-inf', '0', '0.0', '-1', '-0.5', '1e999', '1,5']),
    st.floats(max_value=0, allow_nan=False, allow_infinity=False).map(repr))


@settings(max_examples=100, deadline=None)
@given(value=st.one_of(_valid_gate_st, _invalid_gate_st))
def test_parse_gate_value_parsing(value):
    import math
    import pytest
    from lisvap.utils.perf import parse_gate
    try:
        expected = float(value)
        is_valid = math.isfinite(expected) and expected > 0
    except ValueError:
        is_valid = False
    if is_valid:
        result = parse_gate(value)
        assert isinstance(result, float)
        assert math.isfinite(result) and result > 0
        assert result == expected
    else:
        with pytest.raises(ValueError) as exc:
            parse_gate(value)
        assert 'invalid' in str(exc.value).lower()


def test_parse_gate_unset_returns_none():
    from lisvap.utils.perf import parse_gate
    assert parse_gate(None) is None


# Feature: numba-performance-parallelization, Property 14: Mismatch reporting
# **Validates: Requirements 4.8**
import numpy as np  # noqa: E402


@st.composite
def _mismatch_case(draw):
    n = draw(st.integers(min_value=1, max_value=60))
    ref = np.array(draw(st.lists(st.floats(min_value=1.0, max_value=1e3),
                                 min_size=n, max_size=n)), dtype=np.float64)
    k = draw(st.integers(min_value=0, max_value=n))
    idx = draw(st.lists(st.integers(0, n - 1), min_size=k, max_size=k, unique=True))
    kinds = draw(st.lists(st.sampled_from(['scale', 'nan']), min_size=k, max_size=k))
    # NaN in ref at some untouched cells (matching NaN in test) must not mismatch
    nan_cells = draw(st.lists(st.integers(0, n - 1), max_size=n, unique=True))
    return ref, idx, kinds, [c for c in nan_cells if c not in set(idx)]


@settings(max_examples=100, deadline=None)
@given(case=_mismatch_case(), name=st.text(min_size=1, max_size=10))
def test_compare_arrays_mismatch_reporting(case, name):
    from lisvap.utils.perf import compare_arrays, Mismatch
    ref, idx, kinds, nan_cells = case
    ref = ref.copy()
    ref[nan_cells] = np.nan
    test = ref.copy()
    for i, kind in zip(idx, kinds):
        if kind == 'nan':
            test[i] = np.nan if not np.isnan(ref[i]) else 1.0
        else:
            test[i] = 2.0 * ref[i]  # far beyond tolerance
    # a within-tolerance perturbation on untouched finite cells must not count
    untouched = [i for i in range(len(ref)) if i not in set(idx) and not np.isnan(ref[i])]
    for i in untouched[:3]:
        test[i] = ref[i] * (1 + 1e-12)
    result = compare_arrays(name, ref, test)
    if not idx:
        assert result is None
    else:
        assert isinstance(result, Mismatch)
        assert result.name == name
        assert result.count == len(idx)
