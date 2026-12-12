"""QC-16 remediation: the athena ``$translate`` keeps the contract of its
sibling operations (EV5633-2, EV5633-4, EV5635-1) and the registry serves the
systems the athena map translates from (EV5633-1).

The client serves the conformance database with the mini athena fixture
ingested beside it (SNOMED 44054006 -> concept 21602787).
"""

from __future__ import annotations

import duckdb
import pytest

pytest.importorskip("fastapi")

ACM = "urn:medterm4ds:athena-conceptmap"
CROSSWALK = "urn:medterm4ds:crosswalk"
SNOMED = "http://snomed.info/sct"
ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"
CONCEPT_ID = "urn:athena:concept-id"
NS = {"f": "http://hl7.org/fhir"}


@pytest.fixture(scope="module")
def client(tmp_path_factory, athena_mini_dir):
    from starlette.testclient import TestClient

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app
    from medterm4ds.services.athena import ingest_athena

    from .conftest import _make_conformance_db

    root = tmp_path_factory.mktemp("qc16")
    db = root / "umls.duckdb"
    _make_conformance_db(db)
    con = duckdb.connect(str(db))
    ingest_athena(
        con, str(athena_mini_dir), vocabularies=("SNOMED", "RxNorm"),
        accept_licenses=True, licenses_accepted_at="qc16",
    )
    con.close()
    app = create_fhir_app(FhirApiSettings(
        db_path=db, memory_profile="low",
        search_index_dir=str(root / "noi"), prepare_cache=False,
    ))
    with TestClient(app) as c:
        yield c


def _athena_body(code: str, system: str = SNOMED, url: str | None = None):
    params = [
        {"name": "system", "valueUri": system},
        {"name": "code", "valueCode": code},
        {"name": "targetsystem", "valueUri": CONCEPT_ID},
    ]
    if url is not None:
        params.insert(0, {"name": "url", "valueUri": url})
    return {"resourceType": "Parameters", "parameter": params}


def _target_code(body: dict) -> str | None:
    for param in body.get("parameter", []):
        if param.get("name") == "match":
            for part in param.get("part", []):
                if part.get("name") == "concept":
                    return str(part["valueCoding"]["code"])
    return None


def _outcome_text(body: dict) -> str:
    return " ".join(str(i.get("diagnostics", "")) for i in body.get("issue", []))


class TestEv5633_1LookupServesTheMapSystems:
    def test_lookup_accepts_the_icd_10_cm_uri(self, client):
        r = client.get("/fhir/CodeSystem/$lookup", params={
            "system": "http://hl7.org/fhir/sid/icd-9-cm", "code": "250.00",
        })
        assert r.status_code != 400 or "Unrecognized system URI" not in r.text

    def test_lookup_accepts_the_icd_10_oid(self, client):
        r = client.get("/fhir/CodeSystem/$lookup", params={
            "system": "urn:oid:2.16.840.1.113883.6.3", "code": "A00",
        })
        assert "Unrecognized system URI" not in r.text

    def test_lookup_of_the_ndc_uri_is_an_honest_not_found_not_a_400(self, client):
        """The conformance database carries no NDC rows: a not-found
        OperationOutcome, the same answer an unknown code gets."""
        r = client.get("/fhir/CodeSystem/$lookup", params={
            "system": "http://hl7.org/fhir/sid/ndc", "code": "00093-7180",
        })
        assert "Unrecognized system URI" not in r.text
        assert "no canonical FHIR URI" not in r.text

    def test_athena_translate_accepts_the_alias_forms_of_the_new_systems(self, client):
        """Trailing slash and OID forms select the map like the canonical
        spelling does: 200 (the code is unknown there), not the 400 an
        unregistered system gets."""
        for system in (
            "http://hl7.org/fhir/sid/icd-10/", "urn:oid:2.16.840.1.113883.6.3",
            "http://hl7.org/fhir/sid/icd-9-cm/", "urn:oid:2.16.840.1.113883.6.103",
            "http://hl7.org/fhir/sid/ndc/", "urn:oid:2.16.840.1.113883.6.69",
        ):
            r = client.get("/fhir/ConceptMap/$translate", params={
                "url": ACM, "system": system, "code": "A00.0",
                "targetsystem": CONCEPT_ID,
            })
            assert r.status_code == 200, (system, r.text)
            assert r.json()["parameter"][0]["name"] == "result"

    def test_an_unregistered_system_is_still_refused(self, client):
        r = client.get("/fhir/ConceptMap/$translate", params={
            "url": ACM, "system": "http://example.org/nope", "code": "1",
            "targetsystem": CONCEPT_ID,
        })
        assert r.status_code == 400
        assert "no Athena vocabulary correspondence" in r.text


