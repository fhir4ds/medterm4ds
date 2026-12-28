"""Local DuckDB terminology engine.

The engine is batch-first and keeps large data in DuckDB. It uses temp input
tables instead of large Python-side object graphs.
"""

from __future__ import annotations

import logging
import os
import re
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

from medterm4ds.core.config import LocalDuckDBConfig
from medterm4ds.core.models import (
    CodeInfo,
    CodeMapping,
    CodeRef,
    CodeRelation,
    CodeResolution,
    FriendlyNameResult,
    NameSearchResult,
    OptimizeResult,
    OptimizeRule,
    Provenance,
    ProvenanceStep,
    SourceStats,
)

# NOTE: `from . import hierarchy/mappings/...` is deferred to runtime (lazy
# import inside the functions that need them). Importing here causes a
# circular dependency: this module is loaded by engine.py via wildcard
# import, and the duckdb submodules (hierarchy.py, mappings.py, etc.)
# themselves import helpers from engine.py. Deferring the submodule imports
# breaks the cycle.
from medterm4ds.sources.base import (
    BROAD_CHV_NAMES as _BROAD_CHV_NAMES,
)
from medterm4ds.sources.base import (
    BROAD_MEDLINEPLUS_NAMES as _BROAD_MEDLINEPLUS_NAMES,
)
from medterm4ds.sources.base import (
    LOINC_CLASS_RELA as _LOINC_CLASS_RELA,
)
from medterm4ds.sources.base import (
    RELA_HIERARCHY_CHILD_SIDE as _RELA_HIERARCHY_CHILD_SIDE,
)
from medterm4ds.sources.base import (
    RELA_HIERARCHY_PARENT_SIDE as _RELA_HIERARCHY_PARENT_SIDE,
)
from medterm4ds.sources.loinc import (
    BLACKLIST_LOINC as _BLACKLIST_LOINC,
)
from medterm4ds.sources.rxnorm import (
    RXNORM_BASE_TTY_PRIORITY as _RXNORM_BASE_TTY_PRIORITY,
)
from medterm4ds.sources.rxnorm import (
    RXNORM_GROUP_TTYS as _RXNORM_GROUP_TTYS,
)
from medterm4ds.sources.rxnorm import (
    RXNORM_KNOWN_TTYS as _RXNORM_KNOWN_TTYS,
)
from medterm4ds.sources.rxnorm import (
    find_tty_path as _rxnorm_find_tty_path,
)

logger = logging.getLogger(__name__)
T = TypeVar("T")

# SNOMED target priority for the engine's fallback path (raw mrrel/mrconso
# traversal with MRSTY-based routing). INTENTIONALLY DIFFERENT from
# sources.snomed.SNOMED_TARGET_PRIORITY:
#   - sources.snomed.SNOMED_TARGET_PRIORITY (5 entries) is used by the
#     prepared mt4ds.walk_edges path, where RXNORM and CVX have their own
#     dedicated resolution paths and should NOT be selected via SNOMED-target
#     mapping.
#   - engine._SNOMED_TARGET_PRIORITY (7 entries) is used by the fallback path
#     when prepared tables are unavailable. MRSTY-based routing (see
#     _SNOMED_TUI_TARGETS below) routes Pharmacologic Substance (T121) to
#     RXNORM and detects vaccines via CUI crosswalk to CVX. These targets
#     need priority entries or the fallback misroutes.
# Do NOT consolidate these two dicts without unifying the routing policies.
_SNOMED_FALLBACK_SOURCES = {"ICD10CM", "ICD10PCS", "LNC", "HCPCS", "CPT", "RXNORM", "CVX"}
_SNOMED_TARGET_PRIORITY = {
    "CVX": 0,
    "ICD10CM": 1,
    "ICD10PCS": 2,
    "LNC": 3,
    "RXNORM": 4,
    "CPT": 5,
    "HCPCS": 6,
}

