"""QC-02 mapping (v0.0.18 loop): EV5669 (SKEPTIC).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pytest

import medterm4ds as mt
from medterm4ds import CodeRef
from medterm4ds.core.config import local_duckdb_config
from medterm4ds.engines.duckdb.engine import LocalDuckDBEngine

pytest.importorskip("fastapi")
from starlette.testclient import TestClient  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent))
from slim_lookup_fixture import build_lookup_db  # noqa: E402

S, DM = "SNOMEDCT_US", "44054006"
ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"
# In SYSTEM_TO_FHIR_URI (an output namespace, QC-367) and in no database.
ABSENT_TARGET = "urn:medterm4ds:CodeSystem:patient-friendly"


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "umls.duckdb"
    build_lookup_db(path)
    return path


# ---------------------------------------------------------------------------
# EV5669-1 (MEDIUM) — $translate on a registered target the database lacks
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def fhir(tmp_path_factory):
    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    db_path = _db(tmp_path_factory.mktemp("ev5669"))
    settings = FhirApiSettings(db_path=db_path, prepare_cache=False)
    with TestClient(create_fhir_app(settings), raise_server_exceptions=False) as client:
        yield client


def _translate(client, method="GET", **extra):
    query = {"system": "http://snomed.info/sct", "code": DM, "targetSystem": ABSENT_TARGET, **extra}
    if method == "GET":
        return client.get("/fhir/ConceptMap/$translate", params=query)
    body = {
        "resourceType": "Parameters",
        "parameter": [
            {"name": "system", "valueString": "http://snomed.info/sct"},
            {"name": "code", "valueString": DM},
            {"name": "targetSystem", "valueString": ABSENT_TARGET},
        ],
    }
    return client.post("/fhir/ConceptMap/$translate", json=body, params=extra)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_translate_absent_registry_target_is_an_outcome_ev5669_1(fhir, method):
    response = _translate(fhir, method)
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/fhir+json")
    issue = response.json()["issue"][0]
    assert issue["severity"] == "error"
    assert "target source(s) not found in this database" in issue["diagnostics"]
    assert "PATIENT_FRIENDLY" in issue["diagnostics"]


def test_translate_absent_target_in_a_batch_agrees_with_the_direct_route_ev5669_1(fhir):
    direct = _translate(fhir, "GET").json()["issue"][0]["diagnostics"]
    url = f"/ConceptMap/$translate?system=http://snomed.info/sct&code={DM}&targetSystem={ABSENT_TARGET}"
    response = fhir.post("/fhir", json={"resourceType": "Bundle", "type": "batch", "entry": [{"request": {"method": "GET", "url": url}}]})
    entry = response.json()["entry"][0]
    assert entry["response"]["status"] == "400"
    assert direct in entry["resource"]["issue"][0]["diagnostics"]


# ---------------------------------------------------------------------------
# EV5669-2 (LOW) — POST $translate unknown query-string parameter
# ---------------------------------------------------------------------------

def test_translate_post_rejects_an_unknown_query_parameter_ev5669_2(fhir):
    query = {"system": "http://snomed.info/sct", "code": DM, "targetSystem": ICD10CM}
    get_message = fhir.get("/fhir/ConceptMap/$translate", params={**query, "zzz": "1"}).json()["issue"][0]["diagnostics"]
    assert "zzz" in get_message
    body = {
        "resourceType": "Parameters",
        "parameter": [
            {"name": "system", "valueString": "http://snomed.info/sct"},
            {"name": "code", "valueString": DM},
            {"name": "targetSystem", "valueString": ICD10CM},
        ],
    }
    response = fhir.post("/fhir/ConceptMap/$translate", json=body, params={"zzz": "1"})
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/fhir+json")
    assert "zzz" in response.json()["issue"][0]["diagnostics"]
    # The declared parameters still pass.
    assert fhir.post("/fhir/ConceptMap/$translate", json=body, params={"url": "urn:medterm4ds:crosswalk"}).status_code == 200


# ---------------------------------------------------------------------------
# EV5669-3 (MEDIUM) / EV5669-4 (LOW) — CLI bulk map and conceptmap mapping
# ---------------------------------------------------------------------------

def _cli(tmp_path: Path, argv: list[str], sources: str = "SNOMEDCT_US") -> list[str]:
    from medterm4ds.apps.cli import main

    out = tmp_path / "out.jsonl"
    command, sub, *rest = argv
    argv = [command, sub, "--db", str(_db(tmp_path)), "--sources", sources, "--limit", "5",
            "--output", str(out), *rest]
    with pytest.raises(SystemExit) as exc:
        main(argv)
    # SystemExit with a message: the interpreter prints it and exits 1.
    message = exc.value.code
    assert not out.exists() or out.stat().st_size > 0, "a rejected run left an empty output file"
    return [message]


@pytest.mark.parametrize("argv, fragment", [
    (["bulk", "map", "--target-sources", "NOPE"], "target source(s) not found in this database: 'NOPE'"),
    (["bulk", "map", "--target-sources", "http://hl7.org/fhir/sid/icd-10-cm"], "looks like a URI/OID"),
        (["conceptmap", "mapping", "--target-sources", "NOPE"], "target source(s) not found in this database: 'NOPE'"),
    (["conceptmap", "mapping", "--target-sources", "PATIENT_FRIENDLY"], "target source(s) not found in this database: 'PATIENT_FRIENDLY'"),
])
def test_bulk_mapping_commands_name_a_bad_target_ev5669_3(tmp_path, argv, fragment):
    (message,) = _cli(tmp_path, argv)
    assert message.startswith("Error: ")
    assert fragment in message
    assert "Traceback" not in message


def test_uri_form_sources_is_a_clean_line_on_every_bulk_command_ev5669_3(tmp_path):
    for command, sub in [("bulk", "map"), ("bulk", "lookup"), ("bulk", "hierarchy"),
                         ("bulk", "patient-friendly"), ("conceptmap", "mapping")]:
        rest = ["--target-sources", "ICD10CM"] if sub in ("map", "mapping") else []
        if sub == "hierarchy":
            rest += ["--direction", "parents", "--max-depth", "1"]
        (message,) = _cli(tmp_path, [command, sub, *rest], sources="http://snomed.info/sct")
        assert message.startswith("Error: source expects a UMLS SAB string"), (command, sub, message)


@pytest.mark.parametrize("argv", [["bulk", "map"], ["conceptmap", "mapping"]])
def test_empty_target_sources_is_reported_by_its_own_flag_ev5669_4(tmp_path, argv):
    (message,) = _cli(tmp_path, [*argv, "--target-sources", ""])
    assert "--target-sources must contain at least one" in message
    assert "--sources must" not in message


def test_sources_message_is_unchanged_ev5669_4(tmp_path):
    from medterm4ds.apps.cli import build_parser, main

    argv = ["bulk", "map", "--db", str(_db(tmp_path)), "--sources", "", "--target-sources", "ICD10CM",
            "--output", str(tmp_path / "o.jsonl")]
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert str(exc.value.code).startswith("--sources must contain at least one")


# ---------------------------------------------------------------------------
# EV5669-5 (LOW) — REST /map integer knobs
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def rest(tmp_path_factory):
    from medterm4ds.apps.api import ApiSettings, create_app

    db_path = _db(tmp_path_factory.mktemp("ev5669rest"))
    settings = ApiSettings(db_path=db_path, sources=("SNOMEDCT_US", "ICD10CM"), prepare_cache=False)
    with TestClient(create_app(settings)) as client:
        yield client


@pytest.mark.parametrize("knob, value", [
    ("max_results_per_code", True), ("max_results_per_code", 1.0), ("max_results_per_code", "5"),
    ("max_depth", True), ("max_depth", 1.0), ("max_depth", "1"),
])
def test_rest_map_refuses_non_integer_knobs_ev5669_5(rest, knob, value):
    payload = {"codes": [{"source": S, "code": DM}], "target_sources": ["ICD10CM"], knob: value}
    response = rest.post("/map", json=payload)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][-1] == knob


def test_rest_map_still_accepts_integers_ev5669_5(rest):
    payload = {"codes": [{"source": S, "code": DM}], "target_sources": ["ICD10CM"],
               "max_results_per_code": 5, "max_depth": 0}
    assert rest.post("/map", json=payload).status_code == 200


def test_facade_refuses_the_same_values_ev5669_5(tmp_path):
    terms = mt.connect(_db(tmp_path))
    for knob, value in [("max_results_per_code", True), ("max_depth", True)]:
        with pytest.raises(TypeError, match=knob):
            terms.map([(S, DM)], target_sources=["ICD10CM"], **{knob: value})
    terms.close()


# ---------------------------------------------------------------------------
# The engine's presence rule has one definition (shared by map and the bulk
# commands' pre-flight).
# ---------------------------------------------------------------------------

def test_engine_target_presence_rule_is_public_ev5669_3(tmp_path):
    con = duckdb.connect(str(_db(tmp_path)))
    engine = LocalDuckDBEngine(con, config=local_duckdb_config("low"))
    try:
        engine.require_target_sources_present(["ICD10CM", "NOPE"])  # any known: allowed
        with pytest.raises(ValueError, match="not found in this database: 'NOPE'"):
            engine.require_target_sources_present(["NOPE"])
        rows = engine.get_code_mappings([CodeRef(S, DM)], target_sources=["NOPE", "ICD10CM"])
    finally:
        con.close()
    assert [m.target.source for m in rows] == ["ICD10CM"]
