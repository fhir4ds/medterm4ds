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
