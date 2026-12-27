"""EV5685 (QC-07 extract, HISTORIAN).

1. ``mode='lexical'`` resolved nothing under the service's legacy default
   floor: BM25 grades no row above ``probable`` (an exact surface needs a
   normalized score above 0.95), the legacy default is ``certain``, so the
   documented ``lexical`` mode dropped 24 of 26 mentions on every surface
   with no signal (EV05-EXPLORER-1's sibling: the service default was
   mode-blind between the three legacy modes).
2. The pooled canonical batch path read ``min_grade or "probable"`` and
   never the operator's ``MEDTERM4DS_EXTRACTION_MIN_GRADE``: a list input
   answered differently from the single text under an operator floor
   (QC-165: the documented override silently ignored on one path).
3. CLI ``extract "   "`` answered ``{"results": []}`` with rc 0 where FHIR
   answers 400 (EV05-QA-05; the QC-378 empty-input family).
4. CLI ``--format annotated`` with ``--format-output csv`` or a ``.csv``
   ``--output`` wrote JSON where the flags promised CSV (EV1521's rule: an
   explicitly supplied value never silently no-ops).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("medspacy")
pytest.importorskip("transformers")

from medterm4ds.services.extraction import ExtractionService, FilteredSpan  # noqa: E402

_TEXT = "Patient has type 2 diabetes mellitus and takes metformin 500 mg daily."


def _row(grade: str = "probable", code: str = "6809") -> SimpleNamespace:
    return SimpleNamespace(
        code=code, source="RXNORM", display="Metformin", score=0.78,
        match_grade=grade, category="medication", canonical_id="",
        combination_members=[],
    )


def _span(text: str = "metformin", label: str = "therapeutic agent") -> FilteredSpan:
    return FilteredSpan(text=text, entity_type=label, span_start=0, span_end=len(text))


class _Search:
    """A search service whose only row carries the given grade."""

    def __init__(self, grade: str) -> None:
        self.grade = grade
        self.search_calls: list[str] = []

    def search(self, text, **kwargs):
        self.search_calls.append(kwargs.get("mode"))
        return [_row(self.grade)]

    def canonical(self, text, **kwargs):
        return [_row(self.grade)]

    def canonical_batch(self, texts, count=10):
        return [[_row(self.grade)] for _ in texts]


@pytest.fixture
def patch_search(monkeypatch):
    def _patch(grade: str) -> _Search:
        from medterm4ds.services import search as search_mod

        fake = _Search(grade)
        monkeypatch.setattr(search_mod, "get_search_service", lambda: fake)
        return fake

    return _patch


class TestLexicalDefaultFloor:
    """EV5685-1: the lexical floor is the one its grades can reach."""

    def test_probable_rows_resolve_in_lexical_by_default(self, patch_search):
        patch_search("probable")
        concepts = ExtractionService().resolve_spans([_span()], mode="lexical")
        assert [c.code for c in concepts] == ["6809"]

    def test_an_explicit_floor_still_wins(self, patch_search):
        patch_search("probable")
        concepts = ExtractionService().resolve_spans(
            [_span()], mode="lexical", min_grade="certain"
        )
        assert concepts == []

    def test_semantic_and_hybrid_keep_the_legacy_default(self, patch_search):
        patch_search("probable")
        service = ExtractionService()
        for mode in ("semantic", "hybrid"):
            assert service.resolve_spans([_span()], mode=mode) == [], mode
            assert [c.code for c in service.resolve_spans(
                [_span()], mode=mode, min_grade="probable"
            )] == ["6809"], mode

    def test_the_operator_floor_is_read_for_lexical(self, patch_search, monkeypatch):
        patch_search("exact")
        monkeypatch.setenv("MEDTERM4DS_EXTRACTION_MIN_GRADE", "exact")
        monkeypatch.setattr(
            "medterm4ds.services.extraction._env_min_grade_override", lambda: "exact"
        )
        patch_search("probable")
        assert ExtractionService().resolve_spans([_span()], mode="lexical") == []


class TestBatchHonoursOperatorFloor:
    """EV5685-2: a list input answers what the single text answers."""

    def test_pooled_batch_reads_the_operator_floor(self, patch_search, monkeypatch):
        patch_search("probable")
        monkeypatch.setattr(
            "medterm4ds.services.extraction._env_min_grade_override", lambda: "exact"
        )
        service = ExtractionService()
        single = service._resolve_spans_locked([_span()], mode="canonical")
        pooled = service._resolve_spans_batch_locked([[_span()]], mode="canonical")
        assert [c.code for c in single] == []
        assert [c.code for c in pooled[0]] == [], "the pooled path ignored the operator's floor"

    def test_an_explicit_floor_wins_on_both_paths(self, patch_search):
        patch_search("probable")
        service = ExtractionService()
        single = service._resolve_spans_locked(
            [_span()], mode="canonical", min_grade="probable"
        )
        pooled = service._resolve_spans_batch_locked(
            [[_span()]], mode="canonical", min_grade="probable"
        )
        assert [c.code for c in single] == ["6809"]
        assert [c.code for c in pooled[0]] == ["6809"]


# -- CLI --


@pytest.fixture
def extract_calls(monkeypatch):
    """The service is replaced by a recorder; nothing loads a model."""
    calls: list[tuple] = []

    def _fake(text, **kwargs):
        calls.append((text, kwargs))
        return []

    monkeypatch.setattr("medterm4ds.services.extraction.extract", _fake)
    return calls


class TestCliBlankText:
    """EV5685-3: whitespace-only text is refused before the pass."""

    @pytest.mark.parametrize("text", ["   ", "\t\n", ""])
    def test_blank_text_is_refused(self, extract_calls, text) -> None:
        from medterm4ds.apps.cli import main

        with pytest.raises(SystemExit) as exc_info:
            main(["extract", text])
        assert "text must not be empty or whitespace-only" in str(exc_info.value.code)
        assert extract_calls == []

    def test_a_text_with_content_still_runs(self, extract_calls, capsys) -> None:
        from medterm4ds.apps.cli import main

        main(["extract", _TEXT, "--format", "terms"])
        assert [c[0] for c in extract_calls] == [_TEXT]


class TestCliAnnotatedOutputFormat:
    """EV5685-4: annotated is JSON; the CSV/JSONL promises are refused."""

    def test_format_output_csv_is_refused_with_annotated(self, extract_calls, tmp_path) -> None:
        from medterm4ds.apps.cli import main

        with pytest.raises(SystemExit) as exc_info:
            main(["extract", _TEXT, "--format", "annotated", "--format-output", "csv"])
        assert "annotated" in str(exc_info.value.code) and "JSON" in str(exc_info.value.code)
        assert extract_calls == []

    @pytest.mark.parametrize("name", ["out.csv", "out.jsonl"])
    def test_non_json_output_path_is_refused_with_annotated(
        self, extract_calls, tmp_path, name
    ) -> None:
        from medterm4ds.apps.cli import main

        with pytest.raises(SystemExit) as exc_info:
            main(["extract", _TEXT, "--format", "annotated", "--output", str(tmp_path / name)])
        assert "JSON" in str(exc_info.value.code)
        assert extract_calls == []

    def test_json_output_path_still_writes(self, extract_calls, tmp_path, capsys) -> None:
        from medterm4ds.apps.cli import main

        target = tmp_path / "out.json"
        rc = main(["extract", _TEXT, "--format", "annotated", "--output", str(target)])
        assert rc in (0, None)
        assert target.exists()
        assert [c[0] for c in extract_calls] == [_TEXT]
