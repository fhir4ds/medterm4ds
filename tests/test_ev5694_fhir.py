"""QC-10 fhir-surface (v0.0.18 loop): EV5694 (HISTORIAN).

A failing regression test per issue, written before its fix. Every issue is
one request sent to the direct route and to the batch endpoint: the two
transports must answer alike.
"""

from __future__ import annotations

import json

import pytest
from test_ev5693_fhir import LOOKUP, SNOMED, _entry, _post_batch, fhir_client

pytest.importorskip("fastapi")


@pytest.fixture
def client(tmp_path):
    with fhir_client(tmp_path) as c:
        yield c

VS_URL = "http://snomed.info/sct?fhir_vs=isa/44054006"
INLINE = {"resourceType": "ValueSet", "compose": {"include": [
    {"system": SNOMED, "concept": [{"code": "73211009"}, {"code": "44054006"}]}]}}


def _parameters(*params):
    return {"resourceType": "Parameters", "parameter": list(params)}


def _batch_resource(client, method, url, resource):
    r = _post_batch(client, [_entry(method, url, resource)])
    assert r.status_code == 200, r.text
    entry = r.json()["entry"][0]
    return int(entry["response"]["status"]), entry["response"].get("outcome"), entry.get("resource")


def _direct(client, method, url, resource):
    if method == "GET":
        return client.get("/fhir/" + url)
    return client.post("/fhir/" + url, content=json.dumps(resource).encode(),
                       headers={"Content-Type": "application/fhir+json"})


def _codes(resource):
    return [c["code"] for c in resource["expansion"]["contains"]]


# ---------------------------------------------------------------------------
# EV5694-1 (MEDIUM) — the batch refused the Parameters-with-valueSet body
# ---------------------------------------------------------------------------

def test_batch_expand_honours_a_parameters_valueset_body_ev5694_1(client):
    body = _parameters({"name": "valueSet", "resource": INLINE}, {"name": "count", "valueInteger": 2})
    direct = _direct(client, "POST", "ValueSet/$expand", body)
    assert direct.status_code == 200, direct.text
    status, outcome, resource = _batch_resource(client, "POST", "ValueSet/$expand", body)
    assert status == 200, outcome
    assert outcome is None
    assert _codes(resource) == _codes(direct.json())


def test_batch_expand_still_refuses_an_unknown_body_name_ev5694_1(client):
    status, outcome, _ = _batch_resource(client, "POST", "ValueSet/$expand",
                                         _parameters({"name": "zz", "valueString": "1"}))
    assert status == 400
    assert "zz" in outcome["issue"][0]["diagnostics"]


# ---------------------------------------------------------------------------
# EV5694-2 (MEDIUM) — the batch refused version / systemVersion on ValueSet
# $validate-code where the direct route serves them as accepted no-ops
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("name", ["version", "systemVersion"])
def test_vs_validate_version_is_an_accepted_no_op_in_a_batch_ev5694_2(client, method, name):
    if method == "GET":
        url = f"ValueSet/$validate-code?system={SNOMED}&code=73211009&{name}=1"
        body = None
    else:
        url = "ValueSet/$validate-code"
        body = _parameters({"name": "system", "valueUri": SNOMED}, {"name": "code", "valueCode": "73211009"},
                           {"name": name, "valueString": "1"})
    direct = _direct(client, method, url, body)
    assert direct.status_code == 200, direct.text
    status, outcome, resource = _batch_resource(client, method, url, body)
    assert status == 200, outcome
    assert resource["parameter"][0] == {"name": "result", "valueBoolean": True}


def test_cs_lookup_still_refuses_version_in_a_batch_ev5694_2(client):
    status, outcome, _ = _batch_resource(client, "GET", LOOKUP + "&version=1", None)
    assert status == 400
    assert "version is not supported" in outcome["issue"][0]["diagnostics"]


# ---------------------------------------------------------------------------
# EV5694-3 (LOW) — the direct ValueSet $validate-code route accepted a
# malformed date where every other handler declaring `date` refuses it
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["x", "2026-1-1", "01-01-2026"])
def test_vs_validate_refuses_a_malformed_date_ev5694_3(client, bad):
    direct = _direct(client, "GET", f"ValueSet/$validate-code?system={SNOMED}&code=73211009&date={bad}", None)
    assert direct.status_code == 400, direct.text
    assert direct.json()["issue"][0]["diagnostics"].startswith(f"Invalid date value '{bad}'")
    body = _parameters({"name": "system", "valueUri": SNOMED}, {"name": "code", "valueCode": "73211009"},
                       {"name": "date", "valueString": bad})
    direct = _direct(client, "POST", "ValueSet/$validate-code", body)
    assert direct.status_code == 400, direct.text
    status, outcome, _ = _batch_resource(client, "POST", "ValueSet/$validate-code", body)
    assert status == 400
    assert outcome["issue"][0]["diagnostics"] == direct.json()["issue"][0]["diagnostics"]


def test_vs_validate_keeps_a_well_formed_date_ev5694_3(client):
    direct = _direct(client, "GET", f"ValueSet/$validate-code?system={SNOMED}&code=73211009&date=2026-01", None)
    assert direct.status_code == 200, direct.text
