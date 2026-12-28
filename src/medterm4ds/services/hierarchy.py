"""Hierarchy traversal services."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import cast

from medterm4ds.core.models import CodeRef, CodeRelation
from medterm4ds.core.normalize import validate_code_nonempty, validate_source_sab
from medterm4ds.engines.base import HierarchyDirection, HierarchyEngine
from medterm4ds.services.resolution import effective_code_refs

_DIRECTION_ALIASES = {
    "parent": "parents",
    "parents": "parents",
    "child": "children",
    "children": "children",
    "ancestor": "ancestors",
    "ancestors": "ancestors",
    "descendant": "descendants",
    "descendants": "descendants",
}


def get_code_relations(
    codes: Sequence[CodeRef | tuple[str, str]],
    engine: HierarchyEngine,
    *,
    direction: str,
    max_depth: int = 1,
    limit: int | None = None,
    include_retired: bool = False,
) -> list[CodeRelation]:
    """Return hierarchy relationships for one or many codes.

    ``include_retired=True`` includes retired/editorial-suppressed concepts
    as walk targets; the default walks active concepts only (QC-238).
    """
    normalized_direction = normalize_hierarchy_direction(direction)
    validate_walk_max_depth(max_depth)
    validate_walk_limit(limit)
    normalized = hierarchy_code_refs(codes, engine)
    return engine.get_code_relations(
        normalized,
        direction=normalized_direction,
        max_depth=max_depth,
        limit=limit,
        include_retired=include_retired,
    )


def validate_walk_max_depth(max_depth: int) -> None:
    """Refuse a ``max_depth`` a walk cannot use, by name.

    QC-051 (MEDIUM): pre-fix, a string ``max_depth='5'`` crashed with
    ``TypeError: '<' not supported between instances of 'str' and 'int'``
    in the engine. Sibling of EC-02 FIX-005. ``bool`` is excluded because
    ``isinstance(True, int)`` is True in Python. One definition for every
    walk entry point (EV5672-5: the MCP ancestor walk copied the rule and
    lost it).
    """
    if not isinstance(max_depth, int) or isinstance(max_depth, bool):
        raise TypeError(f"max_depth must be an integer, got {type(max_depth).__name__}")
    if max_depth < 1:
        raise ValueError("max_depth must be at least 1")


def validate_walk_limit(limit: int | None) -> None:
    """Refuse a row ``limit`` a walk cannot use, by name.

    QC-053 (LOW): pre-fix, ``limit=-1`` propagated to the SQL LIMIT clause
    and raised ``duckdb.BinderException: LIMIT/OFFSET cannot be negative``.
    Surface as a clean ValueError at the service boundary.
    """
    if limit is None:
        return
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise TypeError(f"limit must be an integer or None, got {type(limit).__name__}")
    if limit < 0:
        raise ValueError("limit must be non-negative")


def hierarchy_code_refs(
    codes: Sequence[CodeRef | tuple[str, str]],
    engine: HierarchyEngine,
) -> list[CodeRef]:
    """The codes a hierarchy walk uses, in input order.

    EV1507-1 (MEDIUM): the two canonical guards every other (source, code)
    service applies (QC-422/414/431). An empty or URI-form source, or an
    empty code, is a caller error, not an empty walk.

    EV5647-3: an NDC is not a concept of any hierarchy — its lookup answer
    is the RxNorm concept (services.lookup, mapping and patient_friendly all
    go through effective_code_refs). Walk that concept, as they do; before
    this an NDC answered [] here. Only NDC inputs need the translation, so
    other inputs never touch the resolver. Every consumer that keys results
    back to the input codes (the cut-at-depth check,
    ``seeds_with_ancestors_beyond``) must read the seeds through here too,
    or it looks up a code the walk never used.
    """
    normalized = [
        item if isinstance(item, CodeRef) else CodeRef.from_pair(item)
        for item in codes
    ]
    for ref in normalized:
        validate_source_sab(ref.source)
        validate_code_nonempty(str(ref.code))
    ndc_positions = [i for i, ref in enumerate(normalized) if ref.source == "NDC"]
    if ndc_positions:
        effective, _resolutions = effective_code_refs(
            [normalized[i] for i in ndc_positions],
            engine=engine,
        )
        for position, ref in zip(ndc_positions, effective, strict=True):
            normalized[position] = ref
    return normalized


def get_parents(
    codes: Sequence[CodeRef | tuple[str, str]],
    engine: HierarchyEngine,
    *,
    include_retired: bool = False,
) -> list[CodeRelation]:
    """Return direct parent relationships.

    ``include_retired=True`` includes retired/editorial-suppressed concepts
    as walk targets (default active-only).
    """
    return get_code_relations(
        codes, engine=engine, direction="parents", max_depth=1,
        include_retired=include_retired,
    )


def get_children(
    codes: Sequence[CodeRef | tuple[str, str]],
    engine: HierarchyEngine,
    *,
    include_retired: bool = False,
) -> list[CodeRelation]:
    """Return direct child relationships.

    ``include_retired=True`` includes retired/editorial-suppressed concepts
    as walk targets (default active-only).
    """
    return get_code_relations(
        codes, engine=engine, direction="children", max_depth=1,
        include_retired=include_retired,
    )


def get_ancestors(
    codes: Sequence[CodeRef | tuple[str, str]],
    engine: HierarchyEngine,
    *,
    max_depth: int = 5,
    include_retired: bool = False,
) -> list[CodeRelation]:
    """Return ancestor relationships up to max_depth.

    ``include_retired=True`` includes retired/editorial-suppressed concepts
    as walk targets (default active-only).
    """
    return get_code_relations(
        codes, engine=engine, direction="ancestors", max_depth=max_depth,
        include_retired=include_retired,
    )


def seeds_with_ancestors_beyond(
    codes: Sequence[CodeRef | tuple[str, str]],
    relations: Sequence[CodeRelation],
    engine: HierarchyEngine,
    *,
    max_depth: int,
    include_retired: bool = False,
) -> list[CodeRef]:
    """Return the codes of ``codes`` whose ancestors were cut at ``max_depth``.

    ``get_ancestors`` stops at ``max_depth`` and returns a plain list, so a
    code deeper in the hierarchy loses ancestors without a marker
    (EV5640-3: 31 of the 33 ancestors of SNOMED 44054006 at the default depth
    of 5). Pass the seed codes and the relations the walk returned; the codes
    whose last level still has a parent the walk did not reach come back, in
    the order of ``relations``. One parent query, made only for a walk that
    reached ``max_depth``.

    A row ``limit`` applied to the walk is not examined here.

    ``codes`` are the codes the caller asked for, translated here the way
    the walk translates them (an NDC is walked as its RxNorm concept);
    a seed the walk translated comes back as it was asked for.
    """
    asked = [
        item if isinstance(item, CodeRef) else CodeRef.from_pair(item)
        for item in codes
    ]
    # CR-001: the walk reads its seeds through ``hierarchy_code_refs`` (an
    # NDC is walked as its RxNorm concept), so its rows are keyed by those
    # codes. Read the same translation here; every caller may pass the codes
    # it asked for. The codes that come back are those.
    seeds = hierarchy_code_refs(asked, engine)
    by_key = {(seed.source, seed.code): i for i, seed in reversed(list(enumerate(seeds)))}
    reached = [{seed.code} for seed in seeds]
    last_level: dict[int, list[CodeRef]] = {}
    for rel in relations:
        i = by_key[(rel.source.source, rel.source.code)]
        reached[i].add(rel.target.code)
        if rel.depth == max_depth:
            last_level.setdefault(i, []).append(rel.target)
    cut: list[CodeRef] = []
    for i, codes_at_depth in last_level.items():
        parents = get_parents(codes_at_depth, engine=engine, include_retired=include_retired)
        if any(parent.target.code not in reached[i] for parent in parents):
            cut.append(asked[i])
    return cut


def get_descendants(
    codes: Sequence[CodeRef | tuple[str, str]],
    engine: HierarchyEngine,
    *,
    max_depth: int = 5,
    limit: int | None = None,
    include_retired: bool = False,
) -> list[CodeRelation]:
    """Return descendant relationships up to max_depth.

    ``include_retired=True`` includes retired/editorial-suppressed concepts
    as walk targets (default active-only).
    """
    return get_code_relations(
        codes, engine=engine, direction="descendants", max_depth=max_depth,
        limit=limit, include_retired=include_retired,
    )


def get_descendants_bfs(
    seed: CodeRef,
    engine: HierarchyEngine,
    *,
    max_depth: int = 5,
    limit: int | None = None,
    stop_at: str | None = None,
    include_retired: bool = False,
) -> tuple[list[CodeRelation], bool]:
    """Layer-by-layer BFS over descendants using direct children queries.

    Each layer is one batched SQL query (children of all frontier codes via
    get_children, which is depth=1). Total queries = max_depth. Each node is
    visited exactly once via a visited set, so cost is O(nodes) not O(paths).

    This bypasses the recursive CTE in get_descendants, which uses path-string
    cycle prevention that enumerates every distinct path through the subtree
    and explodes for wide SNOMED subtrees (Diabetes Mellitus timed out at
    5+ minutes via the CTE; BFS does it in <1s).

    Args:
        seed: root code to walk from.
        engine: HierarchyEngine (typically LocalDuckDBEngine).
        max_depth: max levels to descend. Default 5.
        limit: optional cap on number of descendant relations returned. The
            walk stops as soon as the cap is hit (early-exit), so callers
            asking for 20 results don't pay for the full subtree.
        stop_at: optional target code. If set, the walk returns as soon as
            `stop_at` is reached (early-exit), with the matching relation
            included in results. Used by $subsumes to check "is B a descendant
            of A" without walking the entire A subtree.
        include_retired: include retired/editorial-suppressed concepts as walk
            targets (default active-only, per the QC-238 pruning).

    Returns (relations, depth_cap_hit) where depth_cap_hit is True if the
    BFS reached max_depth with more descendants beyond the cap (EV5639-3: the
    codes of the last level are asked for children once more, so a walk that
    ends on leaves is complete, not truncated). The flag is the DEPTH signal
    only: a walk that stopped at ``limit`` returns without one. Callers that
    need to know whether the limit cut the walk ask for one row more than
    they want and compare the row count (the caller's count signal); reading
    the flag for that left a capped walk silent (EV5639-1).

    Each returned relation's ``depth`` field carries the true BFS layer
    (QC-432: the child relations this walk composes from all report depth=1;
    consumers of the bounded MCP/FHIR descendant paths expect the depth of
    the descendant below the seed).
    """
    if max_depth < 1:
        return [], False
    visited: set[str] = {seed.code}
    frontier: list[str] = [seed.code]
    results: list[CodeRelation] = []
    depth_cap_hit = False
    found_target = False

    def unseen_children_exist(codes: list[str]) -> bool:
        return any(
            rel.target.code not in visited
            for rel in get_children(
                [CodeRef(source=seed.source, code=c) for c in codes],
                engine=engine, include_retired=include_retired,
            )
        )

    for _depth in range(max_depth):
        if not frontier:
            break
        if limit is not None and len(results) >= limit:
            break
        refs = [CodeRef(source=seed.source, code=c) for c in frontier]
        children = get_children(refs, engine=engine, include_retired=include_retired)
        new_frontier: list[str] = []
        seen_this_layer: set[str] = set()
        for rel in children:
            child_code = rel.target.code
            if child_code in visited or child_code in seen_this_layer:
                continue
            seen_this_layer.add(child_code)
            visited.add(child_code)
            results.append(replace(rel, depth=_depth + 1))
            new_frontier.append(child_code)
            if stop_at is not None and child_code == stop_at:
                found_target = True
                break
            if limit is not None and len(results) >= limit:
                break
        if found_target:
            break
        frontier = new_frontier
    else:
        # Loop completed without break: the depth cap was reached. It
        # truncated the walk only if a code of the last level has a child
        # the walk has not seen.
        if frontier and unseen_children_exist(frontier):
            depth_cap_hit = True
    return results, depth_cap_hit


def get_ancestors_bfs(
    seed: CodeRef,
    engine: HierarchyEngine,
    *,
    max_depth: int = 5,
    limit: int | None = None,
    stop_at: str | None = None,
    include_retired: bool = False,
) -> tuple[list[CodeRelation], bool]:
    """Layer-by-layer BFS over ancestors using direct parent queries.

    Upward mirror of ``get_descendants_bfs``: each layer is one batched SQL
    query (parents of all frontier codes via get_parents, depth=1). Each node
    is visited exactly once via a visited set, so cost is O(nodes) not
    O(paths). Like the descendant walk, this bypasses the recursive CTE in
    get_ancestors, whose path-string cycle prevention enumerates every
    distinct upward path and explodes for concepts with multiply-inherited
    ancestors (an ordinary SNOMED code's ancestor CTE walk OOMs at the 1 GiB
    balanced DuckDB limit while the true ancestor set is ~30 nodes —
    QC-281).

    Args:
        seed: code to walk upward from.
        engine: HierarchyEngine (typically LocalDuckDBEngine).
        max_depth: max levels to ascend. Default 5.
        limit: optional cap on number of ancestor relations returned
            (early-exit).
        stop_at: optional target code; the walk returns as soon as it is
            reached.
        include_retired: include retired/editorial-suppressed concepts as walk
            targets (default active-only, per the QC-238 pruning).

    Returns (relations, depth_cap_hit) where depth_cap_hit is True if the
    BFS reached max_depth with ancestors it has not seen (the same contract
    as ``get_descendants_bfs``: the DEPTH signal only; a walk that stopped at
    ``limit`` returns without one, and callers read the limit from the row
    count).
    """
    if max_depth < 1:
        return [], False
    visited: set[str] = {seed.code}
    frontier: list[str] = [seed.code]
    results: list[CodeRelation] = []
    depth_cap_hit = False
    found_target = False

    def unseen_parents_exist(codes: list[str]) -> bool:
        return any(
            rel.target.code not in visited
            for rel in get_parents(
                [CodeRef(source=seed.source, code=c) for c in codes],
                engine=engine, include_retired=include_retired,
            )
        )

    for _depth in range(max_depth):
        if not frontier:
            break
        if limit is not None and len(results) >= limit:
            break
        refs = [CodeRef(source=seed.source, code=c) for c in frontier]
        parents = get_parents(refs, engine=engine, include_retired=include_retired)
        new_frontier: list[str] = []
        seen_this_layer: set[str] = set()
        for rel in parents:
            parent_code = rel.target.code
            if parent_code in visited or parent_code in seen_this_layer:
                continue
            seen_this_layer.add(parent_code)
            visited.add(parent_code)
            # EV5672-3 (LOW): the layer of this ancestor, as the downward
            # walk reports it (QC-432); get_parents rows all say depth 1.
            results.append(replace(rel, depth=_depth + 1))
            new_frontier.append(parent_code)
            if stop_at is not None and parent_code == stop_at:
                found_target = True
                break
            if limit is not None and len(results) >= limit:
                break
        if found_target:
            break
        frontier = new_frontier
    else:
        # Loop completed without break: the depth cap was reached. It
        # truncated the walk only if a code of the last level has a parent
        # the walk has not seen.
        if frontier and unseen_parents_exist(frontier):
            depth_cap_hit = True
    return results, depth_cap_hit


def is_descendant(
    ancestor: CodeRef,
    candidate: CodeRef,
    engine: HierarchyEngine,
    *,
    max_depth: int = 20,
) -> bool:
    """Return True if `candidate` is a descendant of `ancestor` (within max_depth).

    Answered by walking UP from `candidate` with stop_at=ancestor.code for
    early exit (EV5640-1): the ancestors of a code are a few dozen at most.
    The earlier downward walk with stop_at explored the whole subtree of
    `ancestor` to the depth cap whenever the answer was no — for a top-level
    SNOMED code that is hundreds of thousands of codes (6-70 s on the single
    database lane of the FHIR server, every other engine request waiting).
    """
    if ancestor.code == candidate.code or ancestor.source != candidate.source:
        return False
    relations, _ = get_ancestors_bfs(
        candidate,
        engine=engine,
        max_depth=max_depth,
        stop_at=ancestor.code,
    )
    return any(r.target.code == ancestor.code for r in relations)


def normalize_hierarchy_direction(direction: str) -> HierarchyDirection:
    """Normalize hierarchy direction aliases."""
    # QC-048 (MEDIUM): pre-fix, called ``direction.strip().lower()`` without
    # an isinstance check; ``None`` crashed with ``AttributeError: 'NoneType'
    # object has no attribute 'strip'`` and ``int`` crashed with ``'int'
    # object has no attribute 'strip'``. Per GLOBAL_RULES.md "Silent
    # Fallbacks" — programming bugs MUST propagate as typed errors.
    if not isinstance(direction, str):
        raise TypeError(
            f"direction must be a string, got {type(direction).__name__}"
        )
    normalized = _DIRECTION_ALIASES.get(direction.strip().lower())
    if normalized is None:
        raise ValueError(
            "direction must be one of parents, children, ancestors, or descendants"
        )
    return cast(HierarchyDirection, normalized)
