"""QC-03 (EV5639, EV5640, EV5641), part 2: a capped or cut hierarchy walk
says so, mutual isa answers one outcome, and closure tables end with the
app that built them."""

from __future__ import annotations

import logging
from pathlib import Path

import duckdb
import pytest

from medterm4ds.core.models import CodeRef, CodeRelation
from medterm4ds.engines.fhir import closure as closure_module
from medterm4ds.services import hierarchy

S = "SNOMEDCT_US"
SCT = "http://snomed.info/sct"
# A seven-step chain C7 -> C6 -> ... -> C0 (each code is the parent of the
# next), two codes that are parents of each other, one inactive code.
_CHAIN = [f"C{i}" for i in range(8)]
_MUTUAL = ("P", "Q")
_INACTIVE = "106080006"


def _rel(asked: str, related: str) -> CodeRelation:
    return CodeRelation(source=CodeRef(S, asked), target=CodeRef(S, related), relationship="isa")


class _Tree:
    """parent -> children, answered through the one layer query both BFS
    walks use (``get_code_relations``, direction, max_depth=1)."""

    def __init__(self, edges: dict[str, list[str]]):
        self.edges = edges
        self.queries = 0

    def relations(self, codes, *, engine, direction, max_depth, include_retired=False, limit=None):
        assert max_depth == 1
        self.queries += 1
        if direction == "children":
            return [_rel(r.code, c) for r in codes for c in self.edges.get(r.code, [])]
        assert direction == "parents"
        return [_rel(r.code, parent) for r in codes for parent, kids in self.edges.items() if r.code in kids]


def _patch(monkeypatch, edges):
    tree = _Tree(edges)
    monkeypatch.setattr(hierarchy, "get_code_relations", tree.relations)
    return tree


def _make_db(path: Path) -> None:
    con = duckdb.connect(str(path))
    try:
        con.execute("""CREATE TABLE mrconso (
            CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,
            SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR
        )""")
        con.execute("""CREATE TABLE mrrel (
            AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR
        )""")
        atoms = [
            ("73211009", "N", "Diabetes mellitus"),
            ("44054006", "N", "Type 2 diabetes mellitus"),
            (_INACTIVE, "O", "Gastrointestinal tract observation"),
            *((code, "N", f"Name of {code}") for code in (*_CHAIN, *_MUTUAL)),
        ]
        con.executemany(
            "INSERT INTO mrconso VALUES (?, 'PT', ?, ?, ?, ?, ?)",
            [(code, name, f"A{code}", suppress, S, f"C{code}") for code, suppress, name in atoms],
        )
        rels = [("A44054006", "A73211009")]
        rels += [(f"A{_CHAIN[i + 1]}", f"A{_CHAIN[i]}") for i in range(len(_CHAIN) - 1)]
        rels += [(f"A{_MUTUAL[0]}", f"A{_MUTUAL[1]}"), (f"A{_MUTUAL[1]}", f"A{_MUTUAL[0]}")]
        con.executemany(
            "INSERT INTO mrrel VALUES (?, ?, 'isa', 'PAR')", rels,
        )
    finally:
        con.close()


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "umls.duckdb"
    _make_db(path)
    return path


def _outcome(client, method: str, **kwargs):
    response = getattr(client, method)("/fhir/CodeSystem/$subsumes", **kwargs)
    assert response.status_code == 200, response.text
    return response.json()["parameter"][0]["valueCode"]


