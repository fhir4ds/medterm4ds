"""BENCH-001 (v0.0.18 loop): the walk stops when a level adds no new concept.

EV5672-2 made both walks a ``UNION`` over path-free ``(target, depth)`` rows.
On a cyclic hierarchy a cycle re-emits its rows at every depth, so the
recursion ran every level up to ``max_depth`` (one scan of the edge table
per level: SNOMED 44054006 ancestors, depth 40, 1573 ms where v0.0.17 took
428 ms for the same 33 rows).
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

import medterm4ds as mt
from medterm4ds import CodeRef

# ---------------------------------------------------------------------------
# Fixture: an is-a cycle, a side chain, and a two-atom code reached at two depths
# ---------------------------------------------------------------------------
#
#   S -> A -> B -> A          (cycle: A, B, A, B, ...)
#   S -> C                    (stops)
#   S -> D -> E2 -> F         (E has two atoms: E2 at depth 2 through D,
#   B -> E1 -> F               E1 at depth 3 through B)
#
# Ancestors of S, least depth per code: A 1, C 1, D 1, B 2, E 2 (E2), F 3.
_SOURCE = "SNOMEDCT_US"
_ATOMS = [
    ("S", "PT", "Seed", "AS", "N", _SOURCE, "CS"),
    ("A", "PT", "A", "AA", "N", _SOURCE, "CA"),
    ("B", "PT", "B", "AB", "N", _SOURCE, "CB"),
    ("C", "PT", "C", "AC", "N", _SOURCE, "CC"),
    ("D", "PT", "D", "AD", "N", _SOURCE, "CD"),
    ("E", "PT", "E preferred", "AE1", "N", _SOURCE, "CE"),
    ("E", "SY", "E synonym", "AE2", "N", _SOURCE, "CE"),
    ("F", "PT", "F", "AF", "N", _SOURCE, "CF"),
]
_CHILD_PARENT = [("S", "A"), ("S", "C"), ("S", "D"), ("A", "B"), ("B", "A"), ("B", "E1"), ("D", "E2"), ("E1", "F"), ("E2", "F")]
_TRUE_DEPTH = 3  # F


def _cycle_db(tmp_path: Path) -> Path:
    path = tmp_path / "cycle.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,"
        " SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.executemany("INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)", _ATOMS)
    con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
    for child, parent in _CHILD_PARENT:
        con.execute("INSERT INTO mrrel VALUES (?, ?, 'inverse_isa', 'PAR')", [f"A{child}", f"A{parent}"])
        con.execute("INSERT INTO mrrel VALUES (?, ?, 'isa', 'CHD')", [f"A{parent}", f"A{child}"])
    con.close()
    return path


@pytest.fixture(scope="module", params=["raw", "prepared"])
def walk(request, tmp_path_factory):
    """A connected engine per path: the raw three-table database, and the
    same database after ``prepare_mt4ds_schema`` built ``mt4ds.walk_edges``."""
    db = _cycle_db(tmp_path_factory.mktemp(f"bench001_{request.param}"))
    if request.param == "prepared":
        from medterm4ds.engines.duckdb.prepared import prepare_mt4ds_schema

        con = duckdb.connect(str(db))
        try:
            prepare_mt4ds_schema(con, replace=True)
        finally:
            con.close()
    terms = mt.connect(db)
    if request.param == "prepared":
        assert terms.engine._walk_edges_cover_source(_SOURCE), "walk_edges was built"
    yield request.param, terms
    terms.close()


class _CountingConnection:
    """Counts the SQL statements a walk issues through ``engine.con``."""

    def __init__(self, con) -> None:
        self._con = con
        self.statements = 0

    def execute(self, sql, *args, **kwargs):
        self.statements += 1
        return self._con.execute(sql, *args, **kwargs)

    def executemany(self, sql, *args, **kwargs):
        self.statements += 1
        return self._con.executemany(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._con, name)


def _key(rows) -> list[tuple]:
    return [
        (r.source.code, r.target.code, r.target_display, r.target_aui, r.target_cui, r.rel, r.rela, r.depth)
        for r in rows
    ]


# Captured from the implementation before the fix (the recursive CTE, both
# paths), on this fixture: least depth per target code, E through its
# synonym atom at depth 2, F at depth 3. rel/rela are the raw mrrel pair on
# the raw path and ``isa``/None on the prepared one (EV5672-4).
_EXPECTED_ROWS = {
    "raw": [
        ("S", "A", "A", "AA", "CA", "PAR", "inverse_isa", 1),
        ("S", "C", "C", "AC", "CC", "PAR", "inverse_isa", 1),
        ("S", "D", "D", "AD", "CD", "PAR", "inverse_isa", 1),
        ("S", "B", "B", "AB", "CB", "PAR", "inverse_isa", 2),
        ("S", "E", "E synonym", "AE2", "CE", "PAR", "inverse_isa", 2),
        ("S", "F", "F", "AF", "CF", "PAR", "inverse_isa", 3),
    ],
    "prepared": [
        ("S", "A", "A", "AA", "CA", "isa", None, 1),
        ("S", "C", "C", "AC", "CC", "isa", None, 1),
        ("S", "D", "D", "AD", "CD", "isa", None, 1),
        ("S", "B", "B", "AB", "CB", "isa", None, 2),
        ("S", "E", "E preferred", "AE2", "CE", "isa", None, 2),
        ("S", "F", "F", "AF", "CF", "isa", None, 3),
    ],
}


@pytest.mark.parametrize("max_depth", [1, 2, 3, 5, 40])
def test_cycle_rows_are_unchanged_at_every_depth(walk, max_depth):
    """(a) the rows are today's rows; the cycle adds none at any depth."""
    _path, terms = walk
    rows = terms.hierarchy((_SOURCE, "S"), direction="ancestors", max_depth=max_depth)
    assert _key(rows) == [r for r in _EXPECTED_ROWS[_path] if r[7] <= max_depth]


def test_statements_scale_with_true_depth_not_max_depth(walk):
    """(b) work grows with the true depth, not with ``max_depth``."""
    path, terms = walk
    engine = terms.engine
    counting = _CountingConnection(engine.con)
    engine.con = counting
    try:
        issued = {}
        for max_depth in range(1, _TRUE_DEPTH + 2):
            before = counting.statements
            engine.get_code_relations([CodeRef(_SOURCE, "S")], direction="ancestors", max_depth=max_depth)
            issued[max_depth] = counting.statements - before
        deep = counting.statements
        engine.get_code_relations([CodeRef(_SOURCE, "S")], direction="ancestors", max_depth=40)
        deep = counting.statements - deep
        down = counting.statements
        engine.get_code_relations([CodeRef(_SOURCE, "A")], direction="descendants", max_depth=40)
        down = counting.statements - down
    finally:
        engine.con = counting._con
    # One more level walked: one more level statement, one more count.
    assert all(issued[d + 1] == issued[d] + 2 for d in range(1, _TRUE_DEPTH)), issued
    # Past the true depth one level finds nothing and the walk stops: the
    # cycle is not followed again up to 40.
    assert issued[_TRUE_DEPTH + 1] == issued[_TRUE_DEPTH] + 2, issued
    counting.statements = 0
    terms.hierarchy((_SOURCE, "S"), direction="ancestors", max_depth=40)
    assert deep == issued[_TRUE_DEPTH + 1], (path, deep, issued)
    # Downward from A the cycle closes too (A -> B -> A): A is depth 2, then nothing.
    assert down == issued[_TRUE_DEPTH], (path, down, issued)
