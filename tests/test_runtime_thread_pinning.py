"""Tests for native thread-pool pinning (core.runtime.apply_thread_pinning).

FHIR4-51: the knob is opt-in. Unset, medterm4ds leaves the torch/faiss
pools and the DuckDB connections it opens at their own defaults;
MEDTERM4DS_NATIVE_THREADS=N sizes all of them.
"""

from __future__ import annotations

import importlib
import importlib.util
import os

import pytest

import medterm4ds.core.runtime as runtime


@pytest.fixture(autouse=True)
def _reset_latch():
    runtime._applied = None
    yield
    runtime._applied = None


def _clear_knob(monkeypatch):
    monkeypatch.delenv("MEDTERM4DS_NATIVE_THREADS", raising=False)
    for var in runtime._FORWARDED_VARS:
        monkeypatch.delenv(var, raising=False)


def _spy_pool_apis(monkeypatch) -> list[str]:
    """Record pin calls instead of resizing this pytest process's pools."""
    calls: list[str] = []
    if importlib.util.find_spec("torch") is not None:
        import torch

        monkeypatch.setattr(
            torch, "set_num_threads", lambda n: calls.append(f"torch threads={n}")
        )
        monkeypatch.setattr(
            torch, "set_num_interop_threads", lambda n: calls.append(f"torch interop={n}")
        )
    if importlib.util.find_spec("faiss") is not None:
        import faiss

        monkeypatch.setattr(
            faiss, "omp_set_num_threads", lambda n: calls.append(f"faiss threads={n}")
        )
    return calls


def test_default_does_not_pin(monkeypatch):
    _clear_knob(monkeypatch)
    calls = _spy_pool_apis(monkeypatch)
    assert runtime.apply_thread_pinning() is None
    assert calls == []
    for var in runtime._FORWARDED_VARS:
        assert os.environ.get(var) is None


def test_explicit_value_pins_every_pool_and_is_forwarded(monkeypatch):
    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "2")
    calls = _spy_pool_apis(monkeypatch)
    assert runtime.apply_thread_pinning() == 2
    expected = []
    if importlib.util.find_spec("torch") is not None:
        expected += ["torch threads=2", "torch interop=2"]
    if importlib.util.find_spec("faiss") is not None:
        expected += ["faiss threads=2"]
    assert calls == expected
    for var in runtime._FORWARDED_VARS:
        assert os.environ[var] == "2"


def test_explicit_pin_takes_effect_in_torch(monkeypatch):
    """Guard against a silently skipped pin: the real pool must change.

    The interop pool cannot be restored (torch sets it once), so this
    test leaves it at 2 for the rest of the pytest process.
    """
    pytest.importorskip("torch")
    import torch

    before = torch.get_num_threads()
    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "2")
    try:
        assert runtime.apply_thread_pinning() == 2
        assert torch.get_num_threads() == 2
    finally:
        torch.set_num_threads(before)


def test_zero_is_not_a_pin(monkeypatch):
    _clear_knob(monkeypatch)
    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "0")
    calls = _spy_pool_apis(monkeypatch)
    assert runtime.apply_thread_pinning() is None
    assert calls == []
    for var in runtime._FORWARDED_VARS:
        assert os.environ.get(var) is None


def test_invalid_value_raises_named_error(monkeypatch):
    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "abc")
    with pytest.raises(ValueError, match="MEDTERM4DS_NATIVE_THREADS"):
        runtime.apply_thread_pinning()


def test_negative_value_raises_named_error(monkeypatch):
    """0 is the only value that means "off"; a negative one is a typo."""
    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "-1")
    with pytest.raises(ValueError, match="MEDTERM4DS_NATIVE_THREADS"):
        runtime.apply_thread_pinning()


