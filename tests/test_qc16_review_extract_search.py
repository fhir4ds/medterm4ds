"""Code review remediation (v0.0.16 review 2), extraction and search half.

CR-011 'left arm' -> Anorectal Manometry at `exact` (acronym surface + label-dropping
retry on a derived query); CR-012 the participle rule at the NER boundary; CR-013
``NlpPipeline._ensure_loaded`` publishes a half-built pipeline; CR-014 a bad
``MEDTERM4DS_EXTRACTION_MIN_GRADE`` breaks ``import medterm4ds``; CR-015 one lock for
four lazy loads; CR-016 the count cap is named where it is enforced.

Live-stack tests (they load GLiNER and SapBERT) carry the ``slow`` marker
(deselected by default, like ``tests/test_corpora_ner.py``).
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _live_stack() -> None:
    pytest.importorskip("medspacy")
    pytest.importorskip("gliner")
    pytest.importorskip("faiss")


# ---------------------------------------------------------------------------
# CR-014 — a bad MEDTERM4DS_EXTRACTION_MIN_GRADE must not break the import
# ---------------------------------------------------------------------------

def _import_with_env(extra_env: dict[str, str]) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEDTERM4DS_")}
    env.update(extra_env)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-c",
         "import medterm4ds; from medterm4ds.apps import cli, fhir_api, mcp; "
         "from medterm4ds.services import extraction; "
         "print(extraction.DEFAULT_MIN_GRADE)"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=300,
    )


class TestCr014BadMinGradeKnobKeepsTheImport:
    def test_import_warns_by_name_and_keeps_the_default(self):
        done = _import_with_env({"MEDTERM4DS_EXTRACTION_MIN_GRADE": "bogus"})
        assert done.returncode == 0, done.stderr
        assert "MEDTERM4DS_EXTRACTION_MIN_GRADE" in done.stderr, done.stderr
        assert "bogus" in done.stderr, done.stderr
        assert done.stdout.strip().endswith("certain"), done.stdout

    def test_a_valid_value_is_honoured_without_a_warning(self):
        done = _import_with_env({"MEDTERM4DS_EXTRACTION_MIN_GRADE": "probable"})
        assert done.returncode == 0, done.stderr
        assert done.stdout.strip().endswith("probable"), done.stdout
        assert "MEDTERM4DS_EXTRACTION_MIN_GRADE" not in done.stderr, done.stderr

    def test_the_call_time_read_still_refuses_the_bad_value(self, monkeypatch):
        import medterm4ds.services.extraction as ex

        monkeypatch.setenv("MEDTERM4DS_EXTRACTION_MIN_GRADE", "bogus")
        with pytest.raises(ValueError, match="MEDTERM4DS_EXTRACTION_MIN_GRADE must be one of"):
            ex._env_min_grade_override()


# ---------------------------------------------------------------------------
# CR-013 — _ensure_loaded must hand every caller a fully built pipeline
# ---------------------------------------------------------------------------

def _pipeline_with_fakes(monkeypatch: pytest.MonkeyPatch) -> object:
    """A real ``NlpPipeline`` whose heavy dependencies are replaced by fakes, so the
    REAL ``_load`` (and therefore the real publication order) runs."""
    from medterm4ds.core import env as core_env
    from medterm4ds.core import runtime
    from medterm4ds.services import extraction as ex

    class FakeNlp:
        pipe_names: list[str] = []

    class FakeGliner:
        @staticmethod
        def from_pretrained(name, revision=None):  # noqa: ANN001, ANN205
            return object()

    monkeypatch.setattr("medterm4ds.core.artifact_manifest.ACCEPTED_NER_CALIBRATIONS", set())
    monkeypatch.setattr(runtime, "apply_thread_pinning", lambda: None)
    monkeypatch.setattr("gliner.GLiNER", FakeGliner)
    monkeypatch.setattr(core_env, "resolve_device", lambda _param: "cpu")
    monkeypatch.setattr("medspacy.load", lambda **_kwargs: FakeNlp())
    monkeypatch.setattr(ex, "_register_context_arbiter", lambda _nlp: None)
    monkeypatch.setattr("spacy.load", lambda _name, disable=None: object())
    return ex.NlpPipeline()


class TestCr013PipelinePublishedWhenBuilt:
    @pytest.mark.parametrize("stage", ["cue", "parser"])
    def test_a_caller_arriving_mid_load_waits_for_a_built_pipeline(self, monkeypatch, stage):
        """Thread B calls ``_ensure_loaded`` while A is inside the slow step named by
        ``stage``. Before the fix B returned at once with ``_nlp`` set and either
        ``_cue_annotator is None`` (TypeError at ``self._cue_annotator(doc)``) or
        ``_parser_loaded`` True over ``_parser_nlp None``."""
        from medterm4ds.services import extraction as ex

        pipeline = _pipeline_with_fakes(monkeypatch)
        seen: dict[str, object] = {}
        b_started = threading.Event()
        loads: list[int] = []
        real_load = ex.NlpPipeline._load

        def counting_load(self) -> None:  # noqa: ANN001
            loads.append(1)
            real_load(self)

        def caller_b() -> None:
            b_started.set()
            pipeline._ensure_loaded()  # noqa: SLF001 — the seam under contract
            # What B may use the moment the fast path lets it through.
            seen["returned_with"] = (
                "cue_built" if pipeline._cue_annotator is not None else "cue_None",  # noqa: SLF001
                "parser_consistent"
                if not pipeline._parser_loaded or pipeline._parser_nlp is not None  # noqa: SLF001
                else "parser_flag_over_None",
            )

        def start_b_inside_the_window() -> None:
            threading.Thread(target=caller_b).start()
            assert b_started.wait(timeout=5)
            time.sleep(0.3)  # B reaches the fast path inside this window

        class SlowCue(ex.Mt4dsCueAnnotator):
            def __init__(self, nlp) -> None:
                if stage == "cue":
                    start_b_inside_the_window()
                super().__init__(nlp)

        def slow_spacy_load(name, disable=None):  # noqa: ANN001, ARG001
            if stage == "parser":
                start_b_inside_the_window()
            return object()

        monkeypatch.setattr(ex.NlpPipeline, "_load", counting_load)
        monkeypatch.setattr(ex, "Mt4dsCueAnnotator", SlowCue)
        monkeypatch.setattr("spacy.load", slow_spacy_load)

        pipeline._ensure_loaded()  # noqa: SLF001 — thread A, holds the lock
        time.sleep(0.1)
        assert seen == {"returned_with": ("cue_built", "parser_consistent")}, (
            f"stage={stage}: a caller was admitted with a half-built pipeline: {seen}"
        )
        # A's own pipeline is complete, and the one load served both callers.
        assert pipeline._nlp is not None and pipeline._cue_annotator is not None  # noqa: SLF001
        assert pipeline._parser_nlp is not None and pipeline._parser_loaded  # noqa: SLF001
        assert len(loads) == 1


# ---------------------------------------------------------------------------
# CR-015 — one lock for four lazy loads
# ---------------------------------------------------------------------------

_LOADS = {  # entry -> (flag it sets, locked body)
    "_ensure_bm25": ("_bm25_loaded", "_ensure_bm25_locked"),
    "_ensure_canonical": ("_canonical_loaded", "_ensure_canonical_locked"),
    "_ensure_concepts": ("_concepts_loaded", "_ensure_concepts_locked"),
}


def _bare_service() -> object:
    """A SearchService without __init__ (environment, paths): only the lazy-load state."""
    from medterm4ds.services.search import SearchService

    service = SearchService.__new__(SearchService)
    for lock in ("_bm25_lock", "_canonical_lock", "_concepts_lock", "_semantic_lock"):
        setattr(service, lock, threading.Lock())
    service._bm25_indexes = {}
    service._bm25_loaded = False
    service._canonical_by_id = {}
    service._canonical_loaded = False
    service._concepts_faiss = None
    service._concepts_meta = []
    service._concepts_loaded = False
    service._semantic_engine = None
    return service


def _fake_semantic_engine(monkeypatch: pytest.MonkeyPatch, delay: float = 0.0) -> None:
    import medterm4ds.engines.fhir.semantic as semantic_module
    from medterm4ds.services.search import SearchService

    monkeypatch.setattr(SearchService, "_resolve_semantic_layouts", lambda self: ("/m", "/i"))

    def engine(*args, **kwargs):  # noqa: ANN001, ANN003
        time.sleep(delay)
        return object()

    monkeypatch.setattr(semantic_module, "SemanticSearchEngine", engine)


def _release_together(n: int, target) -> list[str]:  # noqa: ANN001
    errors: list[str] = []
    barrier = threading.Barrier(n)

    def worker() -> None:
        try:
            barrier.wait(timeout=30)
            target()
        except BaseException as exc:  # noqa: BLE001 — a worker error is the finding
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "a worker thread hung (deadlock?)"
    return errors


class TestCr015LoadsDoNotBlockEachOther:
    @pytest.mark.parametrize("cold,warm", [
        ("_ensure_concepts", "_ensure_bm25"),
        ("_ensure_semantic", "_ensure_bm25"),
        ("_ensure_canonical", "_ensure_bm25"),
        ("_ensure_semantic", "_ensure_concepts"),
        ("_ensure_concepts", "_ensure_canonical"),
    ])
    def test_a_warm_call_does_not_wait_behind_another_resources_cold_load(
        self, monkeypatch, cold, warm,
    ):
        """Thread A holds the cold load of one resource open; thread B asks for
        another and must finish while A is still held. Measured on the live stack
        before the fix: four ~1 ms lexical calls returned after 16.0-16.3 s."""
        from medterm4ds.services.search import SearchService

        held = threading.Event()
        release = threading.Event()
        service = _bare_service()
        errors: list[str] = []

        def hold(*_args) -> tuple[str, str]:
            held.set()
            assert release.wait(timeout=30), "the test never released the cold load"
            return "/model", "/index"

        if cold == "_ensure_semantic":
            _fake_semantic_engine(monkeypatch)
            monkeypatch.setattr(SearchService, "_resolve_semantic_layouts", lambda self: hold())
        else:
            monkeypatch.setattr(SearchService, _LOADS[cold][1], lambda self: hold())
        warm_flag, warm_body = _LOADS[warm]

        def warm_load(self) -> None:  # noqa: ANN001
            setattr(self, warm_flag, True)

        monkeypatch.setattr(SearchService, warm_body, warm_load)

        def call(name: str) -> None:
            try:
                getattr(service, name)()
            except BaseException as exc:  # noqa: BLE001 — a worker error is the finding
                errors.append(f"{type(exc).__name__}: {exc}")

        a = threading.Thread(target=call, args=(cold,), daemon=True)
        a.start()
        assert held.wait(timeout=30)
        b = threading.Thread(target=call, args=(warm,), daemon=True)
        b.start()
        b.join(timeout=5)
        finished_while_held = not b.is_alive()
        release.set()
        a.join(timeout=30)
        b.join(timeout=30)
        assert not errors, errors
        assert finished_while_held, f"{warm} waited behind the cold {cold}: one shared lock"
        assert getattr(service, warm_flag) is True

    @pytest.mark.parametrize("name", sorted(_LOADS))
    def test_each_load_still_runs_once_under_a_cold_burst(self, monkeypatch, name):
        """The EV5649-2 double-check survives: 8 callers, one load body, and every
        caller comes back to find the flag set (none slips past a half-done load).
        The fake body starts with the real bodies' first statement, the re-check."""
        from medterm4ds.services.search import SearchService

        flag, body_name = _LOADS[name]
        service = _bare_service()
        bodies: list[int] = []

        def body(self) -> None:  # noqa: ANN001
            if getattr(self, flag):  # double-check under the lock
                return
            time.sleep(0.05)  # the window a second loader would enter
            bodies.append(1)
            setattr(self, flag, True)

        monkeypatch.setattr(SearchService, body_name, body)
        seen: list[bool] = []
        lock = threading.Lock()

        def call() -> None:
            getattr(service, name)()
            with lock:
                seen.append(getattr(service, flag))

        errors = _release_together(8, call)
        assert not errors, errors
        assert bodies == [1], f"{name} body ran {len(bodies)}x"
        assert seen == [True] * 8

    def test_the_semantic_engine_is_still_built_once_under_a_cold_burst(self, monkeypatch):

        service = _bare_service()
        _fake_semantic_engine(monkeypatch)
        import medterm4ds.engines.fhir.semantic as semantic_module

        inner = semantic_module.SemanticSearchEngine
        built: list[int] = []
        engines: list[int] = []
        lock = threading.Lock()

        def counting_engine(*args, **kwargs):  # noqa: ANN001, ANN003
            time.sleep(0.02)  # the window a second builder would enter
            with lock:
                built.append(1)
            return inner(*args, **kwargs)

        monkeypatch.setattr(semantic_module, "SemanticSearchEngine", counting_engine)

        def call() -> None:
            engine = service._ensure_semantic()  # noqa: SLF001 — the seam under contract
            with lock:
                engines.append(id(engine))

        errors = _release_together(12, call)
        assert not errors, errors
        assert built == [1], f"the engine was built {len(built)}x"
        assert len(set(engines)) == 1, "callers were handed different engines"

    def test_a_mixed_cold_burst_loads_each_resource_once_without_deadlock(self, monkeypatch):
        from medterm4ds.services.search import SearchService

        service = _bare_service()
        bodies: dict[str, int] = {}
        lock = threading.Lock()

        def counting(flag: str):  # noqa: ANN001
            def body(self) -> None:  # noqa: ANN001
                if getattr(self, flag, None):  # double-check under the lock
                    return
                time.sleep(0.02)
                with lock:
                    bodies[flag] = bodies.get(flag, 0) + 1
                setattr(self, flag, True)
            return body

        for _name, (flag, body_name) in _LOADS.items():
            monkeypatch.setattr(SearchService, body_name, counting(flag))
        import medterm4ds.engines.fhir.semantic as semantic_module

        monkeypatch.setattr(SearchService, "_resolve_semantic_layouts", lambda self: ("/m", "/i"))
        monkeypatch.setattr(
            semantic_module, "SemanticSearchEngine",
            lambda *a, **k: counting("_semantic_engine")(service) or object(),
        )

        order = ["_ensure_semantic", "_ensure_canonical", "_ensure_concepts", "_ensure_bm25"]

        def call(i: int) -> None:
            # each caller starts at a different resource: every lock-order permutation
            for name in order[i:] + order[:i]:
                getattr(service, name)()

        starts = iter(range(12))
        errors = _release_together(12, lambda: call(next(starts) % len(order)))
        assert not errors, f"mixed burst raised (a deadlock shows as a hung worker): {errors}"
        assert bodies == {"_bm25_loaded": 1, "_canonical_loaded": 1, "_concepts_loaded": 1, "_semantic_engine": 1}

    def test_a_cold_release_resolution_is_single_flight(self, monkeypatch):
        """Separate locks let two cold loaders resolve the release at once; the
        release resolver (which may download) must still run once per key."""
        from medterm4ds.services import search as search_module

        monkeypatch.setattr(search_module, "_TERM_CACHE", {})
        monkeypatch.setattr(search_module, "_LAYOUT_TERMINOLOGY", True)
        import medterm4ds.core.artifact_manifest as manifest
        import medterm4ds.core.terminology as term

        monkeypatch.setattr(manifest, "effective_embedding_space", lambda: "space")
        monkeypatch.setattr(search_module, "_terminology_root", lambda: "root")
        monkeypatch.setattr(term, "release", lambda: "rel")
        monkeypatch.setattr(term, "release_explicitly_pinned", lambda: False)
        monkeypatch.setattr(search_module, "_local_artifacts_present", lambda: False)
        resolutions: list[int] = []

        def resolve(root, space_id=None):  # noqa: ANN001
            return None  # nothing cached: every caller wants the download

        def download(root, space_id=None):  # noqa: ANN001
            time.sleep(0.05)  # the window a second downloader would enter
            resolutions.append(1)
            return "PATHS"

        monkeypatch.setattr(term, "resolve", resolve)
        monkeypatch.setattr(term, "download", download)
        errors = _release_together(8, search_module._resolve_terminology)
        assert not errors, errors
        assert resolutions == [1], f"the release was resolved {len(resolutions)}x for one key"
        assert list(search_module._TERM_CACHE) == [("root", "rel", "space")]


