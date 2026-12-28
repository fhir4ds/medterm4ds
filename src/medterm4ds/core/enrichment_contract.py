"""Versioned terminology-enrichment contract (AMUX-315, design §5.2).

Shared by medterm4ds (producer) and fhir4ds (consumer). This module is
pure data: models, the schema version, and a JSON-Schema description of
the wire shape. No I/O, no engine access — every clinical answer is
produced by :mod:`medterm4ds.services.enrichment` on top of the existing
lookup / mapping / resolution services.

Contract shape (v1):

- Input tuple: ``system`` (UMLS SAB or FHIR canonical URI), ``code``,
  optional ``declared_source_version`` and ``service_date`` (both are
  recorded on the result, never served and never substituted — the engine
  is single-snapshot), optional ``context``.
- Output per tuple: an explicit ``outcome`` class, the lookup atom info,
  the canonical display, the mapping ``targets`` (each with relationship,
  FHIR R4 equivalence and full provenance), the ``terminology_release``
  under which the answer was produced, and machine-readable ``findings``.

A declared code-system version (``"2024-ICD-10-CM"``) names a version of
ONE vocabulary; ``terminology_release`` names a medterm4ds terminology
release. The two are different kinds of id and the served snapshot
carries no per-vocabulary version to compare a declaration with, so a
declaration is NOT compared and raises no finding: it rides on
``result.input`` for the consumer, who knows the vocabulary's versions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

#: Contract version. Bump on any wire-shape change; consumers pin it.
ENRICHMENT_CONTRACT_VERSION = "1.0.0"

# Outcome classes (design §5.2). Plain strings on the wire; the closed
# set is pinned by ENRICHMENT_OUTCOMES and validated load-time by the
# service and by the schema below.
OUTCOME_AUTO_ENRICHED = "auto_enriched"
OUTCOME_CANDIDATE = "candidate"
OUTCOME_VALIDATED = "validated"
OUTCOME_UNRESOLVED = "unresolved"
OUTCOME_AMBIGUOUS = "ambiguous"
OUTCOME_INVALID_CODE = "invalid_code"
OUTCOME_INACTIVE = "inactive"

ENRICHMENT_OUTCOMES = frozenset(
    {
        OUTCOME_AUTO_ENRICHED,
        OUTCOME_CANDIDATE,
        OUTCOME_VALIDATED,
        OUTCOME_UNRESOLVED,
        OUTCOME_AMBIGUOUS,
        OUTCOME_INVALID_CODE,
        OUTCOME_INACTIVE,
    }
)

# Machine-readable finding codes carried on EnrichmentResult.findings.
# Every code here is produced by services.enrichment; the automatic target
# cap (EnrichmentPolicy.automatic_max_targets) is not a finding — it
# downgrades the outcome to ``candidate``.
FINDING_NO_TARGETS = "no_mapping_targets"
FINDING_CODE_REPLACED = "code_replaced"
FINDING_RELEASE_LABEL_MISMATCH = "release_label_mismatch"

#: Verification status of the terminology release stamp (MT35-R03).
#: ``manifest_verified`` — the engine's manifest release equals the stamp;
#: ``manifest_mismatch`` — the manifest names a different release;
#: ``unverified`` — no manifest identity available (e.g. slim DB).
RELEASE_VERIFICATION_VALUES = frozenset(
    {"manifest_verified", "manifest_mismatch", "unverified"}
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class EnrichmentInput:
    """One coding to validate / normalize (design §5.2 input tuple)."""

    system: str
    code: str
    declared_source_version: str | None = None
    service_date: str | None = None
    context: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.system, str) or not self.system.strip():
            raise ValueError("EnrichmentInput.system must be a non-empty string")
        if not isinstance(self.code, str) or not self.code.strip():
            raise ValueError("EnrichmentInput.code must be a non-empty string")
        if self.service_date is not None and not _DATE_RE.match(self.service_date):
            raise ValueError(
                "EnrichmentInput.service_date must be YYYY-MM-DD, "
                f"got {self.service_date!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "system": self.system,
            "code": self.code,
            "declared_source_version": self.declared_source_version,
            "service_date": self.service_date,
            "context": self.context,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EnrichmentInput:
        return cls(
            system=data["system"],
            code=data["code"],
            declared_source_version=data.get("declared_source_version"),
            service_date=data.get("service_date"),
            context=data.get("context"),
        )


@dataclass(frozen=True)
class EnrichmentTarget:
    """One proposed normalized coding with its evidence (design §5.2)."""

    source: str                      # normalized UMLS SAB of the target
    code: str
    display: str | None
    system_uri: str | None           # FHIR canonical URI when known
    relationship: str                # engine vocabulary (e.g. 'equivalent')
    fhir_equivalence: str            # FHIR R4 ConceptMapEquivalence
    match_type: str | None
    provenance: dict[str, Any] | None  # Provenance.to_dict() — the evidence

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "code": self.code,
            "display": self.display,
            "system_uri": self.system_uri,
            "relationship": self.relationship,
            "fhir_equivalence": self.fhir_equivalence,
            "match_type": self.match_type,
            "provenance": self.provenance,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EnrichmentTarget:
        return cls(
            source=data["source"],
            code=data["code"],
            display=data.get("display"),
            system_uri=data.get("system_uri"),
            relationship=data["relationship"],
            fhir_equivalence=data["fhir_equivalence"],
            match_type=data.get("match_type"),
            provenance=data.get("provenance"),
        )


@dataclass(frozen=True)
class EnrichmentResult:
    """The contract answer for one EnrichmentInput (design §5.2 output).

    ``input`` is ``None`` exactly when the raw entry could not be
    constructed into a validated :class:`EnrichmentInput` (MT35-R02):
    the outcome is then ``invalid_code`` and ``invalid_reason`` carries
    the constructor diagnostic, so one malformed coding never aborts a
    batch. ``to_dict`` / ``from_dict`` round-trip that shape (the wire
    carries ``"input": null``). ``release_verification`` states whether the release stamp was
    confirmed against the engine's manifest (MT35-R03).
    """

    input: EnrichmentInput | None
    outcome: str
    lookup: dict[str, Any] | None    # CodeInfo.to_dict(), None when not found
    canonical_display: str | None
    targets: tuple[EnrichmentTarget, ...] = ()
    terminology_release: str = ""
    contract_version: str = ENRICHMENT_CONTRACT_VERSION
    findings: tuple[str, ...] = ()
    policy_digest: str = ""
    invalid_reason: str | None = None
    release_verification: str = "unverified"

    def __post_init__(self) -> None:
        if self.outcome not in ENRICHMENT_OUTCOMES:
            raise ValueError(
                f"outcome must be one of {sorted(ENRICHMENT_OUTCOMES)!r}, "
                f"got {self.outcome!r}"
            )
        # Invariant 1 (design §7): every result carries both identifiers.
        if not self.terminology_release:
            raise ValueError("EnrichmentResult.terminology_release must not be empty")
        if not self.contract_version:
            raise ValueError("EnrichmentResult.contract_version must not be empty")
        if self.release_verification not in RELEASE_VERIFICATION_VALUES:
            raise ValueError(
                "release_verification must be one of "
                f"{sorted(RELEASE_VERIFICATION_VALUES)!r}, "
                f"got {self.release_verification!r}"
            )
        if self.input is None:
            if self.outcome != OUTCOME_INVALID_CODE or not (
                self.invalid_reason and self.invalid_reason.strip()
            ):
                raise ValueError(
                    "input may only be None for invalid_code results with a "
                    "non-empty invalid_reason"
                )
        elif self.invalid_reason is not None and self.outcome != OUTCOME_INVALID_CODE:
            raise ValueError(
                "invalid_reason is only valid for invalid_code results"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "input": self.input.to_dict() if self.input is not None else None,
            "outcome": self.outcome,
            "lookup": self.lookup,
            "canonical_display": self.canonical_display,
            "targets": [t.to_dict() for t in self.targets],
            "terminology_release": self.terminology_release,
            "contract_version": self.contract_version,
            "findings": list(self.findings),
            "policy_digest": self.policy_digest,
            "invalid_reason": self.invalid_reason,
            "release_verification": self.release_verification,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EnrichmentResult:
        input_data = data["input"]
        return cls(
            input=(
                EnrichmentInput.from_dict(input_data)
                if input_data is not None
                else None
            ),
            outcome=data["outcome"],
            lookup=data.get("lookup"),
            canonical_display=data.get("canonical_display"),
            targets=tuple(
                EnrichmentTarget.from_dict(t) for t in data.get("targets", ())
            ),
            terminology_release=data["terminology_release"],
            contract_version=data["contract_version"],
            findings=tuple(data.get("findings", ())),
            policy_digest=data.get("policy_digest", ""),
            invalid_reason=data.get("invalid_reason"),
            release_verification=data.get("release_verification", "unverified"),
        )


def enrichment_contract_json_schema() -> dict[str, Any]:
    """JSON Schema (draft 2020-12) of the v1 result wire shape.

    fhir4ds validates consumed payloads against this schema at its
    boundary; medterm4ds's own tests assert the produced dicts validate.
    """
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "medterm4ds enrichment contract v1",
        "type": "object",
        "required": [
            "input",
            "outcome",
            "lookup",
            "canonical_display",
            "targets",
            "terminology_release",
            "contract_version",
            "findings",
        ],
        "properties": {
            "input": {
                "type": ["object", "null"],
                "required": ["system", "code"],
                "properties": {
                    "system": {"type": "string", "minLength": 1},
                    "code": {"type": "string", "minLength": 1},
                    "declared_source_version": {"type": ["string", "null"]},
                    "service_date": {
                        "type": ["string", "null"],
                        "pattern": r"^\d{4}-\d{2}-\d{2}$",
                    },
                    "context": {"type": ["string", "null"]},
                },
            },
            "outcome": {
                "type": "string",
                "enum": sorted(ENRICHMENT_OUTCOMES),
            },
            "lookup": {
                "type": ["object", "null"],
                "properties": {
                    "code": {"type": "string"},
                    "name": {"type": ["string", "null"]},
                    "cui": {"type": ["string", "null"]},
                    "suppress": {"type": ["string", "null"]},
                },
            },
            "canonical_display": {"type": ["string", "null"]},
            "targets": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": [
                        "source",
                        "code",
                        "relationship",
                        "fhir_equivalence",
                    ],
                    "properties": {
                        "source": {"type": "string"},
                        "code": {"type": "string"},
                        "display": {"type": ["string", "null"]},
                        "system_uri": {"type": ["string", "null"]},
                        "relationship": {"type": "string"},
                        "fhir_equivalence": {"type": "string"},
                        "match_type": {"type": ["string", "null"]},
                        "provenance": {"type": ["object", "null"]},
                    },
                },
            },
            "terminology_release": {"type": "string", "minLength": 1},
            "contract_version": {"type": "string", "minLength": 1},
            "findings": {"type": "array", "items": {"type": "string"}},
            "policy_digest": {"type": "string"},
            "invalid_reason": {"type": ["string", "null"]},
            "release_verification": {
                "type": "string",
                "enum": sorted(RELEASE_VERIFICATION_VALUES),
            },
        },
    }
