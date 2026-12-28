"""QC-10 fhir-surface (v0.0.18 loop): EV5695 (EXPLORER).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

import json

import pytest
from test_ev5693_fhir import SNOMED, _entry, _post_batch, fhir_client

pytest.importorskip("fastapi")

ISA = f"{SNOMED}?fhir_vs=isa/44054006"


@pytest.fixture
def client(tmp_path):
    with fhir_client(tmp_path) as c:
        yield c




# ---------------------------------------------------------------------------
# EV5695-1 (MEDIUM) — $expand carried expansion.params, which FHIR R4 does
# not define; the spec element is expansion.parameter (name / value[x])
# ---------------------------------------------------------------------------

def test_expand_echoes_its_parameters_in_the_r4_element_ev5695_1(client):
    r = client.get("/fhir/ValueSet/$expand?filter=diabetes&count=2&offset=2")
    assert r.status_code == 200, r.text
    expansion = r.json()["expansion"]
    assert "params" not in expansion, expansion.keys()
    assert expansion["parameter"] == [
        {"name": "activeOnly", "valueBoolean": True},
        {"name": "filter", "valueString": "diabetes"},
        {"name": "offset", "valueInteger": 2},
        {"name": "count", "valueInteger": 2},
    ]


def test_expand_url_mode_echoes_a_uri_and_no_offset_at_zero_ev5695_1(client):
    r = client.get(f"/fhir/ValueSet/$expand?url={ISA}&count=3&date=2026-01")
    assert r.status_code == 200, r.text
    assert r.json()["expansion"]["parameter"] == [
        {"name": "activeOnly", "valueBoolean": True},
        {"name": "url", "valueUri": ISA},
        {"name": "date", "valueDateTime": "2026-01"},
        {"name": "count", "valueInteger": 3},
    ]


def test_expand_parameters_echo_is_the_same_in_a_batch_entry_ev5695_1(client):
    url = "ValueSet/$expand?filter=diabetes&count=2"
    direct = client.get("/fhir/" + url).json()["expansion"]["parameter"]
    r = _post_batch(client, [_entry("GET", url)])
    assert r.json()["entry"][0]["resource"]["expansion"]["parameter"] == direct


def test_expand_parameters_render_in_xml_ev5695_1(client):
    r = client.get("/fhir/ValueSet/$expand?filter=diabetes&count=2", headers={"Accept": "application/fhir+xml"})
    assert r.status_code == 200, r.text
    assert '<parameter><name value="filter"/><valueString value="diabetes"/></parameter>' in r.text
    assert '<parameter><name value="offset"/>' not in r.text
    assert "<params" not in r.text
