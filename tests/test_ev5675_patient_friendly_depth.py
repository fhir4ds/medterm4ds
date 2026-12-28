"""EV5675-1 (QC-04 patient-friendly, SKEPTIC, LOW): the engine's own ``max_depth``.

The service validated ``max_depth`` for every shipped surface; a caller of
``terms.engine.get_patient_friendly_names`` bypassed the rule (``True`` and
``"3"`` coerced, -1 read as 0, 30 reached the walk the EV5644-1 bound exists
for). Both boundaries now share ``validate_patient_friendly_depth``.
"""

from __future__ import annotations

import duckdb
import pytest

from medterm4ds import CodeRef
from medterm4ds.engines.duckdb.engine import LocalDuckDBEngine
from medterm4ds.services.patient_friendly import (
    MAX_PATIENT_FRIENDLY_DEPTH,
    get_patient_friendly_names,
)


class TestEv5675_1EngineDepth:
    @pytest.fixture
    def engine(self):
        return LocalDuckDBEngine(duckdb.connect())

    @pytest.mark.parametrize("depth", [True, "3", "abc", -1, MAX_PATIENT_FRIENDLY_DEPTH + 1, None, 1.0])
    def test_the_engine_names_what_the_service_names(self, engine, depth):
        codes = [CodeRef("CVX", "140")]
        expected = type(_service_error(codes, depth))
        with pytest.raises(expected):
            engine.get_patient_friendly_names(codes, max_depth=depth)

    def test_both_boundaries_share_one_rule(self, engine):
        from medterm4ds.services.patient_friendly import validate_patient_friendly_depth

        with pytest.raises(ValueError, match="at most 5"):
            validate_patient_friendly_depth(MAX_PATIENT_FRIENDLY_DEPTH + 1)
        with pytest.raises(TypeError, match="max_depth must be int"):
            validate_patient_friendly_depth(True)
        assert validate_patient_friendly_depth(0) is None


def _service_error(codes, depth):
    class _Engine:
        def get_code_infos(self, *_args, **_kwargs):
            raise NotImplementedError  # the rule is checked before any lookup

    try:
        get_patient_friendly_names(codes, engine=_Engine(), max_depth=depth)
    except (TypeError, ValueError) as exc:
        return exc
    raise AssertionError("the service accepted the value")
