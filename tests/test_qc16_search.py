"""QC-06 search regressions (EV5648 SKEPTIC, EV5649 HISTORIAN, EV5650 EXPLORER).

Every test runs on a synthetic BM25 index (no model, no network, no live
database). Tests that need a ``SearchService`` share the module singleton so
the facade, MCP and module entry points all reach the same synthetic service.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import duckdb
import pytest
from test_search_ranking import _build_index

from medterm4ds.services import search as search_mod
from medterm4ds.services.search import SearchService

CATEGORY_DOCS = {
    "condition": [{"code": "73211009", "system": "snomedct_us", "name": "Diabetes mellitus"}],
    "lab": [{"code": "L1", "system": "lnc", "name": "Glucose"}],
    "medication": [{"code": "6809", "system": "rxnorm", "name": "metformin"}],
}
SYSTEMS = {"snomedct_us": "SNOMEDCT_US", "lnc": "LNC", "rxnorm": "RXNORM"}
SNOMED_URI = "http://snomed.info/sct"


def _tiny_db(path: Path) -> None:
    """mrconso with one preferred atom per synthetic index document."""
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,"
        " SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR, LAT VARCHAR)"
    )
    for docs in CATEGORY_DOCS.values():
        for doc in docs:
            con.execute(
                "INSERT INTO mrconso VALUES (?, 'PT', ?, ?, 'N', ?, ?, 'ENG')",
                (doc["code"], doc["name"], f"A{doc['code']}", SYSTEMS[doc["system"]], f"C{doc['code']}"),
            )
    con.close()


@pytest.fixture()
def svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SearchService:
    for cat, docs in CATEGORY_DOCS.items():
        (tmp_path / f"{cat}_bm25.json").write_text(json.dumps(_build_index(cat, docs)))
    service = SearchService(
        search_index_dir=str(tmp_path),
        embedding_model_dir=str(tmp_path / "no_model"),
    )
    monkeypatch.setattr(search_mod, "_service", service)

    class _StubSemantic:
        def search(self, query, *, categories=None, top_k=20):
            return [{"system": "snomedct_us", "code": "73211009", "display": "Diabetes mellitus",
                     "score": 0.95, "match_grade": "certain", "category": "condition"}]

    class _StubEngine(_StubSemantic):
        def _ensure_loaded(self) -> None:
            pass

    service._semantic_engine = _StubEngine()
    service._ensure_semantic = lambda: service._semantic_engine
    return service


def _fhir_app(tmp_path: Path):
    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    db_path = tmp_path / "umls.duckdb"
    _tiny_db(db_path)
    return create_fhir_app(
        FhirApiSettings(db_path=db_path, memory_profile="low",
                        search_index_dir=str(tmp_path / "no_index"), prepare_cache=False)
    )


def _post(client, params: list[dict]):
    # ``ensure_ascii`` keeps a lone surrogate as the JSON escape a client
    # would send (``"\ud800"``); bytes cannot carry one.
    body = json.dumps({"resourceType": "Parameters", "parameter": params}).encode()
    return client.post(
        "/fhir/CodeSystem/$search", content=body,
        headers={"content-type": "application/fhir+json"},
    )


def _p(name: str, value) -> dict:
    key = {"str": "valueString", "int": "valueInteger"}[value[0]]
    return {"name": name, key: value[1]}


class TestEv5649_3AncestorFallbackConnects:
    """The fallback passed ``config=None`` to ``duckdb.connect`` (TypeError on
    duckdb 1.5.3) and the broad except reported a programming error as an
    operator problem, so `broader` results were dead wherever MEDTERM4DS_DB
    is set."""

    @pytest.fixture()
    def fallback(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        db = tmp_path / "umls.duckdb"
        con = duckdb.connect(str(db))
        con.execute("CREATE SCHEMA mt4ds")
        con.execute("CREATE TABLE mt4ds.walk_closure_limited (source VARCHAR, from_code VARCHAR, to_code VARCHAR, depth INT)")
        con.execute("CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR, SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR, LAT VARCHAR)")
        con.execute("INSERT INTO mt4ds.walk_closure_limited VALUES ('SNOMEDCT_US','111','222',1)")
        con.execute("INSERT INTO mrconso VALUES ('222','PT','Parent','A222','N','SNOMEDCT_US','C222','ENG')")
        con.execute("INSERT INTO mrconso VALUES ('parent','PT','Parent','MP222','N','MEDLINEPLUS','C222','ENG')")
        con.close()
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(db))
        monkeypatch.delenv("MEDTERM4DS_NATIVE_THREADS", raising=False)
        monkeypatch.delenv("MEDTERM4DS_DB", raising=False)

        service = SearchService.__new__(SearchService)
        seen: dict = {}

        class _Engine:
            def _ensure_loaded(self) -> None:
                pass

        service._ensure_semantic = lambda: _Engine()

        def semantic(query, *, sources=None, count=20, **_):
            seen["seed_count"] = count
            from medterm4ds.services.search import SearchResult
            return [SearchResult(code="111", source="SNOMEDCT_US", display="Child",
                                 score=0.9, match_grade="certain", category="condition")]

        service._semantic_impl = lambda query, categories, **kwargs: semantic(query, **kwargs)
        service._canonical_by_anchor = {("SNOMEDCT_US", "222"): "VAL-1"}
        service._canonical_by_id = {"VAL-1": {"canonical_id": "VAL-1", "domain": ["condition"],
                                               "anchor_system": "SNOMEDCT_US", "anchor_code": "222",
                                               "patient_friendly_name": "Parent"}}
        return service, seen

    def test_broader_rows_come_back_without_the_thread_pin(self, fallback):
        service, seen = fallback
        rows = service._ancestor_fallback("child of parent", count=3)
        assert [r.match_grade for r in rows] == ["broader"]
        assert rows[0].anchor_code == "222"
        # The seed pool is the service's own over-fetch, not a bounded page.
        assert seen["seed_count"] == 10  # max(count * 3, 10), unbounded by the page cap

    def test_connect_receives_no_config_keyword_when_unpinned(self, fallback, monkeypatch):
        service, _ = fallback
        real_connect = duckdb.connect
        kwargs_seen: list[dict] = []

        def spy(*args, **kwargs):
            kwargs_seen.append(dict(kwargs))
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(duckdb, "connect", spy)
        service._ancestor_fallback("child of parent", count=3)
        assert kwargs_seen and "config" not in kwargs_seen[0]
        assert kwargs_seen[0]["read_only"] is True

    def test_connect_receives_the_thread_pin_when_set(self, fallback, monkeypatch):
        service, _ = fallback
        monkeypatch.setenv("MEDTERM4DS_NATIVE_THREADS", "3")
        real_connect = duckdb.connect
        kwargs_seen: list[dict] = []

        def spy(*args, **kwargs):
            kwargs_seen.append(dict(kwargs))
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(duckdb, "connect", spy)
        service._ancestor_fallback("child of parent", count=3)
        assert kwargs_seen[0]["config"] == {"threads": 3}

    def test_an_unopenable_file_is_reported_with_its_cause(self, fallback, monkeypatch, caplog):
        service, _ = fallback
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", "/nonexistent/dir/x.duckdb")
        with caplog.at_level("WARNING"):
            rows = service._ancestor_fallback("child of parent", count=3)
        assert rows == []
        assert "IOException" in caplog.text and "/nonexistent/dir/x.duckdb" in caplog.text

    def test_a_programming_error_is_not_swallowed(self, fallback, monkeypatch):
        service, _ = fallback

        def broken(*args, **kwargs):
            raise TypeError("connect(): incompatible function arguments")

        monkeypatch.setattr(duckdb, "connect", broken)
        with pytest.raises(TypeError, match="incompatible function arguments"):
            service._ancestor_fallback("child of parent", count=3)


class TestEv5649_2LazyLoadsUnderTheLock:
    def test_ensure_concepts_reads_the_index_once_under_threads(self, tmp_path: Path, monkeypatch):
        import faiss

        index = faiss.IndexFlatIP(4)
        faiss.write_index(index, str(tmp_path / "anchors.faiss"))
        (tmp_path / "anchors_metadata.json").write_text(json.dumps([{"canonical_id": "VAL-1"}]))
        service = SearchService(
            search_index_dir=str(tmp_path / "idx"),
            embedding_model_dir=str(tmp_path / "no_model"),
            canonical_concepts_index=str(tmp_path / "anchors.faiss"),
            canonical_concepts_meta=str(tmp_path / "anchors_metadata.json"),
        )
        real_read = faiss.read_index
        calls: list[int] = []
        start = threading.Barrier(8)

        def slow_read(path):
            calls.append(1)
            time_sleep(0.05)
            return real_read(path)

        def time_sleep(seconds: float) -> None:
            import time
            time.sleep(seconds)

        monkeypatch.setattr(faiss, "read_index", slow_read)
        monkeypatch.setattr("medterm4ds.core.runtime.apply_thread_pinning", lambda: None)

        def worker() -> None:
            start.wait()
            service._ensure_concepts()

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert len(calls) == 1, f"canonical concepts index read {len(calls)}x (expected exactly 1)"
        assert service._concepts_meta == [{"canonical_id": "VAL-1"}]

    def test_get_search_service_builds_one_singleton_under_threads(self, monkeypatch):
        # Earlier tests in the full gate call importlib.reload(search_mod), so
        # patch the live search_mod.SearchService rather than the class bound
        # at collection time.
        monkeypatch.setattr(search_mod, "_service", None)
        built: list[int] = []
        live_cls = search_mod.SearchService
        real_init = live_cls.__init__
        start = threading.Barrier(8)

        def slow_init(self, *args, **kwargs):
            built.append(1)
            import time
            time.sleep(0.05)
            real_init(self, *args, **kwargs)

        monkeypatch.setattr(live_cls, "__init__", slow_init)
        got: list[SearchService] = []

        def worker() -> None:
            start.wait()
            got.append(search_mod.get_search_service())

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        try:
            assert len(built) == 1, f"SearchService built {len(built)}x (expected exactly 1)"
            assert len({id(s) for s in got}) == 1
        finally:
            search_mod.reset_search_service()


class TestEv5648_3CountBound:
    def test_the_fhir_route_cap_is_the_service_constant(self):
        import inspect

        from medterm4ds.apps import fhir_api

        src = inspect.getsource(fhir_api)
        assert "le=MAX_SEARCH_COUNT" in src and "max_value=MAX_SEARCH_COUNT" in src

    @pytest.mark.parametrize("mode", ["lexical", "semantic", "hybrid", "canonical"])
    def test_every_mode_rejects_count_above_the_cap(self, svc, mode):
        with pytest.raises(ValueError, match="count must be a positive integer at most 200"):
            svc.search("glucose", mode=mode, count=2**31)

    @pytest.mark.parametrize("mode", ["lexical", "semantic", "hybrid", "canonical"])
    def test_the_cap_itself_is_accepted(self, svc, mode):
        try:
            svc.search("glucose", mode=mode, count=200)
        except (RuntimeError, AttributeError) as exc:
            # The modes that need the installed model report it unavailable
            # here; what must not happen is the count being refused.
            assert "at most 200" not in str(exc)

    def test_canonical_batch_is_bounded_too(self, svc):
        with pytest.raises(ValueError, match="at most 200"):
            svc.canonical_batch(["glucose"], count=201)

    def test_the_module_entry_point_is_bounded(self):
        with pytest.raises(ValueError, match="at most 200"):
            search_mod.search("glucose", count=10**6)

    def test_mcp_rejects_count_above_the_cap(self, svc, tmp_path: Path):
        pytest.importorskip("fastmcp")
        from fastmcp import Client

        from medterm4ds.apps.mcp import McpRuntime, McpSettings, create_mcp_server

        db_path = tmp_path / "umls.duckdb"
        _tiny_db(db_path)
        runtime = McpRuntime(McpSettings(db_path=db_path, sources=("LNC",), memory_profile="low", prepare_cache=False))
        runtime.open()
        from fastmcp.exceptions import ToolError
        try:
            async def run():
                server = create_mcp_server(runtime=runtime)
                async with Client(server) as client:
                    return await client.call_tool("search", {"query": "glucose", "count": 10**6})
            with pytest.raises(ToolError, match="count must be a positive integer at most 200"):
                asyncio.run(run())
        finally:
            runtime.close()

    def test_mcp_serves_the_cap_itself(self, svc, tmp_path: Path):
        pytest.importorskip("fastmcp")
        from fastmcp import Client

        from medterm4ds.apps.mcp import McpRuntime, McpSettings, create_mcp_server

        db_path = tmp_path / "umls.duckdb"
        _tiny_db(db_path)
        runtime = McpRuntime(McpSettings(db_path=db_path, sources=("LNC",), memory_profile="low", prepare_cache=False))
        runtime.open()
        try:
            async def run():
                server = create_mcp_server(runtime=runtime)
                async with Client(server) as client:
                    return await client.call_tool("search", {"query": "glucose", "count": 200})
            payload = asyncio.run(run()).data
        finally:
            runtime.close()
        assert [r["code"] for r in payload["results"]] == ["L1"]


class TestEv5648_2LoneSurrogate:
    @pytest.mark.parametrize("mode", ["lexical", "semantic", "hybrid", "canonical"])
    def test_the_service_names_the_query(self, svc, mode):
        with pytest.raises(ValueError, match="surrogate"):
            svc.search("\ud800", mode=mode)

    def test_post_answers_a_fhir_operation_outcome(self, tmp_path: Path, monkeypatch):
        from starlette.testclient import TestClient

        class _Stub:
            def ensure_lexical(self):
                return True

            def ensure_semantic(self):
                return True

            def search(self, query_text, **kwargs):
                raise ValueError("query contains a lone UTF-16 surrogate (U+D800)")

            def canonical(self, query_text, **kwargs):
                raise ValueError("query contains a lone UTF-16 surrogate (U+D800)")

        monkeypatch.setattr(search_mod, "get_search_service", lambda: _Stub())
        monkeypatch.setattr("medterm4ds.services.search.get_search_service", lambda: _Stub())
        with TestClient(_fhir_app(tmp_path), raise_server_exceptions=False) as client:
            for mode in ("semantic", "hybrid", "canonical"):
                resp = _post(client, [
                    {"name": "query", "valueString": "\ud800"},
                    {"name": "searchMode", "valueString": mode},
                ])
                assert resp.status_code == 400, (mode, resp.status_code)
                assert resp.headers["content-type"].startswith("application/fhir+json")
                body = resp.json()
                assert body["resourceType"] == "OperationOutcome"
                assert "surrogate" in json.dumps(body)


class TestEv5648_1PostEmptySystem:
    def test_post_rejects_an_empty_system_like_get(self, tmp_path: Path, monkeypatch):
        from starlette.testclient import TestClient

        calls: list[list | None] = []

        from medterm4ds.services.search import SearchResult
        class _Stub:
            def ensure_lexical(self):
                return True

            def ensure_semantic(self):
                return True

            def search(self, query_text, *, sources=None, **kwargs):
                calls.append(sources)
                return [SearchResult(code="73211009", source="SNOMEDCT_US", display="Diabetes mellitus",
                                     score=1.0, match_grade="certain", category="condition")]

        monkeypatch.setattr(search_mod, "get_search_service", lambda: _Stub())
        monkeypatch.setattr("medterm4ds.services.search.get_search_service", lambda: _Stub())
        with TestClient(_fhir_app(tmp_path)) as client:
            resp = _post(client, [
                {"name": "query", "valueString": "insulin"},
                {"name": "system", "valueString": ""},
            ])
            assert resp.status_code == 400
            assert resp.headers["content-type"].startswith("application/fhir+json")
            assert resp.json()["resourceType"] == "OperationOutcome"
            assert "system must not be empty" in json.dumps(resp.json())
            assert calls == [], "the request must not reach the search service"

            ok = _post(client, [{"name": "query", "valueString": "insulin"},
                                {"name": "system", "valueString": SNOMED_URI}])
            assert ok.status_code == 200 and calls == [["SNOMEDCT_US"]]
            assert ok.json()["total"] == 1
            # Absent (not empty) still means every system.
            assert _post(client, [{"name": "query", "valueString": "insulin"}]).status_code == 200
            assert calls[-1] is None


class TestEv5648_4NonStringSourceEntry:
    def test_a_mixed_list_is_a_named_type_error(self):
        with pytest.raises(TypeError, match=r"sources\[1\] must be a string, got int"):
            search_mod.search("insulin", sources=["RXNORM", 42])

    def test_the_direct_service_names_it_too(self, svc):
        with pytest.raises(TypeError, match=r"sources\[1\] must be a string, got int"):
            svc.lexical("insulin", sources=["RXNORM", 42])


class TestEv5649_1SourceMapNames:
    @pytest.mark.parametrize("name", ["SNOMED CT", "SNOMEDCT", "SNOMED"])
    def test_snomed_names_widen_to_the_sab(self, name):
        from medterm4ds.core.normalize import expand_source_aliases
        assert "SNOMEDCT_US" in expand_source_aliases([name])

    @pytest.mark.parametrize("name,sab", [("RXN", "RXNORM"), ("ICD-10-CM", "ICD10CM"), ("LOINC", "LNC"), ("MESH", "MSH")])
    def test_library_names_widen_to_the_sab(self, name, sab):
        from medterm4ds.core.normalize import expand_source_aliases
        assert sab in expand_source_aliases([name])

    @pytest.mark.parametrize("mode", ["lexical", "semantic", "hybrid"])
    def test_the_legacy_served_modes_find_snomed_rows(self, svc, mode):
        rows = svc.search("diabetes", mode=mode, sources=["SNOMED CT"])
        assert [r.code for r in rows] == ["73211009"]

    def test_every_source_map_name_resolves_the_same_categories_as_its_sab(self):
        from medterm4ds.core.normalize import SOURCE_MAP, expand_source_aliases
        for name, sab in SOURCE_MAP.items():
            assert expand_source_aliases([name]) == expand_source_aliases([sab]), name

    def test_every_source_map_name_reaches_the_same_category_indexes(self, svc):
        """A library name resolves to the same category indexes as its SAB."""
        from medterm4ds.core.normalize import SOURCE_MAP
        for name, sab in SOURCE_MAP.items():
            assert svc._resolve_categories([name]) == svc._resolve_categories([sab]), name


class TestEv5648_5FacadeSearch:
    @pytest.fixture()
    def terms(self, tmp_path: Path):
        from medterm4ds.client import Terminology
        from medterm4ds.engines.duckdb import LocalDuckDBEngine

        db_path = tmp_path / "umls.duckdb"
        _tiny_db(db_path)
        return Terminology(LocalDuckDBEngine(duckdb.connect(str(db_path))))

    @pytest.mark.parametrize("mode", ["", " "])
    def test_a_blank_mode_is_rejected_like_any_unknown_mode(self, terms, mode):
        with pytest.raises(ValueError, match="Unknown search mode"):
            terms.search("insulin", mode=mode, limit=3)

    def test_result_types_is_forwarded(self, terms, svc):
        rows = terms.search("glucose", mode="lexical", result_types="lab", limit=3)
        assert [r.code for r in rows] == ["L1"]
        rows = terms.search("glucose", mode="lexical", result_types=["medication"], limit=3)
        assert rows == []

    def test_result_types_with_the_name_search_is_refused(self, terms):
        with pytest.raises(ValueError, match="result_types applies only"):
            terms.search("insulin", result_types=["lab"])


class TestEv5650_1ResultTypesCaseAndWhitespace:
    """FHIR and Python accept ``LAB`` / ``' Lab '``; the MCP and CLI adapters
    tested the raw spelling against the lowercase vocabulary and dropped it."""

    @pytest.fixture()
    def mcp(self, tmp_path: Path):
        pytest.importorskip("fastmcp")
        from medterm4ds.apps.mcp import McpRuntime, McpSettings, create_mcp_server
        db_path = tmp_path / "umls.duckdb"
        _tiny_db(db_path)
        runtime = McpRuntime(McpSettings(db_path=db_path, sources=("LNC",), memory_profile="low", prepare_cache=False))
        runtime.open()
        yield runtime
        runtime.close()

    def _call(self, runtime, arguments: dict):
        from fastmcp import Client

        from medterm4ds.apps.mcp import create_mcp_server

        async def run():
            server = create_mcp_server(runtime=runtime)
            async with Client(server) as client:
                return await client.call_tool("search", arguments)
        result = asyncio.run(run())
        return getattr(result, "data", result)

    def test_mcp_upper_and_padded_names_filter(self, mcp, svc):
        for spelling in ("LAB", " Lab "):
            payload = self._call(mcp, {"query": "glucose", "mode": "lexical", "result_types": [spelling]})
            assert [r["code"] for r in payload["results"]] == ["L1"], spelling
            assert "warnings" not in payload, spelling

    def test_mcp_canonical_dropped_names_are_announced(self, mcp, svc, monkeypatch):
        def canonical(self, query, **kwargs):
            return []
        monkeypatch.setattr(SearchService, "canonical", canonical)
        payload = self._call(mcp, {"query": "glucose", "mode": "canonical", "result_types": ["LAB", "bogus"]})
        assert payload["results"] == []
        assert any("bogus" in w for w in payload.get("warnings", []))

    def test_cli_upper_and_padded_names_filter(self, svc, monkeypatch, capsys):
        from medterm4ds.apps import cli as cli_mod

        monkeypatch.delenv("MEDTERM4DS_DB", raising=False)
        rc = cli_mod.run_text_search(cli_mod.build_parser().parse_args(
            ["search", "glucose", "--result-types", "LAB"]))
        out = capsys.readouterr()
        assert rc == 0 and '"L1"' in out.out
        assert "Warning" not in out.err

        rc = cli_mod.run_text_search(cli_mod.build_parser().parse_args(
            ["search", "glucose", "--mode", "canonical", "--result-types", "bogus"]))
        out = capsys.readouterr()
        assert rc == 0
        assert "Warning" in out.err and "bogus" in out.err


def test_ev5650_2_space_warm_up_loads_every_search_family(monkeypatch):
    """`search_ready` gates every $search mode, so the warm-up must load the
    canonical family too (value sets + concepts index); it loaded only BM25
    and SapBERT, and the first canonical request paid the load on the DB
    executor."""
    import importlib.util
    import sys

    import medterm4ds.services.extraction as extraction_mod

    deploy_dir = Path(__file__).resolve().parents[1] / "deploy" / "hf-spaces" / "terminology-demo"
    monkeypatch.syspath_prepend(str(deploy_dir))
    spec = importlib.util.spec_from_file_location(
        "qc16_demo_app", deploy_dir / "demo_app.py",
    )
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(deploy_dir))
        sys.modules.pop("athena_concept_map", None)

    loaded: list[str] = []

    class _Search:
        def __getattr__(self, name):
            def call(*args, **kwargs):
                loaded.append(name)
                return []
            return call

    class _Extraction:
        def extract(self, *args, **kwargs):
            loaded.append("extract")
            return []

    # _warm_up imports both accessors inside the function, from their modules.
    monkeypatch.setattr(search_mod, "get_search_service", lambda: _Search())
    monkeypatch.setattr(extraction_mod, "get_extraction_service", lambda: _Extraction())
    app = module.FastAPI()
    # EV5665-2: the warm-up writes state only while its token is the app's.
    module._warm_up(app, module._begin_warm(app))
    assert getattr(app.state, "warm_error", None) is None
    assert app.state.search_ready is True
    assert {"lexical", "semantic", "canonical", "extract"} <= set(loaded)
