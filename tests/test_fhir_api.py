"""Tests for the FHIR R4 terminology facade."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from medterm4ds.engines.duckdb import LocalDuckDBEngine
from medterm4ds.engines.fhir import (
    FHIR_URI_TO_SYSTEM,
    SYSTEM_TO_FHIR_URI,
    fhir_uri_to_system,
    system_to_fhir_uri,
)
from medterm4ds.engines.fhir.responses import (
    build_bundle_search,
    build_capability_statement,
    build_operation_outcome,
    build_parameters_translate,
    build_parameters_validate,
)

# ---------------------------------------------------------------------------
# URI mapping tests
# ---------------------------------------------------------------------------


class TestUriMapping:
    def test_canonical_uris_resolve(self):
        assert fhir_uri_to_system("http://snomed.info/sct") == "SNOMEDCT_US"
        assert fhir_uri_to_system("http://www.nlm.nih.gov/research/umls/rxnorm") == "RXNORM"
        assert fhir_uri_to_system("http://hl7.org/fhir/sid/icd-10-cm") == "ICD10CM"
        assert fhir_uri_to_system("http://loinc.org") == "LNC"

    def test_oid_aliases_resolve(self):
        assert fhir_uri_to_system("urn:oid:2.16.840.1.113883.6.96") == "SNOMEDCT_US"
        assert fhir_uri_to_system("urn:oid:2.16.840.1.113883.6.1") == "LNC"

    def test_trailing_slash_handled(self):
        assert fhir_uri_to_system("http://snomed.info/sct/") == "SNOMEDCT_US"
        assert fhir_uri_to_system("http://loinc.org/") == "LNC"

    def test_unknown_uri_returns_none(self):
        assert fhir_uri_to_system("http://example.com/fake") is None

    def test_reverse_mapping(self):
        assert system_to_fhir_uri("SNOMEDCT_US") == "http://snomed.info/sct"
        assert system_to_fhir_uri("RXNORM") == "http://www.nlm.nih.gov/research/umls/rxnorm"
        assert system_to_fhir_uri("UNKNOWN") is None

    def test_all_mapped_sources_have_uris(self):
        # QC-367: PATIENT_FRIENDLY is an internal pseudo-source (output
        # namespace) that now lives in the canonical registry so every
        # surface resolves it identically; it is excluded from the
        # CapabilityStatement advertisement via PSEUDO_SYSTEM_SOURCES.
        expected = {
            "SNOMEDCT_US", "RXNORM", "ICD10CM", "ICD10PCS", "LNC", "CPT",
            "HCPCS", "CVX", "ATC", "PATIENT_FRIENDLY",
            # EV5633-1: served by the athena map, now registered
            "ICD9CM", "ICD10", "NDC",
        }
        assert expected == set(SYSTEM_TO_FHIR_URI.keys())
        assert len(FHIR_URI_TO_SYSTEM) == len(SYSTEM_TO_FHIR_URI)
        assert system_to_fhir_uri("PATIENT_FRIENDLY") == (
            "urn:medterm4ds:CodeSystem:patient-friendly"
        )

    def test_atc_and_hcpcs_aliases_resolve(self):
        """Regression for QC-006 (CROSS_SURFACE HIGH): ATC missing, HCPCS URI drift.

        Pre-fix, ATC was absent from SYSTEM_TO_FHIR_URI (engine supports it
        via sources/__init__.py + _RELA_ISA_HIERARCHY_SOURCES but the FHIR
        surface rejected with 400). HCPCS was registered under the CMS
        canonical URI but the THO-deprecated ``http://hl7.org/fhir/sid/hcpcs``
        used by older clients was not aliased.
        """
        assert fhir_uri_to_system("http://www.whocc.no/atc") == "ATC"
        assert fhir_uri_to_system("http://hl7.org/fhir/sid/hcpcs") == "HCPCS"
        # Canonical HCPCS URI still resolves
        assert fhir_uri_to_system(
            "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets"
        ) == "HCPCS"

    def test_uppercase_scheme_and_host_normalize(self):
        """Regression for QC-010 (CROSS_SURFACE MEDIUM): scheme+host case-folding.

        Per RFC 3986 §3.1 (scheme) and §3.2.2 (host) both are case-insensitive.
        Pre-fix, only scheme was normalized; ``HTTP://SNOMED.INFO/sct`` was
        rejected with 400 because the uppercase host failed the exact-string
        lookup. Path remains case-sensitive per §3.2.1 (not normalized).
        """
        assert fhir_uri_to_system("HTTP://SNOMED.INFO/sct") == "SNOMEDCT_US"
        assert fhir_uri_to_system("HTTP://snomed.info/sct") == "SNOMEDCT_US"


# ---------------------------------------------------------------------------
# Response builder tests
# ---------------------------------------------------------------------------


class TestResponseBuilders:
    def test_operation_outcome(self):
        oo = build_operation_outcome("error", "not-found", "Code missing")
        assert oo["resourceType"] == "OperationOutcome"
        assert oo["issue"][0]["severity"] == "error"
        assert oo["issue"][0]["code"] == "not-found"

    def test_bundle_search_format(self):
        results = [
            {"code": "44054006", "system": "http://snomed.info/sct", "display": "T2DM", "score": 0.92, "match_grade": "certain"},
            {"code": "73211009", "system": "http://snomed.info/sct", "display": "Diabetes", "score": 0.71, "match_grade": "probable"},
        ]
        bundle = build_bundle_search(results, query="diabetes", search_mode="lexical")
        assert bundle["resourceType"] == "Bundle"
        assert bundle["type"] == "searchset"
        assert bundle["total"] == 2
        assert bundle["entry"][0]["search"]["mode"] == "match"
        assert bundle["entry"][0]["search"]["score"] == 0.92
        ext = bundle["entry"][0]["search"]["extension"][0]
        assert ext["valueCode"] == "certain"

    def test_capability_statement(self):
        cs = build_capability_statement()
        assert cs["resourceType"] == "CapabilityStatement"
        assert cs["fhirVersion"] == "4.0.1"
        operations = [
            op["name"]
            for r in cs["rest"]
            for res in r["resource"]
            for op in res.get("operation", [])
        ]
        assert "lookup" in operations
        assert "validate-code" in operations
        assert "translate" in operations
        assert "search" in operations

    def test_parameters_validate_true(self):
        params = build_parameters_validate(
            True, system_uri="http://snomed.info/sct", code="44054006"
        )
        assert params["resourceType"] == "Parameters"
        result_entry = [p for p in params["parameter"] if p["name"] == "result"][0]
        assert result_entry["valueBoolean"] is True

    def test_parameters_validate_false(self):
        params = build_parameters_validate(
            False, system_uri="http://snomed.info/sct", code="INVALID"
        )
        result_entry = [p for p in params["parameter"] if p["name"] == "result"][0]
        assert result_entry["valueBoolean"] is False

    def test_parameters_translate(self):
        from medterm4ds.core.models import CodeMapping, CodeRef
        mappings = [
            CodeMapping(
                source=CodeRef("SNOMEDCT_US", "44054006"),
                target=CodeRef("ICD10CM", "E11"),
                relationship="equivalent",
                match_type="same_cui",
                source_display="Type 2 diabetes",
                target_display="Type 2 diabetes mellitus",
            )
        ]
        params = build_parameters_translate(
            mappings, source_system_uri="http://snomed.info/sct", source_code="44054006"
        )
        result = [p for p in params["parameter"] if p["name"] == "result"][0]
        assert result["valueBoolean"] is True
        match = [p for p in params["parameter"] if p["name"] == "match"][0]
        concept = [part for part in match["part"] if part["name"] == "concept"][0]
        assert concept["valueCoding"]["code"] == "E11"


# ---------------------------------------------------------------------------
# Endpoint tests (synthetic DB)
# ---------------------------------------------------------------------------


def _make_fhir_db(path: Path) -> None:
    """Create a minimal DuckDB with mrconso + mrrel for FHIR tests."""
    con = duckdb.connect(str(path))
    con.execute(
        """CREATE TABLE mrconso (
            CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,
            SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR
        )"""
    )
    con.executemany(
        "INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("73211009", "PT", "Diabetes mellitus", "A73211009", "N", "SNOMEDCT_US", "C0011849"),
            ("44054006", "PT", "Type 2 diabetes mellitus", "A44054006", "N", "SNOMEDCT_US", "C0011847"),
            # QC-258 fixture: a prefix-matching synonym for 44054006 so
            # search_names('diabetes') ranks the synonym (prefix) above the
            # PT (contains). $expand contains[].display must still be the
            # engine preferred term (PT), matching $lookup on the same code.
            ("44054006", "SY", "diabetes mellitus type 2", "A44054006SY", "N", "SNOMEDCT_US", "C0011847"),
            ("E11", "HT", "Type 2 diabetes mellitus", "AE11", "N", "ICD10CM", "C0011847"),
            # QC-266 fixture: the SAME digit string (44054006) exists in a
            # second system (ICD10CM) so cross-system keying can be tested.
            # STR deliberately avoids 'diabetes' so search/filter tests are
            # unaffected.
            ("44054006", "PT", "Fixture alias concept", "A44054006I10", "N", "ICD10CM", "C0011847"),
            ("860975", "SCD", "24 HR metformin 500 MG Oral Tablet", "A860975", "N", "RXNORM", "C0978484"),
            # activeOnly fixture: a RETIRED (SUPPRESS='Y') child of 73211009.
            # Default (active-only) expansions must never surface 8800001;
            # activeOnly=false must. STR avoids 'diabetes' so filter-mode
            # search tests are unaffected.
            ("8800001", "PT", "Retired glycemic disorder", "A8800001", "Y", "SNOMEDCT_US", "C_RETIRED"),
        ],
    )
    con.execute(
        """CREATE TABLE mrrel (
            AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR
        )"""
    )
    # SNOMED hierarchy: 44054006 (Type 2 diabetes) → parent → 73211009 (Diabetes)
    con.executemany(
        "INSERT INTO mrrel VALUES (?, ?, ?, ?)",
        [
            ("A44054006", "A73211009", "isa", "PAR"),
            ("A8800001", "A73211009", "isa", "PAR"),
        ],
    )
    con.close()


fastapi = pytest.importorskip("fastapi")


class TestFhirEndpoints:
    @pytest.fixture
    def fhir_app(self, tmp_path):
        from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app
        db_path = tmp_path / "umls.duckdb"
        _make_fhir_db(db_path)
        settings = FhirApiSettings(
            db_path=db_path,
            memory_profile="low",
            search_index_dir=str(tmp_path / "nonexistent"),  # no BM25 index
            prepare_cache=False,
        )
        return create_fhir_app(settings)

    def test_metadata(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get("/fhir/metadata")
        assert resp.status_code == 200
        body = resp.json()
        assert body["resourceType"] == "CapabilityStatement"
        assert body["fhirVersion"] == "4.0.1"

    def test_lookup_snomed(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$lookup",
                params={"system": "http://snomed.info/sct", "code": "44054006"},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["resourceType"] == "Parameters"
        display = [p for p in body["parameter"] if p["name"] == "display"]
        assert len(display) == 1
        assert "diabetes" in display[0]["valueString"].lower()

    def test_lookup_unknown_system(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$lookup",
                params={"system": "http://example.com/fake", "code": "123"},
            )
        assert resp.status_code == 400
        assert resp.json()["resourceType"] == "OperationOutcome"

    def test_validate_code_valid(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$validate-code",
                params={"system": "http://snomed.info/sct", "code": "44054006"},
            )
        assert resp.status_code == 200
        result = [p for p in resp.json()["parameter"] if p["name"] == "result"][0]
        assert result["valueBoolean"] is True

    def test_validate_code_invalid(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$validate-code",
                params={"system": "http://snomed.info/sct", "code": "FAKE999"},
            )
        result = [p for p in resp.json()["parameter"] if p["name"] == "result"][0]
        assert result["valueBoolean"] is False

    def test_translate_snomed_to_icd10(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "system": "http://snomed.info/sct",
                    "code": "44054006",
                    "targetsystem": "http://hl7.org/fhir/sid/icd-10-cm",
                },
            )
        assert resp.status_code == 200
        result = [p for p in resp.json()["parameter"] if p["name"] == "result"]
        assert len(result) == 1

    def test_search_without_index_returns_503(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$search",
                params={"query": "diabetes"},
            )
        assert resp.status_code == 503
        assert resp.json()["resourceType"] == "OperationOutcome"

    def test_search_hybrid_requires_indexes(self, fhir_app):
        """Hybrid mode returns 503 when BM25 or embedding index is unavailable."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$search",
                params={"query": "diabetes", "searchMode": "hybrid"},
            )
        assert resp.status_code == 503

    def test_search_semantic_requires_model(self, fhir_app, monkeypatch):
        """Semantic mode returns 503 when embedding model is unavailable."""
        from starlette.testclient import TestClient

        import medterm4ds.services.search as search_module

        # The split-layout loader auto-downloads the SapBERT unit on first
        # use (artifact governance Phase 3), so 'model missing' can no
        # longer be arranged by environment absence — pin the service into
        # the unavailable state instead.
        class _UnavailableService:
            lexical_available = False
            semantic_available = False

            def ensure_lexical(self):
                return False

            def ensure_semantic(self):
                return False

        monkeypatch.setattr(
            search_module, "get_search_service", lambda: _UnavailableService()
        )
        # fhir_api imports get_search_service inside the handler; patch it
        # at its import source too so the handler sees the stub.
        monkeypatch.setattr(
            "medterm4ds.services.search.get_search_service",
            lambda: _UnavailableService(),
        )
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$search",
                params={"query": "diabetes", "searchMode": "semantic"},
            )
        assert resp.status_code == 503

    def test_subsumes_identical_codes(self, fhir_app):
        """Identical codes return 'equivalent'."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$subsumes",
                params={
                    "system": "http://snomed.info/sct",
                    "codeA": "44054006",
                    "codeB": "44054006",
                },
            )
        assert resp.status_code == 200
        outcome = [p for p in resp.json()["parameter"] if p["name"] == "outcome"][0]
        assert outcome["valueCode"] == "equivalent"

    def test_subsumes_different_system(self, fhir_app):
        """Unknown system returns 400."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$subsumes",
                params={
                    "system": "http://example.com/fake",
                    "codeA": "1",
                    "codeB": "2",
                },
            )
        assert resp.status_code == 400

    def test_lookup_post_parameter_null(self, fhir_app):
        """POST $lookup with body parameter:null returns FHIR OperationOutcome, not 500.

        Regression for QC-001 (CRITICAL): ``body.get("parameter", [])`` returns
        None when the client explicitly sends ``parameter: null``; iterating
        None raised TypeError that propagated as 500 + text/plain
        (information-disclosure surface, regression of the 10th PROMOTED
        pattern's intent). Same crash shape fires for parameter:42 / str /
        list-of-non-dict. The 4 POST handlers ($lookup, $validate-code,
        $subsumes, $translate) all share _parse_parameters; this probe
        covers $lookup and $validate-code (the most-exercised pair).
        """
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            for op in ("$lookup", "$validate-code"):
                resp = client.post(
                    f"/fhir/CodeSystem/{op}",
                    json={"resourceType": "Parameters", "parameter": None},
                )
                assert resp.status_code < 500, (
                    f"{op} returned {resp.status_code} for parameter:null — "
                    "must produce FHIR OperationOutcome, not 500 + traceback"
                )
                assert resp.headers["content-type"].startswith("application/fhir+json"), (
                    f"{op} content-type {resp.headers['content-type']!r} — "
                    "must be application/fhir+json for FHIR OperationOutcome"
                )
                body = resp.json()
                assert body["resourceType"] == "OperationOutcome"

    def test_subsumes_post_value_boolean_rejected_for_code_a(self, fhir_app):
        """POST $subsumes with valueBoolean:true for codeA must not be silently coerced.

        Regression for QC-046/QC-056 (HIGH): pre-fix, ``_parse_parameters``
        iterated over ``valueBoolean`` and called ``str(value)`` on it.
        Python's ``str(True) == 'True'`` (capital T) silently coerced a
        wrong-type parameter into the string 'True', which was then
        accepted as codeA — returning 200 + outcome=not-subsumed (silent-
        wrong-answer). The fix drops ``valueBoolean`` from the scalar-
        extraction iteration; without codeA, the handler returns 400
        'system, codeA and codeB are required parameters.'
        """
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$subsumes",
                json={
                    "resourceType": "Parameters",
                    "parameter": [
                        {"name": "system", "valueUri": "http://snomed.info/sct"},
                        {"name": "codeA", "valueBoolean": True},
                        {"name": "codeB", "valueCode": "44054006"},
                    ],
                },
            )
            # Must NOT be 200 + outcome (silent-wrong-answer).
            # Pre-fix it was 200 with outcome=not-subsumed.
            assert resp.status_code == 400, (
                f"expected 400 for valueBoolean on codeA, got "
                f"{resp.status_code}: {resp.text}"
            )

    # -- EV-06 run-2 regression tests --

    def test_validate_code_null_coding_in_codeable_concept_ev06qa01(self, fhir_app):
        """EV06-QA-01 (HIGH): explicit ``"coding": null`` inside a
        valueCodeableConcept must produce a FHIR OperationOutcome, not a
        TypeError → 500 + text/plain.

        ``cc.get("coding", [])`` returns None when the key EXISTS with
        JSON null (the default only fires on absence); iterating None
        raised TypeError. QC-245 idiom ``(cc.get("coding") or [])`` fixes
        both codeableConcept extractors (single-pair and all-pairs).
        Wire-probes all three POST ops + the batch entry variant.
        """
        from starlette.testclient import TestClient
        body = {
            "resourceType": "Parameters",
            "parameter": [{
                "name": "codeableConcept",
                "valueCodeableConcept": {"coding": None},
            }],
        }
        with TestClient(fhir_app) as client:
            for op in (
                "/fhir/CodeSystem/$validate-code",
                "/fhir/ValueSet/$validate-code",
                "/fhir/ConceptMap/$translate",
            ):
                resp = client.post(op, json=body)
                assert resp.status_code < 500, (
                    f"{op} returned {resp.status_code} for coding:null — "
                    "must be a FHIR-level response, not 500 + traceback"
                )
                assert resp.headers["content-type"].startswith(
                    "application/fhir+json"
                ), f"{op} content-type {resp.headers['content-type']!r}"
                assert resp.json()["resourceType"] in (
                    "Parameters", "OperationOutcome",
                )
            # Batch entry variant: per-entry FHIR status, never a raw 500.
            bundle = {
                "resourceType": "Bundle",
                "type": "batch",
                "entry": [{
                    "request": {
                        "method": "POST",
                        "url": "CodeSystem/$validate-code",
                    },
                    "resource": body,
                }],
            }
            resp = client.post("/fhir", json=bundle)
            assert resp.status_code == 200
            entry_status = resp.json()["entry"][0]["response"]["status"]
            assert not entry_status.startswith("5"), entry_status

    def test_expand_null_compose_list_fields_ev06qa02(self, fhir_app):
        """EV06-QA-02 (HIGH): JSON-null list fields inside compose
        (include / concept / filter / exclude / exclude[].filter) must not
        TypeError → 500 on POST ValueSet/$expand with an inline ValueSet.

        Null list field = absent (FHIR JSON null semantics for 0..*
        elements); the expansion proceeds over the remaining fields.
        """
        from starlette.testclient import TestClient
        base_include = {
            "system": "http://snomed.info/sct",
            "filter": [{
                "property": "concept",
                "op": "is-a",
                "value": "73211009",
            }],
        }
        variants = {
            "include-null": {"compose": {"include": None}},
            "concept-null": {
                "compose": {"include": [{**base_include, "concept": None}]},
            },
            "filter-null": {
                "compose": {"include": [
                    {"system": "http://snomed.info/sct", "filter": None},
                ]},
            },
            "exclude-null": {
                "compose": {
                    "include": [base_include],
                    "exclude": None,
                },
            },
            "exclude-filter-null": {
                "compose": {
                    "include": [base_include],
                    "exclude": [{
                        "system": "http://snomed.info/sct",
                        "filter": None,
                    }],
                },
            },
        }
        with TestClient(fhir_app) as client:
            for name, compose in variants.items():
                resp = client.post(
                    "/fhir/ValueSet/$expand",
                    json={"resourceType": "ValueSet", "compose": compose},
                )
                assert resp.status_code < 500, (
                    f"variant {name}: got {resp.status_code} — "
                    f"{resp.text[:200]}"
                )
                assert resp.headers["content-type"].startswith(
                    "application/fhir+json"
                )
                body = resp.json()
                assert body["resourceType"] in ("ValueSet", "OperationOutcome")

    def test_expand_batch_params_echo_parity_ev06qa03(self, fhir_app):
        """EV06-QA-03 (MEDIUM): batch $expand must emit the same
        ``expansion.parameter`` echo as the direct route (single-vs-batch
        parity; R4 §4.9.2 — the response self-describes which params
        took effect). Pre-fix the batch dispatcher called ``_do_expand``
        directly, skipping ``_expand_with_params_echo``."""
        from starlette.testclient import TestClient
        url = "http://snomed.info/sct/73211009?fhir_vs=isa"
        with TestClient(fhir_app) as client:
            direct = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": url, "count": 2},
            )
            assert direct.status_code == 200
            bundle = {
                "resourceType": "Bundle",
                "type": "batch",
                "entry": [{
                    "request": {
                        "method": "GET",
                        "url": f"ValueSet/$expand?url={url}&count=2",
                    },
                }],
            }
            batch = client.post("/fhir", json=bundle)
            assert batch.status_code == 200
            entry = batch.json()["entry"][0]
            assert entry["response"]["status"] == "200", entry
            # EV5695-1: the echo is expansion.parameter (R4), name / value[x]
            direct_params = direct.json()["expansion"]["parameter"]
            batch_params = entry["resource"]["expansion"]["parameter"]
            assert batch_params == direct_params, (
                f"batch params echo {batch_params!r} != direct "
                f"{direct_params!r}"
            )
            assert batch_params and {"name": "url", "valueUri": url} in batch_params

    def test_expand_context_direction_and_kebab_params_ev06qa04(self, fhir_app):
        """EV06-QA-04 (LOW): the R4-declared ``contextDirection`` param
        (and the kebab-case version params) must be classified
        R4-declared-but-unsupported, not unknown; the invented
        ``contextTac`` (no FHIR version declares it) must be unknown."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            base = {"url": "http://snomed.info/sct/73211009?fhir_vs=isa"}
            for param, value in (
                ("contextDirection", "incoming"),
                ("exclude-system", "http://snomed.info/sct"),
                ("system-version", "http://snomed.info/sct|731124"),
                ("check-system-version", "true"),
                ("force-system-version", "http://snomed.info/sct|731124"),
                ("contextTac", "loinc"),
            ):
                resp = client.get(
                    "/fhir/ValueSet/$expand", params={**base, param: value},
                )
                assert resp.status_code == 400, (
                    f"{param}: expected 400, got {resp.status_code}"
                )
                assert resp.headers["content-type"].startswith(
                    "application/fhir+json"
                )
                diagnostics = str(
                    resp.json()["issue"][0]["diagnostics"]
                )
                assert param in diagnostics

    def test_expand_with_filter(self, fhir_app):
        """$expand with filter returns ValueSet containing matching codes."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand",
                params={
                    "filter": "diabetes",
                    "count": 10,
                },
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["resourceType"] == "ValueSet"
        assert "expansion" in body
        assert body["expansion"]["total"] >= 1
        contains = body["expansion"]["contains"]
        assert any("diabetes" in c.get("display", "").lower() for c in contains)

    def test_expand_without_filter_returns_400(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get("/fhir/ValueSet/$expand")
        assert resp.status_code == 400

    def test_expand_empty_system_returns_400_not_default_fallback(self, fhir_app):
        """QC-226 (MEDIUM): system='' previously fell through ``if system_uri:``
        to the hidden 4-source default — a 200 with a mixed-system expansion
        the client never asked for — while system=NOSUCH correctly 400s.
        Present-but-empty must be rejected like any other unresolvable URI."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand", params={"filter": "diabetes", "system": ""}
            )
        assert resp.status_code == 400, (
            f"expected 400 for system='', got {resp.status_code}: {resp.text}"
        )
        body = resp.json()
        assert body["resourceType"] == "OperationOutcome"

    def test_expand_unknown_system_returns_400(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand",
                params={"filter": "diabetes", "system": "NOSUCH"},
            )
        assert resp.status_code == 400

    def test_expand_intensional_is_a(self, fhir_app):
        """POST a ValueSet with compose.include.filter is-a — should return
        root code + all descendants."""
        from starlette.testclient import TestClient
        value_set = {
            "resourceType": "ValueSet",
            "compose": {
                "include": [{
                    "system": "http://snomed.info/sct",
                    "filter": [{
                        "property": "concept",
                        "op": "is-a",
                        "value": "73211009",
                    }],
                }],
            },
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", json=value_set)
        assert resp.status_code == 200
        body = resp.json()
        assert body["resourceType"] == "ValueSet"
        codes = {c["code"] for c in body["expansion"]["contains"]}
        # is-a includes the root (73211009) AND descendants (44054006)
        assert "73211009" in codes
        assert "44054006" in codes

    def test_expand_intensional_descendent_of(self, fhir_app):
        """POST a ValueSet with descendent-of filter — should return
        descendants but NOT the root code.

        Note: the FHIR R4 spec enum value is "descendent-of" (Latin-derived),
        NOT "descendant-of" (common English spelling). Found by SKEPTIC
        iteration VS-01 (QA-054) — the prior test name + op value used the
        off-spec spelling "descendant-of" which the implementation silently
        honored while silently dropping the spec-correct "descendent-of".
        """
        from starlette.testclient import TestClient
        value_set = {
            "resourceType": "ValueSet",
            "compose": {
                "include": [{
                    "system": "http://snomed.info/sct",
                    "filter": [{
                        "property": "concept",
                        "op": "descendent-of",
                        "value": "73211009",
                    }],
                }],
            },
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", json=value_set)
        assert resp.status_code == 200
        body = resp.json()
        codes = {c["code"] for c in body["expansion"]["contains"]}
        # descendent-of excludes the root (73211009), includes children (44054006)
        assert "73211009" not in codes
        assert "44054006" in codes

    def test_expand_explicit_concepts(self, fhir_app):
        """POST a ValueSet with explicit concept list."""
        from starlette.testclient import TestClient
        value_set = {
            "resourceType": "ValueSet",
            "compose": {
                "include": [{
                    "system": "http://snomed.info/sct",
                    "concept": [
                        {"code": "44054006", "display": "Type 2 diabetes"},
                        {"code": "73211009", "display": "Diabetes"},
                    ],
                }],
            },
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", json=value_set)
        assert resp.status_code == 200
        body = resp.json()
        codes = {c["code"] for c in body["expansion"]["contains"]}
        assert codes == {"44054006", "73211009"}

    def test_expand_intensional_with_exclude(self, fhir_app):
        """POST a ValueSet with compose.exclude — excluded codes removed."""
        from starlette.testclient import TestClient
        value_set = {
            "resourceType": "ValueSet",
            "compose": {
                "include": [{
                    "system": "http://snomed.info/sct",
                    "filter": [{"property": "concept", "op": "is-a", "value": "73211009"}],
                }],
                "exclude": [{
                    "system": "http://snomed.info/sct",
                    "concept": [{"code": "44054006"}],
                }],
            },
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", json=value_set)
        assert resp.status_code == 200
        body = resp.json()
        codes = {c["code"] for c in body["expansion"]["contains"]}
        # Root is included, but the excluded child is removed
        assert "73211009" in codes
        assert "44054006" not in codes

    def test_expand_fhir_vs_url_pattern(self, fhir_app):
        """GET with SNOMED fhir_vs URL — intensional shorthand."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct/73211009?fhir_vs=isa", "count": 100},
            )
        assert resp.status_code == 200
        body = resp.json()
        codes = {c["code"] for c in body["expansion"]["contains"]}
        assert "73211009" in codes
        assert "44054006" in codes

    # -- QC-315: $expand activeOnly --

    def test_expand_active_only_false_includes_retired_qc315(self, fhir_app):
        """QC-315 (MEDIUM): activeOnly honored on the isa (fhir_vs) mode.

        The fixture carries a RETIRED child (8800001, SUPPRESS='Y') under
        73211009. Default (omitted) and activeOnly=true are identical and
        exclude it; activeOnly=false includes it (strict superset).
        """
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            default = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct/73211009?fhir_vs=isa", "count": 100},
            ).json()
            explicit_true = client.get(
                "/fhir/ValueSet/$expand",
                params={
                    "url": "http://snomed.info/sct/73211009?fhir_vs=isa",
                    "count": 100, "activeOnly": "true",
                },
            ).json()
            explicit_false = client.get(
                "/fhir/ValueSet/$expand",
                params={
                    "url": "http://snomed.info/sct/73211009?fhir_vs=isa",
                    "count": 100, "activeOnly": "false",
                },
            ).json()
        default_codes = {c["code"] for c in default["expansion"]["contains"]}
        true_codes = {c["code"] for c in explicit_true["expansion"]["contains"]}
        false_codes = {c["code"] for c in explicit_false["expansion"]["contains"]}
        # activeOnly=true == default (both active-only).
        assert default_codes == true_codes
        assert "8800001" not in default_codes
        # activeOnly=false: strict superset containing the retired child.
        assert default_codes < false_codes
        assert "8800001" in false_codes

    def test_expand_active_only_post_body_boolean_qc315(self, fhir_app):
        """QC-315: POST Parameters-body activeOnly (valueBoolean) is honored."""
        from starlette.testclient import TestClient
        body_false = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "url", "valueUri": "http://snomed.info/sct/73211009?fhir_vs=isa"},
                {"name": "count", "valueInteger": 100},
                {"name": "activeOnly", "valueBoolean": False},
            ],
        }
        body_true = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "url", "valueUri": "http://snomed.info/sct/73211009?fhir_vs=isa"},
                {"name": "count", "valueInteger": 100},
                {"name": "activeOnly", "valueBoolean": True},
            ],
        }
        with TestClient(fhir_app) as client:
            false_resp = client.post("/fhir/ValueSet/$expand", json=body_false)
            true_resp = client.post("/fhir/ValueSet/$expand", json=body_true)
        assert false_resp.status_code == 200
        assert true_resp.status_code == 200
        false_codes = {c["code"] for c in false_resp.json()["expansion"]["contains"]}
        true_codes = {c["code"] for c in true_resp.json()["expansion"]["contains"]}
        assert "8800001" in false_codes
        assert "8800001" not in true_codes

    def test_expand_active_only_wrong_type_rejected_qc315(self, fhir_app):
        """QC-315: a non-boolean activeOnly body value 400s (QC-127/QC-136
        wrong-typed-parameter contract) instead of silently using the default."""
        from starlette.testclient import TestClient
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "url", "valueUri": "http://snomed.info/sct/73211009?fhir_vs=isa"},
                {"name": "activeOnly", "valueString": "yes"},
            ],
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", json=body)
        assert resp.status_code == 400
        assert resp.json()["resourceType"] == "OperationOutcome"

    def test_expand_active_only_false_filter_mode_400_qc315(self, fhir_app):
        """QC-315: activeOnly=false is rejected with 400 for filter-based
        expansions (the search path is active-only and cannot express
        concept activity) rather than silently ignored."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand",
                params={"filter": "diabetes", "activeOnly": "false"},
            )
        assert resp.status_code == 400
        body = resp.json()
        assert body["resourceType"] == "OperationOutcome"
        assert "filter" in body["issue"][0]["diagnostics"]

    def test_expand_active_only_true_filter_mode_ok_qc315(self, fhir_app):
        """QC-315: activeOnly=true (== the server default) still works on the
        filter mode."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand",
                params={"filter": "diabetes", "activeOnly": "true"},
            )
        assert resp.status_code == 200

    # -- EC-10 (FHIR $expand) remediation regression tests (QC-241..260) --

    def test_expand_offset_pages_qc241(self, fhir_app):
        """QC-241 (HIGH): offset must slice the page, not repeat page 1.

        Pre-fix, ``count=1&offset=1`` returned the SAME first concept and
        ``offset=999999`` returned the full first page — a client paging
        with count+N&offset=N missed every concept past page 1."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            full = client.get(
                "/fhir/ValueSet/$expand",
                params={"filter": "diabetes", "count": 10},
            ).json()
            page1 = client.get(
                "/fhir/ValueSet/$expand",
                params={"filter": "diabetes", "count": 1, "offset": 0},
            ).json()
            page2 = client.get(
                "/fhir/ValueSet/$expand",
                params={"filter": "diabetes", "count": 1, "offset": 1},
            ).json()
            far = client.get(
                "/fhir/ValueSet/$expand",
                params={"filter": "diabetes", "count": 5, "offset": 999},
            ).json()
        all_codes = [c["code"] for c in full["expansion"]["contains"]]
        assert len(all_codes) >= 2
        assert [c["code"] for c in page1["expansion"]["contains"]] == all_codes[:1]
        assert [c["code"] for c in page2["expansion"]["contains"]] == all_codes[1:2]
        # Page 2 must NOT be page 1 repeated.
        assert page1["expansion"]["contains"] != page2["expansion"]["contains"]
        # offset beyond the end: empty page, total unchanged. QC-330: FHIR
        # JSON convention omits valueless properties — no "contains": [] key.
        assert "contains" not in far["expansion"]
        assert far["expansion"]["total"] == full["expansion"]["total"]

    def test_expand_offset_pages_url_mode_qc241(self, fhir_app):
        """QC-241: offset also pages the fhir_vs URL mode."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            page1 = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct/73211009?fhir_vs=isa", "count": 1, "offset": 0},
            ).json()
            page2 = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct/73211009?fhir_vs=isa", "count": 1, "offset": 1},
            ).json()
        assert page1["expansion"]["contains"][0]["code"] == "73211009"
        assert page2["expansion"]["contains"][0]["code"] == "44054006"

    def test_expand_post_body_offset_honored_qc241(self, fhir_app):
        """QC-241: a POST Parameters-body offset no longer vanishes."""
        from starlette.testclient import TestClient
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "url", "valueUri": "http://snomed.info/sct/73211009?fhir_vs=isa"},
                {"name": "offset", "valueInteger": 1},
                {"name": "count", "valueInteger": 1},
            ],
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", json=body)
        assert resp.status_code == 200
        codes = [c["code"] for c in resp.json()["expansion"]["contains"]]
        assert codes == ["44054006"]

    def test_expand_exclude_filter_is_a_qc242(self, fhir_app):
        """QC-242 (HIGH): compose.exclude with an intensional filter must
        remove the filter's ISA set. Pre-fix only exclude.concept was read —
        the filter key was silently ignored and excluded concepts stayed in
        the expansion."""
        from starlette.testclient import TestClient
        value_set = {
            "resourceType": "ValueSet",
            "compose": {
                "include": [{
                    "system": "http://snomed.info/sct",
                    "filter": [{"property": "concept", "op": "is-a", "value": "73211009"}],
                }],
                "exclude": [{
                    "system": "http://snomed.info/sct",
                    "filter": [{"property": "concept", "op": "is-a", "value": "44054006"}],
                }],
            },
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", json=value_set)
        assert resp.status_code == 200
        codes = {c["code"] for c in resp.json()["expansion"]["contains"]}
        # Root survives; the excluded subtree (44054006 + descendants) is gone.
        assert codes == {"73211009"}

    def test_expand_system_only_include_qc243(self, fhir_app):
        """QC-243 (MEDIUM): compose.include[{system}] with no concept/filter
        means 'all codes in the code system'. Pre-fix it returned a silent
        empty expansion."""
        from starlette.testclient import TestClient
        value_set = {
            "resourceType": "ValueSet",
            "compose": {"include": [{"system": "http://snomed.info/sct"}]},
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", json=value_set)
        assert resp.status_code == 200
        body = resp.json()
        codes = {c["code"] for c in body["expansion"]["contains"]}
        assert {"73211009", "44054006"} <= codes
        # Displays resolved (never the raw code) per the display contract.
        for c in body["expansion"]["contains"]:
            if c["code"] in ("73211009", "44054006"):
                assert c["display"] and c["display"] != c["code"]

    def test_expand_exclude_scoped_to_exclude_system_qc244(self, fhir_app):
        """QC-244 (MEDIUM): an exclusion only removes codes in the exclude
        block's OWN system. Pre-fix the exclusion was a global code set, so
        an ICD-10-CM exclusion of '73211009' also removed SNOMED 73211009."""
        from starlette.testclient import TestClient
        value_set = {
            "resourceType": "ValueSet",
            "compose": {
                "include": [
                    {"system": "http://snomed.info/sct", "concept": [{"code": "73211009"}]},
                    {"system": "http://hl7.org/fhir/sid/icd-10-cm", "concept": [{"code": "E11"}]},
                    {"system": "http://hl7.org/fhir/sid/icd-10-cm", "concept": [{"code": "73211009"}]},
                ],
                "exclude": [{
                    "system": "http://hl7.org/fhir/sid/icd-10-cm",
                    "concept": [{"code": "73211009"}],
                }],
            },
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", json=value_set)
        assert resp.status_code == 200
        contains = resp.json()["expansion"]["contains"]
        pairs = {(c["system"], c["code"]) for c in contains}
        snomed = "http://snomed.info/sct"
        icd = "http://hl7.org/fhir/sid/icd-10-cm"
        assert (snomed, "73211009") in pairs  # SNOMED code survives
        assert (icd, "E11") in pairs
        assert (icd, "73211009") not in pairs  # ICD exclusion applied

    def test_expand_null_parameter_value_not_stringified_qc245(self, fhir_app):
        """QC-245 (MEDIUM): a JSON null value[x] means the parameter is
        absent — never search for the literal string 'None'."""
        from starlette.testclient import TestClient
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "filter", "valueString": None},
                {"name": "count", "valueInteger": 5},
            ],
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", json=body)
        assert resp.status_code == 400, (
            f"expected 400 (filter absent), got {resp.status_code}: {resp.text}"
        )
        assert resp.json()["resourceType"] == "OperationOutcome"

    def test_expand_null_and_empty_concept_codes_rejected_qc246(self, fhir_app):
        """QC-246 (MEDIUM): null/empty concept codes must 400, not fabricate
        contains entries with code 'None' / ''."""
        from starlette.testclient import TestClient
        for bad_code in ("", None):
            value_set = {
                "resourceType": "ValueSet",
                "compose": {"include": [{
                    "system": "http://snomed.info/sct",
                    "concept": [{"code": bad_code}],
                }]},
            }
            with TestClient(fhir_app) as client:
                resp = client.post("/fhir/ValueSet/$expand", json=value_set)
            assert resp.status_code == 400, (
                f"expected 400 for concept code {bad_code!r}, got {resp.status_code}"
            )
            assert resp.json()["resourceType"] == "OperationOutcome"

    def test_expand_unknown_isa_root_returns_400_qc247(self, fhir_app):
        """QC-247 (MEDIUM): an unknown SNOMED isa root must surface as a 400
        OperationOutcome, not a silent {'total': 0} expansion."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct/99999999?fhir_vs=isa", "count": 20},
            )
        assert resp.status_code == 400
        body = resp.json()
        assert body["resourceType"] == "OperationOutcome"
        assert "99999999" in body["issue"][0]["diagnostics"]

    def test_expand_spec_form_isa_query_string_qc411(self, fhir_app):
        """QC-411 (HIGH): the FHIR R4 spec-canonical implicit ValueSet form
        carries the concept id in the QUERY STRING
        ('http://snomed.info/sct?fhir_vs=isa/<sctid>' per snomedct.html,
        Implicit Value Sets). Previously only the non-spec path form
        ('.../sct/<code>?fhir_vs=isa') was accepted, so any spec-conformant
        client (HAPI, SMART, VSAC-style) got a 400."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand",
                params={
                    "url": "http://snomed.info/sct?fhir_vs=isa/73211009",
                    "count": 20,
                },
            )
        assert resp.status_code == 200
        codes = [c["code"] for c in resp.json()["expansion"]["contains"]]
        # Same expansion as the accepted path form: root + descendants
        # (fixture edge: 44054006 isa 73211009).
        assert "73211009" in codes
        assert "44054006" in codes

    def test_expand_spec_form_and_path_form_agree_qc411(self, fhir_app):
        """QC-411: spec form and path form must expand identically."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            spec = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct?fhir_vs=isa/73211009"},
            )
            path = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct/73211009?fhir_vs=isa"},
            )
        assert spec.status_code == path.status_code == 200
        assert (
            spec.json()["expansion"]["contains"]
            == path.json()["expansion"]["contains"]
        )

    def test_expand_spec_form_refset_gets_dedicated_message_qc411(self, fhir_app):
        """QC-411: '?fhir_vs=refset/<sctid>' must hit the dedicated refset
        'not implemented' error, not the generic unsupported-pattern 400."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct?fhir_vs=refset/44054006"},
            )
        assert resp.status_code == 400
        diagnostics = resp.json()["issue"][0]["diagnostics"]
        assert "?fhir_vs=refset is not implemented" in diagnostics

    def test_search_empty_query_diagnostic_names_parameter_qc403(self, fhir_app):
        """QC-403 (LOW): a 422 on $search must name the parameter 'query'.
        The loc filter previously dropped every element equal to 'query',
        rendering "Parameter 'unknown'" for the only required $search param."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get("/fhir/CodeSystem/$search", params={"query": ""})
        assert resp.status_code == 422
        assert resp.json()["resourceType"] == "OperationOutcome"
        diagnostics = resp.json()["issue"][0]["diagnostics"]
        assert "Parameter 'query'" in diagnostics
        assert "unknown" not in diagnostics

    def test_expand_post_query_count_honored_for_parameters_body_qc251(self, fhir_app):
        """QC-251 (MEDIUM): POST with a Parameters-with-url body must honor
        the query-string count when the body doesn't specify one."""
        from starlette.testclient import TestClient
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "url", "valueUri": "http://snomed.info/sct/73211009?fhir_vs=isa"},
            ],
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", params={"count": 1}, json=body)
        assert resp.status_code == 200
        codes = [c["code"] for c in resp.json()["expansion"]["contains"]]
        assert codes == ["73211009"]

    def test_expand_unresolvable_compose_system_returns_400_qc252(self, fhir_app):
        """QC-252 (MEDIUM): compose.include with an unresolvable system must
        400 like the GET surface — not fabricate a concept whose display is
        the code string."""
        from starlette.testclient import TestClient
        value_set = {
            "resourceType": "ValueSet",
            "compose": {"include": [{
                "system": "http://example.org/nope",
                "concept": [{"code": "25064002"}],
            }]},
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/ValueSet/$expand", json=value_set)
        assert resp.status_code == 400
        assert resp.json()["resourceType"] == "OperationOutcome"

    def test_expand_filter_display_is_preferred_term_qc258(self, fhir_app):
        """QC-258 (HIGH): contains[].display must be the engine preferred
        term (same as $lookup), not the matched synonym. The fixture gives
        44054006 a prefix-matching synonym that search_names ranks above
        the PT for query 'diabetes'."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand",
                params={"filter": "diabetes", "system": "http://snomed.info/sct", "count": 10},
            )
        assert resp.status_code == 200
        by_code = {
            c["code"]: c["display"]
            for c in resp.json()["expansion"]["contains"]
        }
        assert by_code["44054006"] == "Type 2 diabetes mellitus"

    def test_expand_depth_cap_total_is_lower_bound_qc260(self, fhir_app, monkeypatch):
        """QC-260 (HIGH): a depth-truncated total must not read as the
        complete expansion size — bias to len(contains) + 1 like count
        truncation. FHIR_VS_MAX_DEPTH=0 forces depth_cap_hit on the isa
        URL path (root only, descendants beyond the cap)."""
        from starlette.testclient import TestClient
        monkeypatch.setenv("FHIR_VS_MAX_DEPTH", "0")
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct/73211009?fhir_vs=isa", "count": 10},
            )
        assert resp.status_code == 200
        body = resp.json()
        contains = body["expansion"]["contains"]
        assert len(contains) == 1  # root only
        # Total must signal incompleteness: at least len(contains) + 1.
        assert body["expansion"]["total"] == len(contains) + 1
        exts = body["expansion"].get("extension", [])
        assert any("valueset-toocostly" in e.get("url", "") for e in exts)

    def test_closure_initialize(self, fhir_app):
        """POST $closure with name but no concepts → initializes empty closure."""
        from starlette.testclient import TestClient
        body = {
            "resourceType": "Parameters",
            "parameter": [{"name": "name", "valueString": "test-closure"}],
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/CodeSystem/$closure", json=body)
        assert resp.status_code == 200
        result_body = resp.json()
        assert result_body["resourceType"] == "Parameters"
        return_param = [p for p in result_body["parameter"] if p["name"] == "return"]
        assert len(return_param) == 1
        assert return_param[0]["valueString"]  # version hash present

    def test_closure_requires_name(self, fhir_app):
        """POST $closure without name → 400."""
        from starlette.testclient import TestClient
        body = {"resourceType": "Parameters", "parameter": []}
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/CodeSystem/$closure", json=body)
        assert resp.status_code == 400

    def test_closure_add_concepts_and_check_subsumption(self, fhir_app):
        """Add parent + child to closure, then verify subsumption via
        the closure table's check method."""
        from starlette.testclient import TestClient

        from medterm4ds.engines.fhir.closure import get_closure_manager

        # Add two concepts: Diabetes (73211009) and Type 2 diabetes (44054006)
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "name", "valueString": "diabetes-closure"},
                {"name": "concept", "valueCoding": {
                    "system": "http://snomed.info/sct",
                    "code": "73211009",
                    "display": "Diabetes mellitus",
                }},
                {"name": "concept", "valueCoding": {
                    "system": "http://snomed.info/sct",
                    "code": "44054006",
                    "display": "Type 2 diabetes mellitus",
                }},
            ],
        }
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/CodeSystem/$closure", json=body)
            assert resp.status_code == 200

            # Verify the closure table recorded the subsumption. Read inside
            # the app's lifetime: the tables are dropped at shutdown
            # (EV5641-1).
            manager = get_closure_manager()
            closure = manager.get("diabetes-closure")
            assert closure is not None
            # 73211009 (Diabetes) should subsume 44054006 (Type 2 diabetes)
            assert closure.check("73211009", "44054006", "SNOMEDCT_US") == "subsumes"
            # Reverse should be subsumed-by
            assert closure.check("44054006", "73211009", "SNOMEDCT_US") == "subsumed-by"
            # Self-subsumption
            assert closure.check("73211009", "73211009", "SNOMEDCT_US") == "equivalent"
        assert manager.get("diabetes-closure") is None

    def test_closure_all_malformed_concepts_rejected_not_reset_qc264(self, fhir_app):
        """QC-264 (HIGH): a POST whose concept entries are ALL malformed must
        400 — not fall through to the reset branch and silently wipe the
        closure state at 200 OK."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            # Seed with valid concepts
            seed = {
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "name", "valueString": "qc264"},
                    {"name": "concept", "valueCoding": {
                        "system": "http://snomed.info/sct", "code": "73211009"}},
                    {"name": "concept", "valueCoding": {
                        "system": "http://snomed.info/sct", "code": "44054006"}},
                ],
            }
            assert client.post("/fhir/CodeSystem/$closure", json=seed).status_code == 200
            # All-malformed entries (missing system / missing code / non-dict)
            bad = {
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "name", "valueString": "qc264"},
                    {"name": "concept", "valueCoding": {"code": "73211009"}},
                    {"name": "concept", "valueCoding": {"system": "http://snomed.info/sct"}},
                    {"name": "concept", "valueCoding": "not-a-coding"},
                ],
            }
            resp = client.post("/fhir/CodeSystem/$closure", json=bad)
            assert resp.status_code == 400
            assert resp.json()["resourceType"] == "OperationOutcome"
            # The previously-added concepts survive (no silent reset)
            after = client.post("/fhir/CodeSystem/$closure", json={
                "resourceType": "Parameters",
                "parameter": [{"name": "name", "valueString": "qc264-noreset"}],
            })
            # A body with NO concept entries still initializes/resets cleanly
            assert after.status_code == 200
            state = client.post("/fhir/CodeSystem/$closure", json={
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "name", "valueString": "qc264"},
                    {"name": "concept", "valueCoding": {
                        "system": "http://snomed.info/sct", "code": "73211009"}},
                ],
            }).json()
            codes = [p["valueCoding"]["code"] for p in state["parameter"]
                     if p["name"] == "concept"]
            assert "44054006" in codes  # survived the malformed POST

    def test_closure_unresolvable_system_uri_rejected_qc271(self, fhir_app):
        """QC-271 (HIGH): $closure must reject unresolvable system URIs like
        $lookup/$subsumes do, not store a dead concept under the raw URI."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            for bad_uri in ("http://snomed.info/SCT", "SNOMEDCT_US", "http://example.com/x"):
                body = {
                    "resourceType": "Parameters",
                    "parameter": [
                        {"name": "name", "valueString": f"qc271-{bad_uri}"},
                        {"name": "concept", "valueCoding": {
                            "system": bad_uri, "code": "44054006"}},
                    ],
                }
                resp = client.post("/fhir/CodeSystem/$closure", json=body)
                assert resp.status_code == 400, bad_uri
                assert resp.json()["resourceType"] == "OperationOutcome"
            # Resolvable alias still works
            ok = client.post("/fhir/CodeSystem/$closure", json={
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "name", "valueString": "qc271-ok"},
                    {"name": "concept", "valueCoding": {
                        "system": "urn:oid:2.16.840.1.113883.6.96",
                        "code": "44054006"}},
                ],
            })
            assert ok.status_code == 200
            systems = [p["valueCoding"]["system"] for p in ok.json()["parameter"]
                       if p["name"] == "concept"]
            assert systems == ["http://snomed.info/sct"]  # canonicalized

    def test_closure_cross_system_code_collision_qc266(self, fhir_app):
        """QC-266 (MEDIUM): concepts are keyed by (system, code) — the same
        digit string in two systems must both be retained, not last-write-wins."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/CodeSystem/$closure", json={
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "name", "valueString": "qc266"},
                    {"name": "concept", "valueCoding": {
                        "system": "http://snomed.info/sct", "code": "44054006"}},
                    {"name": "concept", "valueCoding": {
                        "system": "http://hl7.org/fhir/sid/icd-10-cm", "code": "44054006"}},
                ],
            })
            assert resp.status_code == 200
            codings = [p["valueCoding"] for p in resp.json()["parameter"]
                       if p["name"] == "concept"]
            assert len(codings) == 2  # both retained (was 1 pre-fix)
            assert {c["system"] for c in codings} == {
                "http://snomed.info/sct", "http://hl7.org/fhir/sid/icd-10-cm"}

    def test_closure_display_canonicalized_qc282(self, fhir_app):
        """QC-282 (HIGH): the Out concept list carries the engine's canonical
        preferred term — client-supplied wrong displays are corrected and
        omitted displays are never fabricated from the raw code string."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/CodeSystem/$closure", json={
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "name", "valueString": "qc282"},
                    # Wrong client display
                    {"name": "concept", "valueCoding": {
                        "system": "http://snomed.info/sct", "code": "73211009",
                        "display": "Myocardial infarction"}},
                    # No display at all
                    {"name": "concept", "valueCoding": {
                        "system": "http://snomed.info/sct", "code": "44054006"}},
                ],
            })
            assert resp.status_code == 200
            codings = {p["valueCoding"]["code"]: p["valueCoding"]["display"]
                       for p in resp.json()["parameter"] if p["name"] == "concept"}
            assert codings["73211009"] == "Diabetes mellitus"  # corrected
            assert codings["44054006"] == "Type 2 diabetes mellitus"  # not the raw code

    def test_closure_unknown_code_rejected_qc269(self, fhir_app):
        """QC-269 (LOW): codes with no active atom are rejected (as $lookup
        does) instead of polluting the closure with unresolvable entries."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/CodeSystem/$closure", json={
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "name", "valueString": "qc269"},
                    {"name": "concept", "valueCoding": {
                        "system": "http://snomed.info/sct", "code": "99999999999"}},
                ],
            })
            assert resp.status_code == 400
            assert resp.json()["resourceType"] == "OperationOutcome"

    def test_closure_version_hash_content_deterministic_qc270_qc278(self, fhir_app):
        """QC-270/QC-278: identical content yields the identical hash
        regardless of POST batching, and re-adding present concepts is a
        no-op that does not churn the version token."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            def post(name, codes):
                return client.post("/fhir/CodeSystem/$closure", json={
                    "resourceType": "Parameters",
                    "parameter": [
                        {"name": "name", "valueString": name},
                        *[{"name": "concept", "valueCoding": {
                            "system": "http://snomed.info/sct", "code": c}}
                          for c in codes],
                    ],
                }).json()

            def ret_hash(body):
                return [p["valueString"] for p in body["parameter"]
                        if p["name"] == "return"][0]

            one_shot = ret_hash(post("qc270-a", ["73211009", "44054006"]))
            ret_hash(post("qc270-b", ["73211009"]))
            second = ret_hash(post("qc270-b", ["44054006"]))
            assert one_shot == second  # batching-invariant
            # Re-adding already-present concepts: no-op, same hash
            re_add = ret_hash(post("qc270-b", ["73211009", "44054006"]))
            assert re_add == second

    def test_closure_incomplete_flag_on_wire_qc267(self):
        """QC-267 (MEDIUM): build_closure_response surfaces the
        incomplete_since degradation flag as an `incomplete` Out parameter."""
        from medterm4ds.engines.fhir.closure import (
            ClosureTable,
            build_closure_response,
        )
        closure = ClosureTable("qc267")
        healthy = build_closure_response(closure)
        flag = [p for p in healthy["parameter"] if p["name"] == "incomplete"]
        assert flag == [{"name": "incomplete", "valueBoolean": False}]
        closure.incomplete_since = True
        degraded = build_closure_response(closure)
        flag = [p for p in degraded["parameter"] if p["name"] == "incomplete"]
        assert flag == [{"name": "incomplete", "valueBoolean": True}]

    def test_closure_version_hash_includes_relations_qc283(self):
        """QC-283 (HIGH): the version token is a function of the FULL state —
        two closures with identical concepts but different subsumption
        relations must hash differently."""
        from medterm4ds.engines.fhir.closure import ClosureTable

        def seeded(relations):
            t = ClosureTable("qc283")
            key = ("SNOMEDCT_US", "73211009")
            key2 = ("SNOMEDCT_US", "44054006")
            t.concepts[key] = {"system": "SNOMEDCT_US", "display": "DM"}
            t.concepts[key2] = {"system": "SNOMEDCT_US", "display": "T2DM"}
            t._subsumes[(key, key)] = True
            t._subsumes[(key2, key2)] = True
            for a, b in relations:
                t._subsumes[(a, b)] = True
                t._subsumes[(b, a)] = False
            return t

        key, key2 = ("SNOMEDCT_US", "73211009"), ("SNOMEDCT_US", "44054006")
        healthy = seeded([(key, key2)])
        degraded = seeded([])  # relation silently missing (QC-281 shape)
        assert healthy.version_hash() != degraded.version_hash()

    def test_batch_subsumes_honors_coding_a_b_qc273(self, fhir_app):
        """QC-273 (MEDIUM): the batch dispatcher must consult the
        codingA/codingB extractors just like the dedicated POST route — the
        identical Parameters body must not 400 only because it went through
        POST /fhir."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            bundle = {
                "resourceType": "Bundle",
                "type": "batch",
                "entry": [{
                    "request": {"method": "POST", "url": "CodeSystem/$subsumes"},
                    "resource": {
                        "resourceType": "Parameters",
                        "parameter": [
                            {"name": "system", "valueUri": "http://snomed.info/sct"},
                            {"name": "codingA", "valueCoding": {
                                "system": "http://snomed.info/sct",
                                "code": "73211009"}},
                            {"name": "codingB", "valueCoding": {
                                "system": "http://snomed.info/sct",
                                "code": "44054006"}},
                        ],
                    },
                }],
            }
            resp = client.post("/fhir", json=bundle)
            assert resp.status_code == 200
            entry = resp.json()["entry"][0]
            assert entry["response"]["status"] == "200", entry
            outcome = [p for p in entry["resource"]["parameter"]
                       if p["name"] == "outcome"][0]
            assert outcome["valueCode"] == "subsumes"

    # -- EC-12 (FHIR batch endpoint) regression tests --

    def test_batch_non_string_method_isolated_qc284(self, fhir_app):
        """QC-284 (HIGH): entry.request.method = null/int must produce a
        per-entry 400 — NOT a whole-batch 500. FHIR R4 §3.7 entry
        independence."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            bundle = {
                "resourceType": "Bundle",
                "type": "batch",
                "entry": [
                    {"request": {"method": "POST", "url": "CodeSystem/$lookup"},
                     "resource": {"resourceType": "Parameters", "parameter": [
                         {"name": "system", "valueUri": "http://snomed.info/sct"},
                         {"name": "code", "valueCode": "44054006"}]}},
                    {"request": {"method": None, "url": "CodeSystem/$lookup"}},
                    {"request": {"method": 123, "url": "CodeSystem/$lookup"}},
                ],
            }
            resp = client.post("/fhir", json=bundle)
            assert resp.status_code == 200, resp.text
            statuses = [e["response"]["status"] for e in resp.json()["entry"]]
            assert statuses == ["200", "400", "400"], statuses

    def test_batch_post_non_dict_resource_400_qc285(self, fhir_app):
        """QC-285 (MEDIUM): a non-dict entry.resource must be a per-entry
        400 'invalid' — not a 500 leaking AttributeError internals."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            bundle = {
                "resourceType": "Bundle",
                "type": "batch",
                "entry": [
                    {"request": {"method": "POST", "url": "CodeSystem/$lookup"},
                     "resource": 42},
                ],
            }
            resp = client.post("/fhir", json=bundle)
            assert resp.status_code == 200
            entry = resp.json()["entry"][0]
            assert entry["response"]["status"] == "400"
            issue = entry["resource"]["issue"][0]
            assert issue["code"] == "invalid"
            assert "AttributeError" not in issue["diagnostics"]

    def test_batch_expand_valueset_body_qc286(self, fhir_app):
        """QC-286 (MEDIUM): a bare ValueSet POST body must expand identically
        via $batch and via the direct POST route (dual-invocation parity)."""
        from starlette.testclient import TestClient
        value_set = {
            "resourceType": "ValueSet",
            "compose": {"include": [{
                "system": "http://snomed.info/sct",
                "concept": [{"code": "44054006"}, {"code": "73211009"}],
            }]},
        }
        with TestClient(fhir_app) as client:
            direct = client.post("/fhir/ValueSet/$expand", json=value_set)
            assert direct.status_code == 200
            bundle = {
                "resourceType": "Bundle",
                "type": "batch",
                "entry": [{
                    "request": {"method": "POST", "url": "ValueSet/$expand"},
                    "resource": value_set,
                }],
            }
            resp = client.post("/fhir", json=bundle)
            assert resp.status_code == 200
            entry = resp.json()["entry"][0]
            assert entry["response"]["status"] == "200", entry
            codes = sorted(c["code"] for c in
                           entry["resource"]["expansion"]["contains"])
            assert codes == ["44054006", "73211009"]

    def test_batch_transaction_response_type_qc288(self, fhir_app):
        """QC-288 (LOW): response to type=transaction MUST be
        transaction-response per FHIR R4 http.html#transaction."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            bundle = {
                "resourceType": "Bundle",
                "type": "transaction",
                "entry": [{
                    "request": {
                        "method": "GET",
                        "url": ("CodeSystem/$lookup"
                                "?system=http://snomed.info/sct&code=44054006"),
                    },
                }],
            }
            resp = client.post("/fhir", json=bundle)
            assert resp.status_code == 200
            assert resp.json()["type"] == "transaction-response"

    def test_batch_translate_source_code_alias_qc289(self, fhir_app):
        """QC-289 (MEDIUM): batch GET $translate must accept the R4
        OperationDefinition parameter name 'sourceCode' like the direct
        route does."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            bundle = {
                "resourceType": "Bundle",
                "type": "batch",
                "entry": [{
                    "request": {
                        "method": "GET",
                        "url": ("ConceptMap/$translate"
                                "?system=http://snomed.info/sct"
                                "&sourceCode=44054006"
                                "&targetsystem=http://hl7.org/fhir/sid/icd-10-cm"),
                    },
                }],
            }
            resp = client.post("/fhir", json=bundle)
            assert resp.status_code == 200
            entry = resp.json()["entry"][0]
            assert entry["response"]["status"] == "200", entry

    def test_batch_closure_name_from_query_qc298(self, fhir_app):
        """QC-298 (MEDIUM): POST batch entries must honor the ?name= query
        param for $closure, mirroring the direct POST route."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            bundle = {
                "resourceType": "Bundle",
                "type": "batch",
                "entry": [{
                    "request": {"method": "POST",
                                "url": "CodeSystem/$closure?name=qc298cl"},
                    "resource": {"resourceType": "Parameters",
                                 "parameter": []},
                }],
            }
            resp = client.post("/fhir", json=bundle)
            assert resp.status_code == 200
            entry = resp.json()["entry"][0]
            assert entry["response"]["status"] == "200", entry

    def test_batch_unknown_op_issue_codes_qc297(self, fhir_app):
        """QC-297 (MEDIUM): batch error entries must mirror the direct
        routes' IssueType — unknown $operation -> processing, unknown
        resource path -> not-found (not blanket 'invalid')."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            bundle = {
                "resourceType": "Bundle",
                "type": "batch",
                "entry": [
                    {"request": {"method": "GET",
                                 "url": "CodeSystem/$no-such-op"}},
                    {"request": {"method": "GET", "url": "Patient/123"}},
                ],
            }
            resp = client.post("/fhir", json=bundle)
            assert resp.status_code == 200
            issues = [e["resource"]["issue"][0]
                      for e in resp.json()["entry"]]
            assert issues[0]["code"] == "processing"
            assert issues[1]["code"] == "not-found"

    # -- EC-13 (XML serialization + expand/search integrity) regression tests --

    def test_xml_control_chars_sanitized_qc300(self, fhir_app):
        """QC-300 (HIGH): control chars (0x01, 0x0B, 0x00) echoed into XML
        value attributes must be stripped — the body must parse as XML."""
        import xml.etree.ElementTree as ET

        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            for ch in ("\x01", "\x0b", "\x00"):
                resp = client.get(
                    "/fhir/CodeSystem/$validate-code",
                    params={"system": "http://snomed.info/sct",
                            "code": f"a{ch}b", "_format": "xml"},
                )
                assert resp.status_code == 200
                assert "xml" in resp.headers["content-type"]
                ET.fromstring(resp.text)  # must be well-formed

    def test_xml_implementation_url_is_element_qc302(self, fhir_app):
        """QC-302 (MEDIUM): url hoists to an attribute ONLY on <extension>.
        CapabilityStatement.implementation must render <url value="..."/>."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            xml = client.get("/fhir/metadata", params={"_format": "xml"}).text
        assert "<implementation url=" not in xml
        assert "<url value=" in xml  # primitive child element form

    def test_xml_batch_resource_type_not_element_qc303(self, fhir_app):
        """QC-303 (MEDIUM): a contained resource's resourceType becomes the
        element name (<resource><Parameters>...), never a child element."""
        from starlette.testclient import TestClient
        bundle = {
            "resourceType": "Bundle", "type": "batch",
            "entry": [{"request": {"method": "GET",
                                   "url": "CodeSystem/$lookup?system=http://snomed.info/sct&code=44054006"}}],
        }
        with TestClient(fhir_app) as client:
            xml = client.post("/fhir", params={"_format": "xml"},
                              json=bundle).text
        assert "<resourceType" not in xml
        assert "<resource><Parameters>" in xml

    def test_xml_none_renders_empty_qc304(self):
        """QC-304 (MEDIUM): Python None must not render as the literal
        string 'None' in a value attribute."""
        from medterm4ds.engines.fhir.xml import to_fhir_xml
        xml = to_fhir_xml({"resourceType": "Bundle", "section": None})
        assert 'value="None"' not in xml
        assert "<section" not in xml  # None element omitted entirely

    def test_error_path_honors_xml_format_qc301(self, fhir_app):
        """QC-301 (MEDIUM): operational errors (unrecognized system) must
        honor _format=xml, not unconditionally emit JSON."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$lookup",
                params={"system": "http://bad.sys", "code": "1",
                        "_format": "xml"},
            )
        assert resp.status_code == 400
        assert "xml" in resp.headers["content-type"]
        assert resp.text.startswith("<?xml")
        assert "<OperationOutcome" in resp.text

    def test_closure_direct_query_name_qc306(self, fhir_app):
        """QC-306 (MEDIUM): direct POST $closure must read ?name= from the
        query string (batch already did)."""
        from starlette.testclient import TestClient
        body = {"resourceType": "Parameters", "parameter": []}
        with TestClient(fhir_app) as client:
            resp = client.post("/fhir/CodeSystem/$closure",
                               params={"name": "qc306cl"}, json=body)
        assert resp.status_code == 200
        assert resp.json()["resourceType"] == "Parameters"

    def test_expand_url_filter_combination_rejected_qc311(self, fhir_app):
        """QC-311 (HIGH): combining url and filter must not silently drop
        one of the two parameters — 400 instead."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            both = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct/73211009?fhir_vs=isa",
                        "filter": "zzzznomatch", "count": 3},
            )
            url_only = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct/73211009?fhir_vs=isa",
                        "count": 3},
            )
            filter_only = client.get(
                "/fhir/ValueSet/$expand",
                params={"filter": "diabetes", "count": 3},
            )
        assert both.status_code == 400
        assert both.json()["resourceType"] == "OperationOutcome"
        assert url_only.status_code == 200
        assert filter_only.status_code == 200

    def test_expand_toocostly_not_on_terminal_page_qc316(self, fhir_app):
        """QC-316 (HIGH): the toocostly extension must not ride along on a
        short/empty terminal page — that leaves paging clients with no
        termination signal."""
        from starlette.testclient import TestClient

        def toocostly(body):
            return any("toocostly" in e.get("url", "")
                       for e in body["expansion"].get("extension", []))

        with TestClient(fhir_app) as client:
            page1 = client.get(
                "/fhir/ValueSet/$expand",
                params={"filter": "diabetes", "count": 1, "offset": 0},
            ).json()
            far = client.get(
                "/fhir/ValueSet/$expand",
                params={"filter": "diabetes", "count": 5, "offset": 999},
            ).json()
        # QC-330: empty contains is OMITTED from FHIR JSON (valueless
        # properties are never emitted as empty arrays), so the terminal
        # page simply lacks the key — absence is the empty result.
        assert far["expansion"].get("contains", []) == []
        assert not toocostly(far)
        # A full truncated page still signals toocostly (page1 truncated
        # because more matches exist beyond count=1).
        if toocostly(page1):
            # sanity: page1 is full — the signal is legitimate there
            assert len(page1["expansion"]["contains"]) == 1

    def test_batch_expand_offset_qc307(self, fhir_app):
        """QC-307 (MEDIUM): batch $expand entries honor offset (direct/batch
        parity — pre-fix every batch page was page 1)."""
        from starlette.testclient import TestClient
        bundle = {
            "resourceType": "Bundle", "type": "batch",
            "entry": [{"request": {
                "method": "GET",
                "url": "ValueSet/$expand?url=http://snomed.info/sct/73211009?fhir_vs=isa&count=1&offset=1"}}],
        }
        with TestClient(fhir_app) as client:
            direct = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct/73211009?fhir_vs=isa",
                        "count": 1, "offset": 1},
            ).json()
            batch = client.post("/fhir", json=bundle).json()
        assert batch["entry"][0]["response"]["status"] == "200"
        d_codes = [c["code"] for c in direct["expansion"]["contains"]]
        b_codes = [c["code"] for c in
                   batch["entry"][0]["resource"]["expansion"]["contains"]]
        assert b_codes == d_codes == ["44054006"]

    def test_batch_expand_post_query_count_qc308(self, fhir_app):
        """QC-308 (MEDIUM): query-string count on POST $expand applies as
        the request default in batch entries too."""
        from starlette.testclient import TestClient
        bundle = {
            "resourceType": "Bundle", "type": "batch",
            "entry": [{
                "request": {"method": "POST",
                            "url": "ValueSet/$expand?count=1"},
                "resource": {"resourceType": "Parameters", "parameter": [
                    {"name": "url",
                     "valueUri": "http://snomed.info/sct/73211009?fhir_vs=isa"}]},
            }],
        }
        with TestClient(fhir_app) as client:
            batch = client.post("/fhir", json=bundle).json()
        assert batch["entry"][0]["response"]["status"] == "200"
        contains = batch["entry"][0]["resource"]["expansion"]["contains"]
        assert len(contains) == 1

    def test_search_display_is_preferred_term_qc317(
        self, fhir_app, monkeypatch,
    ):
        """QC-317 (MEDIUM): $search entry displays must be the engine
        preferred term of the (source, code) claimed — not the matched
        cross-source search synonym (QC-258 family)."""

        class _Row:
            def __init__(self, source, code, display):
                self.source, self.code, self.display = source, code, display
                self.score, self.match_grade = 1.0, "certain"

        class _FakeService:
            lexical_available = True
            semantic_available = True

            def ensure_lexical(self):
                return True

            def ensure_semantic(self):
                return True

            # QC-400: the handler now passes the engine so the SERVICE can
            # canonicalize displays (single source of truth). Record it to
            # assert the wiring; the canonicalization itself is covered by
            # test_apply_preferred_display_qc400 below against the fixture DB.
            received_engine = None

            def search(
                self, query, mode, sources, count, engine=None,
                result_types=None,
            ):
                # c-fixbatch6 (G1): the endpoint now forwards result_types
                # on the legacy modes too.
                _FakeService.received_engine = engine
                return [
                    _Row("SNOMEDCT_US", "73211009", "Diabetes"),
                    _Row("SNOMEDCT_US", "99999999", "Ghost synonym"),
                ]

        import medterm4ds.services.search as search_module
        monkeypatch.setattr(
            search_module, "get_search_service", lambda: _FakeService()
        )
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$search",
                # EV05-QA-04: use the declared param name (searchMode) —
                # unknown params like mode= now 400 instead of being
                # silently dropped.
                params={"query": "diabetes", "searchMode": "lexical", "count": 2},
            )
        assert resp.status_code == 200
        # The handler MUST hand the engine to the service (QC-400 wiring).
        assert _FakeService.received_engine is not None
        entries = [e["resource"] for e in resp.json()["entry"]]
        by_code = {e["code"]: e["display"] for e in entries}
        # The handler echoes what the service produced; the preferred-term
        # contract itself is enforced inside SearchService.search — verified
        # end-to-end (real service + real engine) in
        # test_apply_preferred_display_qc400 below.
        assert by_code == {
            "73211009": "Diabetes",
            "99999999": "Ghost synonym",
        }

    def test_apply_preferred_display_qc400(self, tmp_path):
        """QC-400 (MEDIUM): SearchService.search(engine=...) canonicalizes
        legacy-mode displays to the engine preferred term — the QC-317 rule,
        moved into the service so Python/MCP/FHIR share one convention."""
        import duckdb as _duckdb

        from medterm4ds.services.search import SearchResult, apply_preferred_display

        db_path = tmp_path / "qc400.duckdb"
        _make_fhir_db(db_path)
        con = _duckdb.connect(str(db_path))
        try:
            engine = LocalDuckDBEngine(con)
            results = [
                SearchResult(code="73211009", source="SNOMEDCT_US", display="Diabetes",
                             score=1.0, match_grade="certain"),
                SearchResult(code="99999999", source="SNOMEDCT_US", display="Ghost synonym",
                             score=0.9, match_grade="probable"),
                SearchResult(code="44054006", source="SNOMEDCT_US", display="diabetes mellitus type 2",
                             score=0.8, match_grade="possible"),
            ]
            resolved = apply_preferred_display(results, engine)
        finally:
            con.close()
        # Resolvable codes: engine preferred term (PT), not the index synonym.
        assert resolved[0].display == "Diabetes mellitus"
        assert resolved[2].display == "Type 2 diabetes mellitus"
        # Unresolvable code: falls back to the matched synonym.
        assert resolved[1].display == "Ghost synonym"
        # Codes/scores/grades are untouched.
        assert [r.code for r in resolved] == ["73211009", "99999999", "44054006"]
        assert [r.score for r in resolved] == [1.0, 0.9, 0.8]

    def test_extract_annotated_xml_rejected_qc305(self, fhir_app):
        """QC-305 (MEDIUM): format=annotated is JSON-only; a negotiated
        _format=xml must 406 instead of silently downgrading the format."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            get_resp = client.get(
                "/fhir/CodeSystem/$extract",
                params={"text": "type 2 diabetes", "format": "annotated",
                        "_format": "xml"},
            )
            post_resp = client.post(
                "/fhir/CodeSystem/$extract",
                params={"_format": "xml"},
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "type 2 diabetes"},
                    {"name": "format", "valueCode": "annotated"}]},
            )
        assert get_resp.status_code == 406
        assert post_resp.status_code == 406
        # The 406 body honors the negotiated format (XML OperationOutcome).
        assert "xml" in get_resp.headers["content-type"]
        assert "<OperationOutcome" in get_resp.text

    # -- $extract POST include* booleans (CR-032) --

    @staticmethod
    def _fake_extract_factory(calls):
        """Fake extraction.extract honoring the includeNegated filter contract:
        'no evidence of diabetes' is detected as a NEGATED span, returned only
        when include_negated=True (mirrors ExtractionService.find_terms)."""
        from medterm4ds.services.extraction import FilteredSpan

        def _fake_extract(text, *, format="codes", **kwargs):
            calls.append(kwargs)
            include_negated = bool(kwargs.get("include_negated"))
            if "diabet" not in text.lower():
                return []
            if include_negated:
                return [FilteredSpan(
                    text="diabetes", entity_type="disorder",
                    status="negated", span_start=15, span_end=23,
                )]
            return []

        return _fake_extract

    def test_extract_post_include_negated_boolean_honored_cr032(
        self, fhir_app, monkeypatch,
    ):
        """CR-032 (HIGH): POST {name: includeNegated, valueBoolean: true} must
        reach the extraction service — previously the valueBoolean entry was
        dropped by _parse_parameters and silently defaulted to false, so POST
        could not express any include* flag at all."""
        from starlette.testclient import TestClient

        import medterm4ds.services.extraction as extraction_module

        calls: list[dict] = []
        monkeypatch.setattr(
            extraction_module, "extract", self._fake_extract_factory(calls)
        )
        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "no evidence of diabetes"},
                    {"name": "format", "valueCode": "terms"},
                    {"name": "includeNegated", "valueBoolean": True},
                ]},
            )
            # Same request WITHOUT the boolean: default must stay false.
            default_resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "no evidence of diabetes"},
                    {"name": "format", "valueCode": "terms"},
                ]},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 1, body
        assert body["entry"][0]["resource"]["text"] == "diabetes"
        assert body["entry"][0]["resource"]["status"] == "negated"
        # The service received the flag (wiring, not just the response).
        assert calls[0].get("include_negated") is True
        assert calls[1].get("include_negated") is False

        assert default_resp.status_code == 200
        assert default_resp.json()["total"] == 0

    def test_extract_post_all_include_booleans_wired_cr032(self, fhir_app, monkeypatch):
        """All four include* booleans flow through the valueBoolean channel."""
        from starlette.testclient import TestClient

        import medterm4ds.services.extraction as extraction_module

        calls: list[dict] = []
        monkeypatch.setattr(
            extraction_module, "extract", self._fake_extract_factory(calls)
        )
        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "no evidence of diabetes"},
                    {"name": "includeNegated", "valueBoolean": True},
                    {"name": "includeUncertain", "valueBoolean": True},
                    {"name": "includeHistorical", "valueBoolean": False},
                    {"name": "includeFamily", "valueBoolean": True},
                ]},
            )
        assert resp.status_code == 200
        assert calls[0]["include_negated"] is True
        assert calls[0]["include_uncertain"] is True
        assert calls[0]["include_historical"] is False
        assert calls[0]["include_family"] is True

    def test_extract_post_include_negated_wrong_typed_integer_400_cr032(
        self, fhir_app,
    ):
        """CR-032: include* parameters are boolean-typed — valueInteger (or
        any scalar value[x]) is a type error and must 400, not silently
        default (the inverse of the QC-127 scalar-parameter contract)."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            int_resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "no evidence of diabetes"},
                    {"name": "includeNegated", "valueInteger": 1},
                ]},
            )
            str_resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "no evidence of diabetes"},
                    {"name": "includeNegated", "valueString": "true"},
                ]},
            )
            null_resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "no evidence of diabetes"},
                    {"name": "includeFamily", "valueBoolean": None},
                ]},
            )
        for resp in (int_resp, str_resp):
            assert resp.status_code == 400
            assert "valueBoolean" in resp.json()["issue"][0]["diagnostics"]
        # valueBoolean: null means absent (QC-245 sibling) — not a 400.
        assert null_resp.status_code == 200

    def test_extract_post_scalar_wrong_typed_still_400_cr032(self, fhir_app):
        """The pre-CR-032 scalar contract is preserved: text sent as
        valueBoolean still 400s."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueBoolean": True},
                ]},
            )
        assert resp.status_code == 400
        assert "string/integer" in resp.json()["issue"][0]["diagnostics"]

    def test_extract_dual_value_x_rejected_cr053(self, fhir_app):
        """CR-053: a parameter carrying BOTH valueBoolean and a scalar
        value[x] violates FHIR R4 param-1 (at most one value[x]) — the
        wrong-typed check used to pass it and silently ignore the stray."""
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            dual_bool = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "no evidence of diabetes"},
                    {"name": "includeNegated", "valueBoolean": True,
                     "valueString": "yes"},
                ]},
            )
            dual_scalar = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "x", "valueCode": "y"},
                ]},
            )
        assert dual_bool.status_code == 400
        assert dual_scalar.status_code == 400


    # -- $extract annotationFields (QA-005 cross-surface parity) --

    def test_extract_annotation_fields_forwarded_qa005(self, fhir_app, monkeypatch):
        """QA-005: annotationFields must reach the service from BOTH routes.
        Previously FHIR silently ignored the parameter (200 + default
        markers) while MCP rejected it — the worst of the three postures."""
        from starlette.testclient import TestClient

        import medterm4ds.services.extraction as extraction_module

        calls: list[dict] = []

        def _fake_annotated(text, *, format="codes", **kwargs):
            calls.append(kwargs)
            if format == "annotated":
                return {"concepts": [], "annotated_text": f"[{text}]", "spans": []}
            return []

        monkeypatch.setattr(extraction_module, "extract", _fake_annotated)
        with TestClient(fhir_app) as client:
            get_resp = client.get(
                "/fhir/CodeSystem/$extract",
                params={"text": "takes metformin", "format": "annotated",
                        "annotationFields": "source_code,text"},
            )
            post_resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "takes metformin"},
                    {"name": "format", "valueCode": "annotated"},
                    {"name": "annotationFields", "valueString": "canonical_id"},
                ]},
            )
        assert get_resp.status_code == 200, get_resp.text
        assert post_resp.status_code == 200, post_resp.text
        assert calls[0]["annotation_fields"] == ["source_code", "text"]
        assert calls[1]["annotation_fields"] == ["canonical_id"]

    def test_extract_annotation_fields_bogus_400_pre_ner_qa005(
        self, fhir_app, monkeypatch,
    ):
        """Bogus annotationFields must 400 in milliseconds (QC-163 parity),
        never reach the NER executor, and valueBoolean is a type error."""
        from starlette.testclient import TestClient

        import medterm4ds.services.extraction as extraction_module

        calls: list[dict] = []
        monkeypatch.setattr(
            extraction_module, "extract",
            lambda *a, **k: calls.append(k) or [],
        )
        with TestClient(fhir_app) as client:
            get_resp = client.get(
                "/fhir/CodeSystem/$extract",
                params={"text": "takes metformin", "format": "annotated",
                        "annotationFields": "bogus"},
            )
            post_resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "takes metformin"},
                    {"name": "annotationFields", "valueString": "text,bogus"},
                ]},
            )
            bool_resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "takes metformin"},
                    {"name": "annotationFields", "valueBoolean": True},
                ]},
            )
        for resp in (get_resp, post_resp):
            assert resp.status_code == 400, resp.text
            assert resp.json()["resourceType"] == "OperationOutcome"
        assert bool_resp.status_code == 400
        assert "string/integer" in bool_resp.json()["issue"][0]["diagnostics"]
        assert calls == [], "service must not run on invalid annotationFields"

    # -- EV-05 run-2 QA wire-level regressions (EV05-QA-01..05) --

    def test_extract_service_valueerror_is_400_operation_outcome_ev05qa01(
        self, fhir_app, monkeypatch,
    ):
        """EV05-QA-01: a ValueError from the extraction service must surface
        as a 400 OperationOutcome with application/fhir+json — not a 500
        plain-text 'Internal Server Error' from json.dumps(Response)."""
        from starlette.testclient import TestClient

        import medterm4ds.services.extraction as extraction_module

        def _boom(*args, **kwargs):
            raise ValueError("bogus resultTypes")

        monkeypatch.setattr(extraction_module, "extract", _boom)
        with TestClient(fhir_app) as client:
            get_resp = client.get(
                "/fhir/CodeSystem/$extract", params={"text": "diabetes"},
            )
            post_resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "diabetes"}]},
            )
        for resp in (get_resp, post_resp):
            assert resp.status_code == 400, resp.text
            assert resp.headers["content-type"].startswith("application/fhir+json")
            assert resp.json()["resourceType"] == "OperationOutcome"
            assert "bogus resultTypes" in resp.json()["issue"][0]["diagnostics"]

    def test_extract_service_runtimeerror_is_503_operation_outcome_ev05qa01(
        self, fhir_app, monkeypatch,
    ):
        """EV05-QA-01: a RuntimeError from the extraction service (artifact
        failure shape) must surface as a 503 OperationOutcome on both the
        GET and the POST route."""
        from starlette.testclient import TestClient

        import medterm4ds.services.extraction as extraction_module

        def _boom(*args, **kwargs):
            raise RuntimeError("search artifacts unavailable")

        monkeypatch.setattr(extraction_module, "extract", _boom)
        with TestClient(fhir_app) as client:
            get_resp = client.get(
                "/fhir/CodeSystem/$extract", params={"text": "diabetes"},
            )
            post_resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "diabetes"}]},
            )
        for resp in (get_resp, post_resp):
            assert resp.status_code == 503, resp.text
            assert resp.headers["content-type"].startswith("application/fhir+json")
            assert resp.json()["resourceType"] == "OperationOutcome"
            assert "search artifacts unavailable" in resp.json()["issue"][0]["diagnostics"]

    def test_extract_invalid_mode_post_is_400_operation_outcome_ev05qa01(
        self, fhir_app,
    ):
        """Bad mode on POST must be a 400 OperationOutcome (pre-NER enum
        validation), never a plaintext 500 from the NER executor."""
        from starlette.testclient import TestClient

        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "diabetes"},
                    {"name": "mode", "valueCode": "bogus"}]},
            )
        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/fhir+json")
        assert resp.json()["resourceType"] == "OperationOutcome"

    def test_lifespan_shutdown_resets_search_service_singleton_ev05qa02(
        self, tmp_path,
    ):
        """EV05-QA-02: the lifespan replaces the process-wide SearchService
        singleton with one pinned at the app's search_index_dir; shutdown
        MUST drop that pin so later consumers (other test suites in the same
        process) lazily rebuild from env instead of inheriting the poisoned
        nonexistent dir."""
        from starlette.testclient import TestClient

        from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app
        from medterm4ds.services import search as search_module

        db_path = tmp_path / "umls.duckdb"
        _make_fhir_db(db_path)
        settings = FhirApiSettings(
            db_path=db_path,
            memory_profile="low",
            search_index_dir=str(tmp_path / "nonexistent"),
            prepare_cache=False,
        )
        app = create_fhir_app(settings)
        search_module.reset_search_service()  # deterministic prior state
        with TestClient(app):
            assert search_module._service is not None
            assert "nonexistent" in str(search_module._service._bm25_dir)
        assert search_module._service is None, (
            "lifespan shutdown must reset the search-service singleton"
        )

    def test_ensure_bm25_pinned_missing_never_downloads_ev05qa03(
        self, tmp_path, monkeypatch,
    ):
        """EV05-QA-03: when MEDTERM4DS_SEARCH_INDEX_DIR is pinned and the
        dir is missing, _ensure_bm25 must raise the pinned RuntimeError —
        never attempt an HF network download (QC2-A11 pinned contract)."""
        import medterm4ds.services.search as search_module

        def _no_download(*args, **kwargs):
            raise AssertionError(
                "HF download attempted while the BM25 dir is pinned"
            )

        monkeypatch.setattr(search_module, "_hf_download_atomic", _no_download)
        service = search_module.SearchService(
            search_index_dir=str(tmp_path / "pinned-missing"),
        )
        assert service._bm25_dir_pinned
        with pytest.raises(RuntimeError, match="BM25 index directory not found"):
            service._ensure_bm25()

    def test_search_get_rejects_unknown_query_param_ev05qa04(self, fhir_app):
        """EV05-QA-04: unknown query params on $search GET must 400 with an
        OperationOutcome, not be silently dropped with a 200."""
        from starlette.testclient import TestClient

        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$search",
                params={"query": "diabetes", "bogusParam": "1"},
            )
        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/fhir+json")
        assert resp.json()["resourceType"] == "OperationOutcome"
        assert "bogusParam" in resp.json()["issue"][0]["diagnostics"]

    def test_extract_get_rejects_unknown_query_param_ev05qa04(self, fhir_app):
        """EV05-QA-04: unknown query params on $extract GET must 400 with an
        OperationOutcome, not be silently dropped with a 200."""
        from starlette.testclient import TestClient

        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$extract",
                params={"text": "diabetes", "bogusParam": "1"},
            )
        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/fhir+json")
        assert resp.json()["resourceType"] == "OperationOutcome"
        assert "bogusParam" in resp.json()["issue"][0]["diagnostics"]

    def test_extract_whitespace_only_text_rejected_ev05qa05(self, fhir_app):
        """EV05-QA-05: whitespace-only text must 400 on $extract GET and
        POST (QC-122 parity with $search) — not burn a full NER pass to
        return an empty Bundle."""
        from starlette.testclient import TestClient

        with TestClient(fhir_app) as client:
            get_resp = client.get(
                "/fhir/CodeSystem/$extract", params={"text": "   "},
            )
            post_resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "   "}]},
            )
        for resp in (get_resp, post_resp):
            assert resp.status_code == 400, resp.text
            assert resp.headers["content-type"].startswith("application/fhir+json")
            assert resp.json()["resourceType"] == "OperationOutcome"
            assert "whitespace" in resp.json()["issue"][0]["diagnostics"]

    # -- EV-05 v0.0.13 iteration 13 (SKEPTIC) --

    def test_search_post_rejects_unknown_query_param_ev05skeptic1(self, fhir_app):
        """EV05-SKEPTIC-1: unknown query params on $search POST must 400
        (GET sibling rejects per EV05-QA-04; $closure POST precedent rejects
        per TS-19 W4) — not be silently dropped with a 200."""
        from starlette.testclient import TestClient

        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$search",
                params={"bogusParam": "1"},
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "query", "valueString": "diabetes"}]},
            )
        assert resp.status_code == 400, resp.text
        assert resp.headers["content-type"].startswith("application/fhir+json")
        assert resp.json()["resourceType"] == "OperationOutcome"
        assert "bogusParam" in resp.json()["issue"][0]["diagnostics"]

    def test_extract_post_rejects_unknown_query_param_ev05skeptic1(self, fhir_app):
        """EV05-SKEPTIC-1: unknown query params on $extract POST must 400 —
        GET↔POST parity on the SAME operation (extract_get rejects)."""
        from starlette.testclient import TestClient

        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$extract",
                params={"bogusParam": "1"},
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "diabetes"}]},
            )
        assert resp.status_code == 400, resp.text
        assert resp.json()["resourceType"] == "OperationOutcome"
        assert "bogusParam" in resp.json()["issue"][0]["diagnostics"]

    def test_search_post_rejects_unknown_body_param_ev05skeptic1(self, fhir_app):
        """EV05-SKEPTIC-1: unknown Parameters-body names on $search POST
        must 400 (TS-19 W4 $closure precedent) — a typo'd body param
        silently no-ops today while the client believes it applied."""
        from starlette.testclient import TestClient

        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$search",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "query", "valueString": "diabetes"},
                    {"name": "quer", "valueString": "typo"}]},
            )
        assert resp.status_code == 400, resp.text
        assert resp.json()["resourceType"] == "OperationOutcome"
        assert "quer" in resp.json()["issue"][0]["diagnostics"]

    def test_extract_post_rejects_unknown_body_param_ev05skeptic1(self, fhir_app):
        """EV05-SKEPTIC-1: unknown Parameters-body names on $extract POST
        must 400 — e.g. a typo'd includeNegated1 silently no-ops today."""
        from starlette.testclient import TestClient

        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "diabetes"},
                    {"name": "includeNegated1", "valueBoolean": True}]},
            )
        assert resp.status_code == 400, resp.text
        assert resp.json()["resourceType"] == "OperationOutcome"
        assert "includeNegated1" in resp.json()["issue"][0]["diagnostics"]

    def test_search_post_known_body_params_still_accepted_ev05skeptic1(self, fhir_app):
        """No-regression: every declared $search body param (incl. the
        _query alias) stays accepted after the unknown-param guard."""
        from starlette.testclient import TestClient

        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$search",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "_query", "valueString": "diabetes"},
                    {"name": "count", "valueInteger": 5},
                    {"name": "searchMode", "valueCode": "lexical"}]},
            )
        assert resp.status_code == 503, resp.text  # no index on fixture
        assert resp.json()["resourceType"] == "OperationOutcome"

    # -- EV-05 v0.0.13 iteration 15 (EXPLORER) --

    def test_extract_default_min_grade_defers_to_service_ev05explorer1(
        self, fhir_app, monkeypatch,
    ):
        """EV05-EXPLORER-1: when the client omits minGrade, $extract must
        pass min_grade=None so the SERVICE default applies (canonical-mode
        floor 'probable' per the v0.0.3 doctrine, env-overridable). The
        prior explicit DEFAULT_MIN_GRADE ('certain') default made the FHIR
        surface silently drop probable-graded concepts that the
        Python/MCP surfaces return for the identical default request —
        the QC-155/167 single-source fix was incomplete on the min-grade
        axis."""
        from starlette.testclient import TestClient

        import medterm4ds.services.extraction as extraction_module

        captured: list[dict] = []

        def _capture(text, **kwargs):
            captured.append(kwargs)
            return []

        monkeypatch.setattr(extraction_module, "extract", _capture)
        with TestClient(fhir_app) as client:
            get_resp = client.get(
                "/fhir/CodeSystem/$extract", params={"text": "diabetes"})
            post_resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "diabetes"}]},
            )
        assert get_resp.status_code == post_resp.status_code == 200
        assert len(captured) == 2
        assert all(c["min_grade"] is None for c in captured), captured

    def test_extract_explicit_min_grade_forwarded_and_garbage_400_ev05explorer1(
        self, fhir_app, monkeypatch,
    ):
        """Explicit minGrade forwards verbatim; garbage still 400s pre-NER
        (GET via Query pattern -> 422, POST via the enum loop -> 400)."""
        from starlette.testclient import TestClient

        import medterm4ds.services.extraction as extraction_module

        captured: list[dict] = []

        def _capture(text, **kwargs):
            captured.append(kwargs)
            return []

        monkeypatch.setattr(extraction_module, "extract", _capture)
        with TestClient(fhir_app) as client:
            r1 = client.get("/fhir/CodeSystem/$extract",
                            params={"text": "diabetes", "minGrade": "broader"})
            r2 = client.post("/fhir/CodeSystem/$extract", json={
                "resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "diabetes"},
                    {"name": "minGrade", "valueCode": "possible"}]})
            r3 = client.get("/fhir/CodeSystem/$extract",
                            params={"text": "diabetes", "minGrade": "nope"})
            r4 = client.post("/fhir/CodeSystem/$extract", json={
                "resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "diabetes"},
                    {"name": "minGrade", "valueCode": "nope"}]})
        assert r1.status_code == r2.status_code == 200
        assert [c["min_grade"] for c in captured] == ["broader", "possible"]
        assert r3.status_code == 422
        assert r4.status_code == 400

    def test_extract_post_known_body_params_still_accepted_ev05skeptic1(self, fhir_app):
        """No-regression: every declared $extract body param stays accepted
        after the unknown-param guard (booleans via valueBoolean)."""
        from starlette.testclient import TestClient

        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$extract",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "text", "valueString": "diabetes"},
                    {"name": "includeFamily", "valueBoolean": True},
                    {"name": "mode", "valueCode": "lexical"}]},
            )
        assert resp.status_code == 503, resp.text  # no search artifacts
        assert resp.json()["resourceType"] == "OperationOutcome"

    # -- EV-05 v0.0.13 iteration 14 (HISTORIAN) --

    @pytest.mark.parametrize("mode", ["lexical", "semantic", "hybrid", "canonical"])
    def test_search_forward_result_types_on_all_modes_ev05historian(
        self, fhir_app, monkeypatch, mode,
    ):
        """EV05-HISTORIAN contract pin (G1/QC-153 + EV-03-alias-widening
        inheritance): the FHIR $search surface forwards resultTypes to the
        service on EVERY searchMode — canonical AND the legacy modes — so
        the service-level filtering (and EV-03's alias widening inside it)
        is inherited by this surface."""
        from starlette.testclient import TestClient

        import medterm4ds.services.search as search_module

        received: list[dict] = []

        class _FakeService:
            def ensure_lexical(self):
                return True

            def ensure_semantic(self):
                return True

            def search(self, query, **kw):
                received.append(kw)
                return []

            def canonical(self, query, **kw):
                received.append(kw)
                return []

        monkeypatch.setattr(
            search_module, "get_search_service", lambda: _FakeService())
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$search",
                params={"query": "diabetes", "searchMode": mode,
                        "resultTypes": "condition,medication"},
            )
        assert resp.status_code == 200, resp.text
        assert len(received) == 1
        assert received[0]["result_types"] == ["condition", "medication"]

    def test_search_forwards_engine_for_display_canonicalization_ev05historian(
        self, fhir_app, monkeypatch,
    ):
        """EV05-HISTORIAN contract pin (QC-400/EC-18): _do_search passes
        the engine into SearchService.search so apply_preferred_display
        canonicalizes entry displays service-side (the FHIR surface must
        NOT post-process displays itself)."""
        from starlette.testclient import TestClient

        import medterm4ds.services.search as search_module

        received: list[dict] = []

        class _FakeService:
            def ensure_lexical(self):
                return True

            def ensure_semantic(self):
                return True

            def search(self, query, **kw):
                received.append(kw)
                return []

        monkeypatch.setattr(
            search_module, "get_search_service", lambda: _FakeService())
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$search",
                params={"query": "diabetes", "searchMode": "lexical"},
            )
        assert resp.status_code == 200, resp.text
        assert received[0].get("engine") is not None



