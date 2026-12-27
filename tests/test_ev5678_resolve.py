"""EV5678 (QC-05 resolve, SKEPTIC) regression tests.

EV5678-1: under ``resolve_mode="active_only"`` a same-source obsolete code
answered ``replaced`` (or ``historical``) as soon as one NDC shared the batch,
where alone it answered ``not_found``. The engine's ``resolve_codes`` is
mode-less; the service returned its full rows whenever the NDC had forced the
resolution path (EV04-QA-02 gated the sibling in ``services/lookup.py``).
EV5678-2: the active_only fast path built its active row without the TTY
fields the engine path carries, so one active code answered differently
alone and beside an NDC.

One synthetic database serves every test (the QC-05 fixture of
``test_qc16_resolve``: an obsolete SNOMED code with a ``replaced_by`` edge,
one without a successor, an active code and an NDC that resolves).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from medterm4ds import connect
from medterm4ds.services.resolution import resolve_codes

sys.path.insert(0, str(Path(__file__).parent))
from test_qc16_resolve import _engine, _make_db  # noqa: E402

OBSOLETE_REPLACED = ("SNOMEDCT_US", "74863000")
OBSOLETE_NO_SUCCESSOR = ("SNOMEDCT_US", "74400000")
ACTIVE = ("SNOMEDCT_US", "74400001")
NDC = ("NDC", "12345-6789-01")


def _statuses(rows):
    return [(row.status, row.resolved.code if row.resolved else None) for row in rows]


@pytest.fixture(params=[False, True], ids=["raw", "prepared"])
def db_path(tmp_path, request):
    path = tmp_path / f"ev5678_{request.param}.duckdb"
    _make_db(path, prepared=request.param)
    return path


class TestEv5678_1ActiveOnlyIgnoresBatchComposition:
    @pytest.mark.parametrize("obsolete", [OBSOLETE_REPLACED, OBSOLETE_NO_SUCCESSOR])
    def test_an_obsolete_code_beside_an_ndc_is_not_found(self, db_path, obsolete):
        engine = _engine(db_path)
        alone = resolve_codes([obsolete], engine=engine, resolve_mode="active_only")
        after = resolve_codes([obsolete, NDC], engine=engine, resolve_mode="active_only")
        before = resolve_codes([NDC, obsolete], engine=engine, resolve_mode="active_only")
        assert _statuses(alone) == [("not_found", None)]
        assert _statuses(after) == [("not_found", None), ("ndc_resolved", "860975")]
        assert _statuses(before) == [("ndc_resolved", "860975"), ("not_found", None)]

    def test_the_facade_answers_the_same(self, db_path):
        with connect(db_path) as terms:
            alone = terms.resolve([OBSOLETE_REPLACED], resolve_mode="active_only")[0]
            mixed = terms.resolve([OBSOLETE_REPLACED, NDC], resolve_mode="active_only")[0]
        assert (alone.status, mixed.status) == ("not_found", "not_found")
        assert mixed.resolved is None and mixed.candidates == ()

    def test_historical_and_resolve_current_keep_the_full_rows(self, db_path):
        engine = _engine(db_path)
        for mode in ("historical", "resolve_current"):
            rows = resolve_codes([OBSOLETE_REPLACED, NDC], engine=engine, resolve_mode=mode)
            assert _statuses(rows) == [("replaced", "409702008"), ("ndc_resolved", "860975")]

    def test_lookup_already_gated_the_same_case(self, db_path):
        from medterm4ds.services.lookup import get_code_infos

        engine = _engine(db_path)
        infos = get_code_infos([OBSOLETE_REPLACED, NDC], engine=engine, resolve_mode="active_only")
        assert infos[0] is None and infos[1].code.code == "860975"


class TestEv5678_2ActiveRowCarriesItsTty:
    def test_the_active_row_is_the_same_alone_and_beside_an_ndc(self, db_path):
        engine = _engine(db_path)
        alone = resolve_codes([ACTIVE], engine=engine, resolve_mode="active_only")[0]
        beside = resolve_codes([ACTIVE, NDC], engine=engine, resolve_mode="active_only")[0]
        assert alone.input_tty == beside.input_tty == "PT"
        assert alone.resolved_tty == beside.resolved_tty == "PT"
        assert {k: v for k, v in vars(alone).items() if k != "matched_via"} == {
            k: v for k, v in vars(beside).items() if k != "matched_via"
        }

    def test_the_provenance_steps_agree(self, db_path):
        engine = _engine(db_path)
        alone = resolve_codes([ACTIVE], engine=engine, resolve_mode="active_only")[0]
        historical = resolve_codes([ACTIVE], engine=engine, resolve_mode="historical")[0]
        assert alone.matched_via.to_dict() == historical.matched_via.to_dict()
