"""Ancestor fallback on both database schemas (``MEDTERM4DS_ANCESTOR_FALLBACK``).

v0.0.16 read ``mt4ds.walk_closure_limited`` and ``mrconso.LAT`` from whatever
``MEDTERM4DS_DB`` named. ``lookup.duckdb`` (auto-provisioned, the terminology
demo Space) has neither, so a canonical search or an extraction that reached
the fallback failed there; ``data build-duckdb`` writes no language column
either. Before 0.0.16 the same code never got that far (a swallowed
``TypeError`` on connect), which is why no test met the failure.
"""

from __future__ import annotations

import logging
from pathlib import Path

import duckdb
import pytest
from slim_lookup_fixture import assert_lookup_schema, build_lookup_db

from medterm4ds.services import search as search_mod
from medterm4ds.services.search import SearchResult, SearchService

ENV = "MEDTERM4DS_ANCESTOR_FALLBACK"


def _stub_service() -> tuple[SearchService, dict]:
    """A ``SearchService`` whose semantic step returns the code ``111``."""
    service = SearchService.__new__(SearchService)
    seen: dict = {}

    class _Engine:
        def _ensure_loaded(self) -> None:
            pass

    service._ensure_semantic = lambda: _Engine()

    def semantic(query, *, sources=None, count=20, **_):
        seen["query"] = query
        return [SearchResult(code="111", source="SNOMEDCT_US", display="Child finding",
                             score=0.9, match_grade="certain", category="condition")]

    service._semantic_impl = lambda query, categories, **kwargs: semantic(query, **kwargs)
    # Only the grandparent is a canonical anchor: the answer proves the walk
    # climbed two levels.
    service._canonical_by_anchor = {("SNOMEDCT_US", "333"): "VAL-333"}
    service._canonical_by_id = {
        "VAL-333": {"canonical_id": "VAL-333", "domain": ["condition"],
                    "anchor_system": "SNOMEDCT_US", "anchor_code": "333",
                    "patient_friendly_name": "Grandparent finding"},
    }
    return service, seen


def _add_closure_table(db: Path) -> None:
    """The prepared part of a ``data build-duckdb`` database."""
    con = duckdb.connect(str(db))
    try:
        con.execute("CREATE SCHEMA mt4ds")
        con.execute(
            "CREATE TABLE mt4ds.walk_closure_limited "
            "(source VARCHAR, from_code VARCHAR, to_code VARCHAR, depth INT)"
        )
        con.execute("INSERT INTO mt4ds.walk_closure_limited VALUES "
                    "('SNOMEDCT_US', '111', '222', 1), ('SNOMEDCT_US', '111', '333', 2)")
    finally:
        con.close()


@pytest.fixture()
def lookup_db(tmp_path: Path) -> Path:
    db = build_lookup_db(tmp_path / "lookup.duckdb")
    assert_lookup_schema(db)
    return db


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv("MEDTERM4DS_NATIVE_THREADS", raising=False)
    monkeypatch.delenv("MEDTERM4DS_DB", raising=False)
    search_mod._missing_closure_warned.clear()


def _grades(service: SearchService) -> list[str]:
    return [row.match_grade for row in service._ancestor_fallback("child of parent", count=3)]


