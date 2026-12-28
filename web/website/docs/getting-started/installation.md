---
title: Installation
---

medterm4ds is a Python package for medical terminology lookup, mapping, hierarchy traversal, intelligent text search, and clinical text extraction.

## Install

```bash
# Core: lookup, mapping, hierarchy, patient-friendly names
pip install medterm4ds

# With DuckDB engine (required for local DB workflows)
pip install "medterm4ds[duckdb]"

# With the FHIR R4 terminology server
pip install "medterm4ds[fhir]"

# With intelligent search (BM25 + SapBERT): mt.search(), CLI search, $search
pip install "medterm4ds[search]"

# With text extraction (NER + clinical NLP)
pip install "medterm4ds[extraction]"

# Everything
pip install "medterm4ds[all]"
```

## What each extra gives you

| Extra | Capabilities unlocked | Key dependencies |
|---|---|---|
| (none) | Core engine, CLI, MCP (basic) | duckdb |
| `[search]` | Intelligent search (BM25 + SapBERT): `mt.search()`, CLI `search`, FHIR `$search` | torch (`>=2.0.0,<2.14`), transformers, faiss-cpu |
| `[fhir]` | FHIR R4 terminology server (`$search` needs `[search]` too) | fastapi, uvicorn, fhir.resources |
| `[extraction]` | `mt.extract()` (NER + ConText) | gliner, medspacy, transformers |
| `[api]` | REST API server | fastapi, uvicorn |
| `[mcp]` | MCP server (37+ tools) | fastmcp |
| `[dataframe]` | pandas/polars helpers | pandas, polars |

Dependency ranges: `duckdb>=0.9.0,<2.0.2` (the suite runs on 1.5.6 and 2.0.1,
the versions fhir4ds tests), and `torch>=2.0.0,<2.14` in the `search`, `all`
and `dev` extras: torch 2.14 removes `torch.jit.script`, which the GLiNER
model load path uses.

## Connecting to UMLS data

```python
import medterm4ds as mt

# Local DuckDB (requires UMLS DuckDB — see data setup guide)
terms = mt.connect("/path/to/umls.duckdb")
```

The DuckDB must contain UMLS Metathesaurus tables (`mrconso`, `mrrel`, `mrsat`). See [Data Setup](data-setup.md) for building one from UMLS RRF files.

## Development install

```bash
git clone https://github.com/fhir4ds/medterm4ds.git
cd medterm4ds
pip install -e ".[dev]"
```
