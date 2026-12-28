---
title: MCP Server
---

The MCP server exposes compact terminology tools for agents.

```bash
export MEDTERM4DS_DB=/mnt/d/medterm4ds/data/umls_current.duckdb
python -m medterm4ds.apps.mcp
```

MCP tools are wrappers over the same services used by Python and CLI:

- lookup
- patient-friendly names
- mapping
- hierarchy
- discovery
- NDC/RxNorm resolution
- optimize
- domain wrappers for diagnosis, lab, drug, procedure, vaccine, and HCPCS workflows

Prefer `output_format: "table"` or `output_format: "tree"` for compact responses.

## `optimize`

`optimize` takes the rule format in `rule_format`: `compact` (the default;
include rules with exclude rules where a subtree is partly covered) or `flat`
(one include per covered code). `output_format="compact"` or
`output_format="flat"` is accepted as an alias of `rule_format` — the spelling
the Python `optimize_codes` and the CLI use — and applies only when
`rule_format` is not passed. Passing two different rule formats in one call
(`output_format="flat"`, `rule_format="compact"`) is refused with a
`ValueError` before any query runs. `output_format="table"` / `"tree"` keeps
its render meaning. On the same tool, `include_codes: true` adds each rule's
`covered_codes` and `excluded_codes` to the result.
