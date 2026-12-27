"""Historical, obsolete, and NDC code resolution services."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from medterm4ds.core.models import CodeRef, CodeResolution, Provenance, ProvenanceStep
from medterm4ds.core.normalize import (
    reject_lone_surrogate,
    validate_code_nonempty,
    validate_source_sab,
)
from medterm4ds.engines.base import LookupEngine, ResolutionEngine

ResolveMode = str

logger = logging.getLogger(__name__)

#: Allowed ``resolve_mode`` values — single source of truth shared by the
#: CLI argparse ``choices=`` and the Python API validation. Found by QC-002
#: (EDGE_CASE MEDIUM): pre-fix, the Python API silently accepted typos and
#: fell through to resolve_current behavior; the CLI validated via argparse
#: but the engine layer didn't, so direct API callers got silent-wrong-answer.
ALLOWED_RESOLVE_MODES: frozenset[str] = frozenset(
    {"active_only", "resolve_current", "historical"}
)


def resolve_codes(
    codes: Sequence[CodeRef | tuple[str, str]],
    engine: ResolutionEngine | LookupEngine,
    *,
    resolve_mode: ResolveMode = "historical",
) -> list[CodeResolution]:
    """Resolve input codes while preserving input order.

    ``resolve_mode`` (EV5645-2 — it used to be validated and then dropped,
    so all three values answered the same rows):

    * ``historical`` (default): the full resolution row of every code —
      ``active``, ``replaced`` (with the current code in ``resolved``),
      ``ambiguous``, ``historical`` or ``not_found``.
    * ``resolve_current``: the same rows; the current code is what
      ``resolved`` already carries.
    * ``active_only``: no replacement search. Active codes answer ``active``
      and every other code ``not_found`` — the row form of the ``lookup``
      answer (``None``) for the same mode. NDC inputs are still translated
      to their RxNorm concept.
    """
    effective, resolutions = effective_code_refs(
        [item if isinstance(item, CodeRef) else CodeRef.from_pair(item) for item in codes],
        engine=engine,
        resolve_mode=resolve_mode,
    )
    if resolutions is not None:
        if resolve_mode == "active_only":
            return _cut_to_active_only(resolutions)
        return resolutions
    # active_only fast path (no NDC in the batch): the active lookup only.
    return _active_only_rows(effective, engine.get_code_infos(effective))


def _resolve_rows(
    codes: Sequence[CodeRef], engine: ResolutionEngine | LookupEngine
) -> list[CodeResolution]:
    """Full resolution rows, no mode: the engine's, or active/not_found for
    an engine that only looks codes up."""
    resolver = getattr(engine, "resolve_codes", None)
    if resolver is not None:
        return resolver(codes)
    return _active_only_rows(codes, engine.get_code_infos(codes))


def _active_only_rows(
    codes: Sequence[CodeRef], infos: Sequence[object]
) -> list[CodeResolution]:
    """``active`` for a code with an active atom, ``not_found`` for the rest."""
    return [
        _active_resolution(ref, info) if info is not None else _not_found(ref)
        for ref, info in zip(codes, infos, strict=True)
    ]


def _cut_to_active_only(resolutions: Sequence[CodeResolution]) -> list[CodeResolution]:
    """The rows one NDC in the batch makes the engine answer, cut to active_only.

    ``engine.resolve_codes`` has no mode: it runs the replacement search for
    every code. A batch that holds an NDC reaches it under ``active_only`` too
    (EV5678-1), so a same-source obsolete code came back ``replaced`` or
    ``historical`` where alone it is ``not_found``. Under ``active_only`` a
    same-source row is the active lookup's answer and nothing else; an NDC
    row is still its cross-source resolution.
    """
    return [
        row
        if row.status == "active"
        or (row.resolved is not None and row.input.source != row.resolved.source)
        else _not_found(row.input)
        for row in resolutions
    ]


def _not_found(ref: CodeRef) -> CodeResolution:
    return CodeResolution(
        input=ref,
        resolved=None,
        status="not_found",
        match_type="not_found",
        matched_via=Provenance.from_steps(
            "not_found",
            [ProvenanceStep(op="input", source=ref.source, code=ref.code)],
        ),
    )


def bindable_source(source: str) -> str:
    """The source of an isolated batch element: itself, or ``""``.

    EV5666-2 (MEDIUM): an invalid element answers a not-found row through an
    empty-code ref that keeps its source (a row keeps saying what was asked
    for). A source holding a lone surrogate cannot be bound to a query at
    all, so the row it stood for failed the whole batch in DuckDB's binder.
    For that one case the source is dropped: an empty source binds and
    matches nothing, like the empty code does. Any other source is kept.
    """
    try:
        reject_lone_surrogate("source", source)
    except ValueError:
        return ""
    return source


def isolate_invalid_refs(
    normalized: list[CodeRef], *, caller: str
) -> tuple[list[CodeRef], int, CodeRef | None]:
    """Validate source/code at the resolve service boundary (EV5666-A1).

    One rule for every service that resolves a batch (``resolve_codes``,
    ``effective_code_refs`` and, through it, ``get_code_infos``):
    single-code calls keep the hard ValueError (programming-error signal);
    in BATCH inputs the bad element is isolated to an empty-code ref
    (not-found row; EV5666-2) and one WARNING names the first offender, so
    a 1000-row batch does not die on row 501.

    Returns the refs to carry on, how many were invalid and the first one.
    The WARNING is logged here, once per batch: callers do not repeat it.
    """
    if len(normalized) == 1:
        validate_source_sab(normalized[0].source)
        validate_code_nonempty(str(normalized[0].code))
        return normalized, 0, None

    invalid_count = 0
    first_invalid: CodeRef | None = None
    kept: list[CodeRef] = []
    for ref in normalized:
        try:
            validate_source_sab(ref.source)
            validate_code_nonempty(str(ref.code))
        except ValueError:
            invalid_count += 1
            if first_invalid is None:
                first_invalid = ref
            kept.append(CodeRef(source=bindable_source(ref.source), code=""))
        else:
            kept.append(ref)
    if first_invalid is not None:
        logger.warning(
            "%s: %d/%d batch elements invalid and returned as not-found rows "
            "(first: source=%r code=%r)",
            caller,
            invalid_count,
            len(normalized),
            first_invalid.source,
            first_invalid.code,
        )
        return kept, invalid_count, first_invalid
    return normalized, 0, None


def effective_code_refs(
    codes: Sequence[CodeRef | tuple[str, str]],
    *,
    engine: ResolutionEngine | LookupEngine,
    resolve_mode: ResolveMode = "active_only",
) -> tuple[list[CodeRef], list[CodeResolution] | None]:
    """Return code refs to use for downstream work plus optional resolution rows."""
    if resolve_mode not in ALLOWED_RESOLVE_MODES:
        # Fail loud on programming errors (typos, empty string, None) per
        # GLOBAL_RULES "Silent Fallbacks" — silent fallthrough to
        # resolve_current masked the historical/active_only distinction.
        # Found by QC-002 (EDGE_CASE MEDIUM).
        raise ValueError(
            f"resolve_mode must be one of {sorted(ALLOWED_RESOLVE_MODES)!r}, "
            f"got {resolve_mode!r}"
        )
    normalized, _, _ = isolate_invalid_refs(
        [
            item if isinstance(item, CodeRef) else CodeRef.from_pair(item)
            for item in codes
        ],
        caller="effective_code_refs",
    )
    if resolve_mode == "active_only" and all(ref.source != "NDC" for ref in normalized):
        return normalized, None
    resolutions = _resolve_rows(normalized, engine=engine)
    if resolve_mode in ("historical", "active_only"):
        # Historical mode returns the input CodeRef as effective for
        # same-system obsolete codes (e.g. SNOMED->SNOMED where the input
        # IS the historical atom). But for cross-system resolutions like
        # NDC->RXNORM, the input is not an atom of the resolved system at
        # all — using the input NDC as effective while resolved_display
        # carries the RXNORM drug name produces a silent display/code
        # mismatch. Found by QC-119 (DATA_INTEGRITY HIGH): for resolutions
        # where input.source != resolved.source, use the resolved CodeRef
        # as effective so effective and resolved_display stay consistent.
        #
        # EV04-QA-02 (HIGH): active_only only reaches this branch when the
        # batch contains an NDC ref (otherwise the fast path above
        # returned early). The NDC exception must be PER-CODE, not
        # batch-global: same-source refs keep the input so their answer is
        # the active-only lookup of the INPUT code (None for obsolete)
        # regardless of what other codes share the batch.
        effective = [
            resolution.input
            if (resolution.resolved is None or resolution.input.source == resolution.resolved.source)
            else resolution.resolved
            for resolution in resolutions
        ]
        return effective, resolutions
    effective = [
        resolution.resolved if resolution.is_resolved and resolution.resolved else resolution.input
        for resolution in resolutions
    ]
    return effective, resolutions


def _active_resolution(ref: CodeRef, info) -> CodeResolution:
    return CodeResolution(
        input=ref,
        resolved=ref,
        status="active",
        match_type="active_exact",
        input_display=info.name,
        resolved_display=info.name,
        input_cui=info.cui,
        resolved_cui=info.cui,
        input_aui=info.aui,
        resolved_aui=info.aui,
        # EV5678-2: the engine's active row carries both (EV1502-1); the
        # fast path answered the same code without them.
        input_tty=info.tty,
        resolved_tty=info.tty,
        input_suppress=info.suppress,
        resolved_suppress=info.suppress,
        matched_via=Provenance.from_steps(
            "active_exact",
            [
                ProvenanceStep(op="input", source=ref.source, code=ref.code),
                ProvenanceStep(
                    op="active_atom",
                    source=ref.source,
                    code=ref.code,
                    cui=info.cui,
                    aui=info.aui,
                    tty=info.tty,
                    name=info.name,
                ),
            ],
        ),
    )
