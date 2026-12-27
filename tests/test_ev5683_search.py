"""EV5683 (QC-06 search, EXPLORER) — the combinations of the two filters.

1. ``search(mode='semantic', sources=..., result_types=...)`` with an empty
   intersection searched EVERY category: ``_search_impl`` handed the empty
   category list to ``_semantic_impl``, whose engine reads an empty list as
   "search all", and the source filter then kept rows of any category
   (production: 'insulin' in RxNorm with ``result_types='lab'`` answered 20
   medication rows; lexical and hybrid answer []).
"""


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

