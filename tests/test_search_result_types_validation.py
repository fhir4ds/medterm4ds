"""EV1516-3 (TS-70 RQ1/RQ2): legacy search modes validate ``result_types``.

Canonical mode raises a named ``ValueError`` for an unknown result type. The legacy
modes (lexical, semantic, hybrid) used to intersect unknown names away and return an
empty result, so a typo (``bogus``) or a type the index cannot serve (``symptom``) was
indistinguishable from "the vocabulary has no match". ``SearchService._restrict_categories``
is the one place all three modes resolve the filter.
"""

from __future__ import annotations

import pytest

from medterm4ds.services.search import (
    CANONICAL_RESULT_TYPES,
    SEARCH_CATEGORIES,
    SearchService,
)

ALL = list(SEARCH_CATEGORIES)


def restrict(result_types):
    return SearchService._restrict_categories(ALL, result_types)


@pytest.mark.parametrize("mode_member", ["lexical", "semantic", "hybrid"])
def test_every_legacy_mode_goes_through_the_validating_chokepoint(mode_member):
    """The three legacy entry points all call ``_restrict_categories`` (source contract)."""
    import inspect

    from medterm4ds.services import search as search_mod

    fn = getattr(search_mod.SearchService, mode_member)
    src = inspect.getsource(fn)
    assert "_restrict_categories(" in src, f"{mode_member} must resolve result_types here"


def test_unknown_result_type_is_refused():
    with pytest.raises(ValueError, match="Unknown result type: 'bogus'"):
        restrict(["bogus"])


def test_unknown_member_in_a_mixed_list_is_refused():
    with pytest.raises(ValueError, match="Unknown result type: 'bogus'"):
        restrict(["condition", "bogus"])


@pytest.mark.parametrize("member", sorted(set(CANONICAL_RESULT_TYPES) - set(SEARCH_CATEGORIES)))
def test_canonical_only_member_names_the_mode_that_serves_it(member):
    with pytest.raises(ValueError, match="canonical mode") as excinfo:
        restrict([member])
    assert repr(member) in str(excinfo.value)


def test_the_error_lists_what_legacy_modes_accept():
    with pytest.raises(ValueError) as excinfo:
        restrict(["bogus"])
    message = str(excinfo.value)
    for member in SEARCH_CATEGORIES:
        assert member in message


def test_non_string_member_is_refused_not_crashed():
    with pytest.raises(ValueError, match="Unknown result type: 42"):
        restrict([42])


def test_valid_members_still_filter_case_insensitively_like_canonical():
    """Canonical mode folds case and whitespace; legacy modes now agree (TS-70 c14)."""
    assert restrict(["Condition", " lab "]) == ["condition", "lab"]


def test_no_filter_returns_every_category():
    assert restrict(None) == ALL
    assert restrict([]) == ALL
