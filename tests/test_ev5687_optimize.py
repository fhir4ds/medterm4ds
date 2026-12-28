"""QC-08 optimize (EV5687 SKEPTIC): the optimizer's is-a walk and the input
boundary.

Every test builds its own synthetic DuckDB; none touches the production
database.
"""

from __future__ import annotations

import duckdb
import pytest

from medterm4ds.core.models import CodeRef
from medterm4ds.engines.duckdb import LocalDuckDBEngine
from medterm4ds.services.optimize import optimize_codes

S = "ICD10CM"


def _build(con: duckdb.DuckDBPyConnection, *, best_atoms: bool = True) -> LocalDuckDBEngine:
    con.execute("CREATE SCHEMA mt4ds")
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR, "
        "SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.execute(
        "CREATE TABLE mt4ds.walk_edges (source VARCHAR, from_code VARCHAR, from_aui VARCHAR, "
        "from_cui VARCHAR, from_tty VARCHAR, to_code VARCHAR, to_aui VARCHAR, to_cui VARCHAR, "
        "to_tty VARCHAR, relationship VARCHAR, direction VARCHAR, edge_source VARCHAR)"
    )
    # P has three children: A1, A2 (active) and R3 (retired); the retired
    # RP has two retired children R4, R5 and hangs under P.
    con.executemany(
        "INSERT INTO mt4ds.walk_edges VALUES (?, ?, 'a', 'c', 'PT', ?, 'a', 'c', 'PT', 'isa', 'parent', 'x')",
        [
            (S, "A1", "P"),
            (S, "A2", "P"),
            (S, "R3", "P"),
            (S, "RP", "P"),
            (S, "R4", "RP"),
            (S, "R5", "RP"),
        ],
    )
    if best_atoms:
        _best_atoms(con)
    return LocalDuckDBEngine(con)


def _best_atoms(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        "CREATE TABLE mt4ds.best_atoms (source VARCHAR, code VARCHAR, aui VARCHAR, cui VARCHAR, "
        "tty VARCHAR, name VARCHAR, suppress VARCHAR, is_active BOOLEAN, rank INTEGER)"
    )
    con.executemany(
        "INSERT INTO mt4ds.best_atoms VALUES (?, ?, 'a', 'c', 'PT', 'n', ?, ?, 1)",
        [
            (S, "P", "N", True),
            (S, "A1", "N", True),
            (S, "A2", "N", True),
            (S, "R3", "O", False),
            (S, "RP", "O", False),
            (S, "R4", "O", False),
            (S, "R5", "O", False),
        ],
    )


class TestEv5687RetiredConceptsInOptimize:
    def test_a_retired_child_is_not_an_exclusion(self):
        con = duckdb.connect(":memory:")
        try:
            engine = _build(con)
            result = engine.optimize_codes([CodeRef(S, "A1"), CodeRef(S, "A2")])
            # The is-a expansion of P (the hierarchy walk, active only) is
            # exactly {A1, A2}: nothing to exclude.
            assert [(r.include.code, [c.code for c in r.exclude]) for r in result.rules] == [("P", [])]
            assert result.original_count == 2
        finally:
            con.close()

    def test_retired_leaves_are_not_rolled_into_a_retired_include(self):
        con = duckdb.connect(":memory:")
        try:
            engine = _build(con)
            # R4, R5 have no active atom: reported, and kept as their own
            # rules. The optimizer must not introduce RP, a retired code the
            # caller never sent, as the include of a rule.
            result = engine.optimize_codes([CodeRef(S, "R4"), CodeRef(S, "R5")])
            assert sorted(r.include.code for r in result.rules) == ["R4", "R5"]
            assert all(not r.exclude for r in result.rules)
        finally:
            con.close()

    def test_covered_codes_hold_active_concepts_only(self):
        con = duckdb.connect(":memory:")
        try:
            engine = _build(con)
            # An input of P's children including the retired RP: pre-fix the
            # walk widened RP to its retired children R4/R5 as covered leaves.
            result = engine.optimize_codes(
                [CodeRef(S, c) for c in ("A1", "A2", "RP")], include_codes=True
            )
            covered = {c.code for r in result.rules for c in r.covered_codes}
            assert covered == {"A1", "A2", "RP"}
            assert all(r.include.code != "RP" or [c.code for c in r.covered_codes] == ["RP"] for r in result.rules)
        finally:
            con.close()

    def test_the_walk_predicate_follows_the_best_atoms_gate(self):
        """A database that cannot judge activity (no ``best_atoms``) keeps
        the unpruned read: the hierarchy walk's own gate (QC-402)."""
        con = duckdb.connect(":memory:")
        try:
            engine = _build(con, best_atoms=False)
            def walk() -> set[str]:
                return engine._direct_related_code_map(S, ["P"], relationship="isa", upward=False)["P"]
            assert walk() == {"A1", "A2", "R3", "RP"}
            _best_atoms(con)
            engine._invalidate_table_exists_cache()
            assert walk() == {"A1", "A2"}
        finally:
            con.close()


