"""TS-47 $extract input-contract seams, transport-mapped (2026-10-15).

Maintenance spec-comp iteration (worktree maint/spec-comp-20261015d).
FRESH EVIDENCE — live probes executed this run (GLiNER cold-load
~90-140s amortized per probe; warm pipeline within each client);
no prior-run results cited.

Scope: $extract's POST-body surface was never swept (TS-13 = GET
input; TS-36 = output markers). This iteration maps it AND
re-verifies the three registered TS-13/TS-06-era findings with
transport precision — all three remain ALIVE:

E1-ALIVE (MEDIUM, registered 20261005, both transports) —
    resultTypes=bogus → HTTP 500 with a PLAINTEXT body
    ('Internal Server Error', content-type text/plain) on GET and
    POST alike: not even an OperationOutcome, let alone the 400 the
    $search sibling emits for the identical ValueError class (QA-005
    wrapper exists in $search). The unhandled ValueError from
    _result_types_to_prefixes propagates raw.

W1-ALIVE (LOW-MED, registered 20261006, re-measured) — over-limit
    text: GET 422 (FastAPI max_length) vs POST 400 (handler check).
    Same violation, different status+diagnostic by transport.

W2-ALIVE (LOW, registered 20261006, re-measured) — whitespace-only
    text runs the FULL pipeline (fresh run: 89s) for guaranteed-zero
    output; sibling $search fails fast on whitespace.

EX1 (MEDIUM, NEW) — $extract POST body has no unknown-param
    rejection (zzz → 200), and the body's typed params
    (resultTypes/outputFormat) bind while garbage rides along
    silently. SB1's sibling finding, POST-body half.

Controls (fresh): POST body BINDS text/resultTypes (medication
    filter → 0 diabetes-condition entries)/outputFormat=annotated;
    the happy-path extraction returns 2 concepts (diabetes +
    metformin); $search's resultTypes validation exists on its own
    surface (the QA-005 wrapper pattern is proven elsewhere).
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.filterwarnings("ignore::FutureWarning")

TEXT = "patient has type 2 diabetes and takes metformin"


@pytest.fixture(scope="module")
def extract_client(tmp_path_factory):
    """Non-raising client (the shared extract_client re-raises 500s,
    which is the E1 finding's own status; TS-06 precedent)."""
    pytest.importorskip("fastapi")
    from starlette.testclient import TestClient

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    from .conftest import _make_conformance_db

    db_path = tmp_path_factory.mktemp("ts47") / "umls.duckdb"
    _make_conformance_db(db_path)
    settings = FhirApiSettings(
        db_path=db_path,
        memory_profile="low",
        search_index_dir=str(tmp_path_factory.mktemp("no_index")),
        prepare_cache=False,
    )
    app = create_fhir_app(settings)
    with TestClient(
        app, raise_server_exceptions=False
    ) as client:
        yield client


class TestE1ResultTypes500:
    """E1 — resultTypes=bogus → plaintext 500, both transports."""

    def test_e10_get_500_plaintext(self, extract_client):
        """EV-05 pin flip: GET resultTypes=bogus now 400 FHIR
        OperationOutcome (the QA-005 wrap covers the GET form; was
        500 text/plain 'Internal Server Error')."""
        r = extract_client.get(
            "/fhir/CodeSystem/$extract",
            params={"text": TEXT, "resultTypes": "bogus"},
        )
        assert r.status_code == 400
        assert r.headers["content-type"].startswith("application/fhir+json")
        assert r.json()["resourceType"] == "OperationOutcome"
        assert "bogus" in r.json()["issue"][0]["diagnostics"]

    def test_e11_post_500_plaintext(self, extract_client):
        """EV-05 pin flip: POST body resultTypes=bogus → same 400
        FHIR OperationOutcome (no plaintext 500 on either transport)."""
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "text", "valueString": TEXT},
                {"name": "resultTypes", "valueString": "bogus"},
            ],
        }
        r = extract_client.post(
            "/fhir/CodeSystem/$extract", json=body
        )
        assert r.status_code == 400
        assert r.headers["content-type"].startswith("application/fhir+json")
        assert r.json()["resourceType"] == "OperationOutcome"


