"""QC-08 optimize (EV5654 SKEPTIC / EV5655 HISTORIAN).

``A19`` has five leaves here (``A19.0`` .. ``A19.2``, ``A19.8``, ``A19.9``), as in
ICD-10-CM. The input of the first four is the case the exclude branch was
written for.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

import medterm4ds as mt
from medterm4ds.core.models import CodeRef
from medterm4ds.engines.api import RemoteApiEngine
from medterm4ds.services.optimize import optimize_codes

LEAVES = ["A19.0", "A19.1", "A19.2", "A19.8", "A19.9"]
FOUR_LEAVES = LEAVES[:4]
URI_SOURCE = "http://hl7.org/fhir/sid/icd-10-cm"


def _make_duckdb(path: Path) -> None:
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
        con.execute(
            "CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)"
        )
        con.executemany(
            "INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (code, "PT", f"code {code}", f"AU_{code}", "N", "ICD10CM", "C_A19")
                for code in ["A19", *LEAVES, "A00.0"]
            ],
        )
        con.executemany(
            "INSERT INTO mrrel VALUES (?, ?, ?, ?)",
            [
                (f"AU_{leaf}", "AU_A19", "isa", "PAR")
                for leaf in LEAVES
            ],
        )
    finally:
        con.close()


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "umls.duckdb"
    _make_duckdb(path)
    return path


@pytest.fixture
def terms(db_path):
    with mt.connect(db_path, prepare_cache=True, cache_sources=["ICD10CM"]) as instance:
        yield instance


def _includes(result):
    return [rule.include.code for rule in result.rules]


# --- EV5654-1 (HIGH): flat rules must expand to the input valueset ---------


def test_flat_rules_never_list_an_excluded_code_as_an_include_ev5654_1(terms):
    compact = terms.optimize("ICD10CM", FOUR_LEAVES)
    assert compact.rules[0].exclude == (CodeRef("ICD10CM", "A19.9"),)

    flat = terms.optimize("ICD10CM", FOUR_LEAVES, output_format="flat")

    assert _includes(flat) == FOUR_LEAVES
    assert all(rule.exclude == () for rule in flat.rules)
    assert flat.original_count == 4
    assert flat.optimized_count == len(flat.rules) == 4
    assert flat.reduction == 0.0


def test_flat_rules_keep_an_exact_rollup_ev5654_1(terms):
    flat = terms.optimize("ICD10CM", LEAVES, output_format="flat")

    assert _includes(flat) == ["A19"]
    assert flat.optimized_count == 1
    assert flat.reduction == pytest.approx(80.0)


def test_flat_rules_count_only_what_they_emit_ev5654_1(terms):
    flat = terms.optimize("ICD10CM", [*FOUR_LEAVES, "A00.0"], output_format="flat")

    assert sorted(_includes(flat)) == sorted([*FOUR_LEAVES, "A00.0"])
    assert "A19.9" not in _includes(flat)


def test_flat_result_round_trips_through_to_dict_ev5654_1(terms):
    payload = terms.optimize(
        "ICD10CM", FOUR_LEAVES, output_format="flat", include_codes=True
    ).to_dict(include_codes=True)

    assert [row["include"] for row in payload["rules"]] == FOUR_LEAVES
    assert [row["exclude"] for row in payload["rules"]] == [[]] * 4


# --- EV5654-2 (MEDIUM): a non-string relationship is a named TypeError -----


@pytest.mark.parametrize("relationship", [5, ["isa"], b"isa", True])
def test_non_string_relationship_is_a_named_type_error_ev5654_2(terms, relationship):
    with pytest.raises(TypeError, match="relationship must be a string or None"):
        terms.optimize("ICD10CM", "E11.9", relationship=relationship)  # type: ignore[arg-type]


@pytest.mark.parametrize("relationship", [5, ["isa"]])
def test_service_rejects_a_non_string_relationship_ev5654_2(terms, relationship):
    with pytest.raises(TypeError, match="relationship must be a string or None"):
        optimize_codes(
            [CodeRef("ICD10CM", "A19.0")], engine=terms.engine, relationship=relationship
        )


def test_string_and_default_relationships_are_unchanged_ev5654_2(terms):
    assert terms.optimize("ICD10CM", "A19.0", relationship=None).relationship == "isa"
    # EV5687-2: an explicitly empty relationship is refused (QC-378/387/
    # 389/395); this line pinned the earlier "empty adopts the default".
    with pytest.raises(ValueError, match="relationship must be a non-empty"):
        terms.optimize("ICD10CM", "A19.0", relationship="")
    assert terms.optimize("ICD10CM", "A19.0", relationship="is-a").relationship == "is-a"


# --- EV5654-3 (MEDIUM): an empty code list is an error on every surface ----


def test_empty_codes_raise_on_the_facade_ev5654_3(terms):
    with pytest.raises(ValueError, match="codes must not be empty"):
        terms.optimize("ICD10CM", [])


def test_empty_codes_raise_at_the_engine_ev5654_3(terms):
    with pytest.raises(ValueError, match="codes must not be empty"):
        terms.engine.optimize_codes([])


def test_empty_codes_are_a_400_on_rest_ev5654_3(db_path):
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    from medterm4ds.apps.api import ApiSettings, create_app

    app = create_app(
        ApiSettings(
            db_path=db_path,
            sources=("ICD10CM",),
            memory_profile="low",
            prepare_cache=False,
        )
    )
    with fastapi_testclient.TestClient(app) as client:
        response = client.post("/optimize", json={"codes": []})

    assert response.status_code == 400
    assert "codes must not be empty" in response.json()["detail"]


# --- EV5654-4 (LOW): a URI-form source gets the SAB diagnostic -------------


def test_uri_source_gets_the_sab_diagnostic_on_the_facade_ev5654_4(terms):
    with pytest.raises(ValueError, match="expects a UMLS SAB string.*URI/OID"):
        terms.optimize(URI_SOURCE, "A19.0")


def test_uri_source_gets_the_sab_diagnostic_on_rest_ev5654_4(db_path):
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    from medterm4ds.apps.api import ApiSettings, create_app

    app = create_app(
        ApiSettings(
            db_path=db_path,
            sources=("ICD10CM",),
            memory_profile="low",
            prepare_cache=False,
        )
    )
    with fastapi_testclient.TestClient(app) as client:
        response = client.post(
            "/optimize", json={"codes": [{"source": URI_SOURCE, "code": "A19.0"}]}
        )

    assert response.status_code == 400
    assert "expects a UMLS SAB string" in response.json()["detail"]


def test_unknown_source_keeps_the_no_codes_message_ev5654_4(terms):
    with pytest.raises(ValueError, match="has no codes in this database"):
        terms.optimize("NOSUCHSAB", "A19.0")


# --- EV5655-1 (MEDIUM): an iterator of codes is optimized like a list ------


@pytest.mark.parametrize(
    "make_codes",
    [
        lambda: (code for code in FOUR_LEAVES),
        lambda: iter(FOUR_LEAVES),
        lambda: map(str, FOUR_LEAVES),
    ],
    ids=["generator", "iterator", "map"],
)
def test_iterator_codes_optimize_like_a_list_ev5655_1(terms, make_codes):
    expected = terms.optimize("ICD10CM", FOUR_LEAVES)

    result = terms.optimize("ICD10CM", make_codes())

    assert result == expected
    assert result.original_count == 4


# --- EV5655-2 (LOW): remote optimize agrees with the local objects ----------


def test_remote_optimize_carries_covered_codes_by_default_ev5655_2():
    requests: list[dict] = []
    response = {
        "results": [
            {
                "source": "ICD10CM",
                "relationship": "isa",
                "strategy": "greedy_hierarchy",
                "original_count": 4,
                "optimized_count": 1,
                "reduction": 75.0,
                "rules": [
                    {
                        "include_source": "ICD10CM",
                        "include": "A19",
                        "exclude": [],
                        "covered_codes": [
                            {"source": "ICD10CM", "code": code} for code in FOUR_LEAVES
                        ],
                        "excluded_codes": [],
                    }
                ],
            }
        ]
    }

    def transport(path, payload):
        assert path == "/optimize"
        requests.append(dict(payload))
        return response

    engine = RemoteApiEngine("http://terminology.example", transport=transport)
    result = engine.optimize_codes([CodeRef("ICD10CM", code) for code in FOUR_LEAVES])

    assert requests[0]["include_codes"] is True
    assert result.rules[0].covered_codes == tuple(CodeRef("ICD10CM", c) for c in FOUR_LEAVES)


def test_remote_to_dict_still_omits_the_lists_by_default_ev5655_2():
    payload = {
        "results": [
            {
                "source": "ICD10CM",
                "relationship": "isa",
                "original_count": 1,
                "optimized_count": 1,
                "reduction": 0.0,
                "rules": [
                    {
                        "include_source": "ICD10CM",
                        "include": "A19.0",
                        "exclude": [],
                        "covered_codes": [{"source": "ICD10CM", "code": "A19.0"}],
                        "excluded_codes": [],
                    }
                ],
            }
        ]
    }
    engine = RemoteApiEngine(
        "http://terminology.example", transport=lambda path, request: payload
    )

    row = engine.optimize_codes([CodeRef("ICD10CM", "A19.0")]).to_dict()

    assert "covered_codes" not in row["rules"][0]


# --- EV5655-3 (LOW): a CodeRef in the two-argument form is a TypeError ------


def test_code_ref_in_the_two_argument_form_is_a_type_error_ev5655_3(terms):
    with pytest.raises(TypeError, match="code must be a string or a sequence of strings"):
        terms.optimize("ICD10CM", [CodeRef("ICD10CM", "A19.0")])


def test_code_ref_in_the_one_argument_form_is_optimized_ev5655_3(terms):
    result = terms.optimize([CodeRef("ICD10CM", "A19.0")])

    assert _includes(result) == ["A19.0"]


# --- recorded, not filed: MCP validates the render format before the run ---


def test_mcp_output_format_is_refused_before_the_run(db_path, monkeypatch):
    mcp_app = pytest.importorskip("medterm4ds.apps.mcp")
    run: list = []

    def fail(*args, **kwargs):  # pragma: no cover - the run must not happen
        run.append(args)
        raise AssertionError("optimize ran before output_format was validated")

    monkeypatch.setattr(mcp_app, "optimize_codes", fail)
    runtime = mcp_app.McpRuntime(
        mcp_app.McpSettings(
            db_path=db_path,
            sources=("ICD10CM",),
            memory_profile="low",
            prepare_cache=False,
        )
    )
    runtime.open()
    try:
        with pytest.raises(ValueError, match="output_format must be dict, table, or tree"):
            runtime.optimize(codes=["A19.0"], source="ICD10CM", output_format="xml")
    finally:
        runtime.close()
    assert run == []
