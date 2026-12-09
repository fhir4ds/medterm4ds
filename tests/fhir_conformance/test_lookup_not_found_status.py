"""MEDTE-5: ``CodeSystem/$lookup`` for a code the system does not hold is an
error, as the FHIR R4 operation page shows it ("An error - e.g. the requested
code is not known": HTTP 400 with an OperationOutcome whose issue code is
``not-found``), on the direct routes and inside a batch.

Before the fix the operation answered HTTP 200 with that same OperationOutcome,
so a client that branches on the status took a missing code for a hit.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

SNOMED = "http://snomed.info/sct"
KNOWN = "73211009"      # Diabetes mellitus (seeded)
UNKNOWN = "999999999999"


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    from starlette.testclient import TestClient

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    from .conftest import _make_conformance_db

    root = tmp_path_factory.mktemp("lookup-not-found")
    db = root / "umls.duckdb"
    _make_conformance_db(db)
    settings = FhirApiSettings(
        db_path=db, memory_profile="low",
        search_index_dir=str(root / "no-index"), prepare_cache=False,
    )
    with TestClient(create_fhir_app(settings), raise_server_exceptions=False) as c:
        yield c


def _assert_not_found(response):
    assert response.status_code == 400, response.text
    assert response.headers["content-type"].startswith("application/fhir+json")
    issue = response.json()["issue"][0]
    assert issue["severity"] == "error" and issue["code"] == "not-found"
    assert issue["diagnostics"] == "Code not found in the specified system."


def test_get_unknown_code_is_a_not_found_error(client):
    _assert_not_found(client.get("/fhir/CodeSystem/$lookup", params={"system": SNOMED, "code": UNKNOWN}))


def test_post_unknown_code_is_a_not_found_error(client):
    body = {"resourceType": "Parameters", "parameter": [
        {"name": "system", "valueUri": SNOMED}, {"name": "code", "valueCode": UNKNOWN}]}
    _assert_not_found(client.post("/fhir/CodeSystem/$lookup", json=body))


def test_unknown_code_in_xml_is_a_not_found_error(client):
    r = client.get("/fhir/CodeSystem/$lookup", params={
        "system": SNOMED, "code": UNKNOWN, "_format": "xml"})
    assert r.status_code == 400
    assert r.headers["content-type"].startswith("application/fhir+xml")
    assert "<OperationOutcome" in r.text and 'code value="not-found"' in r.text


def test_unknown_system_stays_a_400(client):
    r = client.get("/fhir/CodeSystem/$lookup", params={"system": "http://example.org/nope", "code": KNOWN})
    assert r.status_code == 400 and r.json()["resourceType"] == "OperationOutcome"
    # told from an unknown code by the issue code
    assert r.json()["issue"][0]["code"] == "processing"


def test_known_code_is_unchanged(client):
    r = client.get("/fhir/CodeSystem/$lookup", params={"system": SNOMED, "code": KNOWN})
    assert r.status_code == 200
    assert r.json()["resourceType"] == "Parameters"


def test_validate_code_keeps_its_result_false_answer(client):
    # $validate-code is an outcome operation: an unknown code is a successful
    # answer of result=false, not an error.
    r = client.get("/fhir/CodeSystem/$validate-code", params={"system": SNOMED, "code": UNKNOWN})
    assert r.status_code == 200
    assert r.json()["resourceType"] == "Parameters"


def test_batch_entry_carries_the_400_and_its_outcome(client):
    lookup = "/fhir/CodeSystem/$lookup?system={}&code={}"
    bundle = {"resourceType": "Bundle", "type": "batch", "entry": [
        {"request": {"method": "GET", "url": lookup.format(SNOMED, KNOWN)}},
        {"request": {"method": "GET", "url": lookup.format(SNOMED, UNKNOWN)}},
    ]}
    r = client.post("/fhir", json=bundle)
    assert r.status_code == 200
    entries = r.json()["entry"]
    assert [e["response"]["status"] for e in entries] == ["200", "400"]
    assert entries[0]["resource"]["resourceType"] == "Parameters"
    assert entries[1]["resource"]["resourceType"] == "OperationOutcome"
    assert entries[1]["resource"]["issue"][0]["code"] == "not-found"
