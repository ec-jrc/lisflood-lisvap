"""Pure helpers for benchmarking and profiling LISVAP timesteps.

Nothing in this module touches the Singleton registry, so it can be used
(and tested) without running the model.
"""
import math
import statistics
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional

import numpy as np

DEFAULT_TARGET = 0.30
DEFAULT_SLOW_PHASE_LIMIT = 0.25


@dataclass(frozen=True)
class Stats:
    median: float
    min: float
    max: float
    spread: float  # (max - min) / median
    n: int


@dataclass(frozen=True)
class Verdict:
    met: bool
    reduction_pct: float
    target_pct: float


@dataclass(frozen=True)
class Mismatch:
    name: str
    count: int

    def __str__(self) -> str:
        return '{}: {} mismatching cell(s)'.format(self.name, self.count)


class _Timer:
    """Holds the elapsed wall-clock seconds of a `phase_timer` block."""
    start = 0.0
    elapsed = 0.0


@contextmanager
def phase_timer() -> Iterator[_Timer]:
    """Wall-clock timer based on ``time.perf_counter``.

    ``elapsed`` is set when the block exits (also on exceptions).
    """
    timer = _Timer()
    timer.start = time.perf_counter()
    try:
        yield timer
    finally:
        timer.elapsed = time.perf_counter() - timer.start


def summarize(durations: List[float], discard_first: bool = False) -> Stats:
    """Median, min, max and relative spread of ``durations``.

    When ``discard_first`` is set the first element (warm-up) is ignored.
    """
    values = list(durations)
    if discard_first:
        values = values[1:]
    if not values:
        raise ValueError('no durations to summarize')
    med = statistics.median(values)
    lo, hi = min(values), max(values)
    spread = (hi - lo) / med if med else 0.0
    return Stats(median=med, min=lo, max=hi, spread=spread, n=len(values))


def speedup(baseline_s: float, config_s: float) -> float:
    """Baseline time divided by configuration time, rounded to 2 decimals."""
    if baseline_s <= 0 or config_s <= 0:
        raise ValueError('times must be positive (baseline={}, config={})'.format(baseline_s, config_s))
    return round(baseline_s / config_s, 2)


def target_verdict(baseline_s: float, best_s: float, target: float = DEFAULT_TARGET) -> Verdict:
    """Is ``best_s`` at least ``target`` (fraction) lower than ``baseline_s``?"""
    if baseline_s <= 0:
        raise ValueError('baseline must be positive, got {}'.format(baseline_s))
    reduction = (baseline_s - best_s) / baseline_s
    return Verdict(met=reduction >= target, reduction_pct=reduction * 100.0, target_pct=target * 100.0)


def flag_slow_phases(phase_seconds: Dict[str, float], limit: float = DEFAULT_SLOW_PHASE_LIMIT) -> List[str]:
    """Names of phases whose share of the total exceeds ``limit`` (fraction)."""
    total = sum(phase_seconds.values())
    if total <= 0:
        raise ValueError('total phase time must be positive, got {}'.format(total))
    return [name for name, sec in phase_seconds.items() if sec / total > limit]


def check_step_gate(measured_s: float, limit_s: float) -> None:
    """Raise AssertionError (naming both values) if ``measured_s`` exceeds ``limit_s``."""
    if measured_s > limit_s:
        raise AssertionError(
            'Timestep time {} s exceeds the configured limit {} s (LISVAP_PERF_MAX_STEP_SECONDS)'.format(
                measured_s, limit_s))


def parse_gate(value: Optional[str]) -> Optional[float]:
    """Parse ``LISVAP_PERF_MAX_STEP_SECONDS``.

    Returns None when unset, a positive finite float when valid, and raises
    ValueError otherwise.
    """
    if value is None:
        return None
    try:
        gate = float(value)
    except (TypeError, ValueError):
        raise ValueError('invalid LISVAP_PERF_MAX_STEP_SECONDS value {!r}: must be a positive number'.format(value))
    if not math.isfinite(gate) or gate <= 0:
        raise ValueError('invalid LISVAP_PERF_MAX_STEP_SECONDS value {!r}: must be a positive number'.format(value))
    return gate


def compare_arrays(name: str, ref, test, rtol: float = 1e-9, floor: float = 1e-12) -> Optional[Mismatch]:
    """Compare ``test`` against ``ref``.

    A cell mismatches when its NaN status differs, or when both values are
    finite and ``|test - ref| > rtol * max(|ref|, floor)``, or when a
    non-finite (inf) value differs. Returns None when nothing mismatches,
    else a Mismatch with the variable name and cell count.
    """
    ref = np.asarray(ref, dtype=np.float64)
    test = np.asarray(test, dtype=np.float64)
    if ref.shape != test.shape:
        raise ValueError('{}: shape mismatch {} vs {}'.format(name, ref.shape, test.shape))
    ref_nan, test_nan = np.isnan(ref), np.isnan(test)
    nan_diff = ref_nan != test_nan
    both_valid = ~ref_nan & ~test_nan
    both_finite = both_valid & np.isfinite(ref) & np.isfinite(test)
    non_finite = both_valid & ~both_finite
    with np.errstate(invalid='ignore'):
        out_of_tol = both_finite & (np.abs(test - ref) > rtol * np.maximum(np.abs(ref), floor))
        inf_diff = non_finite & (ref != test)
    count = int(np.count_nonzero(nan_diff | out_of_tol | inf_diff))
    return Mismatch(name=name, count=count) if count else None
