"""EV5676 (QC-04 patient-friendly, HISTORIAN).

Recorded fixes carried to the paths they did not reach: the remote engine
(EV5676-1 MEDIUM, EV5676-2 LOW), the patient-friendly ConceptMap target
(EV5676-4 LOW) and the REST request model (EV5676-5 LOW). EV5676-3 lives in
``tests/fhir_conformance/test_ev5676_patient_friendly.py`` (it needs the
``$lookup`` artifact boundary).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from medterm4ds import CodeRef, FriendlyNameResult
from medterm4ds.engines.api.engine import RemoteApiEngine, _friendly_name_result
from medterm4ds.services.conceptmap import iter_concept_map
from medterm4ds.services.patient_friendly import get_patient_friendly_names

CODES = [CodeRef("RXNORM", "128793")]


def _row(code: CodeRef, **fields) -> dict:
    return {
        "code": code.code,
        "source": code.source,
        "name": "Acetaminophen / Hydrocodone",
        "friendly_source": "RXNORM",
        "match_type": "ingredient",
        "match_depth": 3,
        "technical_name": None,
        "matched_via": None,
        **fields,
    }


class _Engine:
    """Records what the service hands to ``get_patient_friendly_names``."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def get_code_infos(self, codes, engine=None, resolve_mode="active_only"):  # noqa: ANN001, ARG002
        from medterm4ds import CodeInfo
        return [CodeInfo(code=c, name="Hydrocodone") for c in codes]

    def get_patient_friendly_names(self, codes, max_depth=5, resolve_mode="active_only"):  # noqa: ANN001, ARG002
        self.calls.append({"max_depth": max_depth, "resolve_mode": resolve_mode})
        return [FriendlyNameResult(code=c, name="Acetaminophen / Hydrocodone", friendly_source="RXNORM", match_type="ingredient", match_depth=3) for c in codes]


class TestEv5676_1RemoteResolveMode:
    def test_the_service_hands_the_callers_mode_to_the_engine(self):
        engine = _Engine()
        get_patient_friendly_names(CODES, engine=engine, resolve_mode="historical")
        assert [c["resolve_mode"] for c in engine.calls] == ["historical"]

    def test_the_remote_engine_posts_the_mode(self):
        posted: list[tuple[str, dict]] = []

        def transport(path, payload):  # noqa: ANN001
            posted.append((path, dict(payload)))
            return {"results": [_row(c) for c in CODES]}

        remote = RemoteApiEngine("http://remote.test", transport=transport)
        remote.get_patient_friendly_names(CODES, max_depth=1, resolve_mode="historical")
        assert posted[0][0] == "/patient-friendly"
        assert posted[0][1]["resolve_mode"] == "historical"

    def test_the_default_on_the_wire_is_the_service_default(self):
        posted: list[dict] = []
        remote = RemoteApiEngine(
            "http://remote.test",
            transport=lambda path, payload: (posted.append(dict(payload)), {"results": []})[1],  # noqa: ANN001
        )
        remote.get_patient_friendly_names(CODES)
        assert posted[0]["resolve_mode"] == "active_only"


class TestEv5676_2RemoteMissName:
    def test_a_null_name_on_the_wire_is_the_empty_miss_name(self):
        result = _friendly_name_result(_row(CODES[0], name=None, match_type="none", match_depth=0))
        assert result.name == ""
        assert result.match_type == "none"

    def test_through_the_adapter(self):
        remote = RemoteApiEngine(
            "http://remote.test",
            transport=lambda path, payload: {"results": [_row(c, name=None, match_type="none", match_depth=0) for c in CODES]},  # noqa: ANN001, ARG005
        )
        assert [r.name for r in remote.get_patient_friendly_names(CODES)] == [""]


class _StaticEngine:
    def get_patient_friendly_names(self, codes, max_depth=5, resolve_mode="active_only"):  # noqa: ANN001, ARG002
        return [
            FriendlyNameResult(code=c, name="FLU", friendly_source="CVX", match_type="cvx_group")
            for c in codes
        ]


class TestEv5676_4TargetSource:
    @pytest.mark.parametrize("name", ["RXNORM", "SNOMEDCT_US", "ICD-10-CM", "rxnorm"])
    def test_a_code_system_name_is_refused_before_any_row(self, name):
        with pytest.raises(ValueError, match="names a code system"):
            list(iter_concept_map([CodeRef("CVX", "140")], _StaticEngine(), target_source=name))

    @pytest.mark.parametrize("name", ["PATIENT_FRIENDLY", "FRIENDLY", "My_Namespace"])
    def test_the_default_and_a_private_namespace_name_are_served(self, name):
        rows = list(iter_concept_map([CodeRef("CVX", "140")], _StaticEngine(), target_source=name))
        assert rows[0].target.source == name.upper()


class TestEv5676_5ConceptMapRequest:
    def test_batch_size_is_strict_like_max_depth(self):
        from medterm4ds.apps.api import ConceptMapRequest

        body = {"codes": [{"source": "CVX", "code": "140"}]}
        for value in ("5", True, 5.0):
            with pytest.raises(ValidationError):
                ConceptMapRequest.model_validate({**body, "batch_size": value})
        assert ConceptMapRequest.model_validate({**body, "batch_size": 5}).batch_size == 5
