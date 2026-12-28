"""Terminology inventory and name discovery services."""

from __future__ import annotations

import numbers
from collections.abc import Sequence

from medterm4ds.core.display import join_limited
from medterm4ds.core.models import CodeInfo, CodeRef, NameSearchResult, SourceStats
from medterm4ds.core.normalize import (
    reject_lone_surrogate,
    validate_code_nonempty,
    validate_source_sab,
)
from medterm4ds.engines.base import DiscoveryEngine
from medterm4ds.services.inventory import normalize_sources

# Upper bound for per_source/limit parameters (QC-217): unbounded integers
# reached the SQL layer and crashed with raw duckdb internals
# ('MIN/MAX: n value must be < 1000000', 'INT128 ... out of range for INT64').
MAX_DISCOVERY_LIMIT = 100_000
# Minimum search query length (QC-218/QC-235): 1-character queries matched
# most of the 15.5M active atoms, costing 38-46s per call and (for wildcard
# metacharacters) exhausting temp storage under concurrency.
MIN_SEARCH_QUERY_CHARS = 2


def _inventory_carried(engine: DiscoveryEngine) -> tuple[str, ...]:
    """The default inventory sources this database carries, in inventory order."""
    inventory = tuple(normalize_sources(None))
    probe = getattr(engine, "present_sources", None)
    if probe is not None:
        # The local engine answers with a memoized DISTINCT probe; counting
        # every source's codes first was a full scan for a presence question.
        found = probe(inventory)
        return tuple(source for source in inventory if source in found)
    carried = {stat.source for stat in get_source_stats(engine=engine)}
    return tuple(source for source in inventory if source in carried)


def require_source(engine: DiscoveryEngine, source: str) -> None:
    """Raise the not-found error unless the database carries ``source``."""
    probe = getattr(engine, "present_sources", None)
    if probe is not None and source not in probe((source,)):
        raise ValueError(f"source(s) not found in this database: {source!r}")
    if probe is None:
        get_source_stats(engine=engine, sources=[source])


def _validate_source_presence(
    requested: Sequence[str], known: set[str]
) -> None:
    """Raise ValueError when a requested source has no codes in the database.

    QC-221: unknown/typo/URI-form sources previously returned empty success
    on every discovery surface — indistinguishable from a real query with no
    matches. Every source in the production DB has active codes, so absence
    from the result set means the source does not exist.
    """
    missing = [source for source in requested if source not in known]
    if missing:
        # QC-396 (LOW): cap the enumeration — a 10K-entry --sources filter
        # previously produced a single 109KB one-line error. First 10 + count.
        raise ValueError(
            "source(s) not found in this database: "
            + join_limited(missing, repr_values=True)
        )


def _require_int(name: str, value: object) -> int:
    """A whole number (numpy integers included; a bool is not a count)."""
    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        raise TypeError(f"{name} must be an integer, got {type(value).__name__}")
    return int(value)


