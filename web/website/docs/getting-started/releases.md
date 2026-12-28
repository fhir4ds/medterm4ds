---
title: Releases
---

This page tracks Medical Terminology for Data Science package releases.

## 0.0.18

A terminology-enrichment and contract release with three breaking changes
(`expansion.parameter`, the patient-friendly engine signature, and
`hierarchy(limit=N)` as a total). A database prepared before this release
should run `medterm4ds data prepare-derived --db <db>`: it adds the walk
tables for ICD-10 (WHO) and ICD-9-CM, stamps the terminology release, and
keeps `optimize` on those two vocabularies from taking minutes per call.

- **Terminology enrichment (Python API)**: `enrich_codes` validates and
  normalizes a batch of codings against the engine's snapshot and answers
  one outcome per coding (`auto_enriched`, `candidate`, `validated`,
  `unresolved`, `ambiguous`, `inactive`, `invalid_code`); a malformed
  coding never aborts a batch. The result is a versioned contract with a
  JSON schema, and every result names the terminology release that produced
  it. Python only: no CLI, MCP or FHIR command.
- **Search**: every lexical, semantic or hybrid row carries `index_version`,
  the index that produced it (`SearchService.served_index_version` answers
  the same without a search), and `index_coverage` reports how many rows
  each vocabulary has in the lexical or semantic index. A source-filtered
  page is filled before it is cut, in every mode; a semantic fetch grows,
  bounded, until the filter has its rows. An explicitly empty `sources`,
  a bare string or a non-string entry is refused.
- **`expansion.parameter` replaces `expansion.params` (breaking)**: a
  ValueSet `$expand` echoes its input parameters as the R4 typed list.
- **`PatientFriendlyEngine.get_patient_friendly_names` takes
  `resolve_mode` (a protocol change)**, locally and over `connect_remote`.
- **`hierarchy(limit=N)` is N rows in total** (it was N per source); the
  context walk of `diagnosis_codes` / `procedure_codes` is capped at 200
  rows per list and says so with `descendants_truncated` /
  `ancestors_truncated`.
- **ICD-10 (WHO) and ICD-9-CM are walkable**, and `$subsumes` is advertised
  for them, on a database that has run `data prepare-derived`.
- **`resolve_codes(..., resolve_mode="active_only")`**: a same-source
  obsolete code beside an NDC answers `not_found`; rows carry `input_tty` /
  `resolved_tty`, as do REST `/resolve` and `connect_remote`.
- **Optimize is active-only** and refuses an empty `relationship`; MCP
  `optimize` takes its rule format in `rule_format` (`output_format` is an
  alias).
- **Extraction**: the lexical mode floors at `probable` by default (semantic
  and hybrid keep `certain`); an explicit `min_grade` wins in every mode.
- **REST answers 503 at shutdown** and its request models are strict
  (`"true"`, `1.0` and `"5"` are refused with 422).
- **Input validation on the Python API**: a lone UTF-16 surrogate is a named
  `ValueError`, `CodeRef.from_pair` a named `TypeError` for anything but a
  2-item sequence, and `drugs_for_indication`, `discover`, `iter_concept_map`,
  `terminology_search` and `cross_reference` name their invalid arguments.
- **DuckDB range**: `duckdb>=0.9.0,<2.0.2` (was `<2.0.1`); the suite runs on
  1.5.6 and 2.0.1, the versions fhir4ds tests. **`torch` is capped below
  2.14** (2.14 removes `torch.jit.script`, which the GLiNER load path uses).
- **Fixed**: a hierarchy edge counts when both codes are active (true
  ICD-10 pairs answered `not-subsumed`); the recursive walk keeps one row per
  concept and depth; CDC CPT↔CVX mappings carry the engine's preferred
  terms; patient-friendly names over `connect_remote` keep the caller's
  `resolve_mode`.

## 0.0.17

A fix release for the default database.

- **Fixed**: a canonical search or an extraction that reached the ancestor
  fallback failed on `lookup.duckdb` (the database `mt.connect()` builds
  and the demo Space ships), answering 503 from the FHIR server; it also
  failed on a fresh database from `data build-duckdb`, which has no
  language column. Both now answer. By default such a database answers no
  broader matches; set `MEDTERM4DS_ANCESTOR_FALLBACK` to `auto` to get them
  (two to five seconds per query there).
- **Fixed**: on `lookup.duckdb` the SNOMED hierarchy was inverted (every
  child also came back as a parent, and `$subsumes` answered `subsumes`
  both ways). `parents`, `children`, `ancestors`, `descendants`, `$subsumes`
  and `is-a` expansion now follow the row direction.
- **`MEDTERM4DS_ANCESTOR_FALLBACK`**: `prepared` (default), `auto` or
  `off`. `auto` gives `lookup.duckdb` broader matches by walking the raw
  tables, at two to five seconds per query.

## 0.0.16

The athena concept map as a Parquet bulk export, terminology release
`2026.12.9.1`, `$lookup` HTTP 400 for unknown codes, thread-safe
`Terminology` instances, and hardening across search, extraction, hierarchy,
resolution, optimize, discovery, and the FHIR server.

