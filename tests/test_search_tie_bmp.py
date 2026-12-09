"""On an equal-score tie the type priority puts the drug family first
(owner ruling, 2026-11-12). One surface is the exception (Joel, 2026-12-09:
"i'd prioritize the panel for bmp"): the bare abbreviation "BMP" returns the
basic metabolic panel ahead of the ATC class of bone morphogenetic proteins.
Both anchors stay in the result; nothing else about the tie rule changes.
"""

from __future__ import annotations

import pytest

from medterm4ds.services.search import CanonicalSearchResult, SearchService

PANEL = "VAL-LAB-LOINC-24321-2"
BONE_CLASS = "VAL-DRUGCLASS-ATC-M05BC"


def _result(canonical_id, system, code, name, score):
    return CanonicalSearchResult(
        canonical_id=canonical_id, domain="Lab" if "LAB" in canonical_id else "Med",
        anchor_system=system, anchor_code=code, patient_friendly_name=name,
        score=score, match_grade="exact", matched_via_code=code,
        matched_via_display=name, total_member_count=1,
    )


def _tie(*results):
    # the index may hand the twin over in either order
    return SearchService._break_exact_ties(list(results))


def test_the_panel_outranks_the_bone_class_on_the_bmp_tie():
    panel = _result(PANEL, "LOINC", "24321-2", "Basic Metabolic Panel (2000)", 1.0)
    bone = _result(BONE_CLASS, "ATC", "M05BC", "Bone morphogenetic proteins", 1.0)
    for group in ((bone, panel), (panel, bone)):
        out = _tie(*group)
        assert [r.canonical_id for r in out] == [PANEL, BONE_CLASS]


def test_another_drug_lab_twin_keeps_the_type_priority():
    drug = _result("VAL-MED-RXNORM-6851", "RXNORM", "6851", "Methotrexate", 1.0)
    lab = _result("VAL-LAB-LOINC-LP16198-1", "LOINC", "LP16198-1", "Methotrexate", 1.0)
    for group in ((drug, lab), (lab, drug)):
        assert [r.canonical_id for r in _tie(*group)] == [drug.canonical_id, lab.canonical_id]


def test_a_vaccine_twin_still_outranks_the_panel():
    panel = _result(PANEL, "LOINC", "24321-2", "Basic Metabolic Panel (2000)", 1.0)
    vaccine = _result("VAL-VAX-CVX-141", "CVX", "141", "Influenza vaccine", 1.0)
    assert [r.canonical_id for r in _tie(panel, vaccine)] == [vaccine.canonical_id, PANEL]


def test_the_panel_does_not_win_when_it_does_not_tie():
    panel = _result(PANEL, "LOINC", "24321-2", "Basic Metabolic Panel (2000)", 0.90)
    bone = _result(BONE_CLASS, "ATC", "M05BC", "Bone morphogenetic proteins", 1.0)
    assert [r.canonical_id for r in _tie(panel, bone)] == [BONE_CLASS, PANEL]


def test_the_class_terms_rule_is_unchanged():
    cls = _result("VAL-DRUGCLASS-ATC-G03C", "ATC", "G03C", "Estrogens", 1.0)
    ingredient = _result("VAL-MED-RXNORM-1", "RXNORM", "1", "Estrogens", 1.0)
    for group in ((ingredient, cls), (cls, ingredient)):
        assert [r.canonical_id for r in _tie(*group)] == [cls.canonical_id, ingredient.canonical_id]


@pytest.mark.parametrize("query", ["BMP", "bmp"])
def test_unlabelled_bmp_returns_the_panel_first_through_canonical(query):
    # Live, on the provisioned release (2026.12.9.1 carries both anchors).
    pytest.importorskip("faiss")
    from medterm4ds.services.search import get_search_service

    out = get_search_service().canonical(query, count=3)
    ids = [r.canonical_id for r in out]
    assert ids[0] == PANEL
    assert BONE_CLASS in ids[1:3]
