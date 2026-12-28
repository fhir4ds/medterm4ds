"""QC-01 lookup (v0.0.18 loop): EV5666-1 (SKEPTIC) — the request-body guard.

A failing regression test written before its fix. The CESU-8 bytes of a lone
surrogate parse into the same unencodable string as a ``\\ud800`` escape
(EV5660-1) and were not refused. Synthetic databases; the clients send
``raise_server_exceptions=False`` so a 500 is a result.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from starlette.testclient import TestClient  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent))
from slim_lookup_fixture import build_lookup_db  # noqa: E402

SNOMED = "http://snomed.info/sct"
FHIR_JSON = "application/fhir+json"
S, DM = "SNOMEDCT_US", "44054006"
# A lone surrogate written as UTF-8 bytes would be: the CESU-8 form, which
# ``json.loads(bytes)`` accepts (it decodes with ``surrogatepass``) and which
# DuckDB's binder then refuses.
CESU = b"a\xed\xa0\x80b"


def _lookup_body(value_bytes: bytes) -> bytes:
    return (
        b'{"resourceType":"Parameters","parameter":['
        b'{"name":"system","valueUri":"' + SNOMED.encode() + b'"},'
        b'{"name":"code","valueCode":"' + value_bytes + b'"}]}'
    )


_CESU_ROUTES = [
    ("/fhir/CodeSystem/$lookup", _lookup_body(CESU)),
    (
        "/fhir/CodeSystem/$lookup",
        b'{"resourceType":"Parameters","parameter":[{"name":"coding",'
        b'"valueCoding":{"system":"' + SNOMED.encode() + b'","code":"' + CESU + b'"}}]}',
    ),
    ("/fhir/CodeSystem/$validate-code", _lookup_body(CESU)),
    (
        "/fhir/CodeSystem/$subsumes",
        b'{"resourceType":"Parameters","parameter":['
        b'{"name":"system","valueUri":"' + SNOMED.encode() + b'"},'
        b'{"name":"codeA","valueCode":"' + CESU + b'"},'
        b'{"name":"codeB","valueCode":"' + DM.encode() + b'"}]}',
    ),
    (
        "/fhir/ValueSet/$expand",
        b'{"resourceType":"ValueSet","compose":{"include":[{"system":"' + SNOMED.encode()
        + b'","concept":[{"code":"' + CESU + b'"}]}]}}',
    ),
    (
        "/fhir",
        b'{"resourceType":"Bundle","type":"batch","entry":[{'
        b'"request":{"method":"POST","url":"CodeSystem/$lookup"},'
        b'"resource":{"resourceType":"Parameters","parameter":['
        b'{"name":"system","valueUri":"' + SNOMED.encode() + b'"},'
        b'{"name":"code","valueCode":"' + CESU + b'"}]}}]}',
    ),
]


@pytest.fixture(scope="module")
def db_path(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("ev5666") / "lookup.duckdb"
    build_lookup_db(path)
    return path


@pytest.fixture(scope="module")
def fhir(db_path):
    from test_qc16_fhir_surface import _make_db

    full = db_path.parent / "umls.duckdb"
    _make_db(full)
    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    settings = FhirApiSettings(
        db_path=full, search_index_dir=str(db_path.parent / "no_index"), prepare_cache=False,
    )
    with TestClient(create_fhir_app(settings), raise_server_exceptions=False) as client:
        yield client


def _is_operation_outcome(response) -> bool:
    return (
        response.headers["content-type"].startswith(FHIR_JSON)
        and response.json().get("resourceType") == "OperationOutcome"
    )


def _lookup_body(value_bytes: bytes) -> bytes:
    return (
        b'{"resourceType":"Parameters","parameter":['
        b'{"name":"system","valueUri":"' + SNOMED.encode() + b'"},'
        b'{"name":"code","valueCode":"' + value_bytes + b'"}]}'
    )


# ---------------------------------------------------------------------------
# EV5666-1 (HIGH) — the CESU-8 bytes of a surrogate pass RequestBodyGuard
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("path", "body"), _CESU_ROUTES)
def test_raw_cesu8_surrogate_body_is_a_400_operation_outcome_ev5666_1(fhir, path, body):
    response = fhir.post(path, content=body, headers={"Content-Type": FHIR_JSON})
    assert response.status_code == 400, response.text
    assert _is_operation_outcome(response), response.text
    assert "surrogate" in response.json()["issue"][0]["diagnostics"]


def test_raw_cesu8_answer_is_negotiated_as_xml_ev5666_1(fhir):
    response = fhir.post(
        "/fhir/CodeSystem/$lookup", content=_lookup_body(CESU),
        headers={"Content-Type": FHIR_JSON, "Accept": "application/fhir+xml"},
    )
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/fhir+xml")
    assert "surrogate" in response.text


def test_valid_utf8_outside_the_bmp_is_not_refused_ev5666_1(fhir):
    # U+1FA7A (stethoscope) is four UTF-8 bytes starting with F0: a real
    # character, unknown to the fixture, answered by the operation itself.
    response = fhir.post(
        "/fhir/CodeSystem/$lookup", content=_lookup_body("🩺".encode()),
        headers={"Content-Type": FHIR_JSON},
    )
    assert response.status_code == 400
    assert "surrogate" not in response.text
    assert "Code not found" in response.text


def test_rest_facade_refuses_raw_cesu8_with_the_guard_message_ev5666_1(tmp_path):
    from medterm4ds.apps.api import ApiSettings, create_app

    db_path = tmp_path / "umls.duckdb"
    build_lookup_db(db_path)
    settings = ApiSettings(db_path=db_path, sources=(S,), prepare_cache=False)
    with TestClient(create_app(settings), raise_server_exceptions=False) as rest:
        response = rest.post(
            "/lookup",
            content=b'{"codes":[{"source":"' + S.encode() + b'","code":"' + CESU + b'"}]}',
            headers={"Content-Type": "application/json"},
        )
        sound = rest.post(
            "/lookup",
            json={"codes": [{"source": S, "code": DM}]},
        )
    assert response.status_code == 400, response.text
    assert "surrogate" in response.json()["detail"]
    assert "codec" not in response.json()["detail"]
    assert sound.status_code == 200, sound.text