- **Athena concept map (Parquet)**: `build_concept_map_parquet(con, path)`
  writes the FHIR system + code to OMOP `concept_id` map as one file (one
  row per system and code; sorted, zstd). Its rows are exactly the answers
  of the athena `$translate`, so the file and the operation cannot
  disagree. It is a bulk export, served outside `/fhir`, not a resource
  read. The terminology demo Space builds it at start, serves it at
  `GET /athena/concept-map` (descriptor) and
  `GET /athena/concept-map/<release>.parquet` (with byte ranges and
  `If-None-Match` revalidation), and accepts port ranges in
  `DEMO_ALLOWED_ORIGINS`.
- **Terminology release `2026.12.9.1` and tie-breaking**: moves the default
  terminology release from `2026.11.14.2` to `2026.12.9.1` (adding bare
  `CMP` and `BMP` on the metabolic panels; `MEDTERM4DS_TERMINOLOGY_RELEASE`
  keeps the previous release available), and bare `"BMP"` returns the basic
  metabolic panel ahead of the ATC drug class.
- **Wider athena `$translate` and FHIR registry**: CVX, ICD-9-CM, ICD-9
  Procedure, ICD-10 (WHO) and NDC are registered with their canonical FHIR
  URIs and OID aliases; HCPCS resolves by its canonical CMS URI;
  multi-concept codes pick standard first then lowest `concept_id`.
- **FHIR `$lookup` and `Terminology` thread safety**: `$lookup` for an
  unknown code now returns HTTP `400` with issue code `not-found` (matching
  FHIR R4; `$validate-code` still answers `200` `result=false`). Each local
  `Terminology` instance serializes concurrent calls with a per-instance
  re-entrant lock so shared instances no longer interleave rows across
  threads.
- **Search and extraction**: a lab or vital-sign mention can no longer fall
  back to a medication or drug-class anchor (fixing `"CBC and CMP drawn."`
  coding CMP as cyclophosphamide), and dose denominators (`m2`) are not
  coded as labs; restores the canonical ancestor fallback when
  `MEDTERM4DS_DB` is set; caps search `count`/`limit` at `200` and adds
  `result_types` to `Terminology.search`, MCP and CLI; supports library
  source names (`SNOMED CT`, `RXN`, `ICD-10-CM`) in all search modes;
  caps lower-case hits on bare acronym surfaces (fixing `"left arm"` →
  Anorectal Manometry); stops verb predicates from being coded while
  keeping single-token clinical findings; aligns batch/single extraction
  and `annotated` offsets; uses per-resource lazy-load locks.
- **Hierarchy, resolution and patient-friendly names**: `$subsumes` walks
  upward from the descendant (avoiding multi-second stalls on top-level
  ancestors with identical results); ancestor walks
  and capped closures signal truncation; FHIR `$lookup` of an NDC returns
  the resolved RxNorm pair; `moved_to` SNOMED links resolve as
  `historical`; patient-friendly `max_depth` is bounded at `5` and
  non-strategy sources return their preferred term.
- **Optimize, discovery and FHIR surface**: `optimize(output_format="flat")`
  no longer emits excluded codes as includes; empty optimize lists and
  lone-surrogate JSON bodies return `400`; batch `$translate`/`$subsumes`/
  `$closure` match their direct routes; each FHIR app isolates its own
  athena connection, closures, and search service.

## 0.0.15

Validation and robustness release across lookup, mapping, search,
extraction, discovery, the FHIR API and the cache. No breaking API
changes; an invalid argument that used to return an empty or widened
result now raises an error that names it.

- **Thread pinning (opt-in)**: `MEDTERM4DS_NATIVE_THREADS=N` bounds the
  torch, faiss and DuckDB thread pools when several processes share a
  machine. Unset or `0` pins nothing; it is not a stability measure.
- **`transformers` 5.x is allowed** (was `<5`), after the full suite ran
  on 5.15.0 and 5.20.2.
- **Search and extraction**: `Terminology.search` refuses `tty_filters`
  with a mode and keeps an empty `sources` empty; an unknown
  `result_types` name raises in every mode; name search keeps LOINC
  surrogate codes out; `medterm4ds search` shows
  canonical displays; `extract` drops a mention that is too long to
  search instead of failing, validates `ner_labels`, and applies
  `result_types` before the list is cut.
- **FHIR API**: an unreadable request body answers 400, never 500; a body
  over 10 MB answers 413 and a non-JSON media type 415;
  `/fhir/metadata` advertises the address clients can call, behind a
  proxy too; `$subsumes` is promised only where the database holds the
  hierarchy; `ValueSet/$validate-code` resolves the implicit value set of
  every code system; a method a path does not serve is reported as
  `not-supported`.
- **Discovery and `optimize`**: sources, TTY filters and argument types
  are validated; `sample_codes()` works on a database that lacks a source
  of the default inventory; `optimize` checks its `relationship` and
  names input codes that are not in the source.
- **Hierarchy**: `hierarchy_df()` walks the same default depth as
  `hierarchy()` (five levels; it was one) and accepts `include_retired`.
- **Cache and engine**: an interrupted `prepare-derived` or
  `cache-refresh` leaves the previous complete copy in place; staging
  directories of killed downloads are swept away; a blank
  `MEDTERM4DS_*` pin means unset; extraction installs on Python 3.10 and
  3.11 (NumPy stays below 2 there).

## 0.0.14

