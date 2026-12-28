"""QC-04 (EV5642..EV5644), patient-friendly: the remediation pins.

Every test here runs on a synthetic artifact, a proxy connection or a tiny
temporary database; none needs the real UMLS database.
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
from pathlib import Path

import duckdb
import pytest
from pydantic import ValidationError

from medterm4ds.apps import cli
from medterm4ds.apps.api import ConceptMapRequest, PatientFriendlyRequest
from medterm4ds.apps.fhir_api import _PatientFriendlyCache
from medterm4ds.core.models import CodeRef
from medterm4ds.engines.fhir import SYSTEM_TO_FHIR_URI
from medterm4ds.engines.fhir.xml import to_fhir_xml
from medterm4ds.services import patient_friendly
from medterm4ds.services import patient_friendly_prepared as pfp
from medterm4ds.services.conceptmap import iter_concept_map

S = "SNOMEDCT_US"
BOUND = patient_friendly.MAX_PATIENT_FRIENDLY_DEPTH


class _MissEngine:
    """Minimal PatientFriendlyEngine double: every code is unknown."""

    def get_code_infos(self, codes, engine=None, resolve_mode="active_only"):  # noqa: ANN001, ANN201, ARG002
        return [None] * len(codes)

    def get_patient_friendly_names(self, codes, max_depth=5, resolve_mode="active_only"):  # noqa: ANN001, ANN201, ARG002
        return []


# -- EV5644-1: one bound for max_depth ---------------------------------------


class TestEv5644_1MaxDepthBound:
    def test_the_documented_depth_is_the_bound(self):
        # Every surface defaults to 5, the runbook and the fhir4px
        # deliverable document a 5-level walk: that is the supported range.
        assert BOUND == 5
        assert PatientFriendlyRequest.model_fields["max_depth"].default == BOUND

    @pytest.mark.parametrize("depth", [BOUND - 1, BOUND])
    def test_the_bound_itself_is_accepted(self, depth):
        rows = patient_friendly.get_patient_friendly_names(
            [CodeRef("RXNORM", "1")], _MissEngine(), max_depth=depth
        )
        assert rows[0].match_type == "none"

    def test_one_past_the_bound_is_a_named_error(self):
        with pytest.raises(ValueError, match="at most 5"):
            patient_friendly.get_patient_friendly_names(
                [CodeRef("RXNORM", "1")], _MissEngine(), max_depth=BOUND + 1
            )

    @pytest.mark.parametrize(
        ("model", "extra"),
        [
            (PatientFriendlyRequest, {}),
            (ConceptMapRequest, {"target_source": "PATIENT_FRIENDLY"}),
        ],
    )
    def test_rest_carries_the_bound(self, model, extra):
        body = {"codes": [{"source": "RXNORM", "code": "1"}], **extra}
        assert model.model_validate({**body, "max_depth": BOUND}).max_depth == BOUND
        with pytest.raises(ValidationError):
            model.model_validate({**body, "max_depth": BOUND + 1})

    @pytest.mark.parametrize(
        "argv",
        [
            ["conceptmap", "patient-friendly"],
            ["bulk", "patient-friendly"],
        ],
    )
    def test_cli_names_the_bound_before_any_artifact(self, argv, tmp_path):
        db_path = tmp_path / "empty.duckdb"
        duckdb.connect(str(db_path)).close()
        output = tmp_path / "o.jsonl"
        args = [*argv, "--db", str(db_path), "--output", str(output),
                "--max-depth", str(BOUND + 1)]
        if argv[0] == "bulk":
            args += ["--sources", "CVX"]
        with pytest.raises(SystemExit) as ei:
            cli.main(args)
        assert "at most 5" in str(ei.value)
        assert not output.exists()


# -- EV5642-6: REST does not coerce max_depth --------------------------------


@pytest.mark.parametrize("value", [True, "3"])
def test_rest_rejects_a_coerced_max_depth(value):
    body = {"codes": [{"source": "RXNORM", "code": "1"}], "max_depth": value}
    with pytest.raises(ValidationError):
        PatientFriendlyRequest.model_validate(body)
    with pytest.raises(ValidationError):
        ConceptMapRequest.model_validate({**body, "target_source": "PATIENT_FRIENDLY"})


# -- EV5644-2: target_source is a name, not a URI ----------------------------


def test_a_uri_target_source_is_rejected_before_any_row():
    rows = iter_concept_map(
        [CodeRef("CVX", "140")], _MissEngine(),
        target_source="http://example.org/friendly",
    )
    with pytest.raises(ValueError, match="URI/OID"):
        list(rows)


def test_a_named_target_source_is_emitted_as_given():
    rows = list(iter_concept_map([CodeRef("CVX", "140")], _MissEngine(), target_source="FRIENDLY"))
    assert rows[0].target.source == "FRIENDLY"


# -- EV5643-1: no except Exception in the prepared resolvers -----------------


class _RaisingCon:
    """Proxy connection: every ``execute`` raises ``error``."""

    def __init__(self, error: BaseException):
        self.error = error

    def execute(self, query):  # noqa: ANN001, ANN201, ARG002
        raise self.error


def _resolver_calls():
    """(function, positional arguments) for each site that guards a query."""
    code = CodeRef("ICD10CM", "E11.9")
    lnc = CodeRef("LNC", "2160-0")
    sn = CodeRef(S, "73211009")
    cvx = CodeRef("CVX", "140")
    return [
        (pfp._resolve_hierarchy_sources, ("ICD10CM", [code])),
        (pfp._resolve_loinc, ([lnc],)),
        (pfp._resolve_snomed, ([sn],)),
        (pfp._resolve_cvx, ([cvx],)),
        (pfp._snomed_fallback, ({0: code}, {0: ("E11.9", "Type 2 diabetes mellitus")})),
        (pfp._guarded_snomed_walk, ({0: sn}, {0: ("73211009", "Diabetes mellitus")},
                                    [None], [sn])),
    ]


def _source_has_no_broad_catch(function) -> bool:
    tree = ast.parse(inspect.getsource(function))
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            if node.type is None or (
                isinstance(node.type, ast.Name) and node.type.id == "Exception"
            ):
                return True
    return False


@pytest.mark.parametrize("index", range(6))
def test_no_prepared_resolver_catches_exception(index):
    function, _args = _resolver_calls()[index]
    assert not _source_has_no_broad_catch(function), function.__name__


@pytest.mark.parametrize("index", range(6))
@pytest.mark.parametrize("error", [RuntimeError("bug"), TypeError("bug"), IndexError("bug")])
def test_a_programming_error_propagates(index, error):
    function, args = _resolver_calls()[index]
    with pytest.raises(type(error)):
        function(*args, _RaisingCon(error))


@pytest.mark.parametrize("index", range(6))
def test_a_duckdb_error_degrades_with_a_warning(index, caplog):
    function, args = _resolver_calls()[index]
    with caplog.at_level(logging.WARNING, logger="medterm4ds.services.patient_friendly_prepared"):
        function(*args, _RaisingCon(duckdb.Error("disk")))
    assert [r for r in caplog.records if r.levelno >= logging.WARNING]
    # The degradation is visible in the log, and says so.
    assert any("degraded" in r.getMessage().lower() for r in caplog.records)


# -- EV5642-5: a source without a strategy answers with its display ----------


def _best_atoms_db(path: Path) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(path))
    con.execute("CREATE SCHEMA mt4ds")
    con.execute(
        "CREATE TABLE mt4ds.best_atoms (source VARCHAR, code VARCHAR, rank INTEGER, name VARCHAR)"
    )
    con.executemany(
        "INSERT INTO mt4ds.best_atoms VALUES (?, ?, ?, ?)",
        [("ATC", "A10BA02", 1, "metformin"), ("ATC", "A10BA02", 2, "METFORMIN"),
         ("MSH", "D001783", 1, "Blood Flow Velocity"), ("OMIM", "125853", 1, "TYPE 2 DIABETES")],
    )
    return con


@pytest.mark.parametrize(
    ("source", "code", "display"),
    [("ATC", "A10BA02", "metformin"), ("MSH", "D001783", "Blood Flow Velocity"),
     ("OMIM", "125853", "TYPE 2 DIABETES")],
)
def test_a_source_without_a_strategy_answers_the_preferred_term(tmp_path, source, code, display):
    con = _best_atoms_db(tmp_path / "umls.duckdb")
    try:
        rows = pfp.get_non_rxnorm_patient_friendly([CodeRef(source, code)], con)
    finally:
        con.close()
    assert rows[0].name.lower() == display.lower()
    assert rows[0].technical_name == display
    assert rows[0].match_type == "original"


def test_an_unknown_code_of_an_unstrategized_source_keeps_its_code(tmp_path):
    con = _best_atoms_db(tmp_path / "umls.duckdb")
    try:
        rows = pfp.get_non_rxnorm_patient_friendly([CodeRef("ATC", "NOPE")], con)
    finally:
        con.close()
    assert rows[0].name == "NOPE"
    assert rows[0].technical_name is None


# -- EV5643-2: the loader knows every registered source ----------------------


def test_every_registered_source_has_an_artifact_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDTERM4DS_FHIR4PX_BASELINE", str(tmp_path))
    (tmp_path / "patient_friendly_atc.json").write_text(
        json.dumps({"A10BA02": {"name": "metformin", "match_type": "exact"}})
    )
    (tmp_path / "patient_friendly_icd9cm.json").write_text("{}")
    cache = _PatientFriendlyCache()
    summary = cache.load(tmp_path)
    registry = {source.lower() for source in SYSTEM_TO_FHIR_URI} - {"patient_friendly"}
    assert summary["loaded"] == ["atc", "icd9cm"]
    # WHO ICD-10 has no slot of its own: the "icd10" file name means
    # ICD-10-CM (the next test), as the label does.
    assert registry - {"icd10"} <= set(summary["loaded"]) | set(summary["missing"])
    assert sorted(cache._data) == ["atc", "icd9cm"]
    assert cache.get("ATC", "A10BA02") == {"name": "metformin", "match_type": "exact"}


def test_the_icd10_artifact_label_means_icd_10_cm(tmp_path, monkeypatch):
    # QA-043 / architect QC-01: the artifacts write "icd10" for ICD-10-CM.
    monkeypatch.setenv("MEDTERM4DS_FHIR4PX_BASELINE", str(tmp_path))
    (tmp_path / "patient_friendly_icd10.json").write_text(
        json.dumps({"E11.9": {"name": "Diabetes Type 2", "match_type": "exact"}})
    )
    cache = _PatientFriendlyCache()
    summary = cache.load(tmp_path)
    assert "icd10cm" in summary["loaded"]
    assert "icd10" not in summary["loaded"]
    assert cache.get("ICD10CM", "E11.9")["name"] == "Diabetes Type 2"


# -- EV5642-4: a too deeply nested artifact is a load error ------------------


def test_an_artifact_nested_past_the_recursion_limit_is_a_load_error(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("MEDTERM4DS_FHIR4PX_BASELINE", str(tmp_path))
    (tmp_path / "patient_friendly_snomedct_us.json").write_text("[" * 100_000 + "]" * 100_000)
    with caplog.at_level(logging.WARNING, logger="medterm4ds.apps.fhir_api"):
        summary = _PatientFriendlyCache().load(tmp_path)
    assert "snomedct_us" in summary["missing"]
    assert "snomedct_us" not in summary["loaded"]
    assert "RecursionError" in caplog.text


# -- EV5642-2: XML never fails on a string the engine can hold ---------------


def test_xml_strips_a_lone_surrogate():
    xml = to_fhir_xml({"resourceType": "Parameters", "parameter": [
        {"name": "x", "valueString": "a\ud800b"}]})
    assert "ab" in xml
    xml.encode("utf-8")


# -- EV5643-4: the max_depth=0 warning names every unwalked match ------------


@pytest.mark.parametrize("fragment", ["first_axis", "cvx_group", "RxNorm group/ingredient"])
def test_the_zero_depth_warning_names_every_match_that_ignores_the_walk(caplog, fragment):
    with caplog.at_level(logging.WARNING, logger="medterm4ds.services.patient_friendly"):
        patient_friendly.get_patient_friendly_names(
            [CodeRef("LNC", "2160-0")], _MissEngine(), max_depth=0
        )
    message = next(r.getMessage() for r in caplog.records if "max_depth=0" in r.getMessage())
    assert fragment in message


# -- EV5643-3: a source absent from the database is refused before any file --


def test_bulk_export_of_a_source_absent_from_the_database_exits(tmp_path, monkeypatch):
    db_path = tmp_path / "umls.duckdb"
    con = duckdb.connect(str(db_path))
    con.execute("CREATE SCHEMA mt4ds")
    con.execute(
        "CREATE TABLE mt4ds.best_atoms (source VARCHAR, code VARCHAR, rank INTEGER, "
        "is_active BOOLEAN)"
    )
    con.execute("INSERT INTO mt4ds.best_atoms VALUES ('CVX', '140', 1, true)")
    con.close()
    output = tmp_path / "x.csv"
    args = cli.build_parser().parse_args(
        ["bulk", "patient-friendly", "--db", str(db_path), "--sources", "NOSUCHSAB",
         "--output", str(output), "--format", "csv", "--limit", "5", "--no-prepare-cache"]
    )
    with pytest.raises(SystemExit) as ei:
        cli.run_bulk_patient_friendly(args)
    assert "NOSUCHSAB" in str(ei.value)
    assert not output.exists()
    assert not (tmp_path / "x.csv.checkpoint.json").exists()
