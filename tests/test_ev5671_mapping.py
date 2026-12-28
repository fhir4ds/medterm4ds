"""QC-02 mapping (v0.0.18 loop): EV5671 (EXPLORER).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

import medterm4ds as mt
from medterm4ds import CodeRef

pytest.importorskip("fastapi")
from starlette.testclient import TestClient  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent))
from slim_lookup_fixture import build_lookup_db  # noqa: E402

# The CDC crosswalk row: CPT 90656 -> CVX 140, whose CDC "short name" is
# "Influenza, split virus, trivalent, PF".
CPT, CVX = "90656", "140"
CVX_PREFERRED = "Influenza, split virus, trivalent, injectable, preservative free"
CPT_PREFERRED = ("Influenza virus vaccine, trivalent (IIV3), split virus, preservative free, "
                 "0.5 mL dosage, for intramuscular use")
CVX_URI = "http://hl7.org/fhir/sid/cvx"
CPT_URI = "http://www.ama-assn.org/go/cpt"


def _db(tmp_path: Path) -> Path:
    """The slim lookup database plus the CPT atom of the CDC row (the
    fixture carries CVX 140 but no CPT; the engine refuses a target source
    the database does not hold at all)."""
    import duckdb

    path = tmp_path / "umls.duckdb"
    build_lookup_db(path)
    con = duckdb.connect(str(path))
    con.execute("INSERT INTO mrconso VALUES (?, 'PT', ?, 'A90656', 'N', 'CPT', 'C0096565')", [CPT, CPT_PREFERRED])
    con.close()
    return path


@pytest.fixture(scope="module")
def terms(tmp_path_factory):
    terms = mt.connect(_db(tmp_path_factory.mktemp("ev5671")))
    yield terms
    terms.close()


@pytest.fixture(scope="module")
def fhir(tmp_path_factory):
    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    settings = FhirApiSettings(db_path=_db(tmp_path_factory.mktemp("ev5671f")), prepare_cache=False)
    with TestClient(create_fhir_app(settings)) as client:
        yield client


# ---------------------------------------------------------------------------
# EV5671-1 (MEDIUM) — the CDC rows carry the CVX abbreviation as display
# ---------------------------------------------------------------------------

def test_cdc_target_display_is_the_preferred_term_ev5671_1(terms):
    (mapping,) = terms.map([( "CPT", CPT)], target_sources=["CVX"])
    assert mapping.match_type == "cdc_cpt_cvx"
    assert mapping.target.code == CVX
    assert mapping.target_display == CVX_PREFERRED


def test_cdc_source_display_is_the_preferred_term_ev5671_1(terms):
    # Reverse direction: the CVX code is the source; its display was the
    # abbreviation too (REST /map and the CLI print source_display).
    rows = terms.map([("CVX", CVX)], target_sources=["CPT"])
    assert [m.target.code for m in rows] == [CPT]
    assert rows[0].source_display == CVX_PREFERRED
    assert rows[0].target_display == CPT_PREFERRED


def test_translate_then_validate_agrees_ev5671_1(fhir):
    body = fhir.get("/fhir/ConceptMap/$translate", params={
        "system": CPT_URI, "code": CPT, "targetSystem": CVX_URI,
    }).json()
    match = [p["part"] for p in body["parameter"] if p.get("name") == "match"][0]
    concept = match[1]["valueCoding"]
    lookup = fhir.get("/fhir/CodeSystem/$lookup", params={"system": CVX_URI, "code": CVX}).json()
    lookup_display = [p for p in lookup["parameter"] if p.get("name") == "display"][0]["valueString"]
    assert concept["display"] == lookup_display
    validated = fhir.get("/fhir/CodeSystem/$validate-code", params={
        "system": concept["system"], "code": concept["code"], "display": concept["display"],
    }).json()
    assert validated["parameter"][0]["valueBoolean"] is True


def test_engine_without_lookup_keeps_the_cdc_text_ev5671_1():
    """A mapping engine that cannot look codes up still answers with the
    CDC descriptions (the crosswalk needs no database)."""
    from medterm4ds.core.models import CodeMapping
    from medterm4ds.services.mapping import get_code_mappings

    class EngineWithoutLookup:
        def get_code_mappings(self, codes, *, target_sources, **kwargs):
            return [CodeMapping(source=CodeRef("CPT", CPT), target=CodeRef("CVX", CVX),
                                relationship="equivalent", match_type="same_cui")]

    (mapping,) = get_code_mappings([CodeRef("CPT", CPT)], EngineWithoutLookup(), target_sources=["CVX"])
    assert mapping.match_type == "cdc_cpt_cvx"
    assert mapping.target_display == "Influenza, split virus, trivalent, PF"


def test_cdc_text_stays_for_a_code_the_database_lacks(terms):
    # CVX 86 is not in the fixture: no atom, so the CDC description remains.
    (mapping,) = terms.map([("CVX", "86")], target_sources=["CPT"])
    assert mapping.source_display == "IG"