# UMLS semantic types (TUI) → target source vocabularies.
# Canonical location: sources/snomed.py.SNOMED_TUI_TARGETS (alongside the
# other SNOMED routing data). Imported here as _SNOMED_TUI_TARGETS for
# back-compat with existing call sites.
from medterm4ds.sources.snomed import (
    SNOMED_TUI_TARGETS as _SNOMED_TUI_TARGETS,
)

# All target SABs that the SNOMED crosswalk may consider when MRSTY is loaded.
# RXNORM and CVX require TUI-based filtering (otherwise the legacy priority-only
# fallback could misroute gene products to drugs via shared-CUI crosswalks).
_SNOMED_TARGET_SABS_WITH_MGSTY = (
    "ICD10CM", "ICD10PCS", "LNC", "RXNORM", "CVX", "CPT", "HCPCS",
)
_SNOMED_TARGET_SABS_LEGACY = (
    "ICD10CM", "ICD10PCS", "LNC", "CPT", "HCPCS",
)


def _snomed_tui_target_pairs_sql() -> str:
    """SQL producing (tui, target_source) rows for every TUI in the map.

    A TUI that maps to several targets (e.g., procedure TUIs → CPT and
    ICD10PCS) expands into multiple rows via UNION ALL.
    """
    pairs: list[tuple[str, str]] = []
    for tui, targets in _SNOMED_TUI_TARGETS.items():
        for target in targets:
            pairs.append((tui, target))
    return " UNION ALL ".join(
        f"SELECT '{tui}' AS tui, '{target}' AS target_source" for tui, target in pairs
    )


def _has_mrsty_table(con) -> bool:
    """Return True if the mrsty table is loaded and queryable."""
    try:
        con.execute("SELECT 1 FROM mrsty LIMIT 1").fetchone()
        return True
    except Exception:
        return False


_CPT_TARGET_PRIORITY = {"HCPCS": 0, "ICD10CM": 1, "SNOMEDCT_US": 2}
_SNOMED_TOP_LEVEL_GUARD_DEPTH = 3
_SNOMED_TOP_LEVEL_GUARD_EXEMPT_MATCH_TYPES = {"same_cui"}
_SNOMED_PARENT_LINKS_CACHE_TABLE = "_mt4ds_snomed_parent_links"
_SNOMED_FALLBACK_QUERY_CHUNK_SIZE = 25
# CVX group data is vendored (services.cvx_group_data, medterm4ds/data/vg.txt)
# — no runtime network fetch, so the historical MEDTERM4DS_CVX_GROUP_URL
# override and its SSRF allowlist guard are obsolete and removed.
_CVX_GROUP_CACHE: dict[str, list[str]] | None = None
_HIERARCHY_RELATIONSHIPS = {
    "parents": "parent",
    "children": "child",
    "ancestors": "ancestor",
    "descendants": "descendant",
}
# RELAs that make an obsolete code's target its current equivalent. Shared
# with the code_replacements builder (engines.duckdb.prepared). EV5646-2:
# ``moved_to`` was removed — every one of its 22,758 SNOMED rows on 2026AA
# points at a namespace concept ("Extension Namespace 1000009"), so 21,411
# retired codes answered ``replaced`` by a placeholder.
_REPLACEMENT_RELAS = (
    "replaced_by",
    "same_as",
    "possibly_replaced_by",
    "mapped_to",
)
_DEFAULT_OPTIMIZE_REL = {
    "ICD10CM": "isa",
    "ICD10PCS": "isa",
    "SNOMEDCT_US": "isa",
    "ATC": "isa",
}
_PAR_HIERARCHY_SOURCES = frozenset({"ICD10CM", "ICD10PCS", "ICD10", "ICD9CM", "HCPCS", "LNC"})
_RELA_ISA_HIERARCHY_SOURCES = frozenset({"ATC", "CPT", "MSH", "RXNORM"})
# UMLS-only hierarchy traversal policy: never infer parent/child relationships
# from code strings or ranges. Hierarchy comes only from source data normalized
# into mt4ds.walk_edges / mt4ds.hierarchy_edges.

