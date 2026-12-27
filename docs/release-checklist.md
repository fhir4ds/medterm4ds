# medterm4ds Release Checklist

Use this checklist before publishing `medterm4ds` releases. Current as of
v0.0.18 (2026-12-27). The legacy `/mnt/d/medterm` parity comparison and its
scripts were removed in the Tier C refactor (2026-06-26); the fhir4px
regression suite (`tests/regression/`, gated by the `realdb` marker) is the
real-data quality gate.

## Version

- Confirm `pyproject.toml` has the intended version.
- Confirm `src/medterm4ds/__init__.py` `__version__` matches (servers and the
  FHIR CapabilityStatement are single-sourced from it).
- Confirm `hatch version` prints the same version.
- Regenerate `uv.lock` (`uv lock`) and commit it with the bump — the lock's
  own `medterm4ds` entry goes stale otherwise and `uv lock --check` fails on
  fresh clones (QA-006).
- Grep the repo for leftover old-version literals — tests and the website
  hero badge have both shipped stale this way (QA-002, and the v0.0.3 badge):
  `grep -rn "<old-version>" src tests web/website/src`.
- Update `CHANGELOG.md`: `[Unreleased]` → `[x.y.z] - YYYY-MM-DD`, fresh empty
  `[Unreleased]` on top.
- Confirm package metadata reports `License-Expression: GPL-3.0-only`.

## Local Quality Gates

```bash
make verify            # lint + test + compile
make fhir-conformance  # FHIR R4 conformance suite (~8 min)
cd web/website && npm run typecheck && npm run build
```

Known failures that do NOT block a release (verify it is the same test, then
note it in the release summary):

- `tests/test_fhir_api.py::test_pinned_but_absent_503` — pre-existing red;
  deselect it. The 0.0.18 gate at `48c39e9` ran everything else green (11166 passed,
  165 skipped), including the two sets once listed here (the 4
  `rest.0.url` pydantic failures and the 3 `TestFindTerms` GLiNER failures).

A full gate needs about 30 GB of free disk: the live release-download
conformance tests write 4–5 GB each under the pytest tmp root. Check
`df -h /` first.

Release-engineer validation run (standard suite, both FHIR conformance trees
excluded):

```bash
.venv/bin/python -m pytest tests/ \
  --ignore=tests/test_fhir_conformance.py --ignore=tests/fhir_conformance \
  --tb=line -q
```

Real-data gate (licensed environment only): the `realdb`-marker regression
suite in `tests/regression/` runs against `umls_current.duckdb` (~12 min).

## Production Database Rebuild

**Required whenever the prepared schema version changes** (v0.0.2 bumps it
0.8 → 0.9). Servers refuse prepared patient-friendly lookups on a version
mismatch (HTTP 501 with remediation text) — loud by design.

```bash
medterm4ds data prepare-derived --db data/umls_current.duckdb
medterm4ds data verify --db data/umls_current.duckdb   # no version mismatch
```

Also required for 0.0.18 on a database prepared with an earlier release,
although the schema version did not move (0.10): the rebuild adds the
`walk_edges` tables for ICD-10 (WHO) and ICD-9-CM, stamps
`terminology_release` in the manifest (without it the enrichment
`terminology_snapshot` answers `unverified`), and keeps `optimize` on those
two vocabularies from walking the raw table (minutes per call). Say so in
the release notes.

Acceptance checks: `mt4ds.walk_edges` source coverage grows (RXNORM ~238 K
isa edges, MSH ~15 K, LNC `class_of` +~284 K), CPT 87143 displays the PT,
prepared patient-friendly latency returns to the ~1 s prepared path.

## Package Checks

- Inspect `dist/medterm4ds-*.whl`.
- Confirm `medterm4ds/client.py` is included.
- Confirm `notebooks/` is included in the sdist.
- Confirm generated website files, `node_modules`, and local DuckDB data are
  not included.
- Re-run the standard validation suite from a fresh wheel install before
  publishing.

## Documentation Checks

- CHANGELOG covers every breaking/behavior change with its workaround.
- Website API reference signatures match current defaults (e.g. remote
  `timeout=300.0`, `cache_indexes=False`).
- README Makefile target list matches the `Makefile`.
- Known issues carried into the release are documented in the CHANGELOG.

## Publish

```bash
make publish-test
```

Install from TestPyPI in a clean environment and rerun a small notebook smoke
before publishing to PyPI.

```bash
make publish
```