# ---------------------------------------------------------------------------
# CR-011 — an acronym surface reached by a common word
# ---------------------------------------------------------------------------

_ARM_ROWS = [  # (canonical_id, surface, is_alias, score for every query)
    ("VAL-PROC-SNOMED-713501009", "ARM", True),
    ("VAL-COND-SNOMED-33225004", "ARM", True),
    ("VAL-COND-SNOMED-404053004", "ARMS", True),
    ("VAL-SYMP-SNOMED-102556003", "Upper arm pain", False),
    ("VAL-COND-SNOMED-415297005", "RLF", True),
]


def _concept_service(rows, scores: dict[str, list[float]]):
    """A SearchService whose concept index is a table: ``scores[query]`` gives the
    cosine of each metadata row for that query, in ``rows`` order."""
    from medterm4ds.services.search import SearchService

    class Vec(list):  # what engine._embed / embed_batch hand to faiss
        def tolist(self):  # noqa: ANN201
            return list(self)

    class FakeFaiss:
        ntotal = len(rows)

        def __init__(self) -> None:
            self.queries: list[str] = []

        def search(self, embs, k):  # noqa: ANN001, ANN201
            queries = [e[0] if isinstance(e, list) else e for e in embs.tolist()]
            self.queries.extend(queries)
            out_s, out_i = [], []
            for q in queries:
                pairs = sorted(zip(scores[q], range(len(rows)), strict=True), reverse=True)
                pairs = [p for p in pairs if p[0] >= 0.70][:k]
                out_s.append([p[0] for p in pairs])
                out_i.append([p[1] for p in pairs])
            return out_s, out_i  # faiss shape: one flat row per query

    class FakeEngine:
        def _ensure_loaded(self) -> None:
            return None

        def _embed(self, text):  # noqa: ANN201
            return Vec([text])

        def embed_batch(self, texts):  # noqa: ANN201
            return Vec([Vec([t]) for t in texts])

    service = SearchService.__new__(SearchService)
    service._concepts_faiss = FakeFaiss()
    service._concepts_meta = [
        {"canonical_id": cid, "name": surface, "is_alias": alias, "anchor_system": "SNOMEDCT_US",
         "anchor_code": cid.rsplit("-", 1)[-1]}
        for cid, surface, alias in rows
    ]
    service._canonical_by_id = {cid: {"patient_friendly_name": f"Anchor {i}"} for i, (cid, _, _) in enumerate(rows)}
    service._alias_to_cid = {}
    service._group_terms = {}
    service._bm25_loaded = service._canonical_loaded = service._concepts_loaded = True
    service._semantic_engine = FakeEngine()
    service._concepts_space_checked = True
    return service