class TestLookupDb:
    """No ``mt4ds`` schema, no language column."""

    def test_auto_walks_the_raw_tables(self, lookup_db, env, monkeypatch):
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        monkeypatch.setenv(ENV, "auto")
        service, _ = _stub_service()
        rows = service._ancestor_fallback("child of parent", count=3)
        assert [(r.match_grade, r.anchor_code) for r in rows] == [("broader", "333")]

    def test_prepared_is_the_default(self, lookup_db, env, monkeypatch, caplog):
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        service, _ = _stub_service()
        assert search_mod.ancestor_fallback_mode() == "prepared"
        with caplog.at_level(logging.WARNING, logger="medterm4ds.services.search"):
            assert service._ancestor_fallback("child of parent", count=3) == []
        assert "walk_closure_limited" in caplog.text

    def test_the_walk_stops_at_five_levels(self, lookup_db, env, monkeypatch):
        monkeypatch.setenv(ENV, "auto")
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        con = duckdb.connect(str(lookup_db))
        try:
            # 111 is 1 level under 222, 5 under 666 and 6 under 777
            for code, name in (("444", "D4"), ("555", "D5"), ("666", "D6"), ("777", "D7"), ("888", "D8")):
                con.execute("INSERT INTO mrconso VALUES (?, 'PT', ?, ?, 'N', 'SNOMEDCT_US', ?)",
                            [code, name, f"A{code}", f"C{code}"])
            for child, parent in (("333", "444"), ("444", "555"), ("555", "666"), ("666", "777"), ("777", "888")):
                con.execute("INSERT INTO mrrel VALUES (?, ?, 'INVERSE_ISA', 'PAR')", [f"A{child}", f"A{parent}"])
        finally:
            con.close()
        service, _ = _stub_service()
        service._canonical_by_anchor = {("SNOMEDCT_US", c): f"VAL-{c}" for c in ("666", "777")}
        service._canonical_by_id = {
            f"VAL-{c}": {"canonical_id": f"VAL-{c}", "domain": [], "anchor_system": "SNOMEDCT_US",
                         "anchor_code": c, "patient_friendly_name": c}
            for c in ("666", "777")
        }
        rows = service._ancestor_fallback("child of parent", count=5)
        assert [(r.anchor_code, r.matched_via_code) for r in rows] == [("666", "ancestor:666")]

    def test_prepared_answers_no_rows_and_warns_once(self, lookup_db, env, monkeypatch, caplog):
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        monkeypatch.setenv(ENV, "prepared")
        service, _ = _stub_service()
        with caplog.at_level(logging.WARNING, logger="medterm4ds.services.search"):
            assert service._ancestor_fallback("child of parent", count=3) == []
            assert service._ancestor_fallback("child of parent", count=3) == []
        warnings = [r for r in caplog.records if "walk_closure_limited" in r.getMessage()]
        assert len(warnings) == 1
        assert str(lookup_db) in warnings[0].getMessage()
        assert ENV in warnings[0].getMessage()

    def test_off_never_opens_the_database(self, lookup_db, env, monkeypatch):
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        monkeypatch.setenv(ENV, "off")
        service, seen = _stub_service()
        calls: list = []
        monkeypatch.setattr(duckdb, "connect", lambda *a, **k: calls.append(a))
        assert service._ancestor_fallback("child of parent", count=3) == []
        assert calls == []
        assert seen == {}  # the semantic step is not paid either

    def test_an_unknown_value_is_refused_by_name(self, lookup_db, env, monkeypatch):
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        monkeypatch.setenv(ENV, "sometimes")
        with pytest.raises(ValueError, match="MEDTERM4DS_ANCESTOR_FALLBACK.*sometimes"):
            search_mod.ancestor_fallback_mode()

    def test_the_service_is_not_built_with_a_misspelt_value(self, env, monkeypatch):
        monkeypatch.setenv(ENV, "sometimes")
        with pytest.raises(ValueError, match="MEDTERM4DS_ANCESTOR_FALLBACK.*sometimes"):
            SearchService()

    def test_a_blank_value_is_the_default(self, env, monkeypatch):
        monkeypatch.setenv(ENV, "")
        assert search_mod.ancestor_fallback_mode() == "prepared"

    @pytest.mark.parametrize("mode", [" AUTO ", "Prepared", "OFF"])
    def test_the_value_is_case_insensitive(self, env, monkeypatch, mode):
        monkeypatch.setenv(ENV, mode)
        assert search_mod.ancestor_fallback_mode() == mode.strip().lower()

    def test_medterm4ds_db_is_used_when_the_umls_variable_is_unset(self, lookup_db, env, monkeypatch):
        monkeypatch.setenv(ENV, "auto")
        monkeypatch.setenv("MEDTERM4DS_DB", str(lookup_db))
        service, _ = _stub_service()
        assert _grades(service) == ["broader"]


    def test_a_child_is_not_an_ancestor(self, lookup_db, env, monkeypatch):
        """UMLS writes each hierarchy edge twice; the parent is first in the
        CHD row. A walk that read that row as "parent" returned children."""
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        con = duckdb.connect(str(lookup_db))
        con.execute("INSERT INTO mrconso VALUES ('888', 'PT', 'Child of the seed', 'A888', 'N',"
                    " 'SNOMEDCT_US', 'C888')")
        con.execute("INSERT INTO mrrel VALUES ('A888', 'A111', 'inverse_isa', 'PAR')")
        con.execute("INSERT INTO mrrel VALUES ('A111', 'A888', 'isa', 'CHD')")
        con.close()
        monkeypatch.setenv(ENV, "auto")
        service, _ = _stub_service()
        service._canonical_by_anchor = {("SNOMEDCT_US", c): f"VAL-{c}" for c in ("888", "333")}
        service._canonical_by_id = {
            f"VAL-{c}": {"canonical_id": f"VAL-{c}", "domain": [], "anchor_system": "SNOMEDCT_US",
                         "anchor_code": c, "patient_friendly_name": c}
            for c in ("888", "333")
        }
        rows = service._ancestor_fallback("child of parent", count=5)
        assert [r.anchor_code for r in rows] == ["333"]