class TestEv5687EmptyRelationship:
    @pytest.fixture
    def engine(self):
        con = duckdb.connect(":memory:")
        try:
            yield _build(con)
        finally:
            con.close()

    def test_an_explicitly_empty_relationship_is_refused(self, engine):
        """An explicitly supplied empty value never silently adopts the
        default (QC-378/387/389/395): ``relationship=""`` answered ``isa``."""
        with pytest.raises(ValueError, match="relationship"):
            engine.optimize_codes([CodeRef(S, "A1")], relationship="")

    def test_none_keeps_the_default(self, engine):
        assert engine.optimize_codes([CodeRef(S, "A1")], relationship=None).relationship == "isa"

    def test_the_service_passes_the_empty_value_through(self, engine):
        with pytest.raises(ValueError, match="relationship"):
            optimize_codes([CodeRef(S, "A1")], engine=engine, relationship="")


class TestEv5687ServiceCodesBoundary:
    def test_a_bare_string_is_a_named_type_error(self):
        con = duckdb.connect(":memory:")
        try:
            engine = _build(con)
            for codes in ("A1", b"A1", None):
                with pytest.raises(TypeError, match="codes must be a sequence"):
                    optimize_codes(codes, engine=engine)
        finally:
            con.close()

    def test_a_non_pair_item_is_a_named_type_error(self):
        con = duckdb.connect(":memory:")
        try:
            engine = _build(con)
            with pytest.raises(TypeError, match="codes must hold CodeRef objects or"):
                optimize_codes([("A1",)], engine=engine)
            with pytest.raises(TypeError, match="codes must hold CodeRef objects or"):
                optimize_codes([74863000], engine=engine)
        finally:
            con.close()


class TestEv5687McpTableCells:
    def test_the_mcp_table_joins_code_lists_like_the_cli(self, tmp_path):
        """EV5687-4 (LOW): with include_codes the MCP table showed
        ``{'source': 'ICD10CM', 'code': 'E11....`` for covered_codes (the
        QC-200 flattening existed on the CLI only)."""
        from medterm4ds.apps.mcp import McpRuntime, McpSettings
        from medterm4ds.outputs import flatten_optimize_rule_row

        db_path = tmp_path / "umls.duckdb"
        con = duckdb.connect(str(db_path))
        try:
            _build(con)
        finally:
            con.close()
        runtime = McpRuntime(
            McpSettings(db_path=db_path, memory_profile="low", prepare_cache=False)
        )
        runtime.open()
        try:
            text = runtime.optimize(
                codes=["A1", "A2"], source=S, output_format="table", include_codes=True
            )
        finally:
            runtime.close()
        assert isinstance(text, str)
        assert "{'source'" not in text
        assert "A1;A2" in text
        # the same record the CLI csv/table path writes
        row = {
            "include_source": S,
            "include": "P",
            "exclude": ["R3"],
            "covered_codes": [{"source": S, "code": "A1"}, {"source": S, "code": "A2"}],
            "excluded_codes": [{"source": S, "code": "R3"}],
        }
        assert flatten_optimize_rule_row(row) == {
            "include_source": S,
            "include": "P",
            "exclude": "R3",
            "covered_codes": "A1;A2",
            "excluded_codes": "R3",
        }


class TestEv5687SourceAbsentFromWalkEdges:
    def test_a_source_the_walk_table_does_not_hold_falls_back_to_mrrel(self):
        """EV5687-5 (MEDIUM): ``walk_edges`` exists and holds another source
        (the production shape for ICD10 and ICD9CM before ``data
        prepare-derived`` runs, EV5672-1). Pre-fix every code came back as
        its own rule; the hierarchy walk's QC-402 gate falls back to raw
        mrrel."""
        con = duckdb.connect(":memory:")
        try:
            con.execute("CREATE SCHEMA mt4ds")
            con.execute(
                "CREATE TABLE mt4ds.walk_edges (source VARCHAR, from_code VARCHAR, from_aui VARCHAR, "
                "from_cui VARCHAR, from_tty VARCHAR, to_code VARCHAR, to_aui VARCHAR, to_cui VARCHAR, "
                "to_tty VARCHAR, relationship VARCHAR, direction VARCHAR, edge_source VARCHAR)"
            )
            con.execute(
                "INSERT INTO mt4ds.walk_edges VALUES "
                "('SNOMEDCT_US', '44054006', 'a1', 'c1', 'PT', '73211009', 'a0', 'c0', 'PT', 'isa', 'parent', 'x')"
            )
            con.execute(
                "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR, "
                "SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
            )
            con.executemany(
                "INSERT INTO mrconso VALUES (?, 'PT', 'n', ?, 'N', ?, 'c')",
                [("A19", "AA19", S), ("A19.0", "AA190", S), ("A19.9", "AA199", S)],
            )
            con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
            con.executemany(
                "INSERT INTO mrrel VALUES (?, 'AA19', NULL, 'PAR')", [("AA190",), ("AA199",)]
            )
            engine = LocalDuckDBEngine(con)
            assert engine._table_exists("walk_edges")
            assert not engine._walk_edges_cover_source(S)
            result = engine.optimize_codes([CodeRef(S, "A19.0"), CodeRef(S, "A19.9")])
            assert [(r.include.code, [c.code for c in r.exclude]) for r in result.rules] == [("A19", [])]
        finally:
            con.close()


