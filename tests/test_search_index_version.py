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

    def test_hybrid_names_both_halves_of_the_fusion(
        self, service: SearchService
    ) -> None:
        # CR5-010: a hybrid row is produced by the BM25 AND the semantic
        # index; a pinned MEDTERM4DS_SEARCH_INDEX_DIR must be visible in
        # its provenance. Before the fix only the semantic half was named.
        class _Engine:
            space_id = "esp_abc"
            index_dir = Path("/x/semantic/rel-9")

        service._semantic_engine = _Engine()  # type: ignore[assignment]
        assert service.served_index_version("hybrid") == (
            "bm25@pinned-bm25+esp_abc@rel-9"
        )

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


class TestIndexIdentityNamesTheRelease:
    """CR5-001: the stamp must differ across terminology releases.

    The default layout serves ``<cache>/terminology/<release>/lexical``:
    the directory's last component is ``lexical`` for EVERY release, so
    ``bm25@lexical`` was the same stamp before and after a release flip.
    """

    def test_two_releases_never_stamp_the_same_lexical_index(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(search_mod, "_terminology_root", lambda: tmp_path)

        def stamp(release: str) -> str:
            s = SearchService.__new__(SearchService)
            s._bm25_dir = (
                tmp_path / "terminology" / release / "lexical" / release
            )
            return s.served_index_version("lexical")

        assert stamp("2026.11.14.2") == "bm25@terminology/2026.11.14.2/lexical/2026.11.14.2"
        assert stamp("2026.12.9.1") == "bm25@terminology/2026.12.9.1/lexical/2026.12.9.1"

    def test_semantic_index_identity_relative_to_the_cache_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(search_mod, "_terminology_root", lambda: tmp_path)

        class _Engine:
            space_id = "esp_abc"
            index_dir = tmp_path / "terminology" / "2026.12.9.1" / "semantic" / "2026.12.9.1"

        s = SearchService.__new__(SearchService)
        s._semantic_engine = _Engine()  # type: ignore[assignment]
        s._ensure_semantic = lambda: s._semantic_engine  # type: ignore[method-assign]
        assert s.served_index_version("semantic") == "esp_abc@terminology/2026.12.9.1/semantic/2026.12.9.1"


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
        s._bm25_coverage = None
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

    def test_unknown_mode_is_rejected(self) -> None:
        s = self._service({})
        with pytest.raises(ValueError, match="Unknown search mode"):
            s.index_coverage("bogus")

    def test_result_is_memoized_and_returned_as_a_copy(self) -> None:
        # CR-01: the scan is ~200 ms on the real index; it must run once
        # per BM25 directory, and a caller's mutation must not stick.
        s = self._service({"lab": _tiny_index([("24876-5", "lnc"), ("1", "rxnorm")])})
        calls = []
        real = s._ensure_bm25
        s._ensure_bm25 = lambda: (calls.append(1), real())  # type: ignore[assignment]
        first = s.index_coverage()
        first["vocabularies"]["LNC"]["rows"] = 999
        second = s.index_coverage()
        assert second["vocabularies"]["LNC"]["rows"] == 1  # not 999
        assert s._bm25_coverage[0] == Path("/x/idx")
        # a different BM25 directory invalidates the memo
        s._bm25_dir = Path("/x/other")
        s.index_coverage()
        assert s._bm25_coverage[0] == Path("/x/other")

    @pytest.mark.parametrize(
        "code, expected",
        [("24876-5", "numeric"), ("LA2-8", "LA"), ("LP312", "LP"),
         ("MTHU01", "other"), ("", "other")],
    )
    def test_loinc_code_class(self, code: str, expected: str) -> None:
        from medterm4ds.services.search import _loinc_code_class

        assert _loinc_code_class(code) == expected


class TestSemanticSourceFilterMonotonic:
    """WP-68 item 4 — the real defect behind the probe's 18 IndexErrors.

    ``_semantic_impl`` fetched a fixed ``count * 3`` and only THEN applied
    the source filter. When hits from other vocabularies crowd the head
    of the list, ``count=1`` returns fewer rows than ``count=5`` — the
    best result is dropped exactly where it matters most (top-1). The
    fetch must grow until the filter is satisfied (bounded by
    MAX_SEARCH_COUNT), so a larger page never reveals a better answer.
    """

    def _service(self, raw: list[dict]) -> tuple[SearchService, list[int]]:
        s = SearchService.__new__(SearchService)
        seen_k: list[int] = []
        total = len(raw)

        class _Engine:
            space_id = "esp_x"
            index_dir = None

            def search(self, query, categories, top_k):
                # Mirrors SemanticSearchEngine.search: fetches per category
                # up to the index size, then TRUNCATES the output to top_k.
                seen_k.append(top_k)
                return raw[: min(top_k, total)]

            def search_exhausted(self, categories, top_k):
                return top_k >= total

        s._semantic_engine = _Engine()
        s._ensure_semantic = lambda: s._semantic_engine  # type: ignore[method-assign]
        return s, seen_k

    @staticmethod
    def _raw(n_other: int, n_target: int) -> list[dict]:
        rows = [
            {"code": f"R{i}", "system": "rxnorm", "display": f"other {i}",
             "score": 0.99 - i * 0.001, "match_grade": "certain"}
            for i in range(n_other)
        ]
        rows += [
            {"code": f"S{i}", "system": "snomedct_us", "display": f"target {i}",
             "score": 0.90 - i * 0.001, "match_grade": "probable"}
            for i in range(n_target)
        ]
        return rows

    def test_count_one_finds_a_target_ranked_sixth(self) -> None:
        # Measured on terminology 2026.12.9.1: for 'alteplase 50 MG
        # Injection' restricted to SNOMED CT, the nearest SNOMED hit ranks
        # 6th, behind 5 RxNorm rows. The old k=count*3=3 returned nothing.
        s, _ = self._service(self._raw(5, 1))
        got = s._semantic_impl("q", ["medication"], sources=["SNOMEDCT_US"], count=1)
        assert [r.code for r in got] == ["S0"]

    def test_a_larger_page_never_returns_fewer_rows(self) -> None:
        s, _ = self._service(self._raw(14, 6))
        sizes = [
            len(s._semantic_impl("q", ["medication"], sources=["SNOMEDCT_US"], count=c))
            for c in range(1, 7)
        ]
        assert sizes == sorted(sizes), sizes
        assert sizes[-1] == 6

    def test_fetch_grows_until_satisfied_then_stops(self) -> None:
        s, seen_k = self._service(self._raw(5, 1))
        s._semantic_impl("q", ["medication"], sources=["SNOMEDCT_US"], count=1)
        # 3 misses, then the growth reaches the 6th row; no unbounded loop.
        assert len(seen_k) <= 4, seen_k

    def test_without_a_source_filter_nothing_changes(self) -> None:
        s, seen_k = self._service(self._raw(5, 1))
        got = s._semantic_impl("q", ["medication"], sources=None, count=2)
        assert seen_k == [2] and len(got) == 2

    def test_growth_is_capped_at_the_fetch_cap(self) -> None:
        # The engine holds nothing from the target vocabulary: must stop
        # at the cap rather than loop, returning an honest empty list.
        # EV5681-4: the cap is SOURCE_FILTER_FETCH_CAP (2000 raw rows; it
        # was MAX_SEARCH_COUNT, which answered short where the vocabulary's
        # first hit ranked near 200).
        s, seen_k = self._service(self._raw(1000, 0))
        got = s._semantic_impl("q", ["medication"], sources=["SNOMEDCT_US"], count=1)
        assert got == []
        assert max(seen_k) <= search_mod.SOURCE_FILTER_FETCH_CAP

    def test_stops_as_soon_as_the_index_is_exhausted(self) -> None:
        # Regression against inferring exhaustion from the row count: the
        # engine truncates to top_k, so a small index always "fills" the
        # page. Growth must stop once top_k covers the index (here 10
        # rows), not run on to the 200 cap.
        s, seen_k = self._service(self._raw(10, 0))
        got = s._semantic_impl("q", ["medication"], sources=["SNOMEDCT_US"], count=1)
        assert got == []
        assert seen_k == [3, 9, 27], seen_k  # 27 >= 10 rows -> exhausted


class TestSemanticSourceFilterOverFetch:
    """CR5-002: internal callers keep their over-fetch.

    ``_ancestor_fallback`` (``count=max(count * 3, 10)``, SNOMED only) and
    the legacy canonical pipeline (``count=max(count * 5, 50)``) reach
    ``_semantic_impl`` with an already-inflated count and need that many
    rows AFTER the source filter. Starting the fetch at ``count`` and
    stopping the growth at MAX_SEARCH_COUNT silently cut their recall: a
    request for 150 rows got 150 raw rows, a third of what it used to.
    """

    @staticmethod
    def _target_every_sixth_row(n: int) -> list[dict]:
        return [
            (
                {"code": f"S{i}", "system": "snomedct_us", "display": "target",
                 "score": 0.9, "match_grade": "probable"}
                if i % 6 == 5
                else {"code": f"R{i}", "system": "rxnorm", "display": "other",
                      "score": 0.99, "match_grade": "certain"}
            )
            for i in range(n)
        ]

    def test_ancestor_fallback_count_gets_its_full_page(self) -> None:
        # Outer count=50 -> the fallback asks for 150 SNOMED rows. With
        # the target on every 6th row that takes 900 raw rows; before the
        # fix the loop stopped at 200 raw rows and returned 33.
        s, seen_k = TestSemanticSourceFilterMonotonic()._service(
            self._target_every_sixth_row(1000)
        )
        got = s._semantic_impl(
            "q", ["condition"], sources=["SNOMEDCT_US"], count=150
        )
        assert len(got) == 150
        assert seen_k[0] == 450  # the count * 3 over-fetch, first fetch

    def test_first_fetch_is_three_times_the_count(self) -> None:
        s, seen_k = TestSemanticSourceFilterMonotonic()._service(
            self._target_every_sixth_row(1000)
        )
        s._semantic_impl("q", ["condition"], sources=["SNOMEDCT_US"], count=50)
        assert seen_k[0] == 150

    def test_growth_is_bounded_by_one_tripling_of_the_first_fetch(self) -> None:
        # Nothing from the target vocabulary: the loop must end — after
        # the first fetch (3 x count) and one tripling of it, never
        # looping on toward the index size.
        s, seen_k = TestSemanticSourceFilterMonotonic()._service(
            [{"code": "R", "system": "rxnorm", "display": "other",
              "score": 0.9, "match_grade": "certain"}] * 1000
        )
        got = s._semantic_impl(
            "q", ["condition"], sources=["SNOMEDCT_US"], count=150
        )
        assert got == []
        assert seen_k == [450, 1350]


class TestSemanticCoverage:
    """CR-02: the LOINC gap is reportable for the semantic index too."""

    @staticmethod
    def _engine(metadata: dict) -> SemanticSearchEngine:
        # The real engine with seeded metadata: the walk under test is
        # SemanticSearchEngine.coverage(), not a copy of it.
        eng = SemanticSearchEngine(model_dir=None, space_id="esp_x",
                                   index_dir="/x/semantic/rel-1")
        eng._metadata = metadata
        eng._loaded = True
        return eng

    def _service(self, metadata: dict) -> SearchService:
        s = SearchService.__new__(SearchService)
        s._semantic_engine = self._engine(metadata)
        s._semantic_coverage_memo = None
        s._ensure_semantic = lambda: s._semantic_engine  # type: ignore[method-assign]
        return s

    def test_lnc_classes_from_semantic_metadata(self) -> None:
        s = self._service({"lab": [
            {"code": "24876-5", "system": "lnc"},
            {"code": "LA2-8", "system": "lnc"},
            {"code": "105781000119102", "system": "SNOMEDCT_US"},
        ]})
        cov = s.index_coverage("semantic")
        assert cov["mode"] == "semantic"
        assert cov["index_version"] == "esp_x@rel-1"
        assert cov["vocabularies"]["LNC"]["code_classes"] == {
            "numeric": 1, "LA": 1, "LP": 0, "other": 0,
        }
        assert cov["vocabularies"]["SNOMEDCT_US"]["rows"] == 1
        assert cov["vocabularies"]["SNOMEDCT_US"]["code_classes"] == {}
        assert cov["categories"] == ["lab"]

    def test_both_modes_agree_on_what_lnc_holds(self) -> None:
        # The same rows in both index kinds must give the same LOINC answer.
        rows = [("24876-5", "lnc"), ("24877-3", "lnc")]
        lex = TestIndexCoverage()._service({"lab": _tiny_index(rows)}).index_coverage()
        sem = self._service({"lab": [
            {"code": c, "system": sys} for c, sys in rows
        ]}).index_coverage("semantic")
        assert (lex["vocabularies"]["LNC"]["rows"], lex["vocabularies"]["LNC"]["code_classes"]) == (
            sem["vocabularies"]["LNC"]["rows"], sem["vocabularies"]["LNC"]["code_classes"])


class TestSemanticCoverageOwnership:
    """CR5-011: the engine owns the metadata walk; the service memoizes."""

    ROWS = {"lab": [{"code": "24876-5", "system": "lnc"},
                    {"code": "1", "system": "snomedct_us"}]}

    def test_engine_coverage_counts_code_classes_itself(self) -> None:
        eng = TestSemanticCoverage()._engine(self.ROWS)
        from medterm4ds.services.search import _loinc_code_class

        cov = eng.coverage(
            code_classifier=lambda sab, code: (
                _loinc_code_class(code) if sab == "LNC" else None
            )
        )
        assert cov["LNC"] == {"rows": 1, "categories": {"lab": 1},
                              "code_classes": {"numeric": 1}}
        assert cov["SNOMEDCT_US"]["code_classes"] == {}
        assert eng.loaded_categories == ["lab"]

    def test_engine_coverage_without_a_classifier_leaves_classes_empty(self) -> None:
        cov = TestSemanticCoverage()._engine(self.ROWS).coverage()
        assert cov["LNC"] == {"rows": 1, "categories": {"lab": 1},
                              "code_classes": {}}

    def test_service_walks_the_metadata_once_and_returns_copies(self) -> None:
        s = TestSemanticCoverage()._service(self.ROWS)
        walks = []
        real = s._semantic_engine.coverage

        def counting(*a, **k):
            walks.append(1)
            return real(*a, **k)

        s._semantic_engine.coverage = counting  # type: ignore[method-assign]
        first = s.index_coverage("semantic")
        first["vocabularies"]["LNC"]["rows"] = 999
        second = s.index_coverage("semantic")
        assert len(walks) == 1  # recomputed on every call before the fix
        assert second["vocabularies"]["LNC"]["rows"] == 1

    def test_service_needs_only_the_engine_public_surface(self) -> None:
        # The service used to call engine._ensure_loaded() and walk
        # engine._metadata itself. An engine that offers the public
        # contract (coverage, loaded_categories, space_id, index_dir) and
        # no private layout must be enough.
        class _PublicOnly:
            space_id = "esp_x"
            index_dir = Path("/x/semantic/rel-1")

            def coverage(self, code_classifier=None):
                return {"LNC": {"rows": 1, "categories": {"lab": 1},
                                "code_classes": {"numeric": 1}}}

            loaded_categories = ["lab"]

        s = SearchService.__new__(SearchService)
        s._semantic_coverage_memo = None
        s._semantic_engine = _PublicOnly()
        s._ensure_semantic = lambda: s._semantic_engine  # type: ignore[method-assign]
        cov = s.index_coverage("semantic")
        assert cov["vocabularies"]["LNC"]["code_classes"] == {
            "numeric": 1, "LA": 0, "LP": 0, "other": 0,
        }
        assert cov["categories"] == ["lab"]
        assert cov["index_version"] == "esp_x@rel-1"