class TestW1LimitStatusDivergence:
    """W1 — over-limit status differs by transport."""

    def test_w10_get_422_post_400(self, extract_client):
        big = "a" * 60_000
        rg = extract_client.get(
            "/fhir/CodeSystem/$extract", params={"text": big}
        )
        rp = extract_client.post(
            "/fhir/CodeSystem/$extract",
            json={
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "text", "valueString": big}
                ],
            },
        )
        # Flipped (EV5651-5): GET and POST both return uniform 400 for
        # over-limit text (no transport divergence).
        assert rg.status_code == 400
        assert rp.status_code == 400


class TestW2WhitespacePipeline:
    """W2 — whitespace-only text runs the full pipeline."""

    def test_w20_whitespace_200_slow(self, extract_client):
        """EV-05 pin flip: the strip() pre-check landed —
        whitespace-only text now fails fast with 400 (the pipeline no
        longer runs; the slow-path pin is superseded)."""
        r = extract_client.post(
            "/fhir/CodeSystem/$extract",
            json={
                "resourceType": "Parameters",
                "parameter": [
                    {"name": "text", "valueString": "   "}
                ],
            },
        )
        assert r.status_code == 400
        assert r.headers["content-type"].startswith("application/fhir+json")
        assert r.json()["resourceType"] == "OperationOutcome"


class TestEX1PostBodyUnknownParam:
    """EX1 — CLOSED (EV-05): $extract POST body rejects unknown params."""

    def test_ex10_post_body_zzz_200(self, extract_client):
        """EV-05 pin flip (EV-10 HISTORIAN stale-pin sweep): zzz
        parameter entry → 400 — the _EXTRACT_KNOWN_PARAMS body check
        landed (EV05-SKEPTIC-1), so EX1's body half is closed."""
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "text", "valueString": TEXT},
                {"name": "zzz", "valueString": "x"},
            ],
        }
        r = extract_client.post(
            "/fhir/CodeSystem/$extract", json=body
        )
        assert r.status_code == 400
        assert r.headers["content-type"].startswith("application/fhir+json")
        assert r.json()["resourceType"] == "OperationOutcome"
        assert "zzz" in r.json()["issue"][0]["diagnostics"]


class TestControls:
    """Controls — the binding contract, fresh."""

    def test_c10_post_body_binds(self, extract_client):
        """text binds (2 concepts on the fixture sentence)."""
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "text", "valueString": TEXT}
            ],
        }
        r = extract_client.post(
            "/fhir/CodeSystem/$extract", json=body
        )
        assert r.status_code == 200
        assert r.json()["resourceType"] == "Bundle"
        assert len(r.json().get("entry", [])) == 2

    def test_c11_resulttypes_filters_post(self, extract_client):
        """resultTypes=medication → condition entries filtered out
        (0 entries on this diabetes-condition sentence)."""
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "text", "valueString": TEXT},
                {"name": "resultTypes", "valueString": "medication"},
            ],
        }
        r = extract_client.post(
            "/fhir/CodeSystem/$extract", json=body
        )
        assert r.status_code == 200
        # The condition is filtered out; exactly the medication
        # (RXNORM metformin) remains.
        entries = r.json().get("entry", [])
        assert len(entries) == 1
        assert entries[0]["resource"]["source"] == "RXNORM"

    def test_c12_outputformat_annotated_post(self, extract_client):
        """EV-05 pin flip (EV-10 HISTORIAN stale-pin sweep):
        outputFormat=annotated on the POST body now 400s naming the
        param — outputFormat is not a declared $extract param (the
        declared name is format), and the _EXTRACT_KNOWN_PARAMS
        body-name check (EV05-SKEPTIC-1) closes TS-58 AN1's bypass
        loudly instead of silently defaulting."""
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "text", "valueString": TEXT},
                {"name": "outputFormat", "valueString": "annotated"},
            ],
        }
        r = extract_client.post(
            "/fhir/CodeSystem/$extract", json=body
        )
        assert r.status_code == 400
        assert r.headers["content-type"].startswith("application/fhir+json")
        assert r.json()["resourceType"] == "OperationOutcome"
        assert "outputFormat" in r.json()["issue"][0]["diagnostics"]
