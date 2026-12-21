"""WP-68 item 2 — index/model version on SearchResult.

A search result carries the identity of the index that produced it, so a
consumer stamps provenance from the row instead of probing the endpoint
(the ``auto_coder._resolve_index_version`` detour).

The stamp must report what is ACTUALLY served, never what configuration
asked for: a pinned index directory that differs from the configured HF
revision must show up as itself (false-provenance guard).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from medterm4ds.engines.fhir.semantic import SemanticSearchEngine
from medterm4ds.services import search as search_mod
from medterm4ds.services.search import SearchResult, SearchService


class TestSearchResultField:
    def test_field_defaults_empty_and_serializes(self) -> None:
        r = SearchResult(code="1", source="SNOMEDCT_US", display="x",
                         score=1.0, match_grade="certain")
        assert r.index_version == ""
        assert "index_version" in r.to_dict()

    def test_replace_keeps_the_stamp(self) -> None:
        # apply_preferred_display rebuilds rows with dataclasses.replace;
        # the stamp must survive that (it is a field, not a property).
        import dataclasses

        r = SearchResult(code="1", source="SNOMEDCT_US", display="x",
                         score=1.0, match_grade="certain",
                         index_version="esp_1@rel-1")
        assert dataclasses.replace(r, display="y").index_version == "esp_1@rel-1"


@pytest.fixture()
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SearchService:
    monkeypatch.setenv("MEDTERM4DS_SEARCH_INDEX_DIR", str(tmp_path / "pinned-bm25"))
    monkeypatch.delenv("MEDTERM4DS_EMBEDDING_MODEL_DIR", raising=False)
    return SearchService(search_index_dir=str(tmp_path / "pinned-bm25"))


class TestServedIndexVersion:
    def test_lexical_reports_the_loaded_dir_not_the_hf_revision(
        self, service: SearchService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The pinned dir wins; the HF revision is deliberately different.
        monkeypatch.setattr(search_mod, "_HF_REVISION", "configured-main")
        assert service.served_index_version("lexical") == "bm25@pinned-bm25"

    def test_semantic_reports_engine_space_and_index_dir(
        self, service: SearchService
    ) -> None:
        class _Engine:
            space_id = "esp_abc"
            index_dir = Path("/x/semantic/rel-9")

        service._semantic_engine = _Engine()  # type: ignore[assignment]
        assert service.served_index_version("semantic") == "esp_abc@rel-9"
        assert service.served_index_version("hybrid") == "esp_abc@rel-9"

    def test_semantic_before_index_load_is_unverified_not_guessed(
        self, service: SearchService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The engine may know its space but not yet have read an index.
        # The space is reported; the index half says so instead of
        # borrowing the configured revision (false-provenance guard).
        monkeypatch.setattr(search_mod, "_HF_REVISION", "configured-main")
        engine = SemanticSearchEngine(model_dir=None, space_id="esp_abc")
        assert engine.index_dir is None  # not loaded
        service._semantic_engine = engine
        assert service.served_index_version("semantic") == "esp_abc@unverified"

    def test_semantic_with_no_space_is_empty(self, service: SearchService) -> None:
        class _Engine:
            space_id = None
            index_dir = None

        service._semantic_engine = _Engine()  # type: ignore[assignment]
        assert service.served_index_version("semantic") == ""

    def test_engine_without_space_attr_is_unverified_not_a_crash(
        self, service: SearchService
    ) -> None:
        # Regression (tests/test_qc16_search.py stub engines): an engine
        # that does not expose space_id must not fail the search. The
        # stamp says it cannot vouch; it never raises.
        class _Bare:
            index_dir = Path("/x/idx")

        service._semantic_engine = _Bare()  # type: ignore[assignment]
        assert service.served_index_version("semantic") == "unverified@idx"

    def test_canonical_reports_the_terminology_release(
        self, service: SearchService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEDTERM4DS_TERMINOLOGY_RELEASE", "2099.01.01.1")
        assert service.served_index_version("canonical") == "canonical@2099.01.01.1"

    def test_unknown_mode_is_rejected(self, service: SearchService) -> None:
        with pytest.raises(ValueError, match="Unknown search mode"):
            service.served_index_version("bogus")


class TestStamping:
    def test_every_legacy_mode_row_is_stamped(self, service: SearchService) -> None:
        row = SearchResult(code="1", source="SNOMEDCT_US", display="x",
                           score=1.0, match_grade="certain")
        service._lexical_impl = lambda *a, **k: [row]  # type: ignore[method-assign]
        service._semantic_impl = lambda *a, **k: [row]  # type: ignore[method-assign]
        service.hybrid = lambda *a, **k: [row]  # type: ignore[method-assign]
        service.served_index_version = lambda mode: f"stamp-{mode}"  # type: ignore[method-assign]

        for mode in ("lexical", "semantic", "hybrid"):
            (got,) = service._search_impl("x", mode=mode, sources=None, count=1)
            assert got.index_version == f"stamp-{mode}", mode

    def test_empty_version_leaves_rows_untouched(self, service: SearchService) -> None:
        row = SearchResult(code="1", source="SNOMEDCT_US", display="x",
                           score=1.0, match_grade="certain")
        service._lexical_impl = lambda *a, **k: [row]  # type: ignore[method-assign]
        service.served_index_version = lambda mode: ""  # type: ignore[method-assign]
        (got,) = service._search_impl("x", mode="lexical", sources=None, count=1)
        assert got is row and got.index_version == ""

    def test_lexical_does_not_touch_the_semantic_engine(
        self, service: SearchService
    ) -> None:
        # Regression guard: stamping must not make lexical pay a model load.
        row = SearchResult(code="1", source="SNOMEDCT_US", display="x",
                           score=1.0, match_grade="certain")
        service._lexical_impl = lambda *a, **k: [row]  # type: ignore[method-assign]

        def _boom():
            raise AssertionError("semantic engine must not be built for lexical")

        service._ensure_semantic = _boom  # type: ignore[method-assign]
        (got,) = service._search_impl("x", mode="lexical", sources=None, count=1)
        assert got.index_version.startswith("bm25@")


class TestEngineIndexDirProperty:
    def test_none_until_loaded_then_the_index_root(self, tmp_path: Path) -> None:
        eng = SemanticSearchEngine(model_dir=tmp_path / "m", space_id="esp_x")
        assert eng.index_dir is None
        eng._loaded = True
        assert eng.index_dir == tmp_path / "m"  # model dir is the default root

    def test_pinned_index_dir_wins(self, tmp_path: Path) -> None:
        eng = SemanticSearchEngine(model_dir=tmp_path / "m",
                                   index_dir=tmp_path / "idx", space_id="esp_x")
        eng._loaded = True
        assert eng.index_dir == tmp_path / "idx"


def _tiny_index(rows: list[tuple[str, str]]) -> dict:
    """A minimal BM25 index dict: rows are (code, system-as-stored)."""
    codes = [c for c, _ in rows]
    systems = [s for _, s in rows]
    return {
        "postings": {}, "idf": {}, "names": ["x"] * len(rows),
        "doc_lengths": [1] * len(rows), "avg_doc_length": 1.0,
        "rid_to_code": codes, "rid_to_friendly_name": ["x"] * len(rows),
        "rid_to_system": systems,
    }


class TestIndexCoverage:
    """WP-68 item 3: 'not indexed' must be distinguishable from 'no concept'."""

    def _service(self, indexes: dict) -> SearchService:
        s = SearchService.__new__(SearchService)
        s._bm25_indexes = indexes
        s._bm25_dir = Path("/x/idx")
        s._ensure_bm25 = lambda: None  # type: ignore[method-assign]
        return s

    def test_lnc_reports_numeric_only_with_la_lp_as_measured_zero(self) -> None:
        s = self._service({"lab": _tiny_index(
            [("24876-5", "lnc"), ("24877-3", "LNC"), ("105781000119102", "snomedct_us")]
        )})
        cov = s.index_coverage()
        lnc = cov["vocabularies"]["LNC"]
        assert lnc["rows"] == 2
        assert lnc["code_classes"] == {"numeric": 2, "LA": 0, "LP": 0, "other": 0}
        assert cov["vocabularies"]["SNOMEDCT_US"]["code_classes"] == {}

    def test_system_case_is_normalized_to_one_vocabulary(self) -> None:
        # The published lab index mixes snomedct_us and SNOMEDCT_US.
        s = self._service({"lab": _tiny_index(
            [("1", "snomedct_us"), ("2", "SNOMEDCT_US"), ("3", "SnomedCT_US")]
        )})
        cov = s.index_coverage()
        assert list(cov["vocabularies"]) == ["SNOMEDCT_US"]
        assert cov["vocabularies"]["SNOMEDCT_US"]["rows"] == 3

    def test_absent_vocabulary_is_simply_not_listed(self) -> None:
        s = self._service({"lab": _tiny_index([("1", "rxnorm")])})
        assert "CPT" not in s.index_coverage()["vocabularies"]

    def test_rows_split_per_category_and_index_version_stamped(self) -> None:
        s = self._service({
            "condition": _tiny_index([("E11.9", "icd10cm")]),
            "procedure": _tiny_index([("021009W", "icd10pcs"), ("G0008", "hcpcs")]),
        })
        cov = s.index_coverage()
        assert cov["index_version"] == "bm25@idx"
        assert cov["categories"] == ["condition", "procedure"]
        assert cov["vocabularies"]["ICD10CM"]["categories"] == {"condition": 1}
        assert cov["vocabularies"]["ICD10PCS"]["categories"] == {"procedure": 1}

    def test_non_lexical_mode_is_explicitly_unsupported(self) -> None:
        s = self._service({})
        with pytest.raises(NotImplementedError, match="mode='lexical' only"):
            s.index_coverage("semantic")

    @pytest.mark.parametrize(
        "code, expected",
        [("24876-5", "numeric"), ("LA2-8", "LA"), ("LP312", "LP"),
         ("MTHU01", "other"), ("", "other")],
    )
    def test_loinc_code_class(self, code: str, expected: str) -> None:
        from medterm4ds.services.search import _loinc_code_class

        assert _loinc_code_class(code) == expected
