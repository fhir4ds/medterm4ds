"""EV1526 HISTORIAN: the athena bridge answers with its own target system.

The athena ConceptMap translates a code to ``urn:athena:concept-id`` (the
OMOP join key). Its ``$translate`` answer carried ``"system": "ATHENA"`` in
``match.concept`` — the internal label, not a system URI — because the
response builder maps a target through the code-system registry, where
ATHENA is not a code system.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

ATHENA_MAP = "urn:medterm4ds:athena-conceptmap"
CONCEPT_ID_URN = "urn:athena:concept-id"
SNOMED_URI = "http://snomed.info/sct"


@pytest.fixture(scope="module")
def bridge_client(athena_mini_dir, tmp_path_factory):
    import duckdb
    from starlette.testclient import TestClient

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app
    from medterm4ds.services.athena import ingest_athena

    from .conftest import _make_conformance_db

    scratch = tmp_path_factory.mktemp("ev1526-athena")
    db_path = scratch / "umls.duckdb"
    _make_conformance_db(db_path)
    con = duckdb.connect(str(db_path))
    ingest_athena(
        con,
        athena_mini_dir,
        vocabularies=("SNOMED", "RxNorm"),
        accept_licenses=True,
        licenses_accepted_at="ev1526",
    )
    con.close()
    settings = FhirApiSettings(
        db_path=db_path,
        memory_profile="low",
        search_index_dir=str(scratch / "no_index"),
        prepare_cache=False,
    )
    with TestClient(create_fhir_app(settings)) as client:
        yield client


def _match_codings(payload: dict) -> list[tuple[dict, dict]]:
    out = []
    for p in payload.get("parameter", []):
        if p.get("name") == "match":
            parts = {part["name"]: part["valueCoding"] for part in p["part"] if "valueCoding" in part}
            out.append((parts["concept"], parts["source"]))
    return out


def test_match_concept_system_is_the_concept_id_urn(bridge_client):
    r = bridge_client.get(
        "/fhir/ConceptMap/$translate",
        params={"url": ATHENA_MAP, "system": SNOMED_URI, "code": "44054006", "targetsystem": CONCEPT_ID_URN},
    )
    assert r.status_code == 200
    (concept, source), = _match_codings(r.json())
    assert concept["system"] == CONCEPT_ID_URN
    assert concept["code"] == "21602787"
    # The source part is the declared code, unchanged.
    assert source == {"system": SNOMED_URI, "code": "44054006"}


def test_builder_keeps_the_registry_system_without_an_override():
    from medterm4ds.core.models import CodeMapping, CodeRef
    from medterm4ds.engines.fhir.responses import build_parameters_translate

    mapping = CodeMapping(
        source=CodeRef("SNOMEDCT_US", "44054006"),
        target=CodeRef("ICD10CM", "E11"),
        target_display="Type 2 diabetes mellitus",
        relationship="equivalent",
        match_type="crosswalk",
    )
    plain = build_parameters_translate([mapping], source_system_uri=SNOMED_URI, source_code="44054006")
    (concept, _), = _match_codings(plain)
    assert concept["system"] == "http://hl7.org/fhir/sid/icd-10-cm"
    assert concept["display"] == "Type 2 diabetes mellitus"

    overridden = build_parameters_translate(
        [mapping],
        source_system_uri=SNOMED_URI,
        source_code="44054006",
        target_system_uri=CONCEPT_ID_URN,
    )
    (concept, source), = _match_codings(overridden)
    assert concept["system"] == CONCEPT_ID_URN
    assert concept["code"] == "E11"
    assert source["system"] == SNOMED_URI
