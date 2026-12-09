"""A lab mention must not resolve to a medication through the unfiltered fallback.

Extraction first searches a mention within its label's categories and, when
nothing clears the grade floor, retries with no category constraint (the
recall protection for mislabelled mentions). A lab abbreviation that has no
lab anchor therefore landed on the best anchor of any category: "CBC and CMP
drawn." coded "CMP" as the medication Cyclophosphamide.

The fallback keeps its recall for every label; for a lab-side label it may
no longer return a medication or drug-class anchor.
"""

from __future__ import annotations

import pytest

from medterm4ds.services import extraction as ex
from medterm4ds.services.search import CanonicalSearchResult


def _result(canonical_id, system, code, name, score, grade="probable"):
    return CanonicalSearchResult(
        canonical_id=canonical_id,
        domain="Lab" if canonical_id.startswith("VAL-LAB") else "Med",
        anchor_system=system, anchor_code=code, patient_friendly_name=name,
        score=score, match_grade=grade, matched_via_code=code,
        matched_via_display=name, total_member_count=1,
    )


CYCLOPHOSPHAMIDE = _result("VAL-MED-RXNORM-3002", "RXNORM", "3002", "Cyclophosphamide", 0.83)
METFORMIN = _result("VAL-MED-RXNORM-6809", "RXNORM", "6809", "Metformin", 0.90)
PANEL = _result("VAL-LAB-LOINC-24323-8", "LOINC", "24323-8", "Comprehensive Metabolic Panel", 0.95)
WEAK_PANEL = _result(
    "VAL-LAB-LOINC-24323-8", "LOINC", "24323-8", "Comprehensive Metabolic Panel", 0.40, "possible")
DIABETES = _result("VAL-COND-SNOMED-73211009", "SNOMEDCT_US", "73211009", "Diabetes mellitus", 0.88)


def _pick(span, results, **kwargs):
    return ex._first_matching_concept(span, results, None, result_type_prefixes=None,
                                      grade_threshold="probable", **kwargs)


@pytest.mark.parametrize("label", ["lab test", "panel"])
def test_a_lab_label_never_takes_a_medication_from_the_fallback(label):
    got = _pick(ex.FilteredSpan(text="CMP", entity_type=label), [CYCLOPHOSPHAMIDE, WEAK_PANEL])
    assert got is None, "a lab mention was coded as a medication through the fallback"


def test_a_vital_sign_label_is_treated_the_same_way():
    got = _pick(ex.FilteredSpan(text="CMP", entity_type="vital sign"), [CYCLOPHOSPHAMIDE])
    assert got is None


def test_the_fallback_still_reaches_other_categories_for_a_lab_label():
    # The fallback exists for mislabelled mentions; it keeps every category
    # except medications and drug classes.
    got = _pick(ex.FilteredSpan(text="CMP", entity_type="lab test"), [DIABETES])
    assert got is not None and got.code == "73211009"


def test_a_lab_anchor_that_clears_the_floor_is_unchanged():
    got = _pick(ex.FilteredSpan(text="CMP", entity_type="lab test"), [PANEL, CYCLOPHOSPHAMIDE])
    assert got is not None and got.code == "24323-8"


def test_medication_and_disorder_labels_are_unchanged():
    got = _pick(ex.FilteredSpan(text="metformin", entity_type="therapeutic agent"), [METFORMIN])
    assert got is not None and got.code == "6809"
    got = _pick(ex.FilteredSpan(text="chest pain", entity_type="disorder"), [DIABETES])
    assert got is not None and got.code == "73211009"


def test_a_label_without_categories_keeps_the_plain_fallback():
    # 'body structure' has no anchors, so nothing is constrained for it.
    got = _pick(ex.FilteredSpan(text="CMP", entity_type="body structure"), [CYCLOPHOSPHAMIDE])
    assert got is not None and got.code == "3002"


def test_an_explicit_result_types_filter_still_wins():
    # A caller that asks for medications on purpose gets them (QC-153).
    prefixes = ex._categories_to_prefixes("medication")
    got = ex._first_matching_concept(
        ex.FilteredSpan(text="CMP", entity_type="lab test"), [CYCLOPHOSPHAMIDE], None,
        result_type_prefixes=prefixes, grade_threshold="probable",
    )
    assert got is not None and got.code == "3002"


