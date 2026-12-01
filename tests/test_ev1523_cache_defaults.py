"""QC-08 optimize (EV1523 HISTORIAN): one definition of the default inventory.

``LocalDuckDBEngine.prepare_cache()`` carried its own, shorter default source
list. QC-469 fixed ``connect(prepare_cache=True)`` by passing the longer
DEFAULT_INVENTORY_SOURCES from the caller; a direct engine user of
``prepare_cache()`` still lost ATC without a signal.
"""

from __future__ import annotations

from pathlib import Path

import duckdb

from medterm4ds.core.config import local_duckdb_config
from medterm4ds.core.models import CodeRef
from medterm4ds.engines.duckdb import LocalDuckDBEngine
from medterm4ds.services.inventory import DEFAULT_INVENTORY_SOURCES


def _db(path: Path) -> Path:
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR, "
        "SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.executemany(
        "INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("A10AB01", "PT", "insulin (human)", "AA10AB01", "N", "ATC", "C1"),
            ("860975", "SCD", "24 HR metformin 500 MG Oral Tablet", "A860975", "N", "RXNORM", "C2"),
        ],
    )
    con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
    con.close()
    return path


def test_prepare_cache_default_is_the_default_inventory(tmp_path):
    con = duckdb.connect(str(_db(tmp_path / "db.duckdb")))
    try:
        engine = LocalDuckDBEngine(con, config=local_duckdb_config("low"))
        engine.prepare_cache()
        served = {
            row[0]
            for row in con.execute("SELECT DISTINCT SAB FROM mrconso").fetchall()
        }
        # RXNORM and ATC are in the fixture; every other default source is
        # simply absent from it.
        assert {"RXNORM", "ATC"} <= served
        infos = engine.get_code_infos([CodeRef("ATC", "A10AB01")])
        assert [bool(info) for info in infos] == [True]
    finally:
        con.close()


def test_connect_prepare_covers_the_default_inventory(tmp_path):
    import medterm4ds as mt

    db = _db(tmp_path / "db.duckdb")
    terms = mt.connect(db, prepare_cache=True)
    try:
        assert terms.lookup("ATC", "A10AB01") is not None
    finally:
        terms.close()
