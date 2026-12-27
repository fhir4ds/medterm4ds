"""QC-09 discovery (v0.0.18 loop): EV5690 (SKEPTIC), EV5691 (HISTORIAN), EV5692 (EXPLORER).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pytest

from medterm4ds import CodeRef
from medterm4ds.services import discovery

sys.path.insert(0, str(Path(__file__).parent))
from test_discovery import _make_duckdb  # noqa: E402


@pytest.fixture()
def engine(tmp_path):
    db_path = tmp_path / "umls.duckdb"
    _make_duckdb(db_path)
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        from medterm4ds.engines.duckdb import LocalDuckDBEngine

        yield LocalDuckDBEngine(con)
    finally:
        con.close()


class _EngineNeverReached:
    def search_names(self, *args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("the engine was reached")


# ---------------------------------------------------------------------------
# EV5690-1 (MEDIUM) — a lone surrogate in the name-search text
# ---------------------------------------------------------------------------

def test_search_names_names_a_lone_surrogate_query_ev5690_1():
    with pytest.raises(ValueError, match="query contains a lone UTF-16 surrogate"):
        discovery.search_names("dia\ud800betes", engine=_EngineNeverReached())


def test_search_names_names_a_lone_surrogate_tty_filter_ev5690_1():
    with pytest.raises(ValueError, match="tty_filters entry contains a lone UTF-16 surrogate"):
        discovery.search_names("diabetes", engine=_EngineNeverReached(), tty_filters=["P\udcffT"])


def test_facade_name_search_refuses_the_surrogate_before_the_engine_ev5690_1(engine):
    import medterm4ds as mt

    terms = mt.Terminology(engine)
    with pytest.raises(ValueError, match="query contains a lone UTF-16 surrogate"):
        terms.search("dia\ud800betes")
    assert [row.code.code for row in terms.search("diabetes", limit=2)]  # the guard changes nothing else


# ---------------------------------------------------------------------------
# EV5690-2 (MEDIUM) — the context walks behind diagnosis_codes / procedure_codes
# ---------------------------------------------------------------------------

def _wide_parent_db(tmp_path: Path, children: int) -> Path:
    """ICD-10-CM 'P0' with ``children`` direct children under PAR rows."""
    path = tmp_path / "wide.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,"
        " SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    atoms = [("P0", "PT", "Zebra parent syndrome", "AP0", "N", "ICD10CM", "CP0")]
    edges = []
    for index in range(children):
        code, aui = f"P0.{index:03d}", f"AC{index:03d}"
        atoms.append((code, "PT", f"Zebra parent syndrome type {index}", aui, "N", "ICD10CM", f"CC{index}"))
        edges += [(aui, "AP0", None, "PAR"), ("AP0", aui, None, "CHD")]
    con.executemany("INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)", atoms)
    con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
    con.executemany("INSERT INTO mrrel VALUES (?, ?, ?, ?)", edges)
    con.close()
    return path


def _engine_on(path: Path):
    from medterm4ds.engines.duckdb import LocalDuckDBEngine

    con = duckdb.connect(str(path), read_only=True)
    return LocalDuckDBEngine(con), con


def test_context_descendants_are_bounded_and_the_cut_is_signalled_ev5690_2(tmp_path):
    from medterm4ds.domains import terminology
    from medterm4ds.domains.terminology import MAX_CONTEXT_RELATIONS

    engine, con = _engine_on(_wide_parent_db(tmp_path, MAX_CONTEXT_RELATIONS + 5))
    try:
        payload = terminology.diagnosis_codes(
            "Zebra parent syndrome", engine=engine, descendant_depth=1, include_ancestors=True,
        )
    finally:
        con.close()
    assert payload["result_count"] == 20  # the search is untouched
    assert len(payload["descendants"]) == MAX_CONTEXT_RELATIONS
    assert payload["descendants_truncated"] is True
    # The nine searched children each name P0 as their parent: nothing to cut.
    assert len(payload["ancestors"]) == 9 and payload["ancestors_truncated"] is False


def test_context_descendants_below_the_bound_carry_no_cut_ev5690_2(tmp_path):
    from medterm4ds.domains import terminology

    engine, con = _engine_on(_wide_parent_db(tmp_path, 4))
    try:
        payload = terminology.diagnosis_codes("Zebra parent syndrome type 003", engine=engine, descendant_depth=1)
    finally:
        con.close()
    assert payload["descendants"] == [] and payload["descendants_truncated"] is False
    assert "ancestors" not in payload and "ancestors_truncated" not in payload


def test_mcp_diagnosis_codes_result_is_bounded_ev5690_2(tmp_path):
    pytest.importorskip("mcp")
    from medterm4ds.apps.mcp import McpRuntime, McpSettings
    from medterm4ds.domains.terminology import MAX_CONTEXT_RELATIONS

    runtime = McpRuntime(McpSettings(db_path=_wide_parent_db(tmp_path, MAX_CONTEXT_RELATIONS + 5), prepare_cache=False))
    runtime.open()
    try:
        answer = runtime.diagnosis_codes(condition="Zebra parent syndrome", descendant_depth=1)
    finally:
        runtime.close()
    assert len(answer["descendants"]) == MAX_CONTEXT_RELATIONS
    assert answer["descendants_truncated"] is True


# ---------------------------------------------------------------------------
# EV5690-3 (LOW) — descendant_depth is refused by name, not clamped
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("depth", [0, -1, 4, 9])
def test_context_depth_out_of_range_is_refused_before_the_search_ev5690_3(depth):
    from medterm4ds.domains import terminology

    class SearchNeverReached(_EngineNeverReached):
        def get_source_stats(self, *args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("the engine was reached")

    for call in (terminology.diagnosis_codes, terminology.procedure_codes):
        with pytest.raises(ValueError, match=rf"descendant_depth must be between 1 and 3 \(got {depth}\)"):
            call("diabetes", engine=SearchNeverReached(), descendant_depth=depth)


@pytest.mark.parametrize("depth", ["2", True, 1.5])
def test_context_depth_of_the_wrong_type_is_named_ev5690_3(depth):
    from medterm4ds.domains import terminology

    with pytest.raises(TypeError, match="descendant_depth must be an integer"):
        terminology.diagnosis_codes("diabetes", engine=_EngineNeverReached(), descendant_depth=depth)


def test_context_depth_in_range_still_walks_ev5690_3(tmp_path):
    from medterm4ds.domains import terminology

    engine, con = _engine_on(_wide_parent_db(tmp_path, 3))
    try:
        payload = terminology.diagnosis_codes("Zebra parent syndrome", engine=engine, limit=1, descendant_depth=3)
    finally:
        con.close()
    assert len(payload["descendants"]) == 3 and payload["descendants_truncated"] is False


# ---------------------------------------------------------------------------
# EV5690-4 (LOW) — REST /sample-codes and /search-names read their ints strictly
# ---------------------------------------------------------------------------

def test_rest_discovery_knobs_are_strict_ev5690_4(tmp_path):
    pytest.importorskip("fastapi")
    from starlette.testclient import TestClient

    from medterm4ds.apps.api import ApiSettings, create_app

    db_path = tmp_path / "umls.duckdb"
    _make_duckdb(db_path)
    app = create_app(ApiSettings(db_path=db_path, prepare_cache=False))
    with TestClient(app) as client:
        assert client.post("/sample-codes", json={"per_source": 1, "sources": ["CVX"]}).status_code == 200
        assert client.post("/search-names", json={"query": "diabetes", "limit": 1}).status_code == 200
        for path, body, knob in (
            ("/sample-codes", {"sources": ["CVX"]}, {"per_source": True}),
            ("/sample-codes", {"sources": ["CVX"]}, {"per_source": "1"}),
            ("/sample-codes", {"sources": ["CVX"]}, {"per_source": 1.0}),
            ("/search-names", {"query": "diabetes"}, {"limit": True}),
            ("/search-names", {"query": "diabetes"}, {"limit": "1"}),
            ("/search-names", {"query": "diabetes"}, {"limit": 1.0}),
        ):
            refused = client.post(path, json={**body, **knob})
            assert refused.status_code == 422, (path, knob, refused.text)


# ---------------------------------------------------------------------------
# EV5690-5 (LOW) — get_code_ttys names an item that is not a (source, code) pair
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "item, message",
    [
        ("E11.9", "got str"),
        ([("RXNORM",)], "got tuple of length 1"),
        ([("RXNORM", "1", 3)], "got tuple of length 3"),
        ([None], "got NoneType"),
        ([42], "got int"),
        ([["RXNORM", "1", "x"]], "got list of length 3"),
    ],
)
def test_code_ttys_names_a_malformed_item_ev5690_5(item, message):
    from medterm4ds.services.discovery import get_code_ttys

    # The name comes from the one constructor every service reads pairs through.
    with pytest.raises(TypeError, match=rf"expects a \(source, code\) pair; {message}"):
        get_code_ttys(item, engine=_EngineNeverReached())


def test_code_ttys_keeps_the_pair_forms_ev5690_5():
    from medterm4ds.services.discovery import get_code_ttys

    seen = []

    class Recorder:
        def get_code_ttys(self, codes):
            seen.extend(codes)
            return []

    get_code_ttys([CodeRef("RXNORM", "1"), ("RXNORM", "2"), ["RXNORM", "3"]], engine=Recorder())
    assert [ref.code for ref in seen] == ["1", "2", "3"]


# ---------------------------------------------------------------------------
# EV5690-6 (LOW) — a sources argument that is not a sequence is named
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", [42, True, 1.5])  # None selects the defaults
def test_cross_reference_names_a_non_sequence_to_sources_ev5690_6(value):
    from medterm4ds.domains import terminology

    with pytest.raises(TypeError, match="to_sources must be a sequence of vocabulary names"):
        # the engine must be present for the source: a stats probe is all it is asked
        class StatsOnly:
            def get_source_stats(self, sources=None): return []
            def present_sources(self, sources): return {"ICD10CM"}

        terminology.cross_reference("E11.9", "ICD10CM", engine=StatsOnly(), to_sources=value)


def test_cross_reference_keeps_the_default_targets_ev5690_6():
    from medterm4ds.domains import terminology

    class PresenceProbe:
        """None is "the defaults", so the argument check must let it through
        to the engine, which is as far as this probe goes."""

        def present_sources(self, sources):
            raise RuntimeError("the engine was reached")

    with pytest.raises(RuntimeError, match="the engine was reached"):
        terminology.cross_reference("E11.9", "ICD10CM", engine=PresenceProbe(), to_sources=None)


@pytest.mark.parametrize("value", [42, "ICD10CM", None])
def test_terminology_search_names_a_non_sequence_sources_ev5690_6(value):
    from medterm4ds.domains import terminology

    with pytest.raises(TypeError, match="sources must be a sequence of vocabulary names"):
        terminology.terminology_search("diabetes", engine=_EngineNeverReached(), sources=value)
