---
title: Hierarchy Traversal
---

# Hierarchy Traversal

Walk parent/child/ancestor/descendant relationships within a code system.

## Quick example

```python
import medterm4ds as mt

terms = mt.connect("/path/to/umls.duckdb")

# Direct parents
parents = terms.parents("SNOMEDCT_US", "44054006")

# All ancestors (multi-level)
ancestors = terms.ancestors("SNOMEDCT_US", "44054006", max_depth=5)

# Direct children
children = terms.children("SNOMEDCT_US", "73211009")

# All descendants
descendants = terms.descendants("SNOMEDCT_US", "73211009", max_depth=5)
```

## Directions

| Direction | Description | Depth |
|---|---|---|
| `parents` | Direct parent codes | 1 level |
| `children` | Direct child codes | 1 level |
| `ancestors` | All ancestors up the hierarchy | Configurable (`max_depth`) |
| `descendants` | All descendants down the hierarchy | Configurable (`max_depth`) |

## How it works

medterm4ds walks the source-native hierarchy:
- **SNOMED CT**: `isa` relationships
- **ICD-10-CM/PCS**: `PAR`/`CHD` (parent/child)
- **LOINC**: multi-axial hierarchy
- **RxNorm**: `has_ingredient`, `has_part`, `consists_of` (via TTY topology)
- **ICD-10 (WHO) and ICD-9-CM**: `PAR`/`CHD` rows (since 0.0.18; the prepared
  `mt4ds.walk_edges` tables hold them once `medterm4ds data prepare-derived`
  has been re-run, and `$subsumes` is advertised for them)

The engine uses prepared `mt4ds.walk_edges` tables for fast traversal when available, falling back to recursive CTEs on raw `mrrel` for unprepared databases.

Since 0.0.18 the recursive CTE keeps one row per concept and depth (`UNION`
over path-free rows), so a multiply-inherited relative is walked once; an
ordinary SNOMED CT code's ancestors at depth 40 answer in under a second.
FHIR `$subsumes` and `$expand?fhir_vs=isa` use a layer-by-layer BFS that visits each node once (O(nodes) not O(paths)) — `$subsumes` on Diabetes Mellitus (was timing out at 60s+) now returns in ~750ms.

## Cycle detection

The recursive CTE stops at its depth cap on a cycle (no path column), and
the BFS path keeps a visited set. Safe on any hierarchy structure.

`limit` on `hierarchy` / `descendants` is a total over the request: with
several sources, N rows altogether, ordered as the walk returns them (since
0.0.18; it was N per source).

## FHIR $subsumes

The FHIR R4 terminology server exposes hierarchy relationships via `$subsumes`:

```bash
curl "http://127.0.0.1:8001/fhir/CodeSystem/\$subsumes?system=http://snomed.info/sct&codeA=73211009&codeB=44054006"
# → outcome: subsumes
```

Outcomes: `equivalent`, `subsumes`, `subsumed-by`, `not-subsumed`. The walk
uses BFS with early-exit (`stop_at=candidate`) so the typical 1-hop case is
a single SQL query.
