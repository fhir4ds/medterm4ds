"""QC-09 discovery (v0.0.18 loop): EV5691 (HISTORIAN).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

import duckdb
import pytest

from medterm4ds.domains import terminology
from medterm4ds.engines.duckdb.indications import validate_indication_relationships
from medterm4ds.services import athena


def _athena_con() -> duckdb.DuckDBPyConnection:
    """The smallest Athena store the schema guard accepts (EV5658-4's fixture shape)."""
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE athena_concept (concept_id BIGINT, concept_name VARCHAR, domain_id VARCHAR,"
        " vocabulary_id VARCHAR, concept_class_id VARCHAR, standard_concept VARCHAR,"
        " concept_code VARCHAR, invalid_reason VARCHAR)"
    )
    con.execute(
        "INSERT INTO athena_concept VALUES (1, 'Diabetes mellitus', 'Condition', 'SNOMED',"
        " 'Clinical Finding', 'S', '73211009', NULL)"
    )
    con.execute(
        "CREATE TABLE athena_concept_ancestor (ancestor_concept_id BIGINT,"
        " descendant_concept_id BIGINT, levels_between BIGINT)"
    )
    con.execute("INSERT INTO athena_concept_ancestor VALUES (1, 1, 0)")
    con.execute("CREATE TABLE athena_vocabulary (vocabulary_id VARCHAR)")
    con.execute("INSERT INTO athena_vocabulary VALUES ('SNOMED')")
    return con


# ---------------------------------------------------------------------------
# EV5691-1 (MEDIUM) — the Athena name search binds its query too
# ---------------------------------------------------------------------------

def test_athena_search_names_a_lone_surrogate_query_ev5691_1():
    con = _athena_con()
    try:
        with pytest.raises(ValueError, match="query contains a lone UTF-16 surrogate"):
            athena.search_athena_concepts(con, "dia\ud800betes")
        # the guard changes nothing else
        assert [row["concept_id"] for row in athena.search_athena_concepts(con, "diabetes")] == [1]
    finally:
        con.close()


# ---------------------------------------------------------------------------
# EV5691-2 (LOW) — relationship_types: an explicit empty is refused, the list form splits
# ---------------------------------------------------------------------------

def test_indication_relationships_refuse_an_explicitly_empty_list_ev5691_2():
    for value in ([], [""], ["", "  "]):
        with pytest.raises(ValueError, match="relationship_types must name at least one relationship"):
            validate_indication_relationships(value)
    assert validate_indication_relationships(None) == ("may_treat",)  # None still selects the default


def test_indication_relationships_split_the_comma_form_ev5691_2():
    assert validate_indication_relationships("may_treat,may_prevent") == ("may_treat", "may_prevent")
    assert validate_indication_relationships(" MAY_TREAT , may_prevent, ") == ("may_treat", "may_prevent")
    assert validate_indication_relationships("may_treat") == ("may_treat",)
    with pytest.raises(ValueError, match="Unsupported indication relationship\\(s\\): nope"):
        validate_indication_relationships("may_treat,nope")


def test_indication_relationships_name_a_non_string_entry_ev5691_2():
    for value in (42, [42]):
        with pytest.raises(TypeError, match="relationship_types"):
            validate_indication_relationships(value)


# ---------------------------------------------------------------------------
# EV5691-3 (LOW) — drugs_for_indication names a bad limit or depth instead of clamping
# ---------------------------------------------------------------------------

class _NeverReached:
    def get_source_stats(self, *args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("the engine was reached")


@pytest.mark.parametrize(
    "knob, error, message",
    [
        ({"limit": 0}, ValueError, "limit must be at least 1"),
        ({"limit": -5}, ValueError, "limit must be at least 1"),
        ({"limit": "5"}, TypeError, "limit must be an integer, got str"),
        ({"limit": True}, TypeError, "limit must be an integer, got bool"),
        ({"limit": 2.5}, TypeError, "limit must be an integer, got float"),
        ({"max_depth": -1}, ValueError, "max_depth must be between 0 and 8 \\(got -1\\)"),
        ({"max_depth": 9}, ValueError, "max_depth must be between 0 and 8 \\(got 9\\)"),
        ({"max_depth": "x"}, TypeError, "max_depth must be an integer, got str"),
    ],
)
def test_drugs_for_indication_names_a_bad_bound_before_the_search_ev5691_3(knob, error, message):
    with pytest.raises(error, match=message):
        terminology.drugs_for_indication("diabetes", engine=_NeverReached(), **knob)


def test_drugs_for_indication_keeps_the_valid_bounds_ev5691_3(tmp_path):
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).parent))
    from test_discovery import _make_duckdb

    db_path = tmp_path / "umls.duckdb"
    _make_duckdb(db_path)
    from medterm4ds.engines.duckdb import LocalDuckDBEngine

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        engine = LocalDuckDBEngine(con)
        with pytest.raises(TypeError, match="limit must be an integer"):
            terminology.drugs_for_indication("diabetes", engine=engine, limit=True)
        answer = terminology.drugs_for_indication("diabetes", engine=engine, limit=1, max_depth=0)
    finally:
        con.close()
    assert answer["max_depth"] == 0 and answer["result_count"] <= 1