def test_a_lab_decided_by_context_is_not_a_medication_either():
    span = ex.FilteredSpan(text="CMP", entity_type="body structure")
    span.context_categories = ["lab"]
    got = _pick(span, [CYCLOPHOSPHAMIDE])
    assert got is None


# -- unit fragments -----------------------------------------------------------------

@pytest.mark.parametrize("text", ["m2", "M2", "m²", "m^2"])
def test_a_dose_denominator_read_as_a_lab_is_dropped(text):
    spans = [
        ex.FilteredSpan(text=text, entity_type="lab test", span_start=17, span_end=19),
        ex.FilteredSpan(text="CMP", entity_type="lab test", span_start=8, span_end=11),
    ]
    kept = ex._drop_dose_denominators(spans)
    assert [s.text for s in kept] == ["CMP"]


@pytest.mark.parametrize("text", ["500 mg/m2", "mg/m2", "1.5 mL/h", "120/80 mmHg", "7.2 g/dL"])
def test_a_unit_expression_read_as_a_lab_is_dropped(text):
    spans = [ex.FilteredSpan(text=text, entity_type="lab test")]
    assert ex._drop_dose_denominators(spans) == []


@pytest.mark.parametrize("label", ["lab test", "panel", "vital sign"])
@pytest.mark.parametrize(
    "text",
    ["PaO2/FiO2", "Hgb/Hct", "Ca/Phos", "Bun/Cr", "IgE/IgG", "Bili/Alb", "inr/pt", "In/Hg",
     "Hgb 7.2 g/dL", "Phos 3.1 mg/dL", "Trop 0.05 ng/mL", "BP 120/80", "CBC/CMP"],
)
def test_a_measurement_that_contains_a_slash_is_kept(label, text):
    spans = [ex.FilteredSpan(text=text, entity_type=label)]
    assert ex._drop_dose_denominators(spans) == spans


# -- conjunction parts ----------------------------------------------------------------

ATC_CLASS = _result("VAL-DRUGCLASS-ATC-M05BC", "ATC", "M05BC", "Bone morphogenetic proteins", 1.0, "exact")


def test_a_conjunction_part_takes_no_medication_from_the_fallback():
    lab = ex.FilteredSpan(text="CBC and CMP", entity_type="lab test")
    assert ex._fallback_refuses(lab, None, None, CYCLOPHOSPHAMIDE)
    assert not ex._fallback_refuses(lab, None, ["lab"], CYCLOPHOSPHAMIDE), "the constrained attempt"
    assert not ex._fallback_refuses(lab, None, None, PANEL)
    assert not ex._fallback_refuses(lab, {"VAL-MED-"}, None, CYCLOPHOSPHAMIDE), "explicit result_types"
    shot = ex.FilteredSpan(text="BMP", entity_type="immunization")
    assert ex._fallback_refuses(shot, None, None, ATC_CLASS)
    assert not ex._fallback_refuses(shot, None, None, METFORMIN)


def test_every_conjunction_split_site_consults_the_rule():
    # Three sites select a split part inline (canonical single-text, legacy,
    # canonical pooled batch); each must apply the fallback rule.
    import inspect

    source = inspect.getsource(ex)
    assert source.count("if _fallback_refuses(span, result_type_prefixes, part_rt, r):") == 3


def test_an_immunization_label_never_takes_a_drug_class_from_the_fallback():
    # GLiNER types "BMP" as an immunization; the fallback found the ATC
    # class of bone morphogenetic proteins.
    drug_class = _result("VAL-DRUGCLASS-ATC-M05BC", "ATC", "M05BC", "Bone morphogenetic proteins", 1.0, "exact")
    assert _pick(ex.FilteredSpan(text="BMP", entity_type="immunization"), [drug_class]) is None
    # the known mislabel of an oral drug still reaches its medication anchor
    assert _pick(ex.FilteredSpan(text="hydrocodone", entity_type="immunization"),
                 [METFORMIN]).code == "6809"


def test_short_real_abbreviations_and_other_labels_are_kept():
    spans = [
        ex.FilteredSpan(text="BP", entity_type="vital sign"),
        ex.FilteredSpan(text="m2", entity_type="body structure"),
        ex.FilteredSpan(text="TSH", entity_type="lab test"),
        ex.FilteredSpan(text="CBC/CMP", entity_type="lab test"),
        ex.FilteredSpan(text="500 mg/m2", entity_type="therapeutic agent"),
    ]
    assert ex._drop_dose_denominators(spans) == spans
