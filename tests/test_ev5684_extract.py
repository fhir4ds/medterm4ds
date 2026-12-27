"""EV5684 (QC-07 extract, SKEPTIC).

1. A whitespace-padded NER label (``[" lab test "]``) was accepted and kept
   verbatim: the mention was detected, but the label no longer matched the
   label -> search-category table, so the mention's vocabulary was
   unconstrained at resolve time (production: 'CBC' resolved to the SNOMED CT
   procedure 26604007 under ``" lab test "`` and to the LOINC panel LP14124-9
   under ``"lab test"``) — the EV1519-2 hazard, reached with a padded label
   instead of a blank one.
2. ``extract()`` / ``find_terms()`` with ONE text accepted any object: None,
   an int and a dict failed inside spaCy (``[E1041] ...``) and bytes inside
   msgspec (``ExtraData``); the list form named its bad element.
3. A lone surrogate in the text raised spaCy's raw ``UnicodeEncodeError``
   where every other service refuses it by name (EV5666-2).
4. POST ``$extract`` accepted ``text`` as ``valueInteger`` and answered 200
   (NER ran on ``"5"``); ``format``/``mode`` under the same coercion are
   caught by their patterns, ``text`` has none.
5. An empty ``$extract`` Bundle carried ``"entry": []`` where the ``$search``
   page builder and the ``build_*_bundle`` helpers omit it (QC-330).
"""

from __future__ import annotations

import pytest

pytest.importorskip("medspacy")
pytest.importorskip("transformers")

from medterm4ds.services.extraction import (  # noqa: E402
    ExtractionService,
    _validate_ner_labels,
    extract,
    find_terms,
)

_LAB_TEXT = (
    "Labs: hemoglobin 12.5 g/dL, WBC 11.0, and a CBC with differential were ordered."
)


class TestPaddedNerLabel:
    """EV5684-1: a padded label is the label."""

    def test_validator_strips_each_label(self):
        assert _validate_ner_labels([" symptom", "lab test "]) == ["symptom", "lab test"]

    def test_validator_strips_the_single_label_form(self):
        assert _validate_ner_labels(" disorder ") == ["disorder"]

    def test_validator_keeps_the_blank_rule(self):
        with pytest.raises(ValueError, match="non-blank"):
            _validate_ner_labels(["  "])

    def test_padded_label_resolves_like_the_bare_one(self):
        padded = extract(_LAB_TEXT, ner_labels=[" lab test "])
        bare = extract(_LAB_TEXT, ner_labels=["lab test"])
        by_text = {c.matched_text: (c.source, c.code) for c in bare}
        assert by_text, "the lab label resolves the lab text"
        for concept in padded:
            assert (concept.source, concept.code) == by_text[concept.matched_text], (
                f"{concept.matched_text!r} resolved outside the label's vocabulary "
                f"under the padded label: {concept.source} {concept.code}"
            )

    def test_span_entity_type_is_the_stripped_label(self):
        spans = find_terms(_LAB_TEXT, ner_labels=[" lab test "])
        assert spans
        assert {s.entity_type for s in spans} == {"lab test"}


class TestSingleTextType:
    """EV5684-2: one text is validated like a list element."""

    @pytest.fixture(scope="class")
    def service(self):
        return ExtractionService()

    @pytest.mark.parametrize("bad", [None, 42, b"diabetes", {"text": "diabetes"}, 3.5])
    def test_extract_names_the_text_type(self, service, bad):
        with pytest.raises(TypeError, match="text must be a string"):
            extract(bad)

    def test_extract_list_form_still_names_the_element(self, service):
        with pytest.raises(ValueError, match="index 1 is NoneType"):
            extract(["diabetes", None])

    @pytest.mark.parametrize("bad", [None, 42, b"diabetes"])
    def test_find_terms_names_the_text_type(self, service, bad):
        with pytest.raises(TypeError, match="text must be a string"):
            find_terms(bad)

    def test_a_string_and_a_list_of_strings_pass(self, service):
        assert extract([], format="terms") == []
        assert isinstance(extract("The quick brown fox jumps over the lazy dog.", format="terms"), list)


class TestLoneSurrogateText:
    """EV5684-3: the named refusal, before the model."""

    def test_single_text(self):
        with pytest.raises(ValueError, match="text contains a lone UTF-16 surrogate"):
            extract("diabetes \ud800", format="terms")

    def test_batch_element(self):
        with pytest.raises(ValueError, match="text\\[1\\] contains a lone UTF-16 surrogate"):
            extract(["diabetes", "metformin \udfff"], format="terms")

    def test_find_terms(self):
        with pytest.raises(ValueError, match="lone UTF-16 surrogate"):
            find_terms("diabetes \ud800")


# -- FHIR surface --


@pytest.fixture
def fhir_client(tmp_path):
    from starlette.testclient import TestClient
    from test_fhir_api import _make_fhir_db

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    db_path = tmp_path / "umls.duckdb"
    _make_fhir_db(db_path)
    app = create_fhir_app(
        FhirApiSettings(
            db_path=db_path,
            memory_profile="low",
            search_index_dir=str(tmp_path / "nonexistent"),
            prepare_cache=False,
        )
    )
    client = TestClient(app, raise_server_exceptions=False)
    client.__enter__()
    try:
        yield client
    finally:
        client.__exit__(None, None, None)


_NO_ENTITY_TEXT = "The quick brown fox jumps over the lazy dog today."


class TestFhirExtractPostTextType:
    """EV5684-4: ``text`` is a string parameter."""

    def test_value_integer_text_is_refused(self, fhir_client):
        client = fhir_client
        body = {
            "resourceType": "Parameters",
            "parameter": [{"name": "text", "valueInteger": 5}],
        }
        response = client.post("/fhir/CodeSystem/$extract", json=body)
        assert response.status_code == 400
        assert "text" in response.json()["issue"][0]["diagnostics"]

    def test_value_string_text_still_serves(self, fhir_client):
        client = fhir_client
        body = {
            "resourceType": "Parameters",
            "parameter": [{"name": "text", "valueString": _NO_ENTITY_TEXT}],
        }
        response = client.post("/fhir/CodeSystem/$extract", json=body)
        assert response.status_code == 200


class TestFhirExtractEmptyBundle:
    """EV5684-5: no ``entry`` key when there is none (QC-330)."""

    def test_get_omits_empty_entry(self, fhir_client):
        client = fhir_client
        body = client.get(
            "/fhir/CodeSystem/$extract", params={"text": _NO_ENTITY_TEXT}
        ).json()
        assert body["total"] == 0
        assert "entry" not in body

    def test_post_omits_empty_entry(self, fhir_client):
        client = fhir_client
        body = {
            "resourceType": "Parameters",
            "parameter": [{"name": "text", "valueString": _NO_ENTITY_TEXT}],
        }
        payload = client.post("/fhir/CodeSystem/$extract", json=body).json()
        assert payload["total"] == 0
        assert "entry" not in payload
