"""OHDSI Athena vocabulary ingestion and concept bridge.

Implements the Athena vocabulary support design note
(docs/plans/athena-vocabulary-support-design.md, approved 2026-10-23):

- :func:`ingest_athena` — load CONCEPT / CONCEPT_ANCESTOR /
  CONCEPT_RELATIONSHIP / VOCABULARY CSVs from an Athena download
  directory into ``athena_*`` tables in an existing UMLS DuckDB
  (same-DB namespaced storage; staging-swap idempotence; provenance
  block in ``athena_meta``).
- :func:`build_concept_map` — the fhir4ds seam: convert the CONCEPT
  table into a FHIR ConceptMap resource (FHIR system+code → OMOP
  concept_id groups per vocabulary).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from medterm4ds.core.normalize import reject_lone_surrogate
from medterm4ds.core.sql import sql_literal
from medterm4ds.services.discovery import (
    MAX_DISCOVERY_LIMIT,
    MIN_SEARCH_QUERY_CHARS,
    _require_int,
    _require_str,
)

# vocabulary_id -> FHIR system URI correspondence. Seeded from the
# omoponfhir OmopCodeableConceptMapping enum (the real-consumer seam
# precedent) with medterm4ds canonical-systems spellings as
# tiebreaker; see the design note §3. The URIs are the canonical ones of
# FHIR R4 (terminology-systems.html): $translate canonicalizes the
# client's system before it looks a vocabulary up, so an alias here
# (the HCPCS OID stood here until 2026-12) could never be matched. ICD-9
# has one FHIR system for its diagnosis and procedure vocabularies; a
# code that both carry resolves to one concept_id (see
# translate_athena_concept). Vocabs WITHOUT a FHIR system (SPL, OSM,
# OMOP Genomic, Type Concept, ...) are excluded unless include_internal.
ATHENA_VOCAB_TO_FHIR: dict[str, str] = {
    "SNOMED": "http://snomed.info/sct",
    "RxNorm": "http://www.nlm.nih.gov/research/umls/rxnorm",
    "RxNorm Extension": "http://www.nlm.nih.gov/research/umls/rxnorm",
    "LOINC": "http://loinc.org",
    "ICD10CM": "http://hl7.org/fhir/sid/icd-10-cm",
    "ICD10PCS": "http://hl7.org/fhir/sid/icd-10-pcs",
    "CPT4": "http://www.ama-assn.org/go/cpt",
    "HCPCS": "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets",
    "ATC": "http://www.whocc.no/atc",
    "NDC": "http://hl7.org/fhir/sid/ndc",
    "CVX": "http://hl7.org/fhir/sid/cvx",
    "ICD9CM": "http://hl7.org/fhir/sid/icd-9-cm",
    "ICD9Proc": "http://hl7.org/fhir/sid/icd-9-cm",
    "ICD10": "http://hl7.org/fhir/sid/icd-10",
}
# RxNorm Extension is a distinct OMOP vocabulary carrying its own
# concept_ids; it maps to the SAME FHIR system as RxNorm but with
# equivalence=relatedto (non-standard source codes).

# AJ1 fix (TS-88): vocabularies whose concept_code IS the native
# coding — code → own-concept_id is an IDENTITY map, not a
# crosswalk. The real download carries no standard_concept='S' rows
# for these (ICD10CM all-NULL; ATC C-hierarchy + NULL leaves), so
# the S-based rule mapped every such row to relatedto and VD
# consumers filtering equivalence=equal silently dropped the entire
# vocabulary. Identity rows are equal regardless of the S flag.
NATIVE_IDENTITY_VOCABS = frozenset({
    "ICD10CM", "ICD10PCS", "ATC", "HCPCS", "NDC", "ICD10", "ICD9CM", "ICD9Proc",
})

# The default vocabulary list of the ingest command and of the FHIR
# ConceptMap builders: every vocabulary the code -> concept_id map serves
# (one list, so a default ingest, a default export and the athena
# $translate cover the same vocabularies). An operator narrows it with
# ``--vocabularies``; the export's default intersects it with what the
# database carries.
DEFAULT_VOCABULARIES: tuple[str, ...] = tuple(ATHENA_VOCAB_TO_FHIR)

# The vocabularies of the code -> concept_id map: every vocabulary that
# has a FHIR system URI, except RxNorm Extension. Its codes are non-standard
# source codes that map to the RxNorm system; the athena $translate leaves
# it out, and the map follows $translate so the two cannot disagree (owner
# ruling 2026-12-02). The ConceptMap RESOURCE of ``build_concept_map`` and
# ``iter_thin_concept_map_rows`` is the other resource under the same url:
# the fhir4ds join source of design note §3, one group per vocabulary with
# display and equivalence per element, RxNorm Extension included. The two
# differ by that vocabulary alone because both read ATHENA_VOCAB_TO_FHIR;
# they are not two exports of one map.
CONCEPT_MAP_VOCABULARIES: tuple[tuple[str, str], ...] = tuple(
    (vocab, uri) for vocab, uri in ATHENA_VOCAB_TO_FHIR.items()
    if vocab != "RxNorm Extension"
)
CONCEPT_MAP_COLUMNS = ("source_system_uri", "source_code", "concept_id")

ATHENA_TABLES = ("concept", "concept_ancestor",
                 "concept_relationship", "vocabulary")

LICENSE_FAMILIES: dict[str, str] = {
    "SNOMED": (
        "SNOMED CT — Apache-2.0 distribution in Athena; USE governed "
        "by the SNOMED Affiliates license (member/non-member terms)"
    ),
    "RxNorm": "NLM RxNorm — permissive with attribution (UMLS license family)",
    "RxNorm Extension": "NLM RxNorm — permissive with attribution (UMLS license family)",
    "LOINC": "Regenstrief LOINC — free use with attribution (see loinc.org/terms)",
    "ICD10CM": "NLM ICD-10-CM — public domain (US)",
    "ICD10PCS": "NLM ICD-10-PCS — public domain (US)",
    "CPT4": "AMA CPT — requires UMLS/CPT agreement EVEN via Athena",
    "HCPCS": "CMS HCPCS — free use (US government work)",
    "ATC": "WHO ATC — free for research/attribution use",
    "NDC": "FDA NDC — public domain",
    "CVX": "CDC CVX — US government work",
    "ICD9CM": "ICD-9-CM — US government work (public domain)",
    "ICD9Proc": "ICD-9 Procedure (Volume 3) — US government work (public domain)",
    "ICD10": "WHO ICD-10 — WHO copyright; check the WHO licence before redistribution",
}


@dataclass(frozen=True)
class AthenaIngestResult:
    row_counts: dict[str, int]
    vocabularies: tuple[str, ...]
    accepted_licenses: bool

    @property
    def total_rows(self) -> int:
        return sum(self.row_counts.values())


def ingest_athena(
    con,
    athena_dir: str | Path,
    *,
    vocabularies: tuple[str, ...] = DEFAULT_VOCABULARIES,
    accept_licenses: bool = False,
    licenses_accepted_at: str | None = None,
) -> AthenaIngestResult:
    """Load Athena CSVs into ``athena_*`` tables (staging swap).

    ``accept_licenses`` must be True (the CLI gates this on
    ``--accept-licenses``; the licensing notice table prints first).
    Raises ``PermissionError`` otherwise — fail loud, never an
    implicit acceptance.
    """
    if not accept_licenses:
        raise PermissionError(
            "Athena ingestion requires --accept-licenses (see the "
            "licensing notice in the design note §5 / the CLI output)."
        )
    athena_dir = Path(athena_dir)
    csv_map = _locate_csvs(athena_dir)
    vocab_filter = set(vocabularies)

    counts: dict[str, int] = {}
    for table in ATHENA_TABLES:
        staging = f"athena_{table}_staging"
        target = f"athena_{table}"
        con.execute(f"DROP TABLE IF EXISTS {staging}")
        src = csv_map[table]
        if table == "concept":
            con.execute(
                f"""
                CREATE TABLE {staging} AS
                SELECT
                    CAST(concept_id AS BIGINT) AS concept_id,
                    concept_name,
                    domain_id,
                    vocabulary_id,
                    concept_class_id,
                    standard_concept,
                    concept_code,
                    CAST(strptime(valid_start_date, '%Y%m%d') AS DATE)
                        AS valid_start_date,
                    CAST(strptime(valid_end_date, '%Y%m%d') AS DATE)
                        AS valid_end_date,
                    NULLIF(invalid_reason, '') AS invalid_reason,
                FROM read_csv(
                    '{src}', header=true, delim='\t',
                    quote='', all_varchar=true)
                WHERE vocabulary_id IN (
                    {', '.join(f"'{v}'" for v in sorted(vocab_filter))})
                """
            )
        elif table == "concept_ancestor":
            # AR1 fix (TS-87): the REAL Athena download ships
            # ancestor_concept_id / descendant_concept_id (the
            # official OMOP CDM v5 names); the original loader
            # guessed ancestor_id/descendant_id and could not ingest
            # a real download at all (the mini fixture shared the
            # wrong assumption). Detect the header shape and select
            # the actual names; athena_* output columns keep the
            # CDM-official names either way.
            with open(src, encoding="utf-8") as fh:
                header = fh.readline().strip().split("\t")
            anc_col = (
                "ancestor_concept_id"
                if "ancestor_concept_id" in header
                else "ancestor_id"
            )
            desc_col = (
                "descendant_concept_id"
                if "descendant_concept_id" in header
                else "descendant_id"
            )
            con.execute(
                f"""
                CREATE TABLE {staging} AS
                SELECT
                    CAST({anc_col} AS BIGINT)
                        AS ancestor_concept_id,
                    CAST({desc_col} AS BIGINT)
                        AS descendant_concept_id,
                    CAST(min_levels_of_separation AS INTEGER)
                        AS min_levels_of_separation,
                    CAST(max_levels_of_separation AS INTEGER)
                        AS max_levels_of_separation
                FROM read_csv(
                    '{src}', header=true, delim='\t',
                    quote='', all_varchar=true)
                """
            )
        elif table == "concept_relationship":
            con.execute(
                f"""
                CREATE TABLE {staging} AS
                SELECT
                    CAST(concept_id_1 AS BIGINT) AS concept_id_1,
                    CAST(concept_id_2 AS BIGINT) AS concept_id_2,
                    relationship_id,
                    CAST(strptime(valid_start_date, '%Y%m%d') AS DATE)
                        AS valid_start_date,
                    CAST(strptime(valid_end_date, '%Y%m%d') AS DATE)
                        AS valid_end_date,
                    NULLIF(invalid_reason, '') AS invalid_reason
                FROM read_csv(
                    '{src}', header=true, delim='\t',
                    quote='', all_varchar=true)
                """
            )
        else:  # vocabulary
            con.execute(
                f"""
                CREATE TABLE {staging} AS
                SELECT
                    vocabulary_id,
                    vocabulary_name,
                    vocabulary_reference,
                    vocabulary_version,
                    CAST(vocabulary_concept_id AS BIGINT)
                        AS vocabulary_concept_id
                FROM read_csv(
                    '{src}', header=true, delim='\t',
                    quote='', all_varchar=true)
                """
            )
        con.execute(f"DROP TABLE IF EXISTS {target}")
        con.execute(f"ALTER TABLE {staging} RENAME TO {target}")
        counts[table] = con.execute(
            f"SELECT COUNT(*) FROM {target}"
        ).fetchone()[0]

    # AG1 fix (TS-84): the vocabulary filter previously applied only
    # to CONCEPT — ancestry and relationship tables loaded in FULL,
    # leaving orphan rows referencing absent concept_ids (millions
    # on real downloads: bloat + silent join-integrity gaps). Semi-
    # join both endpoints against the loaded concept set; the counts
    # below reflect the FILTERED tables.
    for edge_sql in (
        """
        DELETE FROM athena_concept_ancestor
        WHERE ancestor_concept_id NOT IN
              (SELECT concept_id FROM athena_concept)
           OR descendant_concept_id NOT IN
              (SELECT concept_id FROM athena_concept)
        """,
        """
        DELETE FROM athena_concept_relationship
        WHERE concept_id_1 NOT IN
              (SELECT concept_id FROM athena_concept)
           OR concept_id_2 NOT IN
              (SELECT concept_id FROM athena_concept)
        """,
    ):
        con.execute(edge_sql)
    counts["concept_ancestor"] = con.execute(
        "SELECT COUNT(*) FROM athena_concept_ancestor"
    ).fetchone()[0]
    counts["concept_relationship"] = con.execute(
        "SELECT COUNT(*) FROM athena_concept_relationship"
    ).fetchone()[0]

    versions = con.execute(
        "SELECT vocabulary_id, vocabulary_version FROM athena_vocabulary"
    ).fetchall()
    con.execute("DROP TABLE IF EXISTS athena_meta")
    con.execute(
        """
        CREATE TABLE athena_meta AS
        SELECT ? AS loader_version,
               ? AS source_dir,
               ? AS loaded_at,
               ? AS accepted_licenses_at,
               ? AS vocabularies,
               ? AS vocabulary_versions_json
        """,
        [
            "1",
            str(athena_dir),
            datetime.now(timezone.utc).isoformat(),
            licenses_accepted_at,
            ",".join(sorted(vocab_filter)),
            json.dumps(
                dict(versions), ensure_ascii=False
            ),
        ],
    )
    loaded_vocabs = tuple(
        r[0]
        for r in con.execute(
            "SELECT DISTINCT vocabulary_id FROM athena_concept "
            "ORDER BY vocabulary_id"
        ).fetchall()
    )
    return AthenaIngestResult(
        row_counts=counts,
        vocabularies=loaded_vocabs,
        accepted_licenses=True,
    )


def _locate_csvs(athena_dir: Path) -> dict[str, Path]:
    """Map table names to their CSVs (exact names first, then a
    single-dir glob for versioned download layouts)."""
    out: dict[str, Path] = {}
    for table in ATHENA_TABLES:
        exact = athena_dir / f"{table.upper()}.csv"
        if exact.exists():
            out[table] = exact
            continue
        candidates = sorted(athena_dir.glob(f"**/{table.upper()}.csv"))
        if not candidates:
            raise FileNotFoundError(
                f"{table.upper()}.csv not found under {athena_dir}"
            )
        out[table] = candidates[0]
    return out


CONCEPT_MAP_URL = "urn:medterm4ds:athena-conceptmap"
CONCEPT_ID_SYSTEM = "urn:athena:concept-id"


def athena_vocabularies(source_uri: str) -> list[str]:
    """The athena vocabularies a (canonical) FHIR system URI translates from."""
    return [
        vocab for vocab, uri in ATHENA_VOCAB_TO_FHIR.items()
        if uri == source_uri and vocab != "RxNorm Extension"
    ]


# A vocabulary can carry one code twice (the release has 468 such pairs, all
# in vocabularies without a FHIR system). Both surfaces take the standard
# concept first and then the lowest concept_id, so each (system, code) has
# exactly one answer.
_CONCEPT_ORDER_SQL = (
    "ORDER BY coalesce(c.standard_concept = 'S', FALSE) DESC, c.concept_id"
)


def translate_athena_concept(con, source_uri: str, code: str) -> tuple | None:
    """The one athena concept that ``code`` in ``source_uri`` translates to.

    ``con`` is a connection with the ``athena_concept`` view or table (the
    ingested tables or the Parquet snapshot). Returns the row
    ``(concept_id, concept_name, standard_concept, invalid_reason,
    vocabulary_id)`` or None when the code is unknown there. Raises
    ValueError for a system URI with no athena vocabulary and TypeError for
    a code that is not a string (EV5633-3: DuckDB otherwise types the
    comparison from the value and raises a ConversionException that quotes
    an unrelated row).
    """
    if not isinstance(code, str):
        raise TypeError(
            f"code must be a string, got {type(code).__name__} ({code!r})"
        )
    vocabs = athena_vocabularies(source_uri)
    if not vocabs:
        raise ValueError(
            f"Source system {source_uri!r} has no Athena vocabulary correspondence."
        )
    return con.execute(
        "SELECT c.concept_id, c.concept_name, c.standard_concept, "
        "c.invalid_reason, c.vocabulary_id "
        "FROM athena_concept c "
        "JOIN (VALUES " + ", ".join("(?, ?)" for _ in vocabs) + ") "
        "AS v(vocabulary_id, uri) USING (vocabulary_id) "
        "WHERE c.concept_code = ? "
        f"{_CONCEPT_ORDER_SQL} LIMIT 1",
        [item for pair in ((v, source_uri) for v in vocabs) for item in pair] + [code],
    ).fetchone()


def concept_map_selection_sql() -> str:
    """SELECT of the code -> concept_id map: one row per (system, code).

    ``source_system_uri VARCHAR, source_code VARCHAR, concept_id INTEGER``,
    ordered by system then code. The parameter list is the flat
    ``(vocabulary, uri)`` sequence of CONCEPT_MAP_VOCABULARIES.
    """
    values = ", ".join("(?, ?)" for _ in CONCEPT_MAP_VOCABULARIES)
    return (
        "WITH m AS ("
        "SELECT v.uri AS source_system_uri, c.concept_code AS source_code, "
        "c.concept_id, row_number() OVER ("
        "PARTITION BY v.uri, c.concept_code "
        f"{_CONCEPT_ORDER_SQL}) AS rn "
        "FROM athena_concept c "
        f"JOIN (VALUES {values}) AS v(vocabulary_id, uri) USING (vocabulary_id)"
        ") "
        "SELECT CAST(source_system_uri AS VARCHAR) AS source_system_uri, "
        "CAST(source_code AS VARCHAR) AS source_code, "
        "CAST(concept_id AS INTEGER) AS concept_id "
        "FROM m WHERE rn = 1 ORDER BY 1, 2"
    )


def _concept_map_parameters() -> list[object]:
    return [item for pair in CONCEPT_MAP_VOCABULARIES for item in pair]


def concept_map_selection_fingerprint() -> str:
    """A short identity of what decides the rows of a built map: the
    vocabularies with their system URIs, the columns and the selection
    SQL. Two builds of one snapshot give the same rows only while this is
    the same, so a cache keeps it and compares it beside the snapshot."""
    selection = json.dumps(
        [CONCEPT_MAP_COLUMNS, CONCEPT_MAP_VOCABULARIES, concept_map_selection_sql(),
         _concept_map_parameters()],
        sort_keys=True,
    )
    return hashlib.sha256(selection.encode("utf-8")).hexdigest()[:32]


def build_concept_map_parquet(con, path: str | Path) -> None:
    """Write the code -> concept_id map to ``path`` as a zstd Parquet file.

    The rows are exactly the answers ``translate_athena_concept`` gives
    (one per system and code), so the file and the athena ``$translate``
    cannot disagree.
    """
    # The file name cannot be a bound parameter: DuckDB accepts `TO ?`
    # and writes nothing (checked 2026-12-02), so it goes in as a literal.
    target = sql_literal(str(path))
    con.execute(
        f"COPY ({concept_map_selection_sql()}) TO {target} "
        "(FORMAT PARQUET, COMPRESSION zstd)",
        _concept_map_parameters(),
    )
    if not Path(path).is_file():
        raise RuntimeError(f"the concept map was not written to {path}")


def concept_map_row_count(con, path: str | Path) -> int:
    """Number of rows in a built map file, read back from the file."""
    return int(con.execute(
        "SELECT count(*) FROM read_parquet(?)", [str(path)]
    ).fetchone()[0])


def manifest_fingerprint(manifest: dict[str, Any]) -> str:
    """A short identity of a snapshot manifest (its sorted JSON, hashed)."""
    return hashlib.md5(
        json.dumps(manifest, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def concept_map_system_counts(con: Any, path: str | Path) -> dict[str, int]:
    """Rows of a built map per FHIR system URI, read from the file itself.

    A vocabulary can have a FHIR system URI and still hold no rows: CPT4
    is left out of the athena snapshot for licence reasons. The descriptor
    must not promise codes that the file cannot answer. Counts are per
    system URI because two vocabularies can share one (ICD-9-CM and
    ICD-9 Procedure), so they always add up to the row count."""
    counts = dict.fromkeys((uri for _, uri in CONCEPT_MAP_VOCABULARIES), 0)
    for uri, rows in con.execute(
        "SELECT source_system_uri, count(*) FROM read_parquet(?) GROUP BY 1", [str(path)]
    ).fetchall():
        counts[uri] += int(rows)
    return counts


def concept_map_vocabulary_counts(con, path: str | Path) -> dict[str, int]:
    """Rows of a built map per vocabulary, read from the file itself.

    Two vocabularies can share one system URI (ICD-9-CM and ICD-9
    Procedure), so a count per system cannot say which of them the file
    holds rows for. A row counts for a vocabulary when the snapshot
    carries its concept under that system and code; a code both carry
    counts for both. Every map vocabulary is reported, 0 when it has no
    row."""
    vocabs = [item for pair in CONCEPT_MAP_VOCABULARIES for item in pair]
    values = ", ".join("(?, ?)" for _ in CONCEPT_MAP_VOCABULARIES)
    counts = dict.fromkeys((vocab for vocab, _ in CONCEPT_MAP_VOCABULARIES), 0)
    for vocab, rows in con.execute(
        "SELECT vocabulary_id, count(*) FROM ("
        "SELECT DISTINCT p.source_system_uri, p.source_code, v.vocabulary_id "
        "FROM read_parquet(?) p "
        "JOIN athena_concept c ON c.concept_code = p.source_code "
        f"JOIN (VALUES {values}) AS v(vocabulary_id, uri) "
        "ON v.vocabulary_id = c.vocabulary_id AND v.uri = p.source_system_uri"
        ") GROUP BY 1",
        [str(path), *vocabs],
    ).fetchall():
        counts[vocab] = int(rows)
    return counts


# Why a vocabulary with a FHIR system URI has no rows in a built map.
ABSENT_VOCABULARY_REASONS = {
    "CPT4": "Excluded from the athena snapshot: AMA CPT needs a licence even through athena.",
}
_ABSENT_DEFAULT = "No codes of this vocabulary are in the athena snapshot."


def concept_map_metadata(
    path: str | Path, rows: int, snapshot: dict[str, Any],
    system_counts: dict[str, int], vocabulary_counts: dict[str, int],
) -> dict[str, Any]:
    """The sidecar of a built map: what it holds and which snapshot it was
    built from. ``vocabularies`` lists only the vocabularies the file holds
    rows for (by ``vocabulary_counts``, not by system: two vocabularies
    can share one), ``system_row_counts`` gives the rows per system URI and
    ``absent_vocabularies`` names the vocabularies without rows.
    ``selection`` is the identity of the code's selection that built the
    file (``concept_map_selection_fingerprint``). A server must not answer
    with a map whose sidecar does not match the snapshot it has loaded and
    the selection its ``$translate`` serves."""
    digest = hashlib.md5()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    held = dict(system_counts)
    return {
        "format": "medterm4ds-athena-concept-map-v2",
        "concept_map_url": CONCEPT_MAP_URL,
        "release": str(snapshot.get("release")),
        "snapshot": {
            "release": str(snapshot.get("release")),
            "fingerprint": manifest_fingerprint(snapshot),
        },
        "selection": concept_map_selection_fingerprint(),
        "row_count": rows,
        "columns": list(CONCEPT_MAP_COLUMNS),
        "md5": digest.hexdigest(),
        "size_bytes": Path(path).stat().st_size,
        "vocabularies": {
            vocab: uri for vocab, uri in CONCEPT_MAP_VOCABULARIES
            if vocabulary_counts.get(vocab, 0) > 0
        },
        "system_row_counts": dict(held),
        "absent_vocabularies": {
            vocab: ABSENT_VOCABULARY_REASONS.get(vocab, _ABSENT_DEFAULT)
            for vocab, _ in CONCEPT_MAP_VOCABULARIES if vocabulary_counts.get(vocab, 0) == 0
        },
    }


def build_concept_map(
    con,
    *,
    vocabularies: tuple[str, ...] = DEFAULT_VOCABULARIES,
    include_internal: bool = False,
) -> dict[str, Any]:
    """Convert the ingested CONCEPT table into a FHIR ConceptMap
    resource (the fhir4ds OMOP VD join source; design note §3).

    This is the per-vocabulary resource with display and equivalence per
    element, every vocabulary with a FHIR system URI included. It is not
    the code -> concept_id map behind ``$translate`` and the Parquet file
    (CONCEPT_MAP_VOCABULARIES): the two share one url and differ by
    RxNorm Extension, which this resource carries and ``$translate`` does
    not answer (see the note at CONCEPT_MAP_VOCABULARIES)."""
    vocab_set = set(vocabularies)
    groups: list[dict[str, Any]] = []
    vocab_versions = dict(
        con.execute(
            "SELECT vocabulary_id, vocabulary_version FROM athena_vocabulary"
        ).fetchall()
    )
    ordered = con.execute(
        "SELECT vocabulary_id, concept_id, concept_code, concept_name, "
        "concept_class_id, domain_id, standard_concept, invalid_reason "
        "FROM athena_concept ORDER BY vocabulary_id, concept_code"
    ).fetchall()
    by_vocab: dict[str, list[tuple]] = {}
    for row in ordered:
        by_vocab.setdefault(row[0], []).append(row)

    for vocab in sorted(by_vocab):
        if vocab not in vocab_set and not include_internal:
            continue
        source_uri = ATHENA_VOCAB_TO_FHIR.get(vocab)
        if source_uri is None:
            if not include_internal:
                continue
            source_uri = f"urn:athena:{vocab.lower().replace(' ', '-')}"
        elements: list[dict[str, Any]] = []
        for (
            _v, concept_id, code, name, klass, domain,
            standard, invalid,
        ) in by_vocab[vocab]:
            if invalid and standard == "S":
                equivalence = "unmatched"
            elif vocab in NATIVE_IDENTITY_VOCABS:
                equivalence = "equal"
            elif standard == "S" and vocab != "RxNorm Extension":
                equivalence = "equal"
            else:
                equivalence = "relatedto"
            comment = (
                f"vocabulary_id={vocab}; concept_class={klass}; "
                f"domain={domain}; standard_concept={standard or 'N'}"
            )
            if invalid:
                comment += f"; invalid_reason={invalid}"
            target: dict[str, Any] = {
                "code": str(concept_id),
                "equivalence": equivalence,
                "comment": comment,
            }
            elements.append({
                "code": code,
                "display": name,
                "target": [target],
            })
        if not elements:
            continue
        group: dict[str, Any] = {
            "source": source_uri,
            "target": CONCEPT_ID_SYSTEM,
            "element": elements,
        }
        version = vocab_versions.get(vocab)
        if version:
            group["extension"] = [{
                "url": "urn:medterm4ds:athena:vocabulary-version",
                "valueString": version,
            }]
        groups.append(group)

    return {
        "resourceType": "ConceptMap",
        "url": CONCEPT_MAP_URL,
        "version": max(
            (v for v in vocab_versions.values() if v), default="unknown"
        ),
        "status": "active",
        "name": "AthenaConceptMap",
        "title": "OHDSI Athena CONCEPT to OMOP concept_id",
        "experimental": False,
        "date": datetime.now(timezone.utc)
        .date()
        .isoformat(),
        "group": groups,
    }


def licensing_notice(
    vocabularies: tuple[str, ...] = DEFAULT_VOCABULARIES,
) -> str:
    lines = ["Athena vocabulary licensing notice:"]
    for v in vocabularies:
        family = LICENSE_FAMILIES.get(
            v, "UNKNOWN — verify before loading"
        )
        lines.append(f"  {v}: {family}")
    lines.append(
        "Loading requires --accept-licenses; the acceptance is "
        "recorded in athena_meta."
    )
    return "\n".join(lines)

def iter_thin_concept_map_rows(
    con,
    *,
    vocabularies: tuple[str, ...] = DEFAULT_VOCABULARIES,
    include_internal: bool = False,
):
    """Yield element-per-resource ConceptMap rows (NDJSON form).

    The fhir4ds OMOP VD join contract (coordination note
    2026-10-23): one THIN ConceptMap resource per mapping row —
    group.source = the FHIR system URI, exactly one element with
    exactly one target — so a SQL join can bind scalars
    (code, system URI) in an ON clause. Nested elements inside a
    monolithic resource are unreachable by that join; this form is
    the reference shape their curated supplements already use.

    Same resource and vocabulary set as ``build_concept_map`` (thin form):
    not the map behind ``$translate``; RxNorm Extension is included.
    """
    vocab_set = set(vocabularies)
    vocab_versions = dict(
        con.execute(
            "SELECT vocabulary_id, vocabulary_version "
            "FROM athena_vocabulary"
        ).fetchall()
    )
    rows = con.execute(
        "SELECT vocabulary_id, concept_id, concept_code, concept_name, "
        "concept_class_id, domain_id, standard_concept, invalid_reason "
        "FROM athena_concept ORDER BY vocabulary_id, concept_code"
    ).fetchall()
    for (
        vocab, concept_id, code, name, klass, domain,
        standard, invalid,
    ) in rows:
        if vocab not in vocab_set and not include_internal:
            continue
        source_uri = ATHENA_VOCAB_TO_FHIR.get(vocab)
        if source_uri is None:
            if not include_internal:
                continue
            source_uri = f"urn:athena:{vocab.lower().replace(' ', '-')}"
        if invalid and standard == "S":
            equivalence = "unmatched"
        elif vocab in NATIVE_IDENTITY_VOCABS:
            equivalence = "equal"
        elif standard == "S" and vocab != "RxNorm Extension":
            equivalence = "equal"
        else:
            equivalence = "relatedto"
        comment = (
            f"vocabulary_id={vocab}; concept_class={klass}; "
            f"domain={domain}; standard_concept={standard or 'N'}"
        )
        if invalid:
            comment += f"; invalid_reason={invalid}"
        version = vocab_versions.get(vocab)
        yield {
            "resourceType": "ConceptMap",
            "url": CONCEPT_MAP_URL,
            "version": version or "unknown",
            "status": "active",
            "group": [{
                "source": source_uri,
                "target": CONCEPT_ID_SYSTEM,
                "element": [{
                    "code": code,
                    "display": name,
                    "target": [{
                        "code": str(concept_id),
                        "equivalence": equivalence,
                        "comment": comment,
                    }],
                }],
            }],
        }


# -- Stage 2: query surfaces (design note §2) -------------------------------


def get_athena_ancestors(
    con, concept_id: int, *, max_depth: int | None = None
) -> list[dict[str, object]]:
    """Exact ancestry via the precomputed closure (design §2).

    Returns ancestor rows (concept_id, name, domain, vocabulary,
    min/max separation) ordered farthest-first. `max_depth` filters
    on min_levels_of_separation. The closure answers the VS02-01
    family exactly (TS-90/AN2): one indexed scan, no BFS caps.
    """
    # EV08-QA-02 (MEDIUM): max_depth previously reached the SQL layer
    # unvalidated — max_depth=-1 silently matched nothing (indistinguish-
    # able from a legitimate shallow result). Mirror the sibling
    # search_athena_concepts validation shape.
    if max_depth is not None and max_depth < 1:
        raise ValueError(f"max_depth must be at least 1 (got {max_depth})")
    # EV5658-4: a non-integer id reached the SQL layer and raised a raw
    # duckdb.ConversionException.
    concept_id = _require_int("concept_id", concept_id)
    _check_athena_schema(con)
    sql = """
        SELECT a.ancestor_concept_id, c.concept_name, c.domain_id,
               c.vocabulary_id,
               CAST(a.min_levels_of_separation AS INTEGER) AS min_d,
               CAST(a.max_levels_of_separation AS INTEGER) AS max_d
        FROM athena_concept_ancestor a
        JOIN athena_concept c
          ON c.concept_id = a.ancestor_concept_id
        WHERE a.descendant_concept_id = ?
    """
    params: list[object] = [concept_id]
    if max_depth is not None:
        sql += " AND CAST(a.min_levels_of_separation AS INTEGER) <= ?"
        params.append(max_depth)
    sql += " ORDER BY min_d DESC, a.ancestor_concept_id"
    return [
        {
            "concept_id": r[0], "name": r[1], "domain": r[2],
            "vocabulary": r[3], "min_levels": r[4], "max_levels": r[5],
        }
        for r in con.execute(sql, params).fetchall()
    ]


def get_athena_descendants(
    con, concept_id: int, *, max_depth: int | None = None,
    limit: int = 20,
) -> list[dict[str, object]]:
    """Exact descendants via the closure, nearest-first."""
    # EV08-QA-02 (MEDIUM): limit/max_depth previously reached the SQL
    # layer unvalidated — limit=-1 raised a raw duckdb.BinderException
    # ('LIMIT/OFFSET cannot be negative') and max_depth=-1 silently
    # returned []. Mirror the sibling search_athena_concepts validation
    # shape (search_athena_concepts: 'limit must be at least 1').
    limit = _require_int("limit", limit)
    if limit < 1:
        raise ValueError(f"limit must be at least 1 (got {limit})")
    if limit > MAX_DISCOVERY_LIMIT:
        raise ValueError(f"limit must be at most {MAX_DISCOVERY_LIMIT} (got {limit})")
    if max_depth is not None and max_depth < 1:
        raise ValueError(f"max_depth must be at least 1 (got {max_depth})")
    concept_id = _require_int("concept_id", concept_id)
    _check_athena_schema(con)
    sql = """
        SELECT a.descendant_concept_id, c.concept_name, c.domain_id,
               c.vocabulary_id,
               CAST(a.min_levels_of_separation AS INTEGER) AS min_d,
               CAST(a.max_levels_of_separation AS INTEGER) AS max_d
        FROM athena_concept_ancestor a
        JOIN athena_concept c
          ON c.concept_id = a.descendant_concept_id
        WHERE a.ancestor_concept_id = ?
    """
    params: list[object] = [concept_id]
    if max_depth is not None:
        sql += " AND CAST(a.min_levels_of_separation AS INTEGER) <= ?"
        params.append(max_depth)
    sql += " ORDER BY min_d ASC, a.descendant_concept_id LIMIT ?"
    params.append(limit)
    return [
        {
            "concept_id": r[0], "name": r[1], "domain": r[2],
            "vocabulary": r[3], "min_levels": r[4], "max_levels": r[5],
        }
        for r in con.execute(sql, params).fetchall()
    ]


def count_athena_ancestors(con, concept_id: int) -> int:
    """EXACT ancestor count — the VS02-01 family's answer (AN2)."""
    return con.execute(
        "SELECT COUNT(*) FROM athena_concept_ancestor "
        "WHERE descendant_concept_id = ?",
        [concept_id],
    ).fetchone()[0]