def _require_str(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string, got {type(value).__name__}")
    return value


def _normalize_sources_filter(
    sources: Sequence[str] | str | None, *, what: str = "sources"
) -> tuple[str, ...] | None:
    """Normalize a ``sources`` filter, or return None when none was given.

    A malformed name gets the canonical diagnostic (blank, URI/OID form,
    wrong type). A filter that names no source at all is an error: an
    explicitly-empty filter must not widen to every source (QC-395/QC-416).
    """
    if sources is None:
        return None
    if isinstance(sources, str):
        entries: list[object] = sources.split(",")
    elif isinstance(sources, Sequence):
        entries = list(sources)
    else:
        entries = [sources]
    for entry in entries:
        if isinstance(entry, str) and not entry.strip():
            continue
        validate_source_sab(entry)
    normalized = normalize_sources(sources)
    if not normalized:
        raise ValueError(
            f"{what} must contain at least one non-empty vocabulary name "
            "(e.g. SNOMEDCT_US) when provided."
        )
    return normalized


def get_source_stats(
    engine: DiscoveryEngine,
    *,
    sources: Sequence[str] | str | None = None,
) -> list[SourceStats]:
    """Return code and atom counts by source."""
    # QC-395 (LOW): an explicitly-supplied filter whose entries are all
    # empty (e.g. MCP source_stats(sources=['']) or CLI
    # ``sources --sources ''``) previously WIDENED scope — the caller
    # asked for one (empty) source and received stats for every source
    # in the database. Reject instead; ``sources=None`` still means all.
    normalized = _normalize_sources_filter(sources)
    stats = engine.get_source_stats(normalized)
    if normalized:
        _validate_source_presence(normalized, {stat.source for stat in stats})
    return stats


def sample_source_codes(
    engine: DiscoveryEngine,
    *,
    sources: Sequence[str] | str | None = None,
    per_source: int = 10,
) -> list[CodeRef]:
    """Return sample active codes by source.

    With no sources the sample comes from the default inventory, narrowed to
    the sources this database carries: a database built from part of UMLS
    lacks some of them. A database with none of the inventory is sampled
    from every source it has.
    """
    per_source = _require_int("per_source", per_source)
    if per_source < 1:
        raise ValueError("per_source must be at least 1")
    if per_source > MAX_DISCOVERY_LIMIT:
        raise ValueError(
            f"per_source must be at most {MAX_DISCOVERY_LIMIT} (got {per_source})"
        )
    # An empty filter is an error here too (it used to answer [] with no
    # error while the sibling inventory and name search reject it).
    normalized = _normalize_sources_filter(sources)
    if normalized is None:
        normalized = _inventory_carried(engine)
        if not normalized:
            normalized = tuple(sorted({stat.source for stat in engine.get_source_stats()}))
        # Derived from the database itself: nothing to check it against.
        return engine.sample_source_codes(normalized, per_source=per_source)
    codes = engine.sample_source_codes(normalized, per_source=per_source)
    _validate_source_presence(normalized, {code.source for code in codes})
    return codes


def get_code_ttys(
    codes: Sequence[CodeRef | tuple[str, str]],
    engine: DiscoveryEngine,
) -> list[CodeInfo]:
    """Return active atoms and TTYs for one or many codes.

    Note: an empty ``codes`` batch is accepted and returns [] — that is the
    documented client contract (QC-106: ``code_ttys_df([])`` returns the
    canonical empty DataFrame, not an error). The MCP wrapper additionally
    rejects empty batches at its boundary; harmonizing the two is QC-232,
    deferred as a design decision.
    """
    normalized = []
    for item in codes:
        ref = item if isinstance(item, CodeRef) else CodeRef.from_pair(item)
        # QC-222: empty string is never a valid code (min_length=1 promoted
        # rule) — previously echoed back as silent empty success. The
        # canonical validator, so it carries every later rule too (EV5667-1:
        # an inline copy of its wording let a lone surrogate reach the binder).
        validate_code_nonempty(str(ref.code))
        # QC-227: URI/OID-form sources are wrong-surface inputs — the CLI
        # rejects them (QC-011); the service layer must too, not silently
        # return [] after uppercasing the URI. EV5657-1: a blank source
        # slipped past that hand-written check and answered []; the
        # canonical guard covers both forms.
        validate_source_sab(ref.source)
        normalized.append(ref)
    return engine.get_code_ttys(normalized)


def search_names(
    query: str,
    engine: DiscoveryEngine,
    *,
    sources: Sequence[str] | str | None = None,
    tty_filters: Sequence[str] | str | None = None,
    limit: int = 25,
) -> list[NameSearchResult]:
    """Search active terminology names."""
    query = _require_str("query", query)
    # EV5690-1 (MEDIUM): the text is bound into SQL. A lone surrogate passes
    # every ``str`` check and failed in DuckDB's binder with a pybind
    # message (EV5666-1's shape); the check ``services.search`` established
    # for a query (EV5648-2) runs here before the engine is reached.
    reject_lone_surrogate("query", query)
    limit = _require_int("limit", limit)
    stripped = query.strip()
    if not stripped:
        raise ValueError("query must not be empty")
    if len(stripped) < MIN_SEARCH_QUERY_CHARS:
        raise ValueError(
            f"query must be at least {MIN_SEARCH_QUERY_CHARS} characters"
        )
    # Cap query length to prevent CPU-waste attacks via huge LIKE patterns.
    # 256 chars is generous for any realistic terminology search.
    if len(query) > 256:
        raise ValueError(f"query must be at most 256 characters (got {len(query)})")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if limit > MAX_DISCOVERY_LIMIT:
        raise ValueError(f"limit must be at most {MAX_DISCOVERY_LIMIT} (got {limit})")
    # QC-416/425 (MEDIUM): an explicitly-supplied filter whose entries are
    # all empty (e.g. search_names(sources=['']) or CLI
    # ``search-names --sources ''``) previously WIDENED to all sources —
    # the caller asked for one (empty) source and got unfiltered
    # multi-source results. Reject instead, matching get_source_stats'
    # QC-395 guard; ``sources=None`` still means all.
    normalized_sources = _normalize_sources_filter(sources)
    # QC-424 (MEDIUM): unknown-source presence is validated inside the
    # engine against the exact table this search reads (see
    # _DiscoveryOps.search_names) — the service layer cannot know whether
    # the deployment carries mt4ds.atoms, best_atoms, or raw mrconso.
    normalized_ttys = _normalize_ttys(tty_filters)
    return engine.search_names(
        query,
        sources=normalized_sources,
        tty_filters=normalized_ttys,
        limit=limit,
    )


def _normalize_ttys(values: Sequence[str] | str | None) -> tuple[str, ...] | None:
    """Normalize a TTY filter, or None when none was given.

    A filter with no non-blank entry is an error, not "every TTY": the
    caller asked for one (blank) TTY and used to get unfiltered results.
    """
    if values is None:
        return None
    if isinstance(values, str):
        raw_values: list[object] = values.split(",")
    elif isinstance(values, Sequence):
        raw_values = list(values)
    else:
        raise TypeError(
            "tty_filters must be a list of strings or a comma-separated string, "
            f"got {type(values).__name__}"
        )
    normalized: list[str] = []
    for value in raw_values:
        tty = _require_str("tty_filters entry", value)
        reject_lone_surrogate("tty_filters entry", tty)
        tty = tty.strip().upper()
        if tty and tty not in normalized:
            normalized.append(tty)
    if not normalized:
        raise ValueError(
            "tty_filters must contain at least one non-blank TTY (e.g. PT) when provided."
        )
    return tuple(normalized)
