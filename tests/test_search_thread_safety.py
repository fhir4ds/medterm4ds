"""Thread-safety of native inference seams (FHIR4-22).

Contract: one ``SemanticSearchEngine`` serializes its tokenizer and its
forward pass. torch inference and the HF fast tokenizer are invoked from
one thread at a time per engine, so a host that calls the library from its
own threads (the fhir4ds in-process adapter, FHIR4-23) gets bounded native
work and results that do not depend on how many callers are active.

History, so nobody re-derives it: these tests were written when transient
TypeErrors in unrelated pure-Python frames and segfaults under load were
attributed to concurrent native inference. That attribution was refuted on
2026-11-27: a core dump showed a bytecode instruction executing twice with
memory intact, a fault below the interpreter on one development host (see
the dev-box-fault gotcha in AGENTS.md). The lock stays as a design
guarantee; it is not a fix for that fault.

The first version of these tests never exercised the forward pass: its fake
tokenizer output had no mapping protocol, so ``self._model(**inputs)``
raised TypeError in every worker thread and only the tokenizer half of the
contract was measured. The fakes below are a mapping of real tensors, each
stage is counted, and the tests assert that both stages ran.
"""

from __future__ import annotations

import threading
import time

import pytest

from medterm4ds.engines.fhir.semantic import SemanticSearchEngine


class _ConcurrencyProbe:
    """Records, per stage, the peak number of concurrent entries and the total."""

    def __init__(self) -> None:
        self.current: dict[str, int] = {}
        self.peak: dict[str, int] = {}
        self.count: dict[str, int] = {}
        self._lock = threading.Lock()

    def enter(self, stage: str) -> None:
        with self._lock:
            self.current[stage] = self.current.get(stage, 0) + 1
            self.peak[stage] = max(self.peak.get(stage, 0), self.current[stage])
            self.count[stage] = self.count.get(stage, 0) + 1

    def exit(self, stage: str) -> None:
        with self._lock:
            self.current[stage] -= 1


def _hidden() -> object:
    import torch

    return torch.zeros((1, 4, 8))


class _FakeInputs(dict):
    """What an HF tokenizer returns: a mapping of tensors, with ``to``."""

    def to(self, device):  # noqa: ANN001, ANN201 — torch-callable shape
        return self


class _FakeOutput:
    def __init__(self, hidden: object) -> None:
        self.last_hidden_state = hidden


class _FakeTokenizer:
    def __init__(self, probe: _ConcurrencyProbe, hold: float) -> None:
        self._probe = probe
        self._hold = hold

    def __call__(self, text, **kwargs):  # noqa: ANN001, ANN201
        self._probe.enter("call")
        self._probe.enter("tokenizer")
        time.sleep(self._hold)
        self._probe.exit("tokenizer")
        return _FakeInputs(input_ids=_hidden())


class _FakeModel:
    device = "cpu"

    def __init__(self, probe: _ConcurrencyProbe, hold: float) -> None:
        self._probe = probe
        self._hold = hold

    def __call__(self, **inputs):  # noqa: ANN003, ANN201
        assert isinstance(inputs, dict) or hasattr(inputs, "keys"), "tokenizer output must be a mapping"
        self._probe.enter("forward")
        time.sleep(self._hold)
        self._probe.exit("forward")
        self._probe.exit("call")
        return _FakeOutput(_hidden())


def _loaded_engine(hold: float = 0.05) -> tuple[SemanticSearchEngine, _ConcurrencyProbe]:
    engine = SemanticSearchEngine(model_dir="/nonexistent")
    probe = _ConcurrencyProbe()
    engine._tokenizer = _FakeTokenizer(probe, hold)  # noqa: SLF001 — test seam
    engine._model = _FakeModel(probe, hold)  # noqa: SLF001 — test seam
    engine._loaded = True  # noqa: SLF001 — bypass disk layout
    return engine, probe


def _run_threads(n: int, target) -> list[str]:
    """Run ``target`` on ``n`` threads released together; returns their errors."""
    errors: list[str] = []
    barrier = threading.Barrier(n)

    def worker() -> None:
        try:
            barrier.wait(timeout=30)
            target()
        except BaseException as exc:  # noqa: BLE001 — a worker error is the finding
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "a worker thread hung"
    return errors


def test_embed_serializes_concurrent_tokenizer_and_forward() -> None:
    """Concurrent _embed calls must not overlap in tokenizer or forward."""
    engine, probe = _loaded_engine()

    def target() -> None:
        engine._embed("query")  # noqa: SLF001 — the seam under contract

    errors = _run_threads(8, target)
    assert not errors, f"_embed raised in a worker thread: {errors}"
    # Both stages ran once per call: the forward pass is measured, not skipped.
    assert probe.count == {"call": 8, "tokenizer": 8, "forward": 8}
    # One thread at a time in each stage, and no call inside another call.
    assert probe.peak == {"call": 1, "tokenizer": 1, "forward": 1}, (
        f"tokenizer/forward overlapped (peak={probe.peak}): concurrent native "
        "inference on one engine (FHIR4-22)"
    )


def test_ensure_loaded_raises_named_error_not_attribute_error() -> None:
    """_ensure_loaded must fail with its documented RuntimeError.

    FHIR4-51 round 1: a bad edit made _ensure_loaded acquire
    ``self._load_lock`` — an attribute that does not exist — so every
    semantic/hybrid search raised AttributeError, which adapters
    swallowed into empty results (a benchmark 'clean' that coded
    nothing). The guard failures must be the named RuntimeError about
    the missing model dir, never an AttributeError on the engine.
    """
    engine = SemanticSearchEngine(model_dir="/nonexistent")
    with pytest.raises(RuntimeError, match="SapBERT model"):
        engine._ensure_loaded()  # noqa: SLF001 — the seam under contract


