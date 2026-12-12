"""QC-07 extract regressions (EV5651 SKEPTIC, EV5652 HISTORIAN, EV5653 EXPLORER).

Resolution tests run on hand-built spans with a routing search stub (no
model, no network). The FHIR and environment tests run in-process or in a
fresh interpreter, never against the live stack.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

from medterm4ds.services import extraction as ex
from medterm4ds.services.extraction import ExtractionService, FilteredSpan
from medterm4ds.services.search import CanonicalSearchResult


def _anchor(cid: str, score: float, system: str = "SNOMEDCT_US") -> CanonicalSearchResult:
    """Stub canonical result; ``VAL-<type>-<system>-<code>`` ids carry their code."""
    segments = cid.split("-")
    grade = "exact" if score > 0.95 else "probable" if score > 0.80 else "possible"
    return CanonicalSearchResult(
        canonical_id=cid, domain=[], anchor_system=system,
        anchor_code="-".join(segments[3:]), patient_friendly_name=cid, score=score,
        match_grade=grade, matched_via_code="stub", matched_via_display="stub",
        total_member_count=1,
    )

REPO = Path(__file__).resolve().parents[1]


class _RoutingSearch:
    """canonical() keyed "query|types" ("*" unfiltered); canonical_batch is unfiltered."""

    def __init__(self, routes: dict[str, list]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    @staticmethod
    def _key(query: str, result_types) -> str:
        if result_types is None:
            return f"{query}|*"
        types = [result_types] if isinstance(result_types, str) else list(result_types)
        return f"{query}|{','.join(sorted(t.lower() for t in types))}"

    def canonical(self, query, *, result_types=None, **_kwargs):
        key = self._key(query, result_types)
        self.calls.append(key)
        return self.routes.get(key, [])

    def canonical_batch(self, queries, **_kwargs):
        keys = [f"{q}|*" for q in queries]
        self.calls.extend(keys)
        return [self.routes.get(key, []) for key in keys]

    def search(self, query, **_kwargs):
        return []


@pytest.fixture()
def cue_annotator():
    medspacy = pytest.importorskip("medspacy")
    from medterm4ds.services.extraction_cues import Mt4dsCueAnnotator
    return Mt4dsCueAnnotator(medspacy.load(medspacy_disable=["medspacy_target_matcher"]))


@pytest.fixture()
def stub(monkeypatch: pytest.MonkeyPatch):
    def _install(routes: dict[str, list]) -> _RoutingSearch:
        import medterm4ds.services.search as search_module
        service = _RoutingSearch(routes)
        monkeypatch.setattr(search_module, "get_search_service", lambda: service)
        return service
    return _install


def _codes(concepts) -> list[tuple[str, str]]:
    return [(c.matched_text, c.code) for c in concepts]


# -- EV5651-1 ---------------------------------------------------------------

class TestEv5651_1VerbFragments:
    PREDICATES = ("injected", "Injected", "prescribed", "Prescribed", "drawn",
                  "administered", "Given", "treated", "debrided", "noted")

    @pytest.mark.parametrize("text", PREDICATES)
    def test_a_lone_participle_is_not_a_mention(self, text):
        assert ex._is_false_positive(text), text

    @pytest.mark.parametrize("text", (
        "Conjugated estrogens", "extended release", "Elevated ALT", "Blood",
        "Oxycodone", "Codeine", "Spleen", "Oxygen", "Protein", "Estrogen",
        "B12", "metformin", "HbA1c 7.2%", "TSH", "Steroid", "Bleeding",
        "Edema", "Polyp", "Bed", "Red",
    ))
    def test_clinical_terms_are_kept(self, text):
        assert not ex._is_false_positive(text), text

    def test_the_pipeline_boundary_hands_the_predicate_to_resolution(self, cue_annotator):
        """GLiNER emits the sentence's predicate verb as an entity of the same
        label as its subject. CR-012 (review 2) moved the decision off the
        mention boundary: the same shape is a finding in 'Skin jaundiced.' and
        a predicate in 'insulin injected.', so the boundary keeps the token,
        nothing glues it onto its subject, and the predicate is removed where
        the anchors are (the anchor evidence rule in
        ``_first_matching_concept``; tests/test_qc16_review_extract_search.py).
        The coded output is unchanged: insulin only."""
        from medterm4ds.services.extraction import NlpPipeline

        text = "insulin injected."
        pipeline = NlpPipeline.__new__(NlpPipeline)
        pipeline._nlp = cue_annotator._nlp
        pipeline._cue_annotator = cue_annotator
        pipeline._parser_nlp = None
        raw = [
            {"start": 0, "end": 7, "label": "therapeutic agent", "score": 0.9, "text": "insulin"},
            {"start": 8, "end": 16, "label": "therapeutic agent", "score": 0.8, "text": "injected"},
        ]
        spans = pipeline._finalize_doc(text, cue_annotator._nlp(text), None, raw)
        assert [s.text for s in spans] == ["insulin", "injected"]
        assert all(s.composed_from is None for s in spans)
        # the predicate is not a mention part, and no anchor names it
        assert ex._mention_parts(["insulin", "injected"]) == ["insulin"]
        assert ex._first_matching_concept(
            spans[1], [_anchor("VAL-PROC-SNOMED-38211007", 0.83)], None,
            result_type_prefixes=None, grade_threshold="probable",
        ) is None

    def test_a_hand_built_composed_span_does_not_code_its_predicate(self, stub):
        routes = {
            "insulin injected|*": [],
            "insulin|*": [_anchor("VAL-MED-RXNORM-631657", 0.90, "RXNORM")],
            "injected|*": [_anchor("VAL-PROC-SNOMEDCT_US-79945003", 0.85)],
        }
        search = stub(routes)
        span = FilteredSpan(text="insulin injected", entity_type="therapeutic agent",
                            span_start=0, span_end=16, composed_from=["insulin", "injected"])
        concepts = ExtractionService().resolve_spans([span])
        assert _codes(concepts) == [("insulin", "631657")]
        assert "injected|*" not in search.calls


# -- EV5653-1 / EV5653-2 ----------------------------------------------------

class TestEv5653_1BatchEqualsSingle:
    def test_a_composed_span_resolves_the_same_alone_and_in_a_batch(self, stub):
        """The single-span path asked the service label-first and stopped at the
        first NON-EMPTY list; the batch path fetched unfiltered and let the
        candidate filter do constrain-then-fallback. One span, two answers."""
        routes = {
            "CBC /CMP drawn|*": [_anchor("VAL-LAB-LOINC-LP175718-8", 0.86, "LOINC")],
            "CBC|*": [_anchor("VAL-LAB-LOINC-LP14124-9", 0.87, "LOINC")],
            # label-constrained: too weak to clear the floor
            "CMP|lab": [_anchor("VAL-LAB-LOINC-LP268352-4", 0.74, "LOINC")],
            # unfiltered: an eligible candidate outside the label's categories
            "CMP|*": [_anchor("VAL-LAB-LOINC-LP70551-2", 0.83, "LOINC")],
            "CBC|lab": [_anchor("VAL-LAB-LOINC-LP14124-9", 0.87, "LOINC")],
            "creatine|*": [_anchor("VAL-LAB-LOINC-LP15509-0", 0.99, "LOINC")],
            "creatine|lab": [_anchor("VAL-LAB-LOINC-LP15509-0", 0.99, "LOINC")],
        }
        search = stub(routes)
        service = ExtractionService()
        composed = FilteredSpan(text="CBC /CMP drawn", entity_type="lab test",
                                span_start=0, span_end=14,
                                composed_from=["CBC", "CMP", "drawn"])
        other = FilteredSpan(text="creatine", entity_type="lab test", span_start=15, span_end=23)
        alone = sorted(_codes(service._resolve_spans_locked([composed])))
        batch = service._resolve_spans_locked([composed, other])
        in_batch = sorted(c for c in _codes(batch) if c[0] != "creatine")
        assert alone == [("CBC", "LP14124-9"), ("CMP", "LP70551-2")], search.calls
        assert in_batch == alone
        assert ("creatine", "LP15509-0") in _codes(batch)
        # the single path consulted the unfiltered list for the fragment
        assert "CMP|*" in search.calls


class TestEv5653_2UnitFragment:
    @pytest.mark.parametrize("batch", [False, True])
    def test_a_split_unit_is_never_searched_as_a_mention(self, stub, batch):
        routes = {
            "120 mg/dL|*": [],
            "dL|*": [_anchor("VAL-COND-SNOMEDCT_US-770628008", 0.83)],
            "120 mg|*": [],
            "glucose|*": [_anchor("VAL-LAB-LOINC-LP14635-4", 0.99, "LOINC")],
            "glucose|lab": [_anchor("VAL-LAB-LOINC-LP14635-4", 0.99, "LOINC")],
        }
        search = stub(routes)
        unit = FilteredSpan(text="120 mg/dL", entity_type="vital sign",
                            span_start=8, span_end=17, conjunction_parts=["120 mg", "dL"])
        service = ExtractionService()
        if batch:
            glucose = FilteredSpan(text="glucose", entity_type="lab test", span_start=0, span_end=7)
            concepts = service._resolve_spans_locked([glucose, unit])
        else:
            concepts = service.resolve_spans([unit])
        assert [c.matched_text for c in concepts if c.matched_text != "glucose"] == []
        assert "dL|*" not in search.calls

    def test_a_unit_token_is_already_a_non_mention(self):
        assert ex._is_false_positive("dL")
        assert ex._is_false_positive("mg")


# -- EV5651-2 ---------------------------------------------------------------

class TestEv5651_2AnnotatedCarriesTheCode:
    def test_marker_and_span_metadata_hold_the_concept_of_their_span(self):
        from medterm4ds.services.extraction import ExtractedConcept

        text = "hemoglobin 12.5 g/dL"
        span = FilteredSpan(text=text, entity_type="vital sign", span_start=0, span_end=20)
        concept = ExtractedConcept(
            code="LP14449-0", source="LOINC", display="Hemoglobin",
            matched_text="hemoglobin", status="affirmed", confidence=0.99,
            match_grade="exact", ner_label="vital sign",
            span_start=0, span_end=9, canonical_id="VAL-LAB-LOINC-LP14449-0",
        )
        out = ExtractionService()._build_annotated(text, [span], [concept], "text,name,source_code")
        assert out["annotated_text"] == "[hemoglobin 12.5 g/dL|Hemoglobin|LOINC:LP14449-0]"
        assert out["spans"][0]["code"] == "LP14449-0"
        assert out["spans"][0]["display"] == "Hemoglobin"

    def test_a_concept_of_another_span_is_not_borrowed(self):
        from medterm4ds.services.extraction import ExtractedConcept

        text = "glucose 120 mg/dL and hemoglobin 13"
        glucose = FilteredSpan(text="glucose", entity_type="lab test", span_start=0, span_end=7)
        hemoglobin = FilteredSpan(text="hemoglobin 13", entity_type="vital sign", span_start=22, span_end=35)
        concept = ExtractedConcept(
            code="LP14635-4", source="LOINC", display="Glucose",
            matched_text="hemoglobin", status="affirmed", confidence=0.99,
            match_grade="exact", ner_label="lab test",
            span_start=0, span_end=7, canonical_id="VAL-LAB-LOINC-LP14635-4",
        )
        out = ExtractionService()._build_annotated(text, [glucose, hemoglobin], [concept], "text,source_code")
        assert out["annotated_text"] == "[glucose|LOINC:LP14635-4] 120 mg/dL and [hemoglobin 13|UNKNOWN]"


# -- EV5651-4 ---------------------------------------------------------------

class TestEv5651_4NamedBoundaryErrors:
    def test_result_types_of_the_wrong_type_is_named(self):
        with pytest.raises(TypeError, match="result_types must be a string or a list of strings, got int"):
            ExtractionService().extract("x", result_types=42)

    def test_annotation_fields_of_the_wrong_type_is_named(self):
        with pytest.raises(TypeError, match="annotation_fields must be a string or a list of strings, got int"):
            ExtractionService().extract("x", format="annotated", annotation_fields=7)

    def test_a_blank_span_does_not_fail_its_siblings(self, stub):
        stub({"CBC|lab": [_anchor("VAL-LAB-LOINC-LP14124-9", 0.9, "LOINC")],
              "CBC|*": [_anchor("VAL-LAB-LOINC-LP14124-9", 0.9, "LOINC")]})
        blank = FilteredSpan(text="", entity_type="lab test")
        space = FilteredSpan(text="   ", entity_type="lab test")
        sibling = FilteredSpan(text="CBC", entity_type="lab test", span_start=5, span_end=8)
        assert _codes(ExtractionService().resolve_spans([blank, sibling, space])) == [("CBC", "LP14124-9")]

    def test_hand_built_spans_of_the_wrong_shape_are_named(self):
        service = ExtractionService()
        with pytest.raises(TypeError, match=r"spans\[0\] must be a FilteredSpan, got str"):
            service.resolve_spans("ab")
        with pytest.raises(TypeError, match=r"spans\[1\] must be a FilteredSpan, got int"):
            service.resolve_spans([FilteredSpan("CBC", "lab test"), 5])
        with pytest.raises(TypeError, match=r"spans\[0\].text must be a string, got NoneType"):
            service.resolve_spans([FilteredSpan(None, "lab test")])
        with pytest.raises(TypeError, match=r"spans\[0\].entity_type must be a string, got NoneType"):
            service.resolve_spans([FilteredSpan("CBC", None)])


# -- EV5652-1 / EV5652-2 ----------------------------------------------------

def _import_with_env(extra_env: dict[str, str]) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEDTERM4DS_")}
    env.update(extra_env)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-c",
         "import medterm4ds; from medterm4ds.apps import fhir_api; "
         "from medterm4ds.services import extraction; "
         "print(fhir_api.MAX_EXTRACT_TEXT_CHARS, extraction.DEFAULT_THRESHOLD, extraction.DEFAULT_MIN_GRADE)"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=300,
    )


class TestEv5652_1BadNumericKnob:
    @pytest.mark.parametrize("name,value", [
        ("MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS", "abc"),
        ("MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS", "1.5"),
        ("MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS", "0"),
        ("MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS", "-5"),
        ("MEDTERM4DS_NER_THRESHOLD", "abc"),
        ("MEDTERM4DS_NER_THRESHOLD", "-0.5"),
    ])
    def test_the_package_imports_and_names_the_variable(self, name, value):
        done = _import_with_env({name: value})
        assert done.returncode == 0, done.stderr
        assert name in done.stderr, done.stderr
        assert "50000 0.15 certain" in done.stdout

    def test_a_valid_value_is_honoured(self):
        done = _import_with_env({"MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS": "60000",
                                 "MEDTERM4DS_NER_THRESHOLD": "0.2"})
        assert done.returncode == 0, done.stderr
        assert "60000 0.2 certain" in done.stdout
        assert "must be" not in done.stderr


class TestEv5652_2BadMinGradeKnob:
    def test_import_warns_by_name_and_keeps_the_default(self):
        # CR-014 (review 2) flipped this pin: a bad value used to fail the
        # import on every surface; it now warns, names the variable and keeps
        # "certain", like the numeric knobs. The refusal moved to call time
        # (next test). tests/test_qc16_review_extract_search.py pins the
        # warning text on the import of cli/fhir_api/mcp too.
        done = _import_with_env({"MEDTERM4DS_EXTRACTION_MIN_GRADE": "bogus"})
        assert done.returncode == 0, done.stderr
        assert "MEDTERM4DS_EXTRACTION_MIN_GRADE" in done.stderr
        assert "bogus" in done.stderr
        assert done.stdout.strip().endswith("certain")

    def test_the_call_time_read_names_the_variable(self, monkeypatch):
        monkeypatch.setenv("MEDTERM4DS_EXTRACTION_MIN_GRADE", "bogus")
        with pytest.raises(ValueError, match="MEDTERM4DS_EXTRACTION_MIN_GRADE must be one of"):
            ex._env_min_grade_override()


# -- EV5652-3 / EV5651-5 ----------------------------------------------------

def _fhir_app(tmp_path: Path):
    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    db_path = tmp_path / "umls.duckdb"
    con = duckdb.connect(str(db_path))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,"
        " SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.execute("INSERT INTO mrconso VALUES ('73211009','PT','Diabetes mellitus','A1','N','SNOMEDCT_US','C1')")
    con.close()
    return create_fhir_app(
        FhirApiSettings(db_path=db_path, memory_profile="low",
                        search_index_dir=str(tmp_path / "no_index"), prepare_cache=False)
    )


@pytest.fixture()
def extract_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from starlette.testclient import TestClient

    calls: list[dict] = []

    def fake_extract(text, *, format="codes", **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(ex, "extract", fake_extract)
    with TestClient(_fhir_app(tmp_path)) as client:
        yield client, calls


def _post_extract(client, params: list[dict]):
    return client.post("/fhir/CodeSystem/$extract",
                       json={"resourceType": "Parameters", "parameter": params})


class TestEv5652_3WrongTypedBoolean:
    @pytest.mark.parametrize("value", ["true", 1, [], {"x": 1}])
    def test_a_non_boolean_value_boolean_is_a_400(self, extract_client, value):
        client, calls = extract_client
        resp = _post_extract(client, [
            {"name": "text", "valueString": "No diabetes. Hypertension noted."},
            {"name": "includeNegated", "valueBoolean": value},
        ])
        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/fhir+json")
        assert "includeNegated" in resp.json()["issue"][0]["diagnostics"]
        assert "valueBoolean" in resp.json()["issue"][0]["diagnostics"]
        assert calls == [], "the request must not reach the NER executor"

    def test_a_real_boolean_and_an_absent_one_still_work(self, extract_client):
        client, calls = extract_client
        for value, expected in ((True, True), (False, False), (None, False)):
            resp = _post_extract(client, [
                {"name": "text", "valueString": "No diabetes."},
                {"name": "includeNegated", "valueBoolean": value},
            ])
            assert resp.status_code == 200
            assert calls[-1]["include_negated"] is expected


class TestEv5651_5GetPostAsymmetries:
    def test_over_limit_text_answers_400_with_one_diagnostic_on_both(self, extract_client):
        client, calls = extract_client
        over = "x" * 50_001
        get_resp = client.get("/fhir/CodeSystem/$extract", params={"text": over})
        post_resp = _post_extract(client, [{"name": "text", "valueString": over}])
        assert (get_resp.status_code, post_resp.status_code) == (400, 400)
        assert get_resp.headers["content-type"].startswith("application/fhir+json")
        assert get_resp.json()["issue"][0]["diagnostics"] == post_resp.json()["issue"][0]["diagnostics"]
        assert "MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS" in get_resp.json()["issue"][0]["diagnostics"]
        assert calls == []

    def test_the_cap_itself_still_reaches_the_extractor(self, extract_client):
        client, calls = extract_client
        resp = client.get("/fhir/CodeSystem/$extract", params={"text": "x" * 50_000})
        assert resp.status_code == 200 and len(calls) == 1

    @pytest.mark.parametrize("name", ["mode", "format", "minGrade"])
    def test_a_present_but_empty_enum_is_rejected_on_both(self, extract_client, name):
        client, calls = extract_client
        get_resp = client.get("/fhir/CodeSystem/$extract", params={"text": "diabetes", name: ""})
        post_resp = _post_extract(client, [
            {"name": "text", "valueString": "diabetes"},
            {"name": name, "valueString": ""},
        ])
        assert get_resp.status_code == 422 and post_resp.status_code == 400
        for resp in (get_resp, post_resp):
            assert resp.headers["content-type"].startswith("application/fhir+json")
            assert resp.json()["resourceType"] == "OperationOutcome"
        assert calls == []