class TestCr6001RawFallbackWarning:
    def test_the_raw_mrrel_fallback_names_the_source_and_the_rebuild(self, caplog):
        """CR6-001 / EV5687-A1: the fallback is correct but costs minutes on
        ICD10 / ICD9CM; the call logs one WARNING naming the source and
        ``data prepare-derived``."""
        import logging

        con = duckdb.connect(":memory:")
        try:
            con.execute("CREATE SCHEMA mt4ds")
            con.execute(
                "CREATE TABLE mt4ds.walk_edges (source VARCHAR, from_code VARCHAR, from_aui VARCHAR, "
                "from_cui VARCHAR, from_tty VARCHAR, to_code VARCHAR, to_aui VARCHAR, to_cui VARCHAR, "
                "to_tty VARCHAR, relationship VARCHAR, direction VARCHAR, edge_source VARCHAR)"
            )
            con.execute("INSERT INTO mt4ds.walk_edges VALUES "
                        "('SNOMEDCT_US', '44054006', 'a1', 'c1', 'PT', '73211009', 'a0', 'c0', 'PT', 'isa', 'parent', 'x')")
            con.execute(
                "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR, "
                "SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
            )
            con.executemany(
                "INSERT INTO mrconso VALUES (?, 'PT', 'n', ?, 'N', ?, 'c')",
                [("A19", "AA19", S), ("A19.0", "AA190", S), ("A19.9", "AA199", S)],
            )
            con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
            con.executemany(
                "INSERT INTO mrrel VALUES (?, 'AA19', NULL, 'PAR')", [("AA190",), ("AA199",)]
            )
            engine = LocalDuckDBEngine(con)
            with caplog.at_level(logging.WARNING, logger="medterm4ds"):
                engine.optimize_codes([CodeRef(S, "A19.0"), CodeRef(S, "A19.9")])
            fallback = [r for r in caplog.records if "walk_edges" in r.getMessage() and "optimize" in r.getMessage()]
            assert len(fallback) == 1
            message = fallback[0].getMessage()
            assert repr(S) in message
            assert "raw mrrel" in message
            assert "data prepare-derived" in message
        finally:
            con.close()

    def test_a_covered_source_logs_no_fallback_warning(self, caplog):
        import logging

        con = duckdb.connect(":memory:")
        try:
            engine = _build(con)
            with caplog.at_level(logging.WARNING, logger="medterm4ds"):
                engine.optimize_codes([CodeRef(S, "A1"), CodeRef(S, "A2")])
            assert not [r for r in caplog.records if "raw mrrel" in r.getMessage()]
        finally:
            con.close()


class TestEv5689McpRuleFormatConflict:
    def test_two_different_rule_formats_in_one_call_are_refused(self, tmp_path):
        """EV5689-1 (LOW): the QC-430 alias (output_format='flat') silently
        overrode an explicit rule_format='compact'."""
        from medterm4ds.apps.mcp import McpRuntime, McpSettings

        db_path = tmp_path / "umls.duckdb"
        con = duckdb.connect(str(db_path))
        try:
            _build(con)
        finally:
            con.close()
        runtime = McpRuntime(
            McpSettings(db_path=db_path, memory_profile="low", prepare_cache=False)
        )
        runtime.open()
        try:
            with pytest.raises(ValueError, match="conflicts with rule_format"):
                runtime.optimize(
                    codes=["A1", "A2"], source=S, output_format="flat", rule_format="compact"
                )
            # the alias alone, the explicit form alone and a agreeing pair
            # are the same answer
            alias = runtime.optimize(codes=["A1", "A2"], source=S, output_format="flat")
            explicit = runtime.optimize(codes=["A1", "A2"], source=S, rule_format="flat")
            both = runtime.optimize(
                codes=["A1", "A2"], source=S, output_format="flat", rule_format="flat"
            )
            assert alias == explicit == both
            assert runtime.optimize(codes=["A1", "A2"], source=S) == (
                runtime.optimize(codes=["A1", "A2"], source=S, rule_format="compact")
            )
        finally:
            runtime.close()
