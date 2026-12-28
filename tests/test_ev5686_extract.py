"""EV5686 (QC-07 extract, EXPLORER).

``ner_labels="disorder,symptom"`` on the Python surface was ONE label named
``'disorder,symptom'``: GLiNER detects under any string, every span then
carried that composite ``ner_label``, it matched no row of the label ->
search-category table, and the mention resolved over every vocabulary
(EV5684-1's hazard through the front door). FHIR (``nerLabels``) and the
CLI (``--ner-labels``) split the same string into two labels, so the two
surfaces disagreed on one input. A comma-separated string is the house list
form (``result_types``, ``annotation_fields``); it splits here too.
"""

from __future__ import annotations

import pytest

from medterm4ds.services.extraction import _validate_ner_labels


class TestLabelStringSplits:
    """EV5686-1: the string form follows the house list form."""

    def test_comma_string_is_two_labels(self):
        assert _validate_ner_labels("disorder,symptom") == ["disorder", "symptom"]

    def test_space_after_the_comma(self):
        assert _validate_ner_labels("disorder, symptom") == ["disorder", "symptom"]

    def test_a_single_label_string_stays_one_label(self):
        assert _validate_ner_labels("lab test") == ["lab test"]

    def test_an_empty_part_is_still_refused(self):
        with pytest.raises(ValueError, match="non-blank"):
            _validate_ner_labels("disorder,,symptom")

    def test_the_list_form_is_unchanged(self):
        assert _validate_ner_labels(["disorder", "symptom"]) == ["disorder", "symptom"]


@pytest.mark.importorskip("medspacy")
def _live_span_labels():
    pytest.importorskip("transformers")
    from medterm4ds.services.extraction import find_terms

    spans = find_terms(
        "Patient presents with chest pain. Hemoglobin 12.5 g/dL was ordered.",
        ner_labels="disorder,lab test",
    )
    return [s.entity_type for s in spans]


def test_live_spans_carry_the_split_labels():
    assert set(_live_span_labels()) == {"disorder", "lab test"}


def test_live_fhir_and_facade_agree_on_the_string():
    pytest.importorskip("transformers")
    from starlette.testclient import TestClient

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app
    from medterm4ds.services.extraction import find_terms

    db_path = _live_db()
    if db_path is None:
        pytest.skip("data/umls_current.duckdb is not present")
    app = create_fhir_app(
        FhirApiSettings(db_path=db_path, prepare_cache=False, memory_limit="8GB")
    )
    text = "Patient presents with chest pain. Hemoglobin 12.5 g/dL was ordered."
    with TestClient(app, raise_server_exceptions=False) as client:
        body = client.get(
            "/fhir/CodeSystem/$extract",
            params={"text": text, "format": "terms", "nerLabels": "disorder,lab test"},
        ).json()
    fhir = sorted((e["resource"]["text"], e["resource"]["ner_label"]) for e in body.get("entry", []))
    facade = sorted((s.text, s.entity_type) for s in find_terms(text, ner_labels="disorder,lab test"))
    assert fhir == facade


def _live_db():
    from pathlib import Path

    path = Path("data/umls_current.duckdb")
    return path if path.exists() else None