class TestCr011AcronymSurfaceIsNotExactForACommonWord:
    SCORES = {  # SapBERT is case-insensitive: 'arm' and 'ARM' sit at 1.0 on 'ARM'
        "arm": [1.0, 1.0, 0.99, 0.85, 0.69],
        "ARM": [1.0, 1.0, 0.99, 0.85, 0.69],
        "Arms": [0.99, 0.98, 1.0, 0.85, 0.69],
        "ARMS": [0.99, 0.98, 1.0, 0.85, 0.69],
        "left arm": [0.97, 0.96, 0.95, 0.86, 0.69],
        "Upper arm pain": [0.90, 0.89, 0.88, 1.0, 0.69],
        "RLL": [0.69, 0.69, 0.69, 0.69, 0.87],   # the nearest surface is another acronym
    }

    def _grades(self, query, **kwargs):
        service = _concept_service(_ARM_ROWS, self.SCORES)
        return [(r.canonical_id, r.match_grade, r.matched_via_display)
                for r in service.canonical(query, count=10, **kwargs)]

    def test_a_common_word_cannot_be_exact_on_an_acronym_surface(self):
        assert self._grades("arm") == [
            ("VAL-PROC-SNOMED-713501009", "possible", "ARM"),
            ("VAL-COND-SNOMED-33225004", "possible", "ARM"),
            ("VAL-COND-SNOMED-404053004", "possible", "ARMS"),
            ("VAL-SYMP-SNOMED-102556003", "probable", "Upper arm pain"),
        ]

    @pytest.mark.parametrize("query", ["ARM", "ARMS"])
    def test_the_acronym_typed_as_one_stays_exact(self, query):
        grades = {r[0]: r[1] for r in self._grades(query)}
        assert grades["VAL-PROC-SNOMED-713501009"] == "exact"
        assert grades["VAL-COND-SNOMED-404053004"] == "exact"

    def test_a_query_typed_as_an_acronym_is_not_capped(self):
        """'RLL' reaches the surface 'RLF' at 0.87: the query is typed as an
        acronym, so the rule does not apply (the live corpus relies on it)."""
        assert self._grades("RLL") == [("VAL-COND-SNOMED-415297005", "probable", "RLF")]

    def test_the_cap_follows_the_query_not_the_surface(self):
        # The same surface, two spellings: only the non-acronym spelling is capped.
        assert self._grades("left arm")[0][1] == "possible"
        assert self._grades("Upper arm pain")[0][1] == "exact"  # a word surface is untouched

    def test_the_result_types_filter_does_not_bypass_the_cap(self):
        grades = self._grades("arm", result_types=["procedure"])
        assert grades == [("VAL-PROC-SNOMED-713501009", "possible", "ARM")]

    def test_the_batch_path_grades_like_the_single_path(self):
        service = _concept_service(_ARM_ROWS, self.SCORES)
        batch = service.canonical_batch(["arm", "ARM", "Upper arm pain"], count=10)
        single = [service.canonical(q, count=10) for q in ["arm", "ARM", "Upper arm pain"]]
        assert [[(r.canonical_id, r.match_grade) for r in rows] for rows in batch] == [
            [(r.canonical_id, r.match_grade) for r in rows] for rows in single
        ]
        assert [r.match_grade for r in batch[0][:3]] == ["possible"] * 3

    def test_the_batch_alias_tail_is_capped_too(self, monkeypatch):
        """``canonical_batch`` has a second grade site behind its alias pass (the
        embedding candidates that follow an exact-alias hit)."""
        from types import SimpleNamespace

        from medterm4ds.services.search import SearchService

        service = _concept_service(_ARM_ROWS, self.SCORES)
        alias_hit = SimpleNamespace(canonical_id="VAL-MED-RXNORM-1")
        monkeypatch.setattr(
            SearchService, "_alias_dictionary_search",
            lambda self, query, result_types=None, sources=None: alias_hit,
        )
        out = service.canonical_batch(["arm"], count=10)
        assert out[0][0] is alias_hit
        assert [(r.canonical_id, r.match_grade) for r in out[0][1:]] == [
            ("VAL-PROC-SNOMED-713501009", "possible"),
            ("VAL-COND-SNOMED-33225004", "possible"),
            ("VAL-COND-SNOMED-404053004", "possible"),
            ("VAL-SYMP-SNOMED-102556003", "probable"),
        ]