class TestEv5639_1CappedWalk:
    @pytest.mark.parametrize("walk", ["ancestors", "descendants"])
    def test_the_row_limit_is_read_from_the_rows_not_the_flag(self, monkeypatch, walk):
        # The flag is the depth signal. A caller asks for one row past its
        # limit: the row over it (here the third) is what proves a cut.
        _patch(monkeypatch, {"ROOT": ["TOP"], "TOP": ["MID", "SIDE"], "MID": ["LOW"]})
        seed = CodeRef(S, "LOW" if walk == "ancestors" else "TOP")
        # (two rows, three rows): the third row exists and comes back only
        # when the caller asks for it.
        rows = {
            "ancestors": (["MID", "TOP"], ["MID", "TOP", "ROOT"]),
            "descendants": (["MID", "SIDE"], ["MID", "SIDE", "LOW"]),
        }[walk]
        for limit, expected in ((2, rows[0]), (3, rows[1]), (4, rows[1])):
            relations, truncated = getattr(hierarchy, f"get_{walk}_bfs")(
                seed, engine=None, max_depth=5, limit=limit,
            )
            assert [r.target.code for r in relations] == expected
            assert truncated is False

    def test_a_capped_closure_table_says_it_is_incomplete(self, monkeypatch, caplog):
        # broad has three children, one more than the walk limit: adding it
        # alone used to record nothing and report a complete closure.
        _patch(monkeypatch, {"broad": ["c1", "c2", "c3"]})
        monkeypatch.setattr(closure_module, "_WALK_LIMIT", 2)
        table = closure_module.ClosureTable("cap")
        with caplog.at_level(logging.WARNING, logger="medterm4ds.engines.fhir.closure"):
            table.add_concepts([("broad", S, "broad")], engine=None)
        assert table.incomplete_since is True
        assert "Descendant walk capped" in caplog.text

    def test_a_walk_that_fits_the_limit_exactly_leaves_the_table_complete(self, monkeypatch, caplog):
        _patch(monkeypatch, {"broad": ["c1", "c2"]})
        monkeypatch.setattr(closure_module, "_WALK_LIMIT", 2)
        table = closure_module.ClosureTable("exact")
        with caplog.at_level(logging.WARNING, logger="medterm4ds.engines.fhir.closure"):
            table.add_concepts([("broad", S, "broad")], engine=None)
        assert table.incomplete_since is False
        assert caplog.text == ""

    @pytest.mark.parametrize("walk", ["get_ancestors_bfs", "get_descendants_bfs"])
    def test_the_depth_cap_on_a_complete_upward_walk_is_not_reported(self, monkeypatch, walk):
        _patch(monkeypatch, {"TOP": ["LOW"]})
        seed = CodeRef(S, "LOW" if walk == "get_ancestors_bfs" else "TOP")
        relations, truncated = getattr(hierarchy, walk)(seed, engine=None, max_depth=1)
        assert len(relations) == 1
        assert truncated is False

    @pytest.mark.parametrize("reverse", [False, True])
    def test_a_capped_closure_table_says_it_is_incomplete_in_both_orders(self, monkeypatch, caplog, reverse):
        # 'narrow' sits 23 levels below 'broad', further than the closure's
        # depth of 20: the upward walk cannot see broad, and the downward
        # walk stops at the row cap before it reaches narrow.
        edges = {"broad": ["side", "n1"]}
        edges.update({f"n{i}": [f"n{i + 1}"] for i in range(1, 23)})
        edges["n22"] = ["narrow"]
        _patch(monkeypatch, edges)
        monkeypatch.setattr(closure_module, "_WALK_LIMIT", 2)
        concepts = [("narrow", S, "narrow"), ("broad", S, "broad")]
        table = closure_module.ClosureTable("cap")
        with caplog.at_level(logging.WARNING, logger="medterm4ds.engines.fhir.closure"):
            table.add_concepts(concepts[::-1] if reverse else concepts, engine=None)
        assert table.incomplete_since is True
        assert "closure is incomplete" in caplog.text


class TestEv5639_2MutualIsa:
    def test_subsumes_answers_one_outcome_either_way(self, db_path):
        from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

        settings = FhirApiSettings(db_path=db_path, prepare_cache=False)
        app = create_fhir_app(settings)
        pytest.importorskip("fastapi")
        from starlette.testclient import TestClient

        with TestClient(app) as client:
            for code_a, code_b in (_MUTUAL, _MUTUAL[::-1]):
                assert _outcome(
                    client, "get", params={"system": SCT, "codeA": code_a, "codeB": code_b},
                ) == "equivalent"
            # an ordinary pair keeps its directional answers
            assert _outcome(
                client, "get", params={"system": SCT, "codeA": "73211009", "codeB": "44054006"},
            ) == "subsumes"
            assert _outcome(
                client, "get", params={"system": SCT, "codeA": "44054006", "codeB": "73211009"},
            ) == "subsumed-by"

    @pytest.mark.parametrize("code_a, code_b", [("P", "Q"), ("Q", "P")])
    def test_the_closure_table_answers_the_same(self, monkeypatch, code_a, code_b):
        _patch(monkeypatch, {_MUTUAL[0]: [_MUTUAL[1]], _MUTUAL[1]: [_MUTUAL[0]]})
        table = closure_module.ClosureTable("mutual")
        table.add_concepts([(code, S, code) for code in _MUTUAL], engine=None)
        assert table.check(code_a, code_b, S) == "equivalent"


