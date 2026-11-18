"""
Property test: Singleton uniqueness under concurrent construction.

Covers every class of the Singleton_Registry (classes using the ``Singleton``
metaclass in ``lisvap.utils``). The metaclass itself is never modified: between
examples the registry entries of the class under test are removed from the
metaclass dictionaries, and the class ``__init__`` is temporarily wrapped to
count constructor-body executions (restored afterwards).

Run with: PYTHONPATH=src pytest tests/test_singleton_concurrency.py
"""
import inspect
import threading
import time
from contextlib import contextmanager

import pytest
from hypothesis import given, settings, strategies as st

from lisvap import utils
from lisvap.utils import Singleton

TIMEOUT_SECONDS = 30


def _registry_classes():
    return {name: obj for name, obj in vars(utils).items()
            if inspect.isclass(obj) and type(obj) is Singleton}


def _stub_init(self, *args, **kwargs):
    """Constructor body replacement for classes whose real body reads files."""


# class name -> (argument factory, use real constructor body?, can args vary?)
# The factory maps an integer to a distinct (args, kwargs) pair.
CASES = {
    'LisSettings': (lambda i: ((f'settings_{i}.xml',), {}), False),
    'NetcdfMetadata': (lambda i: ((f'file_{i}',), {}), False),
    'MaskMapMetadata': (lambda i: ((f'mask_{i}.nc', 1.0 + i, 2.0 + i, 3 + i, 4 + i, 0.5, 0.5), {}), True),
    'CutMap': (lambda i: ((f'in_{i}',), {}), False),
    'TimeProfiler': (lambda i: ((), {}), True),  # takes no arguments: one argument set only
    'FileNamesManager': (lambda i: ((), {'unique_domain': f'domain_{i}'}), True),
}
NO_ARGS = {'TimeProfiler'}


def test_every_registry_class_is_covered():
    assert set(_registry_classes()) == set(CASES)


def _reset(cls):
    """Drop the registry entries of cls without touching the metaclass code."""
    for key in [k for k in Singleton._instances if k is cls or (isinstance(k, tuple) and k[0] is cls)]:
        del Singleton._instances[key]
    Singleton._current.pop(cls, None)


@contextmanager
def _counted(cls, real_body):
    original = cls.__dict__['__init__']
    calls = []
    count_lock = threading.Lock()

    def counting_init(self, *args, **kwargs):
        with count_lock:
            calls.append((args, tuple(sorted(kwargs.items()))))
        time.sleep(0.001)  # widen the race window
        if real_body:
            original(self, *args, **kwargs)
        else:
            _stub_init(self, *args, **kwargs)

    _reset(cls)
    cls.__init__ = counting_init
    try:
        yield calls
    finally:
        cls.__init__ = original
        _reset(cls)


def _run_threads(cls, n_threads, arg_sets, timeout=TIMEOUT_SECONDS):
    """Release n_threads through a barrier; thread i builds cls with arg_sets[i % k]."""
    barrier = threading.Barrier(n_threads)
    results = [None] * n_threads
    errors = []

    def worker(i):
        args, kwargs = arg_sets[i % len(arg_sets)]
        try:
            barrier.wait(timeout=timeout)
            results[i] = cls(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - reported to the main thread
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(n_threads)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + timeout
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    if any(t.is_alive() for t in threads):
        pytest.fail(f'Timeout after {timeout}s waiting for threads: possible deadlock in Singleton construction')
    assert not errors, 'Worker errors: {!r}'.format(errors)
    return results


def _check(name, n_threads, n_sets):
    make_args, real_body = CASES[name]
    cls = _registry_classes()[name]
    n_sets = 1 if name in NO_ARGS else min(n_sets, n_threads)
    arg_sets = [make_args(i) for i in range(n_sets)]
    with _counted(cls, real_body) as calls:
        results = _run_threads(cls, n_threads, arg_sets)
        by_set = [[r for i, r in enumerate(results) if i % n_sets == s] for s in range(n_sets)]
        representatives = []
        for group in by_set:
            assert all(r is group[0] for r in group), f'{name}: threads got different instances for identical arguments'
            representatives.append(group[0])
        assert len({id(r) for r in representatives}) == n_sets, f'{name}: distinct arguments must yield distinct instances'
        assert len(calls) == n_sets, f'{name}: constructor body ran {len(calls)} times, expected {n_sets}'
        assert len(set(calls)) == n_sets


@pytest.mark.parametrize('name', sorted(CASES))
def test_fixed_example_eight_threads(name):
    _check(name, n_threads=8, n_sets=2)


@pytest.mark.parametrize('name', sorted(CASES))
# Feature: numba-performance-parallelization, Property 5: Singleton uniqueness under concurrent construction
# **Validates: Requirements 5.4, 5.6**
@settings(max_examples=15, deadline=None)
@given(n_threads=st.integers(min_value=2, max_value=64), n_sets=st.integers(min_value=1, max_value=4))
def test_singleton_uniqueness_under_concurrent_construction(name, n_threads, n_sets):
    _check(name, n_threads, n_sets)


def test_deadlock_is_reported_on_timeout():
    """A thread that never finishes makes the helper fail with a deadlock message."""
    release = threading.Event()

    class Blocker:
        def __init__(self):
            release.wait(5)

    try:
        with pytest.raises(pytest.fail.Exception, match='possible deadlock'):
            _run_threads(Blocker, 2, [((), {})], timeout=0.3)
    finally:
        release.set()
