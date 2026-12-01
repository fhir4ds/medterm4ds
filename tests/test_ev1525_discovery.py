"""QC-09 discovery (EV1525 SKEPTIC): name search, inventory and browse boundaries.

Every test builds its own synthetic DuckDB (UMLS-shaped tables plus, where the
test asks for it, the prepared mt4ds schema); nothing touches the operator's
database or cache.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import duckdb
import pytest

from medterm4ds.core.models import CodeInfo, CodeRef
from medterm4ds.domains import terminology as dom
from medterm4ds.engines.duckdb import LocalDuckDBEngine
from medterm4ds.engines.duckdb import prepared as prepared_mod
from medterm4ds.services.discovery import get_source_stats, sample_source_codes, search_names

ROWS = [
    ("73211009", "PT", "Diabetes mellitus", "A73211009", "N", "SNOMEDCT_US", "C0011849"),
    ("44054006", "PT", "Type 2 diabetes mellitus", "A44054006", "N", "SNOMEDCT_US", "C0011847"),
    ("G61.0", "HT", "Guillain-Barré syndrome", "AG610", "N", "ICD10CM", "C0000001"),
    ("G62.9", "HT", "Ménière disease of ear", "AG629", "N", "ICD10CM", "C0000002"),
    ("E11", "HT", "Type 2 diabetes mellitus", "AE11", "N", "ICD10CM", "C0011847"),
    ("E11.9", "HT", "Type 2 diabetes mellitus with complications", "AE119", "N", "ICD10CM", "C0011847"),
    ("Z99.9", "HT", "Insülin test", "AZ99", "N", "ICD10CM", "C0000003"),
    ("2160-0", "PT", "Creatinine [Mass/volume] in Serum", "A21600", "N", "LNC", "C0033756"),
    ("LP128793-9", "PT", "Diabetes", "ALP128793", "N", "LNC", "C0000004"),
    ("MTHU040702", "CN", "Diabetes", "AMTHU040702", "N", "LNC", "C0000005"),
    ("6809", "IN", "metFORMIN", "A6809", "N", "RXNORM", "C0025339"),
    ("860975", "SCD", "24 HR metformin 500 MG Oral Tablet", "A860975", "N", "RXNORM", "C0978484"),
    ("140", "PT", "Influenza, seasonal, injectable, preservative free", "A140", "N", "CVX", "C2816439"),
]
RELS = [
    ("A44054006", "A73211009", "isa", "PAR"),
    ("AE119", "AE11", "isa", "PAR"),
]


_PREPARED_DB: Path | None = None


def _build(db: Path, *, prepared: bool, rows=ROWS, rels=RELS) -> None:
    con = duckdb.connect(str(db))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR, "
        "SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.executemany("INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
    con.executemany("INSERT INTO mrrel VALUES (?, ?, ?, ?)", rels)
    if prepared:
        prepared_mod.prepare_mt4ds_schema(con, replace=True)
    con.close()


@pytest.fixture(scope="module", autouse=True)
def _one_prepared_database(tmp_path_factory):
    """Build the prepared schema once for the module. Its builders insert their
    strategy rows one statement at a time, which costs seconds per build on
    this disk; every test copies the result."""
    global _PREPARED_DB
    _PREPARED_DB = tmp_path_factory.mktemp("ev1525-prepared") / "prepared.duckdb"
    _build(_PREPARED_DB, prepared=True)
    yield
    _PREPARED_DB = None


def _engine(tmp_path: Path, *, prepared: bool, rows=ROWS, rels=RELS):
    """Open a synthetic database: raw tables, or with the prepared schema.

    ``rows``/``rels`` replace the module's default raw tables (a custom
    prepared database is built in place instead of copying the shared one).
    """
    db = tmp_path / "db.duckdb"
    if prepared and (rows is ROWS and rels is RELS):
        assert _PREPARED_DB is not None
        shutil.copy(_PREPARED_DB, db)
    else:
        _build(db, prepared=prepared, rows=rows, rels=rels)
    con = duckdb.connect(str(db))
    return con, LocalDuckDBEngine(con)


BOTH = [pytest.param(False, id="raw-mrconso"), pytest.param(True, id="prepared-atoms")]


@pytest.mark.parametrize("prepared", BOTH)
class TestNameSearchMatchesTheTypedSpelling:
    """Name search compares the lower-cased text as it is spelled.

    Folding accents on both sides (so that 'Guillain-Barre' finds the terms
    spelled 'Guillain-Barré') ran over every name on each search and doubled
    the time of a name search; it was withdrawn before the 0.0.15 release and
    is planned as a stored folded-name column in a later release. Until then
    a query has to match the spelling the vocabulary uses, and this pins that
    so the per-search fold is not reintroduced.
    """

    def test_an_accented_name_is_found_only_by_its_accented_spelling(self, tmp_path, prepared):
        con, engine = _engine(tmp_path, prepared=prepared)
        try:
            assert search_names("Guillain-Barre", engine) == []
            assert search_names("Meniere", engine) == []
            assert search_names("insulin", engine) == []
            assert [r.code.code for r in search_names("Guillain-Barré syndrome", engine)] == ["G61.0"]
            assert [r.code.code for r in search_names("guillain-barré", engine)] == ["G61.0"]
            assert [r.code.code for r in search_names("Ménière", engine)] == ["G62.9"]
        finally:
            con.close()

    def test_match_type_is_judged_on_the_lower_cased_name(self, tmp_path, prepared):
        con, engine = _engine(tmp_path, prepared=prepared)
        try:
            exact = search_names("guillain-barré syndrome", engine)
            assert [(r.code.code, r.match_type) for r in exact] == [("G61.0", "exact")]
            prefix = search_names("guillain-barr", engine)
            assert {r.code.code for r in prefix} == {"G61.0"}
            assert prefix[0].match_type == "prefix"
        finally:
            con.close()

    def test_like_metacharacters_stay_literal(self, tmp_path, prepared):
        con, engine = _engine(tmp_path, prepared=prepared)
        try:
            assert search_names("G61%", engine) == []
            assert search_names("Barré syndrome", engine)[0].code.code == "G61.0"
            assert search_names("metFORMIN", engine)[0].code.code == "6809"
        finally:
            con.close()


@pytest.mark.parametrize("prepared", BOTH)
class TestLoincSurrogateCodes:
    def test_search_does_not_offer_mthu_surrogates_as_loinc_codes(self, tmp_path, prepared):
        """QC-296 kept UMLS surrogate codes (MTHU*) out of the implicit
        http://loinc.org enumeration: they are not LOINC codes. The name
        search, and with it $expand?filter=, still offered them."""
        con, engine = _engine(tmp_path, prepared=prepared)
        try:
            codes = {(r.code.source, r.code.code) for r in search_names("diabetes", engine)}
            assert ("LNC", "LP128793-9") in codes
            assert ("LNC", "MTHU040702") not in codes
            loinc = [r.code.code for r in search_names("diabetes", engine, sources=["LNC"])]
            assert loinc == ["LP128793-9"]
        finally:
            con.close()


@pytest.mark.parametrize("prepared", BOTH)
class TestTtyFilter:
    def test_blank_filter_is_rejected_instead_of_widening(self, tmp_path, prepared):
        """tty_filters=[''] (or ',' or []) was normalized to nothing, which the
            engine read as 'no TTY filter': the caller asked for one (blank)
            TTY and got every TTY. sources=[''] was already rejected."""
        con, engine = _engine(tmp_path, prepared=prepared)
        try:
            for blank in ([""], " , ", []):
                with pytest.raises(ValueError, match="tty_filters must contain"):
                    search_names("metformin", engine, tty_filters=blank)
            assert {r.tty for r in search_names("metformin", engine, tty_filters=None)} == {"IN", "SCD"}
        finally:
            con.close()

    def test_unknown_tty_is_named(self, tmp_path, prepared):
        """A typo'd TTY returned no rows, like a query with no matches
            (the QC-424 shape for sources). Rejected when NO requested TTY
            exists; a TTY that exists but not in the source is a real
            empty result."""
        con, engine = _engine(tmp_path, prepared=prepared)
        try:
            with pytest.raises(ValueError, match="ZZZ"):
                search_names("metformin", engine, tty_filters=["ZZZ"])
            assert [r.code.code for r in search_names("metformin", engine, tty_filters=["IN", "ZZZ"])] == ["6809"]
            assert search_names("metformin", engine, sources=["RXNORM"], tty_filters=["PT"]) == []
        finally:
            con.close()


@pytest.mark.parametrize("prepared", BOTH)
class TestSourcesFilter:
    def test_sample_codes_rejects_an_empty_filter(self, tmp_path, prepared):
        """sample_codes(sources=[]) answered [] with no error while
            source_stats and search_names reject it (QC-395/QC-416)."""
        con, engine = _engine(tmp_path, prepared=prepared)
        try:
            for blank in ([], "", " , "):
                with pytest.raises(ValueError, match="at least one non-empty vocabulary name"):
                    sample_source_codes(engine, sources=blank)
            assert {c.source for c in sample_source_codes(engine, sources=["lnc"])} == {"LNC"}
        finally:
            con.close()

    def test_uri_form_source_gets_the_sab_diagnostic(self, tmp_path, prepared):
        """code_ttys and discover say 'looks like a URI/OID; use the SAB form';
            the inventory and name search answered 'not found in this
            database' with the URI upper-cased."""
        con, engine = _engine(tmp_path, prepared=prepared)
        try:
            uri = "http://hl7.org/fhir/sid/icd-10-cm"
            for call in (lambda: get_source_stats(engine, sources=[uri]),
                         lambda: get_source_stats(engine, sources=uri),
                         lambda: sample_source_codes(engine, sources=uri),
                         lambda: search_names("diabetes", engine, sources=[uri])):
                with pytest.raises(ValueError, match="looks like a URI/OID"):
                    call()
            with pytest.raises(TypeError, match="source must be a string"):
                get_source_stats(engine, sources=[5])
        finally:
            con.close()