Athena-serving and associations release: OMOP concept_id translation
from a Parquet snapshot, the associations ConceptMap, and hardened
native-inference thread safety. No breaking API changes.

- **Athena `$translate`**: `urn:medterm4ds:athena-conceptmap` answers
  code → OMOP concept_id from a pinned Parquet snapshot with no ingest
  step (table-backed DBs unchanged; CPT excluded by default).
- **Associations `$translate`**:
  `urn:medterm4ds:associations-conceptmap` maps conditions to
  medications, labs, and procedures (`relatedto`), with
  Parquet-mirror loading for new graph releases.
- **Thread safety**: concurrent search/extract in one process is now
  safe (native inference serialized); in-process torch+DuckDB is a
  supported pattern.
- **Fixes**: athena `$translate` accepts source-system OID/slash
  aliases; associations bundle drift reports 503 (not 500); canonical
  index build is lock-protected.

## 0.0.13

Fix release across extraction, search, lookup, FHIR, CLI, MCP, and
packaging. No breaking API changes; no data rebuild required.

- **Extraction**: conjunction splits survive fused separators
  ("CBC /CMP" — the tokenizer fuses a space-then-slash into the
  following word, which previously dropped both concepts);
  qualifier-preserving conjunction bases — "history of CBC and CMP"
  keeps its qualifier part instead of resolving the stripped base;
  comparator-head variants now strip identically on the pipeline and
  manual-span paths.
- **Search**: source aliases (SNOMED↔SNOMEDCT_US, RXNORM↔ATC,
  LNC↔LOINC) now widen on lexical, semantic, and hybrid modes too
  (previously canonical-only — `sources=['SNOMED']` silently returned
  nothing); canonical batch counts match single requests when alias
  metadata shrinks the candidate pool.
- **Lookup**: patient-friendly lookups honor `resolve_mode` —
  historical/resolve_current resolve obsolete-brand codes (Vicodin →
  Acetaminophen / Hydrocodone) while active-only behavior is unchanged;
  prepared lookups never return suppressed atoms as canonical answers
  (crosswalk and hierarchy displays no longer surface retired terms).
- **FHIR**: `$extract` min-grade defaults defer to the service floor,
  so CLI, MCP, and FHIR agree — borderline conjunctions ("CBC and CMP")
  resolve both parts everywhere; unknown-parameter guards now cover
  every terminology operation's GET and POST routes; ValueSet
  `$validate-code` accepts the spec's `valueSet` parameter; malformed
  compose bodies (non-list `include`/`concept`/`filter`/`exclude`)
  return 400 OperationOutcomes instead of server errors; `$lookup`
  validates date parameters.
- **CLI**: bulk hierarchy validates max-depth before creating any
  artifacts; athena ingest failures return clean errors; `extract
  --min-grade` defers to the service.
- **MCP**: bare-string code arguments are rejected instead of
  exploding into per-character codes; a directory passed as the
  database path fails with a named remedy.
- **Packaging**: installs without the extraction extra import cleanly
  (no spaCy requirement on the base/CLI/FHIR paths); the sdist manifest
  no longer lists content it cannot ship.
- **Terminology default release 2026.11.14.2** (encoder space
  unchanged — no model re-download).

## 0.0.12

Quality-hardening release + terminology 2026.11.12.2. No breaking API
changes.

- **Terminology default release 2026.11.12.2**: supersedes 2026.11.11.1
  (plain-`pain` anchor regression — bare "pain" resolves to the LOINC
  `Pain` anchor at 1.0 again). Encoder space unchanged.
- **Extraction correctness**: conjunction-split parts never resolve to
  inverted ("W/O") anchors on any path; the single-span canonical path
  now honors the tie rule, ConText lab override, and qualifier
  abstention (same span resolves identically alone and in a batch);
  W/O folding is case-insensitive and Title-case "Without" (LOINC
  style) triggers the without-qualifier inversion guard; "and/or"
  conjunctions ("CBC and/or CMP") resolve both parts with no wasted
  lookups.
- **Canonical search determinism**: alias hits return the merged
  alias+embedding list (single and batch agree — `HLD` returns a full
  page); the batch path gained the space check and group-dictionary
  pass; single-request canonical no longer depends on index layout when
  candidates tie exactly at the count boundary (methotrexate resolves
  to the medication consistently at count=1, matching batch and
  larger-count results); vaccine-class twin concepts keep their
  class-anchor priority; tie detection in extraction shares one
  tolerance across layers, so last-digit float noise can no longer
  defeat the lab-override rule.
- **Resolve/lookup validation**: `client.resolve()` and every consumer
  surface share the same empty/whitespace source and code diagnostics —
  single calls fail loudly, batches isolate the bad entry with a
  warning; a batch containing one NDC code no longer flips active-only
  suppression for other same-source obsolete codes in the same batch;
  mapping lookups reject null or non-string entries with a clear error.
- **Terminology cache safety**: `data cache-refresh` stages-then-swaps
  and a failed download restores the previous good release
  unconditionally (offline failures never delete the cache; the good
  release can no longer be left stranded under a staging name);
  split-layout data downloads swap per unit, so a bad data-revision pin
  or a partial new-revision download cannot destroy sibling revisions;
  `--split` + `--terminology` together exit with a clean error;
  whitespace-only release/dir pins are treated as unset; a symlinked
  cache base directory fails with a clear error naming the path; the
  demo Space honors its terminology layout pin from first start.
