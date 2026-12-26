"""Helpers for turning schema verification output into report metadata."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import duckdb

_UNKNOWN_DB_ROLE_VALUES = {"", "unknown", "none", "null"}

logger = logging.getLogger(__name__)


def _known_value(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in _UNKNOWN_DB_ROLE_VALUES:
        return None
    return text


def missing_prepared_tables(schema_report: Mapping[str, Any]) -> list[str]:
    """Return sorted required prepared tables missing from a verification report."""
    prepared_tables = schema_report.get("prepared_tables")
    if not isinstance(prepared_tables, Mapping):
        return []
    missing: list[str] = []
    for table_name, table_info in prepared_tables.items():
        if isinstance(table_info, Mapping) and not table_info.get("exists"):
            missing.append(str(table_name))
    return sorted(missing)


def report_db_role_metadata(
    explicit_db_role: str | None,
    schema_report: Mapping[str, Any],
) -> dict[str, str]:
    """Resolve report DB role from CLI metadata, then manifest provenance.

    Explicit report metadata wins. If the caller passes an ambiguous value such
    as ``unknown``, a manifest ``db_role`` from schema verification is used
    instead. Reports can then include ``db_role_source`` to make ambiguity
    reviewable.
    """
    explicit = _known_value(explicit_db_role)
    if explicit:
        return {"db_role": explicit, "db_role_source": "argument"}

    manifest = _known_value(
        schema_report.get("db_role") or schema_report.get("manifest_db_role")
    )
    if manifest:
        return {"db_role": manifest, "db_role_source": "manifest"}

    return {"db_role": "unknown", "db_role_source": "unknown"}


def schema_report_metadata(schema_report: Mapping[str, Any]) -> dict[str, Any]:
    """Extract stable report fields from ``verify_mt4ds_schema`` output."""
    return {
        "umls_release": schema_report.get("umls_release"),
        "prepared_schema_version": schema_report.get("prepared_schema_version"),
        "patient_friendly_policy_version": schema_report.get(
            "patient_friendly_policy_version"
        ),
        "manifest_db_role": schema_report.get("db_role"),
        "source_archive": schema_report.get("source_archive"),
        "prepared_tables": schema_report.get("prepared_tables") or {},
        "missing_prepared_tables": missing_prepared_tables(schema_report),
        "schema_errors": list(schema_report.get("errors") or []),
    }


def empty_schema_report_metadata() -> dict[str, Any]:
    """Return report metadata used when schema verification cannot run."""
    return schema_report_metadata({})


def terminology_snapshot(engine: Any) -> dict[str, Any]:
    """Identity of the terminology snapshot ``engine`` is actually serving.

    MT35-R03: the enrichment contract's release stamp must not be a
    detached environment label. The probe reads the engine's prepared
    schema manifest (one row, through
    ``prepared.read_release_manifest``) and compares the configured
    release label with the manifest's ``terminology_release`` — the
    terminology release the prepared tables were built under, the only
    manifest value of the same kind as the label. The manifest's
    ``umls_release`` (a UMLS release such as ``2026AB``) is reported as
    ``umls_release`` and never compared with the label.

    A database without the stamp — the slim ``lookup.duckdb``, or one
    prepared before the stamp existed — answers ``unverified``:
    explicit, not silent, and not a mismatch.

    A ``duckdb.Error`` from the probe is logged at WARNING and NOT
    memoized: the result is ``unverified`` for that call and the next
    call probes again. A programming error propagates.

    A successful read is memoized on the engine object (a read-only
    connection's manifest cannot change under it); the release label is
    recomputed on every call (RR-1).

    Returns ``{release_label, manifest_release, umls_release,
    verification}`` where ``manifest_release`` is the manifest's
    terminology release and verification is ``manifest_verified`` /
    ``manifest_mismatch`` / ``unverified``.
    """
    from medterm4ds.core.terminology import release as terminology_release

    label = terminology_release()
    manifest = getattr(engine, "_enrichment_release_manifest", None)
    if manifest is None:
        con = getattr(engine, "con", None)
        if con is None:
            # Engines without a local connection (e.g. the remote HTTP
            # engine) have no manifest to verify — clean unverified, no
            # warning spam per call (RR-2).
            manifest = {}
        else:
            from medterm4ds.engines.duckdb.prepared import (
                read_release_manifest,
            )

            try:
                manifest = read_release_manifest(con)
            except duckdb.Error as exc:
                logger.warning(
                    "terminology_snapshot: manifest identity probe failed "
                    "(%s); release stamp stays %r and is not memoized", exc, label,
                )
        if manifest is not None:
            try:
                engine._enrichment_release_manifest = manifest  # noqa: B010
            except (AttributeError, TypeError):  # pragma: no cover - exotic engines
                pass
    manifest_release = manifest.get("terminology_release") if manifest else None
    if manifest_release is None:
        verification = "unverified"
    elif manifest_release == label:
        verification = "manifest_verified"
    else:
        verification = "manifest_mismatch"
    return {
        "release_label": label,
        "manifest_release": manifest_release,
        "umls_release": manifest.get("umls_release") if manifest else None,
        "verification": verification,
    }
