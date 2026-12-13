"""One ``Terminology`` instance must be safe when two threads use it at once.

The instance holds one DuckDB connection, which keeps one result set at a
time. Two overlapping calls used to interleave: with two threads, 10 of 24
answers were rows of another call and 8 raised. The instance now serves one
call at a time.

The fake engine below has exactly that weakness: one slot that every call
overwrites on entry and reads on exit. A correct answer therefore needs the
call to run alone.
"""

from __future__ import annotations

import threading
import time

import pytest

from medterm4ds.client import Terminology
from medterm4ds.core.models import CodeInfo, CodeRef
from medterm4ds.engines.api.engine import RemoteApiEngine


def _info(code: str) -> CodeInfo:
    return CodeInfo(code=CodeRef("SNOMEDCT_US", code), name=f"name of {code}", cui="C0", aui="A0", tty="PT",
                    suppress="N")


class _OneSlotEngine:
    """Answers from one slot that every call overwrites, like a bare connection."""

    def __init__(self) -> None:
        self.slot: str | None = None
        self.peak = 0
        self._inside = 0
        self._lock = threading.Lock()

    def get_code_infos(self, codes, **kwargs):
        with self._lock:
            self._inside += 1
            self.peak = max(self.peak, self._inside)
            self.slot = codes[0].code
        time.sleep(0.002)
        with self._lock:
            held = self.slot
            self._inside -= 1
        return [_info(held)] + [_info(c.code) for c in codes[1:]]

    def get_source_stats(self, *args, **kwargs):
        return []


def _lookups(instance: Terminology, prefix: str, n: int, results: list, errors: list):
    def worker() -> None:
        for i in range(n):
            try:
                info = instance.lookup("SNOMEDCT_US", f"{prefix}{i}")
                results.append((f"{prefix}{i}", info.code.code if info else None))
            except Exception as exc:  # noqa: BLE001 - the test reports every failure
                errors.append(f"{type(exc).__name__}: {exc}")

    return worker


def test_overlapping_calls_each_get_their_own_row():
    instance = Terminology(_OneSlotEngine())
    results: list = []
    errors: list = []
    threads = [threading.Thread(target=_lookups(instance, f"T{t}-", 25, results, errors)) for t in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert len(results) == 100
    wrong = sorted(pair for pair in results if pair[0] != pair[1])
    assert wrong == [], f"{len(wrong)} answers named another call's code"


def test_an_instance_serves_one_call_at_a_time():
    engine = _OneSlotEngine()
    instance = Terminology(engine)
    threads = [threading.Thread(target=_lookups(instance, f"T{t}-", 15, [], [])) for t in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert engine.peak == 1


class _MeetingEngine:
    """Every call waits for another call to arrive, then answers its own code."""

    def __init__(self) -> None:
        self.barrier = threading.Barrier(2, timeout=3)
        self.met = threading.Event()

    def get_code_infos(self, codes, **kwargs):
        try:
            self.barrier.wait()
            self.met.set()
        except threading.BrokenBarrierError:
            pass  # no second call arrived: the other instance is held back
        return [_info(codes[0].code)]

    def get_source_stats(self, *args, **kwargs):
        return []


def test_two_instances_do_not_wait_for_each_other():
    # The lock belongs to the instance: a call on one never holds the other.
    engine = _MeetingEngine()
    instances = [Terminology(engine), Terminology(engine)]
    errors: list = []

    def call(instance: Terminology) -> None:
        try:
            instance.lookup("SNOMEDCT_US", "x")
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=call, args=(instance,)) for instance in instances]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert engine.met.is_set(), "a call on the second instance waited for the first"


def test_a_public_method_may_call_another_of_the_same_instance():
    # A public method built on another public method runs on the thread that
    # already holds the lock; it must not wait for itself.
    instance = Terminology(_OneSlotEngine())
    done = threading.Event()

    def worker() -> None:
        # source_stats_df is built on source_stats; both are public.
        frame = instance.source_stats_df()
        assert len(frame) == 0
        done.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert done.wait(timeout=10)


class _SlowEngine(_OneSlotEngine):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []

    def get_code_infos(self, codes, **kwargs):
        self.events.append("lookup-start")
        try:
            return super().get_code_infos(codes, **kwargs)
        finally:
            self.events.append("lookup-end")


class _FakeConnection:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def close(self) -> None:
        self.events.append("close")


def test_close_waits_for_the_call_in_flight():
    engine = _SlowEngine()
    instance = Terminology(engine, connection=_FakeConnection(engine.events))
    worker = threading.Thread(target=lambda: instance.lookup("SNOMEDCT_US", "a"), daemon=True)
    worker.start()
    while "lookup-start" not in engine.events:
        time.sleep(0.001)
    closer = threading.Thread(target=instance.close, daemon=True)
    closer.start()
    worker.join(timeout=10)
    closer.join(timeout=10)
    assert engine.events == ["lookup-start", "lookup-end", "close"]


@pytest.mark.parametrize("method", ["lookup", "lookup_df", "search", "ancestors", "optimize", "close"])
def test_public_methods_carry_the_serialisation(method):
    # Every public method goes through the lock, today and when one is added.
    import inspect

    public = [name for name, member in inspect.getmembers(Terminology, callable)
              if not name.startswith("_")]
    assert method in public
    instance = Terminology(_OneSlotEngine())
    for name in public:
        assert getattr(instance, name).__wrapped__ is not None, f"{name} is not serialised"



class _RemoteLikeEngine(RemoteApiEngine):
    """Answers over HTTP like its base, with no shared state: its calls must
    overlap. Built without the base initialiser, so no transport is made."""

    def __init__(self) -> None:
        self.barrier = threading.Barrier(2, timeout=3)
        self.met = threading.Event()

    def get_source_stats(self, *args, **kwargs):
        try:
            self.barrier.wait()
            self.met.set()
        except threading.BrokenBarrierError:
            pass
        return []


def test_an_instance_over_a_non_local_engine_keeps_concurrent_calls():
    engine = _RemoteLikeEngine()
    instance = Terminology(engine)
    assert instance._call_lock is None
    errors = []

    def call() -> None:
        try:
            instance.source_stats()
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    assert engine.met.is_set(), "calls on a remote-style engine were queued"


def test_an_instance_built_without_init_gets_its_lock_on_the_first_call():
    # Tests and callers build a Terminology with object.__new__ to reach the
    # facade without a database; the first call must not fail on the lock.
    instance = object.__new__(Terminology)
    instance.engine = _OneSlotEngine()
    results: list = []
    errors: list = []
    threads = [threading.Thread(target=_lookups(instance, f"T{t}-", 25, results, errors)) for t in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert all(requested == answered for requested, answered in results)
    assert instance.engine.peak == 1


def test_an_instance_built_without_init_over_a_remote_engine_gets_no_lock():
    instance = object.__new__(Terminology)
    instance.engine = _RemoteLikeEngine()
    assert instance.source_stats() == []
    assert instance._call_lock is None