# _BROAD_CHV_NAMES and _BROAD_MEDLINEPLUS_NAMES imported from sources.base (canonical).
_BROAD_CHV_NAME_SQL = ", ".join(f"'{name}'" for name in sorted(_BROAD_CHV_NAMES))
_BROAD_MEDLINEPLUS_NAME_SQL = ", ".join(f"'{name}'" for name in sorted(_BROAD_MEDLINEPLUS_NAMES))
# _BLACKLIST_LOINC imported from sources.loinc (canonical) — see imports above.
_COMBO_SEP_HINTS = (" and ", "/", " + ", " with ")
_COMBO_TERM_STOPWORDS = {
    "and",
    "with",
    "only",
    "product",
    "tablet",
    "tablets",
    "injection",
    "oral",
    "inhaler",
    "solution",
    "powder",
    "spray",
    "ointment",
    "cream",
    "gel",
    "patch",
    "sustained",
    "release",
    "extended",
    "drug",
    "therapy",
    "combination",
    "strength",
    "strengths",
    "mg",
    "mcg",
    "iu",
    "units",
    "unit",
    "percent",
    "ml",
    "l",
    "meq",
}
@dataclass
class _Row:
    code: str
    source: str
    name: str
    friendly_source: str
    match_type: str
    match_depth: int = 0
    technical_name: str | None = None
    matched_via: Provenance | None = None

    def result(self) -> FriendlyNameResult:
        return FriendlyNameResult(
            code=CodeRef(source=self.source, code=self.code),
            name=self.name,
            friendly_source=self.friendly_source,
            match_type=self.match_type,
            match_depth=self.match_depth,
            technical_name=self.technical_name,
            matched_via=self.matched_via,
        )


def _dedupe(values: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(str(value) for value in values))


def _load_default_cvx_groups() -> dict[str, list[str]]:
    """Load CDC CVX vaccine groups on demand (vendored VG.txt).

    Set MEDTERM4DS_DISABLE_CVX_GROUPS=1 to keep CVX resolution fully
    offline. Group NAMES keep the historical contract; the group's own
    CVX code is available from the same loader (services.cvx_group_data).
    """
    global _CVX_GROUP_CACHE
    if os.environ.get("MEDTERM4DS_DISABLE_CVX_GROUPS"):
        return {}
    if _CVX_GROUP_CACHE is not None:
        return _CVX_GROUP_CACHE

    from medterm4ds.services.cvx_group_data import load_cvx_group_rows

    cache: dict[str, list[str]] = {}
    for code, _short_desc, _status, group_name, _group_cvx in load_cvx_group_rows():
        groups = cache.setdefault(code, [])
        if group_name and group_name not in groups:
            groups.append(group_name)
    for groups in cache.values():
        groups.sort()

    _CVX_GROUP_CACHE = cache
    return cache


