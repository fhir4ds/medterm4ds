"""Source-to-source terminology mapping services."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from medterm4ds.core.models import CodeMapping, CodeRef
from medterm4ds.core.normalize import (
    normalize_source,
    validate_code_nonempty,
    validate_source_sab,
)
from medterm4ds.engines.base import LookupEngine, MappingEngine
from medterm4ds.services.resolution import effective_code_refs


def get_code_mappings(
    codes: Sequence[CodeRef | tuple[str, str]],
    engine: MappingEngine,
    *,
    target_sources: Sequence[str],
    max_results_per_code: int = 50,
    max_depth: int = 0,
    include_target_ancestors: bool = False,
    include_target_descendants: bool = False,
    resolve_mode: str = "active_only",
) -> list[CodeMapping]:
    """Return same-CUI active target mappings for one or many codes."""
    if not isinstance(max_results_per_code, int) or isinstance(max_results_per_code, bool):
        raise TypeError(
            f"max_results_per_code must be int, got {type(max_results_per_code).__name__}"
        )
    if max_results_per_code < 1:
        raise ValueError("max_results_per_code must be at least 1")
    if not isinstance(max_depth, int) or isinstance(max_depth, bool):
        raise TypeError(
            f"max_depth must be int, got {type(max_depth).__name__}"
        )
    if max_depth < 0:
        raise ValueError("max_depth must be non-negative")
    if target_sources is None:
        raise ValueError("target_sources must not be empty")
    if not isinstance(target_sources, Sequence) or isinstance(target_sources, (str, bytes)):
        raise TypeError(
            f"target_sources must be a sequence of strings, got {type(target_sources).__name__}"
        )
    # EV10-QA-01 (MEDIUM, run-2): entry-level check must precede
    # normalize_source — the EV08-QA-02 TypeError-on-non-string guard in
    # core.normalize would otherwise fire first and break the pinned QC-021
    # contract that None/empty ENTRIES are a ValueError ("empty or None
    # entries"), distinct from a wrong container TYPE.
    invalid_entries = [
        t for t in target_sources if t is None or not isinstance(t, str)
    ]
    if invalid_entries:
        raise ValueError(
            "target_sources contains empty or None entries after normalization; "
            f"invalid values: {invalid_entries!r}"
        )
    normalized_codes = [
        item if isinstance(item, CodeRef) else CodeRef.from_pair(item)
        for item in codes
    ]
    # QC-422 (MEDIUM): same service-boundary guard as lookup — empty/URI-form
    # source or empty code previously produced a silent 0-row success on the
    # Python facade while CLI/MCP rejected the identical input.
    for ref in normalized_codes:
        validate_source_sab(ref.source)
        validate_code_nonempty(str(ref.code))
    normalized_targets = tuple(dict.fromkeys(normalize_source(source) for source in target_sources))
    if not normalized_targets:
        raise ValueError("target_sources must not be empty")
    # QC-431 (LOW): strip-based emptiness — normalize_source(' ') returns
    # ' ' unchanged, so a truthiness-only check let a whitespace target
    # through to a silent 0-row result on Python/MCP (CLI rejected it).
    invalid = [t for t in normalized_targets if not (t and t.strip())]
    if invalid:
        raise ValueError(
            "target_sources contains empty or None entries after normalization; "
            f"invalid values: {invalid!r}"
        )
    # QC-414 (MEDIUM): a FHIR system URI in target_sources silently
    # returned [] — indistinguishable from 'code has no mapping'. Reject the
    # wrong-surface form with the parameter named, mirroring the input-side
    # QC-322/389 guards. (Unknown-but-well-formed SABs are validated against
    # the database by the DuckDB engine — see _MappingOps.get_code_mappings.)
    uri_targets = [
        t for t in normalized_targets
        if "://" in t or t.lower().startswith("urn:oid:")
    ]
    if uri_targets:
        raise ValueError(
            "target_sources expects UMLS SAB strings (e.g. ICD10CM), got "
            f"{uri_targets!r} (looks like URI/OID). FHIR system URIs are not "
            "accepted here; use the SAB form."
        )
    effective_codes, _resolutions = effective_code_refs(
        normalized_codes,
        engine=engine,
        resolve_mode=resolve_mode,
    )
    engine_results = engine.get_code_mappings(
        effective_codes,
        target_sources=normalized_targets,
        max_results_per_code=max_results_per_code,
        max_depth=max_depth,
        include_target_ancestors=include_target_ancestors,
        include_target_descendants=include_target_descendants,
    )

    # CDC CPT↔CVX crosswalk (vendored table, no DB needed). Only fires for
    # the {CPT, CVX} source/target pair; merged so CDC rows WIN on (source,
    # target) conflicts, extra engine rows are kept, and CDC rows sort
    # first so the authoritative mappings survive the budget. CDC rows are
    # themselves subject to max_results_per_code (review finding: they
    # previously bypassed it — 10 CPTs list two CDC targets each, and a
    # reverse fan-out can exceed any tight budget).
    from medterm4ds.services.cpt_cvx import get_cpt_cvx_mappings

    cdc_results = get_cpt_cvx_mappings(
        effective_codes, target_sources=normalized_targets,
    )
    if not cdc_results:
        return engine_results
    cdc_pairs = {
        (m.source.source, m.source.code, m.target.source, m.target.code)
        for m in cdc_results
    }
    merged: list[CodeMapping] = []
    counts: dict[tuple[str, str], int] = {}
    for m in cdc_results:
        budget_key = (m.source.source, m.source.code)
        if counts.get(budget_key, 0) >= max_results_per_code:
            continue
        counts[budget_key] = counts.get(budget_key, 0) + 1
        merged.append(m)
    for m in engine_results:
        key = (m.source.source, m.source.code, m.target.source, m.target.code)
        if key in cdc_pairs:
            continue
        budget_key = (m.source.source, m.source.code)
        if counts.get(budget_key, 0) >= max_results_per_code:
            continue
        counts[budget_key] = counts.get(budget_key, 0) + 1
        merged.append(m)
    _prefer_engine_displays(merged, engine=engine)
    return merged


def _prefer_engine_displays(
    mappings: list[CodeMapping], *, engine: MappingEngine,
) -> None:
    """Replace the CDC table's descriptions with the engine's preferred
    terms, where the database holds the code.

    EV5671-1 (MEDIUM): the vendored CDC crosswalk carries the CVX *short
    name* ("IG", "Influenza, split virus, trivalent, PF") on its CVX side,
    and that text was served as the display on every surface. The engine's
    preferred term is the display every other mapping row carries (the
    QC-258/QC-317 rule), so ``$translate`` then ``$validate-code`` agrees
    with ``$lookup``. A code the database lacks keeps the CDC text; an
    engine that cannot look codes up changes nothing.
    """
    if not any(m.match_type == "cdc_cpt_cvx" for m in mappings):
        return
    if not isinstance(engine, LookupEngine):
        return
    from medterm4ds.services.lookup import get_code_infos

    cdc_rows = [m for m in mappings if m.match_type == "cdc_cpt_cvx"]
    refs = list(dict.fromkeys(ref for m in cdc_rows for ref in (m.source, m.target)))
    names = {
        ref: info.name if info is not None else None
        for ref, info in zip(refs, get_code_infos(refs, engine=engine), strict=True)
    }
    for index, m in enumerate(mappings):
        if m.match_type != "cdc_cpt_cvx":
            continue
        source_name = names.get(m.source)
        target_name = names.get(m.target)
        if source_name or target_name:
            mappings[index] = replace(
                m,
                source_display=source_name or m.source_display,
                target_display=target_name or m.target_display,
            )

