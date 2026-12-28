"""QC-04 EV1511-1 (HISTORIAN, LOW): the ``max_depth=0`` warning is accurate.

``max_depth`` bounds the broader hierarchy walk only. The RxNorm
group/ingredient ladder (``rxnorm_tty_walk``) is a fixed path that does not
read ``max_depth`` and still answers at depth 3, so the warning must not
promise "exact/same_cui matches only".
"""

from __future__ import annotations

import logging

from medterm4ds.core.models import CodeRef
from medterm4ds.services.patient_friendly import get_patient_friendly_names


class _MissEngine:
    """Minimal PatientFriendlyEngine double: every code is unknown."""

    def get_code_infos(self, codes, engine=None, resolve_mode="active_only"):  # noqa: ANN001, ANN201, ARG002
        return [None] * len(codes)

    def get_patient_friendly_names(self, codes, max_depth=5, resolve_mode="active_only"):  # noqa: ANN001, ANN201, ARG002
        return []


def test_max_depth_zero_warning_names_the_matches_that_still_fire(caplog):
    with caplog.at_level(logging.WARNING, logger="medterm4ds.services.patient_friendly"):
        get_patient_friendly_names([CodeRef("RXNORM", "128793")], _MissEngine(), max_depth=0)
    message = next(r.getMessage() for r in caplog.records if "max_depth=0" in r.getMessage())
    assert "only exact/same_cui matches will be returned" not in message
    assert "RxNorm group/ingredient" in message
    assert "broader walk" in message


def test_no_warning_at_positive_depth(caplog):
    with caplog.at_level(logging.WARNING, logger="medterm4ds.services.patient_friendly"):
        get_patient_friendly_names([CodeRef("RXNORM", "128793")], _MissEngine(), max_depth=1)
    assert not [r for r in caplog.records if "max_depth=0" in r.getMessage()]