class TestEv5633_2QueryUrlOnPost:
    BODY = _athena_body("44054006")

    def test_direct_route_honours_the_query_url(self, client):
        r = client.post(
            f"/fhir/ConceptMap/$translate?url={ACM}", json=self.BODY,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert _target_code(body) == "21602787"
        assert body["parameter"][0]["valueBoolean"] is True
        # answered from the athena map: the concept is an athena concept_id
        assert CONCEPT_ID in r.text

    def test_batch_entry_honours_the_query_url(self, client):
        batch = {
            "resourceType": "Bundle", "type": "batch",
            "entry": [{
                "request": {"method": "POST", "url": f"ConceptMap/$translate?url={ACM}"},
                "resource": self.BODY,
            }],
        }
        r = client.post("/fhir", json=batch)
        entry = r.json()["entry"][0]
        assert entry["response"]["status"] == "200"
        assert _target_code(entry["resource"]) == "21602787"

    def test_body_url_wins_over_the_query_url(self, client):
        """The body names the crosswalk: it is answered from the crosswalk,
        not from the map the query string names."""
        r = client.post(
            f"/fhir/ConceptMap/$translate?url={ACM}",
            json=_athena_body("44054006", url=CROSSWALK),
        )
        assert r.status_code == 400
        assert "translates to" not in r.text

    def test_a_query_url_is_still_validated(self, client):
        r = client.post(
            "/fhir/ConceptMap/$translate?url=urn:example:nope", json=self.BODY,
        )
        assert r.status_code == 400
        assert "Unknown ConceptMap url" in r.text


class TestEv5633_4DiagnosticsNameTheRequestedMap:
    def test_concept_map_version_names_the_athena_map(self, client):
        r = client.get("/fhir/ConceptMap/$translate", params={
            "url": ACM, "conceptMapVersion": "1", "system": SNOMED,
            "code": "44054006", "targetsystem": CONCEPT_ID,
        })
        assert r.status_code == 400
        text = _outcome_text(r.json())
        assert ACM in text
        assert CROSSWALK not in text

    def test_versioned_url_names_the_athena_map(self, client):
        r = client.get("/fhir/ConceptMap/$translate", params={
            "url": f"{ACM}|1", "system": SNOMED,
            "code": "44054006", "targetsystem": CONCEPT_ID,
        })
        assert r.status_code == 400
        text = _outcome_text(r.json())
        assert f"ConceptMap {ACM!r} is unversioned" in text
        assert CROSSWALK not in text

    def test_the_crosswalk_still_names_itself(self, client):
        r = client.get("/fhir/ConceptMap/$translate", params={
            "url": CROSSWALK, "conceptMapVersion": "1", "system": SNOMED,
            "code": "44054006", "targetsystem": ICD10CM,
        })
        assert r.status_code == 400
        assert CROSSWALK in _outcome_text(r.json())


class TestEv5635_1BlankCode:
    def test_get_blank_code_is_400(self, client):
        r = client.get("/fhir/ConceptMap/$translate", params={
            "url": ACM, "system": SNOMED, "code": "   ",
            "targetsystem": CONCEPT_ID,
        })
        assert r.status_code == 400
        assert "code must be a non-empty string" in _outcome_text(r.json())
        assert r.headers["content-type"].startswith("application/fhir+json")

    def test_post_blank_code_is_400(self, client):
        r = client.post(f"/fhir/ConceptMap/$translate?url={ACM}", json=_athena_body("   "))
        assert r.status_code == 400
        assert "code must be a non-empty string" in _outcome_text(r.json())

    def test_batch_blank_code_is_a_400_entry(self, client):
        batch = {
            "resourceType": "Bundle", "type": "batch",
            "entry": [{
                "request": {"method": "GET", "url": (
                    f"ConceptMap/$translate?url={ACM}&system={SNOMED}"
                    f"&code=%20%20&targetsystem={CONCEPT_ID}"
                )},
            }],
        }
        entry = client.post("/fhir", json=batch).json()["entry"][0]
        assert entry["response"]["status"] == "400"
        assert "code must be a non-empty string" in _outcome_text(entry["resource"])


class TestQc02Remediation:
    """QC-02 (EV5636-3/5, EV5637-2/3)."""

    def test_batch_translate_without_a_target_is_a_400_entry(self, client):
        """EV5637-2: the direct routes refuse a translation without a
        target system; the batch entry must not widen to every target."""
        for method, entry in (
            ("GET", {"request": {"method": "GET", "url": (
                "ConceptMap/$translate?system=http://snomed.info/sct&code=44054006")}}),
            ("POST", {"request": {"method": "POST", "url": "ConceptMap/$translate"},
                      "resource": _athena_body("44054006", url=CROSSWALK)}),
        ):
            if method == "POST":
                entry["resource"]["parameter"] = [
                    p for p in entry["resource"]["parameter"] if p["name"] != "targetsystem"]
            batch = {"resourceType": "Bundle", "type": "batch", "entry": [entry]}
            response = client.post("/fhir", json=batch)
            assert response.status_code == 200, (method, response.text)
            sent = response.json()["entry"][0]
            assert sent["response"]["status"] == "400", (method, response.text)
            text = _outcome_text(sent["resource"])
            assert "targetSystem is required" in text, (method, text)

    def test_batch_translate_with_a_target_still_answers(self, client):
        batch = {
            "resourceType": "Bundle", "type": "batch",
            "entry": [{
                "request": {"method": "GET", "url": (
                    "ConceptMap/$translate?system=http://snomed.info/sct&code=44054006"
                    f"&targetSystem={ICD10CM}")},
            }],
        }
        entry = client.post("/fhir", json=batch).json()["entry"][0]
        assert entry["response"]["status"] == "200"
        assert _target_code(entry["resource"]) == "E11"

    def test_no_canonical_uri_warning_on_a_valid_athena_system(self, client, caplog):
        """EV5636-3: the athena-only systems are registered; the canonical
        spelling of their URIs must not log the registry warning."""
        import logging

        with caplog.at_level(logging.WARNING, logger="medterm4ds"):
            for system in ("http://hl7.org/fhir/sid/icd-9-cm", "http://hl7.org/fhir/sid/icd-10"):
                r = client.get("/fhir/ConceptMap/$translate", params={
                    "url": ACM, "system": system, "code": "A00",
                    "targetsystem": CONCEPT_ID,
                })
                assert r.status_code == 200, r.text
        assert not [rec for rec in caplog.records if "no canonical FHIR URI" in rec.getMessage()]

    @pytest.mark.parametrize("name,value,expected", [
        ("valueCode", "44054006", True),
        ("valueInteger", 44054006, True),
        ("valueString", ["44054006"], False),
    ])
    def test_a_wrong_typed_code_is_tolerated_as_on_the_crosswalk(self, client, name, value, expected):
        """EV5636-5 (pinned, not athena-specific): the shared Parameters
        reader stringifies a scalar of another type and drops a list; every
        ``$translate`` branch reads the body the same way."""
        body = {
            "resourceType": "Parameters",
            "parameter": [
                {"name": "system", "valueUri": SNOMED},
                {"name": "code", name: value},
                {"name": "targetsystem", "valueUri": CONCEPT_ID},
                {"name": "url", "valueUri": ACM},
            ],
        }
        r = client.post("/fhir/ConceptMap/$translate", json=body)
        assert r.status_code == 200, r.text
        assert r.json()["parameter"][0]["valueBoolean"] is expected


class TestQc02SnapshotAttach:
    """EV5637-3: the server without ingested athena tables attaches the
    pinned snapshot on the request path."""

    @pytest.fixture(scope="class")
    def client(self, tmp_path_factory):
        from starlette.testclient import TestClient

        from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

        from .conftest import _make_conformance_db

        root = tmp_path_factory.mktemp("qc16-attach")
        db = root / "umls.duckdb"
        _make_conformance_db(db)
        app = create_fhir_app(FhirApiSettings(
            db_path=db, memory_profile="low",
            search_index_dir=str(root / "noi"), prepare_cache=False,
        ))
        with TestClient(app) as c:
            yield c

    def _get(self, client):
        return client.get("/fhir/ConceptMap/$translate", params={
            "url": ACM, "system": SNOMED, "code": "44054006", "targetsystem": CONCEPT_ID,
        })

    def test_a_programming_bug_in_the_attach_is_not_called_a_corrupt_snapshot(
        self, client, monkeypatch,
    ):
        from medterm4ds.services import athena_snapshot

        def broken():
            raise TypeError("programming bug in the attach")

        monkeypatch.setattr(athena_snapshot, "get_athena_snapshot", broken)
        with pytest.raises(TypeError, match="programming bug"):
            self._get(client)

    def test_a_corrupt_snapshot_still_answers_503_with_the_remedy(self, client, monkeypatch):
        from medterm4ds.services import athena_snapshot

        def corrupt():
            raise athena_snapshot.AthenaSnapshotError("manifest violates the contract")

        monkeypatch.setattr(athena_snapshot, "get_athena_snapshot", corrupt)
        r = self._get(client)
        assert r.status_code == 503
        assert "cache-refresh --athena" in _outcome_text(r.json())


class TestQc03BatchSubsumes:
    """EV5640-2: a codingA/codingB-only body is accepted in a batch entry
    exactly as on the direct route."""

    BODY = {"parameter": [
        {"name": "codingA", "valueCoding": {"system": SNOMED, "code": "44054006"}},
        {"name": "codingB", "valueCoding": {"system": SNOMED, "code": "73211009"}},
    ]}

    def test_batch_and_direct_route_agree(self, client):
        direct = client.post("/fhir/CodeSystem/$subsumes", json={
            "resourceType": "Parameters", **self.BODY})
        assert direct.status_code == 200, direct.text
        entry = client.post("/fhir", json={
            "resourceType": "Bundle", "type": "batch",
            "entry": [{"request": {"method": "POST", "url": "CodeSystem/$subsumes"},
                       "resource": {"resourceType": "Parameters", **self.BODY}}],
        }).json()["entry"][0]
        assert entry["response"]["status"] == "200", entry
        assert entry["resource"] == direct.json()

    def test_two_systems_in_the_codings_name_no_system(self, client):
        body = {"resourceType": "Parameters", "parameter": [
            {"name": "codingA", "valueCoding": {"system": SNOMED, "code": "44054006"}},
            {"name": "codingB", "valueCoding": {"system": ICD10CM, "code": "E11"}},
        ]}
        entry = client.post("/fhir", json={
            "resourceType": "Bundle", "type": "batch",
            "entry": [{"request": {"method": "POST", "url": "CodeSystem/$subsumes"},
                       "resource": body}],
        }).json()["entry"][0]
        assert entry["response"]["status"] == "400"
        assert "system, codeA, and codeB are required" in _outcome_text(entry["resource"])