@pytest.mark.parametrize("prepared", BOTH)
class TestArgumentTypes:
    def test_query_must_be_a_string(self, tmp_path, prepared):
        con, engine = _engine(tmp_path, prepared=prepared)
        try:
            for bad in (None, 7, b"diabetes", ["diabetes"]):
                with pytest.raises(TypeError, match="query must be a string"):
                    search_names(bad, engine)
        finally:
            con.close()

    def test_counts_must_be_integers(self, tmp_path, prepared):
        con, engine = _engine(tmp_path, prepared=prepared)
        try:
            for bad in (2.5, True, "5", None):
                with pytest.raises(TypeError, match="limit must be an integer"):
                    search_names("diabetes", engine, limit=bad)
                with pytest.raises(TypeError, match="per_source must be an integer"):
                    sample_source_codes(engine, sources=["LNC"], per_source=bad)
            assert len(search_names("diabetes", engine, limit=1)) == 1
            assert len(sample_source_codes(engine, sources=["LNC"], per_source=1)) == 1
        finally:
            con.close()


class TestDiscoverAndCrossReference:
    @pytest.fixture
    def engine(self, tmp_path):
        con, engine = _engine(tmp_path, prepared=True)
        yield engine
        con.close()

    def test_depth_must_be_an_integer(self, engine):
        with pytest.raises(TypeError, match="depth must be an integer"):
            dom.discover("ICD10CM", engine=engine, code="E11", depth=1.5)
        assert dom.discover("ICD10CM", engine=engine, code="E11", depth=2)["depth"] == 2

    def test_unknown_code_is_reported_as_the_missing_code_shape(self, engine):
        """discover of a code that does not exist echoed it as `root` with
        only source and code, which reads like a resolved record. The root is
        now the canonical missing-code record (QC-323), with every other
        field present and None."""
        out = dom.discover("ICD10CM", engine=engine, code="ZZZ999")
        assert out["root"] == CodeInfo(code=CodeRef("ICD10CM", "ZZZ999")).to_dict()
        assert out["root"]["name"] is None
        known = dom.discover("ICD10CM", engine=engine, code="E11")
        assert known["root"]["name"] == "Type 2 diabetes mellitus"

    def test_cross_reference_validates_its_arguments(self, engine):
        with pytest.raises(ValueError, match="at least one"):
            dom.cross_reference("44054006", "SNOMEDCT_US", engine=engine, to_sources=[])
        with pytest.raises(ValueError, match="not found in this database: 'NOPE'"):
            dom.cross_reference("44054006", "NOPE", engine=engine)
        with pytest.raises(ValueError, match="looks like a URI/OID"):
            dom.cross_reference("44054006", "http://snomed.info/sct", engine=engine)
        with pytest.raises(TypeError, match="mode must be a string"):
            dom.cross_reference("44054006", "SNOMEDCT_US", engine=engine, mode=None)
        out = dom.cross_reference("44054006", "SNOMEDCT_US", engine=engine, to_sources=["ICD10CM"])
        assert out["result_count"] == 2  # E11 and E11.9 share the concept

    def test_cross_reference_checks_its_source_without_counting_its_codes(self, engine, monkeypatch):
        """The source was checked by counting its codes (about two million
        atoms for SNOMED CT) before the mapping query ran."""
        seen = []
        real = engine.get_source_stats

        def spy(**kwargs):
            seen.append(kwargs)
            return real(**kwargs)

        monkeypatch.setattr(engine, "get_source_stats", spy)
        dom.cross_reference("44054006", "SNOMEDCT_US", engine=engine, to_sources=["ICD10CM"])
        assert all(kwargs.get("sources") != ["SNOMEDCT_US"] for kwargs in seen)
        with pytest.raises(ValueError, match="not found in this database: 'NOPE'"):
            dom.cross_reference("44054006", "NOPE", engine=engine)


