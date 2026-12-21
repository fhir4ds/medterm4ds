"""Terminology enrichment service (AMUX-315, design §5.1–§5.3, §5.6).

Composes the existing lookup / resolution / mapping services into the
versioned enrichment contract (``core.enrichment_contract``). This module
performs **no SQL of its own** — every clinical answer comes from the
audited service paths (design invariant 7):

* :func:`medterm4ds.services.resolution.resolve_codes` — NDC→RxNorm,
  historical/ambiguous/replaced/not-found statuses, resolution provenance;
* :func:`medterm4ds.services.lookup.get_code_infos` — validation,
  canonical display, SUPPRESS;
* :func:`medterm4ds.services.mapping.get_code_mappings` — cross-vocabulary
  targets with relationship + provenance;
* :func:`medterm4ds.services.schema_reporting.terminology_snapshot` —
  the release stamp, verified against the engine's manifest (MT35-R03).

Policy is data, not code (design §5.3): a catalogue of
:class:`CatalogueEntry` rows plus a small :class:`EnrichmentPolicy`
decide what is automatic. Joel's open strategy decision #7 amends the
DEFAULT_CATALOGUE via config, not via code changes.

Batch identity (MT35-R01): the *clinical* answer is computed once per
unique :class:`CodeRef` (system + code) — repeated occurrences and
different declared versions share it. Per-occurrence identity (declared
version, service date, context) is bound onto the shared answer, and the
declared-version finding is evaluated per occurrence. Mapping targets
are deduplicated by target identity + relationship before the automatic
cap is applied.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from medterm4ds.core.enrichment_contract import (
    ENRICHMENT_CONTRACT_VERSION,
    FINDING_CODE_REPLACED,
    FINDING_NO_TARGETS,
    FINDING_RELEASE_LABEL_MISMATCH,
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
from medterm4ds.engines.fhir import fhir_uri_to_system, system_to_fhir_uri
from medterm4ds.engines.fhir.equivalence import fhir_equivalence
from medterm4ds.services.lookup import get_code_infos
from medterm4ds.services.mapping import get_code_mappings
from medterm4ds.services.resolution import ALLOWED_RESOLVE_MODES, resolve_codes
from medterm4ds.services.schema_reporting import terminology_snapshot

logger = logging.getLogger(__name__)

#: Entry modes (design §5.3).
MODE_AUTOMATIC = "automatic"
MODE_CANDIDATES_ONLY = "candidates_only"

#: Resolution statuses that make an NDC→RxNorm resolution usable as a
#: target proposal. ``ambiguous``/``historical``/``replaced`` are excluded
#: by the outcome precedence before targets are ever considered.
_NDC_RESOLUTION_STATUSES = frozenset({"active", "ndc_resolved"})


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "mode": self.mode,
            "automatic_relationships": sorted(self.automatic_relationships),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CatalogueEntry:
        """Strict parser (F123-R06, producer side): unknown keys rejected."""
        if not isinstance(data, dict):
            raise TypeError(
                f"catalogue entry must be a dict, got {type(data).__name__}"
            )
        known = {"source", "target", "mode", "automatic_relationships"}
        unknown = set(data) - known
        if unknown:
            raise ValueError(
                f"unknown catalogue entry fields: {sorted(unknown)}; "
                f"expected one of {sorted(known)}"
            )
        if "source" not in data:
            raise ValueError("catalogue entry requires 'source'")
        rels = data.get("automatic_relationships")
        if rels is not None:
            if not isinstance(rels, Sequence) or isinstance(rels, (str, bytes)):
                raise TypeError(
                    "automatic_relationships must be a sequence of strings"
                )
            bad = [r for r in rels if not isinstance(r, str) or not r.strip()]
            if bad:
                raise TypeError(
                    "automatic_relationships entries must be non-empty "
                    f"strings, got {bad!r}"
                )
            rels = frozenset(rels)
            if not rels:
                raise ValueError(
                    "automatic_relationships must not be empty — use mode "
                    f"{MODE_CANDIDATES_ONLY!r} to disable automatic enrichment"
                )
        return cls(
            source=data["source"],
            target=data.get("target"),
            mode=data.get("mode", MODE_AUTOMATIC),
            automatic_relationships=frozenset({"equivalent"})
            if rels is None
            else rels,
        )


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

_POLICY_FIELDS = frozenset(
    {"catalogue", "automatic_max_targets", "resolve_mode"}
)


@dataclass(frozen=True)
class EnrichmentPolicy:
    """Configuration of one enrichment run (opt-in, reproducible).

    Reproducibility: :meth:`digest` hashes the canonical JSON of the
    catalogue + knobs, and the digest rides on every result
    (``policy_digest``) so a before/after diff can attribute changes.

    :meth:`from_dict` is the strict parser (F123-R06): unknown fields are
    rejected so a misspelled safety knob can never silently fall back to
    automatic-enrichment defaults.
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
        if self.resolve_mode not in ALLOWED_RESOLVE_MODES:
            raise ValueError(
                f"resolve_mode must be one of {sorted(ALLOWED_RESOLVE_MODES)!r}, "
                f"got {self.resolve_mode!r}"
            )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EnrichmentPolicy:
        """Strict parser (F123-R06): unknown or malformed keys rejected."""
        if not isinstance(data, dict):
            raise TypeError(f"policy must be a dict, got {type(data).__name__}")
        unknown = set(data) - _POLICY_FIELDS
        if unknown:
            raise ValueError(
                f"unknown policy fields: {sorted(unknown)}; expected one of "
                f"{sorted(_POLICY_FIELDS)}"
            )
        catalogue = data.get("catalogue")
        if catalogue is not None:
            if not isinstance(catalogue, Sequence) or isinstance(
                catalogue, (str, bytes)
            ):
                raise TypeError("catalogue must be a sequence of entry dicts")
            entries = [CatalogueEntry.from_dict(e) for e in catalogue]
            # Duplicate/conflicting (source, target) pairs are a policy bug.
            seen: dict[tuple[str, str | None], CatalogueEntry] = {}
            for entry in entries:
                key = (entry.source, entry.target)
                if key in seen:
                    raise ValueError(
                        f"duplicate catalogue entry for {key!r}"
                    )
                seen[key] = entry
            catalogue = tuple(entries)
        return cls(
            catalogue=DEFAULT_CATALOGUE if catalogue is None else catalogue,
            automatic_max_targets=data.get("automatic_max_targets", 1),
            resolve_mode=data.get("resolve_mode", "historical"),
        )

    def entries_for_source(self, source: str) -> tuple[CatalogueEntry, ...]:
        return tuple(e for e in self.catalogue if e.source == source)

    def digest(self) -> str:
        payload = {
            "contract_version": ENRICHMENT_CONTRACT_VERSION,
            "automatic_max_targets": self.automatic_max_targets,
            "resolve_mode": self.resolve_mode,
            "catalogue": [e.to_dict() for e in self.catalogue],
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


def _parse_input(
    raw: EnrichmentInput | dict[str, Any],
) -> tuple[EnrichmentInput | None, str | None]:
    """Best-effort raw parse for batch isolation (MT35-R02).

    Pre-validated :class:`EnrichmentInput` instances pass through; raw
    dicts that fail construction become ``(None, reason)`` so one
    malformed coding yields an ``invalid_code`` result instead of
    aborting the batch.
    """
    if isinstance(raw, EnrichmentInput):
        return raw, None
    if not isinstance(raw, dict):
        return None, (
            f"input entry must be a dict or EnrichmentInput, "
            f"got {type(raw).__name__}"
        )
    try:
        return EnrichmentInput.from_dict(raw), None
    except (KeyError, TypeError, ValueError) as exc:
        return None, str(exc)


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


def _dedupe_targets(targets: list[EnrichmentTarget]) -> list[EnrichmentTarget]:
    """Drop duplicate proposals by (source, code, relationship) — MT35-R01.

    Duplicate input occurrences must not double-count against the
    automatic cap; distinct relationships to the same target stay.
    """
    seen: set[tuple[str, str, str]] = set()
    out: list[EnrichmentTarget] = []
    for t in targets:
        key = (t.source, t.code, t.relationship)
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


@dataclass(frozen=True)
class _ClinicalAnswer:
    """Version-independent clinical answer for one unique CodeRef."""

    outcome: str
    lookup: dict[str, Any] | None
    canonical_display: str | None
    targets: tuple[EnrichmentTarget, ...]
    findings: tuple[str, ...]


def enrich_codes(
    inputs: Sequence[EnrichmentInput | dict[str, Any]],
    engine: Any,
    *,
    policy: EnrichmentPolicy | None = None,
) -> list[EnrichmentResult]:
    """Validate and normalize a batch of codings (design §5.2, §5.6).

    Batch semantics (MT35-R01/R02):

    * per-input outcome isolation — a malformed raw entry yields an
      ``invalid_code`` result (with ``invalid_reason``), never a
      whole-batch exception;
    * the clinical answer is computed once per unique
      ``(system, code)``; repeated occurrences and differently-versioned
      declarations of the same coding share it, each occurrence carrying
      its own input, context and declared-version finding;
    * mapping targets are deduplicated by target identity before the
      automatic cap, so repetition never fabricates ambiguity.

    The function is stateless: a repeated run returns equal results.
    """
    pol = policy if policy is not None else EnrichmentPolicy()
    snapshot = terminology_snapshot(engine)
    release = snapshot["release_label"]
    digest = pol.digest()
    snapshot_findings: tuple[str, ...] = (
        (FINDING_RELEASE_LABEL_MISMATCH,)
        if snapshot["verification"] == "manifest_mismatch"
        else ()
    )

    results: list[EnrichmentResult | None] = []
    pending: list[tuple[EnrichmentInput, CodeRef]] = []
    for raw in inputs:
        inp, reason = _parse_input(raw)
        if inp is None:
            results.append(
                EnrichmentResult(
                    input=None,
                    outcome=OUTCOME_INVALID_CODE,
                    lookup=None,
                    canonical_display=None,
                    terminology_release=release,
                    findings=snapshot_findings,
                    policy_digest=digest,
                    invalid_reason=reason,
                    release_verification=snapshot["verification"],
                )
            )
            logger.warning("Enrichment invalid input: %s (%r)", reason, raw)
            continue
        sab = _resolve_system(inp.system)
        if sab is None:
            results.append(
                EnrichmentResult(
                    input=inp,
                    outcome=OUTCOME_INVALID_CODE,
                    lookup=None,
                    canonical_display=None,
                    terminology_release=release,
                    findings=snapshot_findings,
                    policy_digest=digest,
                    invalid_reason=f"unknown system {inp.system!r}",
                    release_verification=snapshot["verification"],
                )
            )
            logger.warning("Enrichment invalid input (unknown system): %r", inp)
            continue
        results.append(None)  # placeholder, filled from clinical answers
        pending.append((inp, CodeRef(source=sab, code=inp.code)))

    # One clinical answer per unique CodeRef (MT35-R01).
    unique_refs = list(dict.fromkeys(ref for _, ref in pending))
    answers = _clinical_answers(unique_refs, engine, pol)

    # Bind the shared clinical answer onto each occurrence, evaluating
    # the per-occurrence declared-version finding (MT35-R01).
    out: list[EnrichmentResult] = []
    pending_iter = iter(pending)
    for slot in results:
        occurrence = next(pending_iter, None) if slot is None else None
        if occurrence is None:
            assert slot is not None  # invalid entries are already built
            out.append(slot)
            continue
        inp, ref = occurrence
        base = answers[ref]
        findings = tuple(f for f in base.findings if f != FINDING_VERSION_MISMATCH)
        if (
            inp.declared_source_version is not None
            and inp.declared_source_version != release
        ):
            findings = (FINDING_VERSION_MISMATCH,) + findings
        out.append(
            EnrichmentResult(
                input=inp,
                outcome=base.outcome,
                lookup=base.lookup,
                canonical_display=base.canonical_display,
                targets=base.targets,
                terminology_release=release,
                findings=findings + snapshot_findings,
                policy_digest=digest,
                release_verification=snapshot["verification"],
            )
        )
    return out


def _clinical_answers(
    refs: list[CodeRef],
    engine: Any,
    pol: EnrichmentPolicy,
) -> dict[CodeRef, _ClinicalAnswer]:
    """Batched clinical evaluation of the unique code refs."""
    resolutions = dict(
        zip(
            refs,
            resolve_codes(refs, engine, resolve_mode=pol.resolve_mode),
            strict=True,
        )
    )
    infos = dict(
        zip(
            refs,
            get_code_infos(refs, engine, resolve_mode=pol.resolve_mode),
            strict=True,
        )
    )

    # One batched mapping call per (source SAB, target SAB) catalogue
    # pair, over the UNIQUE refs; results deduplicated by target identity
    # (MT35-R01: repetition must not double-count proposals).
    pair_refs: dict[tuple[str, str], list[CodeRef]] = {}
    for ref in refs:
        for entry in pol.entries_for_source(ref.source):
            if entry.target is not None and entry.target != ref.source:
                pair_refs.setdefault((ref.source, entry.target), []).append(ref)
    mappings_by_ref: dict[CodeRef, list[CodeMapping]] = {}
    for (_src, tgt), prefs in pair_refs.items():
        seen_pairs: set[tuple[CodeRef, str, str, str]] = set()
        for m in get_code_mappings(
            prefs, engine, target_sources=[tgt], resolve_mode=pol.resolve_mode
        ):
            key = (m.source, m.target.source, m.target.code, m.relationship)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            mappings_by_ref.setdefault(m.source, []).append(m)

    answers: dict[CodeRef, _ClinicalAnswer] = {}
    for ref in refs:
        answers[ref] = _evaluate(
            ref,
            resolutions.get(ref),
            infos.get(ref),
            mappings_by_ref.get(ref, []),
            pol,
        )
    return answers


def _evaluate(
    ref: CodeRef,
    resolution: CodeResolution | None,
    info: CodeInfo | None,
    mappings: list[CodeMapping],
    pol: EnrichmentPolicy,
) -> _ClinicalAnswer:
    findings: list[str] = []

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
        targets = tuple(
            _dedupe_targets(_collect_targets(ref, resolution, mappings, pol))
        )
        if targets and _is_automatic(ref.source, targets, pol):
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

    return _ClinicalAnswer(
        outcome=outcome,
        lookup=_code_info_dict(info),
        canonical_display=info.name if info is not None else None,
        targets=targets,
        findings=tuple(findings),
    )


def _collect_targets(
    ref: CodeRef,
    resolution: CodeResolution | None,
    mappings: list[CodeMapping],
    pol: EnrichmentPolicy,
) -> list[EnrichmentTarget]:
    """Gather proposal targets for every mapping entry of the source."""
    sab = ref.source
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