class TestBothModesAgree:
    """``auto`` reads the closure table when there is one, so comparing the
    two modes on one database compares nothing. The two queries are compared
    directly, on a graph with a shared ancestor and a cycle."""

    @pytest.fixture()
    def graph_db(self, tmp_path: Path) -> Path:
        # 111 and 555 sit under 222; 222 and 333 are parents of each other.
        db = build_lookup_db(tmp_path / "graph.duckdb")
        con = duckdb.connect(str(db))
        con.execute("INSERT INTO mrconso VALUES ('555', 'PT', 'Other child finding', 'A555', 'N',"
                    " 'SNOMEDCT_US', 'C555')")
        con.execute("INSERT INTO mrrel VALUES ('A555', 'A222', 'inverse_isa', 'PAR')")
        con.execute("INSERT INTO mrrel VALUES ('A222', 'A555', 'isa', 'CHD')")
        con.execute("INSERT INTO mrrel VALUES ('A333', 'A222', 'inverse_isa', 'PAR')")
        con.execute("INSERT INTO mrrel VALUES ('A222', 'A333', 'isa', 'CHD')")
        con.execute("CREATE SCHEMA mt4ds")
        con.execute("CREATE TABLE mt4ds.walk_closure_limited "
                    "(source VARCHAR, from_code VARCHAR, to_code VARCHAR, depth INT)")
        con.execute("INSERT INTO mt4ds.walk_closure_limited VALUES "
                    "('SNOMEDCT_US', '111', '222', 1), ('SNOMEDCT_US', '111', '333', 2),"
                    "('SNOMEDCT_US', '555', '222', 1), ('SNOMEDCT_US', '555', '333', 2)")
        con.close()
        return db

    def test_the_raw_walk_and_the_closure_table_give_the_same_rows(self, graph_db):
        con = duckdb.connect(str(graph_db), read_only=True)
        try:
            seeds = ["111", "555"]
            from_closure = con.execute(
                search_mod._ANCESTORS_FROM_CLOSURE.format(max_depth=5), [seeds],
            ).fetchall()
            from_raw = con.execute(search_mod._ancestors_from_mrrel_sql(5), [seeds]).fetchall()
        finally:
            con.close()
        expected = [("111", "222", 1), ("111", "333", 2), ("555", "222", 1), ("555", "333", 2)]
        assert sorted(from_closure) == expected
        assert sorted(from_raw) == expected

    def test_the_walk_stops_at_the_configured_depth(self, graph_db):
        con = duckdb.connect(str(graph_db), read_only=True)
        try:
            assert con.execute(search_mod._ancestors_from_mrrel_sql(1), [["111"]]).fetchall() == [
                ("111", "222", 1),
            ]
        finally:
            con.close()

    def test_both_modes_answer_the_same_through_the_service(self, graph_db, env, monkeypatch):
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(graph_db))
        answers = {}
        for mode in ("auto", "prepared"):
            monkeypatch.setenv(ENV, mode)
            service, _ = _stub_service()
            service._canonical_by_anchor = {("SNOMEDCT_US", c): f"VAL-{c}" for c in ("222", "333")}
            service._canonical_by_id = {
                f"VAL-{c}": {"canonical_id": f"VAL-{c}", "domain": [], "anchor_system": "SNOMEDCT_US",
                             "anchor_code": c, "patient_friendly_name": c}
                for c in ("222", "333")
            }
            answers[mode] = [(r.anchor_code, r.match_grade, r.matched_via_code, r.score)
                             for r in service._ancestor_fallback("child of parent", count=3)]
        assert [row[0] for row in answers["prepared"]] == ["222"]
        assert answers["auto"] == answers["prepared"]


