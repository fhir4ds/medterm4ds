"""Every surface against a ``lookup.duckdb``.

A default ``pip install`` provisions this database (``mt.connect()`` with no
path) and the terminology demo Space ships one. It has no prepared schema, so
it is the database where code written against the prepared one fails. Each
test here passed on a prepared database while the same call failed on this
one in v0.0.16.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from slim_lookup_fixture import NDC, assert_lookup_schema, build_lookup_db

from medterm4ds.services.search import SearchService

SCT = "http://snomed.info/sct"
ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"


@pytest.fixture(scope="module")
def slim(tmp_path_factory) -> Path:
    db = build_lookup_db(tmp_path_factory.mktemp("lookup") / "lookup.duckdb")
    assert_lookup_schema(db)
    return db


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch, slim: Path):
    monkeypatch.setenv("MEDTERM4DS_DB", str(slim))
    monkeypatch.delenv("MEDTERM4DS_UMLS_DB", raising=False)
    monkeypatch.delenv("MEDTERM4DS_ANCESTOR_FALLBACK", raising=False)
    yield slim


def _fhir_client(slim: Path):
    from starlette.testclient import TestClient

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    app = create_fhir_app(FhirApiSettings(db_path=slim, prepare_cache=False))
    return TestClient(app)


class TestPythonFacade:
    def test_lookup_answers_for_every_source(self, env):
        import medterm4ds as mt

        terms = mt.connect(str(env))
        try:
            expected = {
                ("SNOMEDCT_US", "44054006"): "Diabetes mellitus type 2 (disorder)",
                ("ICD10CM", "E11.9"): "Type 2 diabetes mellitus with hyperglycemia",
                ("ICD10PCS", "021009W"): "Bypass Coronary Artery",
                ("RXNORM", "6809"): "metFORMIN",
                ("LNC", "2345-7"): "Glucose [Mass/volume] in Serum or Plasma",
                ("HCPCS", "G0008"): "Administration of influenza virus vaccine",
                ("CVX", "140"): "Influenza, split virus, trivalent, injectable, preservative free",
            }
            for (source, code), name in expected.items():
                assert terms.lookup(source, code).name == name, (source, code)
            assert terms.lookup("SNOMEDCT_US", "NOPE999") is None
        finally:
            terms.close()

    def test_an_ndc_resolves_to_its_rxnorm_concept(self, env):
        import medterm4ds as mt

        terms = mt.connect(str(env))
        try:
            for ndc in (NDC, "00093-7267-10"):
                row = terms.resolve("NDC", ndc)
                assert (row.status, row.resolved.source, row.resolved.code) == (
                    "ndc_resolved", "RXNORM", "6809",
                )
                assert terms.lookup("NDC", ndc).code.as_pair() == ("RXNORM", "6809")
            unknown = terms.resolve("NDC", "99999-9999-99")
            assert (unknown.status, unknown.resolved) == ("not_found", None)
        finally:
            terms.close()

    def test_hierarchy_walks_the_raw_edges(self, env):
        import medterm4ds as mt

        terms = mt.connect(str(env))
        try:
            # Type 2 diabetes is a kind of diabetes mellitus: one direction.
            assert [r.target.code for r in terms.parents("SNOMEDCT_US", "44054006")] == ["73211009"]
            assert [r.target.code for r in terms.children("SNOMEDCT_US", "73211009")] == ["44054006"]
            assert terms.parents("SNOMEDCT_US", "73211009") == []
            assert terms.children("SNOMEDCT_US", "44054006") == []
            assert [r.target.code for r in terms.ancestors("SNOMEDCT_US", "111", max_depth=2)] == ["222", "333"]
        finally:
            terms.close()

    def test_map_follows_the_shared_concept(self, env):
        import medterm4ds as mt

        terms = mt.connect(str(env))
        try:
            rows = terms.map("ICD10CM", "E11.9", target_sources=["SNOMEDCT_US"])
            assert [(m.target.source, m.target.code) for m in rows] == [("SNOMEDCT_US", "44054006")]
        finally:
            terms.close()

    def test_patient_friendly_names_outside_loinc(self, env):
        import medterm4ds as mt

        terms = mt.connect(str(env))
        try:
            row = terms.patient_friendly("RXNORM", "860977")
            # The legacy resolver: no group or ingredient rows in this database.
            assert (row.match_type, row.name) == (
                "original", "24 HR Metformin Hydrochloride 500 mg Extended Release Oral Tablet",
            )
            row = terms.patient_friendly("SNOMEDCT_US", "44054006")
            assert (row.match_type, row.name) == (
                "original", "Type 2 Diabetes Mellitus with Hyperglycemia",
            )
        finally:
            terms.close()

    def test_loinc_patient_friendly_names_need_the_prepared_schema(self, env):
        """Documented: the message names the command that adds the tables."""
        import medterm4ds as mt

        terms = mt.connect(str(env))
        try:
            with pytest.raises(NotImplementedError, match="medterm4ds data prepare-derived"):
                terms.patient_friendly("LNC", "2345-7")
        finally:
            terms.close()

    def test_source_stats_sample_and_ttys(self, env):
        import medterm4ds as mt

        terms = mt.connect(str(env))
        try:
            assert {s.source for s in terms.source_stats()} == {
                "SNOMEDCT_US", "ICD10CM", "ICD10PCS", "RXNORM", "LNC", "HCPCS", "CVX",
            }
            assert terms.sample_codes(per_source=1)
            assert [info.tty for info in terms.code_ttys("SNOMEDCT_US", "44054006")] == ["PT"]
        finally:
            terms.close()


class TestSearchAndExtraction:
    @pytest.fixture()
    def service(self, env, monkeypatch):
        from medterm4ds.services.search import get_search_service

        return get_search_service()

    def test_every_mode_finds_a_direct_hit(self, service):
        assert service.lexical("metformin", count=3)
        assert service.semantic("metformin", count=3)
        assert service.hybrid("metformin", count=3)
        assert service.canonical("metformin", count=3)[0].anchor_code == "6809"

    @pytest.mark.parametrize("query", ["warmup", "zzzqxv nonsensical phrase"])
    def test_a_canonical_miss_reaches_the_fallback_and_answers(self, service, env, monkeypatch, query):
        reached: list = []
        real = SearchService._ancestor_fallback

        def spy(self, *args, **kwargs):
            reached.append(args[0])
            return real(self, *args, **kwargs)

        monkeypatch.setattr(SearchService, "_ancestor_fallback", spy)
        assert service.canonical(query, count=3) == []
        assert reached == [query]

    def test_extract_codes_a_note(self, env):
        import medterm4ds as mt

        rows = mt.extract("Patient has type 2 diabetes.", mode="canonical")
        assert [(c.code, c.source) for c in rows] == [("44054006", "SNOMEDCT_US")]


class TestFhirServer:
    def test_lookup_and_validate_code(self, env):
        client = _fhir_client(env)
        with client:
            response = client.get("/fhir/CodeSystem/$lookup", params={"system": SCT, "code": "44054006"})
            assert response.status_code == 200
            assert client.get(
                "/fhir/CodeSystem/$lookup", params={"system": SCT, "code": "NOPE999"},
            ).status_code == 400
            assert client.get(
                "/fhir/CodeSystem/$validate-code", params={"system": ICD10CM, "code": "E11.9"},
            ).status_code == 200

    def test_hierarchy_operations(self, env):
        client = _fhir_client(env)
        with client:
            def outcome_of(code_a: str, code_b: str) -> str:
                response = client.get(
                    "/fhir/CodeSystem/$subsumes", params={"system": SCT, "codeA": code_a, "codeB": code_b},
                )
                return response.json()["parameter"][0]["valueCode"]

            assert outcome_of("73211009", "44054006") == "subsumes"
            assert outcome_of("44054006", "73211009") == "subsumed-by"
            assert client.get(
                "/fhir/ConceptMap/$translate",
                params={"system": SCT, "code": "44054006", "targetSystem": ICD10CM},
            ).status_code == 200

    @pytest.mark.parametrize("query", ["metformin", "warmup"])
    def test_search_answers_for_a_hit_and_a_miss(self, env, query):
        client = _fhir_client(env)
        with client:
            response = client.get(
                "/fhir/CodeSystem/$search",
                params={"query": query, "searchMode": "canonical", "count": 3},
            )
            assert response.status_code == 200, response.text
            assert response.json()["resourceType"] == "Bundle"

    def test_extract_answers(self, env):
        client = _fhir_client(env)
        with client:
            response = client.get(
                "/fhir/CodeSystem/$extract", params={"text": "Patient has type 2 diabetes."},
            )
            assert response.status_code == 200, response.text
            assert [e["resource"]["code"] for e in response.json()["entry"]] == ["44054006"]


class TestRestServer:
    def test_lookup_and_patient_friendly_names(self, env):
        from starlette.testclient import TestClient

        from medterm4ds.apps.api import ApiSettings, create_app

        app = create_app(ApiSettings(db_path=env, prepare_cache=False))
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            response = client.post("/lookup", json={"codes": [{"source": "SNOMEDCT_US", "code": "44054006"}]})
            assert response.status_code == 200
            assert response.json()["results"][0]["name"] == "Diabetes mellitus type 2 (disorder)"
            response = client.post("/patient-friendly", json={"codes": [{"source": "RXNORM", "code": "860977"}]})
            assert response.status_code == 200, response.text

    def test_loinc_patient_friendly_names_answer_501(self, env):
        from starlette.testclient import TestClient

        from medterm4ds.apps.api import ApiSettings, create_app

        app = create_app(ApiSettings(db_path=env, prepare_cache=False))
        with TestClient(app) as client:
            response = client.post("/patient-friendly", json={"codes": [{"source": "LNC", "code": "2345-7"}]})
            assert response.status_code == 501


class TestMcpServer:
    def test_tools_answer(self, env):
        from medterm4ds.apps.mcp import McpRuntime, McpSettings

        runtime = McpRuntime(McpSettings(db_path=env, prepare_cache=False))
        runtime.open()
        try:
            assert runtime.lookup_code(code="44054006", source="SNOMEDCT_US")["name"] == (
                "Diabetes mellitus type 2 (disorder)"
            )
            assert runtime.search_names(query="glucose", limit=3)["results"]
        finally:
            runtime.close()


class TestSpaceWarmUp:
    def test_the_warm_up_reports_no_error(self, env, monkeypatch):
        """The Space reported ``canonical_warm_error`` on v0.0.16."""
        import medterm4ds.services.extraction as extraction_mod
        import medterm4ds.services.search as search_mod

        search_mod.reset_search_service()
        deploy_dir = Path(__file__).resolve().parents[1] / "deploy" / "hf-spaces" / "terminology-demo"
        monkeypatch.syspath_prepend(str(deploy_dir))
        spec = importlib.util.spec_from_file_location("slim_demo_app", deploy_dir / "demo_app.py")
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        finally:
            sys.path.remove(str(deploy_dir))
            sys.modules.pop("athena_concept_map", None)
        app = module.FastAPI()
        module._warm_up(app, module._begin_warm(app))
        assert extraction_mod.get_extraction_service() is not None
        assert getattr(app.state, "warm_error", None) is None
        assert app.state.search_ready is True
        assert getattr(app.state, "canonical_warm_error", None) is None
