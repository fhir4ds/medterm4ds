"""Terminology enrichment service (AMUX-315, design §5.1–§5.3, §5.6).

Composes the existing lookup / resolution / mapping services into the
versioned enrichment contract (``core.enrichment_contract``). This module
performs **no SQL of its own** — every clinical answer comes from the
audited service paths (design invariant 7):

* :func:`medterm4ds.services.resolution.resolve_codes` — NDC→RxNorm,
  historical/ambiguous/not-found statuses, resolution provenance;
* :func:`medterm4ds.services.lookup.get_code_infos` — validation,
  canonical display, SUPPRESS;
* :func:`medterm4ds.services.mapping.get_code_mappings` — cross-vocabulary
  targets with relationship + provenance;
* :func:`medterm4ds.core.terminology.release` — the release stamp.

Policy is data, not code (design §5.3): a catalogue of
:class:`CatalogueEntry` rows plus a small :class:`EnrichmentPolicy`
decide what is automatic. Joel's open strategy decision #7 amends the
DEFAULT_CATALOGUE via config, not via code changes.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from medterm4ds.core.enrichment_contract import (
    ENRICHMENT_CONTRACT_VERSION,
    FINDING_CODE_REPLACED,
    FINDING_NO_TARGETS,
    FINDING_VERSION_MISMATCH,
    OUTCOME_AMBIGUOUS,
    OUTCOME_AUTO_ENRICHED,
    OUTCOME_CANDIDATE,
    OUTCOME_INACTIVE,
    OUTCOME_INVALID_CODE,
    OUTCOME_UNRESOLVED,
    OUTCOME_VALIDATED,
    EnrichmentInput,
    EnrichmentResult,
    EnrichmentTarget,
)
from medterm4ds.core.models import CodeInfo, CodeMapping, CodeRef, CodeResolution
from medterm4ds.core.normalize import normalize_source
from medterm4ds.core.terminology import release as terminology_release
from medterm4ds.engines.fhir import fhir_uri_to_system, system_to_fhir_uri
from medterm4ds.engines.fhir.equivalence import fhir_equivalence
from medterm4ds.services.lookup import get_code_infos
from medterm4ds.services.mapping import get_code_mappings
from medterm4ds.services.resolution import resolve_codes

logger = logging.getLogger(__name__)

#: Entry modes (design §5.3).
MODE_AUTOMATIC = "automatic"
MODE_CANDIDATES_ONLY = "candidates_only"

#: Resolution statuses that make an NDC→RxNorm resolution usable as a
#: target proposal. ``ambiguous`` and ``historical`` are excluded by the
#: outcome precedence before targets are ever considered.
_NDC_RESOLUTION_STATUSES = frozenset({"resolved", "active", "ndc_resolved"})


@dataclass(frozen=True)
class CatalogueEntry:
    """One source→target enrichment rule (policy-as-data, design §5.3).

    ``target=None`` marks a validation-only entry: the source vocabulary
    is validated and displayed, never recoded.
    """

    source: str
    target: str | None
    mode: str = MODE_AUTOMATIC
    #: Relationships eligible for automatic enrichment when mode is
    #: automatic. v0 default: equivalent only (design §5.3).
    automatic_relationships: frozenset[str] = frozenset({"equivalent"})

    def __post_init__(self) -> None:
        if self.mode not in (MODE_AUTOMATIC, MODE_CANDIDATES_ONLY):
            raise ValueError(
                f"CatalogueEntry.mode must be {MODE_AUTOMATIC!r} or "
                f"{MODE_CANDIDATES_ONLY!r}, got {self.mode!r}"
            )
        object.__setattr__(self, "source", normalize_source(self.source))
        if self.target is not None:
            object.__setattr__(self, "target", normalize_source(self.target))


#: v0 default catalogue (design §5.3; Joel decision #7 amends these
#: defaults — via config, never code).
DEFAULT_CATALOGUE: tuple[CatalogueEntry, ...] = (
    CatalogueEntry(source="NDC", target="RXNORM", mode=MODE_AUTOMATIC),
    CatalogueEntry(source="ICD10CM", target="SNOMEDCT_US", mode=MODE_AUTOMATIC),
    # Validation-only entries: claims vocabularies get validation +
    # display, never a new coding.
    CatalogueEntry(source="ICD10CM", target=None),
    CatalogueEntry(source="ICD10PCS", target=None),
    CatalogueEntry(source="CPT", target=None),
    CatalogueEntry(source="HCPCS", target=None),
    CatalogueEntry(source="NDC", target=None),
    CatalogueEntry(source="SNOMEDCT_US", target=None),
    CatalogueEntry(source="RXNORM", target=None),
)


@dataclass(frozen=True)
class EnrichmentPolicy:
    """Configuration of one enrichment run (opt-in, reproducible).

    Reproducibility: :meth:`digest` hashes the canonical JSON of the
    catalogue + knobs, and the digest rides on every result
    (``policy_digest``) so a before/after diff can attribute changes.
    """

    catalogue: tuple[CatalogueEntry, ...] = DEFAULT_CATALOGUE
    #: Maximum number of proposal targets an automatic outcome allows.
    automatic_max_targets: int = 1
    #: resolve_mode forwarded to the underlying services.
    resolve_mode: str = "historical"

    def __post_init__(self) -> None:
        if (
            not isinstance(self.automatic_max_targets, int)
            or isinstance(self.automatic_max_targets, bool)
            or self.automatic_max_targets < 1
        ):
            raise ValueError("automatic_max_targets must be a positive int")
        if not self.catalogue:
            raise ValueError("catalogue must not be empty")

    def entries_for_source(self, source: str) -> tuple[CatalogueEntry, ...]:
        return tuple(e for e in self.catalogue if e.source == source)

    def digest(self) -> str:
        payload = {
            "contract_version": ENRICHMENT_CONTRACT_VERSION,
            "automatic_max_targets": self.automatic_max_targets,
            "resolve_mode": self.resolve_mode,
            "catalogue": [
                {
                    "source": e.source,
                    "target": e.target,
                    "mode": e.mode,
                    "automatic_relationships": sorted(e.automatic_relationships),
                }
                for e in self.catalogue
            ],
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode("utf-8")
        ).hexdigest()


def _resolve_system(system: str) -> str | None:
    """Accept a UMLS SAB or a FHIR canonical/alias URI; SAB else None."""
    source = fhir_uri_to_system(system)
    if source is not None:
        return source
    # Not a known URI. A bare SAB is valid; anything URI-shaped is not
    # (validate_source_sab's documented doctrine rejects URI forms with
    # the SAB diagnostic).
    if "://" in system or system.startswith("urn:"):
        return None
    try:
        return normalize_source(system)
    except ValueError:
        return None


def _code_info_dict(info: CodeInfo | None) -> dict[str, Any] | None:
    if info is None:
        return None
    return info.to_dict()


def _target_from_mapping(m: CodeMapping) -> EnrichmentTarget:
    return EnrichmentTarget(
        source=m.target.source,
        code=m.target.code,
        display=m.target_display,
        system_uri=system_to_fhir_uri(m.target.source),
        relationship=m.relationship,
        fhir_equivalence=fhir_equivalence(m.relationship),
        match_type=m.match_type,
        provenance=m.matched_via.to_dict() if m.matched_via else None,
    )


def _target_from_resolution(r: CodeResolution) -> EnrichmentTarget:
    # The NDC→RxNorm pair IS the resolution (design §5.3): evidence is
    # the resolution provenance, relationship is equivalent by contract.
    return EnrichmentTarget(
        source=r.resolved.source,
        code=r.resolved.code,
        display=r.resolved_display,
        system_uri=system_to_fhir_uri(r.resolved.source),
        relationship="equivalent",
        fhir_equivalence=fhir_equivalence("equivalent"),
        match_type=r.match_type,
        provenance=r.matched_via.to_dict() if r.matched_via else None,
    )


def enrich_codes(
    inputs: Sequence[EnrichmentInput | dict[str, Any]],
    engine: Any,
    *,
    policy: EnrichmentPolicy | None = None,
) -> list[EnrichmentResult]:
    """Validate and normalize a batch of codings (design §5.2, §5.6).

    Batch semantics mirror ``get_code_infos``: per-input outcome
    isolation — one malformed input yields an ``invalid_code`` result,
    never a whole-batch exception. Distinct ``(system, code,
    declared_source_version)`` tuples are computed once and replicated
    (version-aware reuse, design §5.6); the function is stateless, so a
    repeated run returns equal results (idempotent).
    """
    pol = policy if policy is not None else EnrichmentPolicy()
    normalized_inputs = [
        i if isinstance(i, EnrichmentInput) else EnrichmentInput.from_dict(i)
        for i in inputs
    ]
    release = terminology_release()
    digest = pol.digest()

    # Dedup (design §5.6): each distinct tuple is computed exactly once.
    # The key keeps the declared version distinct (version-aware reuse);
    # service_date/context differ per occurrence and are re-bound when
    # the cached answer is replicated.
    def _key(inp: EnrichmentInput) -> tuple[str, str, str | None]:
        sab = _resolve_system(inp.system)
        return (sab or inp.system, inp.code, inp.declared_source_version)

    by_key: dict[tuple[str, str, str | None], EnrichmentResult] = {}
    pending: list[tuple[EnrichmentInput, str]] = []
    for inp in normalized_inputs:
        key = _key(inp)
        if key in by_key:
            continue
        sab = _resolve_system(inp.system)
        # invalid_code: unknown/URI-form system. (Empty codes cannot
        # occur here — EnrichmentInput's constructor rejects them.)
        if sab is None:
            by_key[key] = EnrichmentResult(
                input=inp,
                outcome=OUTCOME_INVALID_CODE,
                lookup=None,
                canonical_display=None,
                terminology_release=release,
                findings=(),
                policy_digest=digest,
            )
            logger.warning("Enrichment invalid input (unknown system): %r", inp)
        else:
            pending.append((inp, sab))

    for inp, sab, result in _enrich_distinct(pending, engine, pol, release, digest):
        by_key[(sab, inp.code, inp.declared_source_version)] = result

    # Replicate: every occurrence carries its own input (source codings
    # preserved per-input — design invariant 3) and the shared clinical
    # answer of its distinct tuple.
    return [
        replace(by_key[_key(inp)], input=inp) for inp in normalized_inputs
    ]


def _enrich_distinct(
    pending: list[tuple[EnrichmentInput, str]],
    engine: Any,
    pol: EnrichmentPolicy,
    release: str,
    digest: str,
) -> list[tuple[EnrichmentInput, str, EnrichmentResult]]:
    """Batched evaluation of the distinct, valid (input, SAB) pairs."""
    refs = [CodeRef(source=sab, code=inp.code) for inp, sab in pending]

    resolutions = dict(
        zip(refs, resolve_codes(refs, engine, resolve_mode=pol.resolve_mode), strict=True)
    )
    infos = dict(
        zip(refs, get_code_infos(refs, engine, resolve_mode=pol.resolve_mode), strict=True)
    )

    # One batched mapping call per (source SAB, target SAB) catalogue pair.
    pair_refs: dict[tuple[str, str], list[CodeRef]] = {}
    for (_, sab), ref in zip(pending, refs, strict=True):
        for entry in pol.entries_for_source(sab):
            if entry.target is not None and entry.target != sab:
                pair_refs.setdefault((sab, entry.target), []).append(ref)
    mappings_by_ref: dict[CodeRef, list[CodeMapping]] = {}
    for (_src, tgt), prefs in pair_refs.items():
        for m in get_code_mappings(
            prefs, engine, target_sources=[tgt], resolve_mode=pol.resolve_mode
        ):
            mappings_by_ref.setdefault(m.source, []).append(m)

    out: list[tuple[EnrichmentInput, str, EnrichmentResult]] = []
    for (inp, sab), ref in zip(pending, refs, strict=True):
        out.append(
            (
                inp,
                sab,
                _evaluate(
                    inp,
                    sab,
                    resolutions.get(ref),
                    infos.get(ref),
                    mappings_by_ref.get(ref, []),
                    pol,
                    release,
                    digest,
                ),
            )
        )
    return out


def _evaluate(
    inp: EnrichmentInput,
    sab: str,
    resolution: CodeResolution | None,
    info: CodeInfo | None,
    mappings: list[CodeMapping],
    pol: EnrichmentPolicy,
    release: str,
    digest: str,
) -> EnrichmentResult:
    findings: list[str] = []

    # Declared vs served version: recorded and compared, never served
    # (single-snapshot engine — design §5.2, invariant 4).
    if (
        inp.declared_source_version is not None
        and inp.declared_source_version != release
    ):
        findings.append(FINDING_VERSION_MISMATCH)

    # Outcome precedence (design §5.2/§5.3): ambiguous, inactive and
    # replaced win over everything — nothing unsafe is ever automatic.
    # A replaced code has a current replacement (mrrel replaced_by) but
    # intra-vocabulary replacement is not in the v0 catalogue, so the
    # honest answer is inactive + a code_replaced finding (CR-001).
    if resolution is not None and resolution.status == "ambiguous":
        outcome = OUTCOME_AMBIGUOUS
        targets: tuple[EnrichmentTarget, ...] = ()
    elif resolution is not None and resolution.status in ("historical", "replaced"):
        outcome = OUTCOME_INACTIVE
        targets = ()
        if resolution.status == "replaced":
            findings.append(FINDING_CODE_REPLACED)
    else:
        targets = tuple(_collect_targets(sab, resolution, mappings, pol))
        if targets and _is_automatic(sab, targets, pol):
            outcome = OUTCOME_AUTO_ENRICHED
        elif targets:
            outcome = OUTCOME_CANDIDATE
        elif info is not None:
            # Validation-only path (design §5.3 table): a resolvable,
            # displayed code with no catalogue target is validated —
            # nothing to apply, nothing to review.
            outcome = OUTCOME_VALIDATED
        else:
            outcome = OUTCOME_UNRESOLVED
            findings.append(FINDING_NO_TARGETS)

    return EnrichmentResult(
        input=inp,
        outcome=outcome,
        lookup=_code_info_dict(info),
        canonical_display=info.name if info is not None else None,
        targets=targets,
        terminology_release=release,
        findings=tuple(findings),
        policy_digest=digest,
    )


def _collect_targets(
    sab: str,
    resolution: CodeResolution | None,
    mappings: list[CodeMapping],
    pol: EnrichmentPolicy,
) -> list[EnrichmentTarget]:
    """Gather proposal targets for every mapping entry of the source."""
    targets: list[EnrichmentTarget] = []
    for entry in pol.entries_for_source(sab):
        if entry.target is None:
            continue  # validation-only entry
        if entry.target == sab:
            continue  # never map a vocabulary onto itself
        if sab == "NDC" and entry.target == "RXNORM":
            # NDC→RxNorm is a resolution, not a mapping (design §5.3):
            # the evidence is the resolution provenance.
            if (
                resolution is not None
                and resolution.resolved is not None
                and resolution.resolved.source == "RXNORM"
                and resolution.status in _NDC_RESOLUTION_STATUSES
            ):
                targets.append(_target_from_resolution(resolution))
            continue
        targets.extend(
            _target_from_mapping(m)
            for m in mappings
            if m.target.source == entry.target
        )
    return targets


def _is_automatic(
    sab: str,
    targets: tuple[EnrichmentTarget, ...],
    pol: EnrichmentPolicy,
) -> bool:
    """Design §5.3: equivalent-only, catalogue-gated, capped, never ambiguous.

    Every proposed target must satisfy an automatic-mode entry's allowed
    relationships, and the proposal count must not exceed the policy cap
    (default 1) — multiple proposals always downgrade to candidates.
    """
    if len(targets) > pol.automatic_max_targets:
        return False
    for target in targets:
        entry = next(
            (
                e
                for e in pol.entries_for_source(sab)
                if e.target == target.source and e.mode == MODE_AUTOMATIC
            ),
            None,
        )
        if entry is None or target.relationship not in entry.automatic_relationships:
            return False
    return bool(targets)
