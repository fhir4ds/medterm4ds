"""EV1516-1 / EV1516-2: the facade's intelligent search forwards what the caller asked for.

``Terminology.search(query, mode=...)`` used to rewrite two caller inputs before the
search service saw them: ``tty_filters`` was dropped on the floor (a silent no-op that
returned unfiltered rows) and an explicitly empty ``sources`` value (``[]`` or ``()``)
was turned into ``None``, which the service reads as "every vocabulary". The service
rejects both shapes itself; the facade must let it.
"""

from __future__ import annotations

import pytest

import medterm4ds as mt
from medterm4ds.services import search as search_mod


def _bare_facade():
    """A Terminology with no database: the intelligent search only needs ``engine``."""
    terms = object.__new__(mt.Terminology)
    terms.engine = None
    terms._connection = None
    return terms


@pytest.fixture
def spy(monkeypatch):
    """A facade whose intelligent search records what reaches the service."""
    calls: list[dict] = []

    def record(query, *, mode, sources, count, engine, result_types=None):
        calls.append({"query": query, "mode": mode, "sources": sources, "count": count})
        return []

    monkeypatch.setattr(search_mod, "search", record)
    return _bare_facade(), calls


def test_tty_filters_is_refused_in_intelligent_modes(spy):
    """EV1516-1: BM25/SapBERT modes match codes, not atoms, so a TTY filter cannot apply."""
    terms, calls = spy
    with pytest.raises(ValueError, match="tty_filters"):
        terms.search("metformin", mode="lexical", tty_filters=["PT"])
    assert calls == [], "the search must not run with a filter it cannot honour"


@pytest.mark.parametrize("mode", ["semantic", "hybrid", "canonical"])
def test_tty_filters_is_refused_in_every_intelligent_mode(spy, mode):
    terms, _calls = spy
    with pytest.raises(ValueError, match="tty_filters"):
        terms.search("metformin", mode=mode, tty_filters="IN")


def test_tty_filters_still_reaches_the_default_name_search(monkeypatch):
    """The default search (mode=None) is atom-level and keeps its TTY filter."""
    terms = _bare_facade()
    seen: list[dict] = []

    def record_names(query, *, engine, sources, tty_filters, limit):
        seen.append({"tty_filters": tty_filters, "sources": sources, "limit": limit})
        return []

    monkeypatch.setattr(mt.client, "search_names", record_names)
    terms.search("metformin", tty_filters=["PT"], limit=7)
    assert seen == [{"tty_filters": ["PT"], "sources": None, "limit": 7}]


@pytest.mark.parametrize("empty", [[], ()], ids=["list", "tuple"])
def test_explicitly_empty_sources_is_refused(empty):
    """EV1516-2: an explicitly empty sources value is the caller's answer, not "all".

    No stub: the search service's own guard (QC-425) must see the empty value."""
    terms = _bare_facade()
    with pytest.raises(ValueError, match="non-empty vocabulary name"):
        terms.search("metformin", mode="lexical", sources=empty)


def test_absent_sources_still_means_every_vocabulary(spy):
    terms, calls = spy
    terms.search("metformin", mode="lexical")
    assert calls == [{"query": "metformin", "mode": "lexical", "sources": None, "count": 25}]


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        (["SNOMEDCT_US", "RXNORM"], ["SNOMEDCT_US", "RXNORM"]),
        (("SNOMEDCT_US",), ["SNOMEDCT_US"]),
        ("SNOMEDCT_US", ["SNOMEDCT_US"]),
    ],
    ids=["list", "tuple", "bare-string"],
)
def test_non_empty_sources_are_forwarded(spy, sources, expected):
    terms, calls = spy
    terms.search("insulin", mode="hybrid", sources=sources, limit=3)
    assert list(calls[0]["sources"]) == expected


@pytest.mark.parametrize(
    ("sources", "expected"),
    [({"RXNORM", "SNOMEDCT_US"}, ["RXNORM", "SNOMEDCT_US"]), (iter(["RXNORM"]), ["RXNORM"])],
    ids=["set", "generator"],
)
def test_any_iterable_of_names_is_copied_into_a_list(spy, sources, expected):
    """The facade used to copy any iterable of names into a list. Passing
    the value through made a set or a generator fail in the service, which
    accepts lists and tuples."""
    terms, calls = spy
    terms.search("insulin", mode="lexical", sources=sources)
    assert sorted(calls[0]["sources"]) == expected


def test_an_empty_set_stays_empty_for_the_service_to_refuse():
    terms = _bare_facade()
    with pytest.raises(ValueError, match="non-empty vocabulary name"):
        terms.search("insulin", mode="lexical", sources=set())


def test_malformed_sources_get_the_service_error():
    """A non-sequence sources value is reported by the service's own named error."""
    terms = _bare_facade()
    with pytest.raises(TypeError, match="sources must be a list of vocabulary names, got int"):
        terms.search("insulin", mode="lexical", sources=42)
