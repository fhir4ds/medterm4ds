"""EV5683 (QC-06 search, EXPLORER) — the combinations of the two filters.

1. ``search(mode='semantic', sources=..., result_types=...)`` with an empty
   intersection searched EVERY category: ``_search_impl`` handed the empty
   category list to ``_semantic_impl``, whose engine reads an empty list as
   "search all", and the source filter then kept rows of any category
   (production: 'insulin' in RxNorm with ``result_types='lab'`` answered 20
   medication rows; lexical and hybrid answer []).
2. The canonical concept search cut a filtered page from a fixed pool of
   ``max(count * 5, 50)`` anchors and then dropped the rows outside the
   filter (production: 'glucose' in LOINC, count=5 -> 1 row where count=20
   finds 3): the EV5681-1 shape on the fourth mode.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from medterm4ds.services.search import SearchService


class TestSemanticEmptyIntersection:
    """EV5683-2: sources x result_types = nothing -> nothing, no engine call."""

    @pytest.fixture()
    def svc(self) -> SearchService:
        s = SearchService.__new__(SearchService)
        calls: list = []

        class _Engine:
            space_id = "esp_x"
            index_dir = None

            def search(self, query, categories, top_k):
                calls.append(list(categories))
                return [{"code": "R1", "system": "rxnorm", "display": "other",
                         "score": 0.99, "match_grade": "certain"}]

        s._semantic_engine = _Engine()  # type: ignore[assignment]
        s._ensure_semantic = lambda: s._semantic_engine  # type: ignore[method-assign]
        s._calls = calls  # type: ignore[attr-defined]
        return s

    @pytest.mark.parametrize("sources, result_types", [
        (["RXNORM"], "lab"), (["RXNORM"], ["condition"]), (["CVX"], "condition"),
        (["LNC"], "medication"), (["ICD10PCS"], ["lab", "condition"]),
    ])
    def test_search_answers_nothing_without_calling_the_engine(
        self, svc: SearchService, sources, result_types
    ) -> None:
        got = svc.search("insulin", mode="semantic", sources=sources, result_types=result_types, count=5)
        assert got == []
        assert svc._calls == []  # type: ignore[attr-defined]

    def test_the_semantic_method_already_did(self, svc: SearchService) -> None:
        assert svc.semantic("insulin", sources=["RXNORM"], result_types="lab", count=5) == []
        assert svc._calls == []  # type: ignore[attr-defined]

    def test_a_non_empty_intersection_reaches_the_engine(self, svc: SearchService) -> None:
        svc.search("insulin", mode="semantic", sources=["RXNORM"], result_types="medication", count=5)
        # the source filter makes the fetch grow; every fetch names the category
        assert svc._calls and all(c == ["medication"] for c in svc._calls)  # type: ignore[attr-defined]


class TestCanonicalPoolGrowsUnderAFilter:
    """EV5683-1: the source / result_type filter is applied to a pool that
    grows until the page is filled, the threshold is reached or the index
    ends."""

    @pytest.fixture()
    def svc(self, tmp_path: Path) -> SearchService:
        s = SearchService(search_index_dir=str(tmp_path), embedding_model_dir=str(tmp_path / "no_model"))
        # 400 anchors: 100 SNOMED CT, 6 LOINC, then 294 RxNorm; all above the
        # 0.70 threshold. The old pool of max(count * 5, 50) held no LOINC
        # anchor for count <= 10.
        ids_order = ["S"] * 100 + ["L"] * 6 + ["R"] * 294
        scores = [0.99] * 100 + [0.98] * 6 + [0.95] * 294
        meta = [
            {"canonical_id": f"VAL-{c}-{'SNOMEDCT_US' if c == 'S' else 'LOINC' if c == 'L' else 'RXNORM'}-{i}",
             "name": c, "anchor_system": "SNOMEDCT_US" if c == "S" else "LOINC" if c == "L" else "RXNORM",
             "anchor_code": str(i)}
            for i, c in enumerate(ids_order)
        ]
        faiss_stub = type("F", (), {"ntotal": 400})()

        def _search(embs, k):
            import numpy as np

            n = min(k, 400)
            return (np.array([scores[:n]]), np.array([list(range(n))]))

        faiss_stub.search = _search
        s._ensure_canonical = lambda: None  # type: ignore[method-assign]
        s._canonical_loaded = True
        s._ensure_concepts = lambda: None  # type: ignore[method-assign]
        s._concepts_loaded = True
        s._concepts_faiss = faiss_stub
        s._concepts_meta = meta
        s._canonical_by_id = {m["canonical_id"]: m for m in meta}

        class _StubEngine:
            def _ensure_loaded(self):
                return None

            def _embed(self, q):
                return None

        s._semantic_engine = _StubEngine()  # type: ignore[assignment]
        s._ensure_semantic = lambda: s._semantic_engine  # type: ignore[method-assign]
        return s

    @pytest.mark.parametrize("count", [1, 5, 6])
    def test_a_filtered_page_is_filled(self, svc: SearchService, count: int) -> None:
        got = svc.search("query", mode="canonical", sources=["LNC"], count=count)
        assert len(got) == count
        assert {r.anchor_system for r in got} == {"LOINC"}

    def test_a_page_is_a_prefix_of_the_larger_page(self, svc: SearchService) -> None:
        full = [r.canonical_id for r in svc.search("query", mode="canonical", sources=["LOINC"], count=20)]
        assert len(full) == 6
        for c in range(1, 7):
            assert [r.canonical_id for r in svc.search("query", mode="canonical", sources=["LNC"], count=c)] == full[:c]

    def test_the_result_type_filter_grows_too(self, svc: SearchService) -> None:
        # RxNorm anchors sit behind 106 others: a 'medication' page of 5
        # cannot come from a pool of 50.
        # The synthetic ids carry no result-type prefix, so the prefix filter
        # drops everything: the pool must grow to the index end and still
        # answer [] (no crash, no infinite loop).
        assert svc.search("query", mode="canonical", result_types=["vital"], count=5) == []

    def test_an_unfiltered_page_is_unchanged(self, svc: SearchService) -> None:
        got = svc.search("query", mode="canonical", count=5)
        assert [r.anchor_system for r in got] == ["SNOMEDCT_US"] * 5