def test_pin_is_latched_after_the_first_call(monkeypatch):
    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "2")
    calls = _spy_pool_apis(monkeypatch)
    assert runtime.apply_thread_pinning() == 2
    first_load = list(calls)
    assert first_load
    # Engines call this on every load; a later env change must not
    # re-pin a pool the first load already sized.
    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "8")
    assert runtime.apply_thread_pinning() == 2
    assert calls == first_load


def test_module_reimport_does_not_crash():
    importlib.reload(runtime)


def test_native_thread_count_no_ml_import(monkeypatch):
    """DuckDB-only paths must resolve the pin without importing torch.

    The eviction must be undone afterwards: torch's C extensions stay
    initialised, so a later re-import re-runs ``torch/__init__.py`` over
    them and fails — every later test that touches torch would break.
    """
    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "3")
    import sys

    monkeypatch.delitem(sys.modules, "torch", raising=False)
    assert runtime.native_thread_count() == 3
    assert "torch" not in sys.modules


def test_no_ml_import_check_leaves_torch_module_cache_intact():
    """The no-import check must not evict a live torch for the rest of the run.

    FHIR4-51: a bare ``sys.modules.pop("torch")`` removed an
    already-initialised torch from the module cache. The next
    ``import torch`` then re-ran ``torch/__init__.py`` over its loaded C
    extensions and died at ``torch.library.Library("triton", "DEF")``
    ("Only a single TORCH_LIBRARY can be used to register the namespace
    triton"), so test_search_thread_safety.py failed whenever pytest ran
    it after this file.
    """
    try:
        import torch
    except ImportError:
        pytest.skip("torch not installed")
    import sys

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("MEDTERM4DS_NATIVE_THREADS", "3")
        test_native_thread_count_no_ml_import(mp)
    assert sys.modules.get("torch") is torch
    assert importlib.import_module("torch") is torch


def test_duckdb_thread_config_follows_the_knob(monkeypatch):
    _clear_knob(monkeypatch)
    assert runtime.duckdb_thread_config() is None
    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "0")
    assert runtime.duckdb_thread_config() is None
    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "3")
    assert runtime.duckdb_thread_config() == {"threads": 3}


def test_ancestor_fallback_sizes_duckdb_only_when_opted_in(monkeypatch, tmp_path):
    """The hybrid path's per-query ancestor-fallback connection follows the knob.

    With the knob unset it is opened with no config, exactly as before
    the knob existed.
    """
    from types import SimpleNamespace

    import medterm4ds.services.search as search_mod

    svc = search_mod.SearchService.__new__(search_mod.SearchService)  # bypass init

    def fake_semantic(query, categories=None, *, sources=None, count=20):
        return [SimpleNamespace(code="1234", score=0.9)]

    # The fallback over-fetches through the unbounded body of ``semantic``.
    svc._semantic_impl = fake_semantic  # type: ignore[method-assign]
    svc._ensure_semantic = lambda: SimpleNamespace(
        _ensure_loaded=lambda: None
    )
    monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(tmp_path / "umls.duckdb"))
    _clear_knob(monkeypatch)

    configs: list = []

    class _FakeCon:
        def execute(self, *a, **k):
            # fetchone answers the schema probes (closure table, LAT column)
            return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

        def close(self):
            pass

    def fake_connect(path, read_only=None, config=None):
        configs.append(config)
        return _FakeCon()

    monkeypatch.setattr("duckdb.connect", fake_connect)

    assert svc._ancestor_fallback("query") == []
    assert configs == [None]

    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "2")
    assert svc._ancestor_fallback("query") == []
    assert configs == [None, {"threads": 2}]


def test_client_connect_leaves_duckdb_default_unless_opted_in(tmp_path, monkeypatch):
    """mt.connect() with a threads=None profile follows the knob only.

    Unset, the engine connection keeps DuckDB's own default.
    """
    import duckdb

    import medterm4ds as mt

    db = tmp_path / "lib.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE t AS SELECT 42 AS x")
    con.close()

    _clear_knob(monkeypatch)
    monkeypatch.delenv("MEDTERM4DS_THREADS", raising=False)

    def engine_threads() -> int:
        with mt.connect(str(db), memory_profile="balanced") as t:
            return int(
                t._connection.execute(  # noqa: SLF001 — seam under test
                    "SELECT current_setting('threads')"
                ).fetchone()[0]
            )

    duckdb_default = duckdb.connect().execute(
        "SELECT current_setting('threads')"
    ).fetchone()[0]
    assert engine_threads() == int(duckdb_default)

    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "1")
    assert engine_threads() == 1


