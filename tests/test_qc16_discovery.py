"""QC-09 discovery boundaries: EV5657 (SKEPTIC) and EV5658 (HISTORIAN).

Small in-memory DuckDB fixtures only; nothing here needs the UMLS release.
"""

from __future__ import annotations

import duckdb
import pytest

from medterm4ds.domains import terminology as discovery_domain
from medterm4ds.engines.duckdb import LocalDuckDBEngine
from medterm4ds.services import inventory
from medterm4ds.services.athena import (
    get_athena_ancestors,
    get_athena_descendants,
    search_athena_concepts,
)
from medterm4ds.services.discovery import (
    MAX_DISCOVERY_LIMIT,
    MIN_SEARCH_QUERY_CHARS,
    get_code_ttys,
    search_names,
)
from medterm4ds.services.inventory import normalize_sources, sources_from_env

# -- fixtures ---------------------------------------------------------------


def _make_umls(path) -> None:
    con = duckdb.connect(str(path))
    try:
        con.execute(
            """
            CREATE TABLE mrconso (
                CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,
                SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR
            )
            """
        )
        con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
        con.executemany(
            "INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("44054006", "PT", "Diabetes mellitus type 2", "A_DM", "N", "SNOMEDCT_US", "C1"),
                ("E11.9", "PT", "Type 2 diabetes mellitus", "A_E119", "N", "ICD10CM", "C1"),
            ],
        )
    finally:
        con.close()


@pytest.fixture()
def engine(tmp_path):
    db_path = tmp_path / "umls.duckdb"
    _make_umls(db_path)
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        yield LocalDuckDBEngine(con)
    finally:
        con.close()


@pytest.fixture()
def athena_con():
    con = duckdb.connect()
    con.execute(
        """
        CREATE TABLE athena_concept (
            concept_id BIGINT, concept_name VARCHAR, domain_id VARCHAR,
            vocabulary_id VARCHAR, concept_class_id VARCHAR,
            standard_concept VARCHAR, concept_code VARCHAR, invalid_reason VARCHAR
        )
        """
    )
    con.execute(
        """
        CREATE TABLE athena_concept_ancestor (
            ancestor_concept_id BIGINT, descendant_concept_id BIGINT,
            min_levels_of_separation BIGINT, max_levels_of_separation BIGINT
        )
        """
    )
    con.execute("CREATE TABLE athena_vocabulary (vocabulary_id VARCHAR)")
    con.executemany(
        "INSERT INTO athena_concept VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "metformin 500 MG Oral Tablet", "Drug", "RxNorm", "Drug", "S", "1", None),
            (2, "metformin_500 strange", "Drug", "RxNorm", "Drug", "S", "2", None),
            (3, "100 % oxygen", "Drug", "RxNorm", "Drug", "S", "3", None),
            (4, "None of the above", "Condition", "SNOMED", "Clinical Finding", "S", "4", None),
        ],
    )
    con.execute("INSERT INTO athena_concept_ancestor VALUES (1, 2, 1, 1)")
    yield con
    con.close()


