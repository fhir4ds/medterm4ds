"""A ``lookup.duckdb`` with the schema the shipped builders write.

``services.lookup_builder.build_lookup_from_rrf`` (``mt.connect()`` when no
database is configured) and ``deploy/scripts/export_lookup_db_public.py``
(the terminology demo Space) write three tables and nothing else:

- ``mrconso`` with seven columns and no language column,
- ``mrrel`` (``PAR``/``CHD``/``RB``),
- ``mrsat`` (RxNorm NDC attributes).

There is no ``mt4ds`` schema: the prepared tables exist only where
``medterm4ds data build-duckdb`` ran. The two schemas answer differently in
places, so code that reads ``MEDTERM4DS_DB`` is tested against both. Before
v0.0.17 the suite only ever used the prepared one.
"""

from __future__ import annotations

from pathlib import Path

import duckdb

# (CODE, TTY, STR, AUI, SAB, CUI); every atom is active.
_ATOMS = [
    ("73211009", "PT", "Diabetes mellitus (disorder)", "A73211009", "SNOMEDCT_US", "C0010010"),
    ("44054006", "PT", "Diabetes mellitus type 2 (disorder)", "A44054006", "SNOMEDCT_US", "C0014674"),
    ("111", "PT", "Child finding", "A111", "SNOMEDCT_US", "C111"),
    ("222", "PT", "Parent finding", "A222", "SNOMEDCT_US", "C222"),
    ("333", "PT", "Grandparent finding", "A333", "SNOMEDCT_US", "C333"),
    ("E11.9", "PT", "Type 2 diabetes mellitus with hyperglycemia", "AE119", "ICD10CM", "C0014674"),
    ("I21.9", "PT", "Acute myocardial infarction, unspecified", "AI219", "ICD10CM", "C0027051"),
    ("021009W", "PT", "Bypass Coronary Artery", "A021009W", "ICD10PCS", "C4Id10pcs"),
    ("6809", "IN", "metFORMIN", "A6809", "RXNORM", "C0025100"),
    ("860977", "SBD", "24 HR metformin hydrochloride 500 MG Extended Release Oral Tablet", "A860977", "RXNORM", "C1mfxr"),
    ("2345-7", "LN", "Glucose [Mass/volume] in Serum or Plasma", "A23457", "LNC", "CL23457"),
    ("G0008", "PT", "Administration of influenza virus vaccine", "AG0008", "HCPCS", "CVacG0008"),
    ("140", "PT", "Influenza, split virus, trivalent, injectable, preservative free", "A140", "CVX", "CVac140"),
]

# (AUI1, AUI2, RELA, REL). UMLS writes each hierarchy edge twice: PAR
# rows store the child first, CHD rows the parent first.
_EDGES = [
    ("A44054006", "A73211009", "INVERSE_ISA", "PAR"),
    ("A73211009", "A44054006", "isa", "CHD"),
    ("A111", "A222", "INVERSE_ISA", "PAR"),
    ("A222", "A111", "isa", "CHD"),
    ("A222", "A333", "INVERSE_ISA", "PAR"),
    ("A333", "A222", "isa", "CHD"),
]

# (CODE, SAB, ATN, ATV)
# UMLS stores the NDC as eleven digits; the hyphenated form resolves to it.
_NDCS = [("6809", "RXNORM", "NDC", "00093726710")]

NDC = _NDCS[0][3]


def build_lookup_db(path: Path) -> Path:
    """Write a ``lookup.duckdb`` with the shipped three-table schema."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    con = duckdb.connect(str(path))
    try:
        con.execute(
            "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,"
            " SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
        )
        con.executemany(
            "INSERT INTO mrconso VALUES (?, ?, ?, ?, 'N', ?, ?)",
            _ATOMS,
        )
        con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
        con.executemany("INSERT INTO mrrel VALUES (?, ?, ?, ?)", _EDGES)
        con.execute("CREATE TABLE mrsat (CODE VARCHAR, SAB VARCHAR, ATN VARCHAR, ATV VARCHAR)")
        con.executemany("INSERT INTO mrsat VALUES (?, ?, ?, ?)", _NDCS)
    finally:
        con.close()
    return path


def assert_lookup_schema(path: Path) -> None:
    """The database has the three tables and no prepared schema."""
    con = duckdb.connect(str(path), read_only=True)
    try:
        schemas = {
            row[0]
            for row in con.execute(
                "SELECT DISTINCT table_schema FROM information_schema.tables"
            ).fetchall()
        }
        columns = [
            row[0]
            for row in con.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'mrconso' ORDER BY ordinal_position"
            ).fetchall()
        ]
    finally:
        con.close()
    assert schemas == {"main"}
    assert columns == ["CODE", "TTY", "STR", "AUI", "SUPPRESS", "SAB", "CUI"]