def _source_atom_order_sql(source: str) -> str:
    """SQL ORDER BY fragment for atom display selection per source.

    NOTE: This function and the per-strategy atom_display_rank() methods
    (sources/*.py) intentionally diverge for SNOMEDCT_US and RXNORM:

      - SNOMEDCT_US: strategies add 'SCD' as priority 1 (between PT and FN)
        because semantic clinical drugs should surface before fully-specified
        names in patient-facing contexts.
      - RXNORM: strategies add a CASE WHEN SUPPRESS='N' THEN 0 ELSE 1 END
        second sort key so non-suppressed atoms win ties.

    The engine copy predates the strategy registry and is kept for backward
    behavior compat in hierarchy.py and patient_friendly.py call sites that
    pin-tested the older ordering. Full consolidation (delegating to
    get_strategy(source).atom_display_rank()) is a follow-up that needs the
    pin test suite re-blessed against the strategy ordering.
    """
    source = source.upper()
    if source == "RXNORM":
        # Use the canonical RxNorm TTY priority (same as _rxnorm_base_tty_order_sql).
        # Without this case the function fell through to "AUI" (alphabetical),
        # which caused the CSV enrichment to pick random atoms with respect
        # to TTY -- surfacing SY/TMSY/PSN in the JSON for ~12,800 codes that
        # actually have SCD/SBD/SCDG/etc. available. See TTY-FIX, 2026-06-26.
        cases = " ".join(
            f"WHEN '{tty}' THEN {priority}"
            for tty, priority in _RXNORM_BASE_TTY_PRIORITY.items()
        )
        return f"""
            CASE upper(TTY) {cases} ELSE 99 END,
            LENGTH(STR),
            AUI
        """
    if source == "SNOMEDCT_US":
        return """
            CASE upper(TTY)
                WHEN 'PT' THEN 0
                WHEN 'FN' THEN 1
                WHEN 'SY' THEN 2
                ELSE 3
            END,
            LENGTH(STR),
            AUI
        """
    if source in {"ICD10CM", "ICD10PCS"}:
        return """
            CASE upper(TTY)
                WHEN 'PT' THEN 0
                WHEN 'HT' THEN 1
                WHEN 'AB' THEN 2
                WHEN 'ET' THEN 3
                ELSE 4
            END,
            LENGTH(STR),
            AUI
        """
    if source == "CPT":
        return """
            CASE upper(TTY)
                WHEN 'ETCF' THEN 0
                WHEN 'ETCLIN' THEN 1
                WHEN 'PT' THEN 2
                WHEN 'SY' THEN 3
                ELSE 4
            END,
            CASE upper(TTY)
                WHEN 'SY' THEN LENGTH(STR)
                ELSE 0
            END,
            LENGTH(STR),
            AUI
        """
    if source == "CVX":
        return """
            CASE upper(TTY)
                WHEN 'PT' THEN 0
                WHEN 'SY' THEN 1
                WHEN 'AB' THEN 2
                ELSE 3
            END,
            LENGTH(STR),
            AUI
        """
    return "AUI"


def _source_hierarchy_atom_order_sql(source: str) -> str:
    source = source.upper()
    if source == "CPT":
        return """
            CASE upper(TTY)
                WHEN 'PT' THEN 0
                WHEN 'HT' THEN 1
                WHEN 'ETCLIN' THEN 2
                WHEN 'ETCF' THEN 3
                WHEN 'SY' THEN 4
                ELSE 5
            END,
            AUI
        """
    return _source_atom_order_sql(source)


def _source_technical_atom_order_sql(source: str) -> str:
    source = source.upper()
    if source == "SNOMEDCT_US":
        return """
            CASE upper(TTY)
                WHEN 'FN' THEN 0
                WHEN 'PT' THEN 1
                WHEN 'SY' THEN 2
                ELSE 3
            END,
            LENGTH(STR),
            AUI
        """
    return _source_atom_order_sql(source)


def _rxnorm_base_tty_order_sql(alias: str = "c") -> str:
    tty_expr = f"upper({alias}.TTY)"
    cases = " ".join(
        f"WHEN '{tty}' THEN {priority}"
        for tty, priority in _RXNORM_BASE_TTY_PRIORITY.items()
    )
    return f"CASE {tty_expr} {cases} ELSE 99 END"


def _rxnorm_tty_sql_rows() -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
    """Build static rows for RxNorm TTY topology targets and path steps."""
    candidate_rows: list[tuple[object, ...]] = []
    path_step_rows: list[tuple[object, ...]] = []
    for start_tty in sorted(_RXNORM_KNOWN_TTYS):
        target_specs: list[tuple[str, int, str]] = []
        if start_tty in _RXNORM_GROUP_TTYS:
            target_specs.append(("SCDG", 0, "group"))
        # Patient-friendly RxNorm uses topology targets, not MEDLINEPLUS/CHV
        # and not generic isa traversal. MIN and IN stay themselves. PIN and
        # SCDC try IN first, then MIN. Other TTYs try MIN, then IN.
        if start_tty in {"IN", "MIN"}:
            ingredient_targets = (start_tty,)
        elif start_tty in {"PIN", "SCDC"}:
            ingredient_targets = ("IN", "MIN")
        else:
            ingredient_targets = ("MIN", "IN")
        target_specs.extend(
            (target_tty, target_order, "ingredient")
            for target_order, target_tty in enumerate(ingredient_targets, 1)
        )
        for target_tty, target_order, match_type in target_specs:
            path = _rxnorm_find_tty_path(start_tty, target_tty)
            if not path:
                continue
            path_depth = len(path) - 1
            candidate_rows.append((start_tty, target_tty, target_order, match_type, path_depth))
            for step, step_tty in enumerate(path[1:], 1):
                path_step_rows.append((start_tty, target_tty, step, step_tty, path_depth))
    return candidate_rows, path_step_rows