- **FHIR API robustness**: `$extract` GET and POST error paths return
  proper FHIR OperationOutcomes instead of failing as internal server
  errors; unknown query parameters on `$search` and `$extract` are
  rejected with a 400 OperationOutcome instead of silently ignored;
  whitespace-only `$extract` text returns 400; `$expand` tolerates null
  compose list fields (`include`/`concept`/`filter`/`exclude`) and null
  `coding` arrays in submitted ValueSets without crashing; batch
  `$expand` echoes `expansion.params` like the single-request path; an
  invented `contextTac` parameter is now classified as unknown while
  the spec's `contextDirection` is honored; LOINC SAB spellings from
  canonical artifacts map to the `http://loinc.org` URI; the
  space-check latch survives transient failures. Conformance baseline
  8124 passed / 0 failed.
- **CLI hardening**: `--db` prechecks — a corrupt or non-DuckDB file
  fails with "is not a valid DuckDB database file" on every read
  command, and queries against a database missing its derived tables
  suggest the build command instead of a raw traceback; bulk numeric
  validation (`--batch-size 0`, `--max-results-per-code` zero/negative
  rejected before any work starts); athena schema guards; a
  `--version` flag.
- **MCP tools**: `search_athena_concepts` checks that athena vocabulary
  tables exist before probing vocabularies; `health()` no longer runs
  database probes on the caller's thread and reports an athena-less
  database as absent rather than failing; evidence-domain tools
  validate query and limit inputs before any client construction (no
  work happens for rejected calls); non-string sources (e.g. a list)
  are rejected at the shared validation boundary; `athena_descendants`
  `max_depth` and `discover`'s canonical source are validated loudly.
- **HF Space**: provisions the `fhir4ds/terminology` release layout on
  its persistent volume; clean-checkout docker builds work (no
  gitignored `scripts/` COPY); `rank-bm25` dropped.
- **Packaging/docs**: README release tag corrected to 2026.11.12.2,
  matching the default terminology release served by the code; package
  version metadata verified consistent; the demo container builds from
  a clean checkout.

## 0.0.11

Terminology alignment + DuckDB support matrix. No breaking API changes.

- **Terminology default release 2026.11.08.1**: `HCTZ` resolves to the
  medication anchor (hydrochlorothiazide) and `TMP-SMX` / `SMZ-TMP` /
  `SMX-TMP` to sulfamethoxazole / trimethoprim — the LOINC
  lab-ingredient tie is broken in the published data. Obsolete-brand
  aliases (Glucovance, Vicodin) resolve at 1.0.
- **DuckDB support matrix**: the full suite passes on 1.5.5, 1.5.6 and
  2.0.0. Default installs cap `duckdb<2`; 2.x is an explicit opt-in
  (`pip install --no-deps "duckdb>=2.0.0,<3"`) and CI runs all three.
- **Qualifier handling**: leading laterality/descriptor tokens are only
  used as a fallback query — `Left ventricular hypertrophy` and `Upper
  respiratory infection` keep their concepts; `Bilateral pneumonia`
  still resolves. Composed mentions keep every sibling
  (`Bilateral pneumonia with sepsis` → both).

## 0.0.10

Lexical performance + BM25 v3 indexes (terminology release 2026.11.05.1).
No breaking API changes.

Latency (the headline change):

- **The lexical orphan-surface pass is cached per index** — queries that
  previously rebuilt every row's combined surface text (180–256ms) now
  precompute it once and prefilter with plain substring checks
  (12–56ms). Hybrid $search drops from ~360ms to ~130–170ms.
- **Hybrid candidate depth lowered 100 → 25** — a depth sweep showed
  retrieval quality flat from depth 10 to 100; the fused top-1 is
  provably depth-invariant.

Lexical quality (BM25 v3, terminology 2026.11.05.1):

- **Alphanumeric and 2-character tokens are searchable** (hba1c, 5mg,
  b12, MI) — v3 indexes post alnum ≥2-char keys, and a casing guard
  scores 2-char acronyms only on rows carrying them as typed or
  uppercased. Golden families: hit@1 unchanged, false-positive@1
  15.6% → 12.5% (hit@5 85.2% → 81.5%, the ruled-on 'Tylenol'
  combo-product case).
- v2 terminology releases keep serving bit-identically; existing
  installs upgrade via `data cache-refresh --terminology` (fresh
  installs fetch 2026.11.05.1 eagerly).

## 0.0.9

Hybrid search fusion + demo Space. No breaking API changes.

Search quality (the headline change):

- **Hybrid mode is reciprocal-rank fusion over the union of both
  systems' candidates** — either system can now carry a row. The old
  cascade gated hybrid results behind BM25 recall, hiding the semantic
  best answer whenever the lexical pool missed it (the
  'lisinopril 5mg' demo failure). Measured on the golden families:
  hit@1 53.1% / hit@5 71.9% / false-positive@1 3.1%, vs cascade
  46.9% / 62.5% / 9.4%.
- **Match grades are agreement-aware**: `certain` requires both
  systems plus cosine ≥ 0.92; `probable` requires cosine ≥ 0.75 or a
  lexical exact-surface match; single-evidence rows can never be
  `certain`. The fused rank score is a ranking signal, not a
  confidence — grades come from system concordance.