# ---------------------------------------------------------------------------
# EV-06 (fhir-terminology-ops) — iterations 16-18
# ---------------------------------------------------------------------------


@pytest.fixture
def ev06_app(tmp_path):
    """Synthetic-DB FHIR app for the EV-06 classes (mirrors the
    TestFhirEndpoints.fhir_app fixture, which is class-local)."""
    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app
    db_path = tmp_path / "umls.duckdb"
    _make_fhir_db(db_path)
    settings = FhirApiSettings(
        db_path=db_path,
        memory_profile="low",
        search_index_dir=str(tmp_path / "nonexistent"),
        prepare_cache=False,
    )
    return create_fhir_app(settings)


class _Ev06Client:
    @pytest.fixture
    def fhir_app(self, ev06_app):
        return ev06_app


class TestEv06SkepticVsValidateUnknownParams(_Ev06Client):
    """EV06-SKEPTIC-1 (MEDIUM): the TS-17/U3 unknown-param rejection
    family was wired to every GET route except ValueSet/$validate-code —
    _VS_VALIDATE_KNOWN_PARAMS existed but no reject_unknown_query_params
    call consulted it, so bogusParam=1 silently 200'd on this operation
    while 400ing on every sibling's GET."""

    def test_get_unknown_query_param_400_ev06skeptic1(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$validate-code",
                params={
                    "system": "http://snomed.info/sct",
                    "code": "44054006",
                    "bogusParam": "1",
                },
            )
        assert resp.status_code == 400, resp.text
        assert resp.headers["content-type"].startswith("application/fhir+json")
        assert resp.json()["resourceType"] == "OperationOutcome"
        assert "bogusParam" in resp.json()["issue"][0]["diagnostics"]

    def test_post_unknown_query_param_400_ev06skeptic1(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/ValueSet/$validate-code",
                params={"bogusParam": "1"},
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "system", "valueUri": "http://snomed.info/sct"},
                    {"name": "code", "valueCode": "44054006"},
                ]},
            )
        assert resp.status_code == 400, resp.text
        assert resp.json()["resourceType"] == "OperationOutcome"

    def test_post_unknown_body_param_400_ev06skeptic1(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/ValueSet/$validate-code",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "system", "valueUri": "http://snomed.info/sct"},
                    {"name": "code", "valueCode": "44054006"},
                    {"name": "zzz", "valueString": "x"},
                ]},
            )
        assert resp.status_code == 400, resp.text
        assert "zzz" in resp.json()["issue"][0]["diagnostics"]

    def test_get_known_params_still_accepted_ev06skeptic1(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$validate-code",
                params={
                    "system": "http://snomed.info/sct",
                    "code": "44054006",
                    # declared-but-unimplemented params stay accepted on the
                    # VS surface (pinned intended — vs05 s10/s20 precedent)
                    "version": "2024-09",
                    "abstract": "true",
                },
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["resourceType"] == "Parameters"

    def test_post_known_body_params_still_accepted_ev06skeptic1(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/ValueSet/$validate-code",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "system", "valueUri": "http://snomed.info/sct"},
                    {"name": "code", "valueCode": "44054006"},
                    {"name": "display", "valueString": "Type 2 diabetes mellitus"},
                ]},
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["resourceType"] == "Parameters"


