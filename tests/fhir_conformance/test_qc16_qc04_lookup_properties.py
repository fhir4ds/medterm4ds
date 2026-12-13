"""QC-04 (EV5642-1, EV5642-3): ``$lookup`` custom properties are single and
never empty.

The fixtures are the ones of ``test_qc04_ev1510_patient_friendly_baseline``:
a one-row ICD-10-CM database and a controlled baseline directory.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from .test_qc04_ev1510_patient_friendly_baseline import (
    ARTIFACT,
    ICD_DISPLAY,
    ICD_E11_9,
    ICD_TTY,
    ICD_URI,
    _make_client,
    _properties,
)


@pytest.fixture
def client_for(tmp_path):
    opened: list[tuple[TestClient, str | None]] = []

    def _make(entry: dict) -> TestClient:
        case = tmp_path / f"case{len(opened)}"
        client = _make_client(case, {ICD_E11_9: entry})
        old = os.environ.get("MEDTERM4DS_FHIR4PX_BASELINE")
        os.environ["MEDTERM4DS_FHIR4PX_BASELINE"] = str(case / "pf_baseline")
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


def _tty_parts(client: TestClient) -> list[str]:
    body = client.get(
        "/fhir/CodeSystem/$lookup", params={"system": ICD_URI, "code": ICD_E11_9}
    ).json()
    return [
        param["part"][1]["valueString"]
        for param in body["parameter"]
        if param["name"] == "property" and param["part"][0]["valueCode"] == "tty"
    ]


class TestEv5642_1OneTty:
    def test_one_tty_part_when_the_artifact_carries_one(self, client_for):
        client = client_for({"name": "Diabetes Type 2", "match_type": "exact", "tty": "PT"})
        # The engine's term type wins: it describes the atom the ``display``
        # parameter was taken from; the artifact's describes another name.
        assert _tty_parts(client) == [ICD_TTY]

    def test_one_tty_part_when_the_artifact_has_none(self, client_for):
        client = client_for({"name": "Diabetes Type 2", "match_type": "exact"})
        assert _tty_parts(client) == [ICD_TTY]

    def test_the_engine_value_is_the_one_kept(self, client_for):
        client = client_for({"name": "Diabetes Type 2", "match_type": "exact", "tty": "PT"})
        assert _properties(client.get(
            "/fhir/CodeSystem/$lookup", params={"system": ICD_URI, "code": ICD_E11_9}
        ).json())["tty"] == ICD_TTY


class TestEv5642_3EmptyValues:
    def test_empty_strings_are_missing_properties(self, client_for):
        client = client_for(
            {"name": "", "match_type": "", "canonical_code": "", "canonical_system": "", "tty": ""}
        )
        response = client.get(
            "/fhir/CodeSystem/$lookup", params={"system": ICD_URI, "code": ICD_E11_9}
        )
        assert response.status_code == 200
        assert _properties(response.json()) == {"tty": ICD_TTY}
        display = next(
            p["valueString"] for p in response.json()["parameter"] if p["name"] == "display"
        )
        assert display == ICD_DISPLAY
