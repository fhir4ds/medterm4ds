"""QC-04 EV1510-1 (SKEPTIC, MEDIUM).

EV1510-1: a type-invalid patient-friendly baseline artifact must degrade to
"no enrichment + WARNING", never to an HTTP 500. The loader validated JSON
syntax only, so a well-formed file whose top level is not an object (``[]``,
``null``) was reported as loaded at startup and ``_PatientFriendlyCache.get``
then raised ``AttributeError`` on every ``$lookup`` for that code system. A
non-string ``canonical_system`` raised inside ``sab_label_to_fhir_uri``. Both
surfaced as a ``text/plain`` 500 instead of a FHIR Parameters resource.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ICD_URI = "http://hl7.org/fhir/sid/icd-10-cm"
ICD_E11_9 = "E11.9"
ICD_DISPLAY = "Type 2 diabetes mellitus without complications"
# The seed row carries a TTY that no artifact uses, so the engine's own
# ``tty`` property and the artifact's ``tty`` enrichment are tellable apart.
ICD_TTY = "HT"
ARTIFACT = "patient_friendly_icd10cm.json"


def _write_artifact(baseline: Path, payload: object) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    (baseline / ARTIFACT).write_text(text)


def _make_client(tmp_path: Path, payload: object) -> TestClient:
    """FHIR app on a one-row ICD-10-CM database with a controlled baseline."""
    import duckdb

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    tmp_path.mkdir(parents=True, exist_ok=True)
    baseline = tmp_path / "pf_baseline"
    baseline.mkdir()
    _write_artifact(baseline, payload)
    db_path = tmp_path / "umls.duckdb"
    con = duckdb.connect(str(db_path))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, "
        "AUI VARCHAR, SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.execute(
        f"INSERT INTO mrconso VALUES ('{ICD_E11_9}','{ICD_TTY}','{ICD_DISPLAY}',"
        "'A1','N','ICD10CM','C0494290')"
    )
    con.close()
    settings = FhirApiSettings(
        db_path=db_path,
        memory_profile="low",
        search_index_dir=str(tmp_path / "no_index"),
        prepare_cache=False,
    )
    return TestClient(create_fhir_app(settings), raise_server_exceptions=False)


@pytest.fixture
def client_for(tmp_path):
    """Yield a factory; every client's env override is restored on teardown."""
    opened: list[tuple[TestClient, str | None]] = []

    def _make(payload: object, case: str) -> TestClient:
        client = _make_client(tmp_path / case, payload)
        old = os.environ.get("MEDTERM4DS_FHIR4PX_BASELINE")
        os.environ["MEDTERM4DS_FHIR4PX_BASELINE"] = str(tmp_path / case / "pf_baseline")
        client.__enter__()
        opened.append((client, old))
        return client

    yield _make
    for client, old in reversed(opened):
        client.__exit__(None, None, None)
        if old is None:
            os.environ.pop("MEDTERM4DS_FHIR4PX_BASELINE", None)
        else:
            os.environ["MEDTERM4DS_FHIR4PX_BASELINE"] = old


def _lookup(client: TestClient):
    return client.get(
        "/fhir/CodeSystem/$lookup", params={"system": ICD_URI, "code": ICD_E11_9}
    )


PF_FIELDS = ("patient-friendly", "match-type", "canonical-code", "canonical-system", "tty")


def _properties(body: dict) -> dict[str, object]:
    """Patient-friendly custom properties. ``tty`` is the engine's own value:
    since EV5642-1 an artifact's ``tty`` no longer adds a second part
    (aui/cui/designation are never enriched)."""
    props: dict[str, object] = {}
    for param in body["parameter"]:
        if param["name"] == "property":
            parts = {part["name"]: part for part in param["part"]}
            code = parts["code"]["valueCode"]
            if code in PF_FIELDS:
                props[code] = parts["value"].get("valueString")
    return props


def _display(body: dict) -> str:
    return next(
        param["valueString"]
        for param in body["parameter"]
        if param["name"] == "display"
    )


@pytest.mark.parametrize("payload", [[], None, [{"code": "E11.9"}]], ids=["list", "null", "list-of-objects"])
def test_top_level_non_object_degrades_to_no_enrichment(client_for, payload):
    """Pre-fix: AttributeError in ``_PatientFriendlyCache.get`` -> text/plain 500."""
    client = client_for(payload, f"top_{type(payload).__name__}")
    resp = _lookup(client)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/fhir+json")
    body = resp.json()
    assert body["resourceType"] == "Parameters"
    assert _display(body) == ICD_DISPLAY
    assert "patient-friendly" not in _properties(body)