def athena_subsumes(
    con, ancestor_id: int, descendant_id: int
) -> str:
    """$subsumes-style outcome via the closure (design §2's flagged
    opt-in; exact — no caps).

    Returns 'equivalent' | 'subsumes' | 'subsumed-by' |
    'not-subsumed'.
    """
    # EV08-QA-01 (MEDIUM): the ONLY athena query surface without the
    # schema guard — on a UMLS-only DB (the standard MCP configuration)
    # it leaked a raw duckdb.CatalogException through the tool, and the
    # equal-ids short-circuit silently answered 'equivalent' without any
    # athena store at all. Guard BEFORE the short-circuit, mirroring
    # get_athena_ancestors/get_athena_descendants.
    _check_athena_schema(con)
    if ancestor_id == descendant_id:
        return "equivalent"
    row = con.execute(
        "SELECT 1 FROM athena_concept_ancestor "
        "WHERE ancestor_concept_id = ? AND descendant_concept_id = ?",
        [ancestor_id, descendant_id],
    ).fetchone()
    if row:
        return "subsumes"
    row = con.execute(
        "SELECT 1 FROM athena_concept_ancestor "
        "WHERE ancestor_concept_id = ? AND descendant_concept_id = ?",
        [descendant_id, ancestor_id],
    ).fetchone()
    if row:
        return "subsumed-by"
    return "not-subsumed"


