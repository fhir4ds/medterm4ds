---
title: Code Resolution
---

# Code Resolution

Resolve active, historical, obsolete, and NDC inputs to their current canonical codes.

## Quick example

```python
import medterm4ds as mt

terms = mt.connect("/path/to/umls.duckdb")

# Active code
result = terms.resolve("ICD10CM", "E11")
print(result.status)      # "active"
print(result.resolved.code)  # "E11"

# NDC (drug package code): any common NDC format, answered with its RxNorm code
result = terms.resolve("NDC", "00002-6885-30")
print(result.status)            # "ndc_resolved"
print(result.resolved.source)   # "RXNORM"
print(result.resolved.code)     # "2588561"

# A retired code that another code replaced (LOINC 1009-0 was mapped to 1007-4)
result = terms.resolve("LNC", "1009-0")
print(result.status)                    # "replaced"
print(result.resolved.code)             # "1007-4"
print(result.replacement_relationship)  # "mapped_to"

# A retired code with no known replacement keeps its own record
result = terms.resolve("RXNORM", "128793")   # Vicodin
print(result.status)                         # "historical"
```

Outputs above were measured on the UMLS 2026AA database.

## Resolution statuses

| Status | Meaning |
|---|---|
| `active` | Code is current and valid |
| `ndc_resolved` | An NDC that RxNorm lists, answered with its RxNorm code |
| `historical` | The code is retired or suppressed and no single replacement is known; it resolves to its own record |
| `replaced` | The code was superseded and one replacement is known: `resolved` is that replacement |
| `ambiguous` | More than one replacement is known; `candidates` lists them and nothing is resolved |
| `not_found` | Code does not exist in the source |

## Resolve modes

`terms.resolve(..., resolve_mode=...)` takes one of three modes:

| Mode | Meaning |
|---|---|
| `historical` (default) | The full row of every code: `active`, `replaced`, `ambiguous`, `historical` or `not_found` |
| `resolve_current` | The same rows; `resolved` carries the current code |
| `active_only` | No replacement search: an active code answers `active`, every other code `not_found`; an NDC input is still translated to its RxNorm concept |

Since 0.0.18, `active_only` answers the same whether a code is resolved alone
or in a batch that holds an NDC: a same-source obsolete code is `not_found`
(it could come back `replaced` or `historical`). An active row also carries
the atom types `input_tty` and `resolved_tty` of the input and of the atom
that answered.

## NDC resolution

NDC (National Drug Code) inputs are resolved to RxNorm codes through the NDC
attributes RxNorm carries in `MRSAT`. The resolver:
1. Normalizes the NDC format (11-digit, hyphenated 5-4-2 or 4-4-2, etc.)
2. Looks the normalized value up in `mrsat` (`SAB = 'RXNORM'`, `ATN = 'NDC'`)
3. Returns the corresponding RxNorm code

Only NDCs that RxNorm lists resolve; any other NDC answers `not_found`
(`match_type = "invalid_ndc"` when it is not a well-formed NDC).

Resolution output identifies the original NDC, the normalized NDC11, the RxNorm
target code, the status, and the resolution route.

NDC handling matters for historical medication data. Some NDCs are obsolete,
package-specific, or reused across source releases, so downstream drug analysis
should preserve both the resolved RxCUI and the original NDC.

## Working with retired codes

Historical data often contains retired or suppressed codes. Resolution can
return active exact matches, historical exact matches, replacement targets,
ambiguous replacements, missing codes, and NDC-to-RxCUI resolutions.

```python
row = terms.resolve("RXNORM", "1190798")
row.to_dict()
```

Preserve the original code in downstream outputs. Replacement targets are
useful, but they are not always clinically equivalent.

## Provenance

Every resolution carries `matched_via` provenance — the exact steps the resolver took, including match type and depth. Useful for audit trails and debugging.

```python
print(terms.resolve("LNC", "1009-0").matched_via.to_dict())
# → {"strategy": "historical_replacement", "steps": [...]}
```