class TestEv5639_4ActiveOnly:
    def test_active_only_is_not_an_r4_subsumes_parameter(self, db_path):
        from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

        app = create_fhir_app(FhirApiSettings(db_path=db_path, prepare_cache=False))
        pytest.importorskip("fastapi")
        from starlette.testclient import TestClient

        with TestClient(app) as client:
            base = {"system": SCT, "codeA": "73211009", "codeB": "44054006"}
            for value in ("true", "false"):
                response = client.get("/fhir/CodeSystem/$subsumes", params={**base, "activeOnly": value})
                assert response.status_code == 400
                assert response.json()["resourceType"] == "OperationOutcome"
                assert "activeOnly" in response.text
            body = {
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "codeA", "valueCode": "73211009"},
                    {"name": "codeB", "valueCode": "44054006"},
                    {"name": "activeOnly", "valueBoolean": False},
                ],
            }
            response = client.post("/fhir/CodeSystem/$subsumes", json=body)
            assert response.status_code == 400
            assert "activeOnly" in response.text

    def test_the_r4_parameter_list_is_the_known_set(self):
        from medterm4ds.apps.fhir_api import _SUBSUMES_KNOWN_PARAMS

        # https://hl7.org/fhir/R4/codesystem-operation-subsumes.html
        assert {"system", "codeA", "codeB", "version", "codingA", "codingB"} <= _SUBSUMES_KNOWN_PARAMS
        assert "activeOnly" not in _SUBSUMES_KNOWN_PARAMS

    def test_an_inactive_code_is_named_inactive(self, db_path):
        from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

        app = create_fhir_app(FhirApiSettings(db_path=db_path, prepare_cache=False))
        pytest.importorskip("fastapi")
        from starlette.testclient import TestClient

        with TestClient(app) as client:
            params = {"system": SCT, "codeA": _INACTIVE, "codeB": "44054006"}
            response = client.get("/fhir/CodeSystem/$subsumes", params=params)
            assert response.status_code == 400
            text = response.json()["issue"][0]["diagnostics"]
            assert f"Code {_INACTIVE!r} is not active" in text
            assert "is not known" not in text
            # an unknown code keeps the not-known message
            response = client.get(
                "/fhir/CodeSystem/$subsumes", params={**params, "codeA": "no-such-code"},
            )
            assert "is not known" in response.json()["issue"][0]["diagnostics"]


class TestEv5640_3AncestorCut:
    def test_the_service_names_the_codes_whose_walk_was_cut(self, db_path):
        from medterm4ds.engines.duckdb import LocalDuckDBEngine

        con = duckdb.connect(str(db_path), read_only=True)
        try:
            engine = LocalDuckDBEngine(con)
            refs = [CodeRef(S, code) for code in ("C7", "C2")]
            relations = hierarchy.get_ancestors(refs, engine=engine, max_depth=5)
            cut = hierarchy.seeds_with_ancestors_beyond(refs, relations, engine=engine, max_depth=5)
            assert [ref.code for ref in cut] == ["C7"]
            relations = hierarchy.get_ancestors(refs, engine=engine, max_depth=7)
            cut = hierarchy.seeds_with_ancestors_beyond(refs, relations, engine=engine, max_depth=7)
            assert cut == []
        finally:
            con.close()

    def test_python_ancestors_warns(self, db_path, caplog):
        import medterm4ds as mt

        terms = mt.connect(db_path)
        try:
            with caplog.at_level(logging.WARNING, logger="medterm4ds.client"):
                assert len(terms.ancestors(S, "C7")) == 5
            assert "ancestors" in caplog.text and "C7" in caplog.text
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="medterm4ds.client"):
                assert len(terms.ancestors(S, "C7", max_depth=7)) == 7
            assert caplog.text == ""
        finally:
            terms.close()

    def test_mcp_ancestors_carry_truncated(self, db_path):
        pytest.importorskip("fastmcp")
        from medterm4ds.apps.mcp import McpRuntime, McpSettings

        runtime = McpRuntime(McpSettings(db_path=db_path, prepare_cache=False))
        runtime.open()
        try:
            cut = runtime.ancestors(codes=["C7"], sources=[S])
            assert len(cut["results"]) == 5
            assert cut["truncated"] is True
            whole = runtime.ancestors(codes=["C7"], sources=[S], max_depth=7)
            assert len(whole["results"]) == 7
            assert whole["truncated"] is False
        finally:
            runtime.close()

    def test_mcp_ancestors_row_cap_is_exact(self, db_path):
        pytest.importorskip("fastmcp")
        from medterm4ds.apps.mcp import McpRuntime, McpSettings

        runtime = McpRuntime(McpSettings(db_path=db_path, prepare_cache=False))
        runtime.open()
        try:
            exact = runtime.code_relations(
                codes=["C3"], sources=[S], direction="ancestors", limit=3,
            )
            assert [row["target_code"] for row in exact["results"]] == ["C2", "C1", "C0"]
            assert exact["truncated"] is False
            cut = runtime.code_relations(
                codes=["C7"], sources=[S], direction="ancestors", limit=3,
            )
            assert len(cut["results"]) == 3
            assert cut["truncated"] is True
        finally:
            runtime.close()

    def test_cli_warns_on_stderr(self, db_path, capsys):
        from medterm4ds.apps.cli import main

        command = ["hierarchy", "ancestors", "--db", str(db_path), "--source", S, "--code", "C7"]
        assert main([*command, "--max-depth", "5"]) == 0
        assert len(capsys.readouterr().err.splitlines()) == 1
        capsys.readouterr()
        assert main([*command, "--max-depth", "7"]) == 0
        assert capsys.readouterr().err == ""