class _StubSearch:
    """``canonical``/``canonical_batch``/``search`` keyed ``"<query>|<types>"``.

    An unfiltered list is ``"<query>|*"``; a list served for the label's
    categories is ``"<query>|<sorted types>"``. Records every key asked for."""

    def __init__(self, routes: dict[str, list]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    @staticmethod
    def _key(query: str, result_types) -> str:
        if result_types is None:
            return f"{query}|*"
        types = [result_types] if isinstance(result_types, str) else list(result_types)
        return f"{query}|{','.join(sorted(t.lower() for t in types))}"

    def _get(self, query, result_types) -> list:
        key = self._key(query, result_types)
        self.calls.append(key)
        return self.routes.get(key, [])

    def canonical(self, query, *, result_types=None, **_kwargs):
        return self._get(query, result_types)

    def canonical_batch(self, queries, **_kwargs):
        return [self._get(q, None) for q in queries]

    def search(self, query, *, mode=None, sources=None, count=5, result_types=None, **_kwargs):
        return self._get(query, result_types)


def _stub(monkeypatch: pytest.MonkeyPatch, routes: dict[str, list]) -> _StubSearch:
    """Rows are ``(canonical_id, score)`` or ``(canonical_id, score, name, surface)``."""
    import medterm4ds.services.search as search_module
    from medterm4ds.services.search import CanonicalSearchResult

    def anchor(cid: str, score: float, name: str | None = None, surface: str | None = None) -> CanonicalSearchResult:
        grade = "exact" if score > 0.95 else "probable" if score > 0.80 else "possible"
        return CanonicalSearchResult(
            canonical_id=cid, domain=[], anchor_system=cid.split("-")[2],
            anchor_code=cid.split("-", 3)[-1], patient_friendly_name=name or cid, score=score,
            match_grade=grade, matched_via_code="stub", matched_via_display=surface or "stub",
            total_member_count=1,
        )

    stub = _StubSearch({k: [anchor(*r) for r in v] for k, v in routes.items()})
    monkeypatch.setattr(search_module, "get_search_service", lambda: stub)
    return stub


_ARM_ROUTES = {
    # the full mention has no anchor; the qualifier-stripped 'arm' reaches the
    # acronym surface 'ARM' (Anorectal Manometry) only OUTSIDE the label's types
    "left arm|*": [],
    "arm|lab,vital": [],
    "arm|*": [("VAL-PROC-SNOMED-713501009", 1.0)],
    "metformin|*": [("VAL-MED-RXNORM-6809", 0.99)],
    # the qualifier strip is still needed: 'left knee pain' -> 'knee pain'
    "left knee pain|*": [],
    "knee pain|condition,symptom": [("VAL-SYMP-SNOMED-44169009", 0.90)],
    # the caller's own result_types is the one constraint that outranks the label
    "arm|procedure": [("VAL-PROC-SNOMED-713501009", 1.0)],
}


class TestCr011DerivedQueryKeepsTheLabelConstraint:
    @pytest.mark.parametrize("batch", [False, True], ids=["single-span", "batch"])
    def test_a_qualifier_stripped_variant_never_drops_the_label(self, monkeypatch, batch):
        """GLiNER types 'left arm' as a vital sign; the full mention has no anchor and
        the variant 'arm' has none within vital/lab. Before: the unfiltered retry
        took the first eligible row — a procedure anchor for a vital-sign span."""
        from medterm4ds.services.extraction import ExtractionService, FilteredSpan

        stub = _stub(monkeypatch, _ARM_ROUTES)
        service = ExtractionService()
        spans = [FilteredSpan(text="left arm", entity_type="vital sign", span_start=0, span_end=8)]
        if batch:
            spans.append(FilteredSpan(text="metformin", entity_type="therapeutic agent",
                                      span_start=12, span_end=21))
        out = service._resolve_spans_locked(spans, mode="canonical", min_grade="probable")
        assert [(c.matched_text, c.code) for c in out] == (
            [("metformin", "6809")] if batch else []
        )
        # The single path asks for the variant inside the label's types and
        # then, unfiltered, for a row that names 'arm' exactly; the batch path
        # fetches the variant once, unfiltered, and applies the same filter to
        # the list. Nothing is eligible: its row names 'ARM', not 'arm'.
        assert ("arm|lab,vital" in stub.calls) if not batch else ("arm|*" in stub.calls)

    def test_the_primary_mention_keeps_the_unfiltered_retry(self, monkeypatch):
        """QC-182 is untouched for the span's own text: a mislabelled mention still
        reaches its anchor through the unfiltered retry."""
        from medterm4ds.services.extraction import ExtractionService, FilteredSpan

        _stub(monkeypatch, _ARM_ROUTES)
        out = ExtractionService()._resolve_spans_locked(
            [FilteredSpan(text="arm", entity_type="vital sign", span_start=0, span_end=3)],
            mode="canonical", min_grade="probable",
        )
        assert [(c.matched_text, c.code) for c in out] == [("arm", "713501009")]

    def test_a_legitimate_qualifier_strip_still_resolves(self, monkeypatch):
        from medterm4ds.services.extraction import ExtractionService, FilteredSpan

        stub = _stub(monkeypatch, _ARM_ROUTES)
        out = ExtractionService()._resolve_spans_locked(
            [FilteredSpan(text="left knee pain", entity_type="symptom", span_start=0, span_end=14)],
            mode="canonical", min_grade="probable",
        )
        assert [(c.matched_text, c.code) for c in out] == [("left knee pain", "44169009")]
        assert "knee pain|condition,symptom" in stub.calls

    @pytest.mark.parametrize("batch", [False, True], ids=["single-span", "batch"])
    def test_a_mislabelled_span_still_reaches_the_anchor_that_names_its_text(self, monkeypatch, batch):
        """QC-182's recall case is kept when fallback is permitted: a mislabelled
        mention ('Norco 5' typed as a diagnostic procedure; note lab/vital-side
        mentions are blocked from medications by MEDTE-6) strips to 'Norco',
        which IS the exact name of the Norco anchor, and still resolves."""
        from medterm4ds.services.extraction import ExtractionService, FilteredSpan

        _stub(monkeypatch, {**_ARM_ROUTES, "Norco 5|*": [],
                            "Norco|*": [("VAL-MED-RXNORM-214182", 1.0, "Norco", "Norco")]})
        spans = [FilteredSpan(text="Norco 5", entity_type="diagnostic procedure", span_start=0, span_end=7)]
        if batch:
            spans.append(FilteredSpan(text="metformin", entity_type="therapeutic agent",
                                      span_start=11, span_end=20))
        out = ExtractionService()._resolve_spans_locked(spans, mode="canonical", min_grade="probable")
        assert ("Norco 5", "214182") in [(c.matched_text, c.code) for c in out], out

    def test_a_look_alike_surface_is_not_an_exact_name(self, monkeypatch):
        """The exception is case-sensitive on purpose: SapBERT is not."""
        from medterm4ds.services.extraction import ExtractionService, FilteredSpan

        _stub(monkeypatch, _ARM_ROUTES)
        out = ExtractionService()._resolve_spans_locked(
            [FilteredSpan(text="left arm", entity_type="vital sign", span_start=0, span_end=8)],
            mode="canonical", min_grade="probable",
        )
        assert out == []

    def test_a_value_stripped_variant_keeps_the_label_too(self, monkeypatch):
        """Every entry of the fallback ladder is a derived query, not only the
        qualifier strip: here the value-stripped form 'arm' of 'arm 2 cm'."""
        from medterm4ds.services.extraction import ExtractionService, FilteredSpan

        _stub(monkeypatch, _ARM_ROUTES)
        out = ExtractionService()._resolve_spans_locked(
            [FilteredSpan(text="arm 2 cm", entity_type="vital sign", span_start=0, span_end=8)],
            mode="canonical", min_grade="probable",
        )
        assert out == []

    @pytest.mark.parametrize("mode", ["hybrid", "lexical", "semantic"])
    def test_the_legacy_modes_apply_the_same_rule(self, monkeypatch, mode):
        from medterm4ds.services.extraction import ExtractionService, FilteredSpan

        stub = _stub(monkeypatch, _ARM_ROUTES)
        out = ExtractionService()._resolve_spans_locked(
            [FilteredSpan(text="left arm", entity_type="vital sign", span_start=0, span_end=8)],
            mode=mode, min_grade="probable",
        )
        # The legacy search fetches unfiltered; the label is applied to the
        # candidate list ('left arm' and its variant were both asked for).
        assert out == []
        assert "left arm|*" in stub.calls and "arm|*" in stub.calls

    def test_an_explicit_result_types_still_wins_over_the_label(self, monkeypatch):
        from medterm4ds.services.extraction import ExtractionService, FilteredSpan

        stub = _stub(monkeypatch, _ARM_ROUTES)
        out = ExtractionService()._resolve_spans_locked(
            [FilteredSpan(text="left arm", entity_type="vital sign", span_start=0, span_end=8)],
            mode="canonical", min_grade="probable", result_types=["procedure"],
        )
        assert [(c.matched_text, c.code) for c in out] == [("left arm", "713501009")]
        assert "arm|procedure" in stub.calls


# ---------------------------------------------------------------------------
# CR-012 — the participle rule must not eat single-token findings
# ---------------------------------------------------------------------------

# (canonical_id, cosine, anchor name, matched surface) as the live stack serves them.
_PARTICIPLE_ROUTES = {
    "jaundiced|*": [("VAL-SYMP-SNOMED-18165001", 0.94, "Jaundice", "Jaundice")],
    "infected|*": [("VAL-COND-SNOMED-40733004", 0.88, "Infectious Disease", "Infectious Disease")],
    "Paralyzed|*": [("VAL-SYMP-SNOMED-44695005", 1.0, "Paralysis", "Paralyzed")],
    "fatigued|*": [("VAL-SYMP-SNOMED-84229001", 0.95, "Fatigue", "Fatigue")],
    "confused|*": [("VAL-SYMP-SNOMED-130987000", 0.91, "Confusion", "Confusion")],
    "Bruised|*": [("VAL-SYMP-SNOMED-302227002", 0.92, "Bruising", "Bruising")],
    "Ulcerated|*": [("VAL-SYMP-SNOMED-46742003", 0.88, "Skin Ulcer", "Skin Ulcer")],
    "Herniated|*": [("VAL-COND-SNOMED-30477007", 0.84, "Intra-Abdominal Hernia", "Internal Hernia")],
    "Clubbed|*": [("VAL-COND-SNOMED-239055005", 0.86, "Hereditary Clubbing", "Hereditary Clubbing")],
    "Immunized|*": [("VAL-DRUGCLASS-ATC-L03A", 0.84, "Immunostimulants", "immune booster"),
                    ("VAL-DRUGCLASS-ATC-J07", 0.82, "Vaccines", "immunization")],
    "Vaccinated|*": [("VAL-DRUGCLASS-ATC-J07", 0.85, "Vaccines", "vaccination")],
    "elevated|*": [("VAL-SYMP-SNOMED-371622005", 0.80, "Elevated Blood Pressure Reading", "Elevated Blood Pressure Reading")],
    "injected|*": [("VAL-PROC-SNOMED-38211007", 0.83, "Intrathecal Injection", "Intrathecal Injection")],
}


def _raw(text: str, *mentions: str, label: str = "disorder") -> list[dict]:
    """GLiNER output locating each mention in ``text``."""
    return _labeled(text, [(m, label) for m in mentions])


def _boundary_spans(cues, text: str, raw: list[dict]) -> list:
    """What the mention boundary makes of GLiNER's ``raw`` entities (no GLiNER, no search)."""
    from medterm4ds.services.extraction import NlpPipeline

    pipeline = NlpPipeline.__new__(NlpPipeline)
    pipeline._nlp = cues._nlp
    pipeline._cue_annotator = cues
    pipeline._parser_nlp = None
    return pipeline._finalize_doc(text, cues._nlp(text), None, raw)


def _labeled(text: str, mentions: list[tuple[str, str]]) -> list[dict]:
    """GLiNER output locating each ``(mention, label)`` in ``text``."""
    out, start = [], 0
    for m, label in mentions:
        start = text.index(m, start)
        out.append({"start": start, "end": start + len(m), "label": label, "score": 0.9, "text": m})
        start += len(m)
    return out

_FOUND = [  # (mention, GLiNER label, expected code) — coded before EV5651-1, dropped by it
    ("jaundiced", "symptom", "18165001"),
    ("infected", "disorder", "40733004"),
    ("Paralyzed", "symptom", "44695005"),
    ("fatigued", "symptom", "84229001"),
    ("confused", "symptom", "130987000"),
    ("Bruised", "disorder", "302227002"),
    ("Ulcerated", "disorder", "46742003"),
    ("Herniated", "disorder", "30477007"),
    ("Clubbed", "disorder", "239055005"),
]
_LOST = [  # wrong answers the boundary rule removed; they must stay out
    ("Immunized", "disorder"),
    ("Vaccinated", "immunization"),
    ("elevated", "symptom"),    # 'TSH elevated' -> the predicate is not a blood-pressure reading
    ("injected", "therapeutic agent"),  # 'insulin injected'
]


def _resolve_one(monkeypatch, text: str, label: str, **kwargs):
    from medterm4ds.services.extraction import ExtractionService, FilteredSpan

    _stub(monkeypatch, _PARTICIPLE_ROUTES)
    return ExtractionService()._resolve_spans_locked(
        [FilteredSpan(text=text, entity_type=label, span_start=0, span_end=len(text))],
        min_grade="probable", **kwargs,
    )


class TestCr012ParticipleRuleKeepsSingleTokenFindings:
    @pytest.mark.parametrize("text,label,code", _FOUND)
    def test_the_finding_is_coded_again(self, monkeypatch, text, label, code):
        assert [(c.matched_text, c.code) for c in _resolve_one(monkeypatch, text, label, mode="canonical")] == [
            (text, code)
        ]

    @pytest.mark.parametrize("text,label", _LOST)
    def test_the_wrong_answers_stay_out(self, monkeypatch, text, label):
        assert _resolve_one(monkeypatch, text, label, mode="canonical") == []

    @pytest.mark.parametrize("text,label,code", _FOUND[:4])
    def test_the_legacy_modes_apply_the_same_evidence_rule(self, monkeypatch, text, label, code):
        assert [c.code for c in _resolve_one(monkeypatch, text, label, mode="hybrid")] == [code]

    def test_the_anchor_must_be_in_the_labels_categories(self, monkeypatch):
        """The stem alone is not evidence: 'Immunized' shares its stem with
        'Immunostimulants', which is a drug class for a disorder-typed span."""
        from medterm4ds.services.extraction import ExtractionService, FilteredSpan

        _stub(monkeypatch, _PARTICIPLE_ROUTES)
        out = ExtractionService()._resolve_spans_locked(
            [FilteredSpan(text="Immunized", entity_type="disorder", span_start=0, span_end=9)],
            mode="canonical", min_grade="probable",
        )
        assert out == []

    @pytest.fixture(scope="class")
    def cues(self):
        medspacy = pytest.importorskip("medspacy")
        from medterm4ds.services.extraction_cues import Mt4dsCueAnnotator

        nlp = medspacy.load(medspacy_disable=["medspacy_target_matcher"])
        return Mt4dsCueAnnotator(nlp)

    def _spans(self, cues, text, raw):
        return [s.text for s in _boundary_spans(cues, text, raw)]

    def test_the_boundary_hands_a_lone_participle_to_resolution(self, cues):
        """EV5651-1's text rule stays for composition; the NER boundary no longer
        decides alone: 'Skin jaundiced.' is a finding and 'insulin injected.' a
        predicate, and nothing in the token tells them apart."""
        import medterm4ds.services.extraction_cues as cues_module

        assert cues_module.is_false_positive("injected") is True          # composition rule intact
        assert cues_module.is_false_positive("Skin jaundiced") is False
        # 'jaundiced', 'Paralyzed', 'Bruised', 'Ulcerated', ...: the finding list, at the boundary
        for text, _label, _code in _FOUND:
            assert cues_module.is_false_positive(text, lone_participle_is_predicate=False) is False, text
            assert self._spans(cues, f"Skin {text}.", _raw(f"Skin {text}.", text)) == [text], text
        # the predicate reaches resolution (here stitched into the composed mention,
        # whose fragments the composition rule filters)
        texts = self._spans(cues, "insulin injected.", _raw("insulin injected.", "insulin", "injected"))
        assert texts == ["insulin injected"] or texts == ["insulin", "injected"]

    @pytest.mark.parametrize("text,raw,expected", [
        ("CA 125 elevated.", [("CA 125", "vital sign"), ("elevated", "vital sign")], ["CA 125", "elevated"]),
        ("insulin injected.", [("insulin", "therapeutic agent"), ("injected", "immunization")],
         ["insulin", "injected"]),
    ])
    def test_a_predicate_is_never_glued_onto_its_subject(self, cues, monkeypatch, text, raw, expected):
        """Before the guard the pair was stitched into one mention; the composed
        lookup then lost 'CA 125' and answered a drug CLASS for 'insulin injected.'."""
        out = self._spans(cues, text, _labeled(text, raw))
        assert out == expected, out
        from medterm4ds.services.extraction import ExtractionService

        _stub(monkeypatch, {**_PARTICIPLE_ROUTES, "CA 125|lab,vital": [("VAL-LAB-LOINC-LP14543-0", 0.88, "CA 125", "CA 125")],
                            "CA 125 elevated|*": [], "CA 125|*": [("VAL-LAB-LOINC-LP14543-0", 0.88, "CA 125", "CA 125")],
                            "insulin|*": [("VAL-MED-RXNORM-631657", 0.90, "insulin", "insulin")]})
        spans = _boundary_spans(cues, text, _labeled(text, raw))
        concepts = ExtractionService().resolve_spans(spans, mode="canonical", min_grade="probable")
        assert [(c.matched_text, c.code) for c in concepts] == [("CA 125", "LP14543-0")] * (text.startswith("CA")) + [
            ("insulin", "631657")] * (text.startswith("insulin"))

    @pytest.mark.parametrize("text", ["admitted", "discharged"])
    def test_a_stoplisted_participle_is_still_dropped_at_the_boundary(self, cues, text):
        """The word list drops it for its own sake, not as a predicate."""
        import medterm4ds.services.extraction_cues as cues_module

        assert cues_module.is_false_positive(text, lone_participle_is_predicate=False) is True
        assert self._spans(cues, f"Patient {text}.", _raw(f"Patient {text}.", text)) == []

    def test_composition_still_never_codes_its_predicate(self, monkeypatch):
        from medterm4ds.services.extraction import ExtractionService, FilteredSpan, _mention_parts

        assert _mention_parts(["insulin", "injected"]) == ["insulin"]
        _stub(monkeypatch, {**_PARTICIPLE_ROUTES, "insulin injected|*": [],
                            "insulin|*": [("VAL-MED-RXNORM-631657", 0.90)]})
        out = ExtractionService()._resolve_spans_locked(
            [FilteredSpan(text="insulin injected", entity_type="therapeutic agent", span_start=0, span_end=16,
                          composed_from=["insulin", "injected"])],
            mode="canonical", min_grade="probable",
        )
        assert [(c.matched_text, c.code) for c in out] == [("insulin", "631657")]


# ---------------------------------------------------------------------------
# CR-016 — the count cap is named where it is enforced
# ---------------------------------------------------------------------------

class TestCr016TheCountCapIsNamed:
    @pytest.mark.parametrize("owner,name", [
        ("SearchService", "lexical"), ("SearchService", "semantic"), ("SearchService", "hybrid"),
        ("SearchService", "canonical"), ("SearchService", "canonical_batch"),
        ("SearchService", "search"), (None, "search"),
    ])
    def test_every_public_entry_that_validates_count_names_the_cap(self, owner, name):
        """A reader of the service docstring learns the bound before the ValueError."""
        import inspect

        import medterm4ds.services.search as search_module
        from medterm4ds.services.search import MAX_SEARCH_COUNT

        obj = search_module.SearchService if owner else search_module
        doc = inspect.getdoc(getattr(obj, name))
        assert "MAX_SEARCH_COUNT" in doc, f"{owner or 'module'}.{name}: cap not named"
        assert str(MAX_SEARCH_COUNT) in doc, f"{owner or 'module'}.{name}: cap value not given"

    @pytest.mark.parametrize("method", ["lexical", "semantic", "hybrid", "canonical", "search"])
    def test_the_error_names_the_cap(self, method):
        from medterm4ds.services.search import MAX_SEARCH_COUNT, SearchService

        with pytest.raises(ValueError, match=rf"at most {MAX_SEARCH_COUNT}"):
            getattr(SearchService, method)(
                SearchService.__new__(SearchService), "xxx", count=MAX_SEARCH_COUNT + 1)

    def test_canonical_batch_refuses_the_same_way(self):
        from medterm4ds.services.search import MAX_SEARCH_COUNT, SearchService

        with pytest.raises(ValueError, match=rf"at most {MAX_SEARCH_COUNT}"):
            SearchService.canonical_batch(
                SearchService.__new__(SearchService), ["xxx"], count=MAX_SEARCH_COUNT + 1)


# ---------------------------------------------------------------------------
# Live stack (``-m slow``): the sentences of the two clinical findings
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def service():
    pytest.importorskip("medspacy")
    pytest.importorskip("gliner")
    from medterm4ds.services.extraction import ExtractionService

    return ExtractionService(device="cpu")


def _coded(service, text: str) -> list[tuple[str, str, str]]:
    return [(c.matched_text, c.canonical_id or c.code, c.match_grade) for c in service.extract(text)]


class TestLiveStack:
    @pytest.mark.slow
    @pytest.mark.parametrize("text", ["left arm", "left arm pain", "left arm swelling", "right arm",
                                      "arm", "pain in left arm", "left arm numbness"])
    def test_a_body_part_mention_never_codes_a_procedure(self, service, text):
        """CR-011: every one of these answered SNOMED 713501009 Anorectal
        Manometry at `exact` before."""
        coded = _coded(service, text)
        assert all(not cid.startswith("VAL-PROC-") for _m, cid, _g in coded), coded
        assert all("713501009" not in cid for _m, cid, _g in coded), coded

    @pytest.mark.slow
    def test_the_other_findings_of_those_sentences_are_kept(self, service):
        assert _coded(service, "left arm swelling") == [("swelling", "VAL-COND-SNOMED-118654009", "exact")]
        assert _coded(service, "left arm numbness") == [("numbness", "VAL-SYMP-SNOMED-91019004", "exact")]
        assert [m for m, _c, _g in _coded(service, "left arm pain")] == ["pain"]

    @pytest.mark.slow
    def test_the_acronym_typed_as_one_still_resolves(self, service):
        coded = _coded(service, "ARM")
        assert coded and coded[0][2] == "exact", coded

    @pytest.mark.slow
    @pytest.mark.parametrize("text,code", [(t, c) for t, _l, c in _FOUND])
    def test_the_single_token_findings_are_coded(self, service, text, code):
        """CR-012, live: the list review 2 measured as lost."""
        assert [(m, cid.rsplit("-", 1)[-1]) for m, cid, _g in _coded(service, f"{text}.")] == [(text, code)]

    @pytest.mark.slow
    @pytest.mark.parametrize("text", [t for t, _l in _LOST] + ["Noted.", "Treated.", "Debrided."])
    def test_the_wrong_participle_answers_stay_out(self, service, text):
        from medterm4ds.services.extraction_cues import is_predicate_fragment

        coded = _coded(service, text)
        assert [c for c in coded if is_predicate_fragment(c[0])] == [], coded
