"""QC-09 discovery (v0.0.18 loop): EV5692 (EXPLORER).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pytest

from medterm4ds.domains import terminology

sys.path.insert(0, str(Path(__file__).parent))
from test_discovery import _make_duckdb  # noqa: E402


def _engine(path: Path):
    from medterm4ds.engines.duckdb import LocalDuckDBEngine

    con = duckdb.connect(str(path), read_only=True)
    return LocalDuckDBEngine(con), con


# ---------------------------------------------------------------------------
# EV5692-1 (LOW) — discover with a code names a source the database does not carry
# ---------------------------------------------------------------------------

def test_discover_with_a_code_refuses_a_source_the_database_lacks_ev5692_1(tmp_path):
    db_path = tmp_path / "umls.duckdb"
    _make_duckdb(db_path)  # ICD10CM, SNOMEDCT_US, MEDLINEPLUS, CVX; no CPT
    engine, con = _engine(db_path)
    try:
        # the no-code branch already refuses (QC-221)
        with pytest.raises(ValueError, match="not found in this database: 'CPT'"):
            terminology.discover("CPT", engine=engine)
        # the code branch answered a success-shaped missing-code record
        with pytest.raises(ValueError, match="source\\(s\\) not found in this database: 'CPT'"):
            terminology.discover("CPT", code="10021", depth=2, include_ancestors=True, engine=engine)
    finally:
        con.close()


def test_discover_with_a_code_keeps_the_missing_code_root_ev5692_1(tmp_path):
    db_path = tmp_path / "umls.duckdb"
    _make_duckdb(db_path)
    engine, con = _engine(db_path)
    try:
        answer = terminology.discover("ICD10CM", code="ZZZ", depth=2, engine=engine)
    finally:
        con.close()
    assert answer["root"]["name"] is None and answer["root"]["code"] == "ZZZ"
    assert answer["descendants"] == []
