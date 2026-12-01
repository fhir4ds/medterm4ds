"""EV1519 / EV1521 regression pins for the extraction resolve boundary.

v0.0.15 QC-07 (extract): an over-long NER mention failed its whole
document with the search layer's query-length error, an explicit
``result_types`` made only of categories the lexical/semantic/hybrid
indexes cannot serve was silently dropped, non-string ``result_types``
entries and empty or blank ``ner_labels`` reached the model as internal
errors (``AttributeError`` / ``IndexError``) or as unconstrained labels.

No model is loaded here: the NLP pipeline and the search service are
replaced by small stubs built on the real objects.
"""

from __future__ import annotations

import pytest

import medterm4ds.services.search as search_module
from medterm4ds.services.extraction import ExtractionService, FilteredSpan
from medterm4ds.services.search import (
    MAX_QUERY_CHARS,
    SearchResult,
    _validate_query,
)


class _StubSearch:
    """Answers from a table and enforces the real query-length contract."""

    def __init__(self, answers):
        self.answers = answers
        self.calls: list[tuple[str, str]] = []

    def canonical(self, query, **kw):
        self.calls.append(("canonical", query))
        _validate_query(query)
        return list(self.answers.get(query, []))

    def canonical_batch(self, queries, **kw):
        self.calls.append(("batch", tuple(queries)))
        for q in queries:
            _validate_query(q)
        return [list(self.answers.get(q, [])) for q in queries]

    def search(self, query, **kw):
        self.calls.append(("search", query))
        _validate_query(query)
        rows = list(self.answers.get(query, []))
        # The real service restricts the category indexes before it ranks
        # and cuts the list to ``count``.
        types = kw.get("result_types")
        if types:
            wanted = {types} if isinstance(types, str) else set(types)
            rows = [row for row in rows if row.category in wanted]
        return rows[: kw["count"]] if kw.get("count") is not None else rows


class _StubNlp:
    """Returns prebuilt spans; mirrors GLiNER's empty-label crash."""

    def __init__(self, spans_by_text, seen):
        self.spans_by_text = spans_by_text
        self.seen = seen

    def process(self, text, labels=None):
        self.seen.append(labels)
        if labels is not None and not labels:
            raise IndexError("list index out of range")
        return list(self.spans_by_text.get(text, []))

    def process_batch(self, texts, labels=None):
        self.seen.append(labels)
        if labels is not None and not labels:
            raise IndexError("list index out of range")
        return [list(self.spans_by_text.get(t, [])) for t in texts]


def _row(code, source, display, category):
    return SearchResult(code=code, source=source, display=display, score=0.9,
                        match_grade="certain", category=category)


DIABETES = _row("73211009", "SNOMEDCT_US", "Diabetes", "condition")
METFORMIN = _row("372567009", "SNOMEDCT_US", "Metformin", "medication")


@pytest.fixture
def service(monkeypatch):
    answers = {"diabetes": [DIABETES], "metformin": [METFORMIN]}
    stub = _StubSearch(answers)
    monkeypatch.setattr(search_module, "get_search_service", lambda: stub)
    svc = ExtractionService()
    svc._nlp = _StubNlp(
        {
            "Has diabetes.": [FilteredSpan(text="diabetes", entity_type="disorder")],
            "Takes metformin.": [FilteredSpan(text="metformin", entity_type="therapeutic agent")],
        },
        seen=[],
    )
    svc._stub = stub
    return svc


