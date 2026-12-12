"""QC-10 fhir-surface (v0.0.16): EV5660 (SKEPTIC) and EV5661 (HISTORIAN).

A failing regression test per issue, written before its fix. Synthetic
conformance database (``tests/fhir_conformance/conftest.py`` shape); the
client sends ``raise_server_exceptions=False`` so a 500 is a result.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

pytest.importorskip("fastapi")
from starlette.testclient import TestClient  # noqa: E402

from medterm4ds.apps.fhir_api import (  # noqa: E402
    FhirApiSettings,
    create_fhir_app,
    deployment_base_url,
)

SNOMED = "http://snomed.info/sct"
FHIR_JSON = "application/fhir+json"

# Raw bodies: the surrogate is the six ASCII characters of a \\u escape.
LONE_SURROGATE_CODE = (
    b'{"resourceType":"Parameters","parameter":['
    b'{"name":"system","valueUri":"http://snomed.info/sct"},'
    b'{"name":"code","valueString":"\\ud800"}]}'
)


def _make_db(path: Path) -> None:
    con = duckdb.connect(str(path))
    con.execute("""CREATE TABLE mrconso (
        CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,
        SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR
    )""")
    con.executemany(
        "INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("73211009", "PT", "Diabetes mellitus", "A73211009", "N", "SNOMEDCT_US", "C0011849"),
            ("44054006", "PT", "Type 2 diabetes mellitus", "A44054006", "N", "SNOMEDCT_US", "C0011847"),
            # shares 44054006's CUI: the one crosswalk a $translate answers.
            ("E11", "HT", "Type 2 diabetes mellitus", "AE11", "N", "ICD10CM", "C0011847"),
        ],
    )
    con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
    con.execute("INSERT INTO mrrel VALUES ('A44054006', 'A73211009', 'isa', 'PAR')")
    con.close()


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    root = tmp_path_factory.mktemp("qc16_fhir_surface")
    db_path = root / "umls.duckdb"
    _make_db(db_path)
    settings = FhirApiSettings(
        db_path=db_path,
        search_index_dir=str(root / "no_index"),
        prepare_cache=False,
    )
    app = create_fhir_app(settings)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _is_operation_outcome(response) -> bool:
    return (
        response.headers["content-type"].startswith(FHIR_JSON)
        and response.json().get("resourceType") == "OperationOutcome"
    )


def _batch(entries: list[dict]) -> dict:
    return {"resourceType": "Bundle", "type": "batch", "entry": entries}


def _entry(method: str, url: str, resource: dict | None = None) -> dict:
    entry: dict = {"request": {"method": method, "url": url}}
    if resource is not None:
        entry["resource"] = resource
    return entry


def _params(*pairs: tuple[str, str], kind: str = "valueString") -> dict:
    value_key = "valueUri" if kind == "uri" else "valueString"
    return {
        "resourceType": "Parameters",
        "parameter": [{"name": n, value_key: v} for n, v in pairs],
    }


# ---------------------------------------------------------------------------
# EV5660-1 (MEDIUM) — a lone surrogate escape in a JSON body string
# ---------------------------------------------------------------------------

_LONE_SURROGATE_ROUTES = [
    ("/fhir/CodeSystem/$lookup", LONE_SURROGATE_CODE),
    ("/fhir/CodeSystem/$validate-code", LONE_SURROGATE_CODE),
    (
        "/fhir/CodeSystem/$subsumes",
        b'{"resourceType":"Parameters","parameter":['
        b'{"name":"system","valueUri":"http://snomed.info/sct"},'
        b'{"name":"codeA","valueString":"44054006"},'
        b'{"name":"codeB","valueString":"\\udfff"}]}',
    ),
    (
        "/fhir/CodeSystem/$closure",
        b'{"resourceType":"Parameters","parameter":['
        b'{"name":"name","valueString":"qc16"},'
        b'{"name":"concept","valueCoding":{"system":"http://snomed.info/sct",'
        b'"code":"\\ud800"}}]}',
    ),
    ("/fhir/ValueSet/$validate-code", LONE_SURROGATE_CODE),
    (
        "/fhir/ValueSet/$expand",
        b'{"resourceType":"ValueSet","compose":{"include":['
        b'{"system":"http://snomed.info/sct",'
        b'"concept":[{"code":"\\ud800"}]}]}}',
    ),
    (
        "/fhir",
        b'{"resourceType":"Bundle","type":"batch","entry":[{'
        b'"request":{"method":"POST","url":"CodeSystem/$lookup"},'
        b'"resource":{"resourceType":"Parameters","parameter":[{'
        b'"name":"system","valueUri":"http://snomed.info/sct"},'
        b'{"name":"code","valueString":"\\ud800"}]}}]}',
    ),

]


# The batch is answered as one request, like a body over the size limit: a
# body the server cannot read is refused before any entry is processed.
@pytest.mark.parametrize(("path", "body"), _LONE_SURROGATE_ROUTES)
def test_lone_surrogate_in_body_is_a_400_operation_outcome_ev5660_1(client, path, body):
    response = client.post(
        path, content=body, headers={"Content-Type": FHIR_JSON},
    )
    assert response.status_code == 400, response.text
    assert _is_operation_outcome(response), response.text
    assert "surrogate" in response.json()["issue"][0]["diagnostics"]


def test_lone_surrogate_answer_is_negotiated_as_xml_ev5660_1(client):
    response = client.post(
        "/fhir/CodeSystem/$lookup", content=LONE_SURROGATE_CODE,
        headers={"Content-Type": FHIR_JSON, "Accept": "application/fhir+xml"},
    )
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/fhir+xml")


@pytest.mark.parametrize(
    "code",
    [
        # An escaped backslash before uD800 is the text "\ud800", not a surrogate.
        "\\\\ud800",
        # A well-formed surrogate pair is one character outside the BMP.
        "\\ud83d\\ude00",
        "44054006",
    ],
)
def test_body_strings_that_are_not_lone_surrogates_are_unaffected_ev5660_1(client, code):
    body = (
        b'{"resourceType":"Parameters","parameter":['
        + b'{"name":"system","valueUri":"http://snomed.info/sct"},'
        + b'{"name":"code","valueString":"' + code.encode() + b'"}]}'
    )
    response = client.post(
        "/fhir/CodeSystem/$lookup", content=body,
        headers={"Content-Type": FHIR_JSON},
    )
    assert response.status_code != 500, response.text
    assert response.headers["content-type"].startswith(FHIR_JSON)


# ---------------------------------------------------------------------------
# EV5661-1 (MEDIUM) — batch $closure accepts unknown parameters
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["CodeSystem/$closure", "/fhir/CodeSystem/$closure"])
@pytest.mark.parametrize(
    "extra",
    [
        [("name", "h", "valueString"), ("code", "zzz", "valueString"),
         ("system", SNOMED, "valueUri")],
        [("name", "h", "valueString"), ("bogus", "1", "valueInteger")],
    ],
)
def test_batch_closure_refuses_unknown_body_names_like_the_direct_route_ev5661_1(
    client, url, extra,
):
    resource = {
        "resourceType": "Parameters",
        "parameter": [{"name": n, k: v} for n, v, k in extra],
    }
    direct = client.post("/fhir/CodeSystem/$closure", json=resource)
    batch = client.post("/fhir", json=_batch([_entry("POST", url, resource)]))
    assert direct.status_code == 400, direct.text
    entry = batch.json()["entry"][0]
    assert entry["response"]["status"] == "400", batch.text
    outcome = entry["resource"]
    assert outcome["resourceType"] == "OperationOutcome"
    assert outcome["issue"][0]["diagnostics"] == (
        direct.json()["issue"][0]["diagnostics"]
    )


def test_batch_closure_refuses_unknown_query_names_like_the_direct_route_ev5661_1(client):
    body = _params(("name", "h"))
    direct = client.post(
        "/fhir/CodeSystem/$closure?bogus=1",
        content=json.dumps(body), headers={"Content-Type": FHIR_JSON},
    )
    batch = client.post("/fhir", json=_batch([
        _entry("POST", "CodeSystem/$closure?bogus=1", body),
    ]))
    assert direct.status_code == 400, direct.text
    entry = batch.json()["entry"][0]
    assert entry["response"]["status"] == "400", batch.text
    assert entry["resource"]["issue"][0]["diagnostics"] == (
        direct.json()["issue"][0]["diagnostics"]
    )


def test_batch_closure_declared_names_still_initialise_ev5661_1(client):
    body = _params(("name", "qc16-declared"))
    response = client.post("/fhir", json=_batch([_entry("POST", "CodeSystem/$closure", body)]))
    entry = response.json()["entry"][0]
    assert entry["response"]["status"] == "200", response.text
    assert entry["resource"]["resourceType"] == "Parameters"


def test_batch_closure_get_entry_is_still_a_404_ev5661_1(client):
    response = client.post("/fhir", json=_batch([_entry("GET", "CodeSystem/$closure?bogus=1")]))
    entry = response.json()["entry"][0]
    assert entry["response"]["status"] == "404", response.text
    assert "Unknown operation" in entry["resource"]["issue"][0]["diagnostics"]


# ---------------------------------------------------------------------------
# EV5660-2 (LOW) — advertised address from an unusable scheme or port
# ---------------------------------------------------------------------------

def _clear_address_env(monkeypatch) -> None:
    for name in ("MEDTERM4DS_API_HOST", "MEDTERM4DS_API_SCHEME", "MEDTERM4DS_FHIR_API_PORT"):
        monkeypatch.delenv(name, raising=False)


def test_scheme_that_is_not_http_or_https_is_a_named_error_ev5660_2(monkeypatch):
    _clear_address_env(monkeypatch)
    monkeypatch.setenv("MEDTERM4DS_API_HOST", "example.com")
    monkeypatch.setenv("MEDTERM4DS_API_SCHEME", "https://x")
    with pytest.raises(ValueError, match="MEDTERM4DS_API_SCHEME"):
        deployment_base_url()


def test_metadata_does_not_advertise_an_address_built_from_a_bad_scheme_ev5660_2(
    client, monkeypatch,
):
    _clear_address_env(monkeypatch)
    monkeypatch.setenv("MEDTERM4DS_API_HOST", "example.com")
    monkeypatch.setenv("MEDTERM4DS_API_SCHEME", "https://x")
    response = client.get("/fhir/metadata")
    assert response.status_code != 200, response.text
    assert "https://x" not in response.text


@pytest.mark.parametrize("host", ["example.com:0", "example.com:65536"])
def test_unusable_port_in_the_host_is_a_named_error_ev5660_2(monkeypatch, host):
    _clear_address_env(monkeypatch)
    monkeypatch.setenv("MEDTERM4DS_API_HOST", host)
    with pytest.raises(ValueError, match="MEDTERM4DS_API_HOST"):
        deployment_base_url()


def test_wildcard_ipv6_host_advertises_the_request_address_ev5660_2(client, monkeypatch):
    _clear_address_env(monkeypatch)
    monkeypatch.setenv("MEDTERM4DS_API_HOST", "::")
    response = client.get("/fhir/metadata", headers={"Host": "fhir.example.org"})
    assert response.status_code == 200, response.text
    assert response.json()["implementation"]["url"] == "http://fhir.example.org/fhir"


# ---------------------------------------------------------------------------
# EV5660-3 (LOW) — batch entry path is not percent-decoded
# ---------------------------------------------------------------------------

def _lookup_entry_url(encoded: bool) -> str:
    operation = "%24lookup" if encoded else "$lookup"
    return f"CodeSystem/{operation}?system=http%3A%2F%2Fsnomed.info%2Fsct&code=44054006"


def test_batch_entry_path_is_percent_decoded_like_the_direct_route_ev5660_3(client):
    direct = client.get("/fhir/CodeSystem/%24lookup?system=http%3A%2F%2Fsnomed.info%2Fsct&code=44054006")
    assert direct.status_code == 200, direct.text
    encoded = client.post("/fhir", json=_batch([_entry("GET", _lookup_entry_url(True))]))
    plain = client.post("/fhir", json=_batch([_entry("GET", _lookup_entry_url(False))]))
    encoded_entry = encoded.json()["entry"][0]
    assert encoded_entry["response"]["status"] == "200", encoded.text
    assert encoded_entry["resource"] == plain.json()["entry"][0]["resource"]
    assert encoded_entry["resource"]["resourceType"] == "Parameters"
    assert encoded_entry["resource"]["parameter"][0]["name"] in ("version", "name", "display")


def test_batch_entry_double_encoded_dollar_is_still_a_resource_id_ev5660_3(client):
    response = client.post("/fhir", json=_batch([_entry("GET", "CodeSystem/%2524lookup")]))
    entry = response.json()["entry"][0]
    assert entry["response"]["status"] == "404", response.text


# ---------------------------------------------------------------------------
# EV5660-1 sibling — the REST facade reads bodies through the same guard
# ---------------------------------------------------------------------------

def test_rest_facade_refuses_a_lone_surrogate_body_ev5660_1(tmp_path):
    from medterm4ds.apps.api import ApiSettings, create_app

    db_path = tmp_path / "umls.duckdb"
    _make_db(db_path)
    settings = ApiSettings(db_path=db_path, sources=("SNOMEDCT_US",), prepare_cache=False)
    with TestClient(create_app(settings), raise_server_exceptions=False) as rest:
        response = rest.post(
            "/lookup", content=LONE_SURROGATE_CODE,
            headers={"Content-Type": "application/json"},
        )
        sound = rest.post(
            "/lookup",
            content=b'{"codes":[{"source":"SNOMEDCT_US","code":"44054006"}]}',
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 400, response.text
    assert "surrogate" in response.json()["detail"]
    assert sound.status_code == 200, sound.text


# ---------------------------------------------------------------------------
# CR-004 — POST $translate honours the query string for every In parameter
# ---------------------------------------------------------------------------

ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"


def _matched_codes(payload: dict) -> list[str]:
    assert payload["resourceType"] == "Parameters", payload
    return [
        part["valueCoding"]["code"]
        for parameter in payload["parameter"]
        if parameter["name"] == "match"
        for part in parameter["part"]
        if part["name"] == "concept"
    ]


_TRANSLATE = "/fhir/ConceptMap/$translate"


def _ok(response) -> dict:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(FHIR_JSON)
    return response.json()


def test_post_translate_reads_the_query_string_for_every_input_cr004(client):
    query = {"system": SNOMED, "code": "44054006", "targetSystem": ICD10CM}
    response = client.post(_TRANSLATE, params=query, json=_params())
    assert _matched_codes(_ok(response)) == ["E11"]


def test_post_translate_body_wins_over_the_query_string_cr004(client):
    query = {"system": SNOMED, "code": "44054006", "targetSystem": ICD10CM}
    # 73211009 has no ICD-10-CM code: the body's code was the one translated.
    response = client.post(
        _TRANSLATE, params=query,
        json=_params(("system", SNOMED), ("code", "73211009")),
    )
    assert _matched_codes(_ok(response)) == []
    split = client.post(
        _TRANSLATE, params={"system": SNOMED, "code": "44054006"},
        json=_params(("targetSystem", ICD10CM)),
    )
    assert _matched_codes(_ok(split)) == ["E11"]


def test_post_translate_reverse_in_the_query_string_is_honoured_cr004(client):
    body = _params(("system", SNOMED), ("code", "44054006"), ("targetSystem", ICD10CM))
    # A reversed translation reports the source as the matched concept.
    response = client.post(_TRANSLATE, params={"reverse": "true"}, json=body)
    assert _matched_codes(_ok(response)) == ["44054006"]
    # The same answer as the GET route gives for the same inputs.
    gotten = client.get(_TRANSLATE, params={
        "system": SNOMED, "code": "44054006", "targetSystem": ICD10CM, "reverse": "true",
    })
    assert _ok(gotten) == _ok(response)
    forward = client.post(_TRANSLATE, json=body)
    assert _matched_codes(_ok(forward)) == ["E11"]
    # The body's reverse wins over the query string's.
    both = client.post(
        _TRANSLATE, params={"reverse": "true"},
        json=_params(
            ("system", SNOMED), ("code", "44054006"), ("targetSystem", ICD10CM),
            ("reverse", "false"),
        ),
    )
    assert _matched_codes(_ok(both)) == ["E11"]


def test_batch_translate_entry_reads_its_query_string_like_the_direct_route_cr004(client):
    url = (
        "ConceptMap/$translate?system=http://snomed.info/sct"
        "&code=44054006&targetSystem=http://hl7.org/fhir/sid/icd-10-cm"
    )
    response = client.post("/fhir", json=_batch([_entry("POST", url, _params())]))
    entry = response.json()["entry"][0]
    assert entry["response"]["status"] == "200"
    assert _matched_codes(entry["resource"]) == ["E11"]


# ---------------------------------------------------------------------------
# CR-006 — the patient-friendly loader reports each source once
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("present", ["icd10cm", "icd10"])
def test_patient_friendly_loader_reports_each_source_once_cr006(tmp_path, monkeypatch, present):
    from medterm4ds.apps.fhir_api import _PatientFriendlyCache

    monkeypatch.setenv("MEDTERM4DS_FHIR4PX_BASELINE", str(tmp_path))
    (tmp_path / f"patient_friendly_{present}.json").write_text(json.dumps({"E11": {"x": 1}}))
    summary = _PatientFriendlyCache().load(tmp_path)
    assert "icd10cm" in summary["loaded"]
    assert "icd10cm" not in summary["missing"]
    assert sorted(summary["loaded"] + summary["missing"]) == sorted(set(summary["loaded"] + summary["missing"]))


# ---------------------------------------------------------------------------
# CR-008 — the lone-surrogate check reads object keys too
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "body",
    [
        b'{"resourceType":"Parameters","\\ud800":[{"name":"code","valueString":"44054006"}]}',
        b'{"resourceType":"Parameters","parameter":{"\\udfff":"x"}}',
        b'{"resourceType":"Parameters","parameter":[{"name":"code","valueString":"44054006",'
        b'"\\ud800":{}}]}',
    ],
)
def test_lone_surrogate_in_an_object_key_is_refused_cr008(client, body):
    response = client.post(
        "/fhir/CodeSystem/$lookup", content=body, headers={"Content-Type": FHIR_JSON},
    )
    assert response.status_code == 400, response.text
    assert _is_operation_outcome(response), response.text
    assert "surrogate" in response.json()["issue"][0]["diagnostics"]


@pytest.mark.parametrize(
    "params",
    [
        {"system": "http://snomed.info/sct", "codeA": "\t", "codeB": "44054006"},
        {"system": "http://snomed.info/sct", "codeA": "44054006", "codeB": "   "},
        {"system": "http://snomed.info/sct", "codeA": " ", "codeB": " "},
    ],
)
def test_subsumes_whitespace_only_codes_return_400_not_500(client, params):
    response = client.get("/fhir/CodeSystem/$subsumes", params=params)
    assert response.status_code == 400, response.text
    assert _is_operation_outcome(response), response.text
    assert "non-empty string" in response.json()["issue"][0]["diagnostics"]