class TestWalkEdgesGate:
    def test_a_source_declaring_a_hierarchy_is_still_checked_when_its_rows_go(
        self, tmp_path, caplog
    ):
        """QC-402 stays in force: rows the builders put in walk_edges, later
        gone, are a stale table and are reported as one."""
        rows = [
            *ROWS,
            ("J0570", "HCPCS", "Counseling, methadone", "AJ0570", "N", "HCPCS", "C0025635"),
            ("J0571", "HCPCS", "Second row", "AJ0571", "N", "HCPCS", "C0000009"),
        ]
        rels = [*RELS, ("AJ0571", "AJ0570", None, "PAR")]
        con, engine = _engine(tmp_path, prepared=True, rows=rows, rels=rels)
        try:
            assert engine._walk_edges_cover_source("HCPCS") is True
            con.execute("DELETE FROM mt4ds.walk_edges WHERE source = 'HCPCS'")
            engine._walk_edges_source_cache.clear()
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                engine._walk_edges_cover_source("HCPCS")
            assert "stale or partial" in caplog.text
        finally:
            con.close()

    def test_the_raw_hierarchy_probe_runs_once_per_source(self, tmp_path, monkeypatch):
        """Two probes answered the same question (one over mt4ds.atoms for the
        staleness gate, one over raw mrconso for the subsumption promise),
        and neither remembered the answer: at FHIR startup HCPCS was probed
        twice, each a join over mrrel that finds nothing."""
        con, engine = _engine(tmp_path, prepared=True)
        try:
            seen = []
            real = prepared_mod._raw_ref
            monkeypatch.setattr(
                prepared_mod, "_raw_ref",
                lambda table, *args, **kwargs: (seen.append(table), real(table, *args, **kwargs))[1],
            )
            for _ in range(3):
                assert engine.has_hierarchy("HCPCS") is False
                assert engine._walk_edges_cover_source("hcpcs") is False
            assert seen.count("mrrel") == 1
        finally:
            con.close()

    def test_the_subsumption_promise_reads_the_raw_tables_without_prepared_atoms(self, tmp_path):
        """Without the prepared atom table the promise kept the static answer
        for a source that has no hierarchy row in this database."""
        con, engine = _engine(tmp_path, prepared=False, rows=ROWS, rels=RELS)
        try:
            assert engine.has_hierarchy("SNOMEDCT_US") is True
            assert engine.has_hierarchy("HCPCS") is False
        finally:
            con.close()

    def test_a_release_without_hierarchy_rows_is_not_called_stale(self, tmp_path, caplog):
        """HCPCS declares a hierarchy (PAR rows without a RELA) and UMLS 2026AA
        carries none for it. Its empty walk_edges slice is what a current
        build produces, yet the gate told every operator to rebuild."""
        con, engine = _engine(tmp_path, prepared=True)
        try:
            with caplog.at_level(logging.WARNING):
                covered = engine._walk_edges_cover_source("HCPCS")
            assert covered is False
            assert "stale or partial" not in caplog.text
        finally:
            con.close()

    def test_sources_without_a_hierarchy_do_not_get_the_stale_warning(self, tmp_path, caplog):
        """The per-source walk_edges gate warned 'prepared tables are stale or
        partial; rebuild' for CVX. Its strategy declares no hierarchy, so the
        warning told every operator of a healthy database to rebuild it."""
        con, engine = _engine(tmp_path, prepared=True)
        try:
            with caplog.at_level(logging.WARNING):
                covered = engine._walk_edges_cover_source("CVX")
            assert covered is False
            assert "stale or partial" not in caplog.text
            # A source the builders DO cover, with its rows gone, is stale.
            con.execute("DELETE FROM mt4ds.walk_edges WHERE source = 'ICD10CM'")
            engine._walk_edges_source_cache.clear()
            with caplog.at_level(logging.WARNING):
                engine._walk_edges_cover_source("ICD10CM")
            assert "stale or partial" in caplog.text
        finally:
            con.close()