# --------------------------------------------------------------- EV1519-1
class TestEv1519OverLongMention:
    LONG = "x" * (MAX_QUERY_CHARS + 1)

    def test_search_layer_rejects_the_query_that_extraction_must_survive(self):
        with pytest.raises(ValueError, match="exceeds max"):
            _validate_query(self.LONG)

    def test_single_text_resolve_drops_the_over_long_mention(self, service):
        concepts = service.resolve_spans([
            FilteredSpan(text="diabetes", entity_type="disorder"),
            FilteredSpan(text=self.LONG, entity_type="panel"),
        ])
        assert [c.code for c in concepts] == ["73211009"]

    def test_batch_resolve_drops_the_over_long_mention(self, service):
        lists = service._resolve_spans_batch_locked([
            [FilteredSpan(text=self.LONG, entity_type="panel"),
             FilteredSpan(text="diabetes", entity_type="disorder")],
            [FilteredSpan(text="metformin", entity_type="therapeutic agent")],
        ])
        assert [[c.code for c in row] for row in lists] == [
            ["73211009"], ["372567009"],
        ]

    @pytest.mark.parametrize("mode", ["canonical", "hybrid", "lexical"])
    def test_extract_returns_the_other_concepts_in_every_mode(self, service, mode):
        service._nlp.spans_by_text["Has diabetes. Takes " + self.LONG + "."] = [
            FilteredSpan(text="diabetes", entity_type="disorder"),
            FilteredSpan(text=self.LONG, entity_type="panel"),
        ]
        text = "Has diabetes. Takes " + self.LONG + "."
        concepts = service.extract(text, mode=mode, min_grade="certain")
        assert [c.code for c in concepts] == ["73211009"]

    def test_extract_batch_keeps_one_result_list_per_text(self, service):
        long_text = "Has diabetes. Takes " + self.LONG + "."
        service._nlp.spans_by_text[long_text] = [
            FilteredSpan(text="diabetes", entity_type="disorder"),
            FilteredSpan(text=self.LONG, entity_type="panel"),
        ]
        lists = service.extract([long_text, "Takes metformin.", ""])
        assert [len(row) for row in lists] == [1, 1, 0]
        assert lists[0][0].code == "73211009"
        assert lists[1][0].code == "372567009"

    def test_mention_exactly_at_the_limit_is_still_searched(self, service):
        at_limit = "x" * MAX_QUERY_CHARS
        service._stub.answers[at_limit] = [_row("1", "SNOMEDCT_US", "At the limit", "condition")]
        concepts = service.resolve_spans([
            FilteredSpan(text=at_limit, entity_type="disorder"),
        ])
        assert [c.code for c in concepts] == ["1"]


# --------------------------------------------------------------- EV1521-1
class TestEv1521LegacyResultTypes:
    @pytest.mark.parametrize("name", ["symptom", "vital", "drug_class"])
    @pytest.mark.parametrize("mode", ["hybrid", "semantic", "lexical"])
    def test_canonical_only_name_raises_instead_of_disabling_the_filter(
        self, service, mode, name
    ):
        with pytest.raises(ValueError, match="canonical") as excinfo:
            service.resolve_spans(
                [FilteredSpan(text="diabetes", entity_type="disorder")],
                mode=mode, result_types=[name],
            )
        assert "Lexical, semantic and hybrid search accept" in str(excinfo.value)

    def test_mixed_names_raise_like_the_search_surface(self, service):
        with pytest.raises(ValueError, match="'symptom'"):
            service.resolve_spans(
                [FilteredSpan(text="diabetes", entity_type="disorder")],
                mode="hybrid", result_types=["symptom", "condition"],
            )

    def test_unknown_name_still_raises_before_any_search(self, service):
        with pytest.raises(ValueError, match="Unknown result type: 'bogus'"):
            service.resolve_spans(
                [FilteredSpan(text="diabetes", entity_type="disorder")],
                mode="hybrid", result_types=["bogus"],
            )
        assert service._stub.calls == []

    def test_served_name_is_a_hard_filter(self, service):
        concepts = service.resolve_spans(
            [FilteredSpan(text="diabetes", entity_type="disorder"),
             FilteredSpan(text="metformin", entity_type="therapeutic agent")],
            mode="hybrid", result_types=["medication"], min_grade="certain",
        )
        assert [c.code for c in concepts] == ["372567009"]

    @pytest.mark.parametrize("mode", ["hybrid", "semantic", "lexical"])
    def test_served_name_is_applied_before_the_result_list_is_cut(self, service, mode):
        """The search was cut to its five best rows over every category and
        the category filter was applied afterwards, so a filter that matched
        the sixth row or a later one returned nothing."""
        service._stub.answers["chest pain"] = [
            _row(f"C{i}", "SNOMEDCT_US", f"Chest pain {i}", "condition") for i in range(5)
        ] + [_row("P1", "SNOMEDCT_US", "Chest X-ray", "procedure")]
        concepts = service.resolve_spans(
            [FilteredSpan(text="chest pain", entity_type="disorder")],
            mode=mode, result_types=["procedure"], min_grade="certain",
        )
        assert [c.code for c in concepts] == ["P1"]

    @pytest.mark.parametrize("mode", ["hybrid", "semantic", "lexical"])
    def test_legacy_only_bad_name_fails_before_the_model_runs(self, service, mode):
        """The check before the model ran knew only the canonical vocabulary,
        so a name the chosen mode cannot serve passed it and failed after the
        whole document had been processed."""
        service._nlp.seen.clear()
        with pytest.raises(ValueError, match="canonical"):
            service.extract("Has diabetes.", mode=mode, result_types=["symptom"])
        assert service._nlp.seen == []

    def test_served_name_filters_the_extract_surface_too(self, service):
        concepts = service.extract(
            "Has diabetes.", mode="hybrid", result_types=["medication"],
            min_grade="certain",
        )
        assert concepts == []

    def test_single_span_canonical_mode_keeps_the_canonical_only_names(self, service):
        """One span resolves through the same function as the legacy path;
        canonical mode forwards result_types to the prefix filter there, so
        every canonical name stays valid on that route."""
        from medterm4ds.services.search import CanonicalSearchResult

        symptom = CanonicalSearchResult(
            canonical_id="VAL-SYMP-SNOMED-73211009", domain="symptom",
            anchor_system="SNOMEDCT_US", anchor_code="73211009",
            patient_friendly_name="Diabetes", score=0.95, match_grade="exact",
            matched_via_code="", matched_via_display="diabetes",
            total_member_count=1,
        )
        service._stub.answers["diabetes"] = [symptom]
        concepts = service.extract("Has diabetes.", result_types=["symptom"])
        assert [c.code for c in concepts] == ["73211009"]
        # the same query without the canonical-only filter still finds it
        assert [c.code for c in service.extract("Has diabetes.", result_types=["condition"])] == []
        assert [c.code for c in service.extract("Has diabetes.")] == ["73211009"]