class TestEv10ExplorerVsValidateValuesetParam(_Ev06Client):
    """EV10-EXPLORER-1 (MEDIUM): the EV06-SKEPTIC-1 body-name check
    on ValueSet/$validate-code rejected ``valueSet`` — a spec-listed
    R4 In parameter (0..1 ValueSet, sent as parameter[].resource)
    that _VS_VALIDATE_KNOWN_PARAMS omitted. A spec-conformant client
    posting an inline ValueSet got a 400 for a valid request. The
    param is now in the known set (declared-but-unimplemented, like
    version/abstract: membership stays the bare existence check per
    the NOT A BUG registry). Regression pin: conformance
    test_ts09_vs_validate_membership_20261006.py::test_v12."""

    def test_post_body_valueset_resource_accepted_ev10explorer1(
        self, fhir_app,
    ):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/ValueSet/$validate-code",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "system", "valueUri": "http://snomed.info/sct"},
                    {"name": "code", "valueCode": "44054006"},
                    {"name": "valueSet", "resource": {
                        "resourceType": "ValueSet",
                        "url": "http://example.org/vs",
                        "compose": {"include": [{
                            "system": "http://snomed.info/sct",
                            "concept": [{"code": "44054006"}],
                        }]},
                    }},
                ]},
            )
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("application/fhir+json")
        assert resp.json()["resourceType"] == "Parameters"
        result = next(
            (p.get("valueBoolean")
             for p in resp.json()["parameter"]
             if p.get("name") == "result"),
            None,
        )
        assert result is True

    def test_valueset_in_known_params_registry_ev10explorer1(self):
        from medterm4ds.apps.fhir_api import _VS_VALIDATE_KNOWN_PARAMS

        assert "valueSet" in _VS_VALIDATE_KNOWN_PARAMS


