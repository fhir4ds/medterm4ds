"""Hierarchy traversal for the local DuckDB engine.

Extracted from engines/duckdb/engine.py (Phase 2 of Tier C refactor). These
functions handle same-source parent/child/ancestor/descendant traversal over
either prepared mt4ds.walk_edges tables or raw mrrel/mrconso.

The functions take the engine instance as their first parameter to access
the DuckDB connection and table-existence helpers. Future phases may refine
this to pass `con` + helpers explicitly.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from uuid import uuid4

from medterm4ds.core.models import CodeRef, CodeRelation


def _walk_by_level(
    engine,
    *,
    reached: str,
    columns: str,
    level: Callable[[int], str],
    params: Callable[[int], Sequence],
    final: str,
    final_params: Sequence,
    max_depth: int,
) -> list[tuple]:
    """Breadth-first walk, one statement per level, over a visited set (BENCH-001).

    ``reached`` is a temp table of the rows reached so far: one per
    (ordinal, target atom), at the depth it was first reached. ``level(depth)``
    is an ``INSERT INTO reached SELECT ...`` that expands the rows of the
    level before (the seed at level 1) and skips the targets already in
    ``reached``; ``params(depth)`` binds its parameters. The walk stops at the
    first level that reaches nothing, so on a cyclic hierarchy it runs the
    true depth, not ``max_depth``. ``final`` reads the rows from ``reached``.
    """
    con = engine.con
    con.execute(f"CREATE TEMP TABLE {reached} ({columns})")
    try:
        for depth in range(1, max_depth + 1):
            con.execute(level(depth), params(depth))
            new = con.execute(f"SELECT count(*) FROM {reached} WHERE depth = ?", [depth]).fetchone()
            if new[0] == 0:
                break
        return con.execute(final, final_params).fetchall()
    finally:
        con.execute(f"DROP TABLE IF EXISTS {reached}")


def get_source_code_relations(
    engine,
    source: str,
    code_ordinals: Sequence[tuple[int, str]],
    *,
    relationship: str,
    upward: bool,
    max_depth: int,
    limit: int | None = None,
    include_retired: bool = False,
) -> list[tuple[int, CodeRelation]]:
    """Return same-source hierarchy rows for one source + chunk of codes.

    Dispatches to the prepared path if mt4ds.walk_edges + best_atoms exist AND
    walk_edges covers the requested source; otherwise falls back to raw
    mrrel/mrconso traversal.

    ``include_retired=True`` skips the QC-238 retired-concept pruning on both
    paths: retired/editorial-suppressed concepts are included as walk targets
    (and seeds), so the result is a superset of the default active-only walk.
    """
    # QC-402 (MEDIUM): the gate previously checked TABLE EXISTENCE only, so a
    # source with 0 rows in production walk_edges (RXNORM, MSH — the builder
    # fixes that added them postdate the production prepare) silently returned
    # [] while raw mrrel carried the edges. Per-source non-empty gate mirrors
    # the QC-398 fix on code_replacements.
    if (
        engine._table_exists("walk_edges")
        and engine._table_exists("best_atoms")
        and engine._walk_edges_cover_source(source)
    ):
        return get_source_code_relations_prepared(
            engine,
            source,
            code_ordinals,
            relationship=relationship,
            upward=upward,
            max_depth=max_depth,
            limit=limit,
            include_retired=include_retired,
        )

    # Late import to avoid circular dependency (engine module defines these helpers).
    from medterm4ds.engines.duckdb.engine import (
        _dedupe_relation_rows,
        _source_hierarchy_join_sql,
    )

    # One join definition for every level: the frontier row exposes the atom
    # to expand as ``f.cur_aui`` (a seed atom at level 1, a reached target
    # after it).
    source_join, source_target = _source_hierarchy_join_sql(source, "f.cur_aui", upward=upward)

    # include_retired=True: skip the pruning on the seed and on every walked
    # target (retired/editorial-suppressed concepts join the walk).
    #
    # EV5673-1 (MEDIUM): "active" is a property of the CODE, not of the atom
    # the edge happens to attach to. UMLS hangs part of the ICD-10 (WHO)
    # hierarchy on a suppressed atom (TTY PS/HS) of an otherwise active code;
    # 963 active codes had no parent in the default walk although lookup
    # served them and the parent code was active. A code is active when any
    # of its atoms is; a code whose every atom is suppressed stays retired.
    active = f"_mt4ds_walk_active_{uuid4().hex}"
    _seed_suppress = "" if include_retired else f"AND c.CODE IN (SELECT code FROM {active})"
    _target_suppress = "" if include_retired else f"AND t.CODE IN (SELECT code FROM {active})"

    # QC-349/350 (EC-15 HIGH): seed EVERY active atom of the input code, not
    # just its best one — the same multi-atom fix the prepared path got for
    # QC-067/QC-070. RxNorm codes carry a TMSY atom alongside the SCD/SCDG
    # atom and LOINC class codes carry LPN alongside LPDN; the hierarchy
    # edges attach to the non-display atom, so a best-atom-only seed silently
    # returned 0 children/parents (engine-mode divergence vs the prepared
    # path). Canonical display fields still come from the best atom.
    with engine._temp_code_ordinals(code_ordinals) as temp:
        con = engine.con
        if not include_retired:
            con.execute(
                f"CREATE TEMP TABLE {active} AS "
                "SELECT DISTINCT CODE AS code FROM mrconso WHERE SAB = ? AND SUPPRESS = 'N'",
                [source],
            )
        base = f"""
            SELECT i.ordinal, i.code AS source_code, c.STR AS source_name,
                   c.CUI AS source_cui, c.AUI AS source_aui,
                   ROW_NUMBER() OVER (
                       PARTITION BY i.ordinal
                       ORDER BY
                           CASE c.TTY
                               WHEN 'PT' THEN 0
                               WHEN 'MH' THEN 1
                               WHEN 'LN' THEN 2
                               ELSE 3
                           END,
                           c.AUI
                   ) AS rn
            FROM {temp} i
            JOIN mrconso c ON c.CODE = i.code
            WHERE c.SAB = ?
              {_seed_suppress}
        """
        seed = """
            SELECT b.ordinal, b.source_code, d.source_name, d.source_cui,
                   b.source_aui, b.source_aui AS cur_aui
            FROM base b
            JOIN base d
              ON d.ordinal = b.ordinal
             AND d.rn = 1
        """
        reached = f"_mt4ds_walk_reached_{uuid4().hex}"

        def level(depth: int) -> str:
            frontier = f"(WITH base AS ({base}) {seed})"
            if depth > 1:
                frontier = (
                    f"(SELECT ordinal, source_code, source_name, source_cui, source_aui,"
                    f" target_aui AS cur_aui FROM {reached} WHERE depth = {depth - 1})"
                )
            return f"""
                INSERT INTO {reached}
                SELECT DISTINCT ON (f.ordinal, {source_target})
                       f.ordinal, f.source_code, f.source_name, f.source_cui,
                       f.source_aui, t.CODE AS target_code, t.STR AS target_name,
                       t.CUI AS target_cui, {source_target} AS target_aui,
                       r.REL AS rel, r.RELA AS rela, {depth} AS depth
                FROM {frontier} f
                JOIN mrrel r ON {source_join}
                JOIN mrconso t ON t.AUI = {source_target}
                WHERE t.SAB = ?
                  {_target_suppress}
                  AND NOT EXISTS (
                      SELECT 1 FROM {reached} v
                      WHERE v.ordinal = f.ordinal
                        AND v.target_aui = {source_target})
                -- UMLS mirrors every edge (PAR/CHD): keep the child's row.
                ORDER BY f.ordinal, {source_target}, r.REL DESC, r.RELA DESC
            """

        final = f"""
            SELECT ordinal, source_code, source_name, source_cui, source_aui,
                   target_code, target_name, target_cui, target_aui, rel, rela, depth
            FROM (
                SELECT *, ROW_NUMBER() OVER (
                           PARTITION BY ordinal, target_code
                           ORDER BY depth, target_aui
                       ) AS rn
                FROM {reached}
            ) ranked
            WHERE rn = 1
            ORDER BY ordinal, depth, target_code, target_aui
        """

        try:
            rows = _walk_by_level(
                engine,
                reached=reached,
                columns=(
                    "ordinal INTEGER, source_code VARCHAR, source_name VARCHAR, source_cui VARCHAR,"
                    " source_aui VARCHAR, target_code VARCHAR, target_name VARCHAR, target_cui VARCHAR,"
                    " target_aui VARCHAR, rel VARCHAR, rela VARCHAR, depth INTEGER"
                ),
                level=level,
                params=lambda depth: [source, source] if depth == 1 else [source],
                final=final,
                final_params=[],
                max_depth=max_depth,
            )
        finally:
            if not include_retired:
                con.execute(f"DROP TABLE IF EXISTS {active}")

    relations = [
        (
            int(ordinal),
            CodeRelation(
                source=CodeRef(source=source, code=source_code),
                target=CodeRef(source=source, code=target_code),
                relationship=relationship,
                depth=int(depth),
                source_display=source_name,
                target_display=target_name,
                rel=rel,
                rela=rela,
                source_cui=source_cui,
                target_cui=target_cui,
                source_aui=source_aui,
                target_aui=target_aui,
            ),
        )
        for (
            ordinal,
            source_code,
            source_name,
            source_cui,
            source_aui,
            target_code,
            target_name,
            target_cui,
            target_aui,
            rel,
            rela,
            depth,
        ) in rows
    ]
    return _dedupe_relation_rows(relations)


def get_source_code_relations_prepared(
    engine,
    source: str,
    code_ordinals: Sequence[tuple[int, str]],
    *,
    relationship: str,
    upward: bool,
    max_depth: int,
    limit: int | None = None,
    include_retired: bool = False,
) -> list[tuple[int, CodeRelation]]:
    """Prepared-table path: traverse mt4ds.walk_edges instead of raw mrrel.

    `limit` caps the final result rows (after deduplication). It does NOT
    terminate the walk early — rows are ordered over the whole walk — but it
    does avoid transferring the full result set to Python and building
    CodeRelation objects for rows the caller will discard. The walk stops at
    the hierarchy's true depth (``_walk_by_level``); see `_expand_url_pattern`
    for the depth-cap contract.

    ``include_retired=True`` skips the QC-238 is_active pruning on the seed
    and on walk targets (retired/editorial-suppressed concepts join the walk).
    """
    if upward:
        edge_join = "e.from_aui = f.cur_aui"
        target_code = "e.to_code"
        target_aui = "e.to_aui"
        target_cui = "e.to_cui"
    else:
        edge_join = "e.to_aui = f.cur_aui"
        target_code = "e.from_code"
        target_aui = "e.from_aui"
        target_cui = "e.from_cui"

    # QC-067/QC-070 (CRITICAL): the seed step previously joined to
    # ``mt4ds.best_atoms`` with ``rank = 1``, then matched ``walk_edges``
    # by AUI. When a SNOMED code has multiple atoms and a CHD/isa edge
    # in mrrel attaches to a non-rank-1 atom of the parent, that edge is
    # silently dropped from the walk — losing 34,471 PT-child
    # relationships across 5,848 SNOMED parent codes. Fix: seed against
    # ``mt4ds.best_atoms`` WITHOUT the ``rank = 1`` filter (best_atoms
    # is built from mt4ds.atoms and contains ALL atoms), so any AUI of
    # the input code can match ``walk_edges``. Canonical display fields
    # (source_name/source_cui) are those of the rank-1 atom. The final
    # ranking dedups by
    # ``(ordinal, target_code)`` so multi-atom seeds don't produce
    # duplicate target rows.
    #
    # QC-238 (HIGH): filter retired (suppressed) concepts from the walk —
    # the raw-mrrel path already enforces the active rule on every walked
    # target, but this prepared path had no ``is_active`` check, leaking
    # 8,069 retired SNOMED concepts (16.2%) into the depth-3 descendants of
    # 404684003. The target check prunes edges whose TARGET is retired, so
    # paths through retired concepts are cut exactly like the raw path.
    # ``include_retired=True`` disables both checks (seed + targets).
    #
    # EV5673-1 (MEDIUM): active-ness is judged on the CODE (any active
    # atom of it), as the raw path does, not on the atom an edge happens
    # to attach to; see get_source_code_relations.
    # BENCH-001: each of these was a correlated EXISTS or a second join on
    # ``mt4ds.best_atoms`` per statement, and DuckDB builds a hash table over
    # the source's atoms for each (about 15 ms per level on SNOMED). The seed
    # reads both facts off its one join with windows: a code is active when
    # any of its atoms is, its display fields are those of its rank-1 atom.
    _seed_where = "" if include_retired else "WHERE code_active"
    _active_target = (
        "true"
        if include_retired
        else (
            "{code} IN (SELECT ba.code FROM mt4ds.best_atoms ba "
            "WHERE ba.source = e.source AND ba.is_active = true)"
        )
    )
    active_target = _active_target.format(code=target_code)
    limit_clause = f"LIMIT {int(limit)}" if limit is not None else ""
    with engine._temp_code_ordinals(code_ordinals) as temp:
        seed = f"""
            SELECT ordinal, source_code, source_name, source_cui, source_aui,
                   source_aui AS cur_aui
            FROM (
                SELECT i.ordinal, i.code AS source_code, b.aui AS source_aui,
                       MAX(CASE WHEN b.rank = 1 THEN b.name END)
                           OVER (PARTITION BY i.ordinal) AS source_name,
                       MAX(CASE WHEN b.rank = 1 THEN b.cui END)
                           OVER (PARTITION BY i.ordinal) AS source_cui,
                       BOOL_OR(b.is_active)
                           OVER (PARTITION BY i.ordinal) AS code_active
                FROM {temp} i
                JOIN mt4ds.best_atoms b
                  ON b.source = ?
                 AND b.code = i.code
            ) atoms
            {_seed_where}
        """
        # BENCH-001: level by level with a visited set, as the raw path does
        # (``_walk_by_level``). EV5672-2: a concept is kept once per
        # (ordinal, atom) at the depth it was first reached, so a concept with
        # multiply-inherited relatives is walked once, not once per route.
        reached = f"_mt4ds_walk_reached_{uuid4().hex}"

        def level(depth: int) -> str:
            frontier = f"({seed})"
            if depth > 1:
                frontier = (
                    f"(SELECT ordinal, source_code, source_name, source_cui, source_aui,"
                    f" target_aui AS cur_aui FROM {reached} WHERE depth = {depth - 1})"
                )
            return f"""
                INSERT INTO {reached}
                SELECT DISTINCT ON (f.ordinal, {target_aui})
                       f.ordinal, f.source_code, f.source_name, f.source_cui,
                       f.source_aui, {target_code}, {target_cui}, {target_aui},
                       e.relationship, {depth}
                FROM {frontier} f
                JOIN mt4ds.walk_edges e
                  ON e.source = ?
                 AND e.direction = 'parent'
                 AND {edge_join}
                 AND {active_target}
                WHERE NOT EXISTS (
                    SELECT 1 FROM {reached} v
                    WHERE v.ordinal = f.ordinal
                      AND v.target_aui = {target_aui})
                ORDER BY f.ordinal, {target_aui}, e.relationship
            """

        final = f"""
            SELECT r.ordinal, r.source_code, r.source_name, r.source_cui,
                   r.source_aui, r.target_code,
                   COALESCE(t.name, r.target_code) AS target_name,
                   r.target_cui, r.target_aui, r.rel, r.depth
            FROM (
                SELECT *, ROW_NUMBER() OVER (
                           PARTITION BY ordinal, target_code
                           ORDER BY depth, target_aui
                       ) AS rn
                FROM {reached}
            ) r
            LEFT JOIN mt4ds.best_atoms t
              ON t.source = ?
             AND t.code = r.target_code
             AND t.rank = 1
            WHERE r.rn = 1
            ORDER BY r.ordinal, r.depth, r.target_code, r.target_aui
            {limit_clause}
        """

        rows = _walk_by_level(
            engine,
            reached=reached,
            columns=(
                "ordinal INTEGER, source_code VARCHAR, source_name VARCHAR, source_cui VARCHAR,"
                " source_aui VARCHAR, target_code VARCHAR, target_cui VARCHAR, target_aui VARCHAR,"
                " rel VARCHAR, depth INTEGER"
            ),
            level=level,
            params=lambda depth: [source, source] if depth == 1 else [source],
            final=final,
            final_params=[source],
            max_depth=max_depth,
        )

    return [
        (
            int(ordinal),
            CodeRelation(
                source=CodeRef(source=source, code=source_code),
                target=CodeRef(source=source, code=target_code),
                relationship=relationship,
                depth=int(depth),
                source_display=source_name,
                target_display=target_name,
                rel=rel,
                rela=None,
                source_cui=source_cui,
                target_cui=target_cui,
                source_aui=source_aui,
                target_aui=target_aui,
            ),
        )
        for (
            ordinal,
            source_code,
            source_name,
            source_cui,
            source_aui,
            target_code,
            target_name,
            target_cui,
            target_aui,
            rel,
            depth,
        ) in rows
    ]


def source_display_lookup(
    engine,
    source: str,
    codes: Sequence[str],
) -> dict[str, tuple[str, str, str]]:
    """Return {code: (name, cui, aui)} for each code, picking the best atom.

    Uses mt4ds.best_atoms if prepared tables exist; otherwise falls back to
    ranking mrconso atoms by source-specific TTY/length ordering.
    """
    if not codes:
        return {}
    # Late import for the same cycle-avoidance reason.
    from medterm4ds.engines.duckdb.engine import _source_atom_order_sql

    with engine._temp_codes(codes) as temp:
        if engine._table_exists("best_atoms"):
            rows = engine.con.execute(
                f"""
                SELECT code, name, cui, aui
                FROM mt4ds.best_atoms
                WHERE source = ?
                  AND rank = 1
                  AND is_active = true
                  AND code IN (SELECT code FROM {temp})
                """,
                [source],
            ).fetchall()
        else:
            atom_order_sql = _source_atom_order_sql(source)
            rows = engine.con.execute(
                f"""
                WITH ranked AS (
                    SELECT CODE, STR, CUI, AUI,
                           ROW_NUMBER() OVER (
                               PARTITION BY CODE
                               ORDER BY {atom_order_sql}
                           ) AS rn
                    FROM mrconso
                    WHERE SAB = ?
                      AND SUPPRESS = 'N'
                      AND CODE IN (SELECT code FROM {temp})
                )
                SELECT CODE, STR, CUI, AUI
                FROM ranked
                WHERE rn = 1
                """,
                [source],
            ).fetchall()
    return {str(code): (str(name), str(cui), str(aui)) for code, name, cui, aui in rows}
