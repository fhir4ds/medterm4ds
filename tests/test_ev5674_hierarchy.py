"""QC-03 hierarchy (v0.0.18 loop): EV5674 (EXPLORER).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pytest

import medterm4ds as mt

sys.path.insert(0, str(Path(__file__).parent))
from slim_lookup_fixture import build_lookup_db  # noqa: E402

# ---------------------------------------------------------------------------
# EV5674-1 (MEDIUM) — `limit` on the raw walk path
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["raw", "prepared"])
def test_limit_caps_rows_on_both_walk_paths(tmp_path, path):
    """The slim lookup database: 111 -> 222 -> 333 (child to parent), so
    the ancestors of 111 are two rows and its descendants none."""
    db = build_lookup_db(tmp_path / "slim.duckdb")
    if path == "prepared":
        con = duckdb.connect(str(db))
        try:
            from medterm4ds.engines.duckdb.prepared import prepare_mt4ds_schema

            prepare_mt4ds_schema(con, replace=True)
        finally:
            con.close()
    terms = mt.connect(db)
    try:
        full = terms.hierarchy((("SNOMEDCT_US", "111")), direction="ancestors", max_depth=5)
        assert [r.target.code for r in full] == ["222", "333"]
        for limit in (0, 1, 2, 5):
            rows = terms.hierarchy((("SNOMEDCT_US", "111")), direction="ancestors", max_depth=5, limit=limit)
            assert rows == full[:limit], (path, limit, [r.target.code for r in rows])
        # A batch keeps the same contract: the first rows of the ordered walk.
        rows = terms.hierarchy([("SNOMEDCT_US", "111"), ("SNOMEDCT_US", "222")], direction="ancestors", max_depth=5, limit=3)
        assert [(r.source.code, r.target.code) for r in rows] == [("111", "222"), ("111", "333"), ("222", "333")]
    finally:
        terms.close()
