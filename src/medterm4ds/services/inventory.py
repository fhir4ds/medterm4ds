"""Code inventory services for DuckDB-backed terminology stores."""

from __future__ import annotations

from collections.abc import Iterator, Sequence

from medterm4ds.core.models import CodeRef
from medterm4ds.core.normalize import (
    DEFAULT_INVENTORY_SOURCES,
    normalize_source,
    validate_source_sab,
)

__all__ = ["DEFAULT_INVENTORY_SOURCES", "normalize_sources", "sources_from_env"]

def normalize_sources(sources: Sequence[str] | str | None) -> tuple[str, ...]:
    """Normalize a source list or comma-separated source string.

    EV5658-1: every non-blank entry passes the canonical
    ``validate_source_sab``. A startup inventory naming an unknown-form or
    URI-form source (a blank one, or a wrong-typed entry, which used to be
    read as the text of its value) used to open a server that reported
    itself ready and answered not-found for every code. A blank entry in a
    comma list names nothing and is skipped. An unknown but well-formed
    SAB stays valid: it resolves to not-found on request surfaces.
    """
    if sources is None:
        return DEFAULT_INVENTORY_SOURCES
    if isinstance(sources, str):
        raw_sources: list[object] = sources.split(",")
    else:
        raw_sources = list(sources)
    normalized: list[str] = []
    for source in raw_sources:
        if isinstance(source, str) and not source.strip():
            continue
        if not isinstance(source, str):
            # The same diagnostic validate_source_sab raises; the isinstance
            # narrows the type for normalize_source below.
            validate_source_sab(source)
            raise AssertionError("unreachable")  # pragma: no cover
        validate_source_sab(source)
        normalized.append(normalize_source(source))
    return tuple(dict.fromkeys(normalized))


def sources_from_env(raw: str | None) -> tuple[str, ...]:
    """Inventory sources from ``MEDTERM4DS_SOURCES``.

    An unset value, a blank one, or one that names no source (``","``) means
    the default inventory — the rule the other env pins follow. A set-but-
    empty variable (the CI ``${VAR:-}`` shape) used to prepare an EMPTY
    shadow, so the server started and answered not-found for every code.
    """
    if raw is None:
        return DEFAULT_INVENTORY_SOURCES
    return normalize_sources(raw) or DEFAULT_INVENTORY_SOURCES


def count_source_codes(con, sources: Sequence[str] | str | None = None) -> dict[str, int]:
    """Count distinct active codes by source in a DuckDB UMLS schema."""
    normalized_sources = normalize_sources(sources)
    if not normalized_sources:
        return {}

    placeholders = ",".join(["?"] * len(normalized_sources))
    if _has_prepared_best_atoms(con):
        rows = con.execute(
            f"""
            SELECT source, COUNT(DISTINCT code)
            FROM mt4ds.best_atoms
            WHERE is_active = true
              AND rank = 1
              AND code IS NOT NULL
              AND code != ''
              AND source IN ({placeholders})
            GROUP BY source
            ORDER BY source
            """,
            list(normalized_sources),
        ).fetchall()
        return {source: int(count) for source, count in rows}

    rows = con.execute(
        f"""
        SELECT SAB, COUNT(DISTINCT CODE)
        FROM mrconso
        WHERE SUPPRESS = 'N'
          AND CODE IS NOT NULL
          AND CODE != ''
          AND SAB IN ({placeholders})
        GROUP BY SAB
        ORDER BY SAB
        """,
        list(normalized_sources),
    ).fetchall()
    return {source: int(count) for source, count in rows}


def iter_source_codes(
    con,
    sources: Sequence[str] | str | None = None,
    *,
    fetch_size: int = 10_000,
    limit: int | None = None,
    resume_after: CodeRef | None = None,
) -> Iterator[CodeRef]:
    """Yield distinct active source codes from a DuckDB UMLS schema.

    Sources are streamed one at a time with stable code ordering. `limit`
    applies to the total number of yielded codes, not per source. `resume_after`
    skips every code through the provided source/code in the same source order.
    """
    if fetch_size < 1:
        raise ValueError("fetch_size must be at least 1")

    normalized_sources = normalize_sources(sources)
    resume_source = resume_after.source if resume_after else None
    if resume_source and resume_source not in normalized_sources:
        raise ValueError(f"Resume source {resume_source!r} is not in the requested sources.")

    yielded = 0
    skipping_sources = bool(resume_source)
    for source in normalized_sources:
        if skipping_sources and source != resume_source:
            continue
        if skipping_sources and source == resume_source:
            skipping_sources = False

        remaining = None if limit is None else limit - yielded
        if remaining is not None and remaining <= 0:
            return

        if _has_prepared_best_atoms(con):
            sql = """
                SELECT code
                FROM mt4ds.best_atoms
                WHERE is_active = true
                  AND rank = 1
                  AND code IS NOT NULL
                  AND code != ''
                  AND source = ?
            """
            code_column = "code"
        else:
            sql = """
                SELECT CODE
                FROM mrconso
                WHERE SUPPRESS = 'N'
                  AND CODE IS NOT NULL
                  AND CODE != ''
                  AND SAB = ?
            """
            code_column = "CODE"
        params: list[object] = [source]
        if resume_after and source == resume_after.source:
            sql += f" AND {code_column} > ?"
            params.append(resume_after.code)
        sql += """
            GROUP BY {code_column}
            ORDER BY {code_column}
        """
        sql = sql.format(code_column=code_column)
        if remaining is not None:
            sql += " LIMIT ?"
            params.append(remaining)

        cursor = con.execute(sql, params)
        while True:
            rows = cursor.fetchmany(fetch_size)
            if not rows:
                break
            for (code,) in rows:
                yield CodeRef(source=source, code=code)
                yielded += 1


def _has_prepared_best_atoms(con) -> bool:
    # EV5658-3: this probe used to catch every exception and answer False, so
    # an interrupted, failed or closed connection silently moved the counts
    # to mrconso. An absent table answers no row; nothing here needs a catch.
    row = con.execute(
        """
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'mt4ds'
          AND table_name = 'best_atoms'
        LIMIT 1
        """
    ).fetchone()
    return bool(row)