class TestEv5641_1ClosureLifetime:
    def test_app_shutdown_drops_the_closure_tables(self, db_path):
        from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

        pytest.importorskip("fastapi")
        from starlette.testclient import TestClient

        settings = FhirApiSettings(db_path=db_path, prepare_cache=False)
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "name", "valueString": "lifetime"},
                {"name": "concept", "valueCoding": {"system": SCT, "code": "73211009"}},
            ],
        }
        manager = closure_module.get_closure_manager()
        with TestClient(create_fhir_app(settings)) as client:
            response = client.post("/fhir/CodeSystem/$closure", json=body)
            assert response.status_code == 200, response.text
            assert manager.get("lifetime") is not None
        assert manager.get("lifetime") is None
        with TestClient(create_fhir_app(settings)) as client:
            response = client.post("/fhir/CodeSystem/$closure", json=body)
            assert [p["valueCoding"]["code"] for p in response.json()["parameter"] if p["name"] == "concept"] == [
                "73211009"
            ]

    def test_clear_drops_every_table(self):
        manager = closure_module.ClosureManager()
        manager.get_or_create("a")
        manager.reset("b")
        manager.clear()
        assert manager.list_names() == []


class _NoClose:
    def close(self):
        pass


class _NdcEngine:
    """An engine whose NDC answer is an RxNorm concept (EV5647-3's shape):
    one table of ``parents -> children`` over the RxNorm codes."""

    def __init__(self, edges):
        self.edges = edges

    def resolve_codes(self, codes):
        from medterm4ds.core.models import CodeResolution

        return [
            CodeResolution(
                input=ref,
                resolved=CodeRef("RXNORM", ref.code) if ref.source == "NDC" else None,
                status="active", match_type="exact",
            )
            for ref in codes
        ]

    def _layer(self, code, direction):
        if direction == "children":
            return self.edges.get(code, [])
        return [parent for parent, kids in self.edges.items() if code in kids]

    def get_code_relations(self, codes, *, direction, max_depth, include_retired=False, limit=None):
        """The engine's contract: one row per (seed, reached code, depth)."""
        rows = []
        for ordinal, ref in enumerate(codes):
            frontier, seen = [ref.code], {ref.code}
            for depth in range(1, max_depth + 1):
                nxt = []
                for code in frontier:
                    for hit in sorted(self._layer(code, direction)):
                        if hit not in seen:
                            seen.add(hit)
                            rows.append((ordinal, depth, hit))
                            nxt.append(hit)
                frontier = nxt
                if direction in ("parents", "children"):
                    break
        return [
            CodeRelation(
                source=codes[ordinal], target=CodeRef(codes[ordinal].source, hit),
                relationship="isa", depth=depth,
            )
            for ordinal, depth, hit in sorted(rows)
        ]


