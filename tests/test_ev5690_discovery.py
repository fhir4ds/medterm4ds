"""QC-09 discovery (v0.0.18 loop): EV5690 (SKEPTIC), EV5691 (HISTORIAN), EV5692 (EXPLORER).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pytest

from medterm4ds import CodeRef
from medterm4ds.services import discovery

sys.path.insert(0, str(Path(__file__).parent))
from test_discovery import _make_duckdb  # noqa: E402


@pytest.fixture()
def engine(tmp_path):
    db_path = tmp_path / "umls.duckdb"
    _make_duckdb(db_path)
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        from medterm4ds.engines.duckdb import LocalDuckDBEngine

        yield LocalDuckDBEngine(con)
    finally:
        con.close()


class _EngineNeverReached:
    def search_names(self, *args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("the engine was reached")


# ---------------------------------------------------------------------------
# EV5690-1 (MEDIUM) — a lone surrogate in the name-search text
# ---------------------------------------------------------------------------

def test_search_names_names_a_lone_surrogate_query_ev5690_1():
    with pytest.raises(ValueError, match="query contains a lone UTF-16 surrogate"):
        discovery.search_names("dia\ud800betes", engine=_EngineNeverReached())


def test_search_names_names_a_lone_surrogate_tty_filter_ev5690_1():
    with pytest.raises(ValueError, match="tty_filters entry contains a lone UTF-16 surrogate"):
        discovery.search_names("diabetes", engine=_EngineNeverReached(), tty_filters=["P\udcffT"])


def test_facade_name_search_refuses_the_surrogate_before_the_engine_ev5690_1(engine):
    import medterm4ds as mt

    terms = mt.Terminology(engine)
    with pytest.raises(ValueError, match="query contains a lone UTF-16 surrogate"):
        terms.search("dia\ud800betes")
    assert [row.code.code for row in terms.search("diabetes", limit=2)]  # the guard changes nothing else
