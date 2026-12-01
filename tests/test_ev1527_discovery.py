"""QC-09 discovery (EV1527 EXPLORER): the default code sample on a partial database.

``sample_codes()`` with no sources samples the default inventory. A database
built from part of UMLS (or the conformance fixture) lacks some of those
sources, and the default sample failed on every one it lacked. Each test
builds its own synthetic database; nothing touches the operator's data.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from medterm4ds.engines.duckdb import LocalDuckDBEngine
from medterm4ds.services.discovery import get_source_stats, sample_source_codes

INVENTORY_ROWS = [
    ("73211009", "PT", "Diabetes mellitus", "A73211009", "N", "SNOMEDCT_US", "C0011849"),
    ("44054006", "PT", "Type 2 diabetes mellitus", "A44054006", "N", "SNOMEDCT_US", "C0011847"),
    ("6809", "IN", "metFORMIN", "A6809", "N", "RXNORM", "C0025339"),
]
OTHER_ROWS = [
    ("1", "PT", "Only row", "A1", "N", "ZZACT", "C1"),
    ("2", "PT", "Suppressed row", "A2", "O", "ZZSUP", "C2"),
]


def _engine(tmp_path: Path, rows) -> LocalDuckDBEngine:
    db = tmp_path / "partial.duckdb"
    con = duckdb.connect(str(db))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR, "
        "SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.executemany("INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
    return LocalDuckDBEngine(con)


@pytest.fixture
def engine(tmp_path):
    eng = _engine(tmp_path, INVENTORY_ROWS)
    yield eng
    eng.con.close()


def test_default_sample_covers_the_inventory_sources_the_database_carries(engine):
    """The database holds two of the nine inventory sources. The default sample
    raised `source(s) not found in this database: 'ICD10CM', ...`."""
    codes = sample_source_codes(engine, per_source=10)
    assert sorted((c.source, c.code) for c in codes) == [
        ("RXNORM", "6809"),
        ("SNOMEDCT_US", "44054006"),
        ("SNOMEDCT_US", "73211009"),
    ]
    # No source outside the inventory is pulled in.
    assert {code.source for code in codes} == {"RXNORM", "SNOMEDCT_US"}


def test_default_sample_asks_which_sources_exist_without_counting_them(engine, monkeypatch):
    """Which inventory sources a database carries was learned by counting
    every source's codes: a full scan of the atom table (on a remote engine,
    one more round trip) to answer a yes-or-no question."""
    def forbidden(**kwargs):
        raise AssertionError("the source statistics were counted")

    monkeypatch.setattr(engine, "get_source_stats", forbidden)
    codes = sample_source_codes(engine, per_source=5)
    assert {code.source for code in codes} == {"RXNORM", "SNOMEDCT_US"}
    assert len(engine._source_presence_cache) == 1


def test_default_sample_honors_per_source(engine):
    codes = sample_source_codes(engine, per_source=1)
    assert sorted(code.source for code in codes) == ["RXNORM", "SNOMEDCT_US"]


def test_an_explicit_source_list_is_unchanged(engine):
    assert [(c.source, c.code) for c in sample_source_codes(engine, sources=["RXNORM"])] == [("RXNORM", "6809")]


def test_an_explicit_unknown_source_is_still_rejected(engine):
    with pytest.raises(ValueError, match="not found in this database: 'NOPE'"):
        sample_source_codes(engine, sources=["RXNORM", "NOPE"])


def test_cli_default_sample_on_a_partial_database(tmp_path, capsys, monkeypatch):
    """``medterm4ds sample-codes`` without ``--sources`` gave the service the
    whole default inventory as an explicit list, so the CLI failed where the
    library's default sample succeeded."""
    from medterm4ds.apps.cli import main

    for var in ("MEDTERM4DS_SOURCES", "MEDTERM4DS_DB"):
        monkeypatch.delenv(var, raising=False)
    _engine(tmp_path, INVENTORY_ROWS).con.close()
    db = tmp_path / "partial.duckdb"
    rc = main(["sample-codes", "--db", str(db), "--per-source", "1", "--format", "jsonl"])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rc == 0
    assert sorted(row["source"] for row in lines) == ["RXNORM", "SNOMEDCT_US"]


def test_default_sample_on_a_database_outside_the_inventory(tmp_path):
    eng = _engine(tmp_path, OTHER_ROWS)
    try:
        # A source whose only atom is suppressed has no active code to offer.
        assert {stat.source for stat in get_source_stats(eng)} == {"ZZACT"}
        assert [(c.source, c.code) for c in sample_source_codes(eng)] == [("ZZACT", "1")]
    finally:
        eng.con.close()
