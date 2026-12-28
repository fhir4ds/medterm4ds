"""EV5681 (QC-06 search, SKEPTIC) — the source filter on every mode, and
the service boundary.

1. A source-filtered page is filled before it is cut. The semantic mode
   grows its fetch until the filter has ``count`` rows (WP-68 item 4,
   CR5-002); the lexical mode fetched a fixed ``max(count * 3, 10)`` and
   the hybrid mode's semantic side a fixed ``depth = max(25, count)``, so
   a vocabulary that is crowded out of that pool answered a short page
   (production: 'diabetes' in ICD-10-CM, lexical count=5 -> 2 rows where
   20 exist; 'pneumonia' in ICD-10-PCS, hybrid count=20 -> 1 row where
   20 exist).
2. ``SearchService`` refuses an explicitly empty ``sources`` itself (QC-425
   lived in the module-level ``search()`` only, so the methods widened an
   empty list to every vocabulary in the semantic and canonical modes and
   iterated a bare string per character).
3. The legacy modes check the TYPE of ``result_types`` as canonical mode
   does (EV5651-4's sibling: an int raised a bare "'int' object is not
   iterable", a dict was accepted).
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


class TestServiceRefusesEmptySources:
    @pytest.mark.parametrize("mode", ["lexical", "semantic", "hybrid", "canonical"])
    def test_empty_list_is_refused_in_every_mode(self, svc: SearchService, mode: str) -> None:
        with pytest.raises(ValueError, match="at least one non-empty vocabulary"):
            svc.search("diabetes", mode=mode, sources=[])

    @pytest.mark.parametrize("method", ["search", "lexical", "semantic", "hybrid", "canonical"])
    def test_bare_string_is_refused(self, svc: SearchService, method: str) -> None:
        with pytest.raises(TypeError, match="sources must be a list"):
            getattr(svc, method)("diabetes", **({"mode": "lexical"} if method == "search" else {}), sources="RXNORM")

    @pytest.mark.parametrize("method", ["search", "lexical", "semantic", "hybrid", "canonical"])
    @pytest.mark.parametrize("kind", ["set", "generator"])
    def test_a_set_or_generator_is_refused(self, svc: SearchService, method: str, kind: str) -> None:
        # A filter is a list or tuple; anything else is a named TypeError
        # before a mode runs (a set or generator has no second pass).
        value = {"RXNORM"} if kind == "set" else (s for s in ("RXNORM",))
        with pytest.raises(TypeError, match="sources must be a list of vocabulary names"):
            getattr(svc, method)("diabetes", **({"mode": "lexical"} if method == "search" else {}), sources=value)

    def test_an_empty_name_beside_a_real_one_is_filtered(self, svc: SearchService) -> None:
        got = svc.lexical("diabetes type", sources=["ICD10CM", ""], count=3)
        assert [r.code for r in got] == ["I0", "I1", "I2"]


class TestLegacyResultTypesTypeCheck:
    @pytest.mark.parametrize("mode", ["lexical", "semantic", "hybrid"])
    def test_an_int_is_a_named_error(self, svc: SearchService, mode: str) -> None:
        with pytest.raises(TypeError, match="result_types must be a string or a list of strings"):
            svc.search("diabetes", mode=mode, result_types=5)

    @pytest.mark.parametrize("mode", ["lexical", "semantic", "hybrid"])
    def test_a_mapping_is_refused_like_canonical(self, svc: SearchService, mode: str) -> None:
        with pytest.raises(TypeError, match="result_types must be a string or a list of strings"):
            svc.search("diabetes", mode=mode, result_types={"lab": 1})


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


class TestCliSourcesSeparator:
    """EV5681-5: ``search --sources`` takes comma-separated names like the
    other commands; a value with no usable name is refused (`,` answered
    0 rows with rc 0, and ``RXNORM,`` was read as one unknown name)."""

    @pytest.mark.parametrize("value", [[","], [",,"], ["", ","], [" , "]])
    def test_separator_only_is_refused(self, value, capsys) -> None:
        from medterm4ds.apps.cli import main

        with pytest.raises(SystemExit) as exc_info:
            main(["search", "insulin", "--mode", "lexical", "--sources"] + value)
        assert "--sources must contain at least one non-empty vocabulary name" in str(exc_info.value.code)

    def test_names_are_split_on_commas(self, monkeypatch, capsys) -> None:
        from medterm4ds.apps import cli
        from medterm4ds.services import search as search_mod

        seen: dict = {}

        def _fake(query, **kwargs):
            seen.update(kwargs)
            return []

        monkeypatch.setattr(search_mod, "search", _fake)
        rc = cli.main([
            "search", "insulin", "--mode", "lexical", "--limit", "3",
            "--sources", "RXNORM,", "SNOMEDCT_US",
        ])
        assert rc in (0, None)
        assert seen["sources"] == ["RXNORM", "SNOMEDCT_US"]
        assert seen["count"] == 3


class TestCliResultTypesSeparator:
    """EV5682-1: ``search --result-types`` splits on commas like
    ``--sources``; 'lab,medication' used to be one unknown name."""

    @pytest.mark.parametrize("mode", ["lexical", "canonical"])
    def test_values_are_split_on_commas(self, monkeypatch, capsys, mode) -> None:
        from medterm4ds.apps import cli
        from medterm4ds.services import search as search_mod

        seen: dict = {}

        def _fake(query, **kwargs):
            seen.update(kwargs)
            return []

        monkeypatch.setattr(search_mod, "search", _fake)
        rc = cli.main([
            "search", "insulin", "--mode", mode, "--limit", "3",
            "--result-types", "lab,", "", "medication",
        ])
        assert rc in (0, None)
        assert seen["result_types"] == ["lab", "medication"]
        assert "not search categories" not in capsys.readouterr().err
