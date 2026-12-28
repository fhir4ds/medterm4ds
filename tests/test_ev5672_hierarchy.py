"""QC-03 hierarchy (v0.0.18 loop): EV5672 (SKEPTIC).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

import medterm4ds as mt
from medterm4ds import CodeRef
from medterm4ds.engines.duckdb import _engine_base, prepared
from medterm4ds.sources import SOURCE_STRATEGIES, HcpcsStrategy, IcdStrategy, LoincStrategy

# ---------------------------------------------------------------------------
# EV5672-1 (HIGH) — ICD-10 and ICD-9-CM hierarchy rows were invisible
# ---------------------------------------------------------------------------

# UMLS writes the ICD hierarchies as PAR rows (child first) with a blank
# RELA and mirrors each one as a CHD row.
_WHO_ICD_ATOMS = [
    ("T00", "PT", "Superficial injury involving head with neck", "AT00", "ICD10", "CT00"),
    ("T00.6", "PT", "Multiple superficial injuries involving head with neck", "AT006", "ICD10", "CT006"),
    ("872.6", "PT", "Open wound of lip without mention of complication", "A8726", "ICD9CM", "C8726"),
    ("872.69", "PT", "Other open wound of lip without mention of complication", "A87269", "ICD9CM", "C87269"),
]
_WHO_ICD_EDGES = [
    ("AT006", "AT00", None, "PAR"),
    ("AT00", "AT006", None, "CHD"),
    ("A87269", "A8726", None, "PAR"),
    ("A8726", "A87269", None, "CHD"),
]


def _who_icd_db(tmp_path: Path) -> Path:
    path = tmp_path / "who.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,"
        " SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.executemany("INSERT INTO mrconso VALUES (?, ?, ?, ?, 'N', ?, ?)", _WHO_ICD_ATOMS)
    con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
    con.executemany("INSERT INTO mrrel VALUES (?, ?, ?, ?)", _WHO_ICD_EDGES)
    con.close()
    return path


_URIS = {"ICD10": "http://hl7.org/fhir/sid/icd-10", "ICD9CM": "http://hl7.org/fhir/sid/icd-9-cm"}
_PARENT = {"ICD10": "T00", "ICD9CM": "872.6"}
_CHILD = {"ICD10": "T00.6", "ICD9CM": "872.69"}


@pytest.fixture(scope="module", params=["raw", "prepared"])
def walk(request, tmp_path_factory):
    """A connected engine per path: the raw three-table database, and the
    same database after ``prepare_mt4ds_schema`` built ``mt4ds.walk_edges``."""
    db = _who_icd_db(tmp_path_factory.mktemp(f"ev5672_{request.param}"))
    if request.param == "prepared":
        # ``data build-duckdb`` / ``prepare-derived`` build the mt4ds schema.
        from medterm4ds.engines.duckdb.prepared import prepare_mt4ds_schema

        con = duckdb.connect(str(db))
        try:
            prepare_mt4ds_schema(con, replace=True)
        finally:
            con.close()
    terms = mt.connect(db)
    if request.param == "prepared":
        assert terms.engine._walk_edges_cover_source("ICD10"), "walk_edges was built for ICD10"
        assert terms.engine._walk_edges_cover_source("ICD9CM"), "walk_edges was built for ICD9CM"
    yield request.param, terms
    terms.close()


@pytest.mark.parametrize("source", ["ICD10", "ICD9CM"])
def test_who_icd_parent_and_child_rows_are_walkable(walk, source):
    path, terms = walk
    parent, child = _PARENT[source], _CHILD[source]
    assert [r.target.code for r in terms.parents((source, child))] == [parent]
    assert [r.target.code for r in terms.children((source, parent))] == [child]
    assert [(r.target.code, r.depth) for r in terms.ancestors((source, child), max_depth=5)] == [(parent, 1)]
    assert [(r.target.code, r.depth) for r in terms.descendants((source, parent), max_depth=5)] == [(child, 1)]


@pytest.mark.parametrize("source", ["ICD10", "ICD9CM"])
def test_who_icd_subsumes_answers_from_the_edge(walk, source):
    pytest.importorskip("fastapi")
    from starlette.testclient import TestClient

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    _path, terms = walk
    # The app opens its own connection to the same file.
    app = create_fhir_app(FhirApiSettings(db_path=_db_path_of(terms), prepare_cache=False))
    with TestClient(app) as client:
        uri = _URIS[source]
        for code_a, code_b, outcome in (
            (_PARENT[source], _CHILD[source], "subsumes"),
            (_CHILD[source], _PARENT[source], "subsumed-by"),
        ):
            r = client.get(
                "/fhir/CodeSystem/$subsumes",
                params={"system": uri, "codeA": code_a, "codeB": code_b},
            )
            assert r.status_code == 200, r.text
            assert _outcome(r) == outcome


def _outcome(response) -> str:
    body = response.json()
    return next(p["valueCode"] for p in body["parameter"] if p["name"] == "outcome")


def _db_path_of(terms) -> Path:
    path = terms.engine.con.execute("SELECT database_name, path FROM duckdb_databases() WHERE NOT internal").fetchone()
    return Path(path[1])


def test_hierarchy_families_and_strategies_agree():
    """The PAR family lives in three places (the strategy registry and two
    engine sets). A source declared hierarchical in one and missing from
    another is how EV5672-1 hid 34,699 edges."""
    for source, strategy in SOURCE_STRATEGIES.items():
        if not isinstance(strategy, (IcdStrategy, HcpcsStrategy, LoincStrategy)):
            continue
        assert source in _engine_base._PAR_HIERARCHY_SOURCES, source
        assert source in prepared._PAR_SOURCES, source
    assert isinstance(SOURCE_STRATEGIES["ICD10"], IcdStrategy)
    assert isinstance(SOURCE_STRATEGIES["ICD9CM"], IcdStrategy)


# ---------------------------------------------------------------------------
# EV5672-2 (MEDIUM) — the walk enumerated every path through a diamond
# ---------------------------------------------------------------------------

# A ladder of ``_LADDER_LAYERS`` layers; every node has the two nodes of the
# next layer as parents, so ``2 ** layers`` distinct routes lead from the
# bottom node to each node of the top layer. A walk that keeps one row per
# route cannot finish under a small memory cap; one row per (concept, depth)
# does it at once.
_LADDER_LAYERS = 22


def _ladder_db(tmp_path: Path) -> Path:
    path = tmp_path / "ladder.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,"
        " SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
    for layer in range(_LADDER_LAYERS + 2):
        for side in (0, 1):
            code = f"L{layer}S{side}"
            con.execute("INSERT INTO mrconso VALUES (?, 'PT', ?, ?, 'N', 'SNOMEDCT_US', ?)",
                        [code, f"Name {code}", f"A{code}", f"C{code}"])
            if layer < _LADDER_LAYERS + 1:
                for parent_side in (0, 1):
                    parent = f"L{layer + 1}S{parent_side}"
                    con.execute("INSERT INTO mrrel VALUES (?, ?, 'inverse_isa', 'PAR')", [f"A{code}", f"A{parent}"])
                    con.execute("INSERT INTO mrrel VALUES (?, ?, 'isa', 'CHD')", [f"A{parent}", f"A{code}"])
    con.close()
    return path


@pytest.mark.parametrize("path", ["raw", "prepared"])
def test_diamond_ladder_walk_does_not_enumerate_routes(tmp_path, path):
    db = _ladder_db(tmp_path)
    if path == "prepared":
        from medterm4ds.engines.duckdb.prepared import prepare_mt4ds_schema

        con = duckdb.connect(str(db))
        try:
            prepare_mt4ds_schema(con, replace=True)
        finally:
            con.close()
        terms = mt.connect(db, memory_limit="256MB")
        assert terms.engine._walk_edges_cover_source("SNOMEDCT_US")
    else:
        terms = mt.connect(db, memory_limit="256MB")
    try:
        engine = terms.engine
        top = _LADDER_LAYERS + 1
        ancestors = terms.hierarchy(("SNOMEDCT_US", "L0S0"), direction="ancestors", max_depth=top)
        # 2 nodes per layer, every layer of the ladder once: no route counted twice.
        assert sorted({(r.target.code, r.depth) for r in ancestors}) == sorted(
            (f"L{layer}S{side}", layer) for layer in range(1, top + 1) for side in (0, 1)
        )
        assert len(ancestors) == 2 * top
        descendants = terms.hierarchy((("SNOMEDCT_US", f"L{top}S0"),), direction="descendants", max_depth=top)
        assert sorted((r.target.code, r.depth) for r in descendants) == sorted(
            (f"L{top - depth}S{side}", depth) for depth in range(1, top + 1) for side in (0, 1)
        )
    finally:
        terms.close()
        del engine


# ---------------------------------------------------------------------------
# EV5672-3 (LOW) — get_ancestors_bfs depth
# ---------------------------------------------------------------------------

def test_ancestors_bfs_reports_the_layer(tmp_path):
    from medterm4ds.services.hierarchy import get_ancestors_bfs

    terms = mt.connect(_ladder_db(tmp_path))
    try:
        relations, capped = get_ancestors_bfs(CodeRef("SNOMEDCT_US", "L0S0"), engine=terms.engine, max_depth=4)
    finally:
        terms.close()
    assert capped is True  # the ladder continues above depth 4
    assert sorted((r.target.code, r.depth) for r in relations) == sorted(
        (f"L{layer}S{side}", layer) for layer in range(1, 5) for side in (0, 1)
    )


# ---------------------------------------------------------------------------
# EV5672-5 (LOW) — MCP code_relations limit on the ancestor walk
# ---------------------------------------------------------------------------

def _mcp_runtime(db: Path):
    pytest.importorskip("mcp")
    from medterm4ds.apps.mcp import McpRuntime, McpSettings

    runtime = McpRuntime(McpSettings(db_path=db, prepare_cache=False))
    runtime.open()
    return runtime


def test_mcp_ancestors_refuse_a_negative_limit(tmp_path):
    runtime = _mcp_runtime(_who_icd_db(tmp_path))
    try:
        for direction in ("ancestors", "descendants", "parents"):
            with pytest.raises(ValueError, match="limit must be non-negative"):
                runtime.code_relations(
                    codes=["T00.6"], sources=["ICD10"], direction=direction, max_depth=2, limit=-1,
                )
        with pytest.raises(TypeError, match="limit must be an integer"):
            runtime.code_relations(
                codes=["T00.6"], sources=["ICD10"], direction="ancestors", max_depth=2, limit=True,
            )
        # The cap still means what it did: one row past it proves more existed.
        answer = runtime.code_relations(
            codes=["T00.6"], sources=["ICD10"], direction="ancestors", max_depth=2, limit=0,
        )
        assert answer == {"results": [], "truncated": True}
    finally:
        runtime.close()


# ---------------------------------------------------------------------------
# EV5672-6 (LOW) — REST /hierarchy reads the knobs strictly
# ---------------------------------------------------------------------------

def test_rest_hierarchy_knobs_are_strict(tmp_path):
    pytest.importorskip("fastapi")
    from starlette.testclient import TestClient

    from medterm4ds.apps.api import ApiSettings, create_app

    body = {"codes": [{"source": "ICD10", "code": "T00.6"}], "direction": "ancestors", "max_depth": 2}
    app = create_app(ApiSettings(db_path=_who_icd_db(tmp_path), prepare_cache=False))
    with TestClient(app) as client:
        ok = client.post("/hierarchy", json=body)
        assert ok.status_code == 200, ok.text
        for knob in (
            {"max_depth": True}, {"max_depth": "5"}, {"max_depth": 1.0},
            {"limit": "3"}, {"limit": True},
            {"include_retired": "no"}, {"include_retired": 1},
        ):
            refused = client.post("/hierarchy", json={**body, **knob})
            assert refused.status_code == 422, (knob, refused.text)
        served = client.post("/hierarchy", json={**body, "max_depth": 5, "limit": 1, "include_retired": False})
        assert served.status_code == 200, served.text


# ---------------------------------------------------------------------------
# EV5672-8 (LOW) — the Athena fast path falls back loudly, and only on duckdb errors
# ---------------------------------------------------------------------------

def test_athena_fast_path_fallback_is_logged(tmp_path, monkeypatch, caplog):
    import logging

    pytest.importorskip("fastapi")
    from starlette.testclient import TestClient

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    monkeypatch.setenv("MEDTERM4DS_ATHENA_SUBSUMES", "1")
    app = create_fhir_app(FhirApiSettings(db_path=_who_icd_db(tmp_path), prepare_cache=False))
    with TestClient(app) as client, caplog.at_level(logging.WARNING):
        r = client.get(
            "/fhir/CodeSystem/$subsumes",
            params={"system": _URIS["ICD10"], "codeA": "T00", "codeB": "T00.6"},
        )
    assert r.status_code == 200, r.text
    assert _outcome(r) == "subsumes"  # the UMLS walk answered
    assert any("Athena subsumes fast path unavailable" in rec.message for rec in caplog.records), [
        rec.message for rec in caplog.records
    ]