- **Acronyms and alphanumeric tokens are searchable** (MI, PE, PT,
  HbA1c), with an exact-surface tier and a unified surface-distance
  tie-break across all three modes; substring-only matches cap at
  `probable`.

Portability: machine-specific path defaults are gone — one
acquisition story via `medterm4ds.core.paths`, `~` expands in env pins,
and unset pins mean first-use auto-provisioning from the terminology
release (the startup banner says so instead of prescribing a fix for a
503 that no longer happens).

New: a live **HF Spaces terminology demo** with side-by-side
search-mode comparison and clinical-note annotation, driven entirely by
documented FHIR R4 operations — see
[the demo page](../examples/terminology-search.mdx). Demo hardening in
this release: proxy-trustworthy rate limiting, health checks that fail
visibly when warm-up fails, and hardened license gates on the public
lookup dataset (CPT exclusion verified by content scan, not just
source labels).

## 0.0.8

Terminology artifact repoint — the search stack now serves from the
`fhir4ds/terminology` release layout. No breaking API changes; existing
caches keep serving (no forced re-download).

Artifact repoint (the headline change):

- Search artifacts (lexical BM25, semantic SapBERT + FAISS, canonical
  value sets) resolve from **one self-contained release** at
  [fhir4ds/terminology](https://huggingface.co/fhir4ds/terminology):
  `<family>/<release>/` directories under dated `yyyy.mm.dd.N` tags.
  Default release `2026.10.31.1`.
- The embedding model ships inside the release
  (`model/esp_468d01ebbab03648`, the v3-hybrid encoder, render policy
  `rp_1891c4cb719d`) and is admitted by content fingerprint — a
  mismatch is a loud `ManifestError`, never a silent wrong-space serve.
- `mt.connect()` no longer downloads derived artifacts from the retired
  `joelmontavon/medterm4ds-data` dataset: auto-provisioning builds only
  `lookup.duckdb` (UMLS RRF via the user's NLM UTS API key); search
  artifacts self-download from the terminology release on first use.
- New env vars: `MEDTERM4DS_TERMINOLOGY_{RELEASE,REPO_ID,DIR}`,
  `MEDTERM4DS_RENDER_POLICY_VERSION`; `MEDTERM4DS_LAYOUT` accepts
  `terminology` / `split` / `legacy` / `auto` (release → split →
  legacy). `medterm4ds data cache-refresh --terminology` re-fetches;
  `data cache-info` reports a `terminology_layout` block.
- Existing legacy/split caches keep serving until explicitly refreshed
  — the repoint never triggers a silent multi-GB download on first
  query.

Athena robustness (athena-batch3, from the nightly spec-comp program):

- Batch `$validate-code` entries no longer bypass the direct route's
  contracts: unknown parameters 400, per-entry validation wings
  (version/date) enforced, `map_url` forwards to the Athena bridge.
- `athena-concepts --domain` and `export-conceptmap --vocabularies`
  validate against the database's closed enum — wrong-case or unknown
  values fail loud with the legal set instead of silently returning
  empty results.
- MCP `athena_*` tools opening an athena-only database (no UMLS
  tables) report the ingest remedy instead of a startup traceback.

Full finding registry in `docs/maintenance-findings-registry.md`;
spec-compliance sweep TS-99…TS-108 pinned ten more surfaces
(controls-only beyond the fixes above).

## 0.0.7

Athena query surfaces + the runtime $translate seam. No breaking
API changes; pre-batch1 athena databases must re-ingest (see the
migration note below).

Athena query surfaces (stage 2):

- Closure-based ancestry (exact — the precomputed CONCEPT_ANCESTOR
  answers with per-pair min/max depths; no BFS caps): CLI
  `athena-hierarchy --concept-id N [--max-depth D]`, MCP
  `athena_lookup`/`athena_descendants`, and `athena_search` with
  Athena-native filters (domain, vocabulary, deprecated). Health
  exposes an `athena` block with LIVE table facts.
- `$subsumes` fast path behind `MEDTERM4DS_ATHENA_SUBSUMES=1`
  (opt-in, OFF by default — RULING LOCKED 2026-10-27): the Athena
  closure is 164x faster but the parity measurement found 23 real
  disagreements, all RxNorm definitional (OMOP's closure includes
  `tradename_of`; the UMLS walk is isa-only). Operators choose
  which universe their $subsumes reflects.

Runtime $translate seam (stage 4b):

- `GET/POST /fhir/ConceptMap/$translate?url=urn:medterm4ds:
  athena-conceptmap&system=...&code=...&targetSystem=urn:athena:
  concept-id` resolves FHIR codes to OMOP concept_ids with the
  converter's equivalence classes (identity vocabularies equal;
  deprecated unmatched). The default crosswalk is unchanged.

Migration note: databases ingested with medterm4ds < 0.0.6
athena-batch1 carry the old ancestor column schema — every Athena
surface now raises the actionable 're-run medterm4ds data
ingest-athena' remedy at use.

Robustness (athena-batch2 + the spec-comp wings): loud vocabulary
validation, the service-boundary schema remedy, and the batch
bypass matrix fully pinned (2 transports × 2 rejection families —
the dispatcher-level fix is the queued fixbatch).

Benchmarks: closure ~10.7ms/pair vs walk ~1,754ms/pair on the
254-pair parity set; ingest/export/search unchanged from 0.0.6.

## 0.0.6

Athena vocabulary support release — the fhir4ds OMOP VD campaign's
join source. No breaking API changes.

Athena ingestion and the ConceptMap bridge:

- `medterm4ds data ingest-athena --athena-dir <download>` loads
  CONCEPT / CONCEPT_ANCESTOR / CONCEPT_RELATIONSHIP / VOCABULARY
  into `athena_*` tables in an existing UMLS DuckDB (same-DB
  namespaced; `--vocabularies` filters; a per-vocabulary licensing
  notice prints first and `--accept-licenses` records the
  acceptance in `athena_meta`). Real-data verified: 4,088,225
  default-vocabulary rows in 16-39s, 40.7M ancestry rows
  semi-joined to the loaded set (zero orphans), zero duplicate
  `(vocabulary_id, concept_code)` pairs.
- `medterm4ds data export-conceptmap --out <path>` emits the
  ConceptMap artifact in TWO forms: **monolithic** (one resource,
  nested groups per vocabulary — the standard artifact; the default
  for `.json`) and **thin** (one ConceptMap per mapping row, NDJSON
  — the scalar ON-pair join contract; the default for `.ndjson`).
  `--form` overrides with a mismatch warning. Identity
  vocabularies (ICD-10-CM, ICD-10-PCS, ATC, HCPCS, NDC) map
  `equal` regardless of the standard_concept flag; deprecated
  standard concepts carry `unmatched`; each group carries its
  `vocabulary_version` provenance. Export at scale: thin 4.1M rows
  in ~18s (~228k rows/s).
- Engine alias extensions: the HCPCS `urn:oid:2.16.840.1.113883.6.14`
  and `http://hl7.org/fhir/sid/ndc` forms now resolve —
  Athena-bridge system URIs are `$validate-code`-clean.

Licensing note: Athena downloads bundle vocabularies under terms
that differ from the UMLS Metathesaurus license (SNOMED CT use is
governed by the SNOMED Affiliates license; CPT requires the
UMLS/AMA agreement even via Athena). The loader surfaces the notice
table and requires explicit acceptance; redistribution of exported
artifacts follows the strictest source vocabulary.

Robustness (athena-batch1, from the nightly spec-comp program):
real-schema header detection, edge-table semi-joins, actionable
CLI boundary errors, loud unknown-vocabulary validation, and
form-from-extension exports. Full registry in
`docs/maintenance-findings-registry.md`.

Benchmarks: Athena ingest 4.09M rows in 16-39s; export ~228k
rows/s; search ladder unchanged (lexical ~1ms, semantic ~68ms,
hybrid ~81ms, canonical ~32ms warm).

## 0.0.5

Serving-stack and conformance-hardening release. No breaking API
changes; no DB rebuild required.

Serving stack (semantic + canonical search):

- The semantic path now serves the B-prime hybrid encoder with
  mixed-pool indexes (rotated via the split layout's
  `MEDTERM4DS_EMBEDDING_MODEL_DIR` / accepted-space registry).
  Condition-domain exact-match quality rises to 0.733 from 0.39 on
  the prior serving stack (fleet campaign record); lexical BM25 is
  unchanged.
- Display names carry per-entry `match_type` provenance
  (`code_name` / `card_overlay` / `cvx_group`) from the names-basis
  fold (associations `e277ffc9`, display_names v2 `60bb0e8e`,
  chaining the C1+C2 code-names layers).
- Embedding-space serving pin: `MEDTERM4DS_EMBEDDING_SPACE` is
  per-call overridable; a set-but-unknown pin now fails loud naming
  the accepted values (previously a silent lexicographic fallback
  that would have kept serving the OLD space after a rotation).
  `cache-info` reports `serving_space` + `serving_space_source`.
- Steady-state benchmarks (5 queries x 3 reps, count=5): lexical
  ~1 ms, semantic ~67 ms, hybrid ~76 ms, canonical ~30 ms; one-time
  cold SapBERT load ~1 min.

Conformance hardening (six fail-loud batches from the nightly
spec-comp program — iterations 55-82, ~120 findings registered, 15
resolved in-batch; full registry in
`docs/maintenance-findings-registry.md`):

- `$validate-code` ValueSet `url` now SCOPES membership; unresolvable
  ValueSet urls 400.
- `$translate`: `targetSystem` binds and is required (R4 §4.9.13.1;
  a param-name case mismatch previously dropped every conformant
  client's target filter); `reverse=true` is consulted (orientation
  flip + named message); url/version resolve against the implicit
  crosswalk map or 400.
- `$subsumes`: coding-only POST self-identifying; unknown/cross-system
  codes 400 with a `$translate` pointer.
- Unknown/unsupported parameters 400 across `$expand`, `$lookup`,
  `$validate-code`, `$subsumes`, `$translate`, `$closure` (GET query
  + POST bodies); `version`/`systemVersion` uniformly rejected
  (single-version server); `date` validated as FHIR dateTime;
  `$expand` echoes `expansion.params`.
- `$search` `resultTypes` filters on ALL modes (was canonical-only);
  patient-friendly miss rows uniform (`match_type="none"`) across
  engine paths.
- `$closure`: typo'd parameter names 400 at the boundary (the
  destructive wipe variant is closed).