class TestEv06SkepticLookupDateValidation(_Ev06Client):
    """EV06-SKEPTIC-2 (LOW): date shape-validation parity — the
    validate_fhir_date helper (EB/H4 family) was wired to
    CodeSystem/$validate-code and $expand but never to the $lookup
    sibling; garbage dates silently 200'd on $lookup while 400ing on
    the siblings."""

    def test_get_bogus_date_400_ev06skeptic2(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$lookup",
                params={
                    "system": "http://snomed.info/sct",
                    "code": "44054006",
                    "date": "not-a-date",
                },
            )
        assert resp.status_code == 400, resp.text
        assert "date" in resp.json()["issue"][0]["diagnostics"]

    def test_post_bogus_body_date_400_ev06skeptic2(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.post(
                "/fhir/CodeSystem/$lookup",
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "system", "valueUri": "http://snomed.info/sct"},
                    {"name": "code", "valueCode": "44054006"},
                    {"name": "date", "valueDateTime": "not-a-date"},
                ]},
            )
        assert resp.status_code == 400, resp.text

    def test_valid_date_still_accepted_ev06skeptic2(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            for date in ("2026", "2026-11", "2026-11-15",
                         "2026-11-15T10:00:00Z"):
                resp = client.get(
                    "/fhir/CodeSystem/$lookup",
                    params={
                        "system": "http://snomed.info/sct",
                        "code": "44054006",
                        "date": date,
                    },
                )
                assert resp.status_code == 200, (date, resp.text)


class TestEv06SkepticHostileMatrixHeld(_Ev06Client):
    """EV-06 SKEPTIC held behaviors — hostile inputs that must never 5xx
    or emit a non-FHIR body (no bugs found; pins the lens matrix)."""

    def test_empty_codes_rejected_not_wrong_answer_ev06(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            for raw in ("", " ", "   "):
                resp = client.get(
                    "/fhir/CodeSystem/$lookup",
                    params={
                        "system": "http://snomed.info/sct",
                        "code": raw,
                    },
                )
                assert resp.status_code in (400, 422), (raw, resp.status_code)

    def test_oversized_code_no_5xx_ev06(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$lookup",
                params={
                    "system": "http://snomed.info/sct",
                    "code": "A" * 5000,
                },
            )
        assert resp.status_code < 500
        assert resp.headers["content-type"].startswith("application/fhir+json")

    @pytest.mark.parametrize("url,expected", [
        ("http://snomed.info/sct?fhir_vs", 200),
        ("http://snomed.info/sct/44054006?fhir_vs=isa", 200),
        ("http://snomed.info/sct?fhir_vs=isa/44054006", 200),
        ("http://snomed.info/sct?fhir_vs=ISA/44054006", 200),  # case-normalized (VS-04 QA-060)
        ("http://snomed.info/sct?fhir_vs=refset/447562003", 400),  # explicit unimplemented (QA-062)
        ("http://snomed.info/sct?fhir_vs=BOGUS", 400),  # unknown value (QA-060)
        ("http://snomed.info:80/sct?fhir_vs", 400),  # explicit port (CF-EXPLORER-VS04-01 deferred)
        ("HTTP://snomed.info/sct?fhir_vs", 200),  # scheme normalized
        ("http://unknown.example/vs", 400),  # unknown implicit system
        ("http://loinc.org/vs", 200),  # known-but-empty source carries extension
    ])
    def test_hostile_expand_url_matrix_ev06(self, fhir_app, url, expected):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand", params={"url": url},
            )
        assert resp.status_code == expected, (url, resp.text[:200])
        assert resp.headers["content-type"].startswith("application/fhir+json")

    def test_hostile_compose_bodies_no_5xx_ev06(self, fhir_app):
        from starlette.testclient import TestClient
        hostile = [
            {"resourceType": "ValueSet", "compose": "string"},
            {"resourceType": "ValueSet", "compose": {"include": "string"}},
            {"resourceType": "ValueSet", "compose": {"include": 42}},
            {"resourceType": "ValueSet",
             "compose": {"include": [42, None, "x", {"system": "http://snomed.info/sct"}]}},
            {"resourceType": "ValueSet",
             "compose": {"include": [{"system": "http://snomed.info/sct", "concept": 42}]}},
            {"resourceType": "ValueSet",
             "compose": {"include": [{"system": "http://snomed.info/sct", "filter": 42}]}},
            {"resourceType": "ValueSet", "compose": {"exclude": 42}},
            {"resourceType": "ValueSet", "compose": {"exclude": [{"concept": 42}]}},
            {"resourceType": "ValueSet",
             "compose": {"exclude": [{"system": "http://snomed.info/sct", "filter": 42}]}},
        ]
        with TestClient(fhir_app) as client:
            for body in hostile:
                resp = client.post("/fhir/ValueSet/$expand", json=body)
                assert resp.status_code < 500, body
                assert resp.headers["content-type"].startswith(
                    "application/fhir+json")

    @pytest.mark.parametrize("count,offset", [
        (0, 0), (-1, 0), (1001, 0), (20, -1),
    ])
    def test_expand_count_offset_bounds_422_ev06(self, fhir_app, count, offset):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ValueSet/$expand",
                params={
                    "url": "http://snomed.info/sct/vs",
                    "count": count,
                    "offset": offset,
                },
            )
        assert resp.status_code == 422, resp.text[:150]
        assert resp.json()["resourceType"] == "OperationOutcome"


