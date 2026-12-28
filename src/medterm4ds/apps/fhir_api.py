"""FHIR R4 terminology server facade for medterm4ds.

Exposes $lookup, $validate-code, $translate, and $search operations
over standard FHIR R4 HTTP endpoints. Binds to 127.0.0.1 by default
(localhost-only multi-process sidecar; see SECURITY.md).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import uuid4

import duckdb

if TYPE_CHECKING:
    # Annotation-only (from __future__ import annotations defers evaluation):
    # imported here so the CodeInfo | None locals in _do_validate resolve
    # under typing.get_type_hints() without adding a runtime cycle.
    from medterm4ds.core.models import CodeInfo

from medterm4ds import __version__
from medterm4ds.apps._asyncutil import drain, run_lane
from medterm4ds.apps._request_limits import (
    MAX_BATCH_ENTRIES,
    MAX_REQUEST_BODY_BYTES,
    RequestBodyGuard,
)
from medterm4ds.core.config import local_duckdb_config
from medterm4ds.core.env import env_bool, env_int, env_number, env_port, env_str
from medterm4ds.core.models import CodeRef
from medterm4ds.core.paths import DEFAULT_FHIR4PX_BASELINE_DIR, cache_dir, env_pin
from medterm4ds.engines.duckdb import LocalDuckDBEngine
from medterm4ds.engines.fhir import (
    _SAB_LABEL_TO_SOURCE,
    PSEUDO_SYSTEM_SOURCES,
    SYSTEM_TO_FHIR_URI,
    canonical_system_uri,
    fhir_uri_to_system,
    sab_label_to_fhir_uri,
    system_to_fhir_uri,
)

# Map-identity constants live in responses.py (the conformance surface
# advertises them); re-exported here as the $translate seam's names.
from medterm4ds.engines.fhir import responses as _responses
from medterm4ds.engines.fhir.responses import (
    build_bundle_search,
    build_capability_statement,
    build_operation_outcome,
    build_parameters_lookup,
    build_parameters_subsumes,
    build_parameters_translate,
    build_parameters_validate,
    build_terminology_capabilities,
    build_valueset_expand,
)
from medterm4ds.engines.fhir.xml import to_fhir_xml
from medterm4ds.services import search as _search_service_module

# Row cap enforced by search_names (QC-217). Used to bound $expand filter-
# mode fetch windows so deep offsets page to an empty result instead of
# tripping the cap as a 400 (QC-241).
from medterm4ds.services.athena_snapshot import AthenaViews
from medterm4ds.services.discovery import MAX_DISCOVERY_LIMIT as _SEARCH_NAMES_MAX_LIMIT
from medterm4ds.services.discovery import search_names

# Env-configurable $extract defaults (QC-167). Previously the service's
# env-var support (MEDTERM4DS_EXTRACTION_MODE) was silently ignored by the
# FHIR surface, which hardcoded hybrid. Importing the service default
# keeps one source of truth. minGrade is deliberately NOT defaulted here:
# EV05-EXPLORER-1 — the service's canonical-mode default floor
# ('probable', env-overridable via MEDTERM4DS_EXTRACTION_MIN_GRADE)
# differs from DEFAULT_MIN_GRADE ('certain'), so an explicit constant
# default would silently tighten the floor below every other surface.
from medterm4ds.services.extraction import (
    DEFAULT_SEARCH_MODE as DEFAULT_EXTRACT_MODE,
)
from medterm4ds.services.hierarchy import get_descendants_bfs, is_descendant
from medterm4ds.services.inventory import DEFAULT_INVENTORY_SOURCES, sources_from_env
from medterm4ds.services.lookup import get_code_infos
from medterm4ds.services.mapping import get_code_mappings
from medterm4ds.services.search import MAX_QUERY_CHARS as MAX_SEARCH_QUERY_CHARS
from medterm4ds.services.search import MAX_SEARCH_COUNT

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8001
# Cap on $extract input text length. medspaCy + GLiNER inference cost scales
# superlinearly with input length; without a cap, a single megabyte-text
# request can starve the single-worker NER executor for seconds. 50K chars is
# well above any reasonable clinical-note size (a 50-page chart note is ~25K).
# QC-171 (CRITICAL): notes of 70K-100K chars crash the PyFastNER/PyRuSH C
# extension (clean SystemError 500 or full-process SIGSEGV — nondeterministic).
# 60K was verified safe by STRESS_TEST; 50K adds a safety margin below the
# crash zone while staying far above real clinical-note sizes. Root cause is
# upstream (PyFastNER C code); this cap is the mitigation. Operators can still
# override via MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS but should stay below 70K.
# EV5652-1 (QC-16): a non-numeric or non-positive value used to break
# ``import medterm4ds`` (every surface); it now warns, naming the variable,
# and keeps the default (``env_number``, core.env).
MAX_EXTRACT_TEXT_CHARS = env_number(
    "MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS", 50000, minimum=1
)
# Cap on rendered length of user-supplied strings in error messages. Defends
# against reflected XSS in EHR clients that render OperationOutcome.diagnostics
# as HTML, and against log-injection via control chars.
MAX_ERROR_FIELD_CHARS = 256


TRUNCATION_EXT_URL = "http://hl7.org/fhir/StructureDefinition/valueset-toocostly"


def _resolve_max_depth(default: int = 5) -> int:
    """Read ``FHIR_VS_MAX_DEPTH`` env var with defensive parsing.

    Returns the integer depth cap, falling back to ``default`` on missing,
    non-numeric, or negative values. Non-numeric / negative values log a
    WARNING (per GLOBAL_RULES "Silent Fallbacks" — operator misconfiguration
    is a real signal that must NOT propagate as a raw Python traceback
    through the HTTP layer).

    VS-04 SKEPTIC QA-066: the prior ``int(os.getenv(...))`` raised
    ``ValueError: invalid literal for int()`` on non-numeric values, which
    propagated as a 500 error with a raw traceback (information-disclosure
    surface). Reference:
    https://hl7.org/fhir/R4/operationoutcome.html (OperationOutcome mandate).

    VS-04 HISTORIAN QA-067: negative values were silently accepted and
    produced silent-wrong-answer in ``expand_url_pattern`` — the QA-065
    synthesis (``if max_depth == 0: depth_cap_hit = True``) only covers
    ``max_depth == 0``, not negative values. The cleanest fix is to reject
    negatives here (operator misconfiguration) rather than extend the
    synthesis at every call site. Per the depth-cap contract: 0 means
    "root only" (explicit truncation signal); negative values have no
    spec-defined meaning and are almost certainly operator typos.
    """
    raw = os.getenv("FHIR_VS_MAX_DEPTH")
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning(
            "FHIR_VS_MAX_DEPTH=%r is not a valid integer; using default %d. "
            "Set to a non-negative integer to override the descendant depth cap.",
            raw, default,
        )
        return default
    if value < 0:
        logger.warning(
            "FHIR_VS_MAX_DEPTH=%d is negative; using default %d. Negative "
            "values are not meaningful (use 0 for root-only expansion).",
            value, default,
        )
        return default
    return value


def _truncation_extensions(
    *,
    count_limited: bool,
    depth_cap_hit: bool,
    count: int | None = None,
    max_depth: int | None = None,
) -> list[dict[str, Any]]:
    """Build the HL7 valueset-toocostly extension for truncated expansions."""
    if not (count_limited or depth_cap_hit):
        return []
    reasons = []
    if count_limited and count is not None:
        reasons.append(f"count-limited at {count}")
    if depth_cap_hit and max_depth is not None:
        reasons.append(f"depth-limited at {max_depth}")
    suffix = "; set FHIR_VS_MAX_DEPTH to override" if max_depth is not None else ""
    return [{
        "url": TRUNCATION_EXT_URL,
        "valueBoolean": True,
        "extension": [{
            "url": "reason",
            "valueString": ", ".join(reasons) + suffix,
        }],
    }]


def expand_url_pattern(
    engine,
    url: str,
    *,
    count: int = 1000,
    include_retired: bool = False,
) -> dict[str, Any]:
    """Expand a FHIR fhir_vs URL pattern to a ValueSet expansion payload.

    Standalone version of the FHIR ``$expand?url=...`` logic, callable
    without starting the HTTP server. Used by in-process consumers (e.g.
    fhir4ds's InProcessTerminologyEndpoint) that need the same URL
    semantics as the HTTP sidecar.

    Supports SNOMED intensional URLs:
      ``http://snomed.info/sct/404684003?fhir_vs=isa``
      ``http://snomed.info/sct/404684003?fhir_vs``
      ``http://snomed.info/sct?fhir_vs=isa/404684003`` (spec-canonical form,
      concept id in the query string — FHIR R4 snomedct.html)

    Other FHIR system URIs (ICD10CM, RXNORM, LNC, etc.) are recognized via
    ``SYSTEM_TO_FHIR_URI`` but only SNOMED has a standard intensional
    expansion URL convention (``fhir_vs=isa``) — other systems raise
    ValueError. The SNOMED URI itself is sourced from
    ``medterm4ds.engines.fhir.SYSTEM_TO_FHIR_URI`` so the expansion,
    ConceptMap export, and CapabilityStatement all reference the same URI.

    Performance: descendant walk uses layer-by-layer BFS (O(nodes) not
    O(paths)), capped at ``FHIR_VS_MAX_DEPTH`` (default 5). Diabetes
    Mellitus descendants return in <1s; was 5min+ with the old recursive CTE.

    Args:
        engine: A TerminologyEngine (typically LocalDuckDBEngine).
        url: The fhir_vs URL to expand.
        count: Max number of concepts in the expansion (default 1000).
        include_retired: include retired/editorial-suppressed concepts in
            the descendant walk (the FHIR ``activeOnly=false`` semantics).
            Default active-only. The isa ROOT itself is still resolved via
            active-atom lookup, so a retired root code 400s as unknown.

    Returns:
        FHIR ValueSet expansion payload dict — same shape as the HTTP
        ``$expand`` response.

    Raises:
        ValueError: If the URL pattern is unsupported, the system URI is
            unrecognized, OR the ``fhir_vs`` value is unrecognized.
    """
    from urllib.parse import parse_qs, urlparse

    from medterm4ds.engines.fhir import SYSTEM_TO_FHIR_URI

    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    path_parts = parsed.path.strip("/").split("/")
    query_params = parse_qs(parsed.query)
    fhir_vs_raw = query_params.get("fhir_vs", [""])[0]

    # QC-411 (HIGH): FHIR R4's spec-canonical implicit ValueSet form carries
    # the concept id in the QUERY STRING — 'http://snomed.info/sct?fhir_vs=
    # isa/44054006' (snomedct.html, Implicit Value Sets) — while this code
    # previously read the code only from the path ('.../sct/44054006?
    # fhir_vs=isa'), the form 110+ repo conformance tests probe. Accept both:
    # when the fhir_vs value is 'isa/<code>' or 'refset/<code>', the query
    # code wins over any path segment (in the spec the path carries the
    # MODULE id, e.g. '.../sct/731000124108?fhir_vs=isa/<concept>', never
    # the concept id).
    query_code: str | None = None
    fhir_vs = fhir_vs_raw
    if "/" in fhir_vs_raw:
        kind, _, maybe_code = fhir_vs_raw.partition("/")
        maybe_code = maybe_code.strip()
        if kind.lower() in ("isa", "refset") and maybe_code:
            query_code = maybe_code
            fhir_vs = kind

    snomed_uri = SYSTEM_TO_FHIR_URI["SNOMEDCT_US"]
    if snomed_uri in base and (query_code is not None or len(path_parts) >= 2):
        code = query_code if query_code is not None else path_parts[-1]
        source = "SNOMEDCT_US"
        system_uri = snomed_uri

        # VS-04 SKEPTIC QA-060 / QA-061 / QA-062: the fhir_vs value dispatch
        # MUST be explicit about which values are recognized AND what each
        # value means (include_root, walk_descendants, walk_refset). The
        # prior implementation used `include_root = fhir_vs in ("", "isa",
        # "refset")` and walked descendants UNCONDITIONALLY — producing
        # silent-wrong-answer for unrecognized values (descendants-only,
        # root excluded) and for case variants (ISA, Isa). The dispatch
        # table below is the narrowest fix: it (a) accepts case-insensitive
        # value lookup (per SNOMED CT URL conventions), (b) raises
        # ValueError for unrecognized values (no silent partial), and
        # (c) treats `refset` as an UNIMPLEMENTED operation (medterm4ds
        # lacks SNOMED refset data) — surfacing this as an explicit error
        # rather than silently equating to isa.
        # Reference: https://hl7.org/fhir/R4/snomedct.html (Implicit Value Sets)
        fhir_vs_normalized = fhir_vs.lower()
        if fhir_vs_normalized not in ("", "isa", "refset"):
            raise ValueError(
                f"Unsupported fhir_vs value: {fhir_vs!r}. Supported values "
                f"are 'isa' (root + descendants), 'refset' (refset members), "
                f"and the bare form '?fhir_vs' (equivalent to 'isa'). URL: {url!r}"
            )
        if fhir_vs_normalized == "refset":
            # medterm4ds does not load SNOMED CT refset data (no mrrefset
            # table). Surface this explicitly rather than silently equating
            # to isa. The error is FHIR-shaped via the HTTP layer's
            # _expand_url_pattern ValueError → 400 OperationOutcome mapping.
            # Reference: https://hl7.org/fhir/R4/snomedct.html (Reference Sets)
            raise ValueError(
                f"?fhir_vs=refset is not implemented: medterm4ds does not "
                f"load SNOMED CT Reference Set data. URL: {url!r}"
            )
        # isa or bare (equivalent): include root + walk descendants.
        include_root = True

        contains: list[dict[str, Any]] = []
        if include_root:
            root_infos = get_code_infos([CodeRef(source, code)], engine=engine)
            if root_infos and root_infos[0]:
                contains.append({
                    "system": system_uri,
                    "code": code,
                    "display": root_infos[0].name or code,
                })
            else:
                # QC-247 (MEDIUM): an unknown root code (typo'd / retired
                # SCTID, or a non-numeric code like 'ABCDEF') previously
                # expanded to a silent {'total': 0, 'contains': []} —
                # indistinguishable from a by-design empty value set. The
                # sibling $lookup surface returns not-found for the same
                # code; mirror that by raising (the HTTP layer maps
                # ValueError → 400 OperationOutcome).
                raise ValueError(
                    f"Unknown SNOMED CT code {code!r} in implicit value set "
                    f"URL {url!r} — no active atom found for the isa root."
                )

        max_depth = _resolve_max_depth()
        # VS-04 TERMINOLOGIST QA-068: descendant_budget MUST reflect the
        # remaining slots after root placement — ``max(0, count - len(contains))``
        # NOT ``max(1, ...)``. The prior ``max(1, ...)`` clamping always
        # allowed at least 1 descendant even when count=1 (root only fits),
        # causing the descendant walk to fetch and add a descendant that
        # ``contains[:count]`` then silently dropped — but the count_limited
        # signal ALSO didn't fire because the implementation tested
        # ``len(relations) >= descendant_budget`` (>=, not >), so a complete
        # expansion at exactly the budget incorrectly fired the toocostly
        # extension. The "+1 probe" + strict-greater-than pattern mirrors
        # the sibling call sites at lines 2272 and 2439
        # (``len(deduped) > count`` / ``len(rows) > count``) and is the
        # load-bearing contract for "more existed beyond the cap".
        # Reference: https://hl7.org/fhir/R4/extension-valueset-toocostly.html
        descendant_budget = max(0, count - len(contains))
        relations, depth_cap_hit = get_descendants_bfs(
            CodeRef(source=source, code=code),
            engine=engine,
            max_depth=max_depth,
            # Probe one past the budget so count_limited can distinguish
            # "BFS exhausted at exactly the budget" (NOT truncated) from
            # "BFS hit the limit with more remaining" (truncated).
            limit=(descendant_budget + 1) if descendant_budget > 0 else 1,
            include_retired=include_retired,
        )
        # count_limited: more descendants observed than fit in the budget.
        count_limited = len(relations) > descendant_budget
        for rel in relations[:descendant_budget]:
            contains.append({
                "system": system_uri,
                "code": rel.target.code,
                "display": rel.target_display or rel.target.code,
            })
        # VS-04 SKEPTIC QA-065: when max_depth=0 (operator explicitly caps
        # at root-only), the descendant walk produces no relations BUT the
        # expansion is still truncated — the client must see the toocostly
        # extension to know more concepts exist beyond the cap. Prior code
        # returned no extension because BFS with max_depth<1 returns
        # depth_cap_hit=False (early exit before the loop). Synthesize the
        # signal here when the env var is explicitly zero.
        # Reference: https://hl7.org/fhir/R4/extension-valueset-toocostly.html
        if max_depth == 0:
            depth_cap_hit = True
        extensions = _truncation_extensions(
            count_limited=count_limited,
            depth_cap_hit=depth_cap_hit,
            count=count,
            max_depth=max_depth,
        )

        # VS-02 SKEPTIC QA-057: pass the UN-truncated size as ``total``
        # so the response's ``expansion.total`` reflects the full expansion
        # size, not the post-truncation count. Per FHIR R4 §4.9.2: "The
        # total number of concepts in the expansion." Clients paging rely
        # on this field to know how many entries to expect across all pages.
        #
        # VS-04 TERMINOLOGIST QA-068 (continued): when count_limited is
        # True, the contains list was sliced to ``descendant_budget``
        # descendants (plus root), but at least one more descendant was
        # observed beyond the budget. The ``total`` MUST reflect this
        # observation: AT LEAST ``len(contains) + 1`` entries. The exact
        # un-truncated count would require an unbounded BFS walk (CF-
        # HISTORIAN-VS02-01); for now we surface the lower bound so
        # clients paging via ``total`` know to request additional pages.
        # QC-260 (HIGH): the SAME lower-bound treatment applies when only
        # the DEPTH cap truncated the expansion — the size-field-from-
        # wrong-source pattern: ``total = len(contains)`` read as the
        # complete expansion size although the depth-limited walk provably
        # missed deeper descendants (570 active DM descendants exist; the
        # depth-5 walk returns 557). Bias to ``len(contains) + 1`` so a
        # client reading only ``expansion.total`` cannot treat the
        # truncated count as complete, consistent with count-truncation.
        if count_limited or depth_cap_hit:
            # Contains has root + descendant_budget descendants = the cap
            # value; at least one more descendant exists beyond it.
            total = len(contains) + 1
        else:
            total = len(contains)
        return build_valueset_expand(
            contains[:count], url=url, extensions=extensions, total=total,
        )

    raise ValueError(
        f"Unsupported fhir_vs URL pattern: {url!r}. "
        f"Only SNOMED CT intensional expansions ({snomed_uri}/<code>?fhir_vs=isa "
        f"or the spec-canonical {snomed_uri}?fhir_vs=isa/<code>) are implemented. "
        "Other FHIR system URIs are recognized by the server "
        "but lack a standard intensional expansion URL convention."
    )


def implicit_value_set_system(url: str) -> str | None:
    """The source named by the implicit whole-system value set URL.

    FHIR R4 defines the value set of all codes of a code system as the
    system URL with ``/vs`` appended. ``$expand`` resolves that form for
    every advertised system; ``$validate-code`` resolves it to the same
    whole-system gate (it read ``/vs`` as a root concept, or called the
    url unresolvable). ``None`` for any other URL.
    """
    stripped = url.rstrip("/")
    if not stripped.endswith("/vs"):
        return None
    return fhir_uri_to_system(stripped[:-3])


def resolve_implicit_vs_gate(
    url: str, engine: LocalDuckDBEngine
) -> tuple[str, str]:
    """Resolve a ValueSet url to a membership gate (source, root_code).

    Valid forms are exactly those ``expand_url_pattern`` supports (the
    SNOMED CT implicit isa sets). The gate is consumed by
    ValueSet/$validate-code membership scoping (V1 fix): a code is a
    member iff it IS the root or is a descendant of it (BFS over the
    same hierarchy $expand walks).

    Raises:
        ValueError: url is not a resolvable implicit ValueSet form —
            the caller re-encodes as 400 OperationOutcome (no persisted
            ValueSets exist; spec-compat acceptance of arbitrary urls
            was the V1 silent-TRUE gap).
    """
    from urllib.parse import parse_qs, urlparse

    from medterm4ds.engines.fhir import SYSTEM_TO_FHIR_URI

    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    if parsed.scheme not in ("http", "https"):
        # URN-style references (urn:oid:...) don't reconstruct through
        # scheme://netloc — use the query-stripped raw url as the
        # lookup key; the alias registries key on the full URN.
        base = url.partition("?")[0]
    path_parts = parsed.path.strip("/").split("/")
    query_params = parse_qs(parsed.query)
    fhir_vs_raw = query_params.get("fhir_vs", [""])[0]

    if not fhir_vs_raw:
        whole_system = implicit_value_set_system(url)
        if whole_system is not None:
            return whole_system, ""

    query_code: str | None = None
    fhir_vs = fhir_vs_raw
    if "/" in fhir_vs_raw:
        kind, _, maybe_code = fhir_vs_raw.partition("/")
        maybe_code = maybe_code.strip()
        if kind.lower() in ("isa", "refset") and maybe_code:
            query_code = maybe_code
            fhir_vs = kind

    snomed_uri = SYSTEM_TO_FHIR_URI["SNOMEDCT_US"]
    if snomed_uri not in base:
        # Not a SNOMED implicit set. A bare RECOGNIZED system URI used
        # as a ValueSet url names the whole code system as the set
        # (client convention: url=<system> + system=<same system>) —
        # membership = system presence. Unrecognized/non-bare urls are
        # unresolvable: 400 rather than the V1 silent unscoped TRUE.
        if not query_params.get("fhir_vs") and fhir_uri_to_system(base):
            return fhir_uri_to_system(base), ""
        raise ValueError(
            f"Unresolvable ValueSet url: {url!r}. This server resolves "
            f"SNOMED CT implicit ValueSets ({snomed_uri}/<code>?fhir_vs "
            f"or {snomed_uri}?fhir_vs=isa/<code>) and whole-system urls "
            "for recognized systems; no persisted ValueSets exist. "
            "Membership cannot be scoped — refusing rather than "
            "validating against the whole code system."
        )
    if fhir_vs.lower() == "refset":
        raise ValueError(
            f"?fhir_vs=refset is not implemented (no refset data): {url!r}"
        )
    if query_code is None and len(path_parts) < 2:
        # Bare system form: {snomed}?fhir_vs — the WHOLE code system is
        # the set (R4 snomedct.html Implicit Value Sets). Membership =
        # any code in the system; no root walk. Returned gate uses the
        # empty root marker.
        return "SNOMEDCT_US", ""
    code = query_code if query_code is not None else path_parts[-1]
    # Root existence: mirror $expand's QC-247 contract — unknown root is
    # an error, not an empty set.
    root_infos = get_code_infos([CodeRef("SNOMEDCT_US", code)], engine=engine)
    if not root_infos or root_infos[0] is None:
        raise ValueError(
            f"Unknown root concept {code!r} in ValueSet url: {url!r}"
        )
    return "SNOMEDCT_US", code


def vs_membership(
    engine: LocalDuckDBEngine, gate: tuple[str, str], source: str, code: str
) -> bool:
    """Membership test for an implicit ValueSet gate (V1 fix).

    Member iff code == root OR code is a descendant of root. Uses the
    same BFS machinery as $expand (get_descendants_bfs) so validate and
    expand cannot disagree on set membership.
    """
    gate_source, root_code = gate
    if source != gate_source:
        return False
    if not root_code:
        # Whole-system implicit set ({snomed}?fhir_vs): membership is
        # system presence (existence already checked by the caller).
        return True
    if code == root_code:
        return True
    from medterm4ds.services.hierarchy import is_descendant

    return is_descendant(
        CodeRef(source=gate_source, code=root_code),
        CodeRef(source=source, code=code),
        engine=engine,
    )


# N1/N2 fix (TS-15): the server's translation semantics are a single
# implicit ConceptMap — the UMLS CUI crosswalk (any admitted system ↔
# any admitted system, equivalence=equivalent for shared-CUI atoms).
# The urn below is the advertised canonical identity; $translate url
# params must match it exactly (version suffixes rejected — the map is
# unversioned). Previously ANY url was silently ignored and the
# crosswalk answered under the requested map's name (N1) with zero
# version semantics (N2).
IMPLICIT_CONCEPT_MAP_URL = (
    _responses.IMPLICIT_CONCEPT_MAP_URL
)
# Stage 4b (athena design addendum): the opt-in Athena ConceptMap —
# source FHIR system+code → target urn:athena:concept-id, selected
# ONLY by explicit url (the default crosswalk is unchanged); exists
# solely when athena_* tables are ingested.
ATHENA_CONCEPT_MAP_URL = _responses.ATHENA_CONCEPT_MAP_URL
# Associations map (FDD .temp/associations_translate_fdd.md): source
# FHIR system+code → clinically associated concepts from the fhir4px
# associations graph, target-domain selected by targetSystem. Opt-in by
# explicit url exactly like the athena bridge; the graph loads lazily
# only when this map is selected.
ASSOCIATIONS_CONCEPT_MAP_URL = _responses.ASSOCIATIONS_CONCEPT_MAP_URL


def resolve_concept_map_url(
    url: str | None, concept_map_version: str | None
) -> None:
    """Validate $translate map-selection params against the implicit map.

    Raises:
        ValueError: url does not match the implicit map (after stripping
            a ``|version`` suffix, which is itself rejected as N2: the
            map is unversioned), or conceptMapVersion is present.
    """
    # EV5633-4: a version error names the map the request selected, not
    # the crosswalk it never mentioned.
    named_map = (
        url.partition("|")[0]
        if url is not None and url.partition("|")[0] in (
            IMPLICIT_CONCEPT_MAP_URL, ATHENA_CONCEPT_MAP_URL,
            ASSOCIATIONS_CONCEPT_MAP_URL,
        )
        else IMPLICIT_CONCEPT_MAP_URL
    )
    if concept_map_version:
        raise ValueError(
            f"conceptMapVersion is not supported: the ConceptMap "
            f"{named_map!r} is unversioned. Omit the "
            "parameter to translate via the crosswalk."
        )
    if url is None:
        return
    base, sep, _version = url.partition("|")
    if sep:
        raise ValueError(
            f"Versioned ConceptMap references are not supported: the "
            f"ConceptMap {named_map!r} is unversioned "
            f"(got {url!r})."
        )
    if url not in (
        IMPLICIT_CONCEPT_MAP_URL, ATHENA_CONCEPT_MAP_URL,
        ASSOCIATIONS_CONCEPT_MAP_URL,
    ):
        # Composed to fit the 256-char OperationOutcome diagnostics cap
        # (the listing of all three maps is the load-bearing signal).
        raise ValueError(
            f"Unknown ConceptMap url: {url!r}. Served maps: "
            f"{IMPLICIT_CONCEPT_MAP_URL} (CUI crosswalk; default), "
            f"{ATHENA_CONCEPT_MAP_URL} (OMOP bridge), "
            f"{ASSOCIATIONS_CONCEPT_MAP_URL} (fhir4px associations)."
        )


@dataclass(frozen=True)
class FhirApiSettings:
    """FHIR facade settings."""
    db_path: Path
    memory_profile: str = "fast"
    # AMUX-44: None = unset -> the search service's release-aware 'auto'
    # resolution runs and provisions on first use; an explicit
    # MEDTERM4DS_SEARCH_INDEX_DIR value pins the layout (used as-is, never
    # auto-provisioned). The old /mnt/d/fhir4px-model default silently
    # defeated release resolution.
    search_index_dir: str | None = None
    prepare_cache: bool = True
    # QC-391 (MEDIUM): single source of truth per GLOBAL_RULES — the FHIR
    # surface had a hardcoded 8-source tuple omitting ATC (the QC-341
    # divergence class on the surface the original fix missed), so FHIR
    # prepare_cache scope silently excluded ATC while $lookup/$translate
    # accepted ATC system URIs.
    sources: tuple[str, ...] = DEFAULT_INVENTORY_SOURCES
    # QC-390 (MEDIUM): engine override knobs, mirroring McpSettings. Pre-fix,
    # an operator setting MEDTERM4DS_MEMORY_LIMIT / MEDTERM4DS_THREADS /
    # MEDTERM4DS_TEMP_DIR / MEDTERM4DS_QUERY_CHUNK_SIZE / MEDTERM4DS_SOURCES
    # / MEDTERM4DS_PREPARE_CACHE got the FHIR defaults with no signal while
    # the MCP server silently honored the same variables — identical
    # documented workflows ran with materially different engine budgets.
    memory_limit: str | None = None
    temp_directory: str | Path | None = None
    threads: int | None = None
    query_chunk_size: int | None = None
    # QC-472 (LOW): MEDTERM4DS_CACHE_INDEXES is part of the documented shared
    # env contract (README) and honored by the api + MCP servers, but the
    # FHIR surface had no field and hardcoded create_indexes=False — the
    # same env var produced 5 indexes on api and 0 on FHIR.
    cache_indexes: bool = False

    @classmethod
    def from_env(cls) -> FhirApiSettings:
        db_path = os.getenv("MEDTERM4DS_DB")
        if not db_path:
            raise RuntimeError("MEDTERM4DS_DB is required for the FHIR API.")
        return cls(
            db_path=Path(db_path),
            memory_profile=env_str("MEDTERM4DS_MEMORY_PROFILE", "fast"),
            search_index_dir=env_pin("MEDTERM4DS_SEARCH_INDEX_DIR"),
            # QC-390: same env contract as the MCP server (apps/mcp.py
            # McpSettings.from_env) so operators tune both surfaces once.
            sources=sources_from_env(os.getenv("MEDTERM4DS_SOURCES")),
            # CR-044 (review-5 finding 6): env_str treats whitespace-only as
            # unset like the facade/CLI; the old ``or None`` idiom passed
            # " " through to validate_memory_limit and crashed at startup.
            memory_limit=env_str("MEDTERM4DS_MEMORY_LIMIT"),
            temp_directory=env_str("MEDTERM4DS_TEMP_DIR"),
            # QC-467: env parsing helpers are shared via medterm4ds.core.env
            # (was a local copy whose comment claimed mcp parity it did not
            # have). minimum=1 additionally rejects MEDTERM4DS_THREADS=-1 /
            # QUERY_CHUNK_SIZE=-5 at parse time naming the env var (QC-473),
            # instead of crashing in lifespan with an anonymous duckdb
            # SyntaxException.
            threads=env_int("MEDTERM4DS_THREADS", minimum=1),
            query_chunk_size=env_int("MEDTERM4DS_QUERY_CHUNK_SIZE", minimum=1),
            prepare_cache=env_bool("MEDTERM4DS_PREPARE_CACHE", True),
            cache_indexes=env_bool("MEDTERM4DS_CACHE_INDEXES", False),
        )

_FHIR_DATE_RE = re.compile(
    r"^\d{4}"
    r"(-\d{2}"
    r"(-\d{2}"
    r"(T\d{2}(:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})?)?"
    r")?)?)?$"
)


def validate_fhir_date(value: str, param_name: str) -> None:
    """Validate a FHIR dateTime-shaped value (EB/H4 fix).

    FHIR dateTime allows partial precision (YYYY, YYYY-MM, YYYY-MM-DD,
    plus full timestamps). Anything else — e.g. 'garbage', 'not-a-date'
    — is rejected so a client cannot believe a date parameter was
    honored when it was never parsed.

    Raises:
        ValueError: value does not match any FHIR dateTime precision.
    """
    if not _FHIR_DATE_RE.match(value):
        raise ValueError(
            f"Invalid {param_name} value {value!r}: expected a FHIR "
            "dateTime (YYYY, YYYY-MM, YYYY-MM-DD, or full timestamp)."
        )


def reject_unsupported_version_params(
    *, version: str | None = None, system_version: str | None = None,
    kind: str = "code system",
) -> None:
    """Fail loud on version-selection params (H1 fix, N2-family).

    This server serves exactly ONE (current) version of each code
    system; there is no versioned history to select. A client sending
    version/systemVersion believes it pinned a historical verdict —
    honoring that belief silently (200 with today's data) is the
    silent-wrong-answer the registry row pins. Reject per §4.9.2.
    """
    if version:
        raise ValueError(
            f"version is not supported: this server serves one (current) "
            f"{kind} version and carries no versioned history. Omit the "
            "parameter to validate against the current version."
        )
    if system_version:
        raise ValueError(
            f"systemVersion is not supported: this server serves one "
            f"(current) {kind} version and carries no versioned history. "
            "Omit the parameter to validate against the current version."
        )


def infer_system_uri(code: str) -> str | None:
    """Infer a FHIR system URI from a bare code (H3 fix).

    SCTID shape inference: SNOMED CT concept identifiers are 6-18
    digit integers (partitions 0-2 for concepts). Codes matching that
    shape are inferred as SNOMED CT; anything else returns None (the
    caller rejects with a cannot-infer error).
    """
    if code.isdigit() and 6 <= len(code) <= 18:
        return "http://snomed.info/sct"
    return None


_EXPAND_UNSUPPORTED_PARAMS = (
    "includeDesignations", "designation", "includeDefinition",
    "excludeNested", "excludeNotForUI", "excludePostCoordinated",
    "displayLanguage", "property", "useSupplement", "context",
    # EV06-QA-04: contextTac was an invented name occupying R4
    # contextDirection's slot; the R4 kebab-case version params are
    # R4-declared but unsupported here (rejected via these sets).
    "contextDirection",
    "exclude-system", "system-version", "check-system-version",
    "force-system-version",
)
_EXPAND_KNOWN_PARAMS = frozenset(
    ("url", "filter", "count", "offset", "activeOnly", "system",
     "date", "valueSetVersion", "_format")
    + _EXPAND_UNSUPPORTED_PARAMS
)
# EV5694-1: the In parameter ``valueSet`` (0..1 ValueSet, R4
# valueset-operation-expand.html) arrives as ``parameter[].resource`` in a
# POST body and names no query parameter. One body-side set for the direct
# POST route and the batch seam, which each patched it in (or not) before.
_EXPAND_BODY_KNOWN_PARAMS = _EXPAND_KNOWN_PARAMS | {"valueSet"}

# U3 fix (TS-17): unknown-query-param rejection extended from $expand to
# the other CodeSystem operations (the EA family was op-scoped — FastAPI
# silently drops undeclared params, so bogusParam=1 200'd everywhere).
# Each set = declared params + spec-declared-but-unsupported ones (which
# fail loudly via their own checks) + _format.
_LOOKUP_KNOWN_PARAMS = frozenset(
    ("system", "code", "version", "systemVersion", "_format",
     # Unsupported-but-R4-declared: rejected via the checks below.
     "coding", "property", "date", "displayLanguage"),
)
_CS_VALIDATE_KNOWN_PARAMS = frozenset(
    ("system", "code", "version", "systemVersion", "date", "inferSystem",
     "abstract", "display", "displayLanguage", "coding", "codeableConcept",
     "property", "_format"),
)
_VS_VALIDATE_KNOWN_PARAMS = frozenset(
    ("system", "code", "version", "systemVersion", "date",
     "inferSystem", "abstract", "display", "displayLanguage",
     "coding", "codeableConcept", "property", "url",
     "valueSetVersion", "context", "contextDirection", "filter",
     "_format",
     # EV10-EXPLORER-1: valueSet is a spec-listed R4 In param
     # (0..1 ValueSet, https://hl7.org/fhir/R4/valueset-operation-validate-code.html)
     # sent as parameter[].resource. Declared-but-unimplemented on this
     # surface (membership is the bare existence check per the NOT A BUG
     # registry) — accepted like version/abstract, never rejected.
     "valueSet"),
)

_SUBSUMES_KNOWN_PARAMS = frozenset(
    ("system", "codeA", "codeB", "version", "systemVersion",
     "codingA", "codingB", "_format"),
)
# W4 fix (TS-19): the EA family's last two ops. $translate's declared
# params (R4 §4.9.13.1) + the aliases this server accepts (sourceCode,
# lowercase targetsystem) + reverse (T1). $closure (§4.9.16.1): name,
# concept, version. Both include _format.
_TRANSLATE_KNOWN_PARAMS = frozenset(
    ("url", "conceptMapVersion", "system", "code", "sourceCode",
     "targetSystem", "targetsystem", "source", "targetCode", "reverse",
     "coding", "codeableConcept", "_format"),
)
_CLOSURE_KNOWN_PARAMS = frozenset(
    ("name", "concept", "version", "_format"),
)
# EV05-QA-04 (2026-11-12): the TS-17/U3 unknown-param rejection family never
# covered the two custom operations — FastAPI silently drops undeclared
# Query params, so ?bogusParam=1 200'd on both. Declared params + _format.
_SEARCH_KNOWN_PARAMS = frozenset(
    ("query", "system", "count", "searchMode", "resultTypes", "_format"),
)
_EXTRACT_KNOWN_PARAMS = frozenset(
    ("text", "format", "nerLabels", "resultTypes", "mode", "minGrade",
     "annotationFields", "includeNegated", "includeUncertain",
     "includeHistorical", "includeFamily", "_format"),
)


def subsumption_sources_of(engine: LocalDuckDBEngine) -> frozenset[str]:
    """Sources whose hierarchy rows the served database holds.

    Decides which code systems ``/fhir/metadata?mode=terminology`` promises
    ``$subsumes`` for. Computed at startup, while the engine has no other
    user: under a small memory profile one probe of the raw relationship
    table takes seconds, and no request should wait behind that.
    """
    return frozenset(
        source
        for source in SYSTEM_TO_FHIR_URI
        if source not in PSEUDO_SYSTEM_SOURCES and engine.has_hierarchy(source)
    )


def _body_diagnostic(error: dict[str, Any]) -> str:
    """Diagnostics for a request body FastAPI could not read as the body model.

    ``error`` is one ``RequestValidationError`` entry whose ``loc`` starts
    with ``body``: a missing body, bytes that are not JSON, a JSON value of
    the wrong shape, or a member that failed its own validation.
    """
    location = [str(part) for part in error.get("loc", [])]
    message = error.get("msg", "Invalid request")
    kind = error.get("type", "")
    # The parser's position is not a path into the body: say why it stopped.
    if kind == "json_invalid":
        detail = (error.get("ctx") or {}).get("error") or message
        return f"Request body is not valid JSON: {detail}"
    if kind == "missing":
        return (
            "Request body is required for this POST request "
            "(a FHIR resource in JSON form)."
        )
    if kind in ("dict_type", "model_attributes_type"):
        return "Request body must be a JSON object (a FHIR resource)."
    if len(location) > 1:
        return f"Request body {'.'.join(location[1:])}: {message}"
    return f"Request body: {message}"


def fhir_parameter_entries(body: dict[str, Any]) -> list[Any]:
    """``parameter`` entries of a FHIR Parameters body, read defensively.

    The one iteration boundary for every reader of a Parameters body (the
    nested ``_parameter_entries`` inside ``create_fhir_app`` delegates here).
    Absent, JSON null, and non-array ``parameter`` values all read as "no
    entries": iterating them raised TypeError that reached the client as a
    bare 500. Per-entry shape guards stay with each reader.
    """
    if not isinstance(body, dict):
        return []
    raw = body.get("parameter")
    return raw if isinstance(raw, list) else []


def _coding_array(codeable_concept: dict[str, Any]) -> list[Any]:
    """``coding`` entries of a client-supplied CodeableConcept, read defensively.

    Absent, JSON null, and non-array ``coding`` values read as "no codings"
    for the same reason as ``fhir_parameter_entries``: iterating a non-array
    raised TypeError that reached the client as a bare 500.
    """
    raw = codeable_concept.get("coding")
    return raw if isinstance(raw, list) else []


def _parameter_names_present(body: dict[str, Any]) -> set[str]:
    """Names of every parameter entry in a FHIR Parameters body.

    _parse_parameters only extracts string-typed scalars (per QC-245,
    valueBoolean is deliberately dropped there). The EA/EB/H3 body
    checks need to SEE boolean/date-typed params to reject or honor
    them — this flattens every entry's ``name`` regardless of value
    type.
    """
    names: set[str] = set()
    for param in fhir_parameter_entries(body):
        if isinstance(param, dict) and "name" in param:
            names.add(str(param["name"]))
    return names


def _raw_parameter_value(body: dict[str, Any], name: str) -> Any:
    """First raw value[x] of a named parameter in a FHIR Parameters body."""
    for param in fhir_parameter_entries(body):
        if (
            isinstance(param, dict)
            and param.get("name") == name
        ):
            for k, v in param.items():
                if k.startswith("value"):
                    return v
    return None


def reject_unknown_query_params(
    request: Request, known: frozenset[str], operation: str,
    *, known_prefixes: tuple[str, ...] = (),
) -> None:
    """400 on query params the operation does not declare (EA fix).

    FastAPI silently drops undeclared Query params; this re-examines
    the raw query string so unknown or unsupported-but-declared params
    fail loudly per §4.9.2 instead of 200-ignoring.

    ``known_prefixes`` admits token-valued sub-forms (e.g. R4 $lookup
    ``property`` accepts dotted sub-selectors like ``property.code``).
    """
    unknown = {
        name for name in set(request.query_params) - known
        if not any(name.startswith(pfx) for pfx in known_prefixes)
    }
    if unknown:
        raise ValueError(
            f"Unknown or unsupported {operation} parameter(s): "
            f"{', '.join(sorted(unknown))}. Supported: "
            f"{', '.join(sorted(known - {'_format'}))}."
        )


def closure_name_missing(name: Any) -> bool:
    """True when a ``$closure`` ``name`` is absent or blank.

    One rule for the direct route and the batch dispatcher (EV5693-3): an
    explicitly blank value is "not given" (QC-395's rule), so ``name='  '``
    is refused like an empty one instead of opening a closure nobody can
    name again.
    """
    return not isinstance(name, str) or not name.strip()


def reject_unsupported_closure_params(request: Any, body: dict[str, Any]) -> None:
    """Raise ``ValueError`` for a ``$closure`` parameter this server does not declare.

    One check for the direct POST route and the batch dispatcher
    (EV5661-1: the batch accepted ``code``, ``system`` and any unknown name,
    dropped them and initialised the closure where the direct route answered
    400). A typo'd name otherwise falls into the reset branch and wipes the
    closure (TS-19 W4). Query names first, then body names, as on the direct
    route. ``request`` carries ``query_params``.
    """
    reject_unknown_query_params(request, _CLOSURE_KNOWN_PARAMS, "$closure")
    unknown_body = _parameter_names_present(body) - _CLOSURE_KNOWN_PARAMS
    if unknown_body:
        raise ValueError(
            f"Unsupported $closure parameter(s): "
            f"{', '.join(sorted(unknown_body))}. This server declares "
            "name, concept, version."
        )


# The search services the FHIR apps alive in this process have put in the
# singleton, oldest first. One app's lifespan must not undo another's.
_search_installs: list[dict[str, Any]] = []
_search_installs_lock = threading.Lock()
_search_install_base: Any = None


def _claim_search_service(install: Callable[[], Any]) -> dict[str, Any]:
    """Record what the singleton held, then let an app's lifespan replace it
    through ``install``."""
    global _search_install_base
    with _search_installs_lock:
        if not _search_installs:
            _search_install_base = _search_service_module._service
        entry: dict[str, Any] = {
            "service": None,
            "prior": _search_service_module._service,
            "live": True,
        }
        _search_installs.append(entry)
    try:
        entry["service"] = install()
    except BaseException:
        # CR-017: a failed install must not stay recorded as a live app's.
        with _search_installs_lock:
            _search_installs.remove(entry)
        raise
    return entry


def _release_search_service(entry: dict[str, Any]) -> None:
    """Record that the app that made ``entry`` stopped; put its predecessor
    back only while it is still the current service (EV5665-1: with two
    apps alive in one process, the first to stop put back what it had found
    and dropped the live app's service)."""
    with _search_installs_lock:
        entry["live"] = False
        for other in _search_installs:
            if other is not entry and other["prior"] is entry["service"]:
                other["prior"] = entry["prior"]
        _search_installs.remove(entry)
        if not _search_installs:
            _search_service_module._service = _search_install_base
        elif _search_service_module._service is entry["service"]:
            _search_service_module._service = entry["prior"]


# The closure names each live FHIR app has used in the process-wide closure
# manager (CR-003). A table is dropped when the last app that used it stops.
_closure_users: dict[str, set[object]] = {}
_closure_users_lock = threading.Lock()


def _note_closure_use(app: object, name: str) -> None:
    with _closure_users_lock:
        _closure_users.setdefault(name, set()).add(app)


def _release_closures(app: object) -> None:
    """Drop the closure tables only this app still used (EV5641-1: they must
    not be inherited; CR-003: a live app's tables must stay)."""
    from medterm4ds.engines.fhir.closure import get_closure_manager

    with _closure_users_lock:
        released = []
        for name, users in _closure_users.items():
            if app in users:
                users.discard(app)
                if not users:
                    released.append(name)
        for name in released:
            del _closure_users[name]
        manager = get_closure_manager()
        for name in released:
            manager.drop(name)


def _terminology_lexical_dir() -> Path | None:
    """Lexical family dir of a locally present terminology release, if any.

    Read-only probe (no download) used by the startup banner so a
    fresh install serving from the ``fhir4ds/terminology`` release is
    reported as available instead of warning about the absent legacy
    directory.
    """
    try:
        from medterm4ds.services.search import _resolve_terminology
    except ImportError:
        return None
    term = _resolve_terminology(download=False)
    if term is None:
        return None
    return term.lexical if term.lexical.is_dir() else None


def _load_bm25_indexes(search_dir: str | None) -> dict[str, Any]:
    """Probe the BM25 search index directory and report what's available.

    Does NOT load indexes into a module global — services.search.SearchService
    owns the indexes now (single source of truth, shared across all four
    surfaces). This function just produces a summary dict so the startup
    banner can tell operators what's available and what's missing.

    search_dir None (AMUX-44) means the operator did not pin
    MEDTERM4DS_SEARCH_INDEX_DIR: report from the terminology release when
    present (the fresh-install first-use path provisions it), else from the
    cache-derived default lexical dir. An explicit dir is reported as-is.
    """
    expected = ("condition", "lab", "medication", "procedure", "vaccine", "body_structure")
    if search_dir is None:
        term_dir = _terminology_lexical_dir()
        if term_dir is not None:
            loaded = [c for c in expected if (term_dir / f"{c}.json").exists()]
            if loaded:
                logger.info(
                    "  BM25 from terminology release: %s (%s)",
                    ", ".join(loaded), term_dir,
                )
                return {
                    "loaded": loaded,
                    "missing": [c for c in expected if c not in loaded],
                    "flat_format": [],
                    "dir": str(term_dir),
                }
        search_dir = str(cache_dir() / "lexical")
    search_path = Path(search_dir)
    if not search_path.is_dir():
        term_dir = _terminology_lexical_dir()
        if term_dir is not None:
            loaded = [c for c in expected if (term_dir / f"{c}.json").exists()]
            if loaded:
                logger.info(
                    "  BM25 from terminology release: %s (%s)",
                    ", ".join(loaded), term_dir,
                )
                return {
                    "loaded": loaded,
                    "missing": [c for c in expected if c not in loaded],
                    "flat_format": [],
                    "dir": str(term_dir),
                }
        logger.warning(
            "BM25 search index directory not found: %s "
            "(set MEDTERM4DS_SEARCH_INDEX_DIR to enable $search lexical/hybrid)",
            search_dir,
        )
        return {"loaded": [], "missing": list(expected), "flat_format": [], "dir": search_dir}

    loaded: list[str] = []
    missing: list[str] = []
    flat_format: list[str] = []
    for category in expected:
        json_path = search_path / f"{category}_bm25.json"
        if json_path.exists() and not json_path.is_file():
            # EV5675-A1: opening a FIFO or a socket waits for a writer or
            # a peer; the lifespan would never finish (_PatientFriendlyCache
            # .load refuses the same shape, EV5675-5).
            logger.warning(
                "BM25 index %s is not a regular file — $search lexical/hybrid "
                "runs without the %s index.",
                json_path, category,
            )
            missing.append(category)
            continue
        if not json_path.is_file():
            missing.append(category)
            continue
        try:
            with json_path.open() as f:
                index = json.load(f)
            if isinstance(index, dict) and "postings" in index:
                loaded.append(category)
                logger.info("  BM25 %s: %d records", category, index.get("num_records", 0))
            elif isinstance(index, list):
                loaded.append(category)
                flat_format.append(category)
                logger.info("  BM25 %s: %d records (flat)", category, len(index))
        except (json.JSONDecodeError, OSError):
            logger.exception("Failed to load BM25 index: %s", json_path)
            missing.append(category)

    return {"loaded": loaded, "missing": missing, "flat_format": flat_format, "dir": search_dir}


class _PatientFriendlyCache:
    """Per-app cache of patient-friendly JSON data.

    Was a module-global dict — moved to a class so multiple FHIR apps in one
    process get independent caches (test isolation, multi-tenant). Loaded
    once at startup, read on every $lookup.
    """

    def __init__(self) -> None:
        self._data: dict[str, dict[str, dict[str, Any]]] = {}

    def load(self, db_path: Path) -> dict[str, Any]:
        """Load patient_friendly JSONs. Returns a summary dict for the banner.

        One slot per registered code system (``SYSTEM_TO_FHIR_URI``) and per
        artifact label (``_SAB_LABEL_TO_SOURCE``), so a source added to the
        registry is loaded or reported missing. CR-009/021: a hand-kept list
        omitted cpt/hcpcs/icd10pcs whose JSONs exist; EV5643-2: it then
        omitted ATC/ICD10/ICD9CM/NDC, whose artifacts were invisible.
        A file is stored under the source its name means: the artifacts
        write ``icd10`` for ICD-10-CM (QA-043, architect QC-01).
        """
        # AMUX-44: env var -> cache-derived reports root -> loud WARNING when
        # missing (the historical /mnt/d default silently disabled patient-
        # friendly enrichment everywhere except the author's machine).
        baseline = Path(
            env_pin("MEDTERM4DS_FHIR4PX_BASELINE")
            or DEFAULT_FHIR4PX_BASELINE_DIR
        )
        if not baseline.is_dir():
            logger.warning(
                "Patient-friendly baseline dir %s does not exist - "
                "$lookup patient-friendly enrichment will be OFF. Set "
                "MEDTERM4DS_FHIR4PX_BASELINE to the directory containing "
                "patient_friendly_<source>.json to enable it.",
                baseline,
            )
        sources = _patient_friendly_artifact_names()
        # Ordered sets: the source a file serves (icd10cm for the icd10
        # label) is what is reported, and two files can serve one source.
        loaded_by_source: dict[str, None] = {}
        missing_by_source: dict[str, None] = {}
        for source_lower in sources:
            served = _SAB_LABEL_TO_SOURCE.get(
                source_lower, source_lower.upper()
            ).lower()
            json_path = baseline / f"patient_friendly_{source_lower}.json"
            if json_path.exists() and not json_path.is_file():
                # EV5675-5: opening a FIFO or a socket waits for a writer
                # or a peer; the lifespan would never finish.
                logger.warning(
                    "Patient-friendly JSON %s is not a regular file — "
                    "patient-friendly custom properties will be skipped for "
                    "%s.",
                    json_path, source_lower,
                )
                missing_by_source[served] = None
                continue
            if json_path.exists():
                try:
                    with json_path.open() as f:
                        data = json.load(f)
                except (
                    json.JSONDecodeError, UnicodeDecodeError, OSError, RecursionError,
                ) as exc:
                    # EV5642-4: nesting past the recursion limit is as
                    # unreadable a file as a truncated one.
                    # CR-004/CR-015: this failure degrades $lookup output
                    # (no patient-friendly custom properties for this source).
                    # GLOBAL_RULES "Silent Fallbacks" requires WARNING+ for
                    # output-degrading failures; the prior INFO-level swallow
                    # made corrupted artifacts invisible to operators.
                    logger.warning(
                        "Could not parse patient_friendly JSON %s (%s: %s) — "
                        "patient-friendly custom properties will be skipped for %s. "
                        "Re-generate the artifact to restore enrichment.",
                        json_path, type(exc).__name__, exc, source_lower,
                    )
                    missing_by_source[served] = None
                    continue
                if not isinstance(data, dict):
                    # EV1510-1: valid JSON that is not a code -> entry object.
                    # Stored anyway, the source was reported as loaded and
                    # then every $lookup for it failed in get().
                    logger.warning(
                        "Patient-friendly JSON %s is not an object mapping "
                        "codes to entries (got %s) — patient-friendly custom "
                        "properties will be skipped for %s. Re-generate the "
                        "artifact to restore enrichment.",
                        json_path, type(data).__name__, source_lower,
                    )
                    missing_by_source[served] = None
                    continue
                # EV5675-3: two names can serve one source (icd10 and
                # icd10cm). The files hold codes of one vocabulary, so
                # both are kept; the later name used to replace the earlier
                # one with no log.
                held = self._data.get(served)
                if held is None:
                    self._data[served] = data
                else:
                    for artifact_code in data:
                        if artifact_code in held:
                            logger.warning(
                                "%s replaces %r of an earlier file for %s.",
                                json_path.name, artifact_code, served,
                            )
                    held.update(data)
                loaded_by_source[served] = None
            else:
                missing_by_source[served] = None
        loaded = list(loaded_by_source)
        # CR-006: two files can serve one source (icd10 and icd10cm both
        # mean ICD-10-CM). The source is missing only when none of them
        # loaded; it used to be listed as loaded AND missing.
        missing = [source for source in missing_by_source if source not in loaded_by_source]
        return {"loaded": loaded, "missing": missing, "dir": str(baseline)}

    def get(self, source: str, code: str) -> dict[str, Any] | None:
        """Look up pre-computed patient-friendly data for a code."""
        return self._data.get(source.lower(), {}).get(code)


def _patient_friendly_artifact_names() -> tuple[str, ...]:
    """The ``patient_friendly_<name>.json`` files the loader looks for."""
    names = {source.lower() for source in SYSTEM_TO_FHIR_URI} - {
        source.lower() for source in PSEUDO_SYSTEM_SOURCES
    }
    return tuple(sorted(names | set(_SAB_LABEL_TO_SOURCE)))


_PF_STRING_FIELDS = ("name", "match_type", "canonical_code", "canonical_system", "tty")
# The fields emitted as a code (the property part's value for ``tty`` is
# the engine's); ``name`` is a display and ``canonical_system`` a label.
_PF_CODE_FIELDS = ("match_type", "canonical_code", "tty")


def _malformed_patient_friendly_entry(entry: object) -> str | None:
    """Say why a patient-friendly cache entry cannot enrich a ``$lookup``.

    An entry is an object whose consumed fields are strings or null. Returns
    a description of the first violation, or ``None`` when the entry is
    usable (``None`` itself means "no entry").
    """
    if entry is None:
        return None
    if not isinstance(entry, dict):
        return f"expected an object, got {type(entry).__name__}"
    for field in _PF_STRING_FIELDS:
        value = entry.get(field)
        if value is not None and not isinstance(value, str):
            return f"{field} must be a string, got {type(value).__name__}"
    for field in _PF_CODE_FIELDS:
        value = entry.get(field)
        # EV5675-2: a code has no leading or trailing whitespace (R4
        # datatypes.html, ``code``); a padded value is not one a client
        # can compare.
        if isinstance(value, str) and value.strip() and value != value.strip():
            return f"{field} has leading or trailing whitespace, got {value!r}"
    return None


def _log_startup_banner(
    settings: FhirApiSettings,
    bm25_summary: dict[str, Any],
    pf_summary: dict[str, Any],
) -> None:
    """Print a clear startup banner: what's available, what's missing, and how to enable it."""
    logger.info("=" * 72)
    logger.info("medterm4ds FHIR Terminology Server starting up")
    logger.info("  Database: %s", settings.db_path)

    bm25_loaded = bm25_summary.get("loaded", [])
    bm25_missing = bm25_summary.get("missing", [])
    if bm25_loaded:
        logger.info(
            "  BM25 search indexes: %d category/categories loaded %s",
            len(bm25_loaded), tuple(bm25_loaded),
        )
        logger.info("    → $search lexical and hybrid modes AVAILABLE")
    else:
        logger.warning(
            "  BM25 search indexes: NONE loaded (looked in %s)",
            bm25_summary.get("dir"),
        )
        # QC2-A11: distinguish the two contracts. UNPINNED (no env): the
        # $search gate auto-provisions the terminology release on first
        # request — no operator action, no 503. PINNED: the gate 503s
        # until the operator points the pin at real files.
        if env_pin("MEDTERM4DS_SEARCH_INDEX_DIR") is None:
            logger.info(
                "    → no BM25 dir pinned: $search lexical/hybrid will "
                "auto-provision the terminology release on first use",
            )
        else:
            logger.warning(
                "    → $search lexical/hybrid will return 503. "
                "Set MEDTERM4DS_SEARCH_INDEX_DIR to the directory containing "
                "<category>_bm25.json files.",
            )
    if bm25_missing and bm25_loaded:
        logger.info("    (missing categories: %s)", tuple(bm25_missing))

    # Semantic engine availability is checked lazily; report it without loading the model.
    # Narrow the except to OSError/ImportError so real config bugs (e.g. partial install
    # with model dir present but torch missing) surface as real tracebacks instead of
    # being silently swallowed as "model not found".
    sem_available = False
    sem_error: BaseException | None = None
    try:
        from medterm4ds.engines.fhir.semantic import get_semantic_engine
        sem_available = get_semantic_engine().is_available
    except (OSError, ImportError) as exc:
        sem_error = exc
    except Exception as exc:  # pragma: no cover — surface unexpected errors loudly
        logger.exception(
            "Unexpected error while probing SapBERT availability; "
            "treating semantic mode as unavailable.",
        )
        sem_error = exc
    if sem_available:
        logger.info("  SapBERT embedding model: available at MEDTERM4DS_EMBEDDING_MODEL_DIR")
        logger.info("    → $search semantic mode AVAILABLE")
    elif sem_error is not None:
        logger.warning(
            "  SapBERT embedding model: unavailable (%s: %s). "
            "Fix the underlying error or set MEDTERM4DS_EMBEDDING_MODEL_DIR.",
            type(sem_error).__name__, sem_error,
        )
    else:
        # QC2-A11: unpinned means first-use provisioning resolves the
        # model from the terminology release; only a pinned-but-missing
        # dir needs operator action.
        if env_pin("MEDTERM4DS_EMBEDDING_MODEL_DIR") is None:
            logger.info(
                "  SapBERT embedding model: not loaded yet. "
                "Unpinned → $search semantic mode will provision from the "
                "terminology release on first use.",
            )
        else:
            logger.warning(
                "  SapBERT embedding model: not found. "
                "Set MEDTERM4DS_EMBEDDING_MODEL_DIR to enable $search semantic mode.",
            )

    pf_loaded = pf_summary.get("loaded", [])
    pf_missing = pf_summary.get("missing", [])
    if pf_loaded:
        logger.info(
            "  Patient-friendly names: %d source(s) loaded %s",
            len(pf_loaded), tuple(pf_loaded),
        )
    if pf_missing:
        logger.info(
            "  Patient-friendly names: missing for %d source(s) %s "
            "(looked in %s; set MEDTERM4DS_FHIR4PX_BASELINE to override)",
            len(pf_missing), tuple(pf_missing), pf_summary.get("dir"),
        )

    _ready_host = env_str("MEDTERM4DS_API_HOST", "127.0.0.1")
    _ready_port = fhir_api_port()
    logger.info("FHIR API ready on %s:%d", _ready_host, _ready_port)
    logger.info("  Tunable env vars (set before startup):")
    logger.info("    FHIR_VS_MAX_DEPTH=%s   (cap on $expand?fhir_vs=isa descendant depth)", os.getenv("FHIR_VS_MAX_DEPTH", "5"))
    logger.info("    MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS=%s   (cap on $extract input length)", MAX_EXTRACT_TEXT_CHARS)
    logger.info("    MEDTERM4DS_FHIR_API_PORT  | MEDTERM4DS_API_HOST  (bind config)")
    logger.info("    MEDTERM4DS_MEMORY_PROFILE | MEDTERM4DS_MEMORY_LIMIT | MEDTERM4DS_THREADS  (engine; shared contract with MCP)")
    logger.info("    MEDTERM4DS_SOURCES | MEDTERM4DS_PREPARE_CACHE | MEDTERM4DS_TEMP_DIR | MEDTERM4DS_QUERY_CHUNK_SIZE  (engine; shared contract with MCP)")
    logger.info("    MEDTERM4DS_SEARCH_INDEX_DIR | MEDTERM4DS_EMBEDDING_MODEL_DIR  (search assets)")
    logger.info("    MEDTERM4DS_FHIR4PX_BASELINE  (patient_friendly JSONs dir)")
    logger.info("=" * 72)


try:
    import duckdb
    from fastapi import FastAPI, Query, Request
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse, Response
    from starlette.exceptions import HTTPException as StarletteHTTPException
except ImportError:
    FastAPI = None  # type: ignore[assignment,misc]


def coding_pair(coding: dict[str, Any]) -> tuple[str, str] | None:
    """``(system, code)`` of a Coding whose system and code are strings.

    FHIR R4 types both as ``string``. A value of any other type is not a
    coding the client sent; it used to be ``str()``-coerced and looked up as
    a code nobody wrote (``"['E11.9']"``).
    """
    system = coding.get("system")
    code = coding.get("code")
    if isinstance(system, str) and isinstance(code, str) and system.strip() and code.strip():
        return system, code
    return None


def _compose_system(block: dict[str, Any]) -> str:
    """``system`` of a ValueSet compose include/exclude block.

    An absent or JSON null ``system`` reads as "" (a system-less block).
    Any other non-string is refused: forwarded as a URI it reached the
    canonical-URI resolver as a number or a list and failed with a bare 500.
    A ``ValueError`` here is rendered as a 400 OperationOutcome by the
    ``$expand`` callers (the QC-252 contract for unresolvable systems).
    """
    system = block.get("system")
    if system is None:
        return ""
    if not isinstance(system, str):
        raise ValueError(
            "ValueSet.compose include/exclude system must be a string URI; "
            f"got {type(system).__name__}."
        )
    return system


def fhir_api_port() -> int:
    """The port the FHIR API listens on: MEDTERM4DS_FHIR_API_PORT, 1-65535.

    One reader for the startup banner, the advertised address and the
    server's bind call, so an unusable value is the same named error at
    startup and never a raw ValueError or a 500 at /fhir/metadata.
    """
    return env_port("MEDTERM4DS_FHIR_API_PORT", DEFAULT_PORT)


def deployment_base_url() -> str:
    """The address configured for this deployment, without the FHIR path.

    ``MEDTERM4DS_API_HOST`` is the address clients call: a host, a host with
    a port, or a URL that may carry a path prefix. A host without a scheme
    takes ``MEDTERM4DS_API_SCHEME`` (http by default) and, unless it names a
    port itself, ``MEDTERM4DS_FHIR_API_PORT``. A URL that names no port takes
    that variable too, with one exception: an https URL is used as written
    when the variable is not set, because the server's default port is not
    one a client would reach with TLS.

    Anything a client could not call raises a ValueError that names the
    variable. The value is not repeated in the message: a URL may carry a
    userinfo, and that may hold a secret.
    """
    host = env_str("MEDTERM4DS_API_HOST", "127.0.0.1")
    scheme = env_str("MEDTERM4DS_API_SCHEME", "http").lower()
    if scheme not in ("http", "https"):
        # EV5660-2: anything else was spliced in front of the host and
        # advertised ('https://x' + example.com -> 'https://x:8001//example.com').
        raise ValueError(
            "MEDTERM4DS_API_SCHEME must be http or https."
        )

    def unusable() -> ValueError:
        return ValueError(
            "MEDTERM4DS_API_HOST must be an http or https server address, "
            "such as fhir.example.org, fhir.example.org:8443 or "
            "https://fhir.example.org/prefix, without userinfo, query or "
            "fragment."
        )

    try:
        parts = urlsplit(host if "://" in host else f"{scheme}://{host}")
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        raise unusable() from None
    if port is not None and not 1 <= port <= 65535:
        # EV5660-2: a port the server itself refuses (MEDTERM4DS_FHIR_API_PORT
        # is read with the same bounds) was advertised as part of the host.
        raise unusable()
    if (
        parts.scheme not in ("http", "https")
        or not hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or any(character.isspace() for character in host)
    ):
        raise unusable()
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    path = parts.path.rstrip("/")
    if port is not None:
        return f"{parts.scheme}://{netloc}:{port}{path}"
    if "://" in host and parts.scheme == "https" and env_str("MEDTERM4DS_FHIR_API_PORT") is None:
        return f"{parts.scheme}://{netloc}{path}"
    return f"{parts.scheme}://{netloc}:{fhir_api_port()}{path}"


def _authority(value: str) -> str | None:
    """``host`` or ``host:port`` as a URL authority, or None.

    The forwarded host a proxy writes should be an authority. Anything else
    (a scheme, a path, a userinfo, a port that is not a number) is not an
    address and is ignored rather than advertised.
    """
    try:
        parts = urlsplit(f"//{value}")
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if (
        not hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path
        or parts.query
        or parts.fragment
        or any(character.isspace() for character in value)
    ):
        return None
    host = f"[{hostname}]" if ":" in hostname else hostname
    return f"{host}:{port}" if port is not None else host


def _is_wildcard_host(host: str) -> bool:
    """True for a bind-all address (0.0.0.0, ::): nobody can call it."""
    try:
        # A bare :: is bracketed: as written it does not parse as an authority.
        authority = "[::]" if host.strip() == "::" else host
        hostname = urlsplit(authority if "://" in authority else f"//{authority}").hostname
    except ValueError:
        # Not an address at all; deployment_base_url() reports it.
        return False
    return hostname in ("", "0.0.0.0", "::")


def expand_intensional_value_set(
    engine: Any, value_set: dict[str, Any], count: int = 1000,
    *, include_retired: bool = False,
) -> list[dict[str, Any]]:
    """Expand a ValueSet with compose.include/exclude rules.

    Public entry point for intensional ValueSet expansion. Used by both
    the FHIR HTTP handler (via the nested _expand_intensional wrapper)
    and the Terminology.expand_intensional facade method.

    Supports:
    - Explicit concept lists (compose.include[].concept)
    - is-a / descendent-of filters via BFS (bounded by FHIR_VS_MAX_DEPTH)
    - System-only includes (whole code system, count-capped — QC-243)
    - compose.exclude (removes codes from the expansion, scoped to the
      exclude block's own system — QC-244 — and honoring intensional
      exclude filters — QC-242)

    ``include_retired=True`` (the FHIR ``activeOnly=false`` semantics)
    includes retired/editorial-suppressed concepts in the is-a /
    descendent-of walks, the exclusion walks, and the system-only
    enumeration. Default active-only.

    Raises:
        ValueError: On an unresolvable compose system URI (QC-252 — the
            POST compose path must reject fabricated concepts for unknown
            systems the same way the GET ``system=`` parameter does) or a
            null/empty ``concept[].code`` (QC-246 — FHIR R4 Coding.code is
            1..1; ``str(None) == 'None'`` previously fabricated a concept).

    Returns ``(deduped, depth_cap_hit)`` where *deduped* is a list of
    ``{"system": str, "code": str, "display": str}`` dicts (deduplicated,
    NOT truncated — callers truncate as needed). Callers needing FHIR
    response shape should wrap with ``build_valueset_expand``.
    """

    def _resolve_compose_system(system_uri: str) -> str:
        # QC-252 (MEDIUM): the previous ``fhir_uri_to_system(x) or x`` fallback
        # treated ANY unresolvable system string as an internal source name, so
        # compose.include[{system: 'http://example.org/nope', concept: [...]}]
        # fabricated contains entries whose display was the code string — while
        # the GET surface 400s on the same URI. Mirror the GET contract: an
        # include/exclude system MUST resolve via the FHIR URI registries or be
        # a known internal source name; anything else raises.
        source = fhir_uri_to_system(system_uri)
        if source is not None:
            return source
        if system_uri in SYSTEM_TO_FHIR_URI:
            return system_uri
        raise ValueError(
            f"Unrecognized code system URI in ValueSet.compose: {system_uri!r}. "
            "Known systems: " + ", ".join(sorted(SYSTEM_TO_FHIR_URI.values()))
        )

    compose = value_set.get("compose", {})
    if not isinstance(compose, dict):
        compose = {}
    max_depth = _resolve_max_depth()
    contains: list[dict[str, Any]] = []
    depth_cap_hit = False

    # EV06-SKEPTIC-3: non-list ``include`` container guard (10th-PROMOTED
    # -pattern container boundary — a non-list value raised TypeError at
    # the for statement itself).
    compose_includes = compose.get("include")
    if not isinstance(compose_includes, list):
        compose_includes = []
    for include in compose_includes:
        if not isinstance(include, dict):
            continue
        inc_system = _compose_system(include)
        # QC-252 validation applies only when the block DECLARES a system.
        # A system-less include is the FHIR R4 §4.9.9 ``valueSet`` import
        # form (or a version-only include) — unimplemented here (CF-
        # SKEPTIC-VS01-04 carry-forward), silently ignored as before,
        # NOT a 400.
        source = _resolve_compose_system(inc_system) if inc_system else ""
        canonical_inc = canonical_system_uri(inc_system, source=source or None)

        # Explicit concept list
        if "concept" in include:
            # EV06-SKEPTIC-3: the per-entry isinstance(concept, dict)
            # guards exist, but the CONTAINER was unguarded — a non-list
            # ``concept`` value (42, "x") raised TypeError at the for
            # statement itself (500 + text/plain). 10th-PROMOTED-pattern
            # container boundary: treat a non-list container as absent.
            inc_concepts = include.get("concept")
            if not isinstance(inc_concepts, list):
                inc_concepts = []
            for concept in inc_concepts:
                if not isinstance(concept, dict):
                    continue
                # QC-246 (MEDIUM): a null/empty code previously became
                # ``str(None) == 'None'`` / '' and passed through as a
                # fabricated contains entry. Coding.code is 1..1 — reject.
                raw_code = concept.get("code")
                if not isinstance(raw_code, str) or not raw_code.strip():
                    # A value of another type is not a code: str() made a
                    # contains entry out of "{'a': 1}".
                    raise ValueError(
                        "compose.include[].concept[].code must be a non-empty "
                        "string (FHIR R4 Coding.code is 1..1); got "
                        f"{raw_code!r}."
                    )
                code_str = raw_code
                display = concept.get("display") or ""
                if not isinstance(display, str):
                    raise ValueError(
                        "compose.include[].concept[].display must be a string "
                        f"when present (FHIR R4 Coding.display is a string); "
                        f"got {type(display).__name__}."
                    )
                if not display and code_str:
                    concept_infos = get_code_infos(
                        [CodeRef(source, code_str)], engine=engine,
                    )
                    if concept_infos and concept_infos[0]:
                        display = concept_infos[0].name or code_str
                    else:
                        display = code_str
                contains.append({
                    "system": canonical_inc,
                    "code": code_str,
                    "display": display,
                })

        # System-only include (QC-243, MEDIUM): ``compose.include[{system}]``
        # with no concept list and no filter means "all codes in the code
        # system" — the same semantics as the implicit value set URL
        # ``<system>/vs`` (FHIR R4 §4.7.3.1). The previous code appended
        # nothing, returning a silently-empty expansion. Count-bounded
        # enumeration (LIMIT count + 1) so the caller's count_limited
        # detection sees the truncation; displays resolved via ONE batched
        # get_code_infos call (not per-code — QC-248 pattern).
        elif not include.get("filter") and source:
            # QC-291/293 (MEDIUM): ORDER BY CODE — without it DuckDB's
            # parallel scan order yielded a DIFFERENT random sample per call,
            # breaking reproducibility and offset paging (FHIR R4 §4.9.2
            # assumes stable iteration). QC-296 (HIGH): MTHU####### codes
            # under SAB='LNC' are UMLS-Metathesaurus surrogates for
            # unpublished LOINC part concepts — they do not exist in real
            # LOINC and must not be emitted as http://loinc.org members.
            # The filter is scoped to LNC only: other SABs (OMIM, ICPC2*)
            # legitimately carry MTHU-prefixed codes.
            # include_retired: drop the SUPPRESS='N' restriction so the
            # activeOnly=false enumeration includes suppressed codes.
            _suppress_clause = "" if include_retired else "AND SUPPRESS = 'N' "
            rows = engine.con.execute(
                "SELECT DISTINCT CODE FROM mrconso WHERE SAB = ? "
                f"{_suppress_clause}"
                "AND (SAB != 'LNC' OR CODE NOT LIKE 'MTHU%') "
                "ORDER BY CODE LIMIT ?",
                [source, count + 1],
            ).fetchall()
            sys_codes = [code for (code,) in rows if code]
            sys_infos = get_code_infos(
                [CodeRef(source, code) for code in sys_codes], engine=engine,
            )
            for code, info in zip(sys_codes, sys_infos, strict=False):
                contains.append({
                    "system": canonical_inc,
                    "code": code,
                    "display": (info.name if info else None) or code,
                })

        # Intensional filter (is-a, descendent-of)
        # EV06-SKEPTIC-3: non-list ``filter`` container guard (same
        # container boundary as the concept list above).
        inc_filters = include.get("filter")
        if not isinstance(inc_filters, list):
            inc_filters = []
        for filt in inc_filters:
            if not isinstance(filt, dict):
                continue
            prop = filt.get("property", "")
            op = filt.get("op", "")
            val = filt.get("value", "")
            if prop == "concept" and op in ("is-a", "descendent-of"):
                root_code = str(val)
                include_root = (op == "is-a")
                if include_root:
                    root_infos = get_code_infos(
                        [CodeRef(source, root_code)], engine=engine,
                    )
                    if root_infos and root_infos[0]:
                        contains.append({
                            "system": canonical_inc,
                            "code": root_code,
                            "display": root_infos[0].name or root_code,
                        })
                descendants, layer_depth_capped = get_descendants_bfs(
                    CodeRef(source=source, code=root_code),
                    engine=engine,
                    max_depth=max_depth,
                    limit=count + 1,
                    include_retired=include_retired,
                )
                if layer_depth_capped:
                    depth_cap_hit = True
                for d in descendants:
                    contains.append({
                        "system": canonical_inc,
                        "code": d.target.code,
                        "display": d.target_display or d.target.code,
                    })
            else:
                logger.debug("Unsupported filter: property=%s op=%s", prop, op)

    # Apply excludes. QC-244 (MEDIUM): exclusion keys are (canonical system,
    # code) pairs scoped to the exclude block's OWN system — the previous
    # global code-set removed SNOMED 73211009 because an ICD-10-CM exclude
    # block listed the same digit string. FHIR R4 compose.exclude is a
    # compose-with-system construct.
    # QC-242 (HIGH): intensional exclude filters (is-a / descendent-of) are
    # expanded and removed too — the previous code read only
    # ``exclude.get('concept')`` and silently kept every code the client
    # explicitly carved out (exclusions commonly remove harmful /
    # not-applicable concepts — clinical-safety failure). The exclusion BFS
    # runs WITHOUT a row limit: unlike the include walk (count + 1 probe),
    # under-exclusion is the dangerous direction — a capped walk would
    # silently re-include truncated exclusion members. Cost is still bounded
    # by FHIR_VS_MAX_DEPTH.
    # EV06-SKEPTIC-3: non-list ``exclude`` container guard (mirror of
    # the include loop above).
    compose_excludes = compose.get("exclude")
    if not isinstance(compose_excludes, list):
        compose_excludes = []
    for exclude in compose_excludes:
        if not isinstance(exclude, dict):
            continue
        exc_system = _compose_system(exclude)
        # See the include loop: system-less blocks (valueSet imports) are
        # silently ignored, not rejected (QC-252 covers declared systems).
        exc_source = _resolve_compose_system(exc_system) if exc_system else ""
        canonical_exc = canonical_system_uri(exc_system, source=exc_source or None)
        excluded: set[tuple[str, str]] = set()
        exc_concepts = exclude.get("concept", [])
        if isinstance(exc_concepts, list):
            for c in exc_concepts:
                if not isinstance(c, dict):
                    continue
                raw = c.get("code")
                # Void entry (null/empty code): excludes nothing — skip
                # rather than fabricate a 'None' exclusion key.
                if raw is None or (isinstance(raw, str) and not raw.strip()):
                    continue
                if not isinstance(raw, str):
                    # str() made an exclusion key out of a value that is not
                    # a code; an exclusion nobody wrote must not stand.
                    raise ValueError(
                        "compose.exclude[].concept[].code must be a non-empty "
                        "string when present (FHIR R4 Coding.code is a string); "
                        f"got {raw!r}."
                    )
                excluded.add((canonical_exc, raw))
        # EV06-SKEPTIC-3: non-list ``filter`` container guard (mirror of
        # the include loop).
        exc_filters = exclude.get("filter")
        if not isinstance(exc_filters, list):
            exc_filters = []
        for filt in exc_filters:
            if not isinstance(filt, dict):
                continue
            prop = filt.get("property", "")
            op = filt.get("op", "")
            val = filt.get("value", "")
            if prop == "concept" and op in ("is-a", "descendent-of"):
                root_code = str(val)
                if op == "is-a":
                    excluded.add((canonical_exc, root_code))
                exc_descendants, _ = get_descendants_bfs(
                    CodeRef(source=exc_source, code=root_code),
                    engine=engine,
                    max_depth=max_depth,
                    include_retired=include_retired,
                )
                for d in exc_descendants:
                    excluded.add((canonical_exc, d.target.code))
            else:
                logger.debug(
                    "Unsupported exclude filter: property=%s op=%s", prop, op
                )
        if excluded:
            contains = [
                c for c in contains
                if (c.get("system", ""), c.get("code", "")) not in excluded
            ]

    # Deduplicate by (system, code)
    seen: set[tuple[str, str]] = set()
    deduped: list[dict[str, Any]] = []
    for c in contains:
        key = (c["system"], c["code"])
        if key not in seen:
            seen.add(key)
            deduped.append(c)

    return deduped, depth_cap_hit


def create_fhir_app(settings: FhirApiSettings | None = None) -> Any:
    """Create the FHIR R4 terminology FastAPI app."""
    if FastAPI is None:
        raise ImportError(
            "Install medterm4ds[fhir] to use the FHIR API: pip install medterm4ds[fhir]"
        )

    app_settings = settings or FhirApiSettings.from_env()

    @asynccontextmanager
    async def lifespan(app):
        if not app_settings.db_path.exists():
            raise RuntimeError(f"Database not found: {app_settings.db_path}")
        con = duckdb.connect(str(app_settings.db_path), read_only=True)
        # QC-390 (MEDIUM): pass the same engine override knobs the MCP
        # server honors (memory limit, temp dir, threads, chunk size) —
        # pre-fix these env vars were silently ignored on this surface.
        config = local_duckdb_config(
            app_settings.memory_profile,
            memory_limit=app_settings.memory_limit,
            temp_directory=app_settings.temp_directory,
            threads=app_settings.threads,
            query_chunk_size=app_settings.query_chunk_size,
        )
        engine = LocalDuckDBEngine(con, config=config)
        if app_settings.prepare_cache:
            # QC-472: create_indexes follows MEDTERM4DS_CACHE_INDEXES
            # (default False) instead of a hardcoded False — the FHIR
            # surface was the only one ignoring the documented knob.
            engine.prepare_cache(
                app_settings.sources, create_indexes=app_settings.cache_indexes
            )
        # Per-app executors. DB work serializes on one worker (DuckDB Python
        # connections aren't thread-safe under concurrent use). NER work also
        # serializes on one worker because medspaCy pipelines aren't
        # thread-safe. The two are separate so a slow $extract doesn't block
        # $lookup, $validate-code, etc. — and neither blocks the event loop,
        # so /health and /fhir/metadata stay responsive.
        db_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fhir-db")
        ner_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fhir-ner")
        app.state.con = con
        app.state.engine = engine
        app.state.db_executor = db_executor
        app.state.ner_executor = ner_executor
        app.state.subsumption_sources = subsumption_sources_of(engine)
        app.state.ready = True
        # Load optional search + patient-friendly caches and print a startup banner.
        bm25_summary = _load_bm25_indexes(app_settings.search_index_dir)
        pf_cache = _PatientFriendlyCache()
        pf_summary = pf_cache.load(app_settings.db_path)
        app.state.patient_friendly_cache = pf_cache
        # Configure the SearchService singleton with FHIR's settings. Without
        # this, the singleton would lazily initialize from env vars on first
        # $search call — fine in production but breaks test isolation (one
        # test's loaded indexes pollute the next test's "should be 503" case).
        from medterm4ds.services.search import configure_search_service
        # EV05-QA-02: remember the pre-existing singleton so shutdown can
        # restore it. Without the restore, this app's pinned index dir
        # (a nonexistent dir in test fixtures) poisons every later
        # get_search_service() consumer in the same process — an
        # order-dependent failure of tests/test_extraction.py gates.
        _search_install = _claim_search_service(
            lambda: configure_search_service(
                search_index_dir=app_settings.search_index_dir
            )
        )
        app.state.athena_views = AthenaViews()
        app.state.stopping = False
        _log_startup_banner(app_settings, bm25_summary, pf_summary)
        try:
            yield
        finally:
            # From here a lane call answers 503 instead of running (see
            # _run_lane). The call already running is served to the end.
            app.state.stopping = True
            app.state.ready = False
            # EV05-QA-02: restore the singleton this app replaced (None when
            # there was none — lazy rebuild from env on next use).
            _release_search_service(_search_install)
            # wait=True so the in-flight DuckDB / NER call finishes before
            # con.close() runs; a call still queued answers 503 on the lane.
            # The wait runs off the event loop (EV5663-7): on the loop it
            # stood still — /health, timers, the other lane — for as long as
            # the call in flight ran.
            await drain(db_executor)
            await drain(ner_executor)
            app.state.athena_views.close()
            con.close()
            # EV5641-1: the closure manager is a process singleton; without
            # this, a later app in the same process inherited this app's
            # closure tables (concepts, relations, incomplete flag). The
            # executors are drained above, so no $closure call is in flight.
            # CR-003: only the tables this app was the last user of.
            _release_closures(app)

    app = FastAPI(
        title="medterm4ds FHIR Terminology Server",
        # QC-487 sibling: single-sourced from the package (was a duplicated
        # '0.0.1' literal requiring manual pyproject sync).
        version=__version__,
        lifespan=lifespan,
    )

    # FHIR R4 §3.1.0.1.5: "The OperationOutcome may be returned with any HTTP 4xx
    # or 5xx response." FastAPI's default 422 RequestValidationError response is a
    # {'detail': [...]} body that is NOT a FHIR OperationOutcome — clients validating
    # the response shape will reject it. Register an exception handler that converts
    # validation errors into OperationOutcome. Found by SKEPTIC iteration TS-02 (QA-020).
    @app.exception_handler(RequestValidationError)
    async def _fhir_validation_exception_handler(request: Request, exc: RequestValidationError):
        # Compose a brief diagnostics string from the validation errors. Cap at
        # MAX_ERROR_FIELD_CHARS — the same XSS / log-injection defense used in
        # _fhir_error. Missing-required errors produce a short, readable message.
        errors = exc.errors()
        if errors:
            first = errors[0]
            # QC-403 (LOW): strip the loc CONTAINER by position, not by value.
            # FastAPI's loc is ('query'|'body'|'path', <field>, ...) — the
            # prior value filter dropped EVERY element equal to 'query', so a
            # field literally named 'query' ($search's only required param)
            # was stripped from its own diagnostic and rendered as
            # "Parameter 'unknown'".
            loc_parts = [str(p) for p in first.get("loc", [])]
            if loc_parts[:1] == ["body"]:
                # The body itself failed: name the body, not a parameter
                # the request never had ("Parameter '42': JSON decode
                # error" was the JSON parser's position).
                diagnostics = _body_diagnostic(first)
            else:
                loc = ".".join(loc_parts[1:])
                msg = first.get("msg", "Invalid request")
                diagnostics = f"Parameter '{loc or 'unknown'}': {msg}"
            if len(errors) > 1:
                diagnostics += f" (and {len(errors) - 1} more validation error(s))"
        else:
            diagnostics = "Request validation failed."
        # QC-301: funnel through _fhir_error_response so XML clients get an
        # XML OperationOutcome (request is in scope here).
        return _fhir_error_response(request, 422, diagnostics)

    # CF-HISTORIAN-CS04-02 (milestone-2 review, CR-019): systemic
    # ``duckdb.Error`` boundary for every per-operation ``_do_*`` handler.
    # Without it, a transient DuckDB operational failure (connection issue,
    # lock contention, OOM) propagates past the per-operation handler to
    # Starlette's default 500 with ``text/plain`` body — non-conformant per
    # FHIR R4 §3.1.0.1.5 (OperationOutcome on 4xx/5xx) + §3.1.0.1.9 (correct
    # MIME type). The narrow exception type (``duckdb.Error``, not
    # ``Exception``) per GLOBAL_RULES.md "Silent Fallbacks" — programming
    # bugs (TypeError, AttributeError, KeyError) MUST propagate.
    # Status code 503 (Service Unavailable) signals transient DB issues;
    # clients can retry with backoff. The batch dispatcher's own
    # ``try: ... except Exception`` boundary (TS-04 HISTORIAN QA-038)
    # already catches this for batch invocations; this handler covers the
    # per-operation (single-entry) path which was the systemic gap.
    @app.exception_handler(duckdb.Error)
    async def _duckdb_error_handler(request: Request, exc: duckdb.Error):
        logger.warning(
            "DuckDB operational failure on %s: %s", request.url.path, exc
        )
        return _fhir_error_response(
            request, 503, f"Database temporarily unavailable: {exc}"
        )

    # QC-319 (MEDIUM): framework-generated HTTPExceptions — most notably the
    # 405 Starlette's router raises for DELETE/PUT/OPTIONS/HEAD on any route —
    # bypass every handler, so the body was {'detail': 'Method Not Allowed'}
    # with Content-Type application/json: wrong MIME per FHIR R4 §3.1.0.1.9,
    # not an OperationOutcome per §3.1.0.1.5, and _format/Accept negotiation
    # was ignored. Re-render the plain-string-detail form (what the framework
    # itself produces) as an OperationOutcome via the negotiated format.
    # Structured (non-string) details keep the default JSON rendering — those
    # come from application code that chose a payload shape deliberately.
    # Starlette's extra headers (e.g. the 405 ``Allow`` header) are preserved.
    @app.exception_handler(StarletteHTTPException)
    async def _fhir_http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ):
        if isinstance(exc.detail, str) and exc.status_code == 405:
            # The router's own 405: say which methods the path serves.
            allowed = (getattr(exc, "headers", None) or {}).get("Allow", "")
            response = _fhir_error_response(
                request,
                405,
                f"{request.method} is not allowed on {request.url.path}; "
                f"served methods: {allowed or 'none'}.",
                issue_code="not-supported",
            )
        elif isinstance(exc.detail, str):
            response = _fhir_error_response(request, exc.status_code, exc.detail)
        else:
            response = JSONResponse(
                {"detail": exc.detail}, status_code=exc.status_code
            )
        headers = getattr(exc, "headers", None)
        if headers:
            response.headers.update(headers)
        return response

    def _engine(request) -> LocalDuckDBEngine:
        return request.app.state.engine

    def _check_ready(request) -> Response | None:
        """Enforce the 503 startup gate. Called by handlers that don't otherwise
        need the engine (e.g. $search, $extract) so they 503 cleanly during
        startup instead of running against empty caches.

        Returns a 503 Response when the app is not ready, else None. Callers
        check the return value and return early if non-None — do NOT raise
        the Response. CR-005 (milestone-1 review, still open at milestone-2):
        ``raise _fhir_error(...)`` raised ``TypeError`` because ``Response`` is
        not a ``BaseException`` subclass — exactly the failure shape the
        surrounding defensive code was meant to prevent (Python traceback body
        with text/plain Content-Type). The bug was latent (``ready=True``
        throughout normal server lifecycle) but fired on any in-flight request
        during shutdown/startup transient states. Spec: FHIR R4 §3.1.0.1.5
        (OperationOutcome on 4xx/5xx) + §3.1.0.1.9 (correct MIME type).
        """
        if not getattr(request.app.state, "ready", False):
            # QC-301: honor negotiated format on the error path.
            return _fhir_error_response(request, 503, "Service is starting up.")
        return None

    def _executor(request) -> ThreadPoolExecutor:
        return request.app.state.db_executor

    def _ner_executor(request) -> ThreadPoolExecutor:
        return request.app.state.ner_executor

    def _athena_views(request) -> AthenaViews:
        return request.app.state.athena_views

    def _lane_closed_response(request) -> Response | None:
        """A 503 when the app is not serving lane work; None when it is.

        Checked before a call is queued and again on the lane, right before
        it runs (EV5663-6). A call queued when the lifespan exits used to be
        cancelled and answered 500 text/plain, and a call after exit found a
        shut executor and answered the same way.
        """
        state = request.app.state
        if getattr(state, "ready", False):
            return None
        if getattr(state, "stopping", False):
            return _fhir_error(503, "Service is shutting down.")
        return _fhir_error(503, "Service is starting up.")

    def _lane_shutting_down(request: Request) -> Response:
        return _fhir_error(503, "Service is shutting down.")

    async def _run_lane(
        request: Request, executor: ThreadPoolExecutor, func, *args, **kwargs
    ):
        """Run ``func`` on one of the app's single-worker lanes.

        The rule (refuse before the queue and again on the lane) is
        ``_asyncutil.run_lane``, shared with the REST app (EV5696-A1). A
        call that waited in the queue reads "shutting down" on the lane:
        by then the lifespan has exited.
        """
        state = request.app.state
        return await run_lane(
            state,
            executor,
            lambda: _lane_closed_response(request),
            func,
            *args,
            on_lane=lambda: _lane_shutting_down(request),
            **kwargs,
        )

    def _fhir_error(status: int, message: str, issue_code: str = "processing") -> Response:
        # Sanitize: strip control chars + cap length. Defends against reflected
        # XSS in EHR clients that render OperationOutcome.diagnostics as HTML,
        # and against log-injection via newline/control chars in user-supplied
        # system URIs and codes.
        clean = "".join(c for c in message if c >= " " or c == " ")
        if len(clean) > MAX_ERROR_FIELD_CHARS:
            clean = clean[:MAX_ERROR_FIELD_CHARS] + "…"
        # Per §3.1.0.1.9: error responses MUST also use the FHIR MIME type,
        # not application/json. Goes through _fhir_json_response so the
        # Content-Type is uniform across success and error paths.
        return _fhir_json_response(
            build_operation_outcome("error", issue_code, clean),
            status=status,
        )

    def _fhir_error_response(
        request: Request, status: int, message: str, issue_code: str = "processing"
    ) -> Response:
        """Accept-aware error response builder.

        Per FHIR R4 §3.1.0.1.9 / §3.1.0.1.5: when a client negotiates XML via
        ``Accept: application/fhir+xml`` or ``_format=xml``, the error path
        SHOULD honor the same negotiation — not unconditionally emit JSON. The
        plain ``_fhir_error`` helper always returns JSON, which is a format
        mismatch on the error path. This variant wraps the OperationOutcome
        payload through ``_fhir_response`` so XML clients get an XML body and
        ``Content-Type: application/fhir+xml``.

        CR-003 (milestone-1 review): use this helper at any error site where
        (a) the calling handler has ``request`` in scope AND (b) the success
        path of the same handler already routes through ``_fhir_response``.
        Sites without ``request`` (e.g. the batch dispatcher's per-entry error
        builder, the FastAPI RequestValidationError handler) keep using
        ``_fhir_error`` — XML-on-error is out of scope for those paths today
        and threading ``request`` through them is significant churn.
        """
        clean = "".join(c for c in message if c >= " " or c == " ")
        if len(clean) > MAX_ERROR_FIELD_CHARS:
            clean = clean[:MAX_ERROR_FIELD_CHARS] + "…"
        return _fhir_response(
            request,
            build_operation_outcome("error", issue_code, clean),
            status=status,
        )

    async def _unreadable_body(scope, receive, send, status: int, message: str) -> None:
        """Answer a body the server will not read, in the negotiated format."""
        outcome = _fhir_error_response(Request(scope, receive), status, message)
        await outcome(scope, receive, send)

    # FHIR R4 http.html §3.1.0.1.9: a body in a format the server does not
    # read is answered 415, before any handler parses it. The same guard
    # bounds the body at MAX_REQUEST_BODY_BYTES (413), declared or measured:
    # the FHIR surface had no limit, so a 20 MB Bundle was parsed on request.
    app.add_middleware(
        RequestBodyGuard,
        max_bytes=MAX_REQUEST_BODY_BYTES,
        on_unreadable=_unreadable_body,
    )

    def _wants_xml(request: Request) -> bool:
        """Negotiate XML vs JSON from the Accept header OR the _format query param.

        FHIR R4 §4.7.1.1 item 1 requires the server to honor both
        ``application/fhir+xml`` and ``application/fhir+json``. Default is JSON.

        Per §3.1.0.1.11, the ``_format`` query parameter overrides the Accept
        header (it exists for clients that cannot set headers, e.g. some XSLT
        pipelines). The values ``xml``, ``text/xml``, ``application/xml``, and
        ``application/fhir+xml`` SHALL be interpreted to mean XML.

        Per §3.1.0.1.9, "Servers SHALL support server-driven content
        negotiation as described in section 12 of the HTTP specification."
        RFC 7231 §5.3.1 defines the q-value weight: a real number in [0, 1],
        default 1. The higher-q MIME type wins. A q of 0 means "not acceptable"
        (RFC 7231 §5.3.1).

        Found by EXPLORER iteration TS-01 (QA-001): the prior impl used
        substring matching (``"application/fhir+xml" in accept``) which
        ignored q-value precedence, silently overriding the client's
        explicit preference (e.g. ``Accept: application/fhir+xml;q=0.1,
        application/fhir+json;q=0.9`` returned XML instead of JSON).
        """
        # _format takes precedence over Accept per §3.1.0.1.11.
        fmt = request.query_params.get("_format", "").lower().strip()
        # A media type may carry parameters (charset, fhirVersion). They say
        # nothing about the format and are ignored here, as they are in the
        # Accept header below: 'application/fhir+xml; fhirVersion=4.0' asked
        # for XML and was answered JSON.
        fmt = fmt.split(";", 1)[0].strip()
        # QC-318 (MEDIUM): query-string form decoding turns a literal '+' into
        # a space, so the spec-documented full-MIME value
        # ``_format=application/fhir+xml`` arrives as 'application/fhir xml'
        # and the exact-match below never fired — silently returning JSON 200
        # for an explicit XML request (and vice versa for the JSON MIME, where
        # the wrong default was invisible). Per §3.1.0.1.11 the full MIME
        # types SHALL be honored; a '+' and a space in a _format value are
        # equivalent under form decoding, so compare both spellings.
        fmt_mime = fmt.replace(" ", "+")
        if fmt in ("xml", "text/xml", "application/xml") or fmt_mime in (
            "application/fhir+xml",
        ):
            return True
        if fmt in ("json", "application/json") or fmt_mime in (
            "application/fhir+json",
        ):
            return False
        # _format absent or unrecognized → fall through to Accept header.
        accept = request.headers.get("accept", "").lower()
        if not accept:
            return False  # No Accept header → JSON default per §3.1.0.1.11.

        # Parse the Accept header into [(media_type, q_value)] per
        # RFC 7231 §5.3.1. Each entry is "<media>;q=<float>;...". The q
        # parameter is the weight; other parameters (charset, etc.) are
        # ignored for format negotiation.
        xml_q = 0.0
        json_q = 0.0
        for raw_entry in accept.split(","):
            entry = raw_entry.strip().lower()
            if not entry:
                continue
            parts = [p.strip() for p in entry.split(";")]
            media = parts[0]
            q = 1.0  # default per RFC 7231 §5.3.1
            for p in parts[1:]:
                if p.startswith("q="):
                    try:
                        q = float(p[2:])
                    except ValueError:
                        # Malformed q-value (e.g. "q=abc") — RFC 7231 is
                        # silent; treat as default q=1.0 (lenient parse).
                        q = 1.0
            # q=0 means "not acceptable" — skip this entry.
            if q <= 0:
                continue
            # Categorize the media type. Per FHIR R4 §3.1.0.1.9 the valid
            # XML MIME types are application/fhir+xml, application/xml,
            # text/xml; the valid JSON MIME types are application/fhir+json,
            # application/json, text/json. */* is the wildcard.
            if media == "*/*":
                # Wildcard = "any format acceptable" — JSON is the server's
                # default, so a wildcard contributes to JSON's weight.
                if q > json_q:
                    json_q = q
            elif media in (
                "application/fhir+xml", "application/xml", "text/xml"
            ):
                # QC-347 (EC-15 LOW): exact-match only. The previous
                # ``endswith('+xml')`` heuristic classified ANY +xml media
                # type (image/svg+xml, application/xhtml+xml, atom+xml) as
                # an XML request — broader than §3.1.0.1.9's valid list and
                # than this function's own comment. Browsers sending
                # 'text/html,application/xhtml+xml,*/*' got FHIR XML instead
                # of the JSON default.
                if q > xml_q:
                    xml_q = q
            elif media in (
                "application/fhir+json", "application/json", "text/json"
            ) or media.endswith("+json") or media.endswith("/json"):
                if q > json_q:
                    json_q = q
            # Unrecognized media types (e.g. application/fhir+turtle) are
            # silently skipped — the spec doesn't define how to weight them
            # against XML/JSON for format negotiation. Returning 406 is
            # technically more correct but out of scope for this fix.
        # Return XML only if XML is strictly preferred (higher q) over JSON.
        # Ties (including both=0 when no recognized media was listed) go to
        # JSON (the server's default).
        return xml_q > json_q

    def _fhir_response(
        request: Request, payload: dict[str, Any], *, status: int = 200
    ) -> Any:
        """Render a FHIR resource as XML or JSON based on Accept/_format.

        Conformance: §4.7.1.1 item 1 requires XML and JSON support. This is
        the single dispatch point — every handler that returns a FHIR resource
        should funnel through here so format support is uniform.

        Per §3.1.0.1.9 the correct FHIR MIME types MUST be used:
        ``application/fhir+xml`` and ``application/fhir+json``. Using
        ``JSONResponse`` directly would emit ``application/json`` (Starlette
        default) which violates the spec — clients that strictly validate the
        Content-Type against the FHIR MIME type would reject the response.
        """
        if _wants_xml(request):
            try:
                body = to_fhir_xml(payload)
            except ValueError as exc:
                # Resource shape not serializable to XML — degrade to JSON so
                # the client still gets a structured response. Logged at
                # WARNING because the conformance advertisement promises XML
                # support; silent degradation would be a fallback anti-pattern.
                logger.warning(
                    "FHIR XML serialization failed for %s: %s — returning JSON.",
                    payload.get("resourceType", "<unknown>"), exc,
                )
                return _fhir_json_response(payload, status=status)
            return Response(
                content=body,
                status_code=status,
                media_type="application/fhir+xml",
            )
        return _fhir_json_response(payload, status=status)

    def _respond(request: Request, payload: Any) -> Response:
        """Single return funnel for operation handlers (QC-301, EC-13).

        Success dicts route through ``_fhir_response`` (format-negotiated).
        A ``Response`` produced by the request-less ``_fhir_error`` helper
        inside a ``_do_*`` worker (no ``request`` scope in the executor
        thread) is always a JSON OperationOutcome — when the client
        negotiated XML via ``_format``/Accept, re-render the SAME
        OperationOutcome in the negotiated format per FHIR R4
        §3.1.0.1.9/§3.1.0.1.5. This is the mechanical-sweep counterpart to
        ``_fhir_error_response`` (CR-003) for the ~23 error sites that
        cannot take ``request`` directly; it covers every one of them at
        the single point where the payload crosses back into handler
        scope. JSON clients take the fast path (payload returned as-is).
        """
        if isinstance(payload, Response):
            if (
                payload.status_code >= 400
                and payload.media_type == "application/fhir+json"
                and _wants_xml(request)
            ):
                try:
                    body_dict = json.loads(payload.body)
                except (json.JSONDecodeError, TypeError):
                    # Not a re-renderable FHIR body — return the original
                    # valid response unchanged (not an error swallow).
                    return payload
                return _fhir_response(
                    request, body_dict, status=payload.status_code
                )
            return payload
        return _fhir_response(request, payload)

    def _fhir_json_response(payload: dict[str, Any], *, status: int = 200) -> Response:
        """Serialize ``payload`` as JSON with the FHIR-spec MIME type.

        Per §3.1.0.1.9: 'The correct mime type SHALL be used by clients and
        servers' — JSON responses MUST be ``application/fhir+json``, not the
        generic ``application/json`` Starlette emits by default.

        Note: ``json.dumps`` is used without ``default=str`` or any other
        fallback encoder. A non-serializable value MUST raise TypeError so
        the bug surfaces — adding ``default=str`` here would be a silent-
        fallback anti-pattern (see GLOBAL_RULES.md). All ``build_*`` helpers
        in ``engines/fhir/responses.py`` return dicts of primitives, so this
        never fires today; the gate exists to prevent future regressions.
        """
        import json as _json

        return Response(
            content=_json.dumps(payload),
            status_code=status,
            media_type="application/fhir+json",
        )

    # -- CapabilityStatement / TerminologyCapabilities --
    def _advertised_root(request: Request) -> str:
        """Scheme, host, port and path prefix of the address clients call.

        ``MEDTERM4DS_API_HOST`` naming a server makes that the advertised
        address. A wildcard such as 0.0.0.0 only says where the server
        listens (HF Spaces binds one), so the request's own address is
        advertised instead. ``MEDTERM4DS_FHIR_API_PORT`` alone advertises
        the loopback address on that port. With neither set the address is
        the request's, read through ``X-Forwarded-Proto`` and
        ``X-Forwarded-Host`` when a reverse proxy set them. Raises the
        operator error from ``deployment_base_url()``.
        """
        host = env_str("MEDTERM4DS_API_HOST")
        if (host is not None and not _is_wildcard_host(host)) or (
            host is None and env_str("MEDTERM4DS_FHIR_API_PORT") is not None
        ):
            return deployment_base_url()
        scheme = request.url.scheme
        forwarded_proto = request.headers.get("x-forwarded-proto", "")
        first_proto = forwarded_proto.split(",", 1)[0].strip().lower()
        if first_proto in ("http", "https"):
            scheme = first_proto
        netloc = request.url.netloc
        forwarded_host = request.headers.get("x-forwarded-host", "")
        first_host = _authority(forwarded_host.split(",", 1)[0].strip())
        if first_host is not None:
            netloc = first_host
        return f"{scheme}://{netloc}"

    def _subsumption_sources(request: Request) -> frozenset[str] | None:
        """Sources whose hierarchy rows the served database holds, or None.

        The set is computed at startup (see ``subsumption_sources_of``).
        Before the app is ready there is none, and the builder keeps the
        strategy registry's answer.
        """
        return getattr(request.app.state, "subsumption_sources", None)

    @app.get("/fhir/metadata")
    async def metadata(request: Request, mode: str | None = Query(None)):
        """FHIR R4 §4.7.1.1 items 4 + 5: capabilities interaction.

        - mode absent or "full" → CapabilityStatement (item 4)
        - mode="normative" → full CapabilityStatement (per §3.1.0.10 the
          normative-only subset is acceptable; producing the truly normative
          subset is a future enhancement — the spec also says servers MAY
          ignore mode entirely, so returning the full statement is conformant)
        - mode="terminology" → TerminologyCapabilities (item 5)
        - any other value → 400 OperationOutcome (input validation)
        """
        # QC-336 (EC-15 LOW): an invalid MEDTERM4DS_FHIR_API_PORT previously
        # raised an unhandled ValueError -> bare 500 text/plain 'Internal
        # Server Error'. Operator misconfiguration surfaces as a FHIR
        # OperationOutcome per §3.1.0.1.9 with an actionable diagnostic.
        # QC-343 (EC-15 LOW): when NEITHER endpoint env var is set, derive the
        # advertised base URL from the actual request (scheme://host:port) so a
        # server started on a non-default uvicorn port no longer advertises
        # the DEFAULT_PORT endpoint. Explicit env configuration still wins
        # (GLOBAL_RULES.md "FHIR API Specifics").
        try:
            root = _advertised_root(request)
        except ValueError as exc:
            return _fhir_error_response(request, 500, str(exc))
        # The REST interfaces of this server live under /fhir: the service
        # base URL a client can call ends with that path.
        base_url = f"{root.rstrip('/')}/fhir"

        if mode is None or mode in ("full", "normative"):
            payload = build_capability_statement(base_url)
        elif mode == "terminology":
            # Promise $subsumes for a code system only when the served
            # database holds its hierarchy.
            payload = build_terminology_capabilities(
                base_url, subsumption_sources=_subsumption_sources(request)
            )
        else:
            # Input validation per FHIR conformance — only None/full/normative/
            # terminology are valid mode values per §3.1.0.10. Returning the
            # default statement silently would be a silent-wrong-answer
            # anti-pattern (was QA-006).
            # CR-003: route through _fhir_error_response so XML clients get XML.
            return _fhir_error_response(
                request,
                400,
                f"Invalid mode parameter value {mode!r}. "
                "Valid values: 'full', 'normative', or 'terminology'.",
            )
        return _fhir_response(request, payload)

    # -- Batch / Transaction endpoint --
    # FHIR R4 §4.7.8 / §4.7.10 + §3.7 (HTTP Batch/Transaction):
    # 'A client can execute multiple operations in a single HTTP request by
    # submitting a Bundle with type=batch to the FHIR endpoint.' The server
    # returns a Bundle with type=batch-response, with one entry per request
    # entry, in the same order.
    #
    # Spec: https://hl7.org/fhir/R4/http.html#transaction
    #
    # Found missing by SKEPTIC iteration TS-04 (QA-036). Without an explicit
    # POST /fhir route, Starlette returns its default 404 — non-conformant.
    #
    # Implementation: process each entry by dispatching to the existing
    # operation handlers (re-using the same _do_* callables). Per-entry
    # error isolation: a malformed entry MUST NOT poison the whole batch
    # (§3.7: 'In a batch ... each entry is processed independently ... the
    # response for each entry is independent of the other entries').
    #
    # Bundle type=transaction is documented as atomic (all-or-nothing) per
    # §3.7. medterm4ds is read-only and has no persistence layer; we accept
    # transaction Bundles and process them as if they were batch (independent
    # entries) — there's nothing to roll back. The behavior is conformant
    # because every operation exposed is side-effect-free.
    @app.post("/fhir")
    async def batch_endpoint(request: Request, body: dict[str, Any]):
        """Process a FHIR R4 batch Bundle (POST /fhir).

        Per §3.7 the server MUST return a Bundle with type=batch-response,
        containing one entry per request entry, in the same order, with
        response.status and resource (or outcome) for each.

        Per-entry error isolation: a malformed entry produces a 4xx
        OperationOutcome response for THAT entry only; the other entries
        are processed independently.
        """
        # Body shape validation. The body MUST be a Bundle; anything else
        # is a 400 OperationOutcome (per GLOBAL_RULES.md "Silent Fallbacks"
        # — return a structured FHIR error, never a Starlette default).
        resource_type = body.get("resourceType")
        if resource_type != "Bundle":
            return _fhir_error_response(
                request, 400,
                f"POST /fhir requires a Bundle body; got resourceType={resource_type!r}.",
            )
        bundle_type = body.get("type")
        if bundle_type not in ("batch", "transaction"):
            return _fhir_error_response(
                request, 400,
                f"POST /fhir requires Bundle.type=batch (or transaction); "
                f"got type={bundle_type!r}.",
            )
        # Note: we accept `transaction` and process it as `batch` (above).
        # If a future chunk adds write operations, transaction MUST be
        # re-implemented with proper atomicity.

        request_entries = body.get("entry", [])
        if not isinstance(request_entries, list):
            return _fhir_error_response(
                request, 400,
                "Bundle.entry must be a list (or omitted for an empty batch).",
            )
        if len(request_entries) > MAX_BATCH_ENTRIES:
            return _fhir_error_response(
                request, 413,
                f"Bundle carries {len(request_entries)} entries; at most "
                f"{MAX_BATCH_ENTRIES} are processed in one request.",
            )

        response_entries: list[dict[str, Any]] = []
        for entry in request_entries:
            response_entries.append(
                await _process_batch_entry(request, entry)
            )

        response_bundle: dict[str, Any] = {
            "resourceType": "Bundle",
            # QC-288 (LOW): FHIR R4 http.html#transaction (§3.1.0.11.2)
            # — the response to a type=transaction Bundle MUST be
            # type=transaction-response. We process entries
            # independently (read-only server, no atomicity), but the
            # response Bundle.type must mirror the request type.
            "type": (
                "transaction-response"
                if bundle_type == "transaction"
                else "batch-response"
            ),
        }
        if response_entries:
            # EV5693-2: a JSON array is never empty (R4 json.html); an
            # empty batch answers a Bundle without `entry`, as the search
            # and $extract Bundle builders do (QC-330, EV5684-5).
            response_bundle["entry"] = response_entries
        return _fhir_response(request, response_bundle)

    async def _process_batch_entry(request: Request, entry: dict[str, Any]) -> dict[str, Any]:
        """Process one entry from a batch Bundle and return a response entry.

        Returns a dict with shape:
            {"response": {"status": "<code>"}, "resource": <FHIR resource>}

        Per-entry error isolation: any malformed shape, unknown operation,
        or operation error produces a 4xx/5xx OperationOutcome for THIS entry
        only — the caller continues processing the remaining entries.
        """
        if not isinstance(entry, dict):
            return _batch_error_entry(400, "Bundle entry must be a JSON object.")

        req_block = entry.get("request")
        if not isinstance(req_block, dict):
            return _batch_error_entry(
                400, "Bundle entry missing 'request' block."
            )
        # QC-284 (HIGH): an explicit JSON null / non-string `method` bypasses
        # the `.get(method, "")` default and raised AttributeError BEFORE the
        # per-entry isolation boundary at the dispatch try/except below — the
        # WHOLE batch 500'd with text/plain, defeating FHIR R4 §3.7 entry
        # independence. isinstance guard here (10th PROMOTED pattern) turns
        # malformed methods into a per-entry 400.
        method_raw = req_block.get("method", "")
        if not isinstance(method_raw, str) or not method_raw:
            return _batch_error_entry(
                400,
                "Bundle entry.request.method must be a non-empty string "
                f"(got {req_block.get('method')!r}).",
            )
        method = method_raw.upper()
        url = req_block.get("url", "")
        if not url:
            return _batch_error_entry(
                400,
                "Bundle entry.request requires both 'method' and 'url'.",
            )

        # Normalize the URL: strip an absolute prefix (host) so we dispatch
        # against our local routes. Per §3.7: 'The url element ... can be
        # either absolute or relative.'
        path, query_string = _parse_batch_entry_url(url)
        if path is None:
            return _batch_error_entry(
                400, f"Unparseable entry.request.url: {url!r}."
            )

        # Parameters: from query string (GET) OR from entry.resource (POST).
        # Per §3.7 GET entries pass params via query string; POST entries
        # pass via the resource Parameters body.
        params: dict[str, str] = {}
        body_resource: dict[str, Any] | None = entry.get("resource")
        if method in ("GET", "POST"):
            # QC-298 (MEDIUM): POST entries ALSO honor query-string params —
            # the direct routes read them (e.g. $closure?name=X on POST), so
            # the batch dispatcher must parse the query string for POST too,
            # not just GET. POST-specific extractors below only consult
            # `params` where the direct handler does ($closure name).
            params.update(query_string)
            if method == "POST":
                # POST entries: the resource is a Parameters body (or, for
                # $expand, a ValueSet body — QC-286).
                if body_resource is None:
                    return _batch_error_entry(
                        400,
                        "POST entry requires a 'resource' (Parameters body).",
                    )
                # QC-285 (MEDIUM): a non-dict entry.resource (string/int/
                # list) flowed into _parse_parameters/_extract_* helpers and
                # produced a per-entry 500 with AttributeError internals
                # leaked into the diagnostics. Type-check here (10th
                # PROMOTED pattern) so a malformed body is a per-entry 400
                # 'invalid'.
                if not isinstance(body_resource, dict):
                    return _batch_error_entry(
                        400,
                        "POST entry 'resource' must be a JSON object "
                        f"(got {type(body_resource).__name__}).",
                    )
        elif method in ("PUT", "PATCH", "DELETE"):
            # medterm4ds is read-only; write methods not supported.
            # DELETE is a documented write operation per FHIR R4 §3.1.0.7
            # (https://hl7.org/fhir/R4/http.html#3.1.0.7): "If the server
            # refuses to delete resources of that type as a blanket policy,
            # then it should return the 405 Method not allowed status code."
            # Found by TS-04 SKEPTIC resweep QA-001 — prior code lumped
            # DELETE into the generic "Unsupported method" else-branch
            # returning 400; the spec-mandated status for write-method
            # refusal on a read-only server is 405.
            return _batch_error_entry(
                405,
                f"Method {method} not supported on a read-only terminology server.",
            )
        else:
            return _batch_error_entry(
                400, f"Unsupported method {method!r} in batch entry."
            )

        # Dispatch to the appropriate operation handler. The handler returns
        # either a Response (success) or a Response wrapping an
        # OperationOutcome (error). We extract status + body.
        #
        # Per-entry error isolation (§3.7): if the dispatched operation raises
        # ANY exception that isn't caught inside _dispatch_batch_operation
        # (which catches ValueError for input-validation), we MUST catch it
        # here and return a per-entry 5xx OperationOutcome. Without this
        # catch, an unhandled TypeError / AttributeError / KeyError inside
        # one entry's _do_* handler propagates through batch_endpoint and
        # becomes a 500 with `text/plain` Content-Type for the WHOLE batch
        # — defeating per-entry error isolation (found by HISTORIAN TS-04
        # QA-038). Logged at WARNING so programming bugs aren't silent.
        try:
            return await _dispatch_batch_operation(
                request, method, path, params, body_resource,
            )
        except Exception as exc:
            # Per-entry isolation boundary. We catch broadly here because
            # this IS the spec-mandated boundary: §3.7 requires per-entry
            # independence regardless of failure mode. The narrow exception
            # practice (GLOBAL_RULES.md "Silent Fallbacks") applies to
            # operational-error handling inside the dispatched operation;
            # at the boundary we MUST catch all to honor the spec.
            logger.warning(
                "Batch entry raised unhandled exception (path=%s, method=%s): "
                "%s: %s",
                path, method, type(exc).__name__, exc,
            )
            return _batch_error_entry(
                500,
                f"Batch entry failed with an unhandled exception: "
                f"{type(exc).__name__}: {exc}",
            )

    def _batch_error_entry(
        status: int, message: str, issue_code: str | None = None,
    ) -> dict[str, Any]:
        """Build a batch-response entry for a malformed/failed entry.

        Per-entry error isolation: the entry carries the OperationOutcome
        as its resource and the appropriate 4xx status in response.status.

        QC-297 (MEDIUM): ``issue_code`` lets dispatch-failure entries mirror
        the direct routes' IssueType (unknown operation -> 'processing',
        unknown resource path -> 'not-found') instead of blanket 'invalid'.

        QC-346 (EC-15 MEDIUM): the OperationOutcome is ALSO placed at
        ``response.outcome`` — Bundle.entry.response.outcome exists precisely
        to convey 'hints and warnings, as well as errors, that occurred in
        processing the entry'; without it a batch client sees a bare status
        and loses the diagnostics the direct route returns.
        """
        outcome = build_operation_outcome(
            "error",
            issue_code or ("invalid" if status < 500 else "exception"),
            message,
        )
        return {
            "response": {"status": str(status), "outcome": outcome},
            "resource": outcome,
        }

    def _parse_batch_entry_url(url: str) -> tuple[str | None, dict[str, str]]:
        """Parse a batch entry's request.url into (path, query_params).

        Accepts both base-relative URLs (e.g. 'CodeSystem/$validate-code')
        and absolute URLs (e.g. 'https://host/fhir/CodeSystem/$validate-code').
        Strips the leading '/fhir' if present so the path matches the
        internal route shape.

        Returns (None, {}) on unparseable input.
        """
        from urllib.parse import parse_qsl, unquote, urlparse

        if not isinstance(url, str) or not url:
            return None, {}
        try:
            parsed = urlparse(url)
        except ValueError:
            # EV5693-1: an unparseable authority ("http://[") raises here,
            # before the per-entry isolation boundary; one such entry 500'd
            # the whole batch (§3.7 entry independence). A per-entry 400.
            return None, {}
        # EV5660-3: a request path arrives percent-encoded and is decoded
        # before it is routed; the entry's path was compared while still
        # encoded ('%24lookup' never matched '$lookup'). Same decoding as
        # the direct routes (unquote, not form decoding).
        path = unquote(parsed.path)
        # If absolute, the path begins with /fhir/...; strip it.
        if path.startswith("/fhir/"):
            path = path[len("/fhir"):]
        elif not path.startswith("/"):
            # Base-relative URL like 'CodeSystem/$validate-code'.
            path = "/" + path
        # parse_qsl gives a list of (key, value); convert to dict (last-wins).
        query_params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        return path, query_params

    async def _dispatch_batch_operation(
        request: Request,
        method: str,
        path: str,
        params: dict[str, str],
        body_resource: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Dispatch a single batch entry to the appropriate operation handler.

        Returns a batch-response entry dict: {"response": {"status": ...},
        "resource": <FHIR resource>}.
        """
        engine = _engine(request)
        executor = _executor(request)
        athena_views = request.app.state.athena_views
        pf_cache = request.app.state.patient_friendly_cache

        # FA2 fix (TS-44/TS-96/TS-97): batch entries previously
        # bypassed the W4/U3 unknown-param rejection AND the
        # validation wings (H1 version, EB date) on every op — a
        # complete transport bypass of the direct-route contracts
        # (2 transports x 2 rejection families). This seam carries
        # the SAME checks the direct routes run, before dispatch:
        # per-op known sets on the GET query params, the body-side
        # name check on POST bodies, and the version/date
        # validation everywhere those params can appear.
        _BATCH_OP_KNOWN_PARAMS = {
            "/CodeSystem/$lookup": _LOOKUP_KNOWN_PARAMS,
            "/CodeSystem/$validate-code": _CS_VALIDATE_KNOWN_PARAMS,
            "/ValueSet/$validate-code": _VS_VALIDATE_KNOWN_PARAMS,
            "/ValueSet/$expand": _EXPAND_KNOWN_PARAMS,
            "/ConceptMap/$translate": _TRANSLATE_KNOWN_PARAMS,
            "/CodeSystem/$subsumes": _SUBSUMES_KNOWN_PARAMS,
        }
        known = _BATCH_OP_KNOWN_PARAMS.get(path)
        if known is not None:
            # GET: reject unknown query params. The dispatcher's
            # ``params`` are the ENTRY's parsed query — expose them
            # through the shim the shared helper expects.
            if method == "GET":
                class _EntryQuery:
                    def __init__(self, entry_params):
                        self.query_params = entry_params

                try:
                    reject_unknown_query_params(
                        _EntryQuery(params),
                        known,
                        path,
                        known_prefixes=(
                            ("property.",)
                            if path == "/CodeSystem/$lookup"
                            else ()
                        ),
                    )
                except ValueError as exc:
                    return _batch_error_entry(400, str(exc))
            # POST: body-side unknown-param names.
            if method == "POST" and body_resource:
                names = _parameter_names_present(body_resource)
                unknown = {
                    n for n in names
                    if not any(
                        n.startswith(pfx)
                        for pfx in (
                            ("property.",)
                            if path == "/CodeSystem/$lookup"
                            else ()
                        )
                    )
                    and n not in (_EXPAND_BODY_KNOWN_PARAMS
                                  if path == "/ValueSet/$expand" else known)
                }
                if unknown:
                    return _batch_error_entry(
                        400,
                        f"Unsupported parameter(s) for {path}: "
                        f"{', '.join(sorted(unknown))}.",
                    )
            # Validation wings: version/systemVersion (H1/U4) and
            # date (EB/H4) — on whichever channel carries them. The
            # direct ValueSet/$validate-code route serves version and
            # systemVersion as accepted no-ops (AGENTS.md NOT A BUG
            # registry: the H1 refusal is the CodeSystem surface's until a
            # harmonization chunk flips both); the seam refused them where
            # the direct route served them (EV5694-2). Date is a shape
            # check on every operation.
            _versions = () if path == "/ValueSet/$validate-code" else (
                "version", "systemVersion",
            )
            _vpairs: list[tuple[str | None, str]] = []
            if method == "GET":
                _vpairs = [(params.get(n), n) for n in _versions] + [
                    (params.get("date"), "date"),
                ]
            elif body_resource:
                _vpairs = [
                    (_raw_parameter_value(body_resource, n), n) for n in _versions
                ] + [
                    (_raw_parameter_value(body_resource, "date"), "date"),
                ]
            for val, name in _vpairs:
                if val is None or val == "":
                    continue
                try:
                    if name == "date":
                        validate_fhir_date(val, name)
                    else:
                        reject_unsupported_version_params(
                            version=val if name == "version" else None,
                            system_version=(
                                val if name == "systemVersion" else None
                            ),
                            kind=path,
                        )
                except ValueError as exc:
                    return _batch_error_entry(400, str(exc))

            # $expand's declared-but-unsupported params (the EA
            # contract: known names that the direct routes reject
            # via their own explicit check — e.g. includeDesignations
            # passes the known-set gate then fails loudly).
            if path == "/ValueSet/$expand":
                if method == "GET":
                    present = set(params)
                elif body_resource:
                    present = _parameter_names_present(body_resource)
                else:
                    present = set()
                unsupported = present & set(_EXPAND_UNSUPPORTED_PARAMS)
                if unsupported:
                    return _batch_error_entry(
                        400,
                        "Unsupported $expand parameter(s): "
                        f"{', '.join(sorted(unsupported))}. This "
                        "server declares url, filter, count, offset, "
                        "activeOnly, system, date.",
                    )

        # Route based on path. Supported operations:
        #   POST /CodeSystem/$lookup
        #   POST /CodeSystem/$validate-code
        #   POST /ValueSet/$validate-code
        #   POST /ConceptMap/$translate
        #   GET  /CodeSystem/$validate-code?system=...&code=...
        #   GET  /ConceptMap/$translate?system=...&code=...&targetsystem=...
        #   GET  /CodeSystem/$lookup?system=...&code=...
        #   GET  /CodeSystem/$subsumes?system=...&codeA=...&codeB=...
        try:
            if path == "/CodeSystem/$validate-code":
                system, code, display, codeable_pairs = _extract_validate_params(method, params, body_resource)
                if system is None or code is None:
                    return _batch_error_entry(
                        400, "system and code are required for $validate-code."
                    )
                # c-fixbatch2 (H1/H4): batch entries must not bypass the
                # direct-route contract (N1-fix precedent).
                try:
                    if method == "GET":
                        reject_unsupported_version_params(
                            version=params.get("version"),
                            system_version=params.get("systemVersion"),
                        )
                        if params.get("date") is not None:
                            validate_fhir_date(
                                str(params["date"]), "date",
                            )
                    else:
                        body_p = (
                            _parse_parameters(body_resource)
                            if body_resource else {}
                        )
                        reject_unsupported_version_params(
                            version=body_p.get("version"),
                            system_version=body_p.get("systemVersion"),
                        )
                        if body_p.get("date") is not None:
                            validate_fhir_date(
                                str(body_p["date"]), "date",
                            )
                except ValueError as exc:
                    return _batch_error_entry(400, str(exc))
                payload = await _run_lane(
                    request, executor, _do_validate, engine, system, code,
                    display=display, codeable_concept_pairs=codeable_pairs,
                )
            elif path == "/ValueSet/$validate-code":
                system, code, display, url_param, codeable_pairs = _extract_vs_validate_params(
                    method, params, body_resource,
                )
                if codeable_pairs is None and (system is None or code is None):
                    return _batch_error_entry(
                        400, "system and code are required for $validate-code."
                    )
                payload = await _run_lane(
                    request, executor, _do_vs_validate, engine,
                    url=url_param, code=code, system_uri=system, display=display,
                    codeable_concept_pairs=codeable_pairs,
                )
            elif path == "/ConceptMap/$translate":
                system, code, targetsystem = _extract_translate_params(
                    method, params, body_resource,
                )
                if system is None or code is None:
                    return _batch_error_entry(
                        400, "system and code are required for $translate."
                    )
                # N1/N2 fix: map-selection resolution inside $batch —
                # batch entries must not bypass the direct-route contract
                # (cross-handler-helper-wiring class).
                if method == "GET":
                    batch_url = params.get("url")
                    batch_ver = params.get("conceptMapVersion")
                else:
                    # QC-251 contract: the entry's query string is the
                    # default, the body wins (EV5633-2).
                    batch_p = (
                        {**params, **_parse_parameters(body_resource)}
                        if body_resource else {}
                    )
                    batch_url = batch_p.get("url")
                    batch_ver = batch_p.get("conceptMapVersion")
                # AS3 fix (athena-batch3): forward the athena map
                # selection — the direct routes pass map_url since
                # stage 4b; the batch call site was missed. The
                # associations map threads through the same seam
                # (helper-wiring-to-every-sibling rule).
                batch_map_url = (
                    batch_url
                    if batch_url in (
                        ATHENA_CONCEPT_MAP_URL, ASSOCIATIONS_CONCEPT_MAP_URL,
                    )
                    else None
                )
                try:
                    resolve_concept_map_url(batch_url, batch_ver)
                except ValueError as exc:
                    return _batch_error_entry(400, str(exc))
                # EV5637-2: the direct routes refuse a translation without
                # a target system; a batch entry must not widen to every
                # target (cross-handler parity).
                if not targetsystem:
                    return _batch_error_entry(
                        400,
                        "targetSystem is required: this server translates only "
                        "against an explicit target system (R4 §4.9.13.1 declares "
                        "it 1..1).",
                    )
                # T1 fix: reverse honored in $batch entries too — GET
                # params carry it; POST body carries valueBoolean (read
                # raw; the scalar parse drops booleans).
                if method == "GET":
                    batch_reverse = (
                        params.get("reverse", "").lower() == "true"
                    )
                else:
                    _rv = (
                        _raw_parameter_value(body_resource, "reverse")
                        if body_resource else None
                    )
                    batch_reverse = _rv is True or (
                        isinstance(_rv, str) and _rv.lower() == "true"
                    )
                payload = await _run_lane(
                    request, executor, _do_translate, engine, athena_views,
                    system, code,
                    targetsystem, batch_reverse, batch_map_url,
                )
            elif path == "/CodeSystem/$lookup":
                system, code = _extract_lookup_params(method, params, body_resource)
                if system is None or code is None:
                    return _batch_error_entry(
                        400, "system and code are required for $lookup."
                    )
                payload = await _run_lane(
                    request, executor, _do_lookup, engine, pf_cache, system, code,
                )
            elif path == "/CodeSystem/$subsumes":
                system, code_a, code_b = _extract_subsumes_params(
                    method, params, body_resource,
                )
                if system is None or code_a is None or code_b is None:
                    return _batch_error_entry(
                        400, "system, codeA, and codeB are required for $subsumes."
                    )
                payload = await _run_lane(
                    request, executor, _do_subsumes, engine, system, code_a, code_b,
                )
            elif path == "/ValueSet/$expand":
                # Mandatory per §4.7.1.2 — found missing from batch dispatcher
                # by HISTORIAN TS-04 QA-039 (4-tuple coverage audit).
                (
                    url_param, filter_text, count, system_uri, offset_val, active_only_val,
                ) = _extract_expand_params(
                    method, params, body_resource,
                )
                # QC-286 (MEDIUM): the direct POST route accepts a bare
                # ValueSet body AND a Parameters-with-valueSet body; the
                # batch dispatcher must honor the same body conventions
                # (dual-invocation equivalence). Wire the existing
                # _extract_valueset_from_parameters helper (previously only
                # used by expand_post) into the batch path.
                value_set_body: dict[str, Any] | None = None
                if method == "POST" and isinstance(body_resource, dict):
                    if body_resource.get("resourceType") == "ValueSet":
                        value_set_body = body_resource
                    else:
                        value_set_body = _extract_valueset_from_parameters(
                            body_resource,
                        )
                # EV06-QA-03: route through _expand_with_params_echo so the
                # batch path emits the same expansion.parameter echo as every
                # direct $expand route (single-vs-batch parity, R4 §4.9.2).
                payload = await _run_lane(
                    request, executor, _expand_with_params_echo, engine,
                    url=url_param, filter_text=filter_text, count=count,
                    system_uri=system_uri, value_set=value_set_body,
                    offset=offset_val, active_only=active_only_val,
                )
            elif path == "/CodeSystem/$closure":
                # Mandatory per §4.7.1.2 — found missing from batch dispatcher
                # by HISTORIAN TS-04 QA-039.
                if method != "POST":
                    # QC-310 (LOW): mirror the direct surface — there is no
                    # GET route for $closure, so a direct GET falls to the
                    # read_resource $-id guard (404 'processing', "Unknown
                    # operation"). The batch side previously returned a
                    # body-presence 400, a direct/batch divergence.
                    return _batch_error_entry(
                        404,
                        "Unknown operation '$closure'. "
                        "See /fhir/metadata for the list of supported operations.",
                        issue_code="processing",
                    )
                if body_resource is None:
                    return _batch_error_entry(
                        400,
                        "$closure requires a Parameters body (POST entries only).",
                    )
                name_val = (params.get("name") if params else None) or \
                    _parse_parameters(body_resource).get("name")
                if closure_name_missing(name_val):
                    return _batch_error_entry(
                        400, "name parameter is required for $closure."
                    )
                # EV5661-1: the same refusal as the direct route, through the
                # same function, so neither path accepts a name the other
                # rejects.
                class _ClosureQuery:
                    def __init__(self, entry_params):
                        self.query_params = entry_params

                try:
                    reject_unsupported_closure_params(
                        _ClosureQuery(params), body_resource,
                    )
                except ValueError as exc:
                    return _batch_error_entry(400, str(exc))
                _note_closure_use(app, name_val)
                payload = await _run_lane(
                    request, executor, _do_closure, engine, body_resource, name_val,
                )
            else:
                # QC-297 (MEDIUM): mirror the direct routes' IssueType and
                # diagnostics so the identical request produces the same
                # OperationOutcome data whether it rode in a batch or not:
                #   - unknown $operation on a resource type -> 'processing'
                #     (direct: read_resource's $-id guard)
                #   - unknown resource path/id -> 'not-found' (direct:
                #     read_resource / catch-all routes)
                parts = [p for p in path.split("/") if p]
                if len(parts) == 2 and parts[1].startswith("$"):
                    return _batch_error_entry(
                        404,
                        f"Unknown operation {parts[1]!r}. "
                        "See /fhir/metadata for the list of supported operations.",
                        issue_code="processing",
                    )
                if len(parts) == 2:
                    return _batch_error_entry(
                        404,
                        f"No stored {parts[0]} resource with id {parts[1]!r}. "
                        "medterm4ds exposes terminology operations ($lookup, "
                        "$expand, etc.) rather than persisted resource instances.",
                        issue_code="not-found",
                    )
                return _batch_error_entry(
                    404,
                    f"Unknown operation or resource path in batch entry: {path!r}. "
                    "Supported: CodeSystem/$lookup, CodeSystem/$validate-code, "
                    "CodeSystem/$subsumes, CodeSystem/$closure, "
                    "ValueSet/$validate-code, ValueSet/$expand, "
                    "ConceptMap/$translate.",
                    issue_code="not-found",
                )
        except ValueError as exc:
            return _batch_error_entry(400, str(exc))

        # payload is either a dict (success — FHIR resource) or a Response
        # (error path produced by _fhir_error). Extract both shapes.
        if isinstance(payload, Response):
            # Error path: _fhir_error wrapped an OperationOutcome.
            try:
                body_dict = json.loads(payload.body)
            except (json.JSONDecodeError, TypeError):
                body_dict = build_operation_outcome(
                    "error", "exception", "Batch entry failed."
                )
            # QC-346 (EC-15 MEDIUM): surface the OperationOutcome at
            # response.outcome so batch clients see the same diagnostics
            # the direct route returns (not just a bare status).
            return {
                "response": {
                    "status": str(payload.status_code),
                    "outcome": body_dict,
                },
                "resource": body_dict,
            }
        # Success path: payload is a FHIR resource dict.
        return {
            "response": {"status": "200"},
            "resource": payload,
        }

    def _extract_validate_params(
        method: str,
        params: dict[str, str],
        body_resource: dict[str, Any] | None,
    ) -> tuple[str | None, str | None, str | None, list[tuple[str, str]] | None]:
        """Extract (system, code, display, codeable_concept_pairs) for $validate-code.

        Returns the codeableConcept pairs (CS-03 HISTORIAN QA-052) so the batch
        dispatcher can pass them through to ``_do_validate``. Without this,
        the batch path silently uses the single-pair helper
        (``_extract_codeable_concept_from_parameters``) which picks the FIRST
        coding — wrong semantic for CodeSystem/$validate-code per spec ("the
        server returns true if one of the coding values is in the code
        system"). The per-operation POST route already uses the all-pairs
        helper (CS-03 SKEPTIC QA-049); the batch path MUST honor the same
        semantic.
        """
        if method == "GET":
            return params.get("system"), params.get("code"), params.get("display"), None
        # POST: parse Parameters body.
        if body_resource is None:
            return None, None, None, None
        p = _parse_parameters(body_resource)
        system = p.get("system")
        code = p.get("code")
        codeable_pairs: list[tuple[str, str]] | None = None
        if not system or not code:
            coding_pair = _extract_coding_from_parameters(body_resource)
            if coding_pair is None:
                # CodeSystem/$validate-code codeableConcept semantics (CS-03
                # HISTORIAN QA-052): use the ALL-PAIRS helper so the batch
                # path matches the per-operation POST route's "any coding
                # matches → true" semantic. The single-pair helper is
                # insufficient — it silently picks the first coding.
                codeable_pairs = _extract_all_coding_pairs_from_codeable_concept(body_resource)
                if codeable_pairs:
                    system, code = codeable_pairs[0]
            elif coding_pair is not None:
                system, code = coding_pair
        return system, code, p.get("display"), codeable_pairs

    def _extract_vs_validate_params(
        method: str,
        params: dict[str, str],
        body_resource: dict[str, Any] | None,
    ) -> tuple[str | None, str | None, str | None, str | None, list[tuple[str, str]] | None]:
        """Extract (system, code, display, url, codeable_concept_pairs) for
        ValueSet/$validate-code.

        Returns the codeableConcept pairs (VS-05 SKEPTIC QA-069) so the batch
        dispatcher can pass them through to ``_do_vs_validate``. Without this,
        the batch path silently uses the single-pair helper
        (``_extract_codeable_concept_from_parameters``) which picks the FIRST
        coding — wrong semantic for ValueSet/$validate-code per spec ("the
        server returns true if one of the coding values is in the code
        system"). The per-operation POST route already uses the all-pairs
        helper; the batch path MUST honor the same semantic. Mirrors CS-03
        HISTORIAN QA-052 (same drift class on the sibling CodeSystem
        operation's batch dispatcher).
        """
        if method == "GET":
            return (
                params.get("system"), params.get("code"),
                params.get("display"), params.get("url"), None,
            )
        if body_resource is None:
            return None, None, None, None, None
        p = _parse_parameters(body_resource)
        system = p.get("system")
        code = p.get("code")
        codeable_pairs: list[tuple[str, str]] | None = None
        if not system or not code:
            coding_pair = _extract_coding_from_parameters(body_resource)
            if coding_pair is None:
                # ValueSet/$validate-code codeableConcept semantics (VS-05
                # SKEPTIC QA-069): use the ALL-PAIRS helper so the batch
                # path matches the per-operation POST route's "any coding
                # matches → true" semantic. The single-pair helper is
                # insufficient — it silently picks the first coding.
                codeable_pairs = _extract_all_coding_pairs_from_codeable_concept(body_resource)
                if codeable_pairs:
                    system, code = codeable_pairs[0]
            elif coding_pair is not None:
                system, code = coding_pair
        return system, code, p.get("display"), p.get("url"), codeable_pairs

    def _extract_translate_params(
        method: str,
        params: dict[str, str],
        body_resource: dict[str, Any] | None,
    ) -> tuple[str | None, str | None, str | None]:
        """Extract (system, code, targetsystem) for $translate.

        Per FHIR R4 $translate In Parameters: "One (and only one) of the in
        parameters (code, coding, codeableConcept) must be provided, to
        identify the code that is to be translated." The scalar-only
        ``_parse_parameters`` drops ``valueCoding`` and ``valueCodeableConcept``
        silently (TS-02 HISTORIAN QA-022 pattern class). Consult the
        ``coding`` and ``codeableConcept`` extractors when scalar system/code
        are absent — same shape as ``_extract_lookup_params`` (line 1432) and
        ``_extract_validate_params``. Found by CM-01 EXPLORER (QA-001 — 7th
        instance of cross-handler-helper-wiring inconsistency, count=6
        PROMOTED).
        """
        if method == "GET":
            # QC-289 (MEDIUM): the R4 OperationDefinition names the source
            # code parameter "sourceCode"; the direct GET route accepts both
            # `code` (shorthand) and `sourceCode` (spec name) — the batch
            # GET branch must too, or the identical request 400s only
            # because it rode in a $batch (cross-handler-helper-wiring).
            code = params.get("code") or params.get("sourceCode")
            return (
                params.get("system"), code,
                # V2/V3 fix: accept BOTH spellings — the R4 name is
                # targetSystem; lowercase predates the fix.
                params.get("targetSystem") or params.get("targetsystem"),
            )
        if body_resource is None:
            return None, None, None
        # CR-004 (QC-251 contract): the query string is the default and the
        # Parameters body wins, for every input.
        p = {**params, **_parse_parameters(body_resource)}
        system = p.get("system")
        # QC-289: sourceCode alias on the POST branch too (the direct POST
        # route uses this same extractor).
        code = p.get("code") or p.get("sourceCode")
        targetsystem = p.get("targetSystem") or p.get("targetsystem")
        if not system or not code:
            coding_pair = _extract_named_coding_from_parameters(body_resource, "coding")
            if coding_pair is not None:
                system, code = coding_pair
            else:
                # codeableConcept: pick the first coding with both fields
                # (spec allows server choice for multiple codings).
                codeable_pair = _extract_codeable_concept_from_parameters(body_resource)
                if codeable_pair is not None:
                    system, code = codeable_pair
        return system, code, targetsystem

    def _extract_lookup_params(
        method: str,
        params: dict[str, str],
        body_resource: dict[str, Any] | None,
    ) -> tuple[str | None, str | None]:
        """Extract (system, code) for $lookup."""
        if method == "GET":
            return params.get("system"), params.get("code")
        if body_resource is None:
            return None, None
        p = _parse_parameters(body_resource)
        system = p.get("system")
        code = p.get("code")
        if not system or not code:
            coding_pair = _extract_coding_from_parameters(body_resource)
            if coding_pair is not None:
                system, code = coding_pair
        return system, code

    def _extract_subsumes_params(
        method: str,
        params: dict[str, str],
        body_resource: dict[str, Any] | None,
    ) -> tuple[str | None, str | None, str | None]:
        """Extract (system, codeA, codeB) for $subsumes."""
        if method == "GET":
            return params.get("system"), params.get("codeA"), params.get("codeB")
        if body_resource is None:
            return None, None, None
        p = _parse_parameters(body_resource)
        system = p.get("system")
        code_a = p.get("codeA")
        code_b = p.get("codeB")
        # Per FHIR R4 §4.8.21.3 In Parameters: codingA/codingB (valueCoding)
        # are spec-listed alternatives to codeA/codeB (valueCode). The
        # dedicated POST handler consults _extract_named_coding_from_
        # parameters; the batch path must too, or the identical body gets
        # a per-entry 400 on /fhir $batch while succeeding on the direct
        # route (QC-273 — the cross-handler-helper-wiring pattern,
        # GLOBAL_RULES count=4).
        coding_a_pair = _extract_named_coding_from_parameters(body_resource, "codingA")
        coding_b_pair = _extract_named_coding_from_parameters(body_resource, "codingB")
        if not code_a and coding_a_pair is not None:
            code_a = coding_a_pair[1]
        if not code_b and coding_b_pair is not None:
            code_b = coding_b_pair[1]
        if not system and coding_a_pair is not None:
            # EV5640-2: a coding-only body carries its system in the codings
            # (the direct route derives it the same way). Two codings that
            # name different systems name no single system.
            systems = {pair[0] for pair in (coding_a_pair, coding_b_pair) if pair is not None}
            if len(systems) == 1:
                system = systems.pop()
        return system, code_a, code_b

    def _parse_active_only_body_param(
        body_resource: dict[str, Any] | None,
    ) -> bool | None:
        """Extract the ``activeOnly`` boolean from a FHIR Parameters body.

        QC-315: ``activeOnly`` is a boolean-typed In parameter (R4
        OperationDefinition ValueSet-$expand) — ``valueBoolean``. Unlike the
        scalar ``_parse_parameters`` (which deliberately drops valueBoolean
        per QC-046), this helper parses it STRICTLY:

        - absent → None (caller applies its default)
        - JSON true/false → the boolean
        - anything else (valueString, valueInteger, non-bool JSON) →
          ValueError so the caller can 400 instead of silently using the
          default while the client believes their value applied (the
          QC-127/QC-136 wrong-typed-parameter contract).
        """
        if body_resource is None:
            return None
        for param in _parameter_entries(body_resource):
            if not isinstance(param, dict):
                continue
            if param.get("name") != "activeOnly":
                continue
            if "valueBoolean" not in param:
                raise ValueError(
                    "activeOnly must be a boolean parameter (valueBoolean); "
                    f"got entries {sorted(k for k in param if isinstance(k, str) and k.startswith('value'))}."
                )
            value = param["valueBoolean"]
            if not isinstance(value, bool):
                raise ValueError(
                    f"activeOnly must be a JSON boolean (got {value!r})."
                )
            return value
        return None

    def _parse_active_only_query_param(raw: str | None) -> bool | None:
        """Parse the ``activeOnly`` GET query parameter (QC-315).

        Accepts ``true``/``false`` case-insensitively; anything else raises
        ValueError (FastAPI coerces a bare query param to bool only for the
        literal true/false, so the batch path — which sees raw strings —
        validates the same vocabulary).
        """
        if raw is None:
            return None
        normalized = raw.strip().lower()
        if normalized == "true":
            return True
        if normalized == "false":
            return False
        raise ValueError(
            f"activeOnly must be 'true' or 'false' (got {raw!r})."
        )

    def _extract_expand_params(
        method: str,
        params: dict[str, str],
        body_resource: dict[str, Any] | None,
    ) -> tuple[str | None, str | None, int, str | None, int, bool]:
        """Extract (url, filter, count, system, offset, activeOnly) for $expand.

        Returns count with default=20 if absent; None otherwise for absent
        optional params; offset with default=0; activeOnly with default=True
        (the QC-315 server default — active-only, a documented divergence
        from the R4 default of false). Used by the batch dispatcher
        (HISTORIAN TS-04 QA-039 — closed the 4-tuple coverage gap for
        $expand).

        CR-006/CR-017 (v0.0.1 code review): the prior `count_val or 20`
        silently substituted 20 when the client sent an INVALID count
        (e.g. ``count="abc"``). The sibling GET handler rejects via FastAPI
        ``Query(ge=1, le=1000)``; the batch path now matches by raising
        ``ValueError``, which the dispatcher's existing
        ``except ValueError`` catches and translates to a per-entry 400
        OperationOutcome. Same shape as ``_parse_count_param`` usage on
        the per-operation POST route.

        QC-307 (MEDIUM): offset is returned so batch paging clients get
        the same page the direct route returns (the dispatcher previously
        never passed offset, so _do_expand defaulted to 0 and every page
        was page 1).

        QC-308 (MEDIUM): on POST, the query-string ``count``/``offset``
        are the request defaults (FHIR R4 §4.7.5 — In parameters may
        arrive via query string OR Parameters body; the direct POST route
        honors this per the QC-251 contract). The merged ``params`` dict
        the dispatcher passes carries the entry's query string; an
        explicit body value still wins.
        """
        if method == "GET":
            url_param = params.get("url")
            filter_text = params.get("filter")
            count_val = _parse_count_param(params.get("count"), default=20)
            if count_val is None:
                raise ValueError(
                    f"count must be an integer in [1, 1000] (got {params.get('count')!r})."
                )
            offset_val = _parse_offset_param(params.get("offset"), default=0)
            if offset_val is None:
                raise ValueError(
                    f"offset must be a non-negative integer (got {params.get('offset')!r})."
                )
            active_only = _parse_active_only_query_param(params.get("activeOnly"))
            system_uri = params.get("system")
            return (
                url_param, filter_text, count_val, system_uri, offset_val,
                True if active_only is None else active_only,
            )
        # POST: parse Parameters body. $expand also accepts a ValueSet
        # resource body but that path is operation-specific; the batch
        # dispatcher always passes a Parameters body for entry.resource.
        query_count = _parse_count_param(params.get("count"), default=20)
        if query_count is None:
            raise ValueError(
                f"count must be an integer in [1, 1000] (got {params.get('count')!r})."
            )
        query_offset = _parse_offset_param(params.get("offset"), default=0)
        if query_offset is None:
            raise ValueError(
                f"offset must be a non-negative integer (got {params.get('offset')!r})."
            )
        query_active_only = _parse_active_only_query_param(params.get("activeOnly"))
        if body_resource is None:
            return (
                None, None, query_count, None, query_offset,
                True if query_active_only is None else query_active_only,
            )
        p = _parse_parameters(body_resource)
        # QC-308: body value wins over the query-string default.
        count_val = _parse_count_param(p.get("count"), default=query_count)
        if count_val is None:
            raise ValueError(
                f"count must be an integer in [1, 1000] (got {p.get('count')!r})."
            )
        offset_val = _parse_offset_param(p.get("offset"), default=query_offset)
        if offset_val is None:
            raise ValueError(
                f"offset must be a non-negative integer (got {p.get('offset')!r})."
            )
        # QC-315: body valueBoolean wins over the query-string default.
        body_active_only = _parse_active_only_body_param(body_resource)
        active_only = (
            body_active_only if body_active_only is not None
            else (True if query_active_only is None else query_active_only)
        )
        return p.get("url"), p.get("filter"), count_val, p.get("system"), offset_val, active_only

    # -- Lightweight liveness probe --
    # Pure async, no executor / DB / model touch. Returns instantly even when
    # the DB or NER worker is pegging CPU and the event loop is starved.
    # Use this for health checks; do NOT use /fhir/metadata (also fast today,
    # but adds JSON building that could regress).
    @app.get("/health")
    async def health():
        return {"status": "ok", "ready": getattr(app.state, "ready", False)}

    # -- Per-request timing log --
    # Lets us see what's actually slow under load. INFO for every request,
    # WARNING for >1s (the threshold fhir4ds's circuit breaker cares about).
    @app.middleware("http")
    async def log_request_timing(request: Request, call_next):
        import time as _time
        t0 = _time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (_time.perf_counter() - t0) * 1000
        path = request.url.path
        if elapsed_ms > 1000:
            logger.warning("SLOW %s %s -> %d in %.0fms", request.method, path, response.status_code, elapsed_ms)
        else:
            logger.info("%s %s -> %d in %.0fms", request.method, path, response.status_code, elapsed_ms)
        return response

    # -- CodeSystem $lookup --
    @app.get("/fhir/CodeSystem/$lookup")
    async def lookup_get(
        request: Request,
        # min_length=1: per FHIR R4 $lookup spec prose, "a client SHALL
        # provide both a system and a code" — an empty string is NOT
        # "providing" a value. FastAPI's Query(..., required) treats empty
        # string as present; without min_length=1 the handler proceeds to
        # look up code '' and returns a 200 + not-found OperationOutcome
        # (silent-wrong-answer). Found by SKEPTIC iteration TS-02 (QA-001).
        system: str = Query(..., min_length=1, description="FHIR system URI"),
        code: str = Query(..., min_length=1, description="The code to look up"),
        version: str | None = Query(None, description="Code system version (rejected — single-version server, H1)"),
    ):
        # c-fixbatch2 (H1): uniform single-version rejection across the
        # CodeSystem operations (cross-op consistency per cs05 e40).
        try:
            reject_unsupported_version_params(version=version)
            # U4 fix (TS-17): systemVersion joins the rejection family
            # uniformly (was $validate-code-only).
            reject_unsupported_version_params(
                system_version=request.query_params.get("systemVersion"),
            )
            # U3 fix (TS-17): unknown-param rejection (EA family,
            # op-scoped no more). The `property.` prefix admits R4's
            # dotted sub-selectors (property.code, property.display).
            reject_unknown_query_params(
                request, _LOOKUP_KNOWN_PARAMS, "$lookup",
                known_prefixes=("property.",),
            )
            # EV06-SKEPTIC-2: date shape-validation parity with the
            # sibling $validate-code/$expand routes (EB/H4 family — the
            # validate_fhir_date helper existed but was never wired to
            # $lookup; garbage dates silently 200'd here while 400ing on
            # the siblings).
            date_qp = request.query_params.get("date")
            if date_qp:
                validate_fhir_date(date_qp, "date")
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        payload = await _run_lane(
            request, _executor(request), _do_lookup, _engine(request),
            request.app.state.patient_friendly_cache,
            system, code,
        )
        # Pass through Accept/_format negotiation. If _do_lookup returned a Response
        # (error path), return it as-is — already a FHIR-formatted Response.
        return _respond(request, payload)

    @app.post("/fhir/CodeSystem/$lookup")
    async def lookup_post(request: Request, body: dict[str, Any]):
        # CR-001 (v0.0.13 review): GET↔POST parity on the unknown-param
        # guards (TS-45 FA4/FA5 carry-forward — the EV-05/EV-06 wiring
        # covered $search/$extract/VS-$validate-code but not this POST
        # sibling). Query side mirrors lookup_get's U3 call (the
        # ``property.`` prefix admits R4's dotted sub-selectors); body
        # side mirrors vs_validate_post's name-set check.
        try:
            reject_unknown_query_params(
                request, _LOOKUP_KNOWN_PARAMS, "$lookup",
                known_prefixes=("property.",),
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        unknown_body = {
            name
            for name in _parameter_names_present(body) - _LOOKUP_KNOWN_PARAMS
            if not name.startswith("property.")
        }
        if unknown_body:
            return _fhir_error_response(
                request, 400,
                f"Unsupported $lookup parameter(s): "
                f"{', '.join(sorted(unknown_body))}.",
            )
        params = _parse_parameters(body)
        system = params.get("system")
        code = params.get("code")
        # FHIR R4 $lookup allows `coding` as a complete alternative to system+code.
        # If system/code are absent, try to derive them from a `coding` parameter.
        # Spec: https://hl7.org/fhir/R4/codesystem-operation-lookup.html —
        # 'In addition, the 'coding' parameter allows a complete coding to be
        # supplied rather than the separate system and code parameters.'
        # (TS-02 HISTORIAN QA-022).
        if (not system or not code):
            coding_pair = _extract_coding_from_parameters(body)
            if coding_pair is not None:
                system, code = coding_pair
        if not system or not code:
            return _fhir_error_response(request, 400, "system and code are required.")
        # c-fixbatch2 (H1): body version parity with the GET route.
        # U4 fix (TS-17): systemVersion joins uniformly on POST bodies.
        try:
            reject_unsupported_version_params(
                version=params.get("version"),
                system_version=_raw_parameter_value(body, "systemVersion"),
            )
            # CR-001 (TS-45 FA5): query-string version/systemVersion are
            # first-class on POST per R4 §3.1.0.1.1 — reject them exactly
            # as the GET twin does (previously a POST-only bypass of the
            # H1/U4 family).
            reject_unsupported_version_params(
                version=request.query_params.get("version"),
                system_version=request.query_params.get("systemVersion"),
            )
            # EV06-SKEPTIC-2: body-side date parity with validate_post
            # (EB/H4 family sibling).
            raw_date = _raw_parameter_value(body, "date")
            if raw_date:
                validate_fhir_date(str(raw_date), "date")
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        payload = await _run_lane(
            request, _executor(request), _do_lookup, _engine(request),
            request.app.state.patient_friendly_cache,
            system, code,
        )
        return _respond(request, payload)

    def _do_lookup(
        engine: LocalDuckDBEngine,
        pf_cache: _PatientFriendlyCache,
        system_uri: str,
        code: str,
    ):
        """Resolve a code/system via the engine and build a FHIR R4 Parameters
        body for ``CodeSystem/$lookup`` (https://hl7.org/fhir/R4/codesystem-
        operation-lookup.html §4.8.21.1).

        Server-local custom properties (added under the Out ``property`` group
        per §4.8.21.1 + §4.8.11 — CodeSystem.property.type 'code'/'string'
        allows code-system-defined custom properties):

          * ``patient-friendly`` (string) — prepared layperson-friendly
            display name from the patient-friendly JSONs.
          * ``match-type`` (code) — SERVER-LOCAL engine pipeline vocabulary
            describing HOW the patient-friendly name was derived (which
            fallback branch produced it). Values are documented in
            ``tests/fhir_conformance/test_cs01_terminologist.py`` as
            ``SERVER_LOCAL_MATCH_TYPE_VOCABULARY`` (``exact``, ``original``,
            ``broader``, ``group``, ``ingredient``, ``same_cui``,
            ``cvx_group``, ``broader_group``, ``broader_ingredient``,
            ``first_axis``, ``snomed_fallback``, ``snomed_to_target_*``).
            IMPORTANT: these are NOT FHIR R4 ConceptMapEquivalence enum
            values (https://hl7.org/fhir/R4/valueset-concept-map-equivalence.html).
            ``match-type`` describes the engine derivation path, not a
            concept-to-concept semantic equivalence — e.g. ``original`` =
            "no PF data found, returned the code's canonical preferred
            term", which has no equivalence analog. Forcing them into the
            FHIR enum would be clinically misleading (CF-SKEPTIC-CS01-02
            decision (b): document, do not translate). If a future engine
            vocabulary value grows a clean clinical equivalence mapping,
            re-evaluate decision (b) vs (a) for that value alone.
          * ``canonical-code`` (code) — code in the canonical-system that
            the patient-friendly crosswalk resolved to. MAY be a chapter
            RANGE (e.g. ICD-10-CM ``E08-E13`` for SNOMED 73211009) per
            CF-EXPLORER-CS01-01; clients must validate before treating as
            a single billable code.
          * ``canonical-system`` (uri) — FHIR R4 canonical system URI for
            canonical-code, translated from the raw UMLS SAB label stored
            in the patient-friendly JSON via ``sab_label_to_fhir_uri``
            (CS-01 SKEPTIC QA-043; HISTORIAN QA-044 added the WARNING log
            on translation failure).
          * ``tty`` (code) — raw UMLS term-type vocabulary (e.g. ``PT``,
            ``SCD``, ``LN``) of the resolved atom. The artifact carries a
            ``tty`` too, but it is not emitted: it describes the atom of the
            patient-friendly crosswalk, not the one ``display`` came from,
            and a property code appears once (EV5642-1). A value that
            differs from the engine's is logged at WARNING.
        """
        source = fhir_uri_to_system(system_uri)
        if source is None:
            return _fhir_error(400, f"Unrecognized system URI: {system_uri}")
        # Per CS-02 HISTORIAN QA-047: re-resolve to the canonical FHIR URI
        # before passing to the response builder. Without this, the Out
        # `system` parameter echoes the client input verbatim — including
        # aliases (urn:oid:...) and trailing-slash variants. This is the
        # TS-02 TERMINOLOGIST QA-029 "client-input-as-canonical" drift
        # pattern (recurring count). The SYSTEM_TO_FHIR_URI registry is the
        # canonical source of truth per GLOBAL_RULES.md. Fall back to the
        # client input only if the source is somehow absent from the map
        # (defensive — should not happen for sources resolved above).
        # Structural fix (milestone-2 review): delegate to the shared
        # ``canonical_system_uri`` helper in ``engines/fhir/__init__.py``
        # rather than inlining ``system_to_fhir_uri(source) or system_uri``
        # at every call site (CR-011/012/013 pattern recurrence).
        canonical_uri = canonical_system_uri(system_uri, source=source)
        # QC-324 empty-code family: a whitespace-only code passes the GET
        # min_length=1 guard and POST shape checks, but the service boundary
        # (validate_code_nonempty, QC-422) raises ValueError — which
        # previously propagated as 500 + traceback. Reject as 400 here at
        # the worker boundary (same shape as _do_translate).
        if not str(code).strip():
            return _fhir_error(400, f"code must be a non-empty string, got {code!r}")
        results = get_code_infos([CodeRef(source, code)], engine=engine)
        code_info = results[0] if results else None
        if code_info is None:
            # An unknown code is an error, as the operation page shows it
            # (HTTP 400, OperationOutcome, issue code not-found). The
            # operation used to answer 200 with the same outcome, which a
            # client branching on the status read as a hit. A batch entry
            # carries the 400 and the outcome in its own response.
            # $validate-code is not changed: there an unknown code is a
            # successful answer of result=false. The diagnostics do not
            # echo the code: clients render diagnostics as HTML, and the
            # caller already knows which code it asked for.
            return _fhir_error(
                400, "Code not found in the specified system.", issue_code="not-found"
            )

        # Enrich with patient_friendly custom properties.
        # Per CS-02 HISTORIAN QA-046 + QC-04 EV1510-1: guard against
        # malformed pf_cache entries (a value that is not a dict, or a
        # consumed field that is not a string). The TS-04 HISTORIAN QA-038
        # "silent-wrong-answer at error-isolation boundary" class applies:
        # ``pf.get('name')`` on a list, or ``.lower()`` on a non-string
        # canonical_system inside ``sab_label_to_fhir_uri``, raises
        # ``AttributeError`` past the route handler to FastAPI's default
        # 500 with text/plain body. FHIR R4 §3.1.0.1.5 + §3.1.0.1.9 require
        # an OperationOutcome body with ``application/fhir+json``
        # Content-Type on every error response. Skip with a WARNING when the
        # entry is malformed (consistent with "no PF data found" — the
        # custom properties are optional Out parameters whose absence is
        # spec-conformant per §4.8.21.1 0..* cardinality).
        custom_props: dict[str, Any] = {}
        pf = pf_cache.get(source, code)
        malformed = _malformed_patient_friendly_entry(pf)
        if malformed is not None:
            logger.warning(
                "Malformed patient-friendly cache entry for source=%r "
                "code=%r (%s) — skipping custom-property enrichment. "
                "Re-generate the patient_friendly_%s.json artifact to "
                "silence this warning.",
                source, code, malformed, source.lower(),
            )
            pf = None
        if isinstance(pf, dict):
            # EV5642-3: an empty string is a missing value, like the null
            # ``_malformed_patient_friendly_entry`` admits — it is not a
            # property with an empty value.
            # EV5675-2: whitespace is as blank as the empty string.
            if (pf.get("name") or "").strip():
                custom_props["patient-friendly"] = pf["name"]
            if (pf.get("match_type") or "").strip():
                custom_props["match-type"] = pf["match_type"]
            # CR6-003: canonical_system is not a _PF_CODE_FIELDS entry, so
            # a whitespace-only value passed the EV5675-2 rule and was
            # emitted as canonical-system. Read it stripped once.
            raw_sab = (pf.get("canonical_system") or "").strip()
            # EV5675-4: a canonical code names a concept of its canonical
            # system; without the system the client cannot resolve it.
            if (pf.get("canonical_code") or "").strip() and not raw_sab:
                logger.warning(
                    "Patient-friendly entry for source=%r code=%r has "
                    "canonical_code without canonical_system (%r); neither "
                    "is emitted. Re-generate the artifact.",
                    source, code, pf["canonical_code"],
                )
            if (pf.get("canonical_code") or "").strip() and raw_sab:
                custom_props["canonical-code"] = pf.get("canonical_code")
                # Translate the raw UMLS SAB label (e.g. "icd10") stored in the
                # patient-friendly JSON to the FHIR R4 canonical system URI
                # (e.g. "http://hl7.org/fhir/sid/icd-10-cm"). Per CS-01 SKEPTIC
                # QA-043: echoing the raw SAB label verbatim produces a value
                # that is not a FHIR URI — clients parsing it as Coding.system
                # get a string that doesn't resolve. Fall back to the raw
                # value only if translation fails (unrecognized SAB), and log
                # at WARNING per GLOBAL_RULES.md "Silent Fallbacks" — silent
                # raw-label emission is silent-wrong-answer if a future source
                # addition outpaces the _SAB_LABEL_TO_SOURCE map. CS-01
                # HISTORIAN QA-044.
                fhir_uri = sab_label_to_fhir_uri(raw_sab) if raw_sab else None
                if fhir_uri:
                    custom_props["canonical-system"] = fhir_uri
                elif raw_sab:
                    logger.warning(
                        "sab_label_to_fhir_uri(%r) returned None — emitting raw "
                        "SAB label as canonical-system. Add %r to "
                        "engines.fhir._SAB_LABEL_TO_SOURCE to translate.",
                        raw_sab, raw_sab.lower(),
                    )
                    custom_props["canonical-system"] = raw_sab
            if (pf.get("tty") or "").strip():
                custom_props["tty"] = pf.get("tty")

        return build_parameters_lookup(
            code_info,
            system_uri=canonical_uri,
            custom_properties=custom_props,
        )

    # -- CodeSystem $validate-code --
    @app.get("/fhir/CodeSystem/$validate-code")
    async def validate_get(
        request: Request,
        # min_length=1: per FHIR R4 $validate-code prose, "a client SHALL
        # provide one (and only one) of (code+system, coding, codeableConcept)"
        # — an empty string is NOT providing a value. Without min_length=1
        # the handler returns 200 + result=false + message "Code  is not
        # valid" (silent-wrong-answer). Found by SKEPTIC iteration TS-02
        # (QA-002).
        #
        # c-fixbatch2 (H3): inferSystem is NOT a CodeSystem parameter
        # (R4 §4.8.21.2 declares it only on ValueSet/$validate-code);
        # presence is rejected 400 naming the ValueSet surface. system
        # is optional in the SIGNATURE so the inferSystem rejection can
        # fire before the missing-system 422 (a missing system without
        # inferSystem is still the 400 'system is required').
        system: str | None = Query(None, min_length=1),
        code: str = Query(..., min_length=1),
        version: str | None = Query(None, description="Code system version (rejected — single-version server, H1)"),
        systemVersion: str | None = Query(None, description="Code system version (rejected — single-version server, H1)"),
        date: str | None = Query(None, description="FHIR dateTime (shape-validated; versioned validation unsupported, H4)"),
        inferSystem: str | None = Query(
            None,
            description=(
                "NOT a CodeSystem/$validate-code parameter (R4 §4.8.21.2 "
                "declares it only on ValueSet/$validate-code); presence "
                "is rejected (H3 fix)."
            ),
        ),
        display: str | None = Query(
            None,
            description="Display string to verify against the code (per FHIR R4 $validate-code).",
        ),
    ):
        # c-fixbatch2: §4.9.2 work-or-error on the In-param matrix.
        try:
            reject_unsupported_version_params(
                version=version, system_version=systemVersion,
            )
            # U3 fix (TS-17): unknown-param rejection on this op too.
            reject_unknown_query_params(
                request, _CS_VALIDATE_KNOWN_PARAMS, "$validate-code",
            )
            # Empty-string drift PROMOTED pattern: '' means absent.
            if date:
                validate_fhir_date(date, "date")
            if inferSystem is not None:
                raise ValueError(
                    "inferSystem is not a CodeSystem/$validate-code "
                    "parameter: R4 §4.8.21.2 declares it only on "
                    "ValueSet/$validate-code. Use the ValueSet operation."
                )
            if system is None:
                raise ValueError("system is required.")
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        payload = await _run_lane(
            request, _executor(request), _do_validate, _engine(request),
            system, code, display=display, codeable_concept_pairs=None,
        )
        return _respond(request, payload)

    @app.post("/fhir/CodeSystem/$validate-code")
    async def validate_post(request: Request, body: dict[str, Any]):
        # CR-001 (v0.0.13 review): GET↔POST parity on the unknown-param
        # guards (TS-45 FA4/FA5 — mirrors lookup_post / vs_validate_post).
        try:
            reject_unknown_query_params(
                request, _CS_VALIDATE_KNOWN_PARAMS, "$validate-code",
            )
            # CR-001 (TS-45 FA5): query-string version/systemVersion
            # rejected like the GET twin (H1/U4 family).
            reject_unsupported_version_params(
                version=request.query_params.get("version"),
                system_version=request.query_params.get("systemVersion"),
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        unknown_body = (
            _parameter_names_present(body) - _CS_VALIDATE_KNOWN_PARAMS
        )
        if unknown_body:
            return _fhir_error_response(
                request, 400,
                f"Unsupported $validate-code parameter(s): "
                f"{', '.join(sorted(unknown_body))}.",
            )
        params = _parse_parameters(body)
        system = params.get("system")
        code = params.get("code")
        display = params.get("display")
        # FHIR R4 $validate-code: 'a client SHALL provide one (and only one) of
        # the parameters (code+system, coding, or codeableConcept).' Allow
        # `coding` and `codeableConcept` as complete alternatives to system+code
        # (TS-02 HISTORIAN QA-023 wired `coding`; EXPLORER QA-026 wires
        # `codeableConcept` — same shape, same root cause).
        codeable_pairs: list[tuple[str, str]] | None = None
        if (not system or not code):
            coding_pair = _extract_coding_from_parameters(body)
            if coding_pair is None:
                # CodeSystem/$validate-code codeableConcept semantics (CS-03
                # SKEPTIC QA-049): "The server returns true if one of the
                # coding values is in the code system". The full list of
                # codings MUST be examined — picking just the first coding
                # silently wrong-answers when the first coding is invalid
                # but a later coding is valid.
                codeable_pairs = _extract_all_coding_pairs_from_codeable_concept(body)
                if codeable_pairs:
                    system, code = codeable_pairs[0]
            elif coding_pair is not None:
                system, code = coding_pair
        # c-fixbatch2 (H3): inferSystem is ValueSet-only (R4 §4.8.21.2);
        # presence on the CodeSystem surface is rejected (previously
        # parsed-then-dropped, then a misleading 'system and code are
        # required' 400 fired).
        if "inferSystem" in _parameter_names_present(body):
            return _fhir_error_response(
                request, 400,
                "inferSystem is not a CodeSystem/$validate-code "
                "parameter: R4 §4.8.21.2 declares it only on "
                "ValueSet/$validate-code. Use the ValueSet operation.",
            )
        if not system or not code:
            return _fhir_error_response(request, 400, "system and code are required.")
        # c-fixbatch2: H1/H4 body-param parity with the GET route.
        try:
            reject_unsupported_version_params(
                version=params.get("version"),
                system_version=params.get("systemVersion"),
            )
            body_date = params.get("date")
            if body_date is None:
                body_date = _raw_parameter_value(body, "date")
            # Empty-string drift PROMOTED pattern: '' means absent.
            if body_date:
                validate_fhir_date(str(body_date), "date")
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        payload = await _run_lane(
            request, _executor(request), _do_validate, _engine(request),
            system, code, display=display, codeable_concept_pairs=codeable_pairs,
        )
        return _respond(request, payload)

    def _do_validate(
        engine: LocalDuckDBEngine,
        system_uri: str,
        code: str,
        *,
        display: str | None = None,
        codeable_concept_pairs: list[tuple[str, str]] | None = None,
    ):
        # CodeSystem/$validate-code (CS-03 SKEPTIC QA-049): when a
        # codeableConcept is supplied, the spec mandates "The server returns
        # true if one of the coding values is in the code system". The full
        # list MUST be examined — picking only the first coding is silent-
        # wrong-answer.
        if codeable_concept_pairs:
            matched_info: CodeInfo | None = None
            matched_uri: str | None = None
            matched_code: str | None = None
            for cc_uri, cc_code in codeable_concept_pairs:
                cc_source = fhir_uri_to_system(cc_uri)
                if cc_source is None:
                    continue
                cc_results = get_code_infos([CodeRef(cc_source, cc_code)], engine=engine)
                if cc_results and cc_results[0] is not None:
                    matched_info = cc_results[0]
                    matched_uri = cc_uri
                    matched_code = cc_code
                    break
            if matched_info is not None:
                # At least one coding matched → result=true. Display mismatch
                # semantics only apply to the system-supplied `display` against
                # the matched code; for codeableConcept, the spec does not
                # mandate display enforcement.
                #
                # CR-025 (milestone-3 review): wrap ``matched_uri`` through
                # ``canonical_system_uri`` so the Out ``system`` parameter
                # is the canonical FHIR URI (not the client-supplied alias).
                # The sibling scalar-system path (line 1715) was fixed in
                # milestone-2 (CR-007); this codeableConcept branch was
                # missed. Same client-input-as-canonical drift pattern
                # (count=8 cumulative). Spec: FHIR R4 §4.8.21.1 Out
                # ``system``.
                canonical_matched_uri = (
                    canonical_system_uri(matched_uri) if matched_uri else system_uri
                )
                return build_parameters_validate(
                    True,
                    system_uri=canonical_matched_uri,
                    code=matched_code or code,
                    display=display,
                    code_info=matched_info,
                )
            # No coding matched → result=false. Use the first pair for the
            # response shape (system/code echoed for client context).
            first_uri, first_code = codeable_concept_pairs[0]
            return build_parameters_validate(
                False,
                system_uri=first_uri,
                code=first_code,
                display=display,
                code_info=None,
                message="None of the codings in the codeableConcept are in the code system.",
            )
        source = fhir_uri_to_system(system_uri)
        if source is None:
            return _fhir_error(400, f"Unrecognized system URI: {system_uri}")
        # CS-03 HISTORIAN QA-051: re-resolve to the canonical FHIR URI before
        # passing to the response builder. Without this, the Out `system`
        # parameter echoes the client input verbatim — including aliases
        # (urn:oid:...) and trailing-slash variants. This is the same drift
        # pattern as CS-02 HISTORIAN QA-047 in `_do_lookup` (count=5 of the
        # client-input-as-canonical drift pattern). SKEPTIC's QA-048 display
        # mismatch fix did NOT include this re-resolution; HISTORIAN caught
        # the regression. The SYSTEM_TO_FHIR_URI registry is the canonical
        # source of truth per GLOBAL_RULES.md.
        # Structural fix (milestone-2 review): delegate to the shared
        # ``canonical_system_uri`` helper (CR-011/012/013 pattern).
        canonical_uri = canonical_system_uri(system_uri, source=source)
        # QC-324 empty-code family: a whitespace-only code passes the GET
        # min_length=1 guard and POST shape checks, but the service boundary
        # (validate_code_nonempty, QC-422) raises ValueError — which
        # previously propagated as 500 + traceback. Reject as 400 here at
        # the worker boundary (same shape as _do_translate).
        if not str(code).strip():
            return _fhir_error(400, f"code must be a non-empty string, got {code!r}")
        results = get_code_infos([CodeRef(source, code)], engine=engine)
        code_info = results[0] if results else None
        # CS-03 SKEPTIC QA-048: enforce display mismatch per spec example
        # response. When the client supplies a `display` AND the engine has a
        # canonical display AND they don't match → result=false + message +
        # canonical display. Spec: https://hl7.org/fhir/R4/codesystem-operation-
        # validate-code.html "Response: When the request can be processed ok".
        canonical_display = code_info.name if code_info and code_info.name else None
        if (
            code_info is not None
            and display is not None
            and canonical_display is not None
            and display != canonical_display
        ):
            return build_parameters_validate(
                False,
                system_uri=canonical_uri,
                code=code,
                display=display,
                code_info=code_info,
                message=f'The display "{display}" is incorrect',
            )
        # Code unknown → result=false with optional message. Spec Out message:
        # "Error details, if result = false". A bare result=false is also
        # conformant (cardinality 0..1) but a message improves clinical UX.
        if code_info is None:
            return build_parameters_validate(
                False,
                system_uri=canonical_uri,
                code=code,
                display=display,
                code_info=None,
                message=f"Code {code} is not valid in code system {canonical_uri}.",
            )
        return build_parameters_validate(
            True,
            system_uri=canonical_uri,
            code=code,
            display=display,
            code_info=code_info,
        )

    # -- ValueSet $validate-code --
    # FHIR R4 §4.7.1.2: servers exposing $validate-code on CodeSystem SHALL also
    # expose it on ValueSet. Found missing by SKEPTIC iteration TS-02 (QA-013).
    # The semantic is: does the supplied (system, code) belong to the ValueSet's
    # expansion? For now, without persisted ValueSets, we resolve code presence in
    # the underlying code system and report result accordingly, with a `message`
    # noting the ValueSet scope is approximate. Full membership evaluation against
    # a ValueSet's compose rules is a future enhancement.
    @app.get("/fhir/ValueSet/$validate-code")
    async def vs_validate_get(
        request: Request,
        url: str | None = Query(None, description="ValueSet canonical URL"),
        code: str | None = Query(None, description="The code to validate"),
        system: str | None = Query(None, description="The code system URI for the code"),
        codeableConcept: str | None = Query(None),
        display: str | None = Query(None, description="Display string to verify"),
        inferSystem: str | None = Query(
            None,
            description=(
                "R4 §4.9.18: if true, the server infers the system from "
                "the code shape (SCTID → SNOMED CT) when system is absent "
                "(H3 fix — declared ONLY on this ValueSet surface)."
            ),
        ),
    ):
        # EV06-SKEPTIC-1: the TS-17/U3 unknown-param rejection family was
        # wired to every GET route EXCEPT this one — _VS_VALIDATE_KNOWN_PARAMS
        # existed but no reject_unknown_query_params call consulted it, so
        # bogusParam=1 silently 200'd here while 400ing on every sibling
        # operation's GET (the EA family's last GET gap).
        try:
            reject_unknown_query_params(
                request, _VS_VALIDATE_KNOWN_PARAMS, "$validate-code",
            )
            # EV5694-3: the date shape check every handler that declares
            # `date` runs (EV06-SKEPTIC-2); the batch seam already ran it.
            query_date = request.query_params.get("date")
            if query_date is not None:
                validate_fhir_date(query_date, "date")
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        # c-fixbatch2 (H3): inferSystem is a ValueSet/$validate-code-only
        # parameter; honored here (SCTID-shape inference fills a missing
        # system), rejected on the CodeSystem surface.
        if inferSystem is not None and not system and code:
            if str(inferSystem).lower() in ("true", "1"):
                inferred = infer_system_uri(code)
                if inferred is None:
                    return _fhir_error_response(
                        request, 400,
                        f"Cannot infer a code system from code {code!r}: "
                        "only SCTID-shaped codes (6-18 digit integers) "
                        "can be inferred as SNOMED CT. Supply system "
                        "explicitly.",
                    )
                system = inferred
        # VS-05 SKEPTIC QA-069: pass codeableConcept pairs through to the
        # handler so the multi-coding "any match → true" semantic is honored
        # (mirrors CS-03 SKEPTIC QA-049 on the sibling CodeSystem handler).
        # On GET, codeableConcept is a query param (string) — not usable for
        # multi-coding; the POST path carries the structured body. None here.
        payload = await _run_lane(
            request, _executor(request), _do_vs_validate, _engine(request),
            url=url, code=code, system_uri=system, display=display,
            codeable_concept_pairs=None,
        )
        return _respond(request, payload)

    @app.post("/fhir/ValueSet/$validate-code")
    async def vs_validate_post(request: Request, body: dict[str, Any]):
        # EV06-SKEPTIC-1 (POST mirror): query-side + body-side unknown-param
        # rejection, matching the GET route's guard. Body names beyond the
        # declared set were silently 200'd (same shape as TS-45 FA4's three
        # open ops — wired here because this chunk owns the surface).
        try:
            reject_unknown_query_params(
                request, _VS_VALIDATE_KNOWN_PARAMS, "$validate-code",
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        unknown_body = _parameter_names_present(body) - _VS_VALIDATE_KNOWN_PARAMS
        if unknown_body:
            return _fhir_error_response(
                request, 400,
                f"Unsupported $validate-code parameter(s): "
                f"{', '.join(sorted(unknown_body))}.",
            )
        # EV5694-3: as on GET.
        body_date = _raw_parameter_value(body, "date")
        if body_date is not None and body_date != "":
            try:
                validate_fhir_date(str(body_date), "date")
            except ValueError as exc:
                return _fhir_error_response(request, 400, str(exc))
        params = _parse_parameters(body)
        url = params.get("url")
        code = params.get("code")
        system_uri = params.get("system")
        display = params.get("display")
        # FHIR R4 ValueSet/$validate-code: same alternative-encoding rule as
        # CodeSystem/$validate-code. Spec In Parameters lists `coding` and
        # `codeableConcept` as alternatives to system+code. Without these
        # branches, a spec-compliant POST is silently rejected with 400
        # 'code and system are required for $validate-code.' (TS-02 EXPLORER
        # QA-028 — same root cause as HISTORIAN QA-022/QA-023; the
        # `_extract_coding_from_parameters` helper existed but was never
        # wired into this handler.)
        #
        # VS-05 SKEPTIC QA-069: codeableConcept multi-coding semantics
        # (mirrors CS-03 SKEPTIC QA-049 on the sibling CodeSystem handler).
        # The spec mandates "The server returns true if one of the coding
        # values is in the code system". The prior implementation used the
        # SINGLE-PAIR helper (`_extract_codeable_concept_from_parameters`)
        # which silently picks the FIRST coding — wrong-answer when the
        # first coding is invalid but a later coding is valid. The fix wires
        # the ALL-PAIRS helper and passes the list through to
        # ``_do_vs_validate`` for iteration.
        codeable_pairs: list[tuple[str, str]] | None = None
        if (not code or not system_uri):
            coding_pair = _extract_coding_from_parameters(body)
            if coding_pair is None:
                codeable_pairs = _extract_all_coding_pairs_from_codeable_concept(body)
                if codeable_pairs:
                    system_uri, code = codeable_pairs[0]
            elif coding_pair is not None:
                system_uri, code = coding_pair
        # c-fixbatch2 (H3): inferSystem honored on the ValueSet surface
        # (R4 §4.9.18) — SCTID-shape inference fills a missing system.
        raw_infer = _raw_parameter_value(body, "inferSystem")
        if (
            not system_uri
            and code
            and raw_infer is not None
            and str(raw_infer).lower() in ("true", "1")
        ):
            inferred = infer_system_uri(code)
            if inferred is None:
                return _fhir_error_response(
                    request, 400,
                    f"Cannot infer a code system from code {code!r}: "
                    "only SCTID-shaped codes (6-18 digit integers) can "
                    "be inferred as SNOMED CT. Supply system explicitly.",
                )
            system_uri = inferred
        if not codeable_pairs and (not code or not system_uri):
            return _fhir_error_response(request, 400, "code and system are required for $validate-code.")
        payload = await _run_lane(
            request, _executor(request), _do_vs_validate, _engine(request),
            url=url, code=code, system_uri=system_uri, display=display,
            codeable_concept_pairs=codeable_pairs,
        )
        return _respond(request, payload)

    def _do_vs_validate(
        engine: LocalDuckDBEngine,
        *,
        url: str | None,
        code: str | None,
        system_uri: str | None,
        display: str | None,
        codeable_concept_pairs: list[tuple[str, str]] | None = None,
    ):
        # V1 fix (TS-09, registry flip v10): when a ValueSet url is
        # supplied, membership MUST be scoped to that set. The server has
        # no persisted ValueSets; the resolvable url forms are SNOMED CT
        # implicit sets ({snomed}/{code}?fhir_vs[=isa] and the
        # spec-canonical {snomed}?fhir_vs=isa/{code}). For those, the
        # membership test is "code == root OR code is a descendant of
        # root" via the same BFS the $expand surface uses. Any other url
        # names a ValueSet this server cannot resolve — 400 (was: silent
        # spec-compat acceptance of ANY url with an unscoped existence
        # check, which validated out-of-system codes TRUE).
        vs_gate: tuple[str, str] | None = None  # (source, root_code)
        if url:
            try:
                vs_gate = resolve_implicit_vs_gate(url, engine)
            except ValueError as exc:
                # Gate resolution failure is input validation (unknown
                # ValueSet form / unknown root) — 400, never a silent
                # unscoped TRUE (the V1 gap) nor a 500.
                return _fhir_error(400, str(exc))
        if codeable_concept_pairs:
            matched_info: CodeInfo | None = None
            matched_uri: str | None = None
            matched_code: str | None = None
            for cc_uri, cc_code in codeable_concept_pairs:
                cc_source = fhir_uri_to_system(cc_uri)
                if cc_source is None:
                    continue
                cc_results = get_code_infos([CodeRef(cc_source, cc_code)], engine=engine)
                if cc_results and cc_results[0] is not None:
                    # V1 fix (code-review R1): the codeableConcept "any
                    # coding" contract is "in the VALUE SET", not merely
                    # in the code system — apply the same membership
                    # gate as the scalar path; keep scanning on
                    # non-member codings.
                    if vs_gate is not None and not vs_membership(
                        engine, vs_gate, cc_source, cc_code
                    ):
                        continue
                    matched_info = cc_results[0]
                    matched_uri = cc_uri
                    matched_code = cc_code
                    break
            if matched_info is not None:
                # At least one coding matched → result=true. Display mismatch
                # semantics only apply to the system-supplied `display` against
                # the matched code; for codeableConcept, the spec does not
                # mandate display enforcement (CS-03 SKEPTIC AUDIT-002).
                #
                # CR-025 (milestone-3 review): wrap ``matched_uri`` through
                # ``canonical_system_uri`` so the Out ``system`` parameter
                # is the canonical FHIR URI (not the client-supplied alias).
                # The sibling scalar-system path (line 1898) was fixed in
                # milestone-2 (CR-011); this codeableConcept branch was
                # missed. Same client-input-as-canonical drift pattern
                # (count=8 cumulative). Spec: FHIR R4 §4.8.21.1 Out
                # ``system``.
                canonical_matched_uri = (
                    canonical_system_uri(matched_uri) if matched_uri else (system_uri or "")
                )
                return build_parameters_validate(
                    True,
                    system_uri=canonical_matched_uri,
                    code=matched_code or code or "",
                    display=display,
                    code_info=matched_info,
                )
            first_uri = codeable_concept_pairs[0][0] if codeable_concept_pairs else (system_uri or "")
            first_code = codeable_concept_pairs[0][1] if codeable_concept_pairs else (code or "")
            return build_parameters_validate(
                False,
                system_uri=first_uri,
                code=first_code,
                display=display,
                code_info=None,
                message="None of the codings in the codeableConcept are in the code system.",
            )
        if not system_uri:
            return _fhir_error(400, "system is required for $validate-code.")
        if not code:
            return _fhir_error(400, "code is required for $validate-code.")
        source = fhir_uri_to_system(system_uri)
        if source is None:
            return _fhir_error(400, f"Unrecognized system URI: {system_uri}")
        # CR-011 (milestone-2 review): re-resolve to the canonical FHIR URI
        # before passing to the response builder. Without this, the Out
        # `system` parameter echoes the client input verbatim — including
        # aliases (urn:oid:...) and trailing-slash variants. Same client-
        # input-as-canonical drift pattern as CS-02 HISTORIAN QA-047
        # (_do_lookup) and CS-03 HISTORIAN QA-051 (_do_validate); this
        # ValueSet/$validate-code handler was missed. Spec: FHIR R4 §4.8.21.1
        # Out `system`. Structural fix: shared ``canonical_system_uri``.
        canonical_uri = canonical_system_uri(system_uri, source=source)
        # QC-324 empty-code family: a whitespace-only code passes the GET
        # min_length=1 guard and POST shape checks, but the service boundary
        # (validate_code_nonempty, QC-422) raises ValueError — which
        # previously propagated as 500 + traceback. Reject as 400 here at
        # the worker boundary (same shape as _do_translate).
        if not str(code).strip():
            return _fhir_error(400, f"code must be a non-empty string, got {code!r}")
        results = get_code_infos([CodeRef(source, code)], engine=engine)
        code_info = results[0] if results else None
        # CF-SKEPTIC-CS03-01 (MEDIUM, RESOLVED in VS-05 SKEPTIC): enforce
        # display mismatch per spec example response, mirroring CS-03 SKEPTIC
        # QA-048 on the sibling CodeSystem/$validate-code handler. The carry-
        # forward was opened in CS-03 SKEPTIC and pinned by CS-03 TERMINOLOGIST
        # test_t60 (asserts the CURRENT-buggy behavior; the probe was updated
        # in the same PR as this fix). Spec: FHIR R4 In Parameters ``display``:
        # "A display to verify" + Out Parameters example showing result=false +
        # message + canonical display. The same structural shape applies to
        # ValueSet/$validate-code per FHIR R4 §4.9.3 cross-reference to the
        # CodeSystem operation.
        canonical_display = code_info.name if code_info and code_info.name else None
        if (
            code_info is not None
            and display is not None
            and canonical_display is not None
            and display != canonical_display
        ):
            return build_parameters_validate(
                False,
                system_uri=canonical_uri,
                code=code,
                display=display,
                code_info=code_info,
                message=f'The display "{display}" is incorrect',
            )
        if code_info is None:
            return build_parameters_validate(
                False,
                system_uri=canonical_uri,
                code=code,
                display=display,
                code_info=None,
                message=f"Code {code} is not valid in code system {canonical_uri}.",
            )
        if vs_gate is not None:
            # V1 fix: url-scoped membership. The code exists in its system,
            # but the question is membership in the referenced ValueSet.
            if not vs_membership(engine, vs_gate, source, code):
                return build_parameters_validate(
                    False,
                    system_uri=canonical_uri,
                    code=code,
                    display=display,
                    code_info=code_info,
                    message=(
                        f"Code {code} is not in the ValueSet {url} "
                        "(implicit SNOMED isa set: not the root and not "
                        "a descendant)."
                    ),
                )
        return build_parameters_validate(
            code_info is not None,
            system_uri=canonical_uri,
            code=code,
            display=display,
            code_info=code_info,
        )

    # -- ConceptMap $translate --
    @app.get("/fhir/ConceptMap/$translate")
    async def translate_get(
        request: Request,
        # min_length=1: per FHIR R4 $translate prose, system+code are the
        # primary input (alternatives: coding, codeableConcept). An empty
        # string is NOT providing a value. Same silent-wrong-answer shape
        # as TS-02 SKEPTIC QA-001/QA-002/QA-003 — applied here defensively
        # for sibling-handler parity even though no probe currently
        # exercises the case (the empty-string walk-through to
        # _do_translate would return 200 + result=false).
        system: str = Query(..., min_length=1, description="Source system URI"),
        # N1/N2 fix (TS-15, registry flips n10-n21): the url parameter
        # now RESOLVES. The server serves ONE implicit ConceptMap — the
        # UMLS CUI crosswalk (any admitted system ↔ any admitted system)
        # — exposed as IMPLICIT_CONCEPT_MAP_URL. A provided url must
        # match it exactly (any version suffix or conceptMapVersion is
        # rejected: the implicit map is unversioned); anything else 400s
        # naming the supported value, instead of silently translating
        # under the wrong map's name.
        url: str | None = Query(
            None,
            description=(
                "ConceptMap canonical URL to use. This server serves one "
                f"implicit map ({IMPLICIT_CONCEPT_MAP_URL}); other urls are "
                "rejected with 400."
            ),
        ),
        conceptMapVersion: str | None = Query(
            None,
            description=(
                "ConceptMap version. The implicit map is unversioned; any "
                "value is rejected with 400."
            ),
        ),
        # QC finding 2026-08-10: FHIR R4 OperationDefinition names this
        # parameter "sourceCode". Accept BOTH "code" (simplified shorthand)
        # and "sourceCode" (spec name) so EHRs following the R4 spec don't
        # get a 422 on GET. POST Parameters body already handles sourceCode
        # via _extract_translate_params.
        code: str | None = Query(None, min_length=1, description="Source code (shorthand)"),
        sourceCode: str | None = Query(None, min_length=1, description="Source code (R4 spec name)"),
        # QC-423 (MEDIUM): min_length=1 — an empty targetsystem previously
        # fell through the `if target_uri:` truthiness check in _do_translate
        # and WIDENED to all targets, identical to omitting the parameter
        # (the sibling CLI/Python/MCP surfaces reject the same input).
        # V2/V3 fix (TS-18): the declared name was `targetsystem`
        # (all-lowercase) while the R4 §4.9.13.1 OperationDefinition names
        # it `targetSystem` — FastAPI query matching is case-sensitive, so
        # every spec-conformant client's camelCase param was silently
        # dropped as unknown and the request WIDENED to all target systems
        # (LOINC-targeted translate returned ICD-10-CM matches at 200).
        # The declared name is now the spec's; the lowercase spelling is
        # retained as an alias for backwards compatibility.
        targetSystem: str | None = Query(
            None, min_length=1, alias="targetSystem",
            description="Target system URI (R4 §4.9.13.1 name; 'targetsystem' accepted as legacy alias)",
        ),
        targetsystem: str | None = Query(
            None, min_length=1, description="Legacy lowercase alias for targetSystem",
        ),
        source: str | None = Query(
            None,
            description="Canonical ConceptMap URL to use (per FHIR R4 $translate). Passed through; not yet used to select a named ConceptMap.",
        ),
        targetCode: str | None = Query(
            None,
            description="Target code — used with reverse=true to find source codes mapping to this target.",
        ),
    ):
        actual_code = code or sourceCode
        if not actual_code:
            return _fhir_error_response(request, 422, "Either 'code' or 'sourceCode' parameter is required.")
        try:
            resolve_concept_map_url(url, conceptMapVersion)
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        # V3 fix (TS-18): R4 §4.9.13.1 declares targetSystem 1..1 — a
        # translation without a declared target silently widens to every
        # system the engine has a crosswalk for (200 + cross-system
        # matches). Require it, mirroring the system/code enforcement on
        # the same op.
        effective_target = targetSystem or targetsystem
        if not effective_target:
            return _fhir_error_response(
                request, 400,
                "targetSystem is required: this server translates only "
                "against an explicit target system (R4 §4.9.13.1 declares "
                "it 1..1). Omitting it previously widened results to every "
                "system silently.",
            )
        # W4 fix (TS-19): the EA family's last GET op — reject unknown
        # query params (FastAPI drops undeclared ones silently).
        try:
            reject_unknown_query_params(
                request, _TRANSLATE_KNOWN_PARAMS, "$translate",
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        # T1 fix: reverse=true consults the map from the target side.
        reverse = request.query_params.get("reverse", "").lower() == "true"
        map_url = url if url in (
            ATHENA_CONCEPT_MAP_URL, ASSOCIATIONS_CONCEPT_MAP_URL,
        ) else None
        payload = await _run_lane(request, _executor(request), _do_translate, _engine(request), _athena_views(request), system, actual_code, effective_target, reverse, map_url)
        return _respond(request, payload)

    @app.post("/fhir/ConceptMap/$translate")
    async def translate_post(request: Request, body: dict[str, Any]):
        # EV5669-2 (LOW): the query string is a declared input on POST too
        # (QC-251: it is the default the body overrides), so an unknown
        # query parameter is refused here as translate_get refuses it. The
        # EV05-SKEPTIC-1 / CR-001 guard covered lookup, validate, subsumes,
        # search and extract; this operation was the one left out.
        try:
            reject_unknown_query_params(
                request, _TRANSLATE_KNOWN_PARAMS, "$translate",
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        # Per FHIR R4 $translate In Parameters: "One (and only one) of the in
        # parameters (code, coding, codeableConcept) must be provided, to
        # identify the code that is to be translated." The scalar-only
        # ``_parse_parameters`` drops ``valueCoding`` and
        # ``valueCodeableConcept`` silently — consult the coding and
        # codeableConcept extractors via ``_extract_translate_params`` when
        # scalar system/code are absent. Same shape as ``lookup_post``,
        # ``validate_post``, ``subsumes_post``. Found by CM-01 EXPLORER
        # (QA-001).
        system, code, targetsystem = _extract_translate_params(
            "POST", dict(request.query_params), body,
        )
        if not system or not code:
            return _fhir_error_response(request, 400, "system and code are required.")
        # V3 fix (TS-18): targetSystem required on POST exactly as GET.
        if not targetsystem:
            return _fhir_error_response(
                request, 400,
                "targetSystem is required: this server translates only "
                "against an explicit target system (R4 §4.9.13.1 declares "
                "it 1..1).",
            )
        # N1/N2 fix: map-selection params resolve on POST exactly as GET
        # (url must be the implicit map; version/conceptMapVersion
        # rejected — the map is unversioned). QC-251 contract: the query
        # string is the default, the Parameters body wins (EV5633-2: the
        # query url was accepted — it is a declared parameter — and then
        # ignored, so an athena-map request was answered from the
        # crosswalk).
        post_params = {
            **request.query_params,
            **_parse_parameters(body),
        }
        try:
            resolve_concept_map_url(
                post_params.get("url"), post_params.get("conceptMapVersion"),
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        # W4 fix (TS-19): body-side unknown-param rejection — the POST
        # Parameters body may carry entries the op does not declare;
        # _parse_parameters drops non-scalar types silently, so check
        # names directly (same helper the EA fix uses).
        unknown_body = _parameter_names_present(body) - _TRANSLATE_KNOWN_PARAMS
        if unknown_body:
            return _fhir_error_response(
                request, 400,
                f"Unsupported $translate parameter(s): "
                f"{', '.join(sorted(unknown_body))}. This server declares "
                "url, conceptMapVersion, system, code/sourceCode, "
                "targetSystem, source, targetCode, reverse, coding, "
                "codeableConcept.",
            )
        # T1 fix: reverse via body valueBoolean (scalar parse drops
        # booleans — read raw).
        # CR-004: the query string is the default here too.
        reverse_raw = _raw_parameter_value(body, "reverse")
        if reverse_raw is None:
            reverse_raw = request.query_params.get("reverse")
        reverse = reverse_raw is True or (
            isinstance(reverse_raw, str) and reverse_raw.lower() == "true"
        )
        post_url = post_params.get("url")
        map_url = post_url if post_url in (
            ATHENA_CONCEPT_MAP_URL, ASSOCIATIONS_CONCEPT_MAP_URL,
        ) else None
        payload = await _run_lane(request, _executor(request), _do_translate, _engine(request), _athena_views(request), system, code, targetsystem, reverse, map_url)
        return _respond(request, payload)

    def _athena_provider_con(engine: LocalDuckDBEngine, views: AthenaViews):
        """Provider seam (athena FDD decision C): table-backed engine
        DBs win when present (ingest-athena DBs keep working
        UNCHANGED); else the LOCAL Parquet snapshot attaches lazily
        (single-flight, read-only DuckDB views over the snapshot's
        parquet files — no table copies, no download on the request
        path); else None → the caller's unchanged 400 remedy. A
        present-but-invalid snapshot raises AthenaSnapshotError loud
        (503 upstream) — never a silent fallback to "no data".

        ``views`` is this app's own connection (EV5664-1): the snapshot's
        process-wide one is not safe under two callers, and a second app in
        the process is a second caller."""
        from medterm4ds.services.athena import _athena_tables_present

        if _athena_tables_present(engine.con):
            return engine.con
        from medterm4ds.services.athena_snapshot import AthenaSnapshotAbsentError

        try:
            return views.con
        except AthenaSnapshotAbsentError:
            return None

    def _do_translate_athena(
        engine: LocalDuckDBEngine,
        views: AthenaViews,
        source_uri: str,
        code: str,
        target_uri: str | None,
        reverse: bool,
    ):
        """Stage 4b: code → OMOP concept_id via the athena bridge.

        Per the design addendum: target must be urn:athena:concept-id;
        reverse unsupported (the bridge is code→id only); equivalence
        classes mirror the converter's (NATIVE_IDENTITY equal /
        deprecated-unmatched / relatedto). The query runs identically
        over either provider (engine tables or parquet snapshot views
        — same athena_concept schema, pinned by parity probes)."""
        # Canonicalize the client's source spelling BEFORE the vocab
        # correspondence check (EV1404/QC-02: the OID and trailing-slash
        # alias forms are accepted server-wide — $lookup resolves
        # urn:oid:2.16.840.1.113883.6.96 — but the raw comparison here
        # rejected them, a QC-006-class cross-surface divergence).
        from medterm4ds.engines.fhir import canonical_system_uri
        from medterm4ds.services.athena import (
            athena_vocabularies,
            translate_athena_concept,
        )

        # QC-324 empty-code family, as on the crosswalk branch of
        # _do_translate: this branch returns before that check, so a blank
        # code answered 200 result=false here (EV5635-1).
        if not str(code).strip():
            return _fhir_error(400, f"code must be a non-empty string, got {code!r}")
        source_uri = canonical_system_uri(source_uri) or source_uri
        if target_uri != "urn:athena:concept-id":
            return _fhir_error(
                400,
                "The athena ConceptMap translates to "
                f"urn:athena:concept-id only (got {target_uri!r}).",
            )
        if reverse:
            return _fhir_error(
                400,
                "reverse is not supported on the athena map: the "
                "bridge is code→concept_id only.",
            )
        vocabs = athena_vocabularies(source_uri)
        if not vocabs:
            return _fhir_error(
                400,
                f"Source system {source_uri!r} has no Athena "
                "vocabulary correspondence.",
            )
        from medterm4ds.services.athena_snapshot import AthenaSnapshotError

        try:
            con = _athena_provider_con(engine, views)
        except AthenaSnapshotError:
            # Present-but-invalid snapshot: loud 503, not the absent
            # remedy (silent-fallback prohibition — a corrupted
            # snapshot must never masquerade as "no athena data").
            logger.warning(
                "athena snapshot attach failed for $translate", exc_info=True,
            )
            return _fhir_error(
                503,
                "The pinned athena snapshot is present but invalid — "
                "re-run 'medterm4ds data cache-refresh --athena'.",
            )
        except duckdb.Error:
            # The attach itself failed on the database side (EV5637-3):
            # the same loud 503, naming where it failed. A programming
            # bug (TypeError, ...) is neither and propagates.
            logger.warning("athena snapshot attach failed for $translate", exc_info=True)
            return _fhir_error(
                503,
                "The pinned athena snapshot could not be attached — "
                "re-run 'medterm4ds data cache-refresh --athena'.",
            )
        if con is None:
            return _fhir_error(
                400,
                "No athena_* tables in this database — run "
                "'medterm4ds data ingest-athena' to use the athena "
                "ConceptMap.",
            )
        try:
            # One shared selection with the served code -> concept_id map
            # (translate_athena_concept): the standard concept first, then
            # the lowest concept_id.
            row = translate_athena_concept(con, source_uri, code)
        except duckdb.CatalogException:
            # Missing relation (athena tables absent in this database) —
            # the honest remedy 400. Any OTHER query failure (schema drift,
            # binder error, IO) propagates to the systemic duckdb.Error
            # handler (503) instead of masquerading as "no data"
            # (independent-review LOW, 2026-11-16).
            return _fhir_error(
                400,
                "No athena_* tables in this database — run "
                "'medterm4ds data ingest-athena' to use the athena "
                "ConceptMap.",
            )
        if row is None:
            return build_parameters_translate(
                [], source_system_uri=source_uri, source_code=code,
            )
        from medterm4ds.core.models import CodeMapping, CodeRef
        from medterm4ds.services.athena import NATIVE_IDENTITY_VOCABS

        concept_id, name, standard, invalid, vocab = row
        if invalid and standard == "S":
            relationship = "unmatched"
        elif (
            vocab in NATIVE_IDENTITY_VOCABS
            or (standard == "S" and vocab != "RxNorm Extension")
        ):
            relationship = "equivalent"
        else:
            relationship = "relatedto"
        mapping = CodeMapping(
            source=CodeRef(source="ATHENA", code=code),
            target=CodeRef(source="ATHENA", code=str(concept_id)),
            target_display=name,
            relationship=relationship,
            match_type="athena_bridge",
        )
        return build_parameters_translate(
            [mapping],
            source_system_uri=source_uri,
            source_code=code,
            target_system_uri="urn:athena:concept-id",
        )

    def _do_translate_associations(
        engine: LocalDuckDBEngine,
        source_uri: str,
        code: str,
        target_uri: str | None,
        reverse: bool,
    ):
        """Associations map (FDD §5): code → cid → name → graph entry →
        per-member target-filtered associated concepts.

        Contract: targetSystem must be one of the closed target-URI enum
        derived from the cid prefix registry (unknown → 400 listing
        them); reverse is 400 in v1; equivalence is relatedto for every
        edge; unknown/unassociated source codes are an honest 200
        result=false empty; displays are engine-canonical-first
        (get_code_infos — the $lookup path) with the graph's by_cid
        display as the documented fallback."""
        from medterm4ds.core.artifact_manifest import ManifestError
        from medterm4ds.core.models import CodeMapping
        from medterm4ds.services.associations import (
            ENGINE_TO_CANONICAL_SYSTEM,
            SOURCE_TO_PREFIXES,
            TARGET_SYSTEM_URIS,
            AssociationsLayoutError,
            get_associations_graph,
        )
        from medterm4ds.services.lookup import get_code_infos
        from medterm4ds.services.search import get_search_service

        if reverse:
            return _fhir_error(
                400,
                "reverse is not supported on the associations map in "
                "this release; the graph is served source→associated-"
                "targets only.",
            )
        if target_uri is None or not target_uri.strip():
            # The V3/QC-423 gate upstream should make this unreachable;
            # fail loudly rather than widening if it ever leaks through.
            return _fhir_error(
                400,
                "targetsystem must be a non-empty system URI when "
                "provided.",
            )
        # CR-003: canonicalize the client-supplied targetSystem through
        # the shared registry path BEFORE the closed-enum gate — the
        # same resolution _do_translate applies to its targetSystem
        # (fhir_uri_to_system → system_to_fhir_uri), so alias /
        # trailing-slash / uppercase-scheme forms every sibling surface
        # accepts resolve to the enum's canonical URI instead of 400ing
        # on an exact-string compare. Unresolvable forms stay raw and
        # still 400 with the full listing below.
        target_source = fhir_uri_to_system(target_uri)
        if target_source is not None:
            target_uri = system_to_fhir_uri(target_source) or target_uri
        if target_uri not in TARGET_SYSTEM_URIS:
            served = ", ".join(sorted(TARGET_SYSTEM_URIS))
            # The full listing is the load-bearing closed-enum signal
            # (AF3/AS2 doctrine); it is composed to fit the 256-char
            # diagnostics cap, so no client echo fits alongside it.
            return _fhir_error(
                400,
                "Associations map target systems: " + served,
            )
        source = fhir_uri_to_system(source_uri)
        if source is None:
            return _fhir_error(
                400, f"Unrecognized source system URI: {source_uri}"
            )
        if not str(code).strip():
            return _fhir_error(
                400, f"code must be a non-empty string, got {code!r}"
            )
        try:
            graph = get_associations_graph()
        except (AssociationsLayoutError, ManifestError) as exc:
            return _fhir_error(
                503,
                f"Associations artifacts unavailable: {exc} Provision "
                "with 'medterm4ds data cache-refresh --associations' "
                "and check network access + HF_TOKEN.",
            )
        # Decision F resolution chain: exact alias path via the shared
        # canonical index FIRST (SearchService accessor — no duplicate
        # index), then the deterministic derivation fallback.
        canonical_system = ENGINE_TO_CANONICAL_SYSTEM.get(source, source)
        try:
            index = get_search_service().code_to_canonical_id()
        except (RuntimeError, OSError, ImportError) as exc:
            return _fhir_error(
                503,
                "Canonical artifacts unavailable for the associations "
                f"source-resolution path: {exc} Provision with "
                "'medterm4ds data cache-refresh' and check network "
                "access + HF_TOKEN.",
            )
        cid = index.get((canonical_system, code))
        if cid is None:
            for prefix in SOURCE_TO_PREFIXES.get(source, ()):
                derived = f"{prefix}-{code}"
                if derived in graph.by_cid:
                    cid = derived
                    logger.info(
                        "associations $translate: derived cid %s for "
                        "(%s, %s) via the deterministic fallback (not "
                        "in the canonical alias index)", derived, source,
                        code,
                    )
                    break
        if cid is None:
            return build_parameters_translate(
                [], source_system_uri=source_uri, source_code=code,
            )
        entry = graph.entry_for_cid(cid)
        if entry is None:
            # Leaf cid or name-only product entry — honest empty.
            return build_parameters_translate(
                [], source_system_uri=source_uri, source_code=code,
            )
        try:
            members = [
                (bucket, member)
                for bucket, member in graph.members(entry)
                # Per-member target filtering on the parsed member cid
                # system (buckets MIX systems — never filter per-bucket).
                # parse_cid raises AssociationsLayoutError on an
                # unregistered prefix (fail-loud closed-set doctrine).
                if system_to_fhir_uri(
                    graph.parse_cid(member["cid"])[0]
                ) == target_uri
            ]
        except AssociationsLayoutError as exc:
            return _fhir_error(
                503, f"Associations graph contract violation: {exc}"
            )
        members.sort(key=lambda bm: graph.sort_key(bm[0], bm[1]))
        # Decision G displays: engine-canonical-first (the $lookup path),
        # graph by_cid display as documented fallback (INFO-logged).
        target_refs: list[CodeRef] = []
        seen_refs: set[tuple[str, str]] = set()
        parsed: dict[str, tuple[str, str]] = {}
        for _bucket, member in members:
            member_source, member_code = graph.parse_cid(member["cid"])
            parsed[member["cid"]] = (member_source, member_code)
            if (member_source, member_code) not in seen_refs:
                seen_refs.add((member_source, member_code))
                target_refs.append(
                    CodeRef(member_source, member_code)
                )
        engine_names: dict[tuple[str, str], str] = {}
        if target_refs:
            infos = get_code_infos(target_refs, engine=engine)
            for ref, info in zip(target_refs, infos, strict=True):
                if info is not None and info.name:
                    engine_names[(ref.source, ref.code)] = info.name
        mappings = []
        for _bucket, member in members:
            member_source, member_code = parsed[member["cid"]]
            display = engine_names.get((member_source, member_code))
            if display is None:
                display = graph.by_cid.get(member["cid"])
                if display is not None:
                    logger.info(
                        "associations $translate: engine has no atom for "
                        "(%s, %s); using the graph display %r",
                        member_source, member_code, display,
                    )
            mappings.append(CodeMapping(
                source=CodeRef(source, code),
                target=CodeRef(member_source, member_code),
                target_display=display,
                relationship="related-to",
                match_type="associations_bridge",
            ))
        canonical_source_uri = canonical_system_uri(
            source_uri, source=source
        )
        return build_parameters_translate(
            mappings,
            source_system_uri=canonical_source_uri,
            source_code=code,
        )

    def _do_translate(engine: LocalDuckDBEngine, views: AthenaViews, source_uri: str, code: str, target_uri: str | None, reverse: bool = False, map_url: str | None = None):
        # Stage 4b (athena design addendum): the opt-in Athena bridge
        # map — selected ONLY by explicit url; the default crosswalk
        # path below is untouched.
        if map_url == ATHENA_CONCEPT_MAP_URL:
            return _do_translate_athena(
                engine, views, source_uri, code, target_uri, reverse
            )
        # Associations map (FDD): sibling opt-in branch BEFORE the
        # generic crosswalk path (athena dispatch order).
        if map_url == ASSOCIATIONS_CONCEPT_MAP_URL:
            return _do_translate_associations(
                engine, source_uri, code, target_uri, reverse
            )
        # T1 fix (TS-02/TS-19): reverse=true asks "which codes map TO
        # this code?" instead of "what does this code map to?" The
        # engine's crosswalk is same-CUI (symmetric), so the match SET
        # is the same either way — the observable contract is that
        # reverse is CONSULTED: build_parameters_translate flips the
        # match orientation (concept carries the DECLARED input, source
        # carries the found partner) and the Out message names the
        # reverse direction. Previously the param was declared and
        # accepted but never consulted: forward and reverse responses
        # were byte-identical (registered 20261003b, resharpened
        # 20261009).
        source = fhir_uri_to_system(source_uri)
        if source is None:
            return _fhir_error(400, f"Unrecognized source system URI: {source_uri}")
        # QC-324 empty-code family: whitespace-only codes pass the GET
        # min_length=1 guard ('   ' has length 3) and the POST body shape
        # checks, but the service boundary (validate_code_nonempty via
        # get_code_mappings, QC-422) raises ValueError — which previously
        # propagated as 500 + traceback on BOTH routes. An empty code is
        # an input-validation failure: reject with 400 + OperationOutcome
        # (mirrors the $lookup/$validate-code empty-code handling).
        if not str(code).strip():
            return _fhir_error(400, f"code must be a non-empty string, got {code!r}")
        target_sources = []
        if target_uri is not None and not target_uri.strip():
            # QC-423 (MEDIUM): a whitespace-only targetsystem reached here via
            # the POST Parameters body (the GET route blocks '' with
            # min_length=1). An empty value is NOT "no filter" — reject
            # instead of widening to all systems.
            return _fhir_error(
                400, "targetsystem must be a non-empty system URI when provided."
            )
        if target_uri:
            target_source = fhir_uri_to_system(target_uri)
            if target_source is None:
                return _fhir_error(400, f"Unrecognized target system URI: {target_uri}")
            target_sources = [target_source]
        else:
            target_sources = list(_all_systems_except(source))
        # EV5669-1 (MEDIUM): the service and the engine answer a target the
        # database does not hold with ValueError (QC-414), and the code
        # validators raise it too. Without the wrapper the direct routes
        # answered 500 + text/plain where the batch entry (its own
        # boundary) and REST answered the message.
        try:
            mappings = get_code_mappings(
                [CodeRef(source, code)],
                engine=engine,
                target_sources=target_sources,
                max_results_per_code=50,
            )
        except ValueError as exc:
            return _fhir_error(400, str(exc))
        # CR-012 (milestone-2 review): re-resolve the source system URI to
        # canonical before passing to the response builder. Without this,
        # the Out ``match[].source.system`` field echoes the client-supplied
        # ``source_uri`` verbatim — including aliases (urn:oid:...) and
        # trailing-slash variants. The ``target.system`` field is already
        # canonical (resolved via ``system_to_fhir_uri(m.target.source)``
        # at responses.py:172); this fixes the source side to match. Same
        # client-input-as-canonical drift pattern as CR-011 / CR-013.
        # Spec: FHIR R4 §4.8.21.1 Out Coding.system. Structural fix:
        # shared ``canonical_system_uri``.
        canonical_source_uri = canonical_system_uri(source_uri, source=source)
        return build_parameters_translate(
            mappings,
            source_system_uri=canonical_source_uri,
            source_code=code,
            reverse=reverse,
        )

    # -- CodeSystem $subsumes --
    @app.get("/fhir/CodeSystem/$subsumes")
    async def subsumes_get(
        request: Request,
        # min_length=1: per FHIR R4 $subsumes prose, "a client SHALL provide
        # both a and b codes" — an empty string is NOT providing a value.
        # Without min_length=1 the handler returns 200 + outcome=not-
        # subsumed (silent-wrong-answer). Found by SKEPTIC iteration TS-02
        # (QA-003).
        system: str = Query(..., min_length=1),
        codeA: str = Query(..., min_length=1),
        codeB: str = Query(..., min_length=1),
        version: str | None = Query(None, description="Code system version (rejected — single-version server, H1)"),
    ):
        # c-fixbatch2 (H1): uniform single-version rejection across the
        # CodeSystem operations (cross-op consistency per cs05 e40).
        try:
            reject_unsupported_version_params(version=version)
            # U4 fix (TS-17): systemVersion uniform (was $validate-code-only).
            reject_unsupported_version_params(
                system_version=request.query_params.get("systemVersion"),
            )
            # U3 fix (TS-17): unknown-param rejection on this op too.
            reject_unknown_query_params(
                request, _SUBSUMES_KNOWN_PARAMS, "$subsumes",
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        payload = await _run_lane(request, _executor(request), _do_subsumes, _engine(request), system, codeA, codeB)
        return _respond(request, payload)

    @app.post("/fhir/CodeSystem/$subsumes")
    async def subsumes_post(request: Request, body: dict[str, Any]):
        # CR-001 (v0.0.13 review): GET↔POST parity on the unknown-param
        # guards (TS-45 FA4/FA5 — mirrors lookup_post / vs_validate_post).
        try:
            reject_unknown_query_params(
                request, _SUBSUMES_KNOWN_PARAMS, "$subsumes",
            )
            # CR-001 (TS-45 FA5): query-string version/systemVersion
            # rejected like the GET twin (H1/U4 family).
            reject_unsupported_version_params(
                version=request.query_params.get("version"),
                system_version=request.query_params.get("systemVersion"),
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        unknown_body = (
            _parameter_names_present(body) - _SUBSUMES_KNOWN_PARAMS
        )
        if unknown_body:
            return _fhir_error_response(
                request, 400,
                f"Unsupported $subsumes parameter(s): "
                f"{', '.join(sorted(unknown_body))}.",
            )
        params = _parse_parameters(body)
        system = params.get("system")
        code_a = params.get("codeA")
        code_b = params.get("codeB")
        # Per FHIR R4 §4.8.21.3 In Parameters: codingA/codingB (valueCoding) are
        # spec-listed alternatives to codeA/codeB (valueCode). The scalar-only
        # _parse_parameters drops valueCoding silently (TS-02 HISTORIAN QA-022
        # pattern class); consult the codingA/codingB extractors when the
        # scalar codeA/codeB are absent. Source:
        # https://hl7.org/fhir/R4/codesystem-operation-subsumes.html
        coding_a_pair = _extract_named_coding_from_parameters(body, "codingA")
        coding_b_pair = _extract_named_coding_from_parameters(body, "codingB")
        if not code_a and coding_a_pair is not None:
            code_a = coding_a_pair[1]
        if not code_b and coding_b_pair is not None:
            code_b = coding_b_pair[1]
        # U1 fix (TS-17): R4 §4.8.21.2 — the coding forms are
        # SELF-IDENTIFYING: system is 0..1 when the codings carry it. A
        # coding-only body previously 400'd demanding the scalars; derive
        # the system from the codings instead (they must agree — the
        # mixed-system check below still enforces a single system).
        if not system:
            derived = None
            if coding_a_pair is not None:
                derived = coding_a_pair[0]
            if coding_b_pair is not None:
                if derived is not None and canonical_system_uri(derived) != canonical_system_uri(coding_b_pair[0]):
                    return _fhir_error_response(
                        request, 400,
                        f"codingA system {coding_a_pair[0]!r} and codingB "
                        f"system {coding_b_pair[0]!r} differ; subsumption "
                        "requires a single code system.",
                    )
                derived = derived or coding_b_pair[0]
            system = derived
        if not system or not code_a or not code_b:
            return _fhir_error_response(request, 400, "system, codeA, and codeB are required.")
        # c-fixbatch2 (H1): body version parity with the GET route.
        # U4 fix (TS-17): systemVersion joins uniformly on POST bodies.
        try:
            reject_unsupported_version_params(
                version=params.get("version"),
                system_version=_raw_parameter_value(body, "systemVersion"),
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        # Mixed-system check (spec In `codingA`: "the relationships between the
        # code systems must be well established"). medterm4ds has no
        # cross-system relationship map today; when either coding references a
        # different system than `system`, the server SHALL error.
        if coding_a_pair is not None and canonical_system_uri(coding_a_pair[0]) != canonical_system_uri(system):
            # CR-023 (v0.0.1 code review): normalize through canonical_system_uri
            # so alias URIs (urn:oid:...) and trailing-slash variants resolve to
            # the same canonical identity before the inequality check. The prior
            # raw-string comparison falsely rejected same-system codings supplied
            # via alias.
            return _fhir_error_response(
                request,
                400,
                f"codingA system {coding_a_pair[0]!r} differs from subsumption "
                f"system {system!r}; cross-system relationships are not defined.",
            )
        if coding_b_pair is not None and canonical_system_uri(coding_b_pair[0]) != canonical_system_uri(system):
            return _fhir_error_response(
                request,
                400,
                f"codingB system {coding_b_pair[0]!r} differs from subsumption "
                f"system {system!r}; cross-system relationships are not defined.",
            )
        payload = await _run_lane(request, _executor(request), _do_subsumes, _engine(request), system, code_a, code_b)
        return _respond(request, payload)

    def _do_subsumes(engine: LocalDuckDBEngine, system_uri: str, code_a: str, code_b: str):
        source = fhir_uri_to_system(system_uri)
        if source is None:
            return _fhir_error(400, f"Unrecognized system URI: {system_uri}")
        if not str(code_a).strip():
            return _fhir_error(400, f"codeA must be a non-empty string, got {code_a!r}")
        if not str(code_b).strip():
            return _fhir_error(400, f"codeB must be a non-empty string, got {code_b!r}")
        # U2 fix (TS-17): the coding form rejects codes from other systems
        # (mixed-system check, spec: "relationships between the code systems
        # must be well established") but the SCALAR form returned a
        # confident `not-subsumed` for a codeB that exists only in another
        # system — identical clinical question, opposite verdict by
        # encoding. Validate both codes exist in the queried system so the
        # scalar form cannot assert a definitive negative about a code the
        # system does not carry (S1's unknown-code shape, applied at the
        # system boundary). EQUIVALENCE COMES FIRST: identical codes are
        # equal regardless of whether the server knows them (identity needs
        # no system knowledge — R4 outcome 'equivalent: the two codes are
        # the same').
        if code_a == code_b:
            return build_parameters_subsumes("equivalent")
        infos = get_code_infos(
            [CodeRef(source=source, code=c) for c in (code_a, code_b)],
            engine=engine,
        )
        for ref, info in zip((code_a, code_b), infos, strict=True):
            if not info:
                # EV5639-4: the lookup above is active-only. A code that has
                # atoms but none active is inactive, not unknown, and the
                # message says which (one historical lookup on this path).
                known_inactive = get_code_infos(
                    [CodeRef(source=source, code=ref)],
                    engine=engine,
                    resolve_mode="historical",
                )[0]
                if known_inactive:
                    return _fhir_error(
                        400,
                        f"Code {ref!r} is not active in code system {system_uri}; "
                        "subsumption is tested on active concepts only.",
                    )
                return _fhir_error(
                    400,
                    f"Code {ref!r} is not known in code system {system_uri}; "
                    "subsumption between different code systems is not "
                    "defined (use $translate for cross-system mappings).",
                )
        # Walk UP from the code that would be below (EV5640-1): its
        # ancestors are few, so a 'no' costs one small query per level. The
        # downward walk with early-exit explored the whole subtree of a
        # top-level codeA to depth 20 for every 'no' (6-70 s on the single
        # database lane, every other engine request waiting behind it).
        # Design §2 (Athena stage 2): when the opt-in flag is set AND the
        # engine's DB carries athena_* tables AND both codes resolve to
        # Athena concept_ids via the code-identity bridge, answer from the
        # PRECOMPUTED closure — exact, no caps (AN2: the VS02-01 family's
        # answer). UMLS codes are still validated above; the flag only
        # changes the RELATIONSHIP evidence source, never the input
        # contract. Off by default; parity must be measured before any
        # default change (the design's explicit instruction).
        if os.getenv("MEDTERM4DS_ATHENA_SUBSUMES", "") == "1":
            athena_outcome = _athena_subsumes_fast_path(
                engine, system_uri, code_a, code_b
            )
            if athena_outcome is not None:
                return build_parameters_subsumes(athena_outcome)
        a_ref = CodeRef(source=source, code=code_a)
        b_ref = CodeRef(source=source, code=code_b)
        if is_descendant(a_ref, b_ref, engine=engine, max_depth=20):
            return build_parameters_subsumes("subsumes")
        if is_descendant(b_ref, a_ref, engine=engine, max_depth=20):
            return build_parameters_subsumes("subsumed-by")
        return build_parameters_subsumes("not-subsumed")

    def _athena_subsumes_fast_path(
        engine: LocalDuckDBEngine,
        system_uri: str,
        code_a: str,
        code_b: str,
    ) -> str | None:
        """Athena closure fast path; None = fall back to the UMLS walk.

        Both codes must resolve to Athena concepts under the SAME
        vocabulary implied by the FHIR system (code-identity bridge);
        anything else falls through unchanged.
        """
        from medterm4ds.engines.fhir import fhir_uri_to_system
        from medterm4ds.services.athena import (
            ATHENA_VOCAB_TO_FHIR,
            athena_subsumes,
        )

        source = fhir_uri_to_system(system_uri)
        if source is None:
            return None
        vocabs = [
            v
            for v, uri in ATHENA_VOCAB_TO_FHIR.items()
            if uri == system_uri
            and v != "RxNorm Extension"
        ]
        if not vocabs:
            return None
        try:
            ids = {}
            for code in (code_a, code_b):
                row = engine.con.execute(
                    "SELECT concept_id FROM athena_concept "
                    "WHERE concept_code = ? "
                    f"AND vocabulary_id IN ({','.join('?' * len(vocabs))})",
                    [code, *vocabs],
                ).fetchone()
                if row is None:
                    return None  # not Athena-resolvable — fall through
                ids[code] = row[0]
        except duckdb.Error as exc:
            # EV5672-8 (LOW): no athena tables, or a failed query. A
            # programming bug (TypeError, ...) is not an operational failure
            # and must propagate (GLOBAL_RULES "No broad except Exception").
            logger.warning(
                "Athena subsumes fast path unavailable for %s / %s: %s. "
                "Falling back to the UMLS walk.",
                code_a, code_b, exc,
            )
            return None
        return athena_subsumes(engine.con, ids[code_a], ids[code_b])

    # -- CodeSystem $closure --
    @app.post("/fhir/CodeSystem/$closure")
    async def closure_post(
        request: Request,
        body: dict[str, Any],
    ):
        """Maintain a named closure table for fast subsumption checks.

        If no concepts are provided, initializes/resets the closure.
        If concepts are provided, adds them and returns the updated state.
        """
        params = _parse_parameters(body)
        # QC-306 (MEDIUM): per FHIR R4 §3.1.0.1.1, operation parameters MAY
        # come from the query string on POST. The QC-298 fix wired query
        # ``name`` into the BATCH dispatcher but this direct route only
        # consulted the Parameters body — the identical request succeeded
        # as a batch entry and 400'd direct. Mirror the batch side: body
        # wins, query string is the fallback.
        name = params.get("name") or request.query_params.get("name")
        if closure_name_missing(name):
            return _fhir_error_response(request, 400, "name parameter is required for $closure.")
        # W4 fix (TS-19): the EA family's last op. Unknown params on
        # $closure are not merely cosmetic — L1 (TS-14) showed a typo'd
        # param name (e.g. 'entities') silently falls into the RESET
        # branch and WIPES the closure. Rejecting unknown names closes
        # the destructive variant at the boundary.
        try:
            reject_unsupported_closure_params(request, body)
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        _note_closure_use(app, name)
        payload = await _run_lane(request, _executor(request), _do_closure, _engine(request), body, name)
        return _respond(request, payload)

    def _do_closure(engine: LocalDuckDBEngine, body: dict[str, Any], name: str):
        from medterm4ds.engines.fhir.closure import (
            build_closure_response,
            get_closure_manager,
        )

        manager = get_closure_manager()

        # Extract concept list from the Parameters body.
        #
        # Per FHIR R4 $closure In Parameters: ``concept`` is 0..* Coding.
        # The ``isinstance(coding, dict)`` guard is load-bearing — without
        # it, a client supplying ``valueCoding`` as a non-dict (string,
        # list, null) triggers AttributeError that propagates as a 500-
        # with-traceback response. Pattern-match to CS-04 SKEPTIC QA-053
        # (``_extract_named_coding_from_parameters`` has the same guard
        # for $subsumes codingA/codingB). Found by CM-03 HISTORIAN
        # (CF-HISTORIAN-CM03-01). The systemic duckdb.Error handler does
        # NOT catch AttributeError (per GLOBAL_RULES.md "Silent Fallbacks"
        # — programming bugs MUST propagate); the guard at the data-
        # access boundary is the conformant fix.
        concepts: list[tuple[str, str, str]] = []  # (code, system, display)
        saw_concept_entry = False
        for param in _parameter_entries(body):
            # isinstance guard: see _parse_parameters (CS-04 SKEPTIC QA-001).
            if not isinstance(param, dict):
                continue
            if param.get("name") != "concept":
                continue
            saw_concept_entry = True
            coding = param.get("valueCoding")
            if not isinstance(coding, dict):
                # Malformed valueCoding (non-dict) — silently drop this
                # concept entry. Mirrors the silent-drop semantic for
                # missing-code / missing-system cases below (when at least
                # one well-formed entry survives; the all-malformed case is
                # rejected after the loop, QC-264).
                continue
            system_uri = coding.get("system", "")
            code = coding.get("code", "")
            # A system or code that is not a string (a number, a list) names
            # no concept: read it as missing, like an absent one. Forwarded
            # to the closure table it failed inside DuckDB and reached the
            # client as a bare 500.
            if not isinstance(system_uri, str):
                system_uri = ""
            if not isinstance(code, str):
                code = ""
            if code and system_uri:
                # QC-271 (HIGH): the prior ``fhir_uri_to_system(x) or x``
                # fallback accepted unresolvable system URIs (uppercase
                # path, unknown URI, internal source names) at 200 where
                # $lookup/$subsumes/$expand all 400 — the stored concept
                # then silently produced ZERO subsumption relations because
                # its source matched no hierarchy. Enforce the same
                # GET-surface contract (the exact QC-252 fix pattern).
                source = fhir_uri_to_system(system_uri)
                if source is None:
                    return _fhir_error(
                        400, f"Unrecognized system URI: {system_uri}"
                    )
                concepts.append((code, source, coding.get("display", "")))

        if saw_concept_entry and not concepts:
            # QC-264 (HIGH): a POST that carries concept entries but whose
            # entries are ALL malformed (non-dict valueCoding, missing
            # system, missing code) previously fell through to the
            # reset(name) branch below and silently WIPED the closure at
            # 200 OK. An add request must never be interpreted as
            # init/reset; only a body with NO concept entries initializes.
            return _fhir_error(
                400,
                "$closure concept entries present but none are well-formed "
                "(each requires valueCoding with both system and code); "
                "refusing to add, and not resetting the closure.",
            )

        if not concepts:
            # Initialize / reset (no concept entries at all)
            closure = manager.reset(name)
        else:
            # QC-282 (HIGH) + QC-269 (LOW): canonicalize displays through
            # the engine (ONE batched get_code_infos call — the same
            # preferred-atom source $lookup uses) instead of echoing the
            # client-supplied display verbatim or fabricating one from the
            # raw code string. Codes that resolve to no active atom are
            # rejected, mirroring $lookup's not-found contract — they could
            # never form subsumption relationships anyway.
            infos = engine.get_code_infos(
                [CodeRef(source, code) for code, source, _ in concepts]
            )
            resolved: list[tuple[str, str, str]] = []
            for (code, source, _display), info in zip(concepts, infos, strict=False):
                if info is None or not info.name:
                    canonical = system_to_fhir_uri(source) or source
                    return _fhir_error(
                        400,
                        f"Unknown code {code} in system {canonical}: no "
                        "active atom found — not added to the closure.",
                    )
                resolved.append((code, source, info.name))
            closure = manager.get_or_create(name)
            closure.add_concepts(resolved, engine)

        return build_closure_response(closure)

    # -- ValueSet $expand --
    @app.get("/fhir/ValueSet/$expand")
    async def expand_get(
        request: Request,
        url: str | None = Query(None, description="ValueSet canonical URL"),
        filter: str | None = Query(None, description="Text filter for code display"),
        count: int = Query(20, ge=1, le=1000),
        offset: int = Query(0, ge=0, description="Paging offset (per FHIR R4 $expand). Passed through; not yet used to slice results."),
        system: str | None = Query(None, description="System URI for filter expansion"),
        date: str | None = Query(
            None,
            description=(
                "FHIR dateTime (validated for shape). DIVERGENCE FROM R4: "
                "versioned expansion is unsupported — the current data is "
                "always served; the validated date is echoed in "
                "expansion.parameter (EC fix, EV5695-1) rather than silently ignored."
            ),
        ),
        activeOnly: bool = Query(
            True,
            description=(
                "Controls whether inactive concepts are included in the "
                "expansion (per FHIR R4 $expand). DIVERGENCE FROM R4: the "
                "spec default is false; this server's default (parameter "
                "omitted) narrows to active-only, matching the engine-wide "
                "active-only walk contract. activeOnly=true is identical to "
                "the default; activeOnly=false includes retired concepts "
                "for url/intensional expansions and is rejected with 400 "
                "for filter-based expansions."
            ),
        ),
    ):
        # c-fixbatch2: §4.9.2 work-or-error on the In-param matrix.
        # EA: unsupported-but-declared params and arbitrary unknowns
        #     fail loud (previously 200-silently-dropped).
        # EB: date is shape-validated (previously 'garbage' accepted).
        try:
            reject_unknown_query_params(
                request, _EXPAND_KNOWN_PARAMS, "$expand",
            )
            unsupported = [
                p for p in _EXPAND_UNSUPPORTED_PARAMS
                if request.query_params.get(p) is not None
            ]
            if unsupported:
                raise ValueError(
                    f"Unsupported $expand parameter(s): "
                    f"{', '.join(sorted(unsupported))}. This server does "
                    "not implement them; per FHIR R4 §4.9.2 they are "
                    "rejected rather than silently ignored."
                )
            # Empty-string drift PROMOTED pattern: '' means absent.
            if date:
                validate_fhir_date(date, "date")
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        payload = await _run_lane(
            request, _executor(request), _expand_with_params_echo, _engine(request),
            url=url, filter_text=filter, count=count, system_uri=system,
            offset=offset, active_only=activeOnly,
            date_param=date or None,
        )
        return _respond(request, payload)

    @app.post("/fhir/ValueSet/$expand")
    async def expand_post(
        request: Request,
        body: dict[str, Any],
        count: int = Query(20, ge=1, le=1000),
        offset: int = Query(0, ge=0, description="Paging offset (per FHIR R4 $expand)"),
        activeOnly: bool = Query(
            True,
            description=(
                "Controls whether inactive concepts are included (per FHIR "
                "R4 $expand). Default diverges from R4 (false): this server "
                "narrows to active-only when the parameter is omitted."
            ),
        ),
    ):
        """Expand a ValueSet. Accepts either a ValueSet resource (intensional)
        or a Parameters resource (filter mode).

        The ``count`` query parameter is honored for both shapes per FHIR R4
        §4.7.5 (https://hl7.org/fhir/R4/valueset-operation-expand.html In
        ``count``). Found by TERMINOLOGIST iteration VS-01 (QA-055) — the prior
        implementation hardcoded ``count=1000`` for the ValueSet-body branch,
        silently ignoring the client's request and never surfacing the
        ``valueset-toocostly`` truncation extension (clinical-safety signal).

        QC-315: ``activeOnly`` is honored for both shapes — query string AND
        the Parameters body (``valueBoolean``; body wins per the QC-251
        body-overrides-query contract). Default (omitted) is active-only, a
        documented divergence from the R4 default of false.
        """
        # CR-001 (v0.0.13 review): GET↔POST parity on the unknown-param
        # guards (TS-45 FA5 — the GET route rejects unknown AND
        # unsupported-but-declared query params; the POST route previously
        # silently accepted both). Mirrors the EV-05 search/extract wiring.
        try:
            reject_unknown_query_params(
                request, _EXPAND_KNOWN_PARAMS, "$expand",
            )
            unsupported = [
                p for p in _EXPAND_UNSUPPORTED_PARAMS
                if request.query_params.get(p) is not None
            ]
            if unsupported:
                raise ValueError(
                    f"Unsupported $expand parameter(s): "
                    f"{', '.join(sorted(unsupported))}. This server does "
                    "not implement them; per FHIR R4 §4.9.2 they are "
                    "rejected rather than silently ignored."
                )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        resource_type = body.get("resourceType", "")
        # CR-001 (TS-45 FA4): unknown body-name rejection for EVERY
        # Parameters-shaped branch (the tail branch already checked; the
        # inline Parameters-with-valueSet branch silently 200'd unknown
        # co-located names). Bare ValueSet bodies carry no Parameters
        # entries, so the check is a no-op there.
        if resource_type != "ValueSet":
            unknown_body = (
                _parameter_names_present(body)
                - set(_EXPAND_BODY_KNOWN_PARAMS)
            )
            if unknown_body:
                return _fhir_error_response(
                    request, 400,
                    f"Unknown $expand parameter(s): "
                    f"{', '.join(sorted(unknown_body))}.",
                )
        if resource_type == "ValueSet":
            payload = await _run_lane(
                request, _executor(request), _expand_with_params_echo,
                _engine(request),
                value_set=body, count=count, offset=offset,
                active_only=activeOnly,
            )
            return _respond(request, payload)
        # Per FHIR R4 §4.7.5 In Parameters ``valueSet`` (0..1 ValueSet):
        # "The value set is provided directly as part of the request." The
        # body shape is a Parameters resource with a parameter carrying a
        # nested ValueSet via the ``resource`` property (per
        # https://hl7.org/fhir/R4/parameters.html — "A parameter can have a
        # resource as a value"). Found by SKEPTIC iteration VS-03 (QA-059)
        # — the prior implementation only honored the bare-ValueSet body
        # shape and silently dropped the Parameters-with-valueSet form,
        # falling through to the no-url/no-filter 400 path. Same shape as
        # the helper-exists-but-not-wired pattern (TS-02 HISTORIAN QA-022/
        # QA-023, TS-02 EXPLORER QA-026/QA-028): the sibling helper is the
        # 4th instance of the pattern.
        #
        # When the body is Parameters-with-valueSet, the spec-listed In
        # parameters (count, offset, etc.) MAY be co-located in the same
        # Parameters body. The query-param ``count`` is the GET default
        # (20); when the body carries an explicit count, it takes
        # precedence per FHIR R4 §4.7.5 (Parameters-body parameters
        # override defaults, same as the bare-ValueSet branch where the
        # query-param count still applies).
        inline_vs = _extract_valueset_from_parameters(body)
        if inline_vs is not None:
            # Extract scalar In params from the same Parameters body so
            # clients that pass ``count`` etc. alongside the inline
            # valueSet get them honored (mirror _parse_parameters on the
            # same body).
            inline_params = _parse_parameters(body)
            inline_count = _parse_count_param(
                inline_params.get("count"), default=count
            )
            if inline_count is None:
                return _fhir_error_response(
                    request, 400,
                    f"count must be an integer in [1, 1000] (got {inline_params.get('count')!r})."
                )
            inline_offset = _parse_offset_param(
                inline_params.get("offset"), default=offset
            )
            if inline_offset is None:
                return _fhir_error_response(
                    request, 400,
                    f"offset must be a non-negative integer (got {inline_params.get('offset')!r})."
                )
            # QC-315: activeOnly may be co-located in the same Parameters
            # body; body value wins over the query-string default.
            try:
                inline_active_only = _parse_active_only_body_param(body)
            except ValueError as exc:
                return _fhir_error_response(request, 400, str(exc))
            payload = await _run_lane(
                request, _executor(request), _expand_with_params_echo,
                _engine(request),
                value_set=inline_vs, count=inline_count, offset=inline_offset,
                active_only=(
                    inline_active_only if inline_active_only is not None
                    else activeOnly
                ),
            )
            return _respond(request, payload)
        # Parameters-style: extract url, filter, count, offset
        params = _parse_parameters(body)
        # c-fixbatch2 (EA/EB): work-or-error on the body In-param matrix.
        # Unsupported declared params and unknown param NAMES fail loud
        # (previously parsed-then-dropped); date is shape-validated.
        body_names = _parameter_names_present(body)
        unsupported = [
            p for p in _EXPAND_UNSUPPORTED_PARAMS if p in body_names
        ]
        if unsupported:
            return _fhir_error_response(
                request, 400,
                f"Unsupported $expand parameter(s): {', '.join(sorted(unsupported))}. "
                "This server does not implement them; per FHIR R4 §4.9.2 "
                "they are rejected rather than silently ignored.",
            )
        known_names = set(_EXPAND_BODY_KNOWN_PARAMS)
        unknown = body_names - known_names
        if unknown:
            return _fhir_error_response(
                request, 400,
                f"Unknown $expand parameter(s): {', '.join(sorted(unknown))}.",
            )
        date_param = params.get("date")
        if date_param is None and "date" in body_names:
            date_param = _raw_parameter_value(body, "date")
        # Empty-string drift PROMOTED pattern: '' means absent.
        if date_param:
            try:
                validate_fhir_date(str(date_param), "date")
            except ValueError as exc:
                return _fhir_error_response(request, 400, str(exc))
        else:
            date_param = None
        # QC-251 (MEDIUM): the query-param ``count`` is the default for this
        # request (FHIR R4 §4.7.5 — In parameters may arrive via query string
        # OR Parameters body). The prior ``default=20`` hardcode meant a POST
        # with a Parameters-with-url body and ``?count=1`` on the query
        # string silently expanded at 20 — the query count was honored for
        # the bare-ValueSet body on the SAME route but not here. Body count
        # still wins when present.
        count = _parse_count_param(params.get("count"), default=count)
        if count is None:
            return _fhir_error_response(request, 400, f"count must be an integer in [1, 1000] (got {params.get('count')!r}).")
        body_offset = _parse_offset_param(params.get("offset"), default=offset)
        if body_offset is None:
            return _fhir_error_response(request, 400, f"offset must be a non-negative integer (got {params.get('offset')!r}).")
        # QC-315: body activeOnly (valueBoolean) wins over the query default.
        try:
            body_active_only = _parse_active_only_body_param(body)
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        payload = await _run_lane(
            request, _executor(request), _expand_with_params_echo, _engine(request),
            url=params.get("url"),
            filter_text=params.get("filter"),
            count=count,
            system_uri=params.get("system"),
            offset=body_offset,
            active_only=(
                body_active_only if body_active_only is not None
                else activeOnly
            ),
            date_param=date_param,
        )
        return _respond(request, payload)

    def _expand_with_params_echo(
        engine: LocalDuckDBEngine,
        url: str | None = None,
        filter_text: str | None = None,
        count: int = 20,
        system_uri: str | None = None,
        value_set: dict[str, Any] | None = None,
        offset: int = 0,
        active_only: bool = True,
        date_param: str | None = None,
    ):
        payload = _do_expand(
            engine, url=url, filter_text=filter_text, count=count,
            system_uri=system_uri, value_set=value_set, offset=offset,
            active_only=active_only,
        )
        # c-fixbatch2 (EC): echo the APPLIED parameter subset per R4
        # valueset.html "Expansion Parameters" (SHOULD: every parameter
        # that affects the expansion) so the response self-describes which
        # inputs took effect. EV5695-1: the element is
        # ValueSet.expansion.parameter, a list of {name, value[x]} with the
        # value typed as the In parameter is; the earlier
        # `expansion.params` query string named an element no FHIR release
        # defines. Only the bound parameters are listed; unbound ones were
        # rejected at the route layer (EA fix).
        if isinstance(payload, dict) and "expansion" in payload:
            applied: list[dict[str, Any]] = [
                {"name": "activeOnly", "valueBoolean": bool(active_only)},
            ]
            if url is not None:
                applied.append({"name": "url", "valueUri": url})
            if filter_text is not None:
                applied.append({"name": "filter", "valueString": filter_text})
            if offset:
                applied.append({"name": "offset", "valueInteger": int(offset)})
            if date_param is not None:
                # EB: shape-validated upstream; versioned expansion is
                # unsupported, so the date is echoed as informational.
                applied.append({"name": "date", "valueDateTime": date_param})
            applied.append({"name": "count", "valueInteger": int(count)})
            payload["expansion"]["parameter"] = applied
        return payload

    def _do_expand(
        engine: LocalDuckDBEngine,
        url: str | None = None,
        filter_text: str | None = None,
        count: int = 20,
        system_uri: str | None = None,
        value_set: dict[str, Any] | None = None,
        offset: int = 0,
        active_only: bool = True,
    ):
        """Expand a ValueSet.

        Three modes:
        1. Intensional (inline ValueSet with compose.include.filter) — hierarchy walk
        2. URL-based (fhir_vs pattern) — SNOMED intensional shorthand
        3. Filter (text search) — EHR autocomplete

        QC-315 (MEDIUM): FHIR R4 $expand ``activeOnly`` is honored on the
        enumeration modes. DIVERGENCE FROM R4: the spec default is false
        ("include both active and inactive concepts"); this server's
        DEFAULT (parameter omitted) narrows to active-only, matching the
        engine-wide QC-238 active-only pruning every other surface
        applies. ``activeOnly=true`` is identical to the default;
        ``activeOnly=false`` includes retired/editorial-suppressed
        concepts in the hierarchy/enumeration modes. The filter (text
        search) mode ranks over prebuilt active-only search indexes that
        cannot cheaply express concept activity, so ``activeOnly=false``
        is rejected with 400 there per FHIR R4 §4.9.2 ("Combining
        parameters must either work or the server returns an error")
        rather than silently ignored (the QC-315 finding).

        QC-241 (HIGH): FHIR R4 $expand ``offset`` — "If paging is being
        used, the offset at which this resource starts." The route always
        declared the parameter but never applied it, so a client paging
        with ``count=N&offset=N`` received page 1 forever. Implementation:
        fetch a window of ``offset + count`` entries from the underlying
        mode (so each mode's truncation detection and ``total`` are
        computed against the full window) and slice the requested page out
        of the built payload. ``expansion.total`` is derived by each mode
        from the UN-truncated window, so it needs no adjustment here.

        QC-311 (HIGH): combining ``url`` and ``filter`` is rejected with
        400. The prior mode dispatch returned from the url-bearing
        branches (implicit URL, fhir_vs) BEFORE the filter branch, so
        ``filter`` was silently dropped when a url was present — and a
        non-fhir_vs url fell through to the filter branch so the url was
        silently dropped instead. Either direction is a silent-wrong-
        answer. Applying a display filter INSIDE a url expansion is
        feature work (per-mode post-filter + truncation/total semantics);
        until then the combination must fail loudly per FHIR R4 §4.9.2
        ("Combining parameters must either work or the server returns an
        error") rather than silently drop one parameter.
        """
        if url and filter_text:
            return _fhir_error(
                400,
                "Cannot combine 'url' and 'filter' in $expand: applying a "
                "text filter inside a url-based expansion is not supported. "
                "Expand the value set (url) or run a text search "
                "(filter), not both.",
            )
        page_end = offset + count
        include_retired = not active_only

        # Mode 1: Inline ValueSet with compose rules
        if value_set:
            payload = _expand_intensional(
                engine, value_set, page_end, include_retired=include_retired,
            )
            return _expand_slice_page(payload, offset, page_end)

        # Mode 2: Implicit value set URL — FHIR R4 §4.7.3.1 convention-based
        # value set URLs derived from code system URIs. Two forms:
        #   (a) `<system-uri>/vs` — e.g. http://loinc.org/vs (all of LOINC)
        #   (b) `http://snomed.info/sct?fhir_vs` (no =isa, no code in path) —
        #       all of SNOMED CT.
        # The server SHOULD expand these even though no explicit ValueSet
        # resource exists. Found by SKEPTIC iteration TS-03 (QA-032).
        if url and _is_implicit_value_set_url(url):
            payload = _expand_implicit_value_set(
                engine, url, page_end, include_retired=include_retired,
            )
            return _expand_slice_page(payload, offset, page_end)

        # Mode 3: URL with fhir_vs pattern (SNOMED intensional shorthand with
        # a code in the path: http://snomed.info/sct/<code>?fhir_vs=isa)
        if url and "fhir_vs" in url:
            payload = _expand_url_pattern(
                engine, url, page_end, include_retired=include_retired,
            )
            return _expand_slice_page(payload, offset, page_end)

        # Mode 4: Text filter (existing EHR autocomplete)
        if filter_text:
            if include_retired:
                # QC-315: the search path ranks over prebuilt active-only
                # indexes; honoring activeOnly=false here would require the
                # index to carry activity state. Fail loudly instead of
                # silently ignoring the parameter (the QC-315 finding).
                return _fhir_error(
                    400,
                    "activeOnly=false not supported for filter-based "
                    "expansions: the text-search index is active-only. Use "
                    "a url/intensional expansion or the hierarchy "
                    "include_retired walk instead.",
                )
            sources = _resolve_sources(system_uri)
            if sources is None:
                return _fhir_error(400, f"Unrecognized system URI: {system_uri}")
            # search_names enforces an input-length cap (>256 chars) and a
            # non-empty query — both raise ValueError. Without this catch the
            # ValueError propagates as an uncaught 500 with a non-FHIR body
            # (CPU-waste / DoS surface). Found by TS-02 EXPLORER QA-027.
            #
            # VS-02 SKEPTIC resweep QA-001: use the "+1 probe" pattern
            # (mirror of the implicit-value-set path's ``LIMIT count + 1``
            # trick at apps/fhir_api.py:2800-2853). Call search_names with
            # limit=page_end+1 so we can detect truncation: when
            # len(results) > page_end, the natural match count is at least
            # page_end+1 (lower bound; exact count requires unbounded search
            # per CF-HISTORIAN-VS02-01 for the BFS-capped intensional path).
            # This lets us:
            #   (a) pass the un-truncated lower-bound ``total`` to
            #       build_valueset_expand per FHIR R4 §4.9.2 "The total
            #       number of concepts in the expansion";
            #   (b) emit the valueset-toocostly extension as the
            #       clinical-safety signal that the expansion was truncated
            #       (closes CF-SKEPTIC-VS02-03 in the same fix — both gaps
            #       share the same root cause: the prior call site at line
            #       2448 omitted ``total=`` AND ``extensions=``).
            # The "+1 probe" is also the structural pattern used by
            # expand_url_pattern at apps/fhir_api.py:266 (``limit =
            # descendant_budget + 1``) per VS-04 TERMINOLOGIST QA-068.
            # QC-241: the probe budget is the paging window (offset + count)
            # so later pages can still detect truncation beyond the window.
            # Deep offsets (offset + count beyond the search_names row cap
            # from QC-217) are bounded at the cap instead of erroring: a
            # client probing past the end of the expansion must get an
            # empty page, not a 400. When the capped fetch returns a full
            # cap of rows, count_limited still fires (matches provably
            # continue beyond the fetch).
            probe_budget = min(page_end, _SEARCH_NAMES_MAX_LIMIT - 1)
            try:
                results = search_names(
                    filter_text, engine=engine, sources=sources, limit=probe_budget + 1
                )
            except ValueError as exc:
                return _fhir_error(400, f"Invalid filter: {exc}")
            count_limited = len(results) > probe_budget
            # Slice the requested page out of the full match list (the +1
            # probe result, if any, is dropped — it served only as a
            # truncation signal).
            page = results[offset:page_end]
            # QC-258 (HIGH): contains[].display MUST be the engine preferred
            # term (best_atoms rank=1), NOT the matched synonym. search_names
            # ranks atoms by (match_type, TTY, length) per code, so a
            # prefix-matching entry term (e.g. ICD-10-CM E11 'diabetes NOS',
            # TTY=ET) beat the contains-matching preferred term ('Type 2
            # diabetes mellitus') — 1048 $expand displays diverged from
            # $lookup on the SAME server. Resolve the canonical display via
            # ONE batched get_code_infos call (the same service $lookup
            # uses), falling back to the matched synonym only when the code
            # has no resolvable preferred atom.
            page_infos = get_code_infos([r.code for r in page], engine=engine)
            contains = [
                {
                    "system": system_to_fhir_uri(r.code.source) or r.code.source,
                    "code": r.code.code,
                    "display": (info.name if info else None) or r.name,
                }
                for r, info in zip(page, page_infos, strict=False)
            ]
            # Build the toocostly extension when truncation fired — but
            # ONLY on a full page (or page 1): a short page on a PAGING
            # request (offset > 0) means the expansion ended inside the
            # fetched window (or the offset is past the probe cap, where no
            # further pages are servable anyway), so claiming "too costly"
            # would leave a paging client with no termination signal
            # (QC-316, HIGH). Mirror of the rule in _expand_slice_page for
            # the url/intensional modes; page 1 keeps the signal (QC-260).
            max_depth = _resolve_max_depth()
            if offset > 0 and len(page) < count:
                extensions = []
            else:
                extensions = _truncation_extensions(
                    count_limited=count_limited,
                    depth_cap_hit=False,
                    count=page_end,
                    max_depth=max_depth,
                )
            # Per FHIR R4 §4.9.2 + VS-02 SKEPTIC QA-057 (count=3 PROMOTED
            # at GLOBAL_RULES.md line 136): pass the UN-truncated size as
            # ``total``. ``results`` is the full fetched match list (up to
            # probe_budget + 1 rows): when count_limited, len(results) is
            # the observed lower bound (at least that many matches exist);
            # when not count_limited it is the exact count. The page is a
            # slice of this list, so offset never changes the arithmetic.
            untruncated_total = len(results)
            return build_valueset_expand(
                contains,
                url=url,
                filter_text=filter_text,
                extensions=extensions,
                total=untruncated_total,
            )

        return _fhir_error(
            400,
            "Provide a ValueSet body, a fhir_vs URL, or a filter parameter.",
        )

    def _expand_slice_page(payload: Any, offset: int, page_end: int) -> Any:
        """QC-241: apply FHIR $expand offset paging to a built payload.

        The mode handlers were invoked with the full window budget
        (``offset + count``), so ``expansion.contains`` holds up to that
        many entries and ``expansion.total`` already reflects the
        UN-truncated window. Slicing contains to ``[offset:page_end]``
        yields the requested page without touching total.

        QC-316 (HIGH): when a PAGING request (``offset > 0``) yields a SHORT
        page (fewer entries than ``count``), the expansion reached its
        natural end inside the fetched window — this is the terminal page.
        The valueset-toocostly extension was computed for the FULL window
        budget, so it must NOT ride along: a page with 0-N < count concepts
        claiming "truncated because too costly" leaves an R4 offset-paging
        client with no termination signal (truncated=true + total > seen on
        every page, forever). The extension is only meaningful on a FULL
        page, where the window cap provably hid further results — or on
        page 1 (offset=0), where a non-paging client relies on it as the
        sole truncation signal for the count/depth caps (QC-260 contract).
        Reference: https://hl7.org/fhir/R4/extension-valueset-toocostly.html
        """
        if offset <= 0 or not isinstance(payload, dict):
            return payload
        expansion = payload.get("expansion")
        if not isinstance(expansion, dict):
            return payload
        current = expansion.get("contains")
        if isinstance(current, list):
            page = current[offset:page_end]
            # CR-058: past-the-end pages OMIT contains (FHIR R4: empty
            # expansions omit the key) instead of emitting contains: [].
            if page:
                expansion["contains"] = page
            else:
                expansion.pop("contains", None)
            page_size = page_end - offset
            if len(page) < page_size:
                extensions = expansion.get("extension")
                if isinstance(extensions, list) and extensions:
                    kept = [
                        e for e in extensions
                        if not (
                            isinstance(e, dict)
                            and e.get("url") == TRUNCATION_EXT_URL
                        )
                    ]
                    if kept:
                        expansion["extension"] = kept
                    else:
                        expansion.pop("extension", None)
        return payload

    def _expand_intensional(
        engine, value_set: dict[str, Any], count: int, include_retired: bool = False,
    ):
        """Expand a ValueSet with compose.include/exclude rules.

        Thin wrapper around the module-level expand_intensional_value_set
        that adds FHIR response wrapping (build_valueset_expand +
        truncation extensions). All core logic lives in the module-level
        function — this just adds the FHIR response envelope. ValueError
        from the module function (unresolvable compose system — QC-252;
        null/empty concept code — QC-246) maps to a 400 OperationOutcome.
        """
        try:
            deduped, depth_cap_hit = expand_intensional_value_set(
                engine, value_set, count, include_retired=include_retired,
            )
        except ValueError as exc:
            return _fhir_error(400, str(exc))
        max_depth = _resolve_max_depth()
        count_limited = len(deduped) > count
        extensions = _truncation_extensions(
            count_limited=count_limited,
            depth_cap_hit=depth_cap_hit,
            count=count,
            max_depth=max_depth,
        )
        # QC-260 (HIGH): when the DEPTH cap truncated the expansion, the
        # size-field-from-wrong-source pattern applied: ``total=len(deduped)``
        # read as the complete expansion size although deeper descendants
        # provably exist beyond the cap. Bias to ``len(deduped) + 1``
        # (lower bound), consistent with count-truncation treatment per
        # the QA-057/VS-02 "total MUST reflect the UN-truncated size"
        # contract. When only count_limited fired, deduped already carries
        # the +1 probe (BFS/system-only LIMIT count + 1), so len(deduped)
        # is already a lower bound.
        total = len(deduped) + 1 if depth_cap_hit else len(deduped)
        return build_valueset_expand(
            deduped[:count],
            url=value_set.get("url"),
            extensions=extensions,
            total=total,
        )

    def _expand_url_pattern(
        engine, url: str, count: int, include_retired: bool = False,
    ):
        """HTTP-handler wrapper around the module-level expand_url_pattern.

        Delegates to the module-level function; catches ValueError and
        converts to a FHIR 400 OperationOutcome response.
        """
        try:
            return expand_url_pattern(
                engine, url, count=count, include_retired=include_retired,
            )
        except ValueError as exc:
            return _fhir_error(400, str(exc))

    def _is_implicit_value_set_url(url: str) -> bool:
        """Detect a FHIR R4 §4.7.3.1 implicit value set URL.

        Two convention-based forms are recognized:
          (a) `<system-uri>/vs` — e.g. http://loinc.org/vs (all of LOINC),
              http://hl7.org/fhir/sid/icd-10-cm/vs (all of ICD-10-CM), etc.
          (b) `http://snomed.info/sct?fhir_vs` with no code in the path —
              all of SNOMED CT. (When a code IS in the path it's the
              intensional form handled by _expand_url_pattern.)

        The check is structural only — the engine is consulted in
        _expand_implicit_value_set to confirm the URI is one of the supported
        systems. Found by SKEPTIC iteration TS-03 (QA-032).
        """
        from urllib.parse import urlparse

        from medterm4ds.engines.fhir import SYSTEM_TO_FHIR_URI

        parsed = urlparse(url)
        path = parsed.path.rstrip("/")

        # Form (a): the URL ends with /vs and the prefix is a known code
        # system URI. One reader for $expand, $validate-code and this check.
        if implicit_value_set_system(url) is not None:
            return True

        # Form (b): SNOMED all-codes — base SNOMED URI with ?fhir_vs (no =isa)
        # and no code in the path. The intensional form with a code (e.g.
        # /sct/73211009?fhir_vs=isa) is handled by _expand_url_pattern.
        #
        # Two parsing subtleties (found by HISTORIAN iteration TS-03 QA-034):
        # 1. parse_qs("fhir_vs") returns {} because parse_qs requires key=value
        #    pairs. A bare `fhir_vs` query (no `=`) needs raw-string inspection:
        #    check `parsed.query == "fhir_vs"` (exactly the bare form).
        # 2. The SNOMED URI is `http://snomed.info/sct` — netloc=`snomed.info`
        #    is in the MIDDLE, not the suffix. The prior
        #    `snomed_uri.rstrip("/").endswith(f"/{parsed.netloc}")` was always
        #    False. Compare netlocs directly via urlparse.
        snomed_uri = SYSTEM_TO_FHIR_URI["SNOMEDCT_US"]
        snomed_parsed = urlparse(snomed_uri)
        if (
            parsed.netloc
            and parsed.netloc == snomed_parsed.netloc
            and path == snomed_parsed.path.rstrip("/")
        ):
            # path is exactly the SNOMED base path AND query is the bare
            # `fhir_vs` form (no value, no =isa). Anything with a code in
            # the path or a value (e.g. `=isa`/`=refset`) goes to
            # _expand_url_pattern.
            if parsed.query == "fhir_vs":
                return True

        return False

    def _expand_implicit_value_set(
        engine, url: str, count: int, include_retired: bool = False,
    ):
        """Expand a FHIR R4 §4.7.3.1 implicit value set URL.

        Per the spec: 'Some code systems define a value set which includes all
        codes in the code system. These are "implicit" value sets... For example,
        http://loinc.org/vs is the value set that includes all of LOINC.'

        Implementation: resolve the URL to a medterm4ds source name and expand
        to all codes in that source (capped at `count`). For very large code
        systems (LOINC, SNOMED) the count cap will trigger the `too-costly`
        truncation extension. ``include_retired=True`` enumerates suppressed
        codes too (FHIR ``activeOnly=false``); default active-only.

        Spec: https://hl7.org/fhir/terminology-service.html#4.7.3.1
        Found by SKEPTIC iteration TS-03 (QA-032).
        """
        from urllib.parse import urlparse

        from medterm4ds.core.models import CodeRef
        from medterm4ds.engines.fhir import SYSTEM_TO_FHIR_URI
        from medterm4ds.services.lookup import get_code_infos

        parsed = urlparse(url)
        path = parsed.path.rstrip("/")

        # Determine the source name from the URL form.
        if path.endswith("/vs"):
            # Form (a): <system-uri>/vs. implicit_value_set_system reads the
            # system URI for $expand, $validate-code and the URL check alike.
            source = implicit_value_set_system(url)
            if source is None:
                return _fhir_error(
                    400,
                    f"Unrecognized code system URI in implicit value set URL: {url!r}",
                )
            # The system URI is the URL without its /vs suffix.
            prefix = url.rstrip("/")[:-3]
            # CF-HISTORIAN-VS02-02 RESOLVED (TS-03 SKEPTIC resweep QA-001):
            # re-resolve the client-supplied prefix through
            # ``canonical_system_uri`` so ``contains[].system`` echoes the
            # canonical FHIR R4 URI, NOT the alias / trailing-slash variant
            # the client supplied. Without this, e.g. a request for
            # ``urn:oid:2.16.840.1.113883.6.96/vs`` (SNOMED urn:oid alias)
            # returned ``contains[].system = urn:oid:...`` verbatim, which
            # strict Coding validators reject and downstream consumers can't
            # reliably merge across responses. The 8th (now 9th per this
            # resweep) instance of client-input-as-canonical drift per
            # GLOBAL_RULES.md "Code Review Time" (count=8 PROMOTED).
            # Spec: FHIR R4 §4.7.3 Value Set Validation — the implicit value
            # set URL identifies the code system; contains[].system MUST be
            # the canonical URI. Sibling of CS-02 HISTORIAN QA-047
            # (`_do_lookup` Out `system`), CS-03 HISTORIAN QA-051
            # (`_do_validate`), and CR-025 (`_do_validate` codeableConcept
            # branch) — same root cause, same structural fix.
            system_uri = canonical_system_uri(prefix, source=source)
        else:
            # Form (b): SNOMED ?fhir_vs (no code)
            source = "SNOMEDCT_US"
            system_uri = SYSTEM_TO_FHIR_URI["SNOMEDCT_US"]

        # For a code system with potentially millions of codes, we cannot
        # enumerate the entire mrconso. Issue a count-bounded lookup and emit
        # the too-costly truncation extension when the count cap is hit.
        # For the conformance suite's synthetic DB this is small enough to
        # return everything; for production LOINC/SNOMED it will truncate.
        # Per GLOBAL_RULES.md "Silent Fallbacks": catch duckdb.Error only,
        # NOT broad Exception — programming errors MUST propagate.
        import duckdb
        try:
            # QC-287/293 (MEDIUM): ORDER BY CODE for deterministic pages —
            # the same request previously returned disjoint random samples
            # per call (zero overlap across 3 calls), breaking offset paging
            # per FHIR R4 §4.9.2. QC-296 (HIGH): exclude MTHU####### UMLS
            # surrogate codes from the LNC expansion — they are not real
            # LOINC identifiers and a strict LOINC validator rejects them.
            # Scoped to LNC only (other SABs legitimately carry MTHU codes).
            # include_retired: drop SUPPRESS='N' (activeOnly=false).
            _suppress_clause = "" if include_retired else "AND SUPPRESS = 'N' "
            rows = engine.con.execute(
                "SELECT DISTINCT CODE FROM mrconso WHERE SAB = ? "
                f"{_suppress_clause}"
                "AND (SAB != 'LNC' OR CODE NOT LIKE 'MTHU%') "
                "ORDER BY CODE LIMIT ?",
                [source, count + 1],
            ).fetchall()
        except duckdb.Error as exc:
            return _fhir_error(
                500,
                f"Database error enumerating implicit value set for {url!r}: {exc}",
            )

        contains: list[dict[str, Any]] = []
        # QC-248 (MEDIUM): resolve displays via ONE batched get_code_infos
        # call for the whole page (the service accepts a list and the
        # prepared path batches by source). The prior per-code loop cost one
        # prepared lookup per row — a count=200 LOINC page issued 200
        # sequential queries and dominated the 18.7s request time.
        page_codes = [code for (code,) in rows[:count]]
        page_infos = get_code_infos(
            [CodeRef(source, code) for code in page_codes], engine=engine,
        )
        for code, info in zip(page_codes, page_infos, strict=False):
            display = (info.name if info else None) or code
            contains.append({
                "system": system_uri,
                "code": code,
                "display": display,
            })

        count_limited = len(rows) > count
        max_depth = _resolve_max_depth()
        extensions = _truncation_extensions(
            count_limited=count_limited,
            depth_cap_hit=False,
            count=count,
            max_depth=max_depth,
        )
        # Empty-expansion signal (found by HISTORIAN iteration TS-03 QA-033):
        # when the implicit enumeration returns 0 codes for a known system,
        # attach an explanatory extension so the client can distinguish "the
        # system has 0 codes" from "the server failed silently". A bare
        # `total:0` with no extension is silent-wrong-answer — the spec
        # expects implicit value sets to include "all codes in the code
        # system" (§4.7.3.1), so a 0-code response for an advertised system
        # is non-conformant without a signal.
        if not contains:
            extensions.append({
                "url": "http://medterm4ds.org/fhir/StructureDefinition/valueset-empty-source",
                "valueString": (
                    f"Implicit value set {url!r} expanded to 0 codes — the "
                    f"underlying store has no rows for source {source!r}."
                ),
            })
        # VS-02 SKEPTIC QA-057: pass UN-truncated ``total`` so the response
        # reflects the full expansion size (FHIR R4 §4.9.2). The implicit
        # value set path queries ``LIMIT count + 1`` so we can detect
        # truncation.
        # QC-299 (MEDIUM): when truncation fired, the true total is UNKNOWN
        # (could be much larger — LOINC ~100K vs the reported count+1). A
        # fabricated lower-bound total misleads R4 offset-paging clients
        # into believing the expansion is complete after 2 pages. Per R4
        # §4.9.2 the conformant behavior when the server cannot compute the
        # true size is to OMIT total (paging clients then rely on offset +
        # the toocostly extension). When NOT truncated, len(rows) IS the
        # exact size and is passed through.
        untruncated_total = len(rows) if len(rows) > count else len(contains)
        payload = build_valueset_expand(
            contains[:count], url=url, extensions=extensions, total=untruncated_total,
        )
        if len(rows) > count:
            payload["expansion"].pop("total", None)
        return payload

    def _resolve_sources(system_uri: str | None) -> list[str] | None:
        """Resolve a FHIR system URI to a list of medterm4ds source names."""
        # QC-226: an explicitly-provided EMPTY system previously fell through
        # ``if system_uri:`` to the hidden 4-source default — a 200 with a
        # mixed-system expansion the client never asked for, while
        # system=NOSUCH correctly 400s. ``is not None`` distinguishes
        # "absent" (defaults apply) from "present but empty" (rejected as
        # unrecognized, same as any other unresolvable URI).
        if system_uri is not None:
            source = fhir_uri_to_system(system_uri)
            return [source] if source else None
        return ["SNOMEDCT_US", "ICD10CM", "RXNORM", "LNC"]

    # -- CodeSystem $search (custom, modeled after Patient $match) --
    # Runs on the SINGLE db_executor (max_workers=1) like every other
    # terminology operation. History: QC-137 (CRITICAL) bounded $search to a
    # dedicated 2-worker search_executor because the default asyncio.to_thread
    # executor allowed ~32 concurrent SapBERT embeds that OOM-killed the
    # server. But QC-408 (CRITICAL) found the 2nd worker raced the shared
    # DuckDB connection: _do_search resolves entry displays via get_code_infos
    # on the engine, so concurrent $search + $lookup produced silent
    # "Code not found" 200s, 503 'query was cancelled', and heap corruption.
    # A single-worker executor still bounds SapBERT concurrency (at 1, tighter
    # than the old 2), preserving QC-137's OOM protection while restoring
    # result identity under load.
    @app.get("/fhir/CodeSystem/$search")
    async def search_get(
        request: Request,
        query: str = Query(..., min_length=1, max_length=MAX_SEARCH_QUERY_CHARS, description="Text to search for"),
        # QC-423 (MEDIUM): min_length=1 — an empty system previously passed
        # the `if system:` check and WIDENED to all systems on $search.
        system: str | None = Query(None, min_length=1, description="Restrict to system URI"),
        count: int = Query(20, ge=1, le=MAX_SEARCH_COUNT),
        searchMode: str = Query("lexical", pattern="^(lexical|hybrid|semantic|canonical)$"),
        resultTypes: str | None = Query(None, description="Comma-separated result types for canonical mode (condition,medication,drug_class,lab,vital,procedure,vaccine,symptom)"),
    ):
        not_ready = _check_ready(request)
        if not_ready is not None:
            return not_ready
        # EV05-QA-04: reject unknown query params (EA family, U3 fix shape).
        try:
            reject_unknown_query_params(
                request, _SEARCH_KNOWN_PARAMS, "$search",
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        # QC-122: min_length=1 only rejects the empty string — whitespace-only
        # queries passed through and returned confidently-ranked anchors.
        if not query.strip():
            return _fhir_error_response(request, 400, "query must not be empty or whitespace-only.")
        result_types = resultTypes.split(",") if resultTypes else None
        payload = await _run_lane(request, _executor(request), _do_search, _engine(request), query, system, count, searchMode, result_types)
        return _respond(request, payload)

    @app.post("/fhir/CodeSystem/$search")
    async def search_post(request: Request, body: dict[str, Any]):
        not_ready = _check_ready(request)
        if not_ready is not None:
            return not_ready
        # EV05-SKEPTIC-1 (2026-11-15): reject unknown params on the POST
        # sibling too — the GET route rejects them (EV05-QA-04) and the
        # $closure POST set the precedent (TS-19 W4 + QC-306). FastAPI
        # silently drops undeclared query params and _parse_parameters
        # ignores unknown body names, so a typo'd param silently no-ops
        # while the client believes it applied.
        try:
            reject_unknown_query_params(
                request, _SEARCH_KNOWN_PARAMS, "$search",
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        unknown_body = (
            _parameter_names_present(body) - _SEARCH_KNOWN_PARAMS - {"_query"}
        )
        if unknown_body:
            return _fhir_error_response(
                request, 400,
                f"Unsupported $search parameter(s): "
                f"{', '.join(sorted(unknown_body))}. This server declares "
                "query, system, count, searchMode, resultTypes.",
            )
        # QC-127/QC-136: reject wrong-typed values (e.g. searchMode sent as
        # valueBoolean) instead of silently dropping them to the default —
        # the QC-046 fix removed valueBoolean from _parse_parameters to stop
        # str(True)='True' coercion, but the drop made the server silently
        # use the DEFAULT mode while the client believed their value applied.
        wrong_typed = _wrong_typed_parameter(
            body, {"query", "_query", "system", "count", "searchMode", "resultTypes"},
        )
        if wrong_typed is not None:
            return _fhir_error_response(
                request, 400,
                f"Parameter {wrong_typed!r} must carry a string/integer value "
                "(valueString, valueUri, valueCode, or valueInteger); "
                "other value[x] types are rejected.",
            )
        params = _parse_parameters(body)
        query_text = params.get("query") or params.get("_query")
        system = params.get("system")
        # EV5648-1 (QC-16): a present-but-empty system fell through
        # ``if system_uri:`` to sources=None — every system, where the GET
        # route (min_length=1) rejects it. Same rule as $expand's
        # _resolve_sources: present means non-empty; absent means all.
        if system is not None and not system.strip():
            return _fhir_error_response(
                request, 400,
                "system must not be empty; omit it to search every system.",
            )
        count = _parse_count_param(params.get("count"), default=20, max_value=MAX_SEARCH_COUNT)
        if count is None:
            return _fhir_error_response(request, 400, f"count must be an integer in [1, {MAX_SEARCH_COUNT}] (got {params.get('count')!r}).")
        search_mode = params.get("searchMode", "lexical")
        if not query_text:
            return _fhir_error_response(request, 400, "query is required.")
        # QC-122: whitespace-only query (truthy) must not reach SapBERT.
        if not query_text.strip():
            return _fhir_error_response(request, 400, "query must not be empty or whitespace-only.")
        # QC-140: POST had no query-length cap (GET had max_length).
        if len(query_text) > MAX_SEARCH_QUERY_CHARS:
            return _fhir_error_response(
                request, 400,
                f"query length {len(query_text)} exceeds max {MAX_SEARCH_QUERY_CHARS} chars.",
            )
        result_types_str = params.get("resultTypes")
        result_types = result_types_str.split(",") if result_types_str else None
        payload = await _run_lane(request, _executor(request), _do_search, _engine(request), str(query_text), system, count, search_mode, result_types)
        return _respond(request, payload)

    # -- CodeSystem $extract (custom: NER + ConText + search) --
    # Uses a dedicated NER executor (max_workers=1) because medspaCy pipelines
    # are not thread-safe. Separate from the DB executor so a slow $extract
    # doesn't block $lookup, $validate-code, etc.
    @app.get("/fhir/CodeSystem/$extract")
    async def extract_get(
        request: Request,
        text: str = Query(..., min_length=1, description="Free text to extract concepts from"),
        format: str = Query("codes", pattern="^(codes|terms|annotated)$"),
        nerLabels: str | None = Query(None, description="Comma-separated NER labels to detect (default: lab test,vital sign,panel,therapeutic agent,therapeutic class,immunization,medical intervention,disorder,symptom)"),
        resultTypes: str | None = Query(None, description="Comma-separated result types to filter (condition,medication,drug_class,lab,vital,procedure,vaccine,symptom)"),
        mode: str = Query(DEFAULT_EXTRACT_MODE, pattern="^(lexical|semantic|hybrid|canonical)$"),
        # EV05-EXPLORER-1: default None — the SERVICE resolves the
        # effective floor (canonical: 'probable' per the v0.0.3 doctrine,
        # env-overridable via MEDTERM4DS_EXTRACTION_MIN_GRADE). The prior
        # explicit DEFAULT_MIN_GRADE ('certain') default silently dropped
        # probable-graded concepts the Python/MCP surfaces return for the
        # identical default request.
        minGrade: str | None = Query(None, pattern="^(certain|exact|probable|possible|broader)$"),
        annotationFields: str | None = Query(None, description="Comma-separated annotated-marker fields (format=annotated only; ignored otherwise): text, name, type, source_code, canonical_id, status"),
        includeNegated: bool = Query(False),
        includeUncertain: bool = Query(False),
        includeHistorical: bool = Query(False),
        includeFamily: bool = Query(False),
    ):
        # CR-005: return-don't-raise (see search_get).
        not_ready = _check_ready(request)
        if not_ready is not None:
            return not_ready
        # EV05-QA-04: reject unknown query params (EA family, U3 fix shape).
        try:
            reject_unknown_query_params(
                request, _EXTRACT_KNOWN_PARAMS, "$extract",
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        # EV5651-5 (QC-16): the over-length check lives in the handler, not
        # a Query max_length — FastAPI's 422 here against the POST
        # handler's 400 was one violation with two statuses (TS-13 W1).
        if len(text) > MAX_EXTRACT_TEXT_CHARS:
            return _over_limit_text_response(request, len(text))
        # EV05-QA-05 (QC-122 parity): whitespace-only text passes
        # min_length=1 and burns a full NER pass to return an empty Bundle.
        if not text.strip():
            return _fhir_error_response(
                request, 400, "text must not be empty or whitespace-only.",
            )
        # QA-005: validate annotationFields pre-NER via the canonical
        # normalizer (ValueError -> 400), so garbage fails in milliseconds
        # like the other enum params instead of a 500 from the executor.
        annotation_fields = _validate_annotation_fields_param(
            request, annotationFields
        )
        if isinstance(annotation_fields, Response):
            return annotation_fields
        # QC-305 (MEDIUM): format=annotated returns a non-FHIR JSON document
        # (concepts/annotated_text/spans — no resourceType), which cannot be
        # rendered as FHIR XML. The prior behavior silently downgraded a
        # negotiated _format=xml to a JSON 200 — a format-contract mismatch
        # while the CapabilityStatement advertises [json, xml]. Reject with
        # 406 (Not Acceptable) so the client knows to re-request as JSON.
        if format == "annotated" and _wants_xml(request):
            return _fhir_error_response(
                request, 406,
                "format=annotated returns a non-FHIR JSON document and "
                "cannot be served as XML. Re-send with _format=json (or "
                "format=codes/terms for a Bundle that serializes to XML).",
            )
        # CR-001 (milestone-1 review): funnel through _fhir_response so the
        # Content-Type is application/fhir+json (or application/fhir+xml when
        # negotiated), not Starlette's application/json default.
        payload = await _run_lane(
            request, _ner_executor(request), _do_extract, text, format, nerLabels,
            resultTypes, mode, minGrade, includeNegated, includeUncertain,
            includeHistorical, includeFamily, annotation_fields,
        )
        # EV05-QA-01 (2026-11-12): route through _respond like $search —
        # _do_extract's ValueError/RuntimeError wrapper returns a
        # request-less _fhir_error Response, which _fhir_response would
        # json.dumps into a TypeError 500 plaintext.
        return _respond(request, payload)

    @app.post("/fhir/CodeSystem/$extract")
    async def extract_post(request: Request, body: dict[str, Any]):
        # CR-005: return-don't-raise (see search_get).
        not_ready = _check_ready(request)
        if not_ready is not None:
            return not_ready
        # EV05-SKEPTIC-1 (2026-11-15): reject unknown params on the POST
        # sibling too (extract_get rejects per EV05-QA-04; $closure POST
        # precedent TS-19 W4). A typo'd include* name or a query-string
        # param on POST silently no-ops otherwise.
        try:
            reject_unknown_query_params(
                request, _EXTRACT_KNOWN_PARAMS, "$extract",
            )
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))
        unknown_body = (
            _parameter_names_present(body) - _EXTRACT_KNOWN_PARAMS
        )
        if unknown_body:
            return _fhir_error_response(
                request, 400,
                f"Unsupported $extract parameter(s): "
                f"{', '.join(sorted(unknown_body))}. This server declares "
                "text, format, nerLabels, resultTypes, mode, minGrade, "
                "annotationFields, includeNegated, includeUncertain, "
                "includeHistorical, includeFamily.",
            )
        # QC-156: reject wrong-typed values (e.g. includeNegated sent as
        # valueBoolean) instead of silently dropping them to the default —
        # same QC-127/QC-136 fix shape as $search POST. _parse_parameters
        # drops non-scalar value[x] entries, so a valueBoolean includeNegated
        # silently fell back to 'false' and the client got an empty Bundle
        # while believing negated findings were requested.
        # CR-032: the four include* booleans are now HONORED via
        # valueBoolean (_parse_boolean_parameters below) — the inverse
        # wrong-typed contract applies to them: any scalar value[x]
        # (valueInteger, valueString, ...) is the type error and 400s.
        include_names = {
            "includeNegated", "includeUncertain", "includeHistorical", "includeFamily",
        }
        wrong_typed = _wrong_typed_parameter(
            body,
            {"text", "format", "nerLabels", "resultTypes", "mode", "minGrade",
             "annotationFields"},
            boolean_names=include_names,
        )
        if wrong_typed is not None:
            if wrong_typed in include_names:
                return _fhir_error_response(
                    request, 400,
                    f"Parameter {wrong_typed!r} must carry a boolean value "
                    "(valueBoolean); other value[x] types are rejected.",
                )
            return _fhir_error_response(
                request, 400,
                f"Parameter {wrong_typed!r} must carry a string/integer value "
                "(valueString, valueUri, valueCode, or valueInteger); "
                "other value[x] types are rejected.",
            )
        params = _parse_parameters(body)
        # EV5684-4 (QC-07): ``valueInteger`` passes the wrong-typed check
        # above because the enum parameters catch a coerced integer with
        # their patterns. ``text`` has no pattern ("5" is valid text), so a
        # text sent as an integer ran the NER pass and answered 200.
        for param in _parameter_entries(body):
            if (
                isinstance(param, dict)
                and param.get("name") == "text"
                and param.get("valueInteger") is not None
            ):
                return _fhir_error_response(
                    request, 400,
                    "Parameter 'text' must carry a string value "
                    "(valueString); other value[x] types are rejected.",
                )
        text = params.get("text")
        if not text:
            return _fhir_error_response(request, 400, "text is required.")
        # EV05-QA-05 (QC-122 parity): whitespace-only text is truthy and
        # burns a full NER pass to return an empty Bundle.
        if not text.strip():
            return _fhir_error_response(
                request, 400, "text must not be empty or whitespace-only.",
            )
        if len(text) > MAX_EXTRACT_TEXT_CHARS:
            return _over_limit_text_response(request, len(text))
        # QC-163/QC-174: GET validates format/mode/minGrade via Query patterns
        # (422 before any NER work); POST validated nothing and burned the full
        # NER pass (23s CPU on a 10K-char note) before the ValueError surfaced
        # as a plaintext 500. Validate the enums BEFORE dispatching to the NER
        # executor so POST and GET behave identically and garbage fails in
        # milliseconds.
        fmt = params.get("format", "codes")
        # QC-167: fall back to the env-configurable service defaults
        # (MEDTERM4DS_EXTRACTION_MODE / _MIN_GRADE) rather than hardcoding
        # hybrid/certain — the env vars were documented but silently ignored
        # by every wire surface.
        # EV5651-5 (QC-16): ``or`` swallowed a present-but-empty mode into
        # the default (200) where GET's enum pattern answers 422. Absent
        # still means the default; an empty value is validated like any
        # other and refused.
        mode = params.get("mode")
        if mode is None:
            mode = DEFAULT_EXTRACT_MODE
        # EV05-EXPLORER-1: defer to the service default when the client
        # omitted minGrade (see extract_get).
        min_grade = params.get("minGrade")
        for name, value, pattern in (
            ("format", fmt, r"^(codes|terms|annotated)$"),
            ("mode", mode, r"^(lexical|semantic|hybrid|canonical)$"),
            ("minGrade", min_grade, r"^(certain|exact|probable|possible|broader)$"),
        ):
            if value is not None and not re.fullmatch(pattern, value):
                return _fhir_error_response(
                    request, 400,
                    f"Invalid {name} {value!r}: must match {pattern}.",
                )
        # CR-001: see extract_get — funnel through _fhir_response.
        # QC-305: reject annotated+XML on POST too (mirror extract_get).
        if fmt == "annotated" and _wants_xml(request):
            return _fhir_error_response(
                request, 406,
                "format=annotated returns a non-FHIR JSON document and "
                "cannot be served as XML. Re-send with _format=json (or "
                "format=codes/terms for a Bundle that serializes to XML).",
            )
        # CR-032: read the include* booleans from the parallel valueBoolean
        # channel (they were previously unexpressible via POST — silently
        # defaulted false). Absent stays false (GET parity).
        bools = _parse_boolean_parameters(body)
        # QA-005: annotationFields validated pre-NER, same as the GET route.
        annotation_fields = _validate_annotation_fields_param(
            request, params.get("annotationFields")
        )
        if isinstance(annotation_fields, Response):
            return annotation_fields
        payload = await _run_lane(
            request, _ner_executor(request), _do_extract, str(text),
            fmt,
            params.get("nerLabels"),
            params.get("resultTypes"),
            mode,
            min_grade,
            bools.get("includeNegated", False),
            bools.get("includeUncertain", False),
            bools.get("includeHistorical", False),
            bools.get("includeFamily", False),
            annotation_fields,
        )
        # EV05-QA-01 (2026-11-12): see extract_get — wrapped error
        # Responses must pass through _respond, not _fhir_response.
        return _respond(request, payload)

    def _validate_annotation_fields_param(request, value):
        """QA-005: normalize+validate annotationFields via the canonical
        service validator (single source for the valid field set).
        Returns the field list, None when absent, or a 400 Response."""
        if value is None:
            return None
        from medterm4ds.services.extraction import _normalize_annotation_fields
        try:
            return _normalize_annotation_fields(value)
        except ValueError as exc:
            return _fhir_error_response(request, 400, str(exc))

    def _do_extract(
        text, fmt, ner_labels_str, result_types_str, mode, min_grade,
        include_negated, include_uncertain=False, include_historical=False,
        include_family=False, annotation_fields=None,
    ):
        from medterm4ds.services.extraction import extract as extract_service

        ner_labels = ner_labels_str.split(",") if ner_labels_str else None
        result_types = result_types_str.split(",") if result_types_str else None
        # EV05-QA-01 fix (2026-11-11 evolution): the service-delegation
        # wrapper its sibling _do_search has had since QC-123/QC-137 —
        # extraction raises ValueError for input validation (bogus
        # resultTypes, invalid minGrade, annotation fields) and the search
        # service raises RuntimeError on artifact failures; without the
        # wrapper any span-bearing extract surfaces as an uncaught 500
        # with a plaintext non-FHIR body (sibling-parity family).
        try:
            results = extract_service(
                text,
                format=fmt,
                ner_labels=ner_labels,
                result_types=result_types,
                mode=mode,
                min_grade=min_grade,
                include_negated=include_negated,
                include_uncertain=include_uncertain,
                include_historical=include_historical,
                include_family=include_family,
                annotation_fields=annotation_fields,
            )
        except ValueError as exc:
            return _fhir_error(400, str(exc))
        except RuntimeError as exc:
            return _fhir_error(503, str(exc))

        # format="annotated" returns a dict, not a list. QC-151: the dict's
        # "concepts" holds raw ExtractedConcept dataclasses that json.dumps
        # cannot serialize (500 + plaintext on the wire). Serialize via
        # to_dict(), mirroring apps/cli.py's annotated output path.
        if fmt == "annotated" and isinstance(results, dict):
            return {
                "concepts": [
                    c.to_dict() if hasattr(c, "to_dict") else c
                    for c in results.get("concepts", [])
                ],
                "annotated_text": results.get("annotated_text", ""),
                "spans": results.get("spans", []),
            }

        entries = []
        for r in results:
            d = r.to_dict()
            entries.append({
                "fullUrl": f"urn:uuid:{uuid4()}",
                "resource": d,
                "search": {"mode": "match"},
            })
        # EV5684-5 (QC-07): no ``entry: []`` — the $search page builder and
        # build_*_bundle omit the key when it is empty (QC-330).
        bundle: dict[str, Any] = {
            "resourceType": "Bundle", "type": "searchset", "total": len(entries),
        }
        if entries:
            bundle["entry"] = entries
        return bundle

    def _do_search(engine: LocalDuckDBEngine,
        query_text: str,
        system_uri: str | None,
        count: int,
        search_mode: str,
        result_types: list[str] | None = None,
    ):
        from medterm4ds.services.search import get_search_service

        sources: list[str] | None = None
        if system_uri:
            source = fhir_uri_to_system(system_uri)
            if source is None:
                return _fhir_error(400, f"Unrecognized system URI: {system_uri}")
            sources = [source]

        try:
            service = get_search_service()

            # Canonical mode: uses SapBERT + FAISS concept index. Returns
            # CanonicalSearchResult (with canonical_id, result_type,
            # combination_members) instead of SearchResult.
            if search_mode == "canonical":
                results = service.canonical(
                    query_text,
                    result_types=result_types,
                    sources=sources,
                    count=count,
                )
                entries = []
                for r in results:
                    sys_uri = system_to_fhir_uri(r.anchor_system.upper()) or r.anchor_system
                    entries.append({
                        "canonical_id": r.canonical_id,
                        "result_type": r.result_type,
                        "code": r.anchor_code,
                        "system": sys_uri,
                        "display": r.patient_friendly_name,
                        "score": r.score,
                        "match_grade": r.match_grade,
                        "combination_members": r.combination_members,
                    })
                return build_bundle_search(entries, query=query_text, search_mode=search_mode)

            # Legacy modes (lexical, semantic, hybrid): probe availability.
            # First-use provisioning (0.0.8): with unpinned dirs the gate
            # attempts to LOAD (downloading the terminology release /
            # split artifacts) before answering — a fresh install serves
            # its first $search instead of 503ing until another surface
            # warms the cache. Pinned dirs keep the plain 503 contract.
            if search_mode in ("lexical", "hybrid") and not service.ensure_lexical():
                return _fhir_error(503, "BM25 search index not loaded.")
            if search_mode in ("semantic", "hybrid") and not service.ensure_semantic():
                return _fhir_error(503, "Embedding model not found.")

            results = service.search(
                query_text, mode=search_mode, sources=sources, count=count,
                # G1 fix (TS-07/TS-41): result_types is passed on the
                # legacy modes too — the canonical branch always forwarded
                # it, but the legacy service.search() call omitted it, so
                # $search?searchMode=semantic&resultTypes=lab silently
                # returned unfiltered condition codes while the SAME
                # service call filtered correctly (the defect was
                # endpoint-layer; root-caused in TS-41 g10s/g11s).
                result_types=result_types,
                # QC-400: display canonicalization moved INTO the service so
                # Python/CLI/MCP/FHIR share one display convention; this was
                # previously an FHIR-only post-step (the QC-317 fix).
                engine=engine,
            )
        except RuntimeError as exc:
            return _fhir_error(503, str(exc))
        except ValueError as exc:
            # GLOBAL_RULES service-delegation pattern (count=6 recurring):
            # service functions raise ValueError for input validation
            # (unknown resultTypes, whitespace query, over-length query,
            # invalid count). Without this wrapper the exception propagates
            # as an uncaught 500 with a plaintext non-FHIR body (QC-123).
            return _fhir_error(400, str(exc))

        entries = []
        # QC-317 (MEDIUM) / QC-400: entry displays are the engine preferred
        # term of the (source, code) the entry claims — the same QC-258 fix
        # applied to the $expand filter path. The BM25 search index is
        # cross-source: the matched ``r.display`` can be an anchor/CHV
        # synonym that does not exist in the entry's own code system
        # (e.g. SNOMED 73211009 surfaced as 'Diabetes', which is not any
        # SNOMED synonym, while $lookup returns 'Diabetes mellitus'). The
        # resolution now happens inside SearchService.search (engine= above)
        # so every surface — Python facade, MCP, CLI-with-engine, FHIR —
        # emits the same display for the same result row.
        for r in results:
            sys_uri = system_to_fhir_uri(r.source.upper()) or r.source
            entries.append({
                "code": r.code,
                "system": sys_uri,
                "display": r.display,
                "score": r.score,
                "match_grade": r.match_grade,
            })
        return build_bundle_search(entries, query=query_text, search_mode=search_mode)

    def _parameter_entries(body: dict[str, Any]) -> list[Any]:
        """Return the ``parameter`` list from a FHIR Parameters body, defensively.

        FHIR R4 §3.1.0.1.5 + §3.1.0.1.9 mandate that a malformed body MUST
        produce a FHIR OperationOutcome, not a 500 + traceback. The naive
        ``body.get("parameter", [])`` returns the literal value ``None`` when
        the client explicitly sends ``"parameter": null`` (the default only
        fires when the key is ABSENT) — iterating ``None`` raises TypeError
        that propagates as 500 + text/plain (information-disclosure surface).
        Non-list values (``parameter: 42``, ``parameter: "str"``) hit the
        same crash. The per-entry ``isinstance(param, dict)`` guard added by
        CS-04 SKEPTIC QA-001 is downstream of the iteration; this helper is
        the conformant fix at the iteration boundary. Found by QC-001
        (EDGE_CASE) — regression of the 10th PROMOTED pattern's intent.
        """
        return fhir_parameter_entries(body)

    def _wrong_typed_parameter(
        body: dict[str, Any], names: set[str], *, boolean_names: set[str] = frozenset()
    ) -> str | None:
        """Return the first parameter name carrying a wrong-typed value, or
        None (QC-127/QC-136; CR-032 adds ``boolean_names``).

        ``_parse_parameters`` (per the QC-046 fix) drops entries without a
        scalar ``value*`` key so ``str(True)='True'`` coercion can't happen —
        but the drop is silent: a client sending ``searchMode`` as
        ``valueBoolean`` believes their mode applied while the server uses the
        default. This probe detects that case so the caller can 400 instead.
        ``valueInteger`` is a scalar and passes (it is str()-coerced
        downstream, where value validation catches garbage).

        CR-032: names in ``boolean_names`` are boolean-typed parameters
        ($extract's include* family) — the INVERSE contract applies: they must
        carry ``valueBoolean`` (see ``_parse_boolean_parameters``); a scalar
        ``valueInteger``/``valueString`` etc. for them is the type error.
        """
        for param in _parameter_entries(body):
            if not isinstance(param, dict):
                continue
            name = param.get("name", "")
            value_keys = [
                key for key in param
                if isinstance(key, str) and key.startswith("value")
            ]
            has_other_value = bool(value_keys)
            # CR-053: FHIR R4 Parameters constraint param-1 — at most one
            # value[x] per parameter. valueBoolean:true + a stray scalar
            # (or the mirror) passed the wrong-typed checks below and the
            # extra value was silently ignored.
            if name in (names | boolean_names) and len(value_keys) > 1:
                return str(name)
            if name in boolean_names:
                # Key presence (not value truthiness): a JSON null means the
                # parameter is absent (QC-245 sibling) — not a type error.
                has_boolean = "valueBoolean" in param
                if has_other_value and not has_boolean:
                    return str(name)
                # EV5652-3 (QC-16): the key alone is not the type. A
                # non-boolean under valueBoolean ("true", 1, []) used to
                # pass here and be skipped by _parse_boolean_parameters,
                # so the flag silently fell back to false. JSON null stays
                # "absent" (QC-245 sibling).
                if (
                    has_boolean
                    and param["valueBoolean"] is not None
                    and not isinstance(param["valueBoolean"], bool)
                ):
                    return str(name)
                continue
            if name not in names:
                continue
            has_scalar = any(
                key in param
                for key in ("valueString", "valueUri", "valueCode", "valueInteger")
            )
            if has_other_value and not has_scalar:
                return str(name)
        return None

    def _parse_parameters(body: dict[str, Any]) -> dict[str, str]:
        """Extract named scalar parameters from a FHIR Parameters resource body.

        Note: only extracts scalar ``value*`` entries. The ``coding`` parameter
        (``valueCoding``) and ``codeableConcept`` (``valueCodeableConcept``)
        are complex types — use ``_extract_coding_from_parameters`` to pull
        ``(system, code)`` out of them. FHIR R4 explicitly allows ``coding``
        as a complete alternative to ``system``+``code`` on $lookup and
        $validate-code; the helper below closes that spec-compliance gap.
        """
        out: dict[str, str] = {}
        for param in _parameter_entries(body):
            # Per FHIR R4 §3.1.0.1.5 + §3.1.0.1.9: a malformed Parameters
            # body MUST produce a FHIR OperationOutcome (not a 500 +
            # traceback). The ``isinstance(param, dict)`` guard is load-
            # bearing — without it, a client supplying ``parameter[]``
            # entries as non-dict (string, int, null, list) triggers
            # AttributeError that propagates as 500 + text/plain
            # (information-disclosure surface). Pattern-match to
            # CF-HISTORIAN-CM03-01 (the same fix shape applied to
            # ``_do_closure``'s inline concept extraction). Found by
            # CS-04 SKEPTIC resweep (QA-001). The systemic duckdb.Error
            # handler does NOT catch AttributeError (per GLOBAL_RULES.md
            # "Silent Fallbacks" — programming bugs MUST propagate); the
            # guard at the data-access boundary is the conformant fix.
            if not isinstance(param, dict):
                continue
            name = param.get("name", "")
            # A parameter is addressed by its name: an entry whose ``name``
            # is not a string (a list, an object, a number) names nothing
            # and is skipped here. Keying ``out`` on it raised TypeError
            # (unhashable) for a list or object, which reached the client as
            # a bare 500; the unknown-name check reports it as a 400.
            if not isinstance(name, str):
                continue
            # QC-046/QC-056 (HIGH): the previous iteration included
            # ``valueBoolean`` and called ``str(value)`` on it. Python's
            # ``str(True) == 'True'`` (capital T) silently coerces a wrong-
            # type parameter into a string and returns 200 + silent-wrong-
            # answer (e.g. $subsumes codeA:valueBoolean=true was accepted
            # as codeA='True' and returned outcome=not-subsumed). Per
            # GLOBAL_RULES.md "FHIR API Specifics" and the boolean-
            # rendering PROMOTED pattern, the fix is to DROP valueBoolean
            # from the scalar-extraction iteration — the parameters this
            # helper extracts (system, code, codeA, codeB, etc.) are all
            # string-typed per FHIR R4 §4.8.x operation definitions; a
            # client supplying valueBoolean for them is a type error and
            # should surface as 'missing parameter' downstream (400),
            # which is the conformant behavior.
            for key in ("valueString", "valueUri", "valueCode", "valueInteger"):
                # QC-245 (MEDIUM): a JSON null value means the parameter is
                # absent — the prior key-presence-only check coerced
                # ``str(None) == 'None'`` and e.g. $expand?filter=None
                # searched for the literal string 'None'. Skip nulls like
                # the missing-key case (downstream 400 'missing parameter').
                if key in param and param[key] is not None:
                    out[name] = str(param[key])
                    break
        return out

    def _over_limit_text_response(request: Request, length: int) -> Response:
        """400 for a `$extract` text over the cap — one diagnostic for GET
        and POST (EV5651-5, QC-16; was FastAPI's 422 on GET)."""
        return _fhir_error_response(
            request,
            400,
            f"text length {length} exceeds max {MAX_EXTRACT_TEXT_CHARS} chars "
            f"(set MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS to override).",
        )

    def _parse_boolean_parameters(body: dict[str, Any]) -> dict[str, bool]:
        """Extract named boolean parameters (``valueBoolean``) from a FHIR
        Parameters body (CR-032).

        ``_parse_parameters`` deliberately drops ``valueBoolean`` (QC-046:
        ``str(True) == 'True'`` coercion) — but that made POSTed boolean
        parameters like $extract's ``includeNegated`` silently inexpressible:
        the entry was dropped and the route defaulted to false with no 400.
        This parallel channel returns them as real bools. Only genuine JSON
        booleans (and non-null ones, QC-245 sibling) are extracted; a null
        entry means the parameter is absent. Any other value under
        ``valueBoolean`` is refused with a 400 by ``_wrong_typed_parameter``
        (EV5652-3), before this function runs.
        """
        out: dict[str, bool] = {}
        for param in _parameter_entries(body):
            if not isinstance(param, dict):
                continue
            value = param.get("valueBoolean")
            name = param.get("name", "")
            if isinstance(value, bool) and isinstance(name, str):
                out[name] = value
        return out

    def _extract_coding_from_parameters(body: dict[str, Any]) -> tuple[str, str] | None:
        """Extract (system, code) from a FHIR Parameters body's `coding` parameter.

        Per FHIR R4 $lookup and $validate-code, the ``coding`` parameter
        (``valueCoding``) is a complete alternative to ``system``+``code``.
        Without this helper, POST requests using ``coding`` are silently
        rejected with 400 'system and code are required.' — silent-wrong-answer
        (TS-02 HISTORIAN QA-022, QA-023).

        Returns ``(system, code)`` if a coding with both fields is present,
        else ``None``. If multiple coding parameters are supplied, the first
        one with both fields wins (spec allows multiple but server picks one).
        """
        return _extract_named_coding_from_parameters(body, "coding")

    def _extract_named_coding_from_parameters(
        body: dict[str, Any], name: str
    ) -> tuple[str, str] | None:
        """Extract (system, code) from a named `valueCoding` parameter.

        Generalization of ``_extract_coding_from_parameters`` for any named
        coding parameter. Used by CodeSystem/$subsumes to extract
        ``codingA`` / ``codingB`` per FHIR R4 §4.8.21.3 (CS-04 SKEPTIC
        QA-053 — the silent-reject-on-alternative-encoding pattern fired
        again on the $subsumes POST handler).

        Returns ``(system, code)`` if a coding with both fields is present
        under the named parameter, else ``None``.
        """
        for param in _parameter_entries(body):
            # isinstance guard: see _parse_parameters (CS-04 SKEPTIC QA-001).
            if not isinstance(param, dict):
                continue
            if param.get("name") != name:
                continue
            coding = param.get("valueCoding")
            if not isinstance(coding, dict):
                continue
            pair = coding_pair(coding)
            if pair is not None:
                return pair
        return None

    def _extract_codeable_concept_from_parameters(body: dict[str, Any]) -> tuple[str, str] | None:
        """Extract (system, code) from a FHIR Parameters body's `codeableConcept`.

        Per FHIR R4 $validate-code, a client SHALL provide one (and only one)
        of (code+system, coding, codeableConcept). The CodeableConcept wraps
        a list of Coding; the server picks the first coding with both
        system and code (the spec doesn't define server behavior for multiple
        codings on $validate-code — picking the first is a reasonable default).

        Without this helper, POST $validate-code with codeableConcept is
        silently rejected with 400 'system and code are required.' — same
        silent-wrong-answer shape as QA-022/QA-023 (found by TS-02 EXPLORER
        QA-026).

        Returns ``(system, code)`` if a codeableConcept with at least one
        valid coding is present, else ``None``.

        Note: for CodeSystem/$validate-code where the spec mandates "the
        server returns true if **one of the coding values** is in the code
        system", use ``_extract_all_coding_pairs_from_codeable_concept`` to
        get the full list (CS-03 SKEPTIC QA-049 — picking only the first
        coding silently wrong-answers when the first coding is invalid but
        a later coding is valid).
        """
        for param in _parameter_entries(body):
            # isinstance guard: see _parse_parameters (CS-04 SKEPTIC QA-001).
            if not isinstance(param, dict):
                continue
            if param.get("name") != "codeableConcept":
                continue
            cc = param.get("valueCodeableConcept")
            if not isinstance(cc, dict):
                continue
            for coding in _coding_array(cc):
                if not isinstance(coding, dict):
                    continue
                pair = coding_pair(coding)
                if pair is not None:
                    return pair
        return None

    def _extract_all_coding_pairs_from_codeable_concept(
        body: dict[str, Any],
    ) -> list[tuple[str, str]] | None:
        """Extract ALL (system, code) pairs from a FHIR Parameters body's
        `codeableConcept` parameter.

        Per FHIR R4 CodeSystem/$validate-code In Parameters (https://hl7.org/
        fhir/R4/codesystem-operation-validate-code.html), the spec mandates:
        "A full codeableConcept to validate. **The server returns true if one
        of the coding values is in the code system**, and may also validate
        that the codings are not in conflict with each other if more than one
        is present."

        The first-coding-only helper ``_extract_codeable_concept_from_parameters``
        is insufficient for this semantic — it silently wrong-answers when the
        first coding is invalid but a later coding is valid. Found by CS-03
        SKEPTIC iteration (QA-049).

        Returns the list of ``(system, code)`` pairs from the first
        codeableConcept with at least one valid coding, else ``None``.
        """
        for param in _parameter_entries(body):
            # isinstance guard: see _parse_parameters (CS-04 SKEPTIC QA-001).
            if not isinstance(param, dict):
                continue
            if param.get("name") != "codeableConcept":
                continue
            cc = param.get("valueCodeableConcept")
            if not isinstance(cc, dict):
                continue
            pairs: list[tuple[str, str]] = []
            for coding in _coding_array(cc):
                if not isinstance(coding, dict):
                    continue
                pair = coding_pair(coding)
                if pair is not None:
                    pairs.append(pair)
            if pairs:
                return pairs
        return None

    def _extract_valueset_from_parameters(body: dict[str, Any]) -> dict[str, Any] | None:
        """Extract an inline ValueSet from a FHIR Parameters body.

        Per FHIR R4 §4.7.5 In Parameters ``valueSet`` (0..1 ValueSet):
        "The value set is provided directly as part of the request. Servers
        SHOULD expand the value set and SHOULD NOT use the value set cached
        on the server." The body shape is a Parameters resource with a
        parameter carrying a nested ValueSet via the ``resource`` property
        (per https://hl7.org/fhir/R4/parameters.html — "A parameter can
        have a resource as a value using the ``resource`` property rather
        than value[x]").

        Without this helper, POST $expand with a Parameters-with-valueSet
        body silently drops the complex-type parameter (the scalar-only
        ``_parse_parameters`` ignores it) and falls through to the no-url/
        no-filter 400 path — silent-wrong-answer on a spec-listed
        alternative encoding. Found by SKEPTIC iteration VS-03 (QA-059).
        Same shape as the helper-exists-but-not-wired pattern (TS-02
        HISTORIAN QA-022/QA-023, TS-02 EXPLORER QA-026/QA-028).

        Returns the nested ValueSet dict if a parameter named ``valueSet``
        carries a valid ValueSet resource (resourceType == "ValueSet"),
        else None. Malformed shapes (missing resource, wrong resourceType)
        return None and let the caller fall through to the existing 400
        path (graceful degradation, no crash).
        """
        for param in _parameter_entries(body):
            # isinstance guard: see _parse_parameters (CS-04 SKEPTIC QA-001).
            if not isinstance(param, dict):
                continue
            if param.get("name") != "valueSet":
                continue
            resource = param.get("resource")
            if not isinstance(resource, dict):
                continue
            if resource.get("resourceType") == "ValueSet":
                return resource
        return None

    def _parse_count_param(value: str | None, default: int, max_value: int = 1000) -> int | None:
        """Parse a `count`-style parameter. Returns None on invalid input so the
        caller can return a 400 OperationOutcome instead of letting int() raise
        ValueError inside the executor (which would surface as a 500).

        Mirrors the GET handlers' `Query(ge=1, le=1000)` boundary so POST
        can't bypass the upper limit (memory-exhaustion vector) or accept
        count<=0 (silent empty/negative-slice results). ``max_value`` lets
        callers enforce a tighter bound ($search POST uses 200 to match its
        GET sibling — QC-132/QC-139 cross-method divergence)."""
        if value is None or value == "":
            return default
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None
        if parsed < 1 or parsed > max_value:
            return None
        return parsed

    def _parse_offset_param(value: str | None, default: int) -> int | None:
        """Parse an ``offset``-style parameter (QC-241: POST-body offset).

        Returns None on invalid input so the caller can return a 400
        OperationOutcome instead of letting int() raise inside the executor.
        Mirrors the GET handlers' ``Query(0, ge=0)`` boundary — negative
        offsets would silently produce empty pages via negative slicing."""
        if value is None or value == "":
            return default
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None
        if parsed < 0:
            return None
        return parsed

    def _all_systems_except(source: str) -> list[str]:
        # CR-008/CR-020 (v0.0.1 code review): derive from SYSTEM_TO_FHIR_URI
        # so a future source addition is picked up automatically. The prior
        # hardcoded list silently omitted new sources from $translate's
        # no-targetsystem walk.
        return [s for s in SYSTEM_TO_FHIR_URI if s != source]

    # -- CodeSystem/ValueSet/ConceptMap READ + SEARCH stubs --
    # Registered AFTER all $operation routes so the operation paths
    # (/fhir/CodeSystem/$lookup etc.) match before the catch-all READ route.
    # FHIR R4 §4.7.1.1 items 2 + 3 require READ and SEARCH interactions for
    # these three resource types. medterm4ds is a terminology *service*, not a
    # terminology *store* — it doesn't persist CodeSystem/ValueSet/ConceptMap
    # resources. The conformance requirement is that the routes exist and
    # return FHIR-structured responses (Bundle for SEARCH, OperationOutcome for
    # an unknown READ id). Full CRUD persistence is out of scope for v0.0.x.
    _CONFORMANCE_RESOURCE_TYPES = ("CodeSystem", "ValueSet", "ConceptMap")
    _CONFORMANCE_SEARCH_PARAMS = ("url", "version", "name", "title", "status")

    # -- Instance-level operations --
    # FHIR R4 §4.7.1.2: $expand/$validate-code/$translate MAY be invoked on a
    # resource instance, not just by type. medterm4ds doesn't persist ValueSets
    # or ConceptMaps, so the instance-level routes return 404 OperationOutcome
    # 'not-found' for unknown ids — but the ROUTE must exist so the catch-all
    # doesn't shadow it. Found missing by SKEPTIC iteration TS-02 (QA-014,
    # QA-015). Registered here so they sit AFTER the type-level operation
    # routes and BEFORE the per-resource READ/SEARCH stubs and catch-alls.
    @app.get("/fhir/ValueSet/{resource_id}/$expand")
    async def expand_instance(
        request: Request,
        resource_id: str,
        url: str | None = Query(None),
        filter: str | None = Query(None),
        count: int = Query(20, ge=1, le=1000),
        offset: int = Query(0, ge=0),
    ):
        # The server doesn't persist ValueSets — every id is unknown. Return
        # a structured OperationOutcome rather than silently running type-level
        # expansion (which would be a silent-wrong-answer anti-pattern).
        return _fhir_response(
            request,
            build_operation_outcome(
                "error",
                "not-found",
                f"No stored ValueSet with id {resource_id!r}. medterm4ds exposes "
                "type-level $expand (/fhir/ValueSet/$expand) for ad-hoc expansions "
                "but does not persist ValueSet resources for instance-level invocation.",
            ),
            status=404,
        )

    @app.get("/fhir/ValueSet/{resource_id}/$validate-code")
    async def vs_validate_instance(
        request: Request,
        resource_id: str,
        code: str | None = Query(None),
        system: str | None = Query(None),
        display: str | None = Query(None),
    ):
        return _fhir_response(
            request,
            build_operation_outcome(
                "error",
                "not-found",
                f"No stored ValueSet with id {resource_id!r}. medterm4ds exposes "
                "type-level $validate-code (/fhir/ValueSet/$validate-code) but does "
                "not persist ValueSet resources for instance-level invocation.",
            ),
            status=404,
        )

    @app.post("/fhir/ValueSet/{resource_id}/$expand")
    async def expand_instance_post(
        request: Request,
        resource_id: str,
        body: dict[str, Any] | None = None,
    ):
        """POST instance-level $expand. medterm4ds doesn't persist ValueSets,
        so the route returns a structured 404 OperationOutcome rather than
        silently running type-level expansion. FHIR R4 §3.1.0.1.1 permits
        operations to be invoked via POST on instances. Without this route,
        Starlette returns a non-FHIR 405 'Method Not Allowed' (found by TS-02
        EXPLORER QA-024)."""
        return _fhir_response(
            request,
            build_operation_outcome(
                "error",
                "not-found",
                f"No stored ValueSet with id {resource_id!r}. medterm4ds exposes "
                "type-level $expand (/fhir/ValueSet/$expand) for ad-hoc expansions "
                "but does not persist ValueSet resources for instance-level invocation.",
            ),
            status=404,
        )

    @app.post("/fhir/ValueSet/{resource_id}/$validate-code")
    async def vs_validate_instance_post(
        request: Request,
        resource_id: str,
        body: dict[str, Any] | None = None,
    ):
        """POST instance-level $validate-code. Same shape as expand_instance_post.
        Without this route, Starlette returns a non-FHIR 405 (found by TS-02
        EXPLORER QA-025)."""
        return _fhir_response(
            request,
            build_operation_outcome(
                "error",
                "not-found",
                f"No stored ValueSet with id {resource_id!r}. medterm4ds exposes "
                "type-level $validate-code (/fhir/ValueSet/$validate-code) but does "
                "not persist ValueSet resources for instance-level invocation.",
            ),
            status=404,
        )

    @app.get("/fhir/ConceptMap/{resource_id}/$translate")
    async def translate_instance_get(
        request: Request,
        resource_id: str,
        system: str | None = Query(None),
        code: str | None = Query(None),
        targetsystem: str | None = Query(None),
    ):
        return _fhir_response(
            request,
            build_operation_outcome(
                "error",
                "not-found",
                f"No stored ConceptMap with id {resource_id!r}. medterm4ds exposes "
                "type-level $translate (/fhir/ConceptMap/$translate) but does not "
                "persist ConceptMap resources for instance-level invocation.",
            ),
            status=404,
        )

    @app.post("/fhir/ConceptMap/{resource_id}/$translate")
    async def translate_instance_post(
        request: Request,
        resource_id: str,
        body: dict[str, Any] | None = None,
    ):
        return _fhir_response(
            request,
            build_operation_outcome(
                "error",
                "not-found",
                f"No stored ConceptMap with id {resource_id!r}. medterm4ds exposes "
                "type-level $translate (/fhir/ConceptMap/$translate) but does not "
                "persist ConceptMap resources for instance-level invocation.",
            ),
            status=404,
        )

    def _register_conformance_routes() -> None:
        for rtype in _CONFORMANCE_RESOURCE_TYPES:

            @app.get(f"/fhir/{rtype}/{{resource_id}}")
            async def read_resource(
                request: Request,
                resource_id: str,
                _rtype: str = rtype,
            ):
                # READ by id. Operation routes ($lookup etc.) are registered
                # earlier, so resource_id will never be "$lookup". Reject any
                # $-prefixed id explicitly — those are operation names misused
                # as resource ids.
                if resource_id.startswith("$"):
                    # QC-301: honor negotiated format on the error path.
                    return _fhir_error_response(
                        request,
                        404,
                        f"Unknown operation {resource_id!r}. "
                        f"See /fhir/metadata for the list of supported operations.",
                    )
                # The server doesn't persist these resources, so every id is
                # "not found". Return a structured OperationOutcome (not
                # FastAPI's default {"detail":"Not Found"} 404).
                return _fhir_response(
                    request,
                    build_operation_outcome(
                        "error",
                        "not-found",
                        f"No stored {_rtype} resource with id {resource_id!r}. "
                        "medterm4ds exposes terminology operations ($lookup, "
                        "$expand, etc.) rather than persisted resource instances.",
                    ),
                    status=404,
                )

            @app.get(f"/fhir/{rtype}")
            async def search_resource(
                request: Request,
                _rtype: str = rtype,
                # Declare the spec-required search params so they appear in
                # OpenAPI docs and so FastAPI doesn't reject them as unknown.
                url: str | None = Query(None),
                version: str | None = Query(None),
                name: str | None = Query(None),
                title: str | None = Query(None),
                status: str | None = Query(None),
            ):
                # SEARCH interaction. The server has no persisted resources to
                # match against, so an empty Bundle is the conformant response.
                # The spec-required params (url/version/name/title/status) are
                # accepted structurally — clients get a 200 Bundle with total=0.
                # QC-330: no ``entry: []`` — FHIR JSON omits valueless
                # properties so the JSON and XML shapes stay equivalent.
                bundle = {
                    "resourceType": "Bundle",
                    "type": "searchset",
                    "total": 0,
                }
                return _fhir_response(request, bundle)

            # POST /fhir/{CodeSystem|ValueSet|ConceptMap} — server is read-only
            # (no `create` interaction advertised in the CapabilityStatement).
            # Without an explicit handler Starlette returns its default 405
            # `{"detail":"Method Not Allowed"}` with Content-Type
            # `application/json` — non-conformant per FHIR R4 §3.1.0.1.5
            # ("The OperationOutcome may be returned with any HTTP 4xx or 5xx
            # response"). Same shape as TS-01 EXPLORER QA-011 (catch-all) and
            # TS-02 EXPLORER QA-024/QA-025 (instance-level POST). Found by
            # TS-03 EXPLORER (QA-035).
            @app.post(f"/fhir/{rtype}")
            async def create_resource_rejected(
                request: Request,
                _rtype: str = rtype,
            ):
                return _fhir_response(
                    request,
                    build_operation_outcome(
                        "error",
                        "not-supported",
                        f"POST /fhir/{_rtype} is not supported. medterm4ds is a "
                        "read-only terminology server — only the operations "
                        "($lookup, $expand, $validate-code, $translate, "
                        "$subsumes, $closure, $search) and READ/SEARCH "
                        "interactions are supported. No resource creation, "
                        "update, or deletion is performed.",
                    ),
                    status=405,
                )

    _register_conformance_routes()

    # -- Catch-all for unknown FHIR resource types --
    def _unsupported_path(resource_type: str) -> str:
        """Diagnostics for a request path no route matches.

        The resource type is client-supplied and is echoed in bounded form
        (MAX_ERROR_FIELD_CHARS elsewhere). A supported type name, or
        "metadata", reaches these routes only through a path the server
        does not serve (a trailing slash, an operation it lacks): the
        client is told where the type is served instead of being told the
        type is unsupported.
        """
        clean = "".join(ch for ch in resource_type if ch >= " " or ch == " ")
        shown = clean if len(clean) <= 64 else f"{clean[:64]}... ({len(clean)} characters)"
        if clean in ("CodeSystem", "ValueSet", "ConceptMap"):
            return (
                f"Nothing is served at this path for {clean}: this terminology "
                "server is read-only and stores no resources. Its operations "
                f"are invoked at /fhir/{clean}/$<operation>; the list is at "
                "GET /fhir/metadata."
            )
        if clean == "metadata":
            return (
                "Nothing is served below this path: the capability statement "
                "is at GET /fhir/metadata."
            )
        return (
            f"Resource type {shown!r} is not supported by this "
            "terminology server. medterm4ds exposes CodeSystem, ValueSet, "
            "and ConceptMap (per FHIR R4 §4.7.1.1) plus the terminology "
            "operations listed in /fhir/metadata."
        )

    # Registered LAST so all explicit routes (operations + CodeSystem/ValueSet/
    # ConceptMap READ+SEARCH) match first. Without this, requests for any other
    # FHIR resource type (Patient, Observation, etc.) get Starlette's default
    # {"detail":"Not Found"} 404 — which is NOT a FHIR OperationOutcome. Per
    # §3.1.0.1.5: "The OperationOutcome may be returned with any HTTP 4xx or
    # 5xx response". Found by EXPLORER iteration TS-01 (QA-011).
    @app.get("/fhir/{resource_type}/{resource_id:path}")
    async def read_unknown_resource_type(
        request: Request,
        resource_type: str,
        resource_id: str,
    ):
        return _fhir_response(
            request,
            build_operation_outcome(
                "error",
                "not-found",
                _unsupported_path(resource_type),
            ),
            status=404,
        )

    @app.get("/fhir/{resource_type}")
    async def search_unknown_resource_type(
        request: Request,
        resource_type: str,
    ):
        return _fhir_response(
            request,
            build_operation_outcome(
                "error",
                "not-found",
                _unsupported_path(resource_type),
            ),
            status=404,
        )

    # POST catch-alls for unknown FHIR resource types (CF-EXPLORER-01).
    # The TS-01 EXPLORER QA-011 catch-alls above only handle GET; the
    # TS-03 EXPLORER QA-035 type-level POST handler only covers
    # CodeSystem/ValueSet/ConceptMap (registered inside
    # `_register_conformance_routes`). Without these POST catch-alls,
    # requests like POST /fhir/Patient fall through to Starlette's default
    # 405 handler emitting `application/json` Content-Type and
    # `{"detail":"Method Not Allowed"}` body — non-conformant per FHIR R4
    # §3.1.0.1.5 (any 4xx/5xx response MAY carry an OperationOutcome) and
    # §3.1.0.1.9 (the correct MIME type SHALL be used).
    # Found by EXPLORER iteration TS-04 (QA-042); count=4 for the framework-
    # default drift on POST routes pattern (TS-02 EXPLORER QA-024/QA-025
    # instance-level POST, TS-03 EXPLORER QA-035 type-level POST to
    # CodeSystem/ValueSet/ConceptMap, now TS-04 unknown-resource-type POST).
    @app.post("/fhir/{resource_type}/{resource_id:path}")
    async def write_unknown_resource_type(
        request: Request,
        resource_type: str,
        resource_id: str,
    ):
        return _fhir_response(
            request,
            build_operation_outcome(
                "error",
                "not-supported",
                _unsupported_path(resource_type),
            ),
            status=405,
        )

    @app.post("/fhir/{resource_type}")
    async def create_unknown_resource_type(
        request: Request,
        resource_type: str,
    ):
        return _fhir_response(
            request,
            build_operation_outcome(
                "error",
                "not-supported",
                _unsupported_path(resource_type),
            ),
            status=405,
        )

    app.state.ready = False
    return app


def main() -> int:
    """Run the FHIR API server, bound to localhost."""
    import uvicorn

    host = env_str("MEDTERM4DS_API_HOST", "127.0.0.1")
    # QC-344 (EC-15 LOW): MEDTERM4DS_API_HOST is documented as optionally
    # scheme-carrying ('https://fhir.example.com') for the advertised base
    # URL, but uvicorn's bind address must be a bare host — feeding the
    # scheme-carrying form to uvicorn.run(host=...) failed getaddrinfo.
    # Strip the scheme (and any explicit port, which MEDTERM4DS_FHIR_API_PORT
    # already supplies) before binding.
    if "://" in host:
        host = host.split("://", 1)[1]
    if host.startswith("["):
        # IPv6 literal: keep brackets, strip any trailing :port.
        host = host.split("]", 1)[0] + "]"
    elif ":" in host:
        host = host.split(":", 1)[0]
    port = fhir_api_port()
    if host not in {"127.0.0.1", "::1", "localhost"}:
        logger.warning(
            "Binding to %s — this exposes the FHIR API to external networks.", host
        )
    uvicorn.run(
        "medterm4ds.apps.fhir_api:create_fhir_app",
        factory=True,
        host=host,
        port=port,
        reload=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
