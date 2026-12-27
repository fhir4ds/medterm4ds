"""EV5681 (QC-06 search, SKEPTIC) — a source-filtered page is filled before
it is cut. The semantic mode
   grows its fetch until the filter has ``count`` rows (WP-68 item 4,
   CR5-002); the lexical mode fetched a fixed ``max(count * 3, 10)`` and
   the hybrid mode's semantic side a fixed ``depth = max(25, count)``, so
   a vocabulary that is crowded out of that pool answered a short page
   (production: 'diabetes' in ICD-10-CM, lexical count=5 -> 2 rows where
   20 exist; 'pneumonia' in ICD-10-PCS, hybrid count=20 -> 1 row where
   20 exist).
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path

import pytest

from medterm4ds.services.search import SearchService

_TOKEN_RE = re.compile(r"[a-zA-Z]{3,}")


def _fill(docs: list[dict], n: int = 280) -> list[dict]:
    """Unique-word rows: the v3 df-prune drops a token that is in more than
    15% of a category's documents, which in a tiny index would be every
    query token."""
    return docs + [
        {"code": f"F{i}", "system": "msh", "name": f"filler{i} word{i}"}
        for i in range(n)
    ]


def _build_index(category: str, docs: list[dict]) -> dict:
    postings: dict[str, list[list]] = {}
    names, friendly, codes, systems, doc_lengths = [], [], [], [], []
    for rid, d in enumerate(docs):
        names.append(d["name"])
        codes.append(d["code"])
        systems.append(d["system"])
        friendly.append(d["name"])
        toks = [t.lower() for t in _TOKEN_RE.findall(d["name"])]
        doc_lengths.append(max(len(toks), 1))
        for tok, tf in Counter(toks).items():
            postings.setdefault(tok, []).append([rid, float(tf)])
    n = len(docs)
    idf = {t: math.log(1.0 + n / len(pl)) for t, pl in postings.items()}
    return {
        "version": 2, "category": category, "num_records": n,
        "avg_doc_length": 20.0, "names": names, "postings": postings, "idf": idf,
        "doc_lengths": doc_lengths, "rid_to_friendly_name": friendly,
        "rid_to_code": codes, "rid_to_system": systems,
        "rid_to_canonical_code": list(codes), "rid_to_canonical_system": list(systems),
        "rid_to_ingredient_codes": [[] for _ in docs],
    }


@pytest.fixture()
def svc(tmp_path: Path) -> SearchService:
    # The 'condition' category is shared by SNOMED CT and ICD-10-CM; the
    # SNOMED rows score higher (the term twice), so a pool of 15 holds 12
    # SNOMED rows and 3 of the 8 ICD-10-CM rows.
    (tmp_path / "condition_bm25.json").write_text(json.dumps(_build_index("condition", [
        {"code": f"S{i}", "system": "snomedct_us", "name": f"Diabetes diabetes type {i}"}
        for i in range(12)
    ] + [
        {"code": f"I{i}", "system": "icd10cm", "name": f"Diabetes mellitus type {i}"}
        for i in range(8)
    ] + _fill([]))))
    (tmp_path / "medication_bm25.json").write_text(json.dumps(_build_index("medication", [
        {"code": "T1", "system": "snomedct_us", "name": "Alteplase 50 MG Injection"},
        {"code": "T2", "system": "snomedct_us", "name": "Alteplase 100 MG Injection"},
    ] + _fill([]))))
    return SearchService(search_index_dir=str(tmp_path), embedding_model_dir=str(tmp_path / "no_model"))

class TestLexicalSourceFilterFillsThePage:
    def test_count_five_returns_five_where_eight_exist(self, svc: SearchService) -> None:
        got = svc.lexical("diabetes type", sources=["ICD10CM"], count=5)
        assert [r.code for r in got] == ["I0", "I1", "I2", "I3", "I4"]

    def test_a_page_is_a_prefix_of_the_larger_page(self, svc: SearchService) -> None:
        full = [r.code for r in svc.lexical("diabetes type", sources=["ICD10CM"], count=20)]
        assert len(full) == 8
        for c in range(1, 9):
            assert [r.code for r in svc.lexical("diabetes type", sources=["ICD10CM"], count=c)] == full[:c]

    def test_no_filter_is_unchanged(self, svc: SearchService) -> None:
        got = [r.code for r in svc.lexical("diabetes type", count=5)]
        assert len(got) == 5 and set(got) <= {f"S{i}" for i in range(12)}

class TestHybridSourceFilterFillsThePage:
    @staticmethod
    def _svc(svc: SearchService) -> SearchService:
        # 30 RxNorm rows crowd the semantic pool ahead of 5 SNOMED rows.
        raw = [
            {"code": f"R{i}", "system": "rxnorm", "display": f"other {i}",
             "score": 0.99 - i * 0.001, "match_grade": "certain"}
            for i in range(30)
        ] + [
            {"code": f"A{i + 1}", "system": "snomedct_us", "display": f"Alteplase {i} MG Injection",
             "score": 0.90 - i * 0.001, "match_grade": "probable"}
            for i in range(5)
        ]

        class _Engine:
            space_id = "esp_x"
            index_dir = None

            def search(self, query, categories, top_k):
                return raw[: min(top_k, len(raw))]

            def search_exhausted(self, categories, top_k):
                return top_k >= len(raw)

        svc._semantic_engine = _Engine()  # type: ignore[assignment]
        svc._ensure_semantic = lambda: svc._semantic_engine  # type: ignore[method-assign]
        return svc

    def test_count_five_returns_five(self, svc: SearchService) -> None:
        got = self._svc(svc).hybrid("alteplase", sources=["SNOMEDCT_US"], count=5)
        assert len(got) == 5 and {r.source for r in got} == {"SNOMEDCT_US"}

    def test_a_page_is_a_prefix_of_the_larger_page(self, svc: SearchService) -> None:
        s = self._svc(svc)
        full = [(r.source, r.code) for r in s.hybrid("alteplase", sources=["SNOMEDCT_US"], count=7)]
        assert len(full) == 7
        for c in range(1, 8):
            assert [(r.source, r.code) for r in s.hybrid("alteplase", sources=["SNOMEDCT_US"], count=c)] == full[:c]

class TestSemanticLadderBound:
    """EV5681-4: the ladder's bound is SOURCE_FILTER_FETCH_CAP, not the
    page cap. With the first target hit at raw rank 197 the pool of 200
    (15 -> 45 -> 135 -> 200) holds three targets; the page needs five."""

    def test_a_target_ranked_150th_fills_the_page(self) -> None:
        s = SearchService.__new__(SearchService)
        raw = [
            {"code": f"R{i}", "system": "rxnorm", "display": "other",
             "score": 0.99, "match_grade": "certain"}
            for i in range(197)
        ] + [
            {"code": f"S{i}", "system": "snomedct_us", "display": "target",
             "score": 0.90, "match_grade": "probable"}
            for i in range(5)
        ]

        class _Engine:
            space_id = "esp_x"
            index_dir = None

            def search(self, query, categories, top_k):
                return raw[: min(top_k, len(raw))]

            def search_exhausted(self, categories, top_k):
                return top_k >= len(raw)

        s._semantic_engine = _Engine()  # type: ignore[assignment]
        s._ensure_semantic = lambda: s._semantic_engine  # type: ignore[method-assign]
        got = s._semantic_impl("q", ["medication"], sources=["SNOMEDCT_US"], count=5)
        assert [r.code for r in got] == [f"S{i}" for i in range(5)]