def _sql_values(rows: Sequence[Sequence[object]]) -> str:
    # Delegated to medterm4ds.core.sql to keep a single source of truth
    # across engines and services. Kept here as a thin wrapper so existing
    # call sites (and the wildcard re-export in _EngineState.py) keep working.
    from medterm4ds.core.sql import sql_values
    return sql_values(rows)


def _sql_literal(value: object) -> str:
    from medterm4ds.core.sql import sql_literal
    return sql_literal(value)


def _chunks(values: Sequence[T], size: int) -> Iterator[list[T]]:
    from medterm4ds.core.sql import chunks
    return chunks(values, size)


def _is_ascii_digit(ch: str) -> bool:
    return len(ch) == 1 and "0" <= ch <= "9"


def _is_ascii_digits(text: str) -> bool:
    return bool(text) and all(_is_ascii_digit(ch) for ch in text)


def _ndc_candidates(code: str) -> list[str]:
    raw = str(code).strip()
    if not raw:
        return []
    if "-" in raw:
        parts = raw.split("-")
        if len(parts) != 3 or not all(_is_ascii_digits(part) for part in parts):
            return []
        labeler, product, package = parts
        if (len(labeler), len(product), len(package)) == (4, 4, 2):
            return [f"0{labeler}{product}{package}"]
        if (len(labeler), len(product), len(package)) == (5, 3, 2):
            return [f"{labeler}0{product}{package}"]
        if (len(labeler), len(product), len(package)) == (5, 4, 1):
            return [f"{labeler}{product}0{package}"]
        if (len(labeler), len(product), len(package)) == (5, 4, 2):
            return [f"{labeler}{product}{package}"]
        return []
    # Reject any input containing non-digit, non-whitespace characters.
    # Found by QC-101 (EDGE_CASE MEDIUM): pre-fix, ``re.sub(r"\D", "", raw)``
    # silently stripped letters, turning '00338O11704' (invalid — letter O)
    # into '0033811704' which then zero-padded to a valid NDC that matched
    # mrsat — caller received ndc_resolved for a malformed input. Whitespace
    # is still stripped because real-world NDC inputs sometimes include
    # cosmetic spaces; letters are NOT (NDC is digits-only by FDA spec).
    # EV5645-4: ``str.isdigit()`` is also true for '²', fullwidth and
    # Arabic-Indic digits — an NDC label is ASCII digits only, so those are
    # refused like letters (``invalid_ndc``) instead of being searched for.
    if any(not (_is_ascii_digit(ch) or ch.isspace()) for ch in raw):
        return []
    digits = re.sub(r"\s", "", raw)
    if len(digits) == 11:
        return [digits]
    if len(digits) == 10:
        return _dedupe([
            f"0{digits[0:4]}{digits[4:8]}{digits[8:10]}",
            f"{digits[0:5]}0{digits[5:8]}{digits[8:10]}",
            f"{digits[0:5]}{digits[5:9]}0{digits[9:10]}",
        ])
    return []


def _is_isa_relationship(relationship: str | None) -> bool:
    """``isa`` (and its FHIR filter-operator spelling ``is-a``) or ``PAR``."""
    value = str(relationship or "isa").lower()
    return value in ("isa", "is-a") or value.upper() == "PAR"


def _relationship_values(relationship: str) -> list[str]:
    if _is_isa_relationship(relationship):
        return ["isa", "PAR"]
    return [str(relationship or "isa")]