def _like_literal(text: str) -> str:
    """Escape the ILIKE metacharacters so ``text`` matches literally."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_athena_concepts(
    con,
    query: str,
    *,
    domain_id: str | None = None,
    vocabulary_id: str | None = None,
    include_deprecated: bool = False,
    limit: int = 20,
) -> list[dict[str, object]]:
    """Search athena_concept names with Athena-native filters
    (design §2): domain_id, vocabulary_id, invalid_reason."""
    # EV5658-4 (QC-122/217/218 drift): the discovery validators, as on
    # search_names. None used to be searched as the text "None" and an
    # unbounded limit materialized the whole table. EV5691-1: the lone
    # surrogate check search_names gained (EV5690-1) belongs here too.
    query = _require_str("query", query)
    reject_lone_surrogate("query", query)
    if not query.strip():
        raise ValueError("query must be a non-empty string")
    if len(query.strip()) < MIN_SEARCH_QUERY_CHARS:
        raise ValueError(
            f"query must be at least {MIN_SEARCH_QUERY_CHARS} characters"
        )
    limit = _require_int("limit", limit)
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if limit > MAX_DISCOVERY_LIMIT:
        raise ValueError(f"limit must be at most {MAX_DISCOVERY_LIMIT} (got {limit})")
    # EV08-QA-01 (MEDIUM, run-2): the last athena query surface without
    # the schema guard (run-1 fixed subsumes only) — on a UMLS-only DB
    # (the standard MCP configuration) a raw duckdb.CatalogException
    # leaked through the fastmcp transport, including from the
    # validate_closed_enum probes below (they query athena_* tables
    # too). Guard before any table access, mirroring :518/:557/:607.
    _check_athena_schema(con)
    # AS2 fix (TS-93): unknown vocabularies were silently dropped
    # (results [] indistinguishable from a legitimate empty search;
    # AF3's sibling gap). Validate against the ingested vocabulary
    # table when a filter is supplied.
    if vocabulary_id is not None:
        validate_closed_enum(
            con,
            vocabulary_id,
            "vocabulary_id",
            "athena_vocabulary",
            param_name="vocabulary_id",
        )
    # AD1 fix (TS-101): domains were the same silent-drop class
    # (wrong-case AND unknown both → results []). domain_id is a
    # closed Athena enum riding CONCEPT.domain_id — validate
    # against the DISTINCT set.
    if domain_id is not None:
        validate_closed_enum(
            con,
            domain_id,
            "domain_id",
            "athena_concept",
            param_name="domain_id",
        )
    sql = """
        SELECT concept_id, concept_name, domain_id, vocabulary_id,
               concept_class_id, standard_concept, concept_code,
               invalid_reason
        FROM athena_concept
        WHERE concept_name ILIKE ? ESCAPE '\\'
    """
    params: list[object] = [f"%{_like_literal(query)}%"]
    if domain_id is not None:
        sql += " AND domain_id = ?"
        params.append(domain_id)
    if vocabulary_id is not None:
        sql += " AND vocabulary_id = ?"
        params.append(vocabulary_id)
    if not include_deprecated:
        sql += " AND (invalid_reason IS NULL OR invalid_reason = '')"
    sql += " ORDER BY concept_id LIMIT ?"
    params.append(limit)
    return [
        {
            "concept_id": r[0], "name": r[1], "domain": r[2],
            "vocabulary": r[3], "concept_class": r[4],
            "standard": r[5], "code": r[6],
            "invalid_reason": r[7] or None,
        }
        for r in con.execute(sql, params).fetchall()
    ]


def athena_health(con) -> dict[str, object]:
    """Health block for the athena store (design §2): live-table
    facts, NOT configured values (the HH1 doctrine)."""
    if not _athena_tables_present(con):
        return {"present": False}
    vocabs = [
        r[0]
        for r in con.execute(
            "SELECT DISTINCT vocabulary_id FROM athena_concept "
            "ORDER BY vocabulary_id"
        ).fetchall()
    ]
    meta = con.execute(
        "SELECT loaded_at, vocabularies FROM athena_meta"
    ).fetchone()
    return {
        "present": True,
        "vocabularies": vocabs,
        "loaded_at": meta[0] if meta else None,
    }


def validate_closed_enum(
    con,
    value: str,
    column: str,
    table: str,
    *,
    param_name: str,
) -> None:
    """Loud closed-enum validation (the AF3/AS2/AD1/AE1 doctrine).

    Validates ``value`` against the DISTINCT set of ``column`` in
    ``table``; on miss raises ValueError listing the carried values
    — one shared helper for every filter over an Athena closed
    vocabulary (vocabulary_id, domain_id). Single source of truth
    for 'loud closed-enum'.
    """
    known = {
        r[0]
        for r in con.execute(
            f"SELECT DISTINCT {column} FROM {table} "
            f"ORDER BY {column}"
        ).fetchall()
    }
    if value not in known:
        raise ValueError(
            f"unknown {param_name}: {value!r} — this database "
            f"carries: {', '.join(sorted(k for k in known if k))}"
        )


def _athena_tables_present(con) -> bool:
    names = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
    return {"athena_concept", "athena_concept_ancestor"} <= names


def _check_athena_schema(con) -> None:
    """AS1 fix (TS-93): DBs ingested before athena-batch1 carry the
    old ancestor column names; the closure queries join on the
    CDM-official names and die with a raw BinderException. Detect
    the old schema at the service boundary and raise the actionable
    re-ingest remedy — chosen over athena_health detection because
    the error should fire at the moment of use, where the remedy is
    actionable; health is advisory-only."""
    if not _athena_tables_present(con):
        raise RuntimeError(
            "no athena_* tables — run 'medterm4ds data "
            "ingest-athena' first."
        )
    cols = {
        r[0]
        for r in con.execute(
            "DESCRIBE athena_concept_ancestor"
        ).fetchall()
    }
    if "ancestor_concept_id" not in cols:
        raise RuntimeError(
            "athena tables predate athena-batch1 (old ancestor "
            "column schema) — re-run 'medterm4ds data ingest-athena' "
            "to migrate to the CDM-official columns."
        )
