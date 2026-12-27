"""QC-10 fhir-surface (v0.0.18 loop): EV5693 (SKEPTIC).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_fhir_api import _make_fhir_db  # noqa: E402

pytest.importorskip("fastapi")

SNOMED = "http://snomed.info/sct"
LOOKUP = f"CodeSystem/$lookup?system={SNOMED}&code=73211009"
CONCEPT = {"resourceType": "Parameters", "parameter": [
    {"name": "concept", "valueCoding": {"system": SNOMED, "code": "73211009"}}]}


def fhir_client(tmp_path):
    """A TestClient over the minimal FHIR fixture database (QC-10 loop files)."""
    from starlette.testclient import TestClient

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    db_path = tmp_path / "umls.duckdb"
    _make_fhir_db(db_path)
    app = create_fhir_app(FhirApiSettings(
        db_path=db_path, memory_profile="low",
        search_index_dir=str(tmp_path / "nonexistent"), prepare_cache=False,
    ))
    return TestClient(app)


@pytest.fixture
def client(tmp_path):
    with fhir_client(tmp_path) as c:
        yield c


def _entry(method, url, resource=None):
    entry = {"request": {"method": method, "url": url}}
    if resource is not None:
        entry["resource"] = resource
    return entry


def _post_batch(client, entries):
    return client.post("/fhir", content=json.dumps(
        {"resourceType": "Bundle", "type": "batch", "entry": entries}).encode(),
        headers={"Content-Type": "application/fhir+json"})


# ---------------------------------------------------------------------------
# EV5693-1 (MEDIUM) — a batch entry url urllib cannot parse 500s the whole batch
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_url", ["http://[", "http://[::1", "http://]"])
def test_batch_entry_url_urlparse_rejects_is_one_400_entry_ev5693_1(client, bad_url):
    r = _post_batch(client, [_entry("GET", bad_url), _entry("GET", LOOKUP)])
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/fhir+json")
    entries = r.json()["entry"]
    assert [e["response"]["status"] for e in entries] == ["400", "200"]
    outcome = entries[0]["response"]["outcome"]
    assert outcome["resourceType"] == "OperationOutcome"
    assert f"Unparseable entry.request.url: {bad_url!r}" in outcome["issue"][0]["diagnostics"]


# ---------------------------------------------------------------------------
# EV5693-2 (LOW) — an empty batch response carries "entry": []
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bundle", [
    {"resourceType": "Bundle", "type": "batch"},
    {"resourceType": "Bundle", "type": "batch", "entry": []},
    {"resourceType": "Bundle", "type": "transaction"},
])
def test_empty_batch_response_omits_entry_ev5693_2(client, bundle):
    r = client.post("/fhir", content=json.dumps(bundle).encode(),
                    headers={"Content-Type": "application/fhir+json"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["resourceType"] == "Bundle"
    # R4 json.html: "JSON objects and arrays are never empty ... Omit a
    # property if it is empty" (QC-330's rule for every Bundle builder).
    assert "entry" not in body


def test_empty_batch_response_omits_entry_in_xml_ev5693_2(client):
    r = client.post("/fhir", content=b'{"resourceType":"Bundle","type":"batch"}',
                    headers={"Content-Type": "application/fhir+json",
                             "Accept": "application/fhir+xml"})
    assert r.status_code == 200, r.text
    assert "<entry" not in r.text


# ---------------------------------------------------------------------------
# EV5693-3 (LOW) — a whitespace-only $closure name is a name
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["", " ", "%20%20", "%09"])
def test_closure_refuses_a_blank_name_on_the_direct_route_ev5693_3(client, name):
    r = client.post(f"/fhir/CodeSystem/$closure?name={name}",
                    content=json.dumps(CONCEPT).encode(),
                    headers={"Content-Type": "application/fhir+json"})
    assert r.status_code == 400, r.text
    assert r.json()["issue"][0]["diagnostics"] == "name parameter is required for $closure."


def test_closure_refuses_a_blank_name_in_a_batch_entry_ev5693_3(client):
    r = _post_batch(client, [_entry("POST", "CodeSystem/$closure?name=%20%20", CONCEPT)])
    assert r.status_code == 200, r.text
    entry = r.json()["entry"][0]
    assert entry["response"]["status"] == "400"
    assert entry["response"]["outcome"]["issue"][0]["diagnostics"] == \
        "name parameter is required for $closure."


def test_closure_keeps_a_name_with_inner_spaces_ev5693_3(client):
    r = client.post("/fhir/CodeSystem/$closure?name=my%20closure",
                    content=json.dumps(CONCEPT).encode(),
                    headers={"Content-Type": "application/fhir+json"})
    assert r.status_code == 200, r.text