def _source_hierarchy_family(source: str) -> str:
    source = source.upper()
    if source in _PAR_HIERARCHY_SOURCES:
        return "par"
    if source in _RELA_ISA_HIERARCHY_SOURCES:
        return "rela_isa"
    return "generic"


def _source_hierarchy_join_sql(
    source: str,
    current_aui_expr: str,
    *,
    rel_alias: str = "r",
    upward: bool,
) -> tuple[str, str]:
    """Return an MRREL join predicate and target AUI expression for source hierarchy.

    Direction is derived from mrrel REL, never RELA (found by QC-340/345/349,
    EC-15): UMLS mirrors every hierarchy edge twice — PAR/RB rows store the
    child in AUI1 and the parent in AUI2 (RELA inverse_isa / has_member), while
    CHD/RN rows store the parent in AUI1 and the child in AUI2 (RELA isa /
    member_of). The RELA vocabulary is canonical in sources.base.
    """
    family = _source_hierarchy_family(source)
    if family == "par":
        # LOINC multiaxial classes (QC-350): REL='RO' RELA='class_of' rows
        # store the code (child) in AUI1 and the class (parent) in AUI2; not
        # mirrored. Harmless for ICD/HCPCS (no class_of rows).
        if upward:
            return (
                f"(({rel_alias}.AUI1 = {current_aui_expr} AND {rel_alias}.REL = 'PAR') "
                f"OR ({rel_alias}.AUI2 = {current_aui_expr} AND {rel_alias}.REL = 'CHD') "
                f"OR ({rel_alias}.AUI1 = {current_aui_expr} AND {rel_alias}.REL = 'RO' "
                f"AND {rel_alias}.RELA = '{_LOINC_CLASS_RELA}'))",
                f"CASE WHEN {rel_alias}.AUI1 = {current_aui_expr} "
                f"THEN {rel_alias}.AUI2 ELSE {rel_alias}.AUI1 END",
            )
        return (
            f"(({rel_alias}.AUI2 = {current_aui_expr} AND {rel_alias}.REL = 'PAR') "
            f"OR ({rel_alias}.AUI1 = {current_aui_expr} AND {rel_alias}.REL = 'CHD') "
            f"OR ({rel_alias}.AUI2 = {current_aui_expr} AND {rel_alias}.REL = 'RO' "
            f"AND {rel_alias}.RELA = '{_LOINC_CLASS_RELA}'))",
            f"CASE WHEN {rel_alias}.AUI2 = {current_aui_expr} "
            f"THEN {rel_alias}.AUI1 ELSE {rel_alias}.AUI2 END",
        )
    if family == "rela_isa":
        parent_side = ", ".join(f"'{v}'" for v in _RELA_HIERARCHY_PARENT_SIDE)
        child_side = ", ".join(f"'{v}'" for v in _RELA_HIERARCHY_CHILD_SIDE)
        if upward:
            return (
                f"(({rel_alias}.AUI1 = {current_aui_expr} "
                f"AND {rel_alias}.REL IN ('PAR', 'RB') "
                f"AND {rel_alias}.RELA IN ({parent_side})) "
                f"OR ({rel_alias}.AUI2 = {current_aui_expr} "
                f"AND {rel_alias}.REL IN ('CHD', 'RN') "
                f"AND {rel_alias}.RELA IN ({child_side})))",
                f"CASE WHEN {rel_alias}.AUI1 = {current_aui_expr} "
                f"THEN {rel_alias}.AUI2 ELSE {rel_alias}.AUI1 END",
            )
        return (
            f"(({rel_alias}.AUI2 = {current_aui_expr} "
            f"AND {rel_alias}.REL IN ('PAR', 'RB') "
            f"AND {rel_alias}.RELA IN ({parent_side})) "
            f"OR ({rel_alias}.AUI1 = {current_aui_expr} "
            f"AND {rel_alias}.REL IN ('CHD', 'RN') "
            f"AND {rel_alias}.RELA IN ({child_side})))",
            f"CASE WHEN {rel_alias}.AUI2 = {current_aui_expr} "
            f"THEN {rel_alias}.AUI1 ELSE {rel_alias}.AUI2 END",
        )
    # Direction from REL alone, like the two families above. The earlier
    # form also matched ``RELA = 'isa'`` rows with the code in AUI1; UMLS
    # writes those as CHD or RN rows with the PARENT in AUI1, so every child
    # came back as a parent and parents and children were the same set.
    #
    # PAR and CHD are mirrored by RB (``inverse_isa``) and RN (``isa``).
    # SNOMED writes both mirrors and its RN rows link a procedure to the
    # attribute value it carries, not to a relative: it keeps the PAR/CHD
    # rows only, which is also what its ``walk_edges`` builder reads. A
    # vocabulary with nothing else (VANDF, MMSL, UWDA) needs the mirrors.
    isa_rela = (
        f" AND (COALESCE(lower({rel_alias}.RELA), '') IN ('isa', 'inverse_isa'))"
    )
    if source.upper() == "SNOMEDCT_US":
        child_rows, parent_rows = "'PAR'", "'CHD'"
    else:
        child_rows, parent_rows = "'PAR', 'RB'", "'CHD', 'RN'"
    if upward:
        return (
            f"(({rel_alias}.AUI1 = {current_aui_expr} AND {rel_alias}.REL IN ({child_rows})"
            f"{isa_rela}) "
            f"OR ({rel_alias}.AUI2 = {current_aui_expr} AND {rel_alias}.REL IN ({parent_rows})"
            f"{isa_rela}))",
            f"CASE WHEN {rel_alias}.AUI1 = {current_aui_expr} "
            f"THEN {rel_alias}.AUI2 ELSE {rel_alias}.AUI1 END",
        )
    return (
        f"(({rel_alias}.AUI2 = {current_aui_expr} AND {rel_alias}.REL IN ({child_rows})"
        f"{isa_rela}) "
        f"OR ({rel_alias}.AUI1 = {current_aui_expr} AND {rel_alias}.REL IN ({parent_rows})"
        f"{isa_rela}))",
        f"CASE WHEN {rel_alias}.AUI2 = {current_aui_expr} "
        f"THEN {rel_alias}.AUI1 ELSE {rel_alias}.AUI2 END",
    )