class _Ev06HistorianFixture:
    """HISTORIAN fixture: base DB + LNC rows incl. MTHU surrogates."""

    @pytest.fixture
    def fhir_app(self, tmp_path, monkeypatch):
        from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app
        db_path = tmp_path / "umls.duckdb"
        _make_fhir_db(db_path)
        con = duckdb.connect(str(db_path))
        con.executemany("INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)", [
            ("LP12345-6", "LC", "Fasting glucose", "ALP123", "N", "LNC", "C_LP"),
            ("MTHU000001", "CN", "MTH surrogate one", "AMTHU1", "N", "LNC", "C_M1"),
            ("MTHU000002", "CN", "MTH surrogate two", "AMTHU2", "N", "LNC", "C_M2"),
        ])
        con.close()
        # H7: synthesized patient-friendly artifact with a RAW SAB label
        pf_dir = tmp_path / "fhir4px"
        pf_dir.mkdir()
        (pf_dir / "patient_friendly_snomedct_us.json").write_text(
            json.dumps({
                "44054006": {
                    "name": "type 2 diabetes",
                    "match_type": "exact",
                    "canonical_code": "E11",
                    "canonical_system": "icd10",
                },
            }),
        )
        monkeypatch.setenv("MEDTERM4DS_FHIR4PX_BASELINE", str(pf_dir))
        settings = FhirApiSettings(
            db_path=db_path,
            memory_profile="low",
            search_index_dir=str(tmp_path / "nonexistent"),
            prepare_cache=False,
        )
        return create_fhir_app(settings)


