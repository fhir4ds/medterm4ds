"""QC-03 hierarchy (v0.0.18 loop): EV5673 (HISTORIAN).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

import medterm4ds as mt

# ---------------------------------------------------------------------------
# EV5673-1 (MEDIUM) — an edge on a suppressed atom of an active code
# ---------------------------------------------------------------------------

# UMLS attaches part of the ICD-10 (WHO) hierarchy to a suppressed atom of an
# otherwise active code (TTY PS/HS, SUPPRESS Y): 963 active codes whose every
# parent row sits on such an atom had no parent in the default walk.
_SUPPRESSED_ATOM_ATOMS = [
    ("Y58", "HX", "Adverse effects in the therapeutic use of bacterial vaccines", "AY58", "N", "ICD10", "CY58"),
    ("Y58", "HS", "Bacterial vaccines", "AY58S", "Y", "ICD10", "CY58"),
    ("Y40-Y59.9", "HT", "Drugs causing adverse effects in therapeutic use", "AY40", "N", "ICD10", "CY40"),
    ("Y59.9", "HX", "Unspecified adverse effect", "AY599", "N", "ICD10", "CY599"),
    ("Y59.9", "PS", "Vaccines NOS", "AY599P", "Y", "ICD10", "CY599"),
    ("Y60", "HS", "Old concept", "AY60", "Y", "ICD10", "CY60"),
]
_SUPPRESSED_ATOM_EDGES = [
    ("AY58S", "AY40", None, "PAR"),   # suppressed atom of Y58 -> active parent
    ("AY40", "AY58S", None, "CHD"),
    ("AY599P", "AY60", None, "PAR"),  # suppressed atom -> a retired parent code
    ("AY60", "AY599P", None, "CHD"),
]


def _suppressed_atom_db(tmp_path: Path) -> Path:
    path = tmp_path / "suppressed.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,"
        " SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.executemany("INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)", _SUPPRESSED_ATOM_ATOMS)
    con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
    con.executemany("INSERT INTO mrrel VALUES (?, ?, ?, ?)", _SUPPRESSED_ATOM_EDGES)
    con.close()
    return path


@pytest.mark.parametrize("path", ["raw", "prepared"])
def test_edge_on_a_suppressed_atom_of_an_active_code_is_walked(tmp_path, path):
    db = _suppressed_atom_db(tmp_path)
    if path == "prepared":
        from medterm4ds.engines.duckdb.prepared import prepare_mt4ds_schema

        con = duckdb.connect(str(db))
        try:
            prepare_mt4ds_schema(con, replace=True)
        finally:
            con.close()
    terms = mt.connect(db)
    try:
        if path == "prepared":
            assert terms.engine._walk_edges_cover_source("ICD10")
        # Y58 is active (its HX atom); its only parent row hangs on its
        # suppressed HS atom. The parent code is active: the edge is served.
        assert terms.lookup(("ICD10", "Y58")) is not None
        assert [r.target.code for r in terms.parents(("ICD10", "Y58"))] == ["Y40-Y59.9"]
        assert [r.target.code for r in terms.children(("ICD10", "Y40-Y59.9"))] == ["Y58"]
        # A retired parent code (every atom suppressed) stays out of the
        # default walk and joins it with include_retired.
        assert terms.lookup(("ICD10", "Y60")) is None
        assert [r.target.code for r in terms.parents(("ICD10", "Y59.9"))] == []
        assert [r.target.code for r in terms.parents(("ICD10", "Y59.9"), include_retired=True)] == ["Y60"]
    finally:
        terms.close()