def test_embed_batch_serializes_concurrent_batches() -> None:
    """Concurrent embed_batch calls must not overlap in tokenizer or forward."""
    engine, probe = _loaded_engine()

    def target() -> None:
        engine.embed_batch(["a", "b", "c"])

    errors = _run_threads(4, target)
    assert not errors, f"embed_batch raised in a worker thread: {errors}"
    assert probe.count == {"call": 4, "tokenizer": 4, "forward": 4}
    assert probe.peak == {"call": 1, "tokenizer": 1, "forward": 1}, (
        f"tokenizer/forward overlapped (peak={probe.peak}): concurrent native "
        "inference on one engine (FHIR4-22)"
    )


def test_unserialized_stages_are_detected() -> None:
    """The probe has teeth: two stages run without a lock are seen to overlap.

    A test that cannot fail measures nothing. The same fakes, driven through
    the tokenizer and the model with no lock between them, must report a
    peak of one per thread in every stage, which is what the two tests above
    assert against.
    """
    engine, probe = _loaded_engine()

    def target() -> None:
        # The two stages of _embed_locked, run without the lock.
        inputs = engine._tokenizer("query", return_tensors="pt")  # noqa: SLF001 — test seam
        engine._model(**inputs)  # noqa: SLF001 — test seam

    _run_threads(8, target)
    assert probe.count == {"call": 8, "tokenizer": 8, "forward": 8}
    assert probe.peak == {"call": 8, "tokenizer": 8, "forward": 8}


def test_ensure_canonical_loads_exactly_once_under_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent _ensure_canonical must run the load body exactly once.

    CR2-001: the associations $translate path added a concurrent consumer
    of the canonical index (code_to_canonical_id) alongside the search /
    lookup paths; an unlocked lazy init double-loads and can expose a
    partially-built index (transient result=false empty).
    """
    from medterm4ds.services.search import SearchService

    service = SearchService.__new__(SearchService)
    service._canonical_loaded = False
    service._canonical_lock = threading.Lock()  # CR-015: one lock per resource
    calls = []

    def fake_load(service_self) -> None:  # noqa: ANN001, ANN202
        if service_self._canonical_loaded:  # double-check under the lock
            return
        calls.append(threading.get_ident())
        time.sleep(0.05)
        service_self._canonical_loaded = True

    monkeypatch.setattr(SearchService, "_ensure_canonical_locked", fake_load)
    start = threading.Barrier(8)

    def worker() -> None:
        start.wait()
        service._ensure_canonical()  # noqa: SLF001 — the seam under contract

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(calls) == 1, f"canonical load body ran {len(calls)}x (expected exactly 1)"


def test_ensure_bm25_loads_exactly_once_under_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent _ensure_bm25 must run the load body exactly once."""
    from medterm4ds.services.search import SearchService

    service = SearchService.__new__(SearchService)  # skip __init__ env resolution
    service._bm25_loaded = False  # noqa: SLF001 — test seam
    service._bm25_lock = threading.Lock()  # noqa: SLF001 — test seam (CR-015: one lock per resource)
    service._bm25_indexes = {}  # noqa: SLF001 — test seam
    calls = []

    def fake_load(service_self) -> None:  # noqa: ANN001, ANN202
        if service_self._bm25_loaded:  # double-check under the lock (real body's first step)
            return
        calls.append(threading.get_ident())
        time.sleep(0.05)
        service_self._bm25_loaded = True

    monkeypatch.setattr(SearchService, "_ensure_bm25_locked", fake_load)
    start = threading.Barrier(8)

    def worker() -> None:
        start.wait()
        service._ensure_bm25()  # noqa: SLF001 — the seam under contract

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(calls) == 1, f"BM25 load body ran {len(calls)}x (expected exactly 1)"


def test_ensure_semantic_creates_exactly_once_under_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent _ensure_semantic must construct the engine exactly once.

    The semantic engine is created lazily by the first semantic, hybrid or
    canonical search. The creation was a plain check-then-set: callers that
    arrived together each built an engine and each loaded SapBERT into it
    (memory and time multiplied by the number of callers), and the last
    writer's engine survived, which later callers then loaded again. The BM25
    and canonical loads already double-check under their own locks (one lock
    per resource since CR-015; ``_ensure_lock`` used to cover all four).
    """
    from medterm4ds.services import search as search_module
    from medterm4ds.services.search import SearchService

    constructed: list[int] = []
    engines: list[int] = []
    lock = threading.Lock()

    class FakeEngine:
        def __init__(self, *args, **kwargs) -> None:
            constructed.append(threading.get_ident())
            time.sleep(0.02)

    def slow_layouts(self):  # stands for the filesystem and manifest reads of a first call
        time.sleep(0.05)
        return "/model", "/index"

    monkeypatch.setattr("medterm4ds.engines.fhir.semantic.SemanticSearchEngine", FakeEngine)
    monkeypatch.setattr(SearchService, "_resolve_semantic_layouts", slow_layouts)
    monkeypatch.setattr(search_module, "_resolve_terminology", lambda: None)

    service = SearchService.__new__(SearchService)
    service._semantic_engine = None
    service._semantic_lock = threading.Lock()  # CR-015: one lock per resource

    def target() -> None:
        engine = service._ensure_semantic()  # noqa: SLF001 — the seam under contract
        with lock:
            engines.append(id(engine))

    errors = _run_threads(16, target)
    assert not errors, f"_ensure_semantic raised in a worker thread: {errors}"
    assert len(constructed) == 1, f"semantic engine constructed {len(constructed)}x (expected exactly 1)"
    assert len(set(engines)) == 1, "callers were handed different engines"