def test_open_duckdb_engine_passes_threads_at_connect(tmp_path, monkeypatch):
    """A configured thread count reaches duckdb.connect itself.

    The post-connect PRAGMA alone would let duckdb.connect() start the
    pool at DuckDB's default and resize it afterwards.
    """
    import duckdb

    from medterm4ds.client import open_duckdb_engine

    db = tmp_path / "kw.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE t AS SELECT 1 AS x")
    con.close()

    captured: dict = {}
    real_connect = duckdb.connect

    def spy_connect(path, **kwargs):
        captured.clear()
        captured.update(kwargs)
        return real_connect(path, **kwargs)

    monkeypatch.setattr("duckdb.connect", spy_connect)
    _clear_knob(monkeypatch)

    con, _engine = open_duckdb_engine(str(db), read_only=True)
    con.close()
    assert "config" not in captured

    monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "1")
    con, _engine = open_duckdb_engine(str(db), read_only=True)
    con.close()
    assert captured["config"] == {"threads": 1}


def test_semantic_load_applies_the_pin_before_the_model_import(monkeypatch, tmp_path):
    """The engine load calls the pin exactly once, before transformers loads.

    The pin has to precede the native imports it sizes. The heavy stack
    is stubbed so the test needs no model weights.
    """
    import sys
    from types import ModuleType, SimpleNamespace

    from medterm4ds.engines.fhir.semantic import SemanticSearchEngine

    events: list[str] = []
    monkeypatch.setattr(runtime, "apply_thread_pinning", lambda: events.append("pin"))

    def load_model(path):
        events.append("model")
        return SimpleNamespace(eval=lambda: None, to=lambda device: None)

    transformers = ModuleType("transformers")
    transformers.AutoTokenizer = SimpleNamespace(from_pretrained=lambda path: object())
    transformers.AutoModel = SimpleNamespace(from_pretrained=load_model)
    monkeypatch.setitem(sys.modules, "transformers", transformers)
    monkeypatch.setitem(sys.modules, "faiss", ModuleType("faiss"))

    model_dir = tmp_path / "sapbert"
    model_dir.mkdir()
    (model_dir / "model.safetensors").touch()
    (model_dir / "config.json").touch()
    engine = SemanticSearchEngine(model_dir=model_dir, device="cpu")

    engine._ensure_loaded()  # noqa: SLF001 — the seam under test

    assert engine._loaded  # noqa: SLF001
    assert events == ["pin", "model"]


def test_gliner_load_applies_the_pin_before_the_import():
    """The pin exports the thread variables; `from gliner import GLiNER`
    loads torch, and the OpenMP runtime reads them when it starts. With the
    pin after the import the export arrived too late, so an operator who set
    MEDTERM4DS_NATIVE_THREADS got no pin on the extraction path."""
    import ast
    from pathlib import Path

    import medterm4ds.services.extraction as extraction

    tree = ast.parse(Path(extraction.__file__).read_text())
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        imports = [
            node.lineno
            for node in ast.walk(function)
            if isinstance(node, ast.ImportFrom) and node.module == "gliner"
        ]
        if not imports:
            continue
        pins = [
            node.lineno
            for node in ast.walk(function)
            if isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "apply_thread_pinning"
        ]
        assert pins, f"{function.name} imports GLiNER without applying the pin"
        assert max(pins) < min(imports), f"{function.name} imports GLiNER before the pin"
        return
    raise AssertionError("no function in services/extraction.py imports GLiNER")
