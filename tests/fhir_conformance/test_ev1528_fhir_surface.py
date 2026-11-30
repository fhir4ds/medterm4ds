"""EV1528 SKEPTIC: the FHIR surface reads every request shape without a 500.

A Parameters body or a ValueSet compose block that cannot be read used to
reach the client as a bare ``500 Internal Server Error`` (``text/plain``):
the readers iterated values that are not arrays, keyed a dict on a name that
is not a string, or forwarded a non-URI ``system`` to the URI resolver. Each
such body now answers with the operation's own OperationOutcome.
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")

SCT = "http://snomed.info/sct"
ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"
JSON = {"content-type": "application/fhir+json"}


def _parameters(*entries: dict) -> dict:
    return {"resourceType": "Parameters", "parameter": list(entries)}


def _post(client, path: str, body) -> object:
    return client.post(path, content=json.dumps(body).encode(), headers=JSON)


def _outcome(response) -> tuple[int, str, str]:
    payload = response.json()
    return (
        response.status_code,
        payload["resourceType"],
        payload["issue"][0]["diagnostics"] if "issue" in payload else "",
    )


GOOD_SYSTEM = {"name": "system", "valueUri": SCT}
GOOD_CODE = {"name": "code", "valueCode": "73211009"}


class TestParametersBodyBoundary:
    """A Parameters body that cannot be read gets the operation's own 4xx."""

    @pytest.mark.parametrize(
        "path,diagnostic",
        [
            ("/fhir/CodeSystem/$lookup", "system and code are required."),
            ("/fhir/CodeSystem/$validate-code", "system and code are required."),
            ("/fhir/CodeSystem/$subsumes", "system, codeA, and codeB are required."),
            ("/fhir/ValueSet/$expand", "Provide a ValueSet body"),
        ],
    )
    def test_parameter_that_is_not_an_array_reads_as_absent(
        self, fhir_client, path: str, diagnostic: str
    ) -> None:
        body = {"resourceType": "Parameters", "parameter": 5}
        status, resource_type, text = _outcome(_post(fhir_client, path, body))
        assert (status, resource_type) == (400, "OperationOutcome")
        assert diagnostic in text

    def test_null_parameter_on_value_set_validate_code(self, fhir_client) -> None:
        body = {"resourceType": "Parameters", "parameter": None}
        status, resource_type, _ = _outcome(
            _post(fhir_client, "/fhir/ValueSet/$validate-code", body)
        )
        assert (status, resource_type) == (400, "OperationOutcome")

    @pytest.mark.parametrize(
        "path",
        [
            "/fhir/ConceptMap/$translate",
            "/fhir/CodeSystem/$closure?name=q1",
        ],
    )
    def test_parameter_name_that_is_not_a_string(self, fhir_client, path: str) -> None:
        body = _parameters({"name": ["code"], "valueString": "73211009"})
        status, resource_type, _ = _outcome(_post(fhir_client, path, body))
        assert (status, resource_type) == (400, "OperationOutcome")

    @pytest.mark.parametrize(
        "path",
        [
            "/fhir/CodeSystem/$validate-code",
            "/fhir/ValueSet/$validate-code",
            "/fhir/ConceptMap/$translate",
        ],
    )
    def test_codeable_concept_coding_that_is_not_an_array(
        self, fhir_client, path: str
    ) -> None:
        body = _parameters(
            {"name": "codeableConcept", "valueCodeableConcept": {"coding": 5}}
        )
        status, resource_type, _ = _outcome(_post(fhir_client, path, body))
        assert (status, resource_type) == (400, "OperationOutcome")

    @pytest.mark.parametrize(
        "coding",
        [
            {"system": 5, "code": "73211009"},
            {"system": SCT, "code": 5},
        ],
    )
    def test_closure_concept_coding_fields_that_are_not_strings(
        self, fhir_client, coding: dict
    ) -> None:
        body = _parameters(
            {"name": "name", "valueString": "ev1528-shape"},
            {"name": "concept", "valueCoding": coding},
        )
        status, resource_type, text = _outcome(_post(fhir_client, "/fhir/CodeSystem/$closure", body))
        assert (status, resource_type) == (400, "OperationOutcome")
        assert "concept entries present" in text

    def test_mixed_closure_body_keeps_the_well_formed_concepts(self, fhir_client) -> None:
        body = _parameters(
            {"name": "name", "valueString": "ev1528-mixed"},
            {"name": "concept", "valueCoding": {"system": 5, "code": "73211009"}},
            {"name": "concept", "valueCoding": {"system": SCT, "code": "73211009"}},
        )
        response = _post(fhir_client, "/fhir/CodeSystem/$closure", body)
        assert response.status_code == 200
        assert response.json()["resourceType"] == "Parameters"

    def test_batch_entry_with_an_unreadable_parameters_body_is_a_400_entry(
        self, fhir_client
    ) -> None:
        entry = {
            "request": {"method": "POST", "url": "CodeSystem/$lookup"},
            "resource": {"resourceType": "Parameters", "parameter": 5},
        }
        response = _post(
            fhir_client, "/fhir", {"resourceType": "Bundle", "type": "batch", "entry": [entry]}
        )
        assert response.status_code == 200
        assert response.json()["entry"][0]["response"]["status"] == "400"


class TestComposeSystemBoundary:
    """``compose.include[]``/``exclude[]`` ``system`` values."""

    @pytest.mark.parametrize("system", [5, [SCT], {"uri": SCT}])
    def test_wrong_typed_system_is_refused(self, fhir_client, system) -> None:
        body = {"resourceType": "ValueSet", "compose": {"include": [{"system": system}]}}
        status, resource_type, text = _outcome(
            _post(fhir_client, "/fhir/ValueSet/$expand", body)
        )
        assert (status, resource_type) == (400, "OperationOutcome")
        assert "system must be a string URI" in text

    def test_null_system_reads_as_a_system_less_block(self, fhir_client) -> None:
        body = {
            "resourceType": "ValueSet",
            "compose": {
                "include": [
                    {"system": SCT, "concept": [{"code": "73211009"}]},
                    {"system": None},
                ]
            },
        }
        response = _post(fhir_client, "/fhir/ValueSet/$expand", body)
        assert response.status_code == 200
        expansion = response.json()["expansion"]
        assert expansion["total"] == 1
        assert expansion["contains"][0]["code"] == "73211009"

    def test_exclude_system_of_the_wrong_type_is_refused(self, fhir_client) -> None:
        body = {
            "resourceType": "ValueSet",
            "compose": {
                "include": [{"system": SCT, "concept": [{"code": "73211009"}]}],
                "exclude": [{"system": 5}],
            },
        }
        status, resource_type, text = _outcome(
            _post(fhir_client, "/fhir/ValueSet/$expand", body)
        )
        assert (status, resource_type) == (400, "OperationOutcome")
        assert "system must be a string URI" in text