def test_top_level_non_object_is_not_reported_as_loaded(tmp_path, caplog, monkeypatch):
    """The startup summary must list the source as missing, with a WARNING."""
    from medterm4ds.apps.fhir_api import _PatientFriendlyCache

    tmp_path.mkdir(parents=True, exist_ok=True)
    baseline = tmp_path / "pf_baseline"
    baseline.mkdir()
    _write_artifact(baseline, [])
    monkeypatch.setenv("MEDTERM4DS_FHIR4PX_BASELINE", str(baseline))
    cache = _PatientFriendlyCache()
    with caplog.at_level(logging.WARNING, logger="medterm4ds.apps.fhir_api"):
        summary = cache.load(tmp_path / "unused.duckdb")
    assert "icd10cm" not in summary["loaded"]
    assert "icd10cm" in summary["missing"]
    assert cache.get("ICD10CM", ICD_E11_9) is None
    assert any(ARTIFACT in record.getMessage() for record in caplog.records)


def test_artifact_cut_inside_a_character_is_not_reported_as_loaded(tmp_path, caplog, monkeypatch):
    """A write killed inside a multi-byte character leaves a file that is not
    UTF-8. That is as corrupt as one cut between bytes; it raised
    UnicodeDecodeError out of startup instead of degrading with a WARNING."""
    from medterm4ds.apps.fhir_api import _PatientFriendlyCache

    tmp_path.mkdir(parents=True, exist_ok=True)
    baseline = tmp_path / "pf_baseline"
    baseline.mkdir()
    (baseline / ARTIFACT).write_bytes(b'{"E11.9": {"name": "Diabetes \xc3')
    monkeypatch.setenv("MEDTERM4DS_FHIR4PX_BASELINE", str(baseline))
    cache = _PatientFriendlyCache()
    with caplog.at_level(logging.WARNING, logger="medterm4ds.apps.fhir_api"):
        summary = cache.load(tmp_path / "unused.duckdb")
    assert "icd10cm" not in summary["loaded"]
    assert "icd10cm" in summary["missing"]
    assert cache.get("ICD10CM", ICD_E11_9) is None
    assert any(ARTIFACT in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    "field",
    ["canonical_system", "canonical_code", "name", "match_type", "tty"],
)
@pytest.mark.parametrize("bad_value", [5, ["x"], {"x": 1}, True], ids=["int", "list", "dict", "bool"])
def test_non_string_field_skips_enrichment_with_warning(client_for, caplog, field, bad_value):
    """Pre-fix: a non-string canonical_system raised in sab_label_to_fhir_uri
    (500); other non-string fields were emitted as valueString content."""
    entry = {"name": "Diabetes Type 2", "match_type": "broader", "canonical_code": "E08-E13", "canonical_system": "icd10", "tty": "PT"}
    entry[field] = bad_value
    client = client_for({ICD_E11_9: entry}, f"field_{field}_{type(bad_value).__name__}")
    with caplog.at_level(logging.WARNING, logger="medterm4ds.apps.fhir_api"):
        resp = _lookup(client)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/fhir+json")
    body = resp.json()
    assert _display(body) == ICD_DISPLAY
    assert _properties(body) == {"tty": ICD_TTY}, _properties(body)
    assert any(
        "Malformed patient-friendly cache entry" in record.getMessage() and field in record.getMessage()
        for record in caplog.records
    )


def test_null_fields_are_absent_not_malformed(client_for, caplog):
    """A null optional field means "not present"; the remaining fields load."""
    client = client_for(
        {ICD_E11_9: {"name": None, "match_type": "exact", "canonical_code": None, "canonical_system": None, "tty": None}},
        "null_fields",
    )
    with caplog.at_level(logging.WARNING, logger="medterm4ds.apps.fhir_api"):
        resp = _lookup(client)
    assert resp.status_code == 200, resp.text
    assert _properties(resp.json()) == {"match-type": "exact", "tty": ICD_TTY}
    assert not [r for r in caplog.records if "Malformed patient-friendly" in r.getMessage()]


def test_valid_artifact_still_enriches(client_for):
    client = client_for(
        {ICD_E11_9: {"name": "Diabetes Type 2", "match_type": "broader", "canonical_code": "E08-E13", "canonical_system": "icd10", "tty": "PT"}},
        "valid",
    )
    resp = _lookup(client)
    assert resp.status_code == 200, resp.text
    assert _properties(resp.json()) == {
        "patient-friendly": "Diabetes Type 2",
        "match-type": "broader",
        "canonical-code": "E08-E13",
        "canonical-system": ICD_URI,
        # EV5642-1: one ``tty`` part, the engine's; the artifact's "PT" is
        # dropped (the term type of the crosswalked name, not of ``display``).
        "tty": ICD_TTY,
    }
