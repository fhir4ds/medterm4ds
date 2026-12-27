"""Cross-source mapping via same-CUI atoms and target-hierarchy walks."""


from __future__ import annotations

from collections.abc import Sequence

from medterm4ds.core.models import CodeMapping, CodeRef
from medterm4ds.engines.duckdb import mappings as _mappings
from medterm4ds.engines.duckdb._engine_base import *  # noqa: F401,F403


class _MappingOps:
    """Cross-source mapping via same-CUI atoms and target-hierarchy walks.

    Mixin for LocalDuckDBEngine — methods share state via ``self`` (``self.con``,
    ``self.cache_prepared``, ``self.query_chunk_size``, etc.). Not intended to be
    instantiated on its own.
    """

    def require_target_sources_present(self, target_sources: Sequence[str]) -> None:
        """Raise ValueError unless at least one target source is in this database.

        QC-414 (MEDIUM): an unknown-SAB target (e.g. 'BOGUS') previously
        returned [] — indistinguishable from 'code has no mapping' — while
        the input 'sources' side rejects the same value. Reject only when
        NO requested target exists in any mapping-relevant table: candidate
        lists (FHIR $translate all-targets, smart cross-reference defaults)
        legitimately over-include sources a given database may not carry.

        ``get_code_mappings`` applies this rule, and a caller that creates
        artifacts before mapping (the CLI bulk commands, EV5669-3) applies
        the same method first, so the rule has one definition.
        """
        target_sources = _dedupe(target_sources)
        known = self._known_mapping_sources()
        if known is not None and not any(t in known for t in target_sources):
            raise ValueError(
                "target source(s) not found in this database: "
                + ", ".join(repr(t) for t in target_sources)
            )

    def _known_mapping_sources(self) -> set[str] | None:
        """Sources present in any mapping-relevant table (QC-414).

        Cached per engine instance. Returns None when no mapping-relevant
        table exists (nothing to validate against — the mapping itself will
        fail or return [] exactly as before this guard existed).
        """
        cached = getattr(self, "_known_mapping_sources_cache", None)
        if cached is not None:
            return cached
        import duckdb as _duckdb

        known: set[str] = set()
        probes = [
            ("best_atoms", "source"),
            ("same_cui_edges", "source"),
            ("same_cui_edges", "target_source"),
            ("crosswalk_edges", "source"),
            ("crosswalk_edges", "target_source"),
            ("walk_edges", "source"),
            ("walk_edges", "target_source"),
            ("mrconso", "SAB"),
        ]
        for table, column in probes:
            if not self._table_exists(table):
                continue
            try:
                rows = self.con.execute(
                    f'SELECT DISTINCT "{column}" FROM {table}'
                ).fetchall()
            except _duckdb.CatalogException:
                # Column absent on older schemas (e.g. walk_edges without a
                # target_source) — that table simply contributes nothing.
                continue
            known.update(row[0] for row in rows if row[0])
        result = known or None
        self._known_mapping_sources_cache = result
        return result

    def get_code_mappings(
        self,
        codes: Sequence[CodeRef],
        *,
        target_sources: Sequence[str],
        max_results_per_code: int = 50,
        max_depth: int = 0,
        include_target_ancestors: bool = False,
        include_target_descendants: bool = False,
    ) -> list[CodeMapping]:
        """Return same-CUI active target mappings for input codes."""
        if not codes:
            return []
        if not target_sources:
            raise ValueError("target_sources must not be empty")
        if max_results_per_code < 1:
            raise ValueError("max_results_per_code must be at least 1")
        if max_depth < 0:
            raise ValueError("max_depth must be non-negative")

        ordered = [CodeRef(source=code.source, code=code.code) for code in codes]
        self.require_target_sources_present(target_sources)
        target_sources = _dedupe(target_sources)
        if (
            not include_target_ancestors
            and not include_target_descendants
            and (
                self._table_exists("crosswalk_edges")
                or self._table_exists("same_cui_edges")
            )
            and self._table_exists("best_atoms")
            and (max_depth == 0 or self._table_exists("walk_edges"))
        ):
            from medterm4ds.services.crosswalk_prepared import get_crosswalk_mappings

            unique_ordered: list[CodeRef] = []
            seen_refs: set[tuple[str, str]] = set()
            for ref in ordered:
                key = (ref.source, ref.code)
                if key not in seen_refs:
                    seen_refs.add(key)
                    unique_ordered.append(ref)
            prepared_mappings = get_crosswalk_mappings(
                unique_ordered,
                self.con,
                target_sources=target_sources,
                max_depth=max_depth,
            )
            prepared_rows = [
                (index, mapping)
                for index, ref in enumerate(ordered)
                for mapping in prepared_mappings
                if mapping.source.source == ref.source and mapping.source.code == ref.code
            ]
            prepared_rows = self._filter_snomed_top_level_mappings(prepared_rows)
            return _cap_mappings_per_input(prepared_rows, max_results_per_code)

        grouped: dict[str, list[tuple[int, str]]] = defaultdict(list)
        for ordinal, ref in enumerate(ordered):
            grouped[ref.source].append((ordinal, ref.code))

        rows: list[tuple[int, CodeMapping]] = []
        for source, source_codes in grouped.items():
            for chunk in _chunks(source_codes, self.query_chunk_size):
                rows.extend(
                    self._get_source_code_mappings(
                        source,
                        chunk,
                        target_sources=target_sources,
                        max_results_per_code=max_results_per_code,
                    )
                )
                if max_depth > 0:
                    rows.extend(
                        self._get_source_ancestor_mappings(
                            source,
                            chunk,
                            target_sources=target_sources,
                            max_results_per_code=max_results_per_code,
                            max_depth=max_depth,
                        )
                    )
                    if include_target_ancestors:
                        for target_source in target_sources:
                            rows.extend(
                                self._get_target_hierarchy_mappings(
                                    source,
                                    chunk,
                                    target_sources=[target_source],
                                    max_results_per_code=max_results_per_code,
                                    max_depth=max_depth,
                                    upward=True,
                                )
                            )
                    if include_target_descendants:
                        for target_source in target_sources:
                            rows.extend(
                                self._get_target_hierarchy_mappings(
                                    source,
                                    chunk,
                                    target_sources=[target_source],
                                    max_results_per_code=max_results_per_code,
                                    max_depth=max_depth,
                                    upward=False,
                                )
                            )
        rows = self._filter_snomed_top_level_mappings(rows)
        return [
            mapping
            for _ordinal, mapping in sorted(
                rows,
                key=lambda item: (
                    item[0],
                    item[1].match_depth,
                    item[1].match_type,
                    item[1].target.source,
                    item[1].target.code,
                    item[1].target_aui or "",
                ),
            )
        ]



    def _filter_snomed_top_level_mappings(self, rows):
        return _mappings._filter_snomed_top_level_mappings(self, rows=rows)




    def _related_code_map(
        self,
        source: str,
        codes: Sequence[str],
        *,
        relationship: str,
        upward: bool,
        max_depth: int,
        warn_truncated: bool = False,
    ) -> dict[str, set[str]]:
        if not codes:
            return {}
        output = {str(code): set() for code in codes}
        frontier = {str(code): {str(code)} for code in codes}
        seen = {str(code): {str(code)} for code in codes}
        for _depth in range(max_depth):
            frontier_codes = sorted({code for values in frontier.values() for code in values})
            if not frontier_codes:
                break
            direct = self._direct_related_code_map(
                source,
                frontier_codes,
                relationship=relationship,
                upward=upward,
            )
            next_frontier = {origin: set() for origin in frontier}
            for origin, current_codes in frontier.items():
                for current in current_codes:
                    for target in direct.get(current, set()):
                        if target in seen[origin]:
                            continue
                        seen[origin].add(target)
                        output[origin].add(target)
                        next_frontier[origin].add(target)
            frontier = {origin: values for origin, values in next_frontier.items() if values}
        # QC-208/QC-214 (HIGH): a non-empty frontier at depth exhaustion means
        # relations beyond max_depth may exist but were not explored. Opt-in
        # (default False) so bounded callers like parents/children (which use
        # max_depth=1 by design) stay silent; optimize enables it so deep
        # hierarchies surface under-coverage instead of silently truncating.
        if frontier and warn_truncated:
            pending = len({code for values in frontier.values() for code in values})
            logger.warning(
                "%s hierarchy traversal from %d code(s) stopped at max_depth=%d "
                "with %d relation(s) on the unexplored frontier; deeper "
                "relations may be missing from this result",
                source,
                len(output),
                max_depth,
                pending,
            )
        return output



    def _direct_related_code_map(
        self,
        source: str,
        codes: Sequence[str],
        *,
        relationship: str,
        upward: bool,
    ) -> dict[str, set[str]]:
        if not codes:
            return {}
        # EV5687-5 (MEDIUM): the per-source gate of the hierarchy walk
        # (QC-402, EV5672-1). A table-existence check alone sent every
        # source to ``walk_edges``, and a source the table holds no row of
        # (ICD10, ICD9CM on a database prepared before EV5672-1) came back
        # with no edge: optimize answered one rule per code, reduction 0,
        # where the hierarchy walk falls back to raw mrrel and answers the
        # parents.
        if _is_isa_relationship(relationship) and (
            self._table_exists("walk_edges") and self._walk_edges_cover_source(source)
        ):
            output = {str(code): set() for code in codes}
            for chunk in _chunks([str(code) for code in codes], self.query_chunk_size):
                code_placeholders = ",".join(["?"] * len(chunk))
                if upward:
                    source_code_sql = "from_code"
                    target_code_sql = "to_code"
                    filter_code_sql = "from_code"
                else:
                    source_code_sql = "to_code"
                    target_code_sql = "from_code"
                    filter_code_sql = "to_code"
                rows = self.con.execute(
                    f"""
                    SELECT DISTINCT {source_code_sql} AS source_code,
                           {target_code_sql} AS target_code
                    FROM mt4ds.walk_edges
                    WHERE source = ?
                      AND direction = 'parent'
                      AND {filter_code_sql} IN ({code_placeholders})
                    """,
                    [source, *chunk],
                ).fetchall()
                # EV5687-1 (MEDIUM): ``walk_edges`` carries every edge,
                # retired concepts included (the hierarchy walk prunes them
                # when it reads the table, EV5673-1). An unpruned read made
                # the optimizer count retired concepts as covered leaves, as
                # excluded codes and as rule candidates, so its rules
                # disagreed with the is-a expansion of the same code. Judge
                # active-ness by CODE, as the hierarchy walk does, whenever
                # ``best_atoms`` is there to judge it (its gate, QC-402).
                # The active codes are read once per source and held beside
                # the table-existence cache: a per-chunk join against
                # ``best_atoms`` (a correlated EXISTS, a CTE, a temp table)
                # tripled the walk's time on one thread.
                active = self._active_codes(source)
                for source_code, target_code in rows:
                    code_a = str(source_code)
                    code_b = str(target_code)
                    if active is not None and (code_a not in active or code_b not in active):
                        continue
                    output[code_a].add(code_b)
            return output

        if _is_isa_relationship(relationship):
            # EV5687-A1 / CR6-001: this is the raw mrrel fallback the QC-402
            # gate chose. On a database prepared before EV5672-1 it is every
            # ICD10 / ICD9CM is-a request, and the optimize walk over the raw
            # table costs minutes where walk_edges costs under a second
            # (EV5687-A1: 161 s for three ICD10 codes, 592 s for one chapter
            # node). The answer is right; the cost is not bounded on any
            # surface, so the operator is told which source and what to run
            # (once per source; the walk calls here several times a request).
            if source not in self._optimize_raw_fallback_warned:
                self._optimize_raw_fallback_warned.add(source)
                logger.warning(
                    "optimize: source %r has no rows in mt4ds.walk_edges — the "
                    "is-a walk reads the raw mrrel table for this call; on ICD10 "
                    "and ICD9CM that can take minutes per call. Run "
                    "`medterm4ds data prepare-derived --db <db>` to build the "
                    "walk table for this source.",
                    source,
                )
            source_join, source_target = _source_hierarchy_join_sql(
                source,
                "c.AUI",
                upward=upward,
            )
            rel_filter_sql = ""
            rel_params: list[str] = []
        else:
            rel_values = _relationship_values(relationship)
            rel_placeholders = ",".join(["?"] * len(rel_values))
            source_join = "r.AUI1 = c.AUI" if upward else "r.AUI2 = c.AUI"
            source_target = "r.AUI2" if upward else "r.AUI1"
            rel_filter_sql = f"AND (r.RELA IN ({rel_placeholders}) OR r.REL IN ({rel_placeholders}))"
            rel_params = [*rel_values, *rel_values]
        output = {str(code): set() for code in codes}
        for chunk in _chunks([str(code) for code in codes], self.query_chunk_size):
            code_placeholders = ",".join(["?"] * len(chunk))
            rows = self.con.execute(
                f"""
                SELECT DISTINCT c.CODE AS source_code, t.CODE AS target_code
                FROM mrconso c
                JOIN mrrel r ON {source_join}
                JOIN mrconso t ON t.AUI = {source_target}
                WHERE c.SAB = ?
                  AND c.SUPPRESS = 'N'
                  AND c.CODE IN ({code_placeholders})
                  AND t.SAB = ?
                  AND t.SUPPRESS = 'N'
                  {rel_filter_sql}
                """,
                [
                    source,
                    *chunk,
                    source,
                    *rel_params,
                ],
            ).fetchall()
            for source_code, target_code in rows:
                output.setdefault(str(source_code), set()).add(str(target_code))
        return output



    def _active_codes(self, source: str) -> frozenset[str] | None:
        """Codes of ``source`` that have an active atom, or None unjudged.

        ``mt4ds.best_atoms.is_active`` is the hierarchy walk's rule (an edge
        or a code is active when ANY of the code's atoms is active). None
        when the table is absent: a database that cannot judge activity
        keeps every edge (the hierarchy walk's own gate, QC-402). The set
        lives as long as the table-existence cache and is cleared with it.
        """
        if not self._table_exists("best_atoms"):
            return None
        cached = self._active_codes_cache.get(source)
        if cached is None:
            rows = self.con.execute(
                "SELECT DISTINCT code FROM mt4ds.best_atoms "
                "WHERE source = ? AND is_active = true",
                [source],
            ).fetchall()
            cached = frozenset(str(row[0]) for row in rows)
            self._active_codes_cache[source] = cached
        return cached


    def _get_source_code_mappings(self, source, code_ordinals, *, target_sources, max_results_per_code):
        return _mappings._get_source_code_mappings(self, source=source, code_ordinals=code_ordinals, target_sources=target_sources, max_results_per_code=max_results_per_code)




    def _get_source_code_mappings_prepared(self, source, code_ordinals, *, target_sources, max_results_per_code):
        return _mappings._get_source_code_mappings_prepared(self, source=source, code_ordinals=code_ordinals, target_sources=target_sources, max_results_per_code=max_results_per_code)




    def _get_source_ancestor_mappings(self, source, code_ordinals, *, target_sources, max_results_per_code, max_depth):
        return _mappings._get_source_ancestor_mappings(self, source=source, code_ordinals=code_ordinals, target_sources=target_sources, max_results_per_code=max_results_per_code, max_depth=max_depth)




    def _get_source_ancestor_mappings_prepared(self, source, code_ordinals, *, target_sources, max_results_per_code, max_depth):
        return _mappings._get_source_ancestor_mappings_prepared(self, source=source, code_ordinals=code_ordinals, target_sources=target_sources, max_results_per_code=max_results_per_code, max_depth=max_depth)




    def _get_target_hierarchy_mappings(self, source, code_ordinals, *, target_sources, max_results_per_code, max_depth, upward):
        return _mappings._get_target_hierarchy_mappings(self, source=source, code_ordinals=code_ordinals, target_sources=target_sources, max_results_per_code=max_results_per_code, max_depth=max_depth, upward=upward)




    def _get_target_hierarchy_mappings_prepared(self, source, code_ordinals, *, target_sources, max_results_per_code, max_depth, upward):
        return _mappings._get_target_hierarchy_mappings_prepared(self, source=source, code_ordinals=code_ordinals, target_sources=target_sources, max_results_per_code=max_results_per_code, max_depth=max_depth, upward=upward)