def _dedupe_relation_rows(rows: Sequence[tuple[int, CodeRelation]]) -> list[tuple[int, CodeRelation]]:
    deduped: dict[tuple[int, str], tuple[int, CodeRelation]] = {}
    for ordinal, relation in rows:
        key = (int(ordinal), relation.target.code)
        score = (relation.depth, relation.target_aui or "")
        current = deduped.get(key)
        if current is None:
            deduped[key] = (int(ordinal), relation)
            continue
        current_score = (
            current[1].depth,
            current[1].target_aui or "",
        )
        if score < current_score:
            deduped[key] = (int(ordinal), relation)
    return list(deduped.values())


def _cap_mappings_per_input(
    rows: Sequence[tuple[int, CodeMapping]],
    max_results_per_code: int,
) -> list[CodeMapping]:
    counts: dict[int, int] = defaultdict(int)
    output: list[CodeMapping] = []
    for ordinal, mapping in sorted(
        rows,
        key=lambda item: (
            item[0],
            item[1].match_depth,
            item[1].match_type,
            item[1].target.source,
            item[1].target.code,
            item[1].target_aui or "",
        ),
    ):
        if counts[int(ordinal)] >= max_results_per_code:
            continue
        counts[int(ordinal)] += 1
        output.append(mapping)
    return output


def _is_broad_friendly_name(friendly_source: str | None, name: str | None) -> bool:
    if not friendly_source or not name:
        return False
    lowered = name.strip().lower()
    if friendly_source == "MEDLINEPLUS":
        return lowered in _BROAD_MEDLINEPLUS_NAMES
    if friendly_source == "CHV":
        return lowered in _BROAD_CHV_NAMES
    return False


