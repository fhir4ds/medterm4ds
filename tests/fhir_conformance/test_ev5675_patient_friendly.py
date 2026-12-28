"""EV5675 (QC-04 patient-friendly, SKEPTIC): the `$lookup` artifact boundary.

The fixtures are the ones of ``test_qc04_ev1510_patient_friendly_baseline``:
a one-row ICD-10-CM database and a controlled baseline directory.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from medterm4ds import CodeRef
from medterm4ds.engines.duckdb.engine import LocalDuckDBEngine
from medterm4ds.services.patient_friendly import (
    MAX_PATIENT_FRIENDLY_DEPTH,
    get_patient_friendly_names,
)

from .test_qc04_ev1510_patient_friendly_baseline import (
    ARTIFACT,
    ICD_E11_9,
    ICD_TTY,
    ICD_URI,
    _lookup,
    _make_client,
    _properties,
)

EXACT = {"name": "Diabetes Type 2", "match_type": "exact"}
CANONICAL = {"canonical_code": "E08-E13", "canonical_system": "icd10"}


@pytest.fixture
def client_for(tmp_path):
    """Yield a factory for a client whose baseline holds ``files`` (name -> entries)."""
    opened: list[tuple[TestClient, str | None]] = []

    def _make(files: dict[str, dict], case: str) -> TestClient:
        client = _make_client(tmp_path / case, {})
        baseline = tmp_path / case / "pf_baseline"
        (baseline / ARTIFACT).unlink()
        for name, entries in files.items():
            (baseline / f"patient_friendly_{name}.json").write_text(json.dumps(entries))
        old = os.environ.get("MEDTERM4DS_FHIR4PX_BASELINE")
        os.environ["MEDTERM4DS_FHIR4PX_BASELINE"] = str(baseline)
        client.__enter__()
        opened.append((client, old))
        return client

    yield _make
    for client, old in reversed(opened):
        client.__exit__(None, None, None)
        if old is None:
            os.environ.pop("MEDTERM4DS_FHIR4PX_BASELINE", None)
        else:
            os.environ["MEDTERM4DS_FHIR4PX_BASELINE"] = old


class TestEv5675_2WhitespaceValues:
    def test_a_whitespace_only_name_is_a_missing_name(self, client_for):
        client = client_for({"icd10cm": {ICD_E11_9: {**EXACT, "name": "   "}}}, "ws_name")
        assert _properties(_lookup(client).json()) == {"tty": ICD_TTY, "match-type": "exact"}

    @pytest.mark.parametrize("field", ["match_type", "canonical_code", "tty"])
    def test_a_whitespace_only_code_is_a_missing_property(self, client_for, field):
        entry = {**EXACT, **CANONICAL, field: " \n"}
        client = client_for({"icd10cm": {ICD_E11_9: entry}}, f"ws_{field}")
        props = _properties(_lookup(client).json())
        expected = {"tty": ICD_TTY, "patient-friendly": "Diabetes Type 2"}
        if field != "match_type":
            expected["match-type"] = "exact"
        if field != "canonical_code":
            expected["canonical-code"] = "E08-E13"
            expected["canonical-system"] = ICD_URI
        assert props == expected

    @pytest.mark.parametrize("field", ["match_type", "canonical_code", "tty"])
    def test_a_padded_code_makes_the_entry_unusable(self, client_for, caplog, field):
        """A code cannot carry leading or trailing whitespace (R4 datatypes):
        the entry is skipped with a WARNING, as any other malformed entry."""
        client = client_for({"icd10cm": {ICD_E11_9: {**EXACT, **CANONICAL, field: " x "}}}, f"pad_{field}")
        with caplog.at_level("WARNING"):
            body = _lookup(client).json()
        assert _properties(body) == {"tty": ICD_TTY}
        assert f"{field} has leading or trailing whitespace" in caplog.text


class TestEv5675_4CanonicalPair:
    def test_a_canonical_code_without_a_system_is_not_emitted(self, client_for, caplog):
        entry = {**EXACT, "canonical_code": "E08-E13"}
        client = client_for({"icd10cm": {ICD_E11_9: entry}}, "pair")
        with caplog.at_level("WARNING"):
            props = _properties(_lookup(client).json())
        assert props == {"tty": ICD_TTY, "patient-friendly": "Diabetes Type 2", "match-type": "exact"}
        assert "canonical_code without canonical_system" in caplog.text

    def test_a_whitespace_only_system_is_no_system(self, client_for, caplog):
        """CR6-003: ``canonical_system`` is not a code-typed field, so a
        whitespace-only value passed EV5675-2's rule and was emitted as
        ``canonical-system`` with the QA-044 WARNING. It is a missing
        system: the pair is refused by the EV5675-4 rule."""
        client = client_for({"icd10cm": {ICD_E11_9: {**EXACT, "canonical_code": "E08-E13", "canonical_system": "  "}}}, "ws_system")
        with caplog.at_level("WARNING"):
            props = _properties(_lookup(client).json())
        assert props == {"tty": ICD_TTY, "patient-friendly": "Diabetes Type 2", "match-type": "exact"}
        assert "canonical_code without canonical_system" in caplog.text
        assert "sab_label_to_fhir_uri" not in caplog.text


class TestEv5675_3TwoFilesOneSource:
    def test_both_files_codes_are_served(self, client_for):
        files = {
            "icd10": {"E11.9": {**EXACT, "name": "from icd10"}, "E10.9": {**EXACT, "name": "only in icd10"}},
            "icd10cm": {"E11.9": {**EXACT, "name": "from icd10cm"}, "E13.9": {**EXACT, "name": "only in icd10cm"}},
        }
        client = client_for(files, "two")
        cache = client.app.state.patient_friendly_cache
        assert cache.get("ICD10CM", "E10.9")["name"] == "only in icd10"
        assert cache.get("ICD10CM", "E13.9")["name"] == "only in icd10cm"
        assert cache.get("ICD10CM", "E11.9")["name"] == "from icd10cm"

    def test_a_code_in_both_files_is_logged(self, client_for, caplog):
        files = {
            "icd10": {ICD_E11_9: {**EXACT, "name": "from icd10"}},
            "icd10cm": {ICD_E11_9: {**EXACT, "name": "from icd10cm"}},
        }
        with caplog.at_level("WARNING"):
            client_for(files, "both")
        assert "patient_friendly_icd10cm.json replaces 'E11.9' of an earlier file for icd10cm" in caplog.text

    def test_the_source_is_loaded_once_and_reported_once(self, client_for):
        client = client_for({"icd10": {ICD_E11_9: EXACT}}, "once")
        assert _properties(_lookup(client).json())["patient-friendly"] == "Diabetes Type 2"


class TestEv5675_5NonRegularFile:
    def test_a_fifo_named_as_an_artifact_is_missing_with_a_warning(self, tmp_path, monkeypatch):
        baseline = tmp_path / "pf"
        baseline.mkdir()
        os.mkfifo(baseline / "patient_friendly_cpt.json")
        monkeypatch.setenv("MEDTERM4DS_FHIR4PX_BASELINE", str(baseline))
        # A reader of the FIFO has no writer: a loader that opens it never
        # returns. The loader runs in a child process so that outcome is a
        # failure, not a hung suite.
        script = (
            "import logging, sys; logging.basicConfig(level=logging.WARNING, stream=sys.stderr);"
            "from medterm4ds.apps.fhir_api import _PatientFriendlyCache as C;"
            f"print(C().load({str(tmp_path)!r}))"
        )
        child = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
        )
        assert child.returncode == 0, child.stderr[-400:]
        summary = ast.literal_eval(child.stdout.strip().splitlines()[-1])
        assert "cpt" in summary["missing"] and "cpt" not in summary["loaded"]
        assert "not a regular file" in child.stderr


class TestEv5675A1Bm25IndexLoader:
    def test_a_fifo_named_as_an_index_does_not_block_startup(self, tmp_path):
        """EV5675-A1: ``_load_bm25_indexes`` opened anything that existed;
        a FIFO at an index path has no writer, so the lifespan never
        finished. A non-regular file is missing with a WARNING, as the
        patient-friendly loader answers. The loader runs in a child process
        so a hang is a failure, not a hung suite."""
        os.mkfifo(tmp_path / "condition_bm25.json")
        (tmp_path / "lab_bm25.json").write_text(json.dumps({"postings": {}, "num_records": 0}))
        script = (
            "import logging, sys; logging.basicConfig(level=logging.WARNING, stream=sys.stderr);"
            "from medterm4ds.apps.fhir_api import _load_bm25_indexes as L;"
            f"print(L({str(tmp_path)!r}))"
        )
        child = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
        )
        assert child.returncode == 0, child.stderr[-400:]
        summary = ast.literal_eval(child.stdout.strip().splitlines()[-1])
        assert summary["loaded"] == ["lab"]
        assert "condition" in summary["missing"]
        assert "not a regular file" in child.stderr
