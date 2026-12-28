"""QC-01 lookup (v0.0.18 loop): EV5667 (HISTORIAN).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from starlette.testclient import TestClient  # noqa: E402

from medterm4ds.core.models import CodeRef  # noqa: E402
from medterm4ds.engines.duckdb._mixins._OptimizeOps import _OptimizeOps  # noqa: E402
from medterm4ds.engines.fhir import (  # noqa: E402
    PSEUDO_SYSTEM_SOURCES,
    SYSTEM_TO_FHIR_URI,
    canonical_system_uri,
    fhir_uri_to_system,
)
from medterm4ds.services.optimize import optimize_codes  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent))
from slim_lookup_fixture import build_lookup_db  # noqa: E402

S, DM = "SNOMEDCT_US", "44054006"

# ---------------------------------------------------------------------------
# EV5667-1 (MEDIUM) — optimize_codes and the canonical code check
# ---------------------------------------------------------------------------

class _EngineBeforeAnyQuery:
    """The check must fire before the engine is asked for anything."""

    optimize_codes = _OptimizeOps.optimize_codes


def test_engine_optimize_names_a_lone_surrogate_code_ev5667_1():
    with pytest.raises(ValueError, match="code contains a lone UTF-16 surrogate"):
        _EngineBeforeAnyQuery().optimize_codes([CodeRef("ICD10CM", "a\ud800b")])


def test_facade_optimize_names_a_lone_surrogate_code_ev5667_1():
    with pytest.raises(ValueError, match="code contains a lone UTF-16 surrogate"):
        optimize_codes([("ICD10CM", "E11"), ("ICD10CM", "a\udcffb")], engine=_EngineBeforeAnyQuery())


def test_code_ttys_names_a_lone_surrogate_code_ev5667_1():
    from medterm4ds.services.discovery import get_code_ttys

    class EngineNeverReached:
        def get_code_ttys(self, codes):  # pragma: no cover - must not run
            raise AssertionError("the engine was reached")

    with pytest.raises(ValueError, match="code contains a lone UTF-16 surrogate"):
        get_code_ttys([("SNOMEDCT_US", "a\ud800b")], engine=EngineNeverReached())


def test_optimize_keeps_its_recorded_empty_code_diagnostic_ev5667_1():
    # QC-196: the wording is pinned; the canonical validator carries it.
    with pytest.raises(ValueError, match="code must be a non-empty string, got ''"):
        _EngineBeforeAnyQuery().optimize_codes([CodeRef("ICD10CM", "")])


# ---------------------------------------------------------------------------
# EV5667-2 (LOW) — every advertised system answers for its OID
# ---------------------------------------------------------------------------

# The OIDs HL7 Terminology lists for each code system (terminology-systems.html
# and the CodeSystem pages). Registry-as-contract: a system added to
# SYSTEM_TO_FHIR_URI is added here with its OID in the same change.
ADVERTISED_OIDS = {
    "http://loinc.org": "2.16.840.1.113883.6.1",
    "http://snomed.info/sct": "2.16.840.1.113883.6.96",
    "http://www.nlm.nih.gov/research/umls/rxnorm": "2.16.840.1.113883.6.88",
    "http://hl7.org/fhir/sid/icd-10-cm": "2.16.840.1.113883.6.90",
    "http://hl7.org/fhir/sid/icd-10-pcs": "2.16.840.1.113883.6.4",
    "http://hl7.org/fhir/sid/cvx": "2.16.840.1.113883.6.59",
    "http://www.ama-assn.org/go/cpt": "2.16.840.1.113883.6.12",
    "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets": "2.16.840.1.113883.6.14",
    "http://hl7.org/fhir/sid/icd-9-cm": "2.16.840.1.113883.6.103",
    "http://hl7.org/fhir/sid/icd-10": "2.16.840.1.113883.6.3",
    "http://hl7.org/fhir/sid/ndc": "2.16.840.1.113883.6.69",
    "http://www.whocc.no/atc": "2.16.840.1.113883.6.77",
}


def test_every_advertised_system_is_listed_with_its_oid_ev5667_2():
    advertised = {
        uri for source, uri in SYSTEM_TO_FHIR_URI.items() if source not in PSEUDO_SYSTEM_SOURCES
    }
    assert advertised == set(ADVERTISED_OIDS)


@pytest.mark.parametrize("uri", sorted(ADVERTISED_OIDS))
def test_the_oid_of_every_advertised_system_resolves_ev5667_2(uri):
    oid = f"urn:oid:{ADVERTISED_OIDS[uri]}"
    assert fhir_uri_to_system(oid) == fhir_uri_to_system(uri)
    assert canonical_system_uri(oid) == uri


def test_lookup_by_the_atc_oid_is_not_unrecognized_ev5667_2(tmp_path):
    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    db_path = tmp_path / "lookup.duckdb"
    build_lookup_db(db_path)
    settings = FhirApiSettings(
        db_path=db_path, search_index_dir=str(tmp_path / "no_index"), prepare_cache=False,
    )
    with TestClient(create_fhir_app(settings)) as client:
        response = client.get(
            "/fhir/CodeSystem/$lookup",
            params={"system": "urn:oid:2.16.840.1.113883.6.77", "code": "A10BA02"},
        )
    # The slim fixture carries no ATC rows: an honest not-found, not a refusal.
    assert response.status_code == 400, response.text
    assert "Unrecognized system URI" not in response.text
    assert "not-found" in response.text


# ---------------------------------------------------------------------------
# EV5698-A1 (LOW) — the THO 5 RxNorm URI is an alias
# ---------------------------------------------------------------------------

def test_the_tho_rxnorm_uri_resolves_and_the_advertised_uri_is_unchanged_ev5698_a1():
    from medterm4ds.engines.fhir import SYSTEM_TO_FHIR_URI, canonical_system_uri, fhir_uri_to_system

    tho = "http://www.nlm.nih.gov/research/rxnorm"
    advertised = "http://www.nlm.nih.gov/research/umls/rxnorm"
    assert fhir_uri_to_system(tho) == "RXNORM"
    assert canonical_system_uri(tho) == advertised
    assert SYSTEM_TO_FHIR_URI["RXNORM"] == advertised