def _normalize_term_tokens(name: str | None) -> set[str]:
    if not name:
        return set()
    tokens = re.sub(r"[^a-z0-9]+", " ", name.lower())
    return {
        token
        for token in tokens.split()
        if token and token not in _COMBO_TERM_STOPWORDS and len(token) > 2
    }


def _is_combo_chv_mismatch(source_name: str | None, chv_name: str | None) -> bool:
    if not source_name or not chv_name:
        return False
    if not any(sep in source_name.lower() for sep in _COMBO_SEP_HINTS):
        return False
    source_tokens = _normalize_term_tokens(source_name)
    chv_tokens = _normalize_term_tokens(chv_name)
    return bool(source_tokens and chv_tokens and source_tokens.isdisjoint(chv_tokens))





# Backward-compatible alias for pre-0.0.1 naming. Defined lazily because
# LocalDuckDBEngine lives in engine.py (which imports from this module).
def __getattr__(name):
    if name == "LocalLiteEngine":
        from medterm4ds.engines.duckdb.engine import LocalDuckDBEngine
        return LocalDuckDBEngine
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    'Any',
    'Callable',
    'CodeInfo',
    'CodeMapping',
    'CodeRef',
    'CodeRelation',
    'CodeResolution',
    'FriendlyNameResult',
    'Iterator',
    'LocalDuckDBConfig',
    'Mapping',
    'NameSearchResult',
    'OptimizeResult',
    'OptimizeRule',
    'Path',
    'Provenance',
    'ProvenanceStep',
    'Sequence',
    'SourceStats',
    'T',
    'TypeVar',
    '_BLACKLIST_LOINC',
    '_BROAD_CHV_NAMES',
    '_BROAD_CHV_NAME_SQL',
    '_BROAD_MEDLINEPLUS_NAMES',
    '_BROAD_MEDLINEPLUS_NAME_SQL',
    '_COMBO_SEP_HINTS',
    '_COMBO_TERM_STOPWORDS',
    '_CPT_TARGET_PRIORITY',
    '_CVX_GROUP_CACHE',
    '_DEFAULT_OPTIMIZE_REL',
    '_HIERARCHY_RELATIONSHIPS',
    '_PAR_HIERARCHY_SOURCES',
    '_RELA_ISA_HIERARCHY_SOURCES',
    '_REPLACEMENT_RELAS',
    '_RXNORM_BASE_TTY_PRIORITY',
    '_RXNORM_GROUP_TTYS',
    '_RXNORM_KNOWN_TTYS',
    '_Row',
    '_SNOMED_FALLBACK_QUERY_CHUNK_SIZE',
    '_SNOMED_FALLBACK_SOURCES',
    '_SNOMED_PARENT_LINKS_CACHE_TABLE',
    '_SNOMED_TARGET_PRIORITY',
    '_SNOMED_TARGET_SABS_LEGACY',
    '_SNOMED_TARGET_SABS_WITH_MGSTY',
    '_SNOMED_TOP_LEVEL_GUARD_DEPTH',
    '_SNOMED_TOP_LEVEL_GUARD_EXEMPT_MATCH_TYPES',
    '_SNOMED_TUI_TARGETS',
    '__getattr__',
    '_cap_mappings_per_input',
    '_chunks',
    '_dedupe',
    '_dedupe_relation_rows',
    '_has_mrsty_table',
    '_is_broad_friendly_name',
    '_is_combo_chv_mismatch',
    '_is_isa_relationship',
    '_load_default_cvx_groups',
    '_ndc_candidates',
    '_normalize_term_tokens',
    '_relationship_values',
    '_rxnorm_base_tty_order_sql',
    '_rxnorm_find_tty_path',
    '_rxnorm_tty_sql_rows',
    '_snomed_tui_target_pairs_sql',
    '_source_atom_order_sql',
    '_source_hierarchy_atom_order_sql',
    '_source_hierarchy_family',
    '_source_hierarchy_join_sql',
    '_source_technical_atom_order_sql',
    '_sql_literal',
    '_sql_values',
    'contextmanager',
    'dataclass',
    'defaultdict',
    'logger',
    'logging',
    'os',
    're',
    'uuid4',
]