class _RaisingCon:
    """A connection whose ``execute`` raises the given exception."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def execute(self, sql: str, params=None):
        raise self._exc


class _UnusedEngine:
    """Fails the test if reached: the boundary under test must raise first."""

    def __getattr__(self, name: str):
        raise AssertionError(f"engine.{name} reached before the boundary raised")


# -- EV5658-1: the startup inventory is validated ----------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "http://snomed.info/sct",
        "CVX,http://snomed.info/sct",
        "SNOMED, urn:oid:2.16.840.1.113883.6.96",
    ],
)
def test_ev5658_1_sources_from_env_rejects_malformed_names(raw):
    with pytest.raises(ValueError, match="URI/OID"):
        sources_from_env(raw)


def test_ev5658_1_well_formed_unknown_name_is_the_not_found_doctrine():
    # NOT A BUG registry: only malformed forms are rejected at this boundary;
    # an unknown but well-formed SAB has no database-free registry to check
    # against and resolves to not-found on the request surfaces.
    assert sources_from_env("NOPE") == ("NOPE",)


def test_ev5658_1_sources_from_env_keeps_the_documented_cases():
    assert sources_from_env(None) == normalize_sources(None)
    assert sources_from_env("") == normalize_sources(None)
    assert sources_from_env(",") == normalize_sources(None)
    assert sources_from_env(" cvx,ICD10CM,cvx ") == ("CVX", "ICD10CM")


def test_ev5658_1_normalize_sources_rejects_a_wrong_typed_entry():
    with pytest.raises(TypeError, match="source must be a string, got int"):
        normalize_sources(["CVX", 7])


def test_ev5658_1_normalize_sources_names_nothing_for_blank_entries():
    # A blank entry in a comma list names nothing; it is skipped, not widened.
    assert normalize_sources("CVX,, ICD10CM") == ("CVX", "ICD10CM")
    assert normalize_sources(("",)) == ()


def test_ev5658_1_settings_from_env_refuses_the_inventory(monkeypatch):
    pytest.importorskip("fastmcp")
    from medterm4ds.apps.mcp import McpSettings

    monkeypatch.setenv("MEDTERM4DS_DB", "x.duckdb")
    monkeypatch.setenv("MEDTERM4DS_SOURCES", "http://snomed.info/sct")
    with pytest.raises(ValueError, match="URI/OID"):
        McpSettings.from_env()


def test_ev5658_1_count_source_codes_inherits_the_guard(tmp_path):
    con = duckdb.connect()
    con.execute("CREATE TABLE mrconso (CODE VARCHAR, SUPPRESS VARCHAR, SAB VARCHAR)")
    with pytest.raises(ValueError, match="URI/OID"):
        inventory.count_source_codes(con, "http://snomed.info/sct")
    assert list(inventory.count_source_codes(con, ["CVX", "   "])) == []
    # A list of blank names names nothing: it is not widened to the default.
    assert list(inventory.iter_source_codes(con, ["SNOMEDCT_US", "   "])) == []


# -- EV5658-2: the search_names not-found message is capped -----------------


def test_ev5658_2_search_not_found_message_is_capped(engine):
    names = [f"NOPE{i}" for i in range(3000)]
    with pytest.raises(ValueError) as raised:
        search_names("diabetes", engine, sources=names, limit=1)
    message = str(raised.value)
    assert message.startswith("source(s) not found in this database: 'NOPE0', 'NOPE1'")
    assert "and 2990 more" in message
    assert "NOPE10" not in message
    assert len(message) < 200


# -- EV5658-3: _has_prepared_best_atoms does not swallow duckdb errors ------


@pytest.mark.parametrize(
    "exc",
    [
        duckdb.InterruptException("interrupted"),
        duckdb.IOException("io"),
        duckdb.ConnectionException("closed"),
    ],
)
def test_ev5658_3_prepared_probe_propagates_duckdb_errors(exc):
    with pytest.raises(type(exc)):
        inventory._has_prepared_best_atoms(_RaisingCon(exc))


def test_ev5658_3_prepared_probe_answers_false_without_the_table():
    assert inventory._has_prepared_best_atoms(duckdb.connect()) is False


# -- EV5658-4: athena name search carries the discovery validators ----------


def test_ev5658_4_none_query_is_a_type_error(athena_con):
    with pytest.raises(TypeError, match="query must be a string, got NoneType"):
        search_athena_concepts(athena_con, None, limit=5)


@pytest.mark.parametrize("query, needle", [("metformin_500", 2), ("100 %", 3), ("% o", 3)])
def test_ev5658_4_like_metacharacters_match_literally(athena_con, query, needle):
    rows = search_athena_concepts(athena_con, query, limit=50)
    assert [row["concept_id"] for row in rows] == [needle]


def test_ev5658_4_limit_is_capped_and_typed(athena_con):
    with pytest.raises(ValueError, match=f"limit must be at most {MAX_DISCOVERY_LIMIT}"):
        search_athena_concepts(athena_con, "metformin", limit=10**9)
    with pytest.raises(TypeError, match="limit must be an integer"):
        search_athena_concepts(athena_con, "metformin", limit="5")
    assert len(search_athena_concepts(athena_con, "metformin", limit=1)) == 1


def test_ev5658_4_bare_wildcard_is_rejected(athena_con):
    # A lone '%' is a one-character query: the minimum length keeps it from
    # returning the head of the table.
    with pytest.raises(ValueError, match="at least 2"):
        search_athena_concepts(athena_con, "%")


def test_ev5658_4_short_query_is_rejected(athena_con):
    with pytest.raises(ValueError, match=f"at least {MIN_SEARCH_QUERY_CHARS}"):
        search_athena_concepts(athena_con, "a")
    with pytest.raises(ValueError, match="non-empty"):
        search_athena_concepts(athena_con, "   ")


@pytest.mark.parametrize("func", [get_athena_ancestors, get_athena_descendants])
def test_ev5658_4_concept_id_is_typed(athena_con, func):
    with pytest.raises(TypeError, match="concept_id must be an integer, got str"):
        func(athena_con, "x")


def test_ev5658_4_descendant_limit_is_capped(athena_con):
    with pytest.raises(ValueError, match=f"limit must be at most {MAX_DISCOVERY_LIMIT}"):
        get_athena_descendants(athena_con, 1, limit=10**9)


def test_ev5658_4_athena_answers_are_unchanged(athena_con):
    assert [r["concept_id"] for r in search_athena_concepts(athena_con, "metformin", limit=5)] == [
        1,
        2,
    ]
    assert [a["concept_id"] for a in get_athena_ancestors(athena_con, 2)] == [1]
    assert [d["concept_id"] for d in get_athena_descendants(athena_con, 1, limit=5)] == [2]


# -- EV5657-1: a blank source is never a vocabulary -------------------------


def test_ev5657_1_code_ttys_rejects_a_blank_source():
    with pytest.raises(ValueError, match="source must be a non-empty vocabulary name"):
        get_code_ttys([("", "44054006")], engine=_UnusedEngine())
    with pytest.raises(ValueError, match="source must be a non-empty vocabulary name"):
        get_code_ttys([("   ", "44054006")], engine=_UnusedEngine())


def test_ev5657_1_code_ttys_keeps_the_sab_diagnostic_for_a_uri():
    with pytest.raises(ValueError, match="looks like a URI/OID"):
        get_code_ttys([("http://snomed.info/sct", "44054006")], engine=_UnusedEngine())


def test_ev5657_1_code_ttys_still_answers(engine):
    rows = get_code_ttys([("SNOMEDCT_US", "44054006")], engine=engine)
    assert [row.tty for row in rows] == ["PT"]


# -- EV5657-2 / EV5657-3: discover and cross_reference share one rule -------


def test_ev5657_2_discover_coerces_an_integer_code_like_cross_reference(engine):
    # NOT A BUG registry: an int code is its text (CodeRef.__post_init__).
    result = discovery_domain.discover("SNOMEDCT_US", engine=engine, code=208)
    assert result["code"] == "208"
    assert result["root"]["name"] is None  # the canonical missing-code root
    known = discovery_domain.discover("SNOMEDCT_US", engine=engine, code=44054006)
    assert known["root"]["name"] == "Diabetes mellitus type 2"


def test_ev5657_2_discover_still_rejects_a_blank_code(engine):
    with pytest.raises(ValueError, match="code must be a non-empty string"):
        discovery_domain.discover("SNOMEDCT_US", engine=engine, code="  ")


def test_ev5657_3_bare_string_to_sources_is_a_named_type_error():
    with pytest.raises(TypeError, match="to_sources must be a sequence of vocabulary names"):
        discovery_domain.cross_reference(
            "44054006", "SNOMEDCT_US", engine=_UnusedEngine(), to_sources="RXNORM"
        )


def test_ev5657_3_target_list_still_validates_each_name(engine):
    with pytest.raises(ValueError, match="not found in this database"):
        discovery_domain.cross_reference(
            "44054006", "SNOMEDCT_US", engine=engine, to_sources=["RXNORM"]
        )


def _one_source_db(path):
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,"
        " SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
    con.execute("INSERT INTO mrconso VALUES ('A10BA02', 'PT', 'acarbose', 'ATC_A10BA02', 'N', 'ATC', 'C_ACARB')")
    con.close()


class TestEv5658UnknownInventoryFailsAtOpen:
    """EV5658-1: a well-formed source the database does not hold must not
    open an empty shadow behind a server that reports itself ready."""

    def test_unknown_source_fails_prepare_with_a_named_error(self, tmp_path):
        import pytest

        import medterm4ds as mt

        db = tmp_path / "umls.duckdb"
        _one_source_db(db)
        with mt.connect(db, memory_profile="low", prepare_cache=False) as terms:
            with pytest.raises(ValueError, match="none of the requested sources is in this database"):
                terms.engine.prepare_cache(["NOPE"])
            assert not terms.engine.cache_prepared

    def test_default_inventory_prepares_when_one_source_is_served(self, tmp_path):
        import medterm4ds as mt

        db = tmp_path / "umls.duckdb"
        _one_source_db(db)
        with mt.connect(db, memory_profile="low", prepare_cache=False) as terms:
            terms.engine.prepare_cache(None)
            assert terms.engine.cache_prepared