Distribution note: serving models and indexes ship via the
`fhir4ds/medterm4ds` HF split layout and fetch through the artifact
cache at first use (operator caches grow to GB scale); the wheel
stays lean (~485 KB) and carries code only.

## 0.0.4

Artifact-governance and cross-surface parity release. No breaking API
changes; no DB rebuild required.

Artifact governance (manifests + split cache layout):

- Model and data artifacts from the `fhir4ds/medterm4ds` HF repo now ship
  `manifest.json` units: `models/&lt;embedding_space_id&gt;/`
  (content-addressed SapBERT, pinned by an in-code acceptance registry) and
  `data/&lt;data_revision&gt;/` (canonical value sets + concept index,
  floating to the latest published revision with the resolved revision
  logged). The runtime validates embedding-space identity and md5 lineage
  at component load and hard-refuses on mismatch — per-component, so
  lexical/canonical-only jobs are never blocked by the semantic gate.
- The legacy flat layout (`semantic/` + `canonical/` under a pinned tag)
  keeps working during a deprecation window; `medterm4ds data
  cache-refresh --split` migrates. Kill-switch: `MEDTERM4DS_LAYOUT=legacy`.
  Data-revision pin: `MEDTERM4DS_DATA_REVISION`.
- GLiNER extraction carries a calibration id (labels + threshold);
  an uncalibrated config refuses to load unless
  `MEDTERM4DS_NER_ALLOW_UNCALIBRATED=1` is set (warns with both ids).

