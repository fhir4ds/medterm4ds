"""QC-16 remediation (EV5633 / EV5634 / EV5635): the lookup registry and the
athena map name the same code systems.

Unit-level pins (no database needed). The HTTP pins live in
``tests/fhir_conformance/test_qc16_athena_translate.py``.
"""

from __future__ import annotations

import pytest

from medterm4ds.core.normalize import normalize_source
from medterm4ds.engines.fhir import (
    _SAB_LABEL_TO_SOURCE,
    FHIR_URI_TO_SYSTEM,
    canonical_system_uri,
    fhir_uri_to_system,
    sab_label_to_fhir_uri,
    system_to_fhir_uri,
)
from medterm4ds.engines.fhir.responses import _SYSTEM_DISPLAY_NAMES
from medterm4ds.services.athena import (
    ATHENA_VOCAB_TO_FHIR,
    DEFAULT_VOCABULARIES,
    NATIVE_IDENTITY_VOCABS,
    athena_vocabularies,
)

# EV5633-1: the three systems the athena map serves that the registry lacked.
# URIs as published by HL7 (terminology-systems.html); OIDs are the
# HL7-assigned OIDs of the same code systems.
NEW_REGISTRY_SYSTEMS = {
    # internal UMLS SAB -> (canonical URI, OID)
    "ICD9CM": ("http://hl7.org/fhir/sid/icd-9-cm", "2.16.840.1.113883.6.103"),
    "ICD10": ("http://hl7.org/fhir/sid/icd-10", "2.16.840.1.113883.6.3"),
    "NDC": ("http://hl7.org/fhir/sid/ndc", "2.16.840.1.113883.6.69"),
}


class TestEv5633_1Registry:
    @pytest.mark.parametrize("source", sorted(NEW_REGISTRY_SYSTEMS))
    def test_source_has_its_canonical_uri(self, source):
        uri, _oid = NEW_REGISTRY_SYSTEMS[source]
        assert system_to_fhir_uri(source) == uri
        assert FHIR_URI_TO_SYSTEM[uri] == source
        assert _SYSTEM_DISPLAY_NAMES[uri], "the display-name registry moves in lockstep"

    @pytest.mark.parametrize("source", sorted(NEW_REGISTRY_SYSTEMS))
    def test_trailing_slash_and_oid_forms_canonicalize(self, source):
        """The alias forms every registered system accepts (EV5633 S7b vs S7c)."""
        uri, oid = NEW_REGISTRY_SYSTEMS[source]
        assert canonical_system_uri(uri + "/") == uri
        assert canonical_system_uri(f"urn:oid:{oid}") == uri
        assert fhir_uri_to_system(f"urn:oid:{oid}") == source

    def test_every_uri_the_athena_map_serves_is_registered(self):
        """One registry: each system the map translates from resolves to a
        canonical URI through the FHIR registry (no 'no canonical' WARNING)."""
        for _vocab, uri in ATHENA_VOCAB_TO_FHIR.items():
            assert canonical_system_uri(uri) == uri
            assert fhir_uri_to_system(uri) is not None

    def test_the_athena_map_answers_for_every_newly_registered_alias(self):
        for uri, _oid in NEW_REGISTRY_SYSTEMS.values():
            assert athena_vocabularies(canonical_system_uri(uri + "/")) == athena_vocabularies(uri)

    @pytest.mark.parametrize("source", ["ICD9CM", "NDC"])
    def test_sab_label_of_the_new_sources_resolves(self, source):
        assert sab_label_to_fhir_uri(source.lower()) == NEW_REGISTRY_SYSTEMS[source][0]
        assert source.lower() in _SAB_LABEL_TO_SOURCE

    def test_the_icd10_label_keeps_its_icd_10_cm_meaning(self):
        """The patient-friendly artifacts write "icd10" for ICD-10-CM
        (QA-043); that reading predates the registry entry for WHO ICD-10
        and is kept."""
        assert _SAB_LABEL_TO_SOURCE["icd10"] == "ICD10CM"
        assert sab_label_to_fhir_uri("icd10") == "http://hl7.org/fhir/sid/icd-10-cm"


class TestEv5634_1IdentityVocabularies:
    def test_icd9proc_is_an_identity_vocabulary(self):
        """Athena 2026.11.16.1 carries ICD9Proc as a STANDARD vocabulary
        (2,223 standard_concept='S' rows), like its ICD10PCS sibling."""
        assert "ICD9Proc" in NATIVE_IDENTITY_VOCABS

    def test_every_identity_vocabulary_is_standard_in_the_release(self):
        """The AJ1 rule is for vocabularies whose code is the native coding:
        each one is either standard-concept or carries no standard rows."""
        assert NATIVE_IDENTITY_VOCABS <= set(ATHENA_VOCAB_TO_FHIR)


class TestEv5634_2DefaultVocabularies:
    def test_the_default_list_is_the_map_vocabulary_list(self):
        assert set(DEFAULT_VOCABULARIES) == set(ATHENA_VOCAB_TO_FHIR)

    def test_every_map_vocabulary_is_ingested_and_exported_by_default(self):
        for vocab in ("CVX", "ICD9CM", "ICD9Proc", "ICD10"):
            assert vocab in DEFAULT_VOCABULARIES


class TestEv5634_3OfficialSpelling:
    @pytest.mark.parametrize("spelling", ["ICD-9-CM", "icd-9-cm", "ICD9CM"])
    def test_icd_9_cm_resolves_to_the_sab(self, spelling):
        assert normalize_source(spelling) == "ICD9CM"

    def test_canonical_spelling_is_unchanged(self):
        assert normalize_source("ICD10CM") == "ICD10CM"
        assert normalize_source("ICD-10-CM") == "ICD10CM"


class TestEv5633_5MappingAsCode:
    def test_a_dict_code_is_a_type_error(self):
        from medterm4ds.client import Terminology

        terms = Terminology(engine=object())
        with pytest.raises(TypeError, match="code must be a string"):
            terms.lookup("SNOMEDCT_US", {"code": "44054006"})

    def test_a_dict_among_batch_inputs_is_a_type_error(self):
        from medterm4ds.client import Terminology

        terms = Terminology(engine=object())
        with pytest.raises(TypeError, match="code must be a string"):
            terms.lookup_df("SNOMEDCT_US", ["44054006", {"code": "73211009"}])