def _ev06_param(body, name):
    for p in body.get("parameter", []):
        if p.get("name") == name:
            return p
    return None


def _ev06_out(body, name, key):
    p = _ev06_param(body, name)
    return p.get(key) if p else None


class TestEv06HistorianCanonicalDisplayAgreement(_Ev06HistorianFixture):
    """EV-06 HISTORIAN family pin: canonical-DISPLAY cross-operation
    agreement ($lookup ↔ $validate-code ↔ $expand contains) — the
    canonical-DISPLAY META-PATTERN (count=5 PROMOTED) must survive the
    EV-01..05 service-layer changes beneath the FHIR ops."""

    @pytest.mark.parametrize("system,code", [
        ("http://snomed.info/sct", "44054006"),
        ("http://snomed.info/sct", "73211009"),
        ("http://hl7.org/fhir/sid/icd-10-cm", "E11"),
        ("http://www.nlm.nih.gov/research/umls/rxnorm", "860975"),
    ])
    def test_lookup_and_validate_agree_on_display_ev06h1(
            self, fhir_app, system, code):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            lookup = client.get("/fhir/CodeSystem/$lookup",
                                params={"system": system, "code": code})
            validate = client.get("/fhir/CodeSystem/$validate-code",
                                  params={"system": system, "code": code})
        assert lookup.status_code == validate.status_code == 200
        d1 = _ev06_out(lookup.json(), "display", "valueString")
        d2 = _ev06_out(validate.json(), "display", "valueString")
        assert d1 == d2
        assert d1  # never empty

    def test_expand_contains_display_agrees_with_lookup_ev06h1(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            expand = client.get(
                "/fhir/ValueSet/$expand",
                params={"url": "http://snomed.info/sct/vs", "count": 1000})
            lookup = client.get(
                "/fhir/CodeSystem/$lookup",
                params={"system": "http://snomed.info/sct", "code": "44054006"})
        contains = {e["code"]: e["display"]
                    for e in expand.json()["expansion"]["contains"]}
        assert (contains["44054006"]
                == _ev06_out(lookup.json(), "display", "valueString"))


class TestEv06HistorianCanonicalSystemPrecedence(_Ev06HistorianFixture):
    """EV-06 HISTORIAN family pin: client-input-as-canonical drift —
    Out `system` must be the canonical URI under every alias input
    (QA-047/QA-051/CR-011 family)."""

    @pytest.mark.parametrize("alias", [
        "urn:oid:2.16.840.1.113883.6.96",
        "http://snomed.info/sct/",
        "HTTP://snomed.info/sct",
    ])
    def test_out_system_canonical_on_alias_input_ev06h2(
            self, fhir_app, alias):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            for path in ("/fhir/CodeSystem/$lookup",
                         "/fhir/CodeSystem/$validate-code"):
                resp = client.get(path, params={
                    "system": alias, "code": "44054006"})
                assert resp.status_code == 200, resp.text
                assert _ev06_out(resp.json(), "system", "valueUri") == (
                    "http://snomed.info/sct")


class TestEv06HistorianDisplayMismatchFormat(_Ev06HistorianFixture):
    """EV-06 HISTORIAN family pin: display-mismatch enforcement message
    format on BOTH $validate-code surfaces (QA-048/QA-069 — spec example
    byte-exact: wrong value in message, canonical in separate display)."""

    @pytest.mark.parametrize("path", [
        "/fhir/CodeSystem/$validate-code",
        "/fhir/ValueSet/$validate-code",
    ])
    def test_mismatch_message_byte_exact_ev06h3(self, fhir_app, path):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(path, params={
                "system": "http://snomed.info/sct",
                "code": "44054006",
                "display": "totally wrong display",
            })
        body = resp.json()
        assert _ev06_out(body, "result", "valueBoolean") is False
        assert _ev06_out(body, "message", "valueString") == (
            'The display "totally wrong display" is incorrect')
        assert _ev06_out(body, "display", "valueString") == (
            "Type 2 diabetes mellitus")


class TestEv06HistorianBatchParity(_Ev06HistorianFixture):
    """EV-06 HISTORIAN family pin: batch dispatcher parity with direct
    routes — byte-exact clinical content across all 6 terminology ops in
    ONE heterogeneous batch (TS-04 + CM-02 EXPLORER family)."""

    def test_heterogeneous_batch_byte_exact_parity_ev06h4(self, fhir_app):
        from starlette.testclient import TestClient
        sct = "http://snomed.info/sct"
        icd = "http://hl7.org/fhir/sid/icd-10-cm"
        ops = [
            ("CodeSystem/$lookup", f"system={sct}&code=44054006"),
            ("CodeSystem/$validate-code", f"system={sct}&code=44054006"),
            ("ValueSet/$validate-code", f"system={sct}&code=44054006"),
            ("CodeSystem/$subsumes",
             f"system={sct}&codeA=44054006&codeB=73211009"),
            ("ConceptMap/$translate",
             f"system={sct}&code=44054006&targetsystem={icd}"),
            ("ValueSet/$expand", f"url={sct}/vs&count=50"),
        ]
        entries = [{"request": {"method": "GET", "url": f"{path}?{q}"}}
                   for path, q in ops]
        # $closure is POST-only on BOTH surfaces (GET batch entry 404s,
        # mirroring the direct route) — include it via a POST entry.
        entries.append({
            "request": {"method": "POST", "url": "CodeSystem/$closure?name=ev06h4"},
            "resource": {"resourceType": "Parameters", "parameter": [
                {"name": "name", "valueString": "ev06h4"},
            ]},
        })
        with TestClient(fhir_app) as client:
            batch = client.post("/fhir", json={
                "resourceType": "Bundle", "type": "batch", "entry": entries})
            assert batch.status_code == 200, batch.text[:300]
            resp_entries = batch.json()["entry"]
            assert len(resp_entries) == len(ops) + 1
            for (path, q), entry in zip(ops, resp_entries, strict=False):
                direct = client.get(f"/fhir/{path}", params=dict(
                    kv.split("=", 1) for kv in q.split("&")))
                assert entry["response"]["status"] == "200", entry
                # expansion.timestamp is server wall-clock at build time
                # (FHIR-mandated per-expansion field) — the batch entry
                # and the direct call can straddle a second boundary.
                # Byte-parity holds for every other field. (QC-10 rerun
                # methodology note, 2026-11-21; flake seen on CI duckdb
                # 2.0.0 leg run 44873179334.)
                def _strip_ts(payload):
                    exp = payload.get("expansion")
                    if isinstance(exp, dict):
                        exp = {k: v for k, v in exp.items()
                               if k != "timestamp"}
                    return {**payload, "expansion": exp}
                assert _strip_ts(entry["resource"]) == _strip_ts(direct.json()), path
            # $closure POST parity (direct POST vs batch POST)
            direct_closure = client.post(
                "/fhir/CodeSystem/$closure",
                params={"name": "ev06h4"},
                json={"resourceType": "Parameters", "parameter": [
                    {"name": "name", "valueString": "ev06h4"},
                ]})
            closure_entry = resp_entries[-1]
            assert closure_entry["response"]["status"] == "200", closure_entry
            assert closure_entry["resource"] == direct_closure.json()

    def test_mixed_batch_expand_all_modes_ev06h4(self, fhir_app):
        from starlette.testclient import TestClient
        sct = "http://snomed.info/sct"
        urls = [f"{sct}/vs", f"{sct}/73211009?fhir_vs=isa"]
        entries = [{"request": {"method": "GET",
                                "url": f"ValueSet/$expand?url={u}&count=50"}}
                   for u in urls]
        with TestClient(fhir_app) as client:
            batch = client.post("/fhir", json={
                "resourceType": "Bundle", "type": "batch", "entry": entries})
            assert batch.status_code == 200
            for u, entry in zip(urls, batch.json()["entry"], strict=True):
                direct = client.get("/fhir/ValueSet/$expand",
                                    params={"url": u, "count": 50})
                b = entry["resource"]
                d = direct.json()
                b["expansion"].pop("timestamp", None)
                d["expansion"].pop("timestamp", None)
                assert b == d, u


class TestEv06HistorianMthuFiltering(_Ev06HistorianFixture):
    """EV-06 HISTORIAN family pin: MTHU surrogate codes must never leak
    into http://loinc.org expansions (QC-296) — both the direct inline
    site and the batch site."""

    def test_loinc_expansion_filters_mthu_direct_and_batch_ev06h5(
            self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            direct = client.get("/fhir/ValueSet/$expand",
                                params={"url": "http://loinc.org/vs",
                                        "count": 1000})
            batch = client.post("/fhir", json={
                "resourceType": "Bundle", "type": "batch",
                "entry": [{"request": {
                    "method": "GET",
                    "url": "ValueSet/$expand?url=http://loinc.org/vs&count=1000",
                }}],
            })
        for body in (direct.json(),
                     batch.json()["entry"][0]["resource"]):
            codes = [e["code"] for e in body["expansion"]["contains"]]
            assert "LP12345-6" in codes
            assert not any(c.startswith("MTHU") for c in codes), codes


class TestEv06HistorianEquivalenceEnum(_Ev06HistorianFixture):
    """EV-06 HISTORIAN family pin: _INTERNAL_REL_TO_FHIR_EQUIVALENCE
    values ⊆ FHIR R4 10-value closed set (CF-HISTORIAN-VS01-01 was fixed
    — subsumedby→specializes, not-relatedto gone; keep it fixed)."""

    def test_internal_rel_map_subset_of_r4_closed_set_ev06h6(self):
        from medterm4ds.engines.fhir.responses import (
            _INTERNAL_REL_TO_FHIR_EQUIVALENCE,
        )
        r4 = {
            "relatedto", "equivalent", "equal", "wider", "subsumes",
            "narrower", "specializes", "inexact", "unmatched", "disjoint",
        }
        bad = {k: v for k, v in _INTERNAL_REL_TO_FHIR_EQUIVALENCE.items()
               if v not in r4}
        assert not bad, bad

    def test_translate_emitted_equivalence_in_r4_enum_ev06h6(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "system": "http://snomed.info/sct",
                    "code": "44054006",
                    "targetsystem": "http://hl7.org/fhir/sid/icd-10-cm",
                })
        r4 = {
            "relatedto", "equivalent", "equal", "wider", "subsumes",
            "narrower", "specializes", "inexact", "unmatched", "disjoint",
        }
        for m in [p for p in resp.json()["parameter"] if p["name"] == "match"]:
            for part in m.get("part", []):
                if part["name"] == "equivalence":
                    assert part["valueCode"] in r4, part


class TestEv06HistorianPatientFriendlyLookup(_Ev06HistorianFixture):
    """EV-06 HISTORIAN family pin: $lookup custom properties from the
    patient-friendly artifacts — canonical-system translated from the raw
    SAB label via sab_label_to_fhir_uri (QA-043/QA-044), canonical-code
    preserved, name + match-type surfaced (the EV04-HISTORIAN-1 service
    fix feeds these artifacts upstream)."""

    @staticmethod
    def _props(body):
        props = {}
        for p in body.get("parameter", []):
            if p["name"] == "property":
                parts = p.get("part", [])
                it = iter(parts)
                for a, b in zip(it, it, strict=False):
                    if a["name"] == "code":
                        props[a.get("valueCode")] = (
                            b.get("valueString") or b.get("valueCode")
                            or b.get("valueUri"))
        return props

    def test_lookup_custom_properties_ev06h7(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get(
                "/fhir/CodeSystem/$lookup",
                params={"system": "http://snomed.info/sct",
                        "code": "44054006"})
        assert resp.status_code == 200, resp.text
        props = self._props(resp.json())
        assert props.get("patient-friendly") == "type 2 diabetes"
        assert props.get("match-type") == "exact"
        assert props.get("canonical-code") == "E11"
        # raw SAB label 'icd10' MUST be translated to the FHIR canonical URI
        assert props.get("canonical-system") == (
            "http://hl7.org/fhir/sid/icd-10-cm")


class TestEv06ExplorerVsUrlScoping(_Ev06Client):
    """EV-06 EXPLORER: canonical-release ValueSet urls (VAL-VAX-* ids,
    medterm4ds canonical URL forms) must 400 loudly on BOTH $validate-code
    and $expand — never a silent unscoped TRUE (the V1 gate). The isa
    form DOES scope membership."""

    @pytest.mark.parametrize("url", [
        "VAL-VAX-CVX-88",
        "http://medterm4ds.org/fhir/ValueSet/VAL-VAX-CVX-88",
        "http://example.org/ValueSet/flu",
    ])
    def test_unresolvable_vs_url_400_both_ops_ev06e1(self, fhir_app, url):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            v = client.get("/fhir/ValueSet/$validate-code", params={
                "url": url, "system": "http://snomed.info/sct",
                "code": "44054006"})
            e = client.get("/fhir/ValueSet/$expand", params={"url": url})
        assert v.status_code == 400, v.text
        assert v.json()["resourceType"] == "OperationOutcome"
        assert e.status_code == 400, e.text

    def test_isa_url_scopes_membership_ev06e1(self, fhir_app):
        from starlette.testclient import TestClient
        isa = "http://snomed.info/sct/73211009?fhir_vs=isa"
        with TestClient(fhir_app) as client:
            root = client.get("/fhir/ValueSet/$validate-code", params={
                "url": isa, "system": "http://snomed.info/sct",
                "code": "73211009"})
            out_of_set = client.get("/fhir/ValueSet/$validate-code", params={
                "url": isa,
                "system": "http://www.nlm.nih.gov/research/umls/rxnorm",
                "code": "860975"})
        assert _ev06_out(root.json(), "result", "valueBoolean") is True
        assert _ev06_out(out_of_set.json(), "result", "valueBoolean") is False


class TestEv06ExplorerTranslateTargetAliases(_Ev06Client):
    """EV-06 EXPLORER: $translate targetsystem aliases — oid, trailing
    slash, uppercase scheme, and the camelCase spec name all resolve;
    the Out target Coding.system is always the canonical URI."""

    @pytest.mark.parametrize("alias", [
        "urn:oid:2.16.840.1.113883.6.90",
        "http://hl7.org/fhir/sid/icd-10-cm/",
        "HTTP://hl7.org/fhir/sid/icd-10-cm",
    ])
    def test_targetsystem_alias_canonical_out_ev06e2(self, fhir_app, alias):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get("/fhir/ConceptMap/$translate", params={
                "system": "http://snomed.info/sct", "code": "44054006",
                "targetsystem": alias})
        assert resp.status_code == 200, resp.text
        for m in [p for p in resp.json()["parameter"]
                  if p["name"] == "match"]:
            for part in m.get("part", []):
                if part["name"] == "concept":
                    assert part["valueCoding"]["system"] == (
                        "http://hl7.org/fhir/sid/icd-10-cm")

    def test_targetsystem_camel_case_accepted_ev06e2(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            resp = client.get("/fhir/ConceptMap/$translate", params={
                "system": "http://snomed.info/sct", "code": "44054006",
                "targetSystem": "http://hl7.org/fhir/sid/icd-10-cm"})
        assert resp.status_code == 200, resp.text


class TestEv06ExplorerClosureMixedSystemSequence(_Ev06Client):
    """EV-06 EXPLORER: $closure init → add(mixed-system + same-digit
    codes in two systems) → re-add no-op → init-reset sequence on the
    synthetic fixture (which carries 44054006 in BOTH SNOMED and
    ICD-10-CM — the QC-266 same-digit collision shape)."""

    @staticmethod
    def _closure_body(name, concepts=()):
        params = [{"name": "name", "valueString": name}]
        for sysu, code in concepts:
            params.append({"name": "concept",
                           "valueCoding": {"system": sysu, "code": code}})
        return {"resourceType": "Parameters", "parameter": params}

    def test_init_add_readd_reset_sequence_ev06e3(self, fhir_app):
        from starlette.testclient import TestClient
        nm = "ev06e3"
        concepts = [
            ("http://snomed.info/sct", "73211009"),
            ("http://snomed.info/sct", "44054006"),
            ("http://hl7.org/fhir/sid/icd-10-cm", "E11"),
            ("http://hl7.org/fhir/sid/icd-10-cm", "44054006"),  # same digits
        ]
        with TestClient(fhir_app) as client:
            r1 = client.post("/fhir/CodeSystem/$closure",
                             json=self._closure_body(nm))
            assert r1.status_code == 200, r1.text
            h1 = _ev06_out(r1.json(), "return", "valueString")

            r2 = client.post("/fhir/CodeSystem/$closure",
                             json=self._closure_body(nm, concepts))
            assert r2.status_code == 200, r2.text
            h2 = _ev06_out(r2.json(), "return", "valueString")
            assert h2 != h1  # add changed state

            r3 = client.post("/fhir/CodeSystem/$closure",
                             json=self._closure_body(nm, concepts))
            h3 = _ev06_out(r3.json(), "return", "valueString")
            assert h3 == h2  # re-add is a no-op (QC-278)
            ret_pairs = {
                (p["valueCoding"]["system"], p["valueCoding"]["code"])
                for p in r3.json()["parameter"] if p["name"] == "concept"
            }
            # same-digit codes keyed per system — 4 distinct entries
            assert ("http://snomed.info/sct", "44054006") in ret_pairs
            assert ("http://hl7.org/fhir/sid/icd-10-cm", "44054006") in ret_pairs
            assert len(ret_pairs) == 4

            r4 = client.post("/fhir/CodeSystem/$closure",
                             json=self._closure_body(nm))
            h4 = _ev06_out(r4.json(), "return", "valueString")
            assert h4 == h1  # init resets state
            assert not [p for p in r4.json()["parameter"]
                        if p["name"] == "concept"]


class TestEv06ExplorerOffsetWalkDeterminism(_Ev06Client):
    """EV-06 EXPLORER: deep pagination on implicit value sets — pages
    are ORDER BY CODE deterministic, disjoint, globally sorted, and
    repeatable (QC-291/293 + EC-10 offset paging)."""

    def test_offset_walk_disjoint_sorted_repeatable_ev06e6(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            def codes(offset):
                r = client.get("/fhir/ValueSet/$expand", params={
                    "url": "http://snomed.info/sct/vs",
                    "count": 1, "offset": offset})
                return [e["code"] for e in
                        r.json()["expansion"].get("contains", [])]

            p0, p1, p2 = codes(0), codes(1), codes(2)
            assert p0 and p1  # fixture has 2 active SNOMED codes
            assert p2 == []   # past the end → empty page (no contains)
            all_codes = p0 + p1 + p2
            assert len(set(all_codes)) == len(all_codes)  # disjoint
            assert all_codes == sorted(all_codes)  # globally ordered
            assert codes(0) == p0  # deterministic repeat


class TestEv06ExplorerExpandFilterPreferredDisplay(_Ev06Client):
    """EV-06 EXPLORER: $expand filter-mode contains[].display is the
    engine preferred term (QC-258), not the matched synonym — the
    fixture seeds a prefix-matching SYNONYM that outranks the PT in
    search_names ranking."""

    def test_filter_display_is_preferred_term_ev06e4(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            r = client.get("/fhir/ValueSet/$expand",
                           params={"filter": "diabetes", "count": 20})
            lookup = client.get("/fhir/CodeSystem/$lookup", params={
                "system": "http://snomed.info/sct", "code": "44054006"})
        contains = {e["code"]: e["display"]
                    for e in r.json()["expansion"]["contains"]}
        assert contains["44054006"] == _ev06_out(
            lookup.json(), "display", "valueString")
        assert contains["44054006"] == "Type 2 diabetes mellitus"


def _cr001_lookup_body():
    return {"resourceType": "Parameters", "parameter": [
        {"name": "system", "valueUri": "http://snomed.info/sct"},
        {"name": "code", "valueCode": "44054006"},
    ]}


def _cr001_subsumes_body():
    return {"resourceType": "Parameters", "parameter": [
        {"name": "system", "valueUri": "http://snomed.info/sct"},
        {"name": "codeA", "valueCode": "73211009"},
        {"name": "codeB", "valueCode": "44054006"},
    ]}


def _cr001_expand_body():
    return {"resourceType": "Parameters", "parameter": [
        {"name": "url",
         "valueUri": "http://snomed.info/sct/73211009?fhir_vs=isa"},
    ]}



class TestCr001PostSiblingUnknownParamGuards(_Ev06Client):
    """CR-001 (v0.0.13 code review, MEDIUM): the EV-05/EV-06 unknown-param
    guards (query side + Parameters body-name side) were wired into
    $search/$extract/VS-$validate-code POST but NOT the 4 POST siblings:
    CodeSystem $lookup, CodeSystem $validate-code, $subsumes, $expand —
    the TS-45 FA4/FA5 carry-forward. Each op pins: unknown query param →
    400 OperationOutcome naming the param with the FHIR Content-Type;
    unknown body name → 400; a spec-conformant request still 200s."""

    SNOMED = "http://snomed.info/sct"
    T2DM = "44054006"
    DM = "73211009"
    DM_ISA = f"{SNOMED}/{DM}?fhir_vs=isa"

    def _lookup_body(self):
        return {"resourceType": "Parameters", "parameter": [
            {"name": "system", "valueUri": self.SNOMED},
            {"name": "code", "valueCode": self.T2DM},
        ]}

    def _validate_body(self):
        return self._lookup_body()

    def _subsumes_body(self):
        return {"resourceType": "Parameters", "parameter": [
            {"name": "system", "valueUri": self.SNOMED},
            {"name": "codeA", "valueCode": self.DM},
            {"name": "codeB", "valueCode": self.T2DM},
        ]}

    def _expand_body(self):
        return {"resourceType": "Parameters", "parameter": [
            {"name": "url", "valueUri": self.DM_ISA},
        ]}

    # -- unknown QUERY param on POST -> 400 (FA5 flip shape) --

    @pytest.mark.parametrize("path,body", [
        ("/fhir/CodeSystem/$lookup", _cr001_lookup_body()),
        ("/fhir/CodeSystem/$validate-code", _cr001_lookup_body()),
        ("/fhir/CodeSystem/$subsumes", _cr001_subsumes_body()),
        ("/fhir/ValueSet/$expand", _cr001_expand_body()),
    ], ids=["lookup", "cs-validate", "subsumes", "expand"])
    def test_unknown_query_param_400_cr001(self, fhir_app, path, body):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            r = client.post(path, params={"bogusParam": "1"}, json=body)
        assert r.status_code == 400, r.text
        assert r.headers["content-type"].startswith("application/fhir+json")
        assert r.json()["resourceType"] == "OperationOutcome"
        assert "bogusParam" in r.json()["issue"][0]["diagnostics"]

    # -- unknown Parameters BODY name on POST -> 400 (FA4 flip shape) --

    @pytest.mark.parametrize("path,body", [
        ("/fhir/CodeSystem/$lookup", _cr001_lookup_body()),
        ("/fhir/CodeSystem/$validate-code", _cr001_lookup_body()),
        ("/fhir/CodeSystem/$subsumes", _cr001_subsumes_body()),
        ("/fhir/ValueSet/$expand", _cr001_expand_body()),
    ], ids=["lookup", "cs-validate", "subsumes", "expand"])
    def test_unknown_body_name_400_cr001(self, fhir_app, path, body):
        from starlette.testclient import TestClient
        body["parameter"].append({"name": "zzz", "valueString": "x"})
        with TestClient(fhir_app) as client:
            r = client.post(path, json=body)
        assert r.status_code == 400, r.text
        assert r.headers["content-type"].startswith("application/fhir+json")
        assert r.json()["resourceType"] == "OperationOutcome"
        assert "zzz" in r.json()["issue"][0]["diagnostics"]

    # -- spec-listed-but-unsupported query params -> 400 (GET twin parity) --

    @pytest.mark.parametrize("path,params,body", [
        ("/fhir/CodeSystem/$lookup", {"version": "9.9"}, _cr001_lookup_body()),
        ("/fhir/CodeSystem/$lookup",
         {"systemVersion": "9.9"}, _cr001_lookup_body()),
        ("/fhir/ValueSet/$expand",
         {"includeDesignations": "true"}, _cr001_expand_body()),
    ], ids=["lookup-version", "lookup-systemversion",
            "expand-includedesignations"])
    def test_unsupported_query_param_400_cr001(self, fhir_app, path, params, body):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            r = client.post(path, params=params, json=body)
        assert r.status_code == 400, r.text
        assert r.json()["resourceType"] == "OperationOutcome"

    # -- spec-conformant requests still 200 --

    def test_conformant_lookup_post_200_cr001(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            r = client.post(
                "/fhir/CodeSystem/$lookup", json=self._lookup_body())
        assert r.status_code == 200, r.text
        assert r.json()["resourceType"] == "Parameters"

    def test_conformant_cs_validate_post_200_cr001(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            r = client.post(
                "/fhir/CodeSystem/$validate-code",
                json=self._validate_body())
        assert r.status_code == 200, r.text
        assert r.json()["resourceType"] == "Parameters"

    def test_conformant_subsumes_post_200_cr001(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            r = client.post(
                "/fhir/CodeSystem/$subsumes", json=self._subsumes_body())
        assert r.status_code == 200, r.text
        assert r.json()["resourceType"] == "Parameters"

    def test_conformant_expand_post_200_cr001(self, fhir_app):
        from starlette.testclient import TestClient
        with TestClient(fhir_app) as client:
            r = client.post(
                "/fhir/ValueSet/$expand", json=self._expand_body())
        assert r.status_code == 200, r.text
        assert r.json()["resourceType"] == "ValueSet"

    def test_expand_inline_valueset_unknown_coparam_400_cr001(self, fhir_app):
        """The Parameters-with-valueSet branch must also reject unknown
        co-located body names (the guard is not tail-branch-only)."""
        from starlette.testclient import TestClient
        body = {"resourceType": "Parameters", "parameter": [
            {"name": "valueSet", "resource": {
                "resourceType": "ValueSet",
                "compose": {"include": [{"concept": [
                    {"code": self.T2DM, "display": "Type 2 diabetes"}]}]}},
            },
            {"name": "zzz", "valueString": "x"},
        ]}
        with TestClient(fhir_app) as client:
            r = client.post("/fhir/ValueSet/$expand", json=body)
        assert r.status_code == 400, r.text
        assert "zzz" in r.json()["issue"][0]["diagnostics"]


# ---------------------------------------------------------------------------
# Associations ConceptMap ($translate, FDD .temp/associations_translate_fdd.md)
# ---------------------------------------------------------------------------

_ASSOC_URL = "urn:medterm4ds:associations-conceptmap"
_ASSOC_REL = "2099.01.01.9"

_ASSOC_GRAPH = {
    "format": "fhir4px_associations_v1.4",
    "version": "2099-01-01.0000",
    "by_cid": {
        "VAL-COND-SNOMED-88594005": "herpes simplex infection",
        "VAL-MED-RXNORM-2034": "acyclovir",
        "VAL-LAB-LOINC-24321-2": "Basic Metabolic Panel (2000)",
        "VAL-LAB-LOINC-LP14355-9": "Creatinine",
        "VAL-COND-SNOMED-33839006": "herpes simplex keratitis",
        "VAL-MED-RXNORM-2035": "valacyclovir",
        "VAL-PROC-CPT-99213": "office visit",
        "VAL-COND-ICD10CM-A00-A09": "intestinal infections",
    },
    "by_name": {
        "herpes simplex infection": "VAL-COND-SNOMED-88594005",
        "acyclovir": "VAL-MED-RXNORM-2034",
    },
    "concepts": {
        "herpes simplex infection": {
            "name": "herpes simplex infection",
            "buckets": {
                "lab": [
                    {"cid": "VAL-LAB-LOINC-24321-2", "name": "Basic Metabolic Panel (2000)", "provenance": "monitoring_recommendation", "distance": 1},
                    {"cid": "VAL-LAB-LOINC-LP14355-9", "name": "Creatinine", "provenance": "monitoring_recommendation", "distance": 0},
                ],
                "condition": [
                    {"cid": "VAL-COND-SNOMED-33839006", "name": "herpes simplex keratitis", "provenance": "disease_context", "distance": 0},
                    {"cid": "VAL-COND-ICD10CM-A00-A09", "name": "intestinal infections", "provenance": "comorbidity_section", "distance": 1},
                ],
                "medication": [
                    {"cid": "VAL-MED-RXNORM-2035", "name": "valacyclovir", "provenance": "direct_indication", "distance": 0},
                ],
            },
        },
        "acyclovir": {
            "name": "acyclovir",
            "buckets": {
                "lab": [
                    {"cid": "VAL-LAB-LOINC-24321-2", "name": "Basic Metabolic Panel (2000)", "provenance": "panel_cooccurrence", "distance": 0},
                ],
                "procedure": [
                    {"cid": "VAL-PROC-CPT-99213", "name": "office visit", "provenance": "dosage_section", "distance": None},
                ],
            },
        },
    },
}


def _make_assoc_release(base: Path, rel: str = _ASSOC_REL) -> Path:
    import gzip

    base = base / "associations" / rel
    gdir = base / "graph" / rel
    gdir.mkdir(parents=True, exist_ok=True)
    with gzip.open(gdir / "associations.json.gz", "wt") as fh:
        json.dump(_ASSOC_GRAPH, fh)
    (base / "manifest.json").write_text(json.dumps({
        "release": rel,
        "bundle_version": "2099-01-01.0000",
        "format": "fhir4px_associations_v1.4",
        "counts": {"concepts": 2, "cid_entries": 8, "members": 7},
        "version_lock": {
            "graph": "2099-01-01.0000", "naming": "2099-01-01.0000",
            "locked": True,
        },
    }))
    return base


def _make_assoc_canonical(path: Path) -> None:
    """Synthetic canonical value_sets.json: the alias ALIAS123 resolves to
    the herpes cid via the alias index (the anchor code 88594005 is NOT
    listed, so it must resolve via the derivation fallback)."""
    path.write_text(json.dumps([{
        "canonical_id": "VAL-COND-SNOMED-88594005",
        "system": "SNOMEDCT_US",
        "code": "88594005-UNLISTED",
        "members": [{"system": "SNOMEDCT_US", "code": "ALIAS123"}],
        "composite_groups": [],
        "consumer_synonyms": [],
        "patient_friendly_name": "herpes",
        "parent_cids": [],
    }]))


def _make_assoc_fhir_db(path: Path) -> None:
    """The shared synthetic DB + engine rows for the graph members the
    canonical-display invariant probes need (LOINC panel/analyte, SNOMED
    cond, RxNorm med). The ICD-10-CM member is deliberately NOT seeded so
    the by_cid display fallback path is exercised."""
    _make_fhir_db(path)
    con = duckdb.connect(str(path))
    con.executemany(
        "INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("24321-2", "LC", "Basic Metabolic Panel (2000)", "A243212", "N", "LNC", "C00000A"),
            ("LP14355-9", "LC", "Creatinine", "ALP14355", "N", "LNC", "C00000B"),
            ("33839006", "PT", "Herpes simplex keratitis", "A33839006", "N", "SNOMEDCT_US", "C00000C"),
            ("2035", "SCD", "valacyclovir 500 MG Oral Tablet", "A2035", "N", "RXNORM", "C00000D"),
        ],
    )
    con.close()


class TestAssocTranslate:
    @pytest.fixture
    def assoc_app(self, tmp_path, monkeypatch):
        from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app
        from medterm4ds.services import associations as _assoc
        from medterm4ds.services.search import (
            reset_search_service as reset_search_service_for_testing,
        )

        release = _make_assoc_release(tmp_path)
        canonical = tmp_path / "value_sets.json"
        _make_assoc_canonical(canonical)
        db_path = tmp_path / "assoc.duckdb"
        _make_assoc_fhir_db(db_path)
        monkeypatch.setenv("MEDTERM4DS_ASSOCIATIONS_DIR", str(release))
        monkeypatch.setenv("MEDTERM4DS_ASSOCIATIONS_RELEASE", _ASSOC_REL)
        monkeypatch.setenv("MEDTERM4DS_CANONICAL_PATH", str(canonical))
        _assoc.reset_associations_graph_for_testing()
        reset_search_service_for_testing()
        settings = FhirApiSettings(
            db_path=db_path,
            memory_profile="low",
            search_index_dir=str(tmp_path / "nonexistent"),
            prepare_cache=False,
        )
        yield create_fhir_app(settings)
        _assoc.reset_associations_graph_for_testing()
        reset_search_service_for_testing()

    @staticmethod
    def _matches(body: dict) -> list[dict]:
        return [p for p in body["parameter"] if p["name"] == "match"]

    @staticmethod
    def _part(match: dict, name: str) -> dict:
        return [p for p in match["part"] if p["name"] == name][0]

    def test_get_happy_path_loinc_target(self, assoc_app):
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "http://loinc.org",
                },
            )
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("application/fhir+json")
        body = resp.json()
        result = [p for p in body["parameter"] if p["name"] == "result"][0]
        assert result["valueBoolean"] is True
        matches = self._matches(body)
        assert len(matches) == 2
        # ordering: distance 0 (Creatinine) before distance 1 (BMP)
        concepts = [
            self._part(m, "concept")["valueCoding"] for m in matches
        ]
        assert [c["code"] for c in concepts] == ["LP14355-9", "24321-2"]
        for coding in concepts:
            assert coding["system"] == "http://loinc.org"
            # engine-canonical display (get_code_infos path)
            assert coding["display"]
        # 3-part match shape, source without display, relatedto
        for m in matches:
            assert len(m["part"]) == 3
            assert self._part(m, "equivalence")["valueCode"] == "relatedto"
            assert "display" not in self._part(m, "source")["valueCoding"]
            assert self._part(m, "source")["valueCoding"] == {
                "system": "http://snomed.info/sct", "code": "88594005",
            }

    def test_alias_index_resolution(self, assoc_app):
        """Decision F step 1: an alias code resolves via the shared
        canonical index (no derivation possible — not a value-set
        anchor spelling)."""
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "ALIAS123",
                    "targetSystem": "http://snomed.info/sct",
                },
            )
        assert resp.status_code == 200, resp.text
        assert self._matches(resp.json())

    def test_per_member_filtering_mixed_bucket(self, assoc_app):
        """The condition bucket mixes SNOMED + ICD-10-CM members; the
        targetSystem filter is per member cid, never per bucket."""
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            snomed = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "http://snomed.info/sct",
                },
            )
            icd = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "http://hl7.org/fhir/sid/icd-10-cm",
                },
            )
        assert [self._part(m, "concept")["valueCoding"]["code"]
                for m in self._matches(snomed.json())] == ["33839006"]
        assert [self._part(m, "concept")["valueCoding"]["code"]
                for m in self._matches(icd.json())] == ["A00-A09"]

    def test_display_fallback_when_engine_unknown(self, assoc_app):
        """Decision G fallback: a member the engine has no atom for
        (ICD-10-CM range code not seeded) carries the graph's by_cid
        display."""
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "http://hl7.org/fhir/sid/icd-10-cm",
                },
            )
        coding = self._part(
            self._matches(resp.json())[0], "concept",
        )["valueCoding"]
        assert coding["display"] == "intestinal infections"

    def test_canonical_display_invariant_vs_lookup(self, assoc_app):
        """Canonical-DISPLAY META-PATTERN: match.concept.display byte-
        equals $lookup Out display for the same code."""
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            translate = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "http://loinc.org",
                },
            ).json()
            lookup = client.get(
                "/fhir/CodeSystem/$lookup",
                params={"system": "http://loinc.org", "code": "24321-2"},
            ).json()
        display = [p for p in lookup["parameter"]
                   if p["name"] == "display"][0]["valueString"]
        codings = [
            self._part(m, "concept")["valueCoding"]
            for m in self._matches(translate)
        ]
        by_code = {c["code"]: c["display"] for c in codings}
        assert by_code["24321-2"] == display

    def test_unknown_targetsystem_400_lists_served_uris(self, assoc_app):
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "http://example.org",
                },
            )
        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/fhir+json")
        from medterm4ds.services.associations import TARGET_SYSTEM_URIS
        diag = resp.json()["issue"][0]["diagnostics"]
        # The full closed-enum listing is the load-bearing signal (it
        # fills the 256-char diagnostics cap; no client echo fits).
        for uri in sorted(TARGET_SYSTEM_URIS):
            assert uri in diag, uri

    def test_targetsystem_alias_forms_accepted(self, assoc_app):
        """CR-003 pin: alias forms of a served target system — trailing
        slash, urn:oid, uppercase scheme — canonicalize through the
        shared registry path (the same resolution every sibling surface
        applies) instead of exact-matching the closed enum and 400ing."""
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            for alias in (
                "http://loinc.org/",
                "urn:oid:2.16.840.1.113883.6.1",
                "HTTP://loinc.org",
            ):
                resp = client.get(
                    "/fhir/ConceptMap/$translate",
                    params={
                        "url": _ASSOC_URL,
                        "system": "http://snomed.info/sct",
                        "code": "88594005",
                        "targetSystem": alias,
                    },
                )
                assert resp.status_code == 200, (alias, resp.text)
                concepts = [
                    self._part(m, "concept")["valueCoding"]
                    for m in self._matches(resp.json())
                ]
                # byte-exact parity with the canonical-URI happy path
                assert [c["code"] for c in concepts] == [
                    "LP14355-9", "24321-2",
                ], alias
                for coding in concepts:
                    assert coding["system"] == "http://loinc.org", alias

    def test_targetsystem_unresolvable_alias_still_400_lists(self, assoc_app):
        """CR-003 counterweight: canonicalization widens only forms the
        shared registry resolves; an unresolvable URI (unknown urn:oid)
        still 400s with the full closed-enum listing."""
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "urn:oid:1.2.3.4.5",
                },
            )
        assert resp.status_code == 400
        from medterm4ds.services.associations import TARGET_SYSTEM_URIS
        diag = resp.json()["issue"][0]["diagnostics"]
        for uri in sorted(TARGET_SYSTEM_URIS):
            assert uri in diag, uri

    def test_reverse_400(self, assoc_app):
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "http://loinc.org",
                    "reverse": "true",
                },
            )
        assert resp.status_code == 400
        assert "reverse is not supported" in (
            resp.json()["issue"][0]["diagnostics"]
        )

    def test_unknown_code_result_false_empty(self, assoc_app):
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "99999999",
                    "targetSystem": "http://loinc.org",
                },
            )
        assert resp.status_code == 200
        body = resp.json()
        assert [p for p in body["parameter"]
                if p["name"] == "result"][0]["valueBoolean"] is False
        assert not self._matches(body)

    def test_no_false_match_unrelated_domain(self, assoc_app):
        """A drug source with no vaccine edges → targetSystem=cvx is an
        honest result=false (TERMINOLOGIST lens)."""
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://www.nlm.nih.gov/research/umls/rxnorm",
                    "code": "2034",
                    "targetSystem": "http://hl7.org/fhir/sid/cvx",
                },
            )
        assert resp.status_code == 200
        body = resp.json()
        assert [p for p in body["parameter"]
                if p["name"] == "result"][0]["valueBoolean"] is False

    def test_post_four_shape_content_type_family(self, assoc_app):
        """4-shape POST Content-Type probe family (CF-EXPLORER-CS02-01):
        system+code / coding / codeableConcept / error path."""
        from starlette.testclient import TestClient
        base = {  # noqa: F841 — shape documentation for the family below
            "url": _ASSOC_URL,
            "targetSystem": "http://loinc.org",
        }
        shapes = {
            "system+code": {
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "url", "valueUri": _ASSOC_URL},
                    {"name": "system", "valueUri": "http://snomed.info/sct"},
                    {"name": "code", "valueCode": "88594005"},
                    {"name": "targetSystem", "valueUri": "http://loinc.org"},
                ],
            },
            "coding": {
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "coding", "valueCoding": {
                        "system": "http://snomed.info/sct",
                        "code": "88594005",
                    }},
                    {"name": "targetSystem", "valueUri": "http://loinc.org"},
                    {"name": "url", "valueUri": _ASSOC_URL},
                ],
            },
            "codeableConcept": {
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "codeableConcept", "valueCodeableConcept": {
                        "coding": [{
                            "system": "http://snomed.info/sct",
                            "code": "88594005",
                        }],
                    }},
                    {"name": "targetSystem", "valueUri": "http://loinc.org"},
                    {"name": "url", "valueUri": _ASSOC_URL},
                ],
            },
        }
        with TestClient(assoc_app) as client:
            for name, body in shapes.items():
                resp = client.post("/fhir/ConceptMap/$translate", json=body)
                assert resp.status_code == 200, (name, resp.text)
                assert resp.headers["content-type"].startswith(
                    "application/fhir+json"
                ), name
                assert resp.json()["resourceType"] == "Parameters", name
                assert self._matches(resp.json()), name
            # error path: unknown targetSystem in the body
            err = {
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "url", "valueUri": _ASSOC_URL},
                    {"name": "system", "valueUri": "http://snomed.info/sct"},
                    {"name": "code", "valueCode": "88594005"},
                    {"name": "targetSystem", "valueUri": "http://nope.example"},
                ],
            }
            resp = client.post("/fhir/ConceptMap/$translate", json=err)
            assert resp.status_code == 400
            assert resp.headers["content-type"].startswith(
                "application/fhir+json"
            )
            assert resp.json()["resourceType"] == "OperationOutcome"

    def test_get_post_byte_exact_parity(self, assoc_app):
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            get = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "http://loinc.org",
                },
            )
            post = client.post("/fhir/ConceptMap/$translate", json={
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "url", "valueUri": _ASSOC_URL},
                    {"name": "system", "valueUri": "http://snomed.info/sct"},
                    {"name": "code", "valueCode": "88594005"},
                    {"name": "targetSystem", "valueUri": "http://loinc.org"},
                ],
            })
        assert get.json() == post.json()

    def test_batch_parity_byte_exact(self, assoc_app):
        """TS-04 doctrine: batch entry clinical content is byte-exact vs
        the single-entry invocation."""
        from starlette.testclient import TestClient
        query = (
            "ConceptMap/$translate?url=urn%3Amedterm4ds%3Aassociations-"
            "conceptmap&system=http%3A%2F%2Fsnomed.info%2Fsct"
            "&code=88594005&targetSystem=http%3A%2F%2Floinc.org"
        )
        with TestClient(assoc_app) as client:
            single = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "http://loinc.org",
                },
            )
            batch = client.post("/fhir", json={
                "resourceType": "Bundle",
                "type": "batch",
                "entry": [{
                    "request": {"method": "GET", "url": query},
                }],
            })
        assert batch.status_code == 200
        entry = batch.json()["entry"][0]
        assert entry["response"]["status"].startswith("200")
        assert entry["resource"] == single.json()

    def test_determinism_repeat_byte_exact(self, assoc_app):
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            params = {
                "url": _ASSOC_URL,
                "system": "http://snomed.info/sct",
                "code": "88594005",
                "targetSystem": "http://loinc.org",
            }
            first = client.get("/fhir/ConceptMap/$translate", params=params)
            second = client.get("/fhir/ConceptMap/$translate", params=params)
        assert first.content == second.content

    def test_xml_rendering(self, assoc_app):
        """CR-002/e110 doctrine: booleans lowercase, relatedto renders,
        no value="True"."""
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": _ASSOC_URL,
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "http://loinc.org",
                    "_format": "xml",
                },
            )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/fhir+xml")
        text = resp.text
        assert 'value="true"' in text
        assert 'value="True"' not in text
        assert "relatedto" in text

    def test_capability_statement_advertises_map(self, assoc_app):
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            resp = client.get("/fhir/metadata")
        assert resp.status_code == 200
        cs = resp.json()
        cmap = [
            r for r in cs["rest"][0]["resource"]
            if r["type"] == "ConceptMap"
        ][0]
        ops = [
            op for op in cmap["operation"] if op["name"] == "translate"
        ]
        assert ops
        assert ops[0]["definition"] == (
            "http://hl7.org/fhir/OperationDefinition/ConceptMap-translate"
        )
        assert _ASSOC_URL in ops[0].get("documentation", "")

    def test_unknown_url_names_all_three_maps(self, assoc_app):
        from starlette.testclient import TestClient
        with TestClient(assoc_app) as client:
            resp = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": "urn:example:nope",
                    "system": "http://snomed.info/sct",
                    "code": "88594005",
                    "targetSystem": "http://loinc.org",
                },
            )
        assert resp.status_code == 400
        diag = resp.json()["issue"][0]["diagnostics"]
        assert "urn:medterm4ds:crosswalk" in diag
        assert "urn:medterm4ds:athena-conceptmap" in diag
        assert _ASSOC_URL in diag

    def test_pinned_but_absent_503(self, assoc_app, tmp_path, monkeypatch):
        from starlette.testclient import TestClient

        from medterm4ds.services import associations as _assoc

        monkeypatch.setenv(
            "MEDTERM4DS_ASSOCIATIONS_DIR",
            str(tmp_path / "associations" / "missing"),
        )
        _assoc.reset_associations_graph_for_testing()
        try:
            with TestClient(assoc_app) as client:
                resp = client.get(
                    "/fhir/ConceptMap/$translate",
                    params={
                        "url": _ASSOC_URL,
                        "system": "http://snomed.info/sct",
                        "code": "88594005",
                        "targetSystem": "http://loinc.org",
                    },
                )
        finally:
            _assoc.reset_associations_graph_for_testing()
        assert resp.status_code == 503
        body = resp.json()
        assert body["resourceType"] == "OperationOutcome"
        assert "cache-refresh" in body["issue"][0]["diagnostics"]


    def test_manifest_drift_is_503_not_500_cr2002(self, assoc_app, monkeypatch):
        """CR2-002: a drifted Parquet bundle raises ManifestError (separate
        from AssociationsLayoutError); the serving path must convert it to
        the fail-loud 503 with the cache-refresh remedy, not an unhandled
        500."""
        from starlette.testclient import TestClient

        from medterm4ds.core.artifact_manifest import ManifestError
        from medterm4ds.services import associations as _assoc

        def _drift(*a, **k):
            raise ManifestError(
                "members_rows drift: parquet mirror does not match manifest"
            )

        monkeypatch.setattr(_assoc, "get_associations_graph", _drift)
        app = assoc_app
        with TestClient(app, raise_server_exceptions=False) as client:
            r = client.get(
                "/fhir/ConceptMap/$translate",
                params={
                    "url": "urn:medterm4ds:associations-conceptmap",
                    "system": "http://snomed.info/sct",
                    "code": "195967001",
                    "targetsystem": "http://snomed.info/sct",
                },
            )
            assert r.status_code == 503, r.text
            body = r.json()
            assert body["resourceType"] == "OperationOutcome"
            diag = body["issue"][0]["diagnostics"]
            assert "cache-refresh" in diag and "drift" in diag

    def test_binder_error_propagates_as_503_not_no_data_400(self, assoc_app):
        """Independent-review LOW fix: only CatalogException maps to the
        'no athena tables' 400; real query failures reach the systemic
        duckdb.Error handler (503), never masquerade as 'no data'."""
        import duckdb as _duckdb
        from starlette.testclient import TestClient

        app = assoc_app

        with TestClient(app) as client:
            import types

            engine = app.state.engine
            orig_con = engine.con

            def _raise(sql, params=None):
                raise _duckdb.BinderException(
                    "schema drift: no column concept_id"
                )

            engine.con = types.SimpleNamespace(execute=_raise)
            try:
                r = client.get(
                    "/fhir/ConceptMap/$translate",
                    params={
                        "url": "urn:medterm4ds:athena-conceptmap",
                        "system": "http://loinc.org",
                        "code": "1963-8",
                        "targetsystem": "urn:athena:concept-id",
                    },
                )
            finally:
                engine.con = orig_con
            assert r.status_code == 503, (
                f"real query errors must surface as 503, got "
                f"{r.status_code}: {r.text[:200]}"
            )
            assert r.headers["content-type"].startswith("application/fhir+")
            assert "OperationOutcome" in r.text
            assert "No athena_* tables" not in r.text