Terminology and parity:

- CDC CPT↔CVX crosswalk merged into the mapping service (vendored
  single-best table; CDC rows win conflicts; reverse direction is the
  one-to-many inverse) — no rebuild needed. CVX group metadata persists
  `group_cvx`; CDC `VG.txt` is vendored (no runtime downloads).
- `annotation_fields` wired across all four surfaces (FHIR
  `$extract` `annotationFields` validated pre-NER, MCP parameter, CLI
  flag) — previously Python-only, with FHIR silently ignoring it.
- Default HF artifact revision → `v0.0.5` (shorthand class aliases,
  CDC vaccine groups, lab SNOMED crosswalk, ICD-10-PCS, guard hardening).

Robustness:

- Whitespace-only codes on `$translate`/`$lookup`/`$validate-code` return
  400 OperationOutcomes instead of 500s.
- CapabilityStatement no longer emits the STU3-only `rest[].url`
  (rejected by fhir.resources in R4).
- `extract()` validates `annotation_fields`/`result_types`/`min_grade`
  before any NER work; `resolve_device` rejects out-of-range `cuda:&lt;n&gt;`
  with an actionable error.
- CI now runs on `dev` pushes (the Aug-16 gap that let 193 conformance
  tests drift red).

## 0.0.3

Performance and configurability release for extraction. No breaking
changes; no data rebuild required.

GPU acceleration:

- `MEDTERM4DS_DEVICE` (default `auto`) places GLiNER and SapBERT on CUDA/MPS
  when available — zero configuration on GPU hosts, CPU hosts unchanged.
  Explicit GPU requests that are unavailable raise instead of silently
  falling back. Deterministic pipelines should pin `cpu`.

Batch extraction:

- `extract()` accepts a single text or a list of texts (one result per
  text, input order)
- Cross-text batched GLiNER inference (`MEDTERM4DS_EXTRACT_BATCH_SIZE`)
- Pooled cross-text canonical resolve with corpus-wide entity-text
  deduplication (`MEDTERM4DS_EMBED_BATCH_SIZE`)
- Measured on a 50-source drug-label shard (RTX 4090): 7.9 sources/min
  single-process, up from ~1.0 on CPU per-text calls

Performance fix:

- The head-noun lab-vs-med arbiter no longer re-materializes
  `doc.noun_chunks` per span — an instrumented consumer profile showed it
  was 50% of batch runtime. Results unchanged; 2.7x on real workloads.

Extraction configurability:

- `annotation_fields` for `format="annotated"` customizes inline markers
  (`text`, `name`, `type`, `source_code`, `canonical_id`, `status`) —
  every surface: Python/MCP `annotation_fields`, FHIR `annotationFields`,
  CLI `--annotation-fields`
- Span metadata carries `match_grade` and `source`/`code`
- Direct multi-threaded use of the extraction service is safe (service-level
  lock); multiprocessing still requires lazy per-worker model loads

Other:

- Default Hugging Face artifact revision bumped to `v0.0.2` (corrected
  canonical indexes)

Known issues:

- 191 FHIR conformance test failures are pre-existing at 0.0.2 (verified
  against the v0.0.2 tag: 192 there) — environmental library drift in the
  source-read structural suites, not product regressions. All other suites
  pass (7,633 tests).

## 0.0.2

Quality-hardening release: 613 bugs found and fixed across a 22-domain
adversarial QC sweep, extraction pipeline overhaul, FHIR conformance
improvements, and new capabilities.

Compatibility:

- Python 3.10 and newer
- UMLS DuckDB builds from flat RRF, compressed RRF, or `.nlm` archives
- **Requires prepared-schema 0.9 rebuild** (`medterm4ds data prepare-derived --db <path>`) — see Upgrade notes below