class TestCr001AncestorCutOnATranslatedSeed:
    """CR-001 (HIGH): the walk translates an NDC seed to its RxNorm concept;
    the cut check keyed its rows by the raw seed and raised ``KeyError``."""

    EDGES = {"000": ["001"], "001": ["002"], "002": ["003"]}

    def test_the_cut_check_follows_a_translated_seed(self):
        engine = _NdcEngine(self.EDGES)
        from medterm4ds.services import bulk

        rows = list(bulk.iter_hierarchy_bulk(
            [("NDC", "003")], engine=engine, direction="ancestors", max_depth=2,
        ))
        assert [(r.source.source, r.target.code) for r in rows] == [
            ("RXNORM", "002"), ("RXNORM", "001"),
        ]

    def test_a_mixed_batch_answers_and_names_the_seed_that_was_asked(self, caplog):
        import medterm4ds as mt

        engine = _NdcEngine({**self.EDGES, **{f"C{i}": [f"C{i + 1}"] for i in range(7)}})
        terms = mt.Terminology(engine)
        with caplog.at_level(logging.WARNING, logger="medterm4ds.client"):
            rows = terms.hierarchy([CodeRef("NDC", "003"), CodeRef(S, "C7")], direction="ancestors", max_depth=2)
        assert [(r.source.source, r.target.code) for r in rows] == [
            ("RXNORM", "002"), ("RXNORM", "001"), (S, "C6"), (S, "C5"),
        ]
        assert "NDC/003" in caplog.text and "SNOMEDCT_US/C7" in caplog.text

    @pytest.mark.parametrize("direction", ["ancestors", "ancestor"])
    def test_every_spelling_of_the_direction_warns(self, caplog, direction):
        # CR-007: the signal compared the raw string, so the documented
        # aliases were silent.
        import medterm4ds as mt

        class _Chain(_NdcEngine):
            def resolve_codes(self, codes):
                from medterm4ds.core.models import CodeResolution

                return [
                    CodeResolution(input=ref, resolved=None, status="active", match_type="original")
                    for ref in codes
                ]

        terms = mt.Terminology(_Chain({f"C{i}": [f"C{i + 1}"] for i in range(7)}))
        with caplog.at_level(logging.WARNING, logger="medterm4ds.client"):
            terms.hierarchy(S, "C7", direction=direction, max_depth=5)
        assert "were cut at max_depth=5" in caplog.text

    def test_cli_warns_for_the_alias_and_names_the_code_that_was_asked(self, db_path, monkeypatch, capsys):
        # CR-001 + CR-007 on the CLI: the NDC database answer and the alias.
        from medterm4ds.apps import cli
        from medterm4ds.engines.duckdb import LocalDuckDBEngine

        engine = _NdcEngine(self.EDGES)
        monkeypatch.setattr(cli, "_connect_read_only", lambda *a, **k: _NoClose())
        monkeypatch.setattr(cli, "LocalDuckDBEngine", lambda con, config=None: engine)
        command = ["hierarchy", "ancestors", "--db", str(db_path), "--source", "NDC", "--code", "003"]
        assert cli.main([*command, "--max-depth", "2"]) == 0
        out = capsys.readouterr()
        assert out.err.count("\n") == 1 and "NDC/003" in out.err
        capsys.readouterr()
        assert cli.main([*command, "--max-depth", "3"]) == 0
        assert capsys.readouterr().err == ""


class TestCr018OneWarningPerBulkRun:
    def test_the_warning_is_logged_once_naming_the_count(self, caplog):
        from medterm4ds.services import bulk

        class _TwoBatches(_NdcEngine):
            def resolve_codes(self, codes):
                from medterm4ds.core.models import CodeResolution

                return [
                    CodeResolution(input=ref, resolved=None, status="active", match_type="original")
                    for ref in codes
                ]

        edges = {f"S{i}": [f"S{i + 1}"] for i in range(12)}
        rows = bulk.iter_hierarchy_bulk(
            [(S, f"S{i}") for i in range(11, 5, -1)], engine=_TwoBatches(edges),
            direction="ancestors", max_depth=1, batch_size=2,
        )
        with caplog.at_level(logging.WARNING, logger="medterm4ds.services.bulk"):
            assert len(list(rows)) == 6
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "6 codes" in warnings[0].getMessage()
        assert "S11" in warnings[0].getMessage() and "S6" in warnings[0].getMessage()

    def test_no_warning_when_no_walk_was_cut(self, caplog):
        from medterm4ds.services import bulk

        class _Flat(_NdcEngine):
            def resolve_codes(self, codes):
                from medterm4ds.core.models import CodeResolution

                return [
                    CodeResolution(input=ref, resolved=None, status="active", match_type="original")
                    for ref in codes
                ]

        rows = bulk.iter_hierarchy_bulk(
            [(S, "S11"), (S, "S10")], engine=_Flat({"TOP": ["S11", "S10"]}),
            direction="ancestors", max_depth=1,
        )
        with caplog.at_level(logging.WARNING, logger="medterm4ds.services.bulk"):
            assert len(list(rows)) == 2
        assert caplog.text == ""