class TestPreparedDb:
    def test_auto_takes_the_closure_table_over_mrrel(self, lookup_db, env, monkeypatch):
        _add_closure_table(lookup_db)
        # The raw edge is removed: rows can only come from the closure table.
        con = duckdb.connect(str(lookup_db))
        con.execute("DELETE FROM mrrel WHERE AUI1 = 'A111'")
        con.close()
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        service, _ = _stub_service()
        assert _grades(service) == ["broader"]

    def test_prepared_uses_the_closure_table(self, lookup_db, env, monkeypatch):
        _add_closure_table(lookup_db)
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        monkeypatch.setenv(ENV, "prepared")
        service, _ = _stub_service()
        assert _grades(service) == ["broader"]

    def test_a_language_column_is_used_when_the_database_has_one(self, lookup_db, env, monkeypatch):
        """``data build-duckdb`` before the language column: seven columns."""
        _add_closure_table(lookup_db)
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        service, _ = _stub_service()
        # Two ancestors are anchors; the one that shares a CUI with a
        # MEDLINEPLUS consumer term is preferred over the nearer one.
        con = duckdb.connect(str(lookup_db))
        con.execute("INSERT INTO mrconso VALUES ('parent', 'PT', 'Parent finding', 'MP222', 'N',"
                    " 'MEDLINEPLUS', 'C222')")
        con.close()
        service._canonical_by_anchor = {("SNOMEDCT_US", c): f"VAL-{c}" for c in ("222", "333")}
        service._canonical_by_id = {
            f"VAL-{c}": {"canonical_id": f"VAL-{c}", "domain": [], "anchor_system": "SNOMEDCT_US",
                         "anchor_code": c, "patient_friendly_name": c}
            for c in ("222", "333")
        }
        rows = service._ancestor_fallback("child of parent", count=1)
        assert [(r.anchor_code, r.matched_via_code) for r in rows] == [("222", "chv-ancestor:222")]

    def test_a_non_english_consumer_term_is_not_taken_when_the_column_exists(
        self, tmp_path, env, monkeypatch,
    ):
        db = build_lookup_db(tmp_path / "lat.duckdb")
        _add_closure_table(db)
        con = duckdb.connect(str(db))
        con.execute("ALTER TABLE mrconso ADD COLUMN LAT VARCHAR")
        con.execute("INSERT INTO mrconso VALUES ('parent', 'PT', 'Parent finding', 'MP222', 'N',"
                    " 'MEDLINEPLUS', 'C222', 'FRE')")
        con.close()
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(db))
        service, _ = _stub_service()
        service._canonical_by_anchor = {("SNOMEDCT_US", c): f"VAL-{c}" for c in ("222", "333")}
        service._canonical_by_id = {
            f"VAL-{c}": {"canonical_id": f"VAL-{c}", "domain": [], "anchor_system": "SNOMEDCT_US",
                         "anchor_code": c, "patient_friendly_name": c}
            for c in ("222", "333")
        }
        rows = service._ancestor_fallback("child of parent", count=2)
        assert [(r.anchor_code, r.matched_via_code) for r in rows] == [("222", "ancestor:222")]


class _SpyConnection:
    """A connection that records its ``close``."""

    def __init__(self, con, events: list) -> None:
        self._con = con
        self._events = events

    def execute(self, *args, **kwargs):
        return self._con.execute(*args, **kwargs)

    def close(self) -> None:
        self._events.append("closed")
        self._con.close()


def _spy_connect(events: list):
    real_connect = duckdb.connect

    def connect(*args, **kwargs):
        events.append("opened")
        return _SpyConnection(real_connect(*args, **kwargs), events)

    return connect


class TestConnection:
    def test_the_connection_is_closed_when_the_query_fails(self, lookup_db, env, monkeypatch):
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        service, _ = _stub_service()
        events: list = []
        monkeypatch.setattr(duckdb, "connect", _spy_connect(events))

        def broken(*args, **kwargs):
            raise TypeError("not a query")

        monkeypatch.setattr(search_mod, "_closure_table_exists", broken)
        with pytest.raises(TypeError, match="not a query"):
            service._ancestor_fallback("child of parent", count=3)
        assert events == ["opened", "closed"]

    def test_the_connection_is_closed_after_the_answer(self, lookup_db, env, monkeypatch):
        monkeypatch.setenv(ENV, "auto")
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        service, _ = _stub_service()
        events: list = []
        monkeypatch.setattr(duckdb, "connect", _spy_connect(events))
        assert _grades(service) == ["broader"]
        assert events == ["opened", "closed"]

    def test_the_connection_is_closed_when_the_walk_answers_nothing(self, lookup_db, env, monkeypatch):
        monkeypatch.setenv("MEDTERM4DS_UMLS_DB", str(lookup_db))
        monkeypatch.setenv(ENV, "prepared")
        service, _ = _stub_service()
        events: list = []
        monkeypatch.setattr(duckdb, "connect", _spy_connect(events))
        assert service._ancestor_fallback("child of parent", count=3) == []
        assert events == ["opened", "closed"]