New capabilities:

- `include_retired` parameter on hierarchy walks (Python, CLI, MCP, discover)
- FHIR `$expand activeOnly` parameter (GET, POST, batch)
- `--result-types` filter on CLI and MCP `search` (service-side, no truncation)
- `$extract` POST now accepts `includeNegated`/`includeUncertain`/`includeHistorical`/`includeFamily`

Extraction pipeline:

- Dependency pin fix: gliner 0.2.28+ and transformers capped below 5.0 (extraction was silently dead on lock installs due to a library-level ModernBERT break)
- Three-signal lab-vs-medication disambiguation: head-noun analysis, unit-type detection, and ConText cue matching — 100% precision on head noun and unit signals
- Label-constrained canonical search with fallback (fixes diseases-resolving-to-lab-anchors and drugs-resolving-to-TDM-levels)
- Population blocklist (adults, women, etc. no longer extracted as clinical entities)
- GLiNER model revision pinned to prevent HF weight drift

FHIR server:

- `$closure` migrated from path-enumerating CTE to bounded BFS (32GB OOM → bounded)
- `$expand` offset paging, exclude-with-filter, spec-canonical `?fhir_vs=isa/<code>` URLs, deterministic ordering
- XML serializer consolidation (control-char sanitization, url-attribute convention, resourceType rendering)
- Batch dispatch parity (method guards, ValueSet bodies, error outcomes, transaction-response type)
- Single db_executor (fixes dual-executor race that produced silent "Code not found" under load)
- Content negotiation conformance (+decode, 405/406, Accept exact-match)

Data pipeline:

- Prepared schema 0.8 → 0.9 (detects stale tables, enables RXNORM/ATC/MSH hierarchy, LOINC multiaxial, CPT preferred-term)
- Atomic builds (validate-before-replace, temp+rename, no junk DBs on failures)
- Connection-string path rejection (`?mode=ro` etc.)
- Catalog-qualified relocatable views (DB copies work)
- Verify verdict + golden-count drift detection

Cross-surface consistency:

- Strict input validation everywhere (empty strings, URI-form sources, unknown-source errors)
- CLI error envelopes (no raw tracebacks)
- `cache_indexes` default harmonized to `False` across all surfaces
- Engine env-var contract (`MEDTERM4DS_MEMORY_PROFILE` etc.) honored by all 5 surfaces

Upgrade notes:

- Run `medterm4ds data prepare-derived --db <path>` to rebuild the prepared schema from 0.8 to 0.9. Until rebuilt, hierarchy is partial for RXNORM/ATC/LOINC, CPT displays use ETCF instead of PT, and patient-friendly uses the slower legacy resolver.
- Install the spaCy parser model separately (not on PyPI): `uv pip install "en-core-web-sm>=3.7,<4" --find-links https://github.com/explosion/spacy-models/releases`
- `/optimize` envelope key changed from `result` to `results` (legacy key accepted as fallback)
- `connect()` now rejects nonexistent DB paths instead of silently creating empty files
- Remote engine default timeout raised from 30s to 300s

Known issues:

- Closure-accelerated ancestor walks at depth ≤5 may return empty for RXNORM/ATC/MSH on stale closure tables (workaround: `max_depth >= 6`; fixed by the next prepared-schema rebuild)
- 4 pre-existing FHIR conformance test failures (environmental `fhir.resources`/`annotated_types` library drift, not product bugs)
- Deferred executor fairness: one slow query can delay queued FHIR operations (mitigated by health-check bypass and bounded descendants)

## 0.0.1

Initial release candidate for the refactored medterm4ds package.

Compatibility:

- Python 3.10 and newer
- UMLS DuckDB builds from flat RRF files, compressed RRF files, or `.nlm` release archives
- Release-pinned UMLS builds are supported with `--release-version`

Public surfaces:

- Notebook-first `Terminology` client from `medterm4ds.connect(...)`
- Local DuckDB engine and `RemoteApiEngine`
- Lookup, resolve, patient-friendly names, mapping, hierarchy, optimize, discovery, and ConceptMap helpers
- CLI, API, and MCP adapters over the same service layer
- pandas and Polars DataFrame helpers
- JSON, JSONL, CSV, compact text, ASCII tree, and FHIR R4 ConceptMap outputs

Release checks:

- unit, lint, and compile verification
- real-data lookup, mapping, hierarchy, discovery smoke tests
- patient-friendly parity matrix against `/mnt/d/medterm`
- CLI acceptance smoke for JSONL resume, CSV, FHIR R4, lookup, map, and hierarchy
- notebook smoke for included examples
- bulk validation and mapping-quality CSV generation
- package build, metadata check, and fresh-venv wheel install smoke
- Docusaurus typecheck and production build

Known 0.0.1 parity decisions:

- CPT patient-friendly display intentionally uses deterministic source-specific term ordering instead of legacy order-dependent atom selection.
- SNOMED original display uses the preferred term and keeps the fully specified name as `technical_name`.
- Legacy RxNav approximate drug spelling/class workflows are represented by UMLS-backed compatibility wrappers; richer RxClass/RxNav behavior is deferred.

UMLS data release details live in [UMLS Release Info](./umls-release-info.md).