class TestEv1521ResultTypesElementType:
    def test_non_string_entry_is_a_named_error(self, service):
        with pytest.raises(ValueError, match="Unknown result type: 42"):
            service.extract("Has diabetes.", result_types=[42])

    def test_canonical_prefix_helper_rejects_non_strings(self):
        from medterm4ds.services.search import _result_types_to_prefixes

        with pytest.raises(ValueError, match="Unknown result type: None"):
            _result_types_to_prefixes(["condition", None])


# --------------------------------------------------------------- EV1519-2
class TestEv1519NerLabels:
    def test_empty_list_is_a_named_error(self, service):
        with pytest.raises(ValueError, match="ner_labels must not be empty"):
            service.find_terms("Has diabetes.", ner_labels=[])

    def test_empty_tuple_on_extract_is_a_named_error(self, service):
        with pytest.raises(ValueError, match="ner_labels must not be empty"):
            service.extract(["Has diabetes."], ner_labels=())

    def test_blank_label_names_its_index(self, service):
        with pytest.raises(ValueError, match="index 1"):
            service.find_terms("Has diabetes.", ner_labels=["medication", " "])

    def test_blank_label_on_extract_batch_is_a_named_error(self, service):
        with pytest.raises(ValueError, match="non-blank"):
            service.extract(["Has diabetes.", "Takes metformin."], ner_labels=[""])

    def test_non_string_label_is_a_named_error(self, service):
        with pytest.raises(ValueError, match="ner_labels"):
            service.find_terms("Has diabetes.", ner_labels=[42])

    def test_bare_string_is_the_single_label_form(self, service):
        service.find_terms("Has diabetes.", ner_labels="medication")
        assert service._nlp.seen[-1] == ["medication"]

    def test_valid_list_reaches_the_pipeline_unchanged(self, service):
        service.find_terms("Has diabetes.", ner_labels=["Medication", "disorder"])
        assert service._nlp.seen[-1] == ["Medication", "disorder"]

    def test_none_keeps_the_pipeline_defaults(self, service):
        service.find_terms("Has diabetes.")
        assert service._nlp.seen[-1] is None
