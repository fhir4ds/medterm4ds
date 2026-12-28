# Changelog

All notable changes to medterm4ds are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.0.18] - 2026-12-26

### Added

- **Terminology enrichment (Python API).** `enrich_codes` validates and
  normalizes a batch of codings against the engine's snapshot and answers
  one explicit outcome per coding (`auto_enriched`, `candidate`,
  `validated`, `unresolved`, `ambiguous`, `inactive`, `invalid_code`); a
  malformed coding never aborts a batch. The result is a versioned
  contract (`EnrichmentInput`, `EnrichmentResult`, `EnrichmentTarget`,
  `ENRICHMENT_CONTRACT_VERSION`, with a JSON Schema); what counts as
  automatic is decided by `EnrichmentPolicy`. Every result carries the
  terminology release that produced it and whether the engine's
  manifest was built under that release. It is available from
  `medterm4ds` and `medterm4ds.services` only: there is no CLI, MCP or
  FHIR command for it. The README has a section with an example.
- **`index_version` on every search row.** A lexical, semantic or
  hybrid search result names the index that produced it.
  `SearchResult.to_dict()` gains the key, so it appears in every payload
  built from it: the Python facade's rows, the MCP search results and
  the CLI `search` JSON. The FHIR `$search` Bundle does not carry it. A consumer that compares the keys of a search row between
  0.0.17 and 0.0.18 sees one new key; its value is a string, empty only
  when the mode never reached an index. The lexical index reads
  `bm25@<index identity>`, the semantic index
  `<embedding space>@<index identity>`, a hybrid row names both halves,
  and canonical search reads `canonical@<terminology release>`. An index
  identity is the index directory relative to the cache root, so it
  changes with the terminology release. `SearchService.served_index_version`
  answers the same value for a mode without running a search.
- **Per-vocabulary index coverage.** `SearchService.index_coverage`
  reports, for the lexical or the semantic index, how many rows each
  vocabulary has and — for LOINC — how many codes are numeric, `LA`,
  `LP` or other, so `not indexed` can be told apart from
  `no such concept`. `index_coverage("semantic")` is computed once per
  service; `SemanticSearchEngine.coverage(code_classifier=)` and
  `loaded_categories` are new.
- **ICD-10 (WHO) and ICD-9-CM are walkable**, and `$subsumes` is
  advertised for them, on a database that has run `data prepare-derived`
  since this release.
- **`terminology_snapshot.umls_release`** reports the UMLS release of the
  database (`2026AB`); it is reported, never compared.
- **Public validators.** `services.hierarchy.validate_walk_max_depth`
  and `validate_walk_limit`, `services.patient_friendly.
  validate_patient_friendly_depth`, and `outputs.flatten_optimize_rule_row`
  are public.

### Changed

- **`expansion.parameter` replaces `expansion.params` (breaking).** A
  ValueSet `$expand` echoes its input parameters as the R4 element, a
  typed list (`activeOnly` valueBoolean, `url` valueUri, `filter`
  valueString, `offset` and `count` valueInteger, `date` valueDateTime).
  A reader of the old `expansion.params` string reads the list.
- **`PatientFriendlyEngine.get_patient_friendly_names` takes
  `resolve_mode`** (a protocol change). `get_patient_friendly_names(...
  resolve_mode=)` reaches the walk locally and over `connect_remote`; an
  engine written to the older signature gets a `TypeError` through the
  service.
- **`hierarchy(limit=N)` is N rows in total** over a multi-source request
  (it was N per source), on `get_code_relations` and on both the raw and
  the prepared path. The context walk of `diagnosis_codes` /
  `procedure_codes` is capped at 200 rows per list and its payload
  carries `descendants_truncated` / `ancestors_truncated`.
- **`resolve_codes(..., resolve_mode="active_only")`:** a same-source
  obsolete code beside an NDC answers `not_found` (it was `replaced` or
  `historical`); the active row carries `input_tty` / `resolved_tty`, and
  so do REST `/resolve` rows and `connect_remote`.
- **Optimize is active-only.** The is-a walk prunes retired concepts like
  the hierarchy walk, and a source the prepared `walk_edges` table holds
  no row for falls back to the raw relationship table. `relationship=""`
  is refused; a bare string or a non-pair code input is a named
  `TypeError`. MCP `optimize` takes its rule format in `rule_format`
  (`output_format="compact"` / `"flat"` is an alias; two different rule
  formats in one call are a `ValueError`), and its table joins covered and
  excluded codes with `;`.
- **Known limitation — `optimize` on ICD-10 / ICD-9-CM until
  `data prepare-derived` is re-run.** A database prepared before this
  release has no walk table for these two vocabularies, so every
  `optimize` on them reads the raw relationship table: correct, but it
  can take minutes per call (observed: 161 s for three ICD-10 codes, 592 s
  for one chapter node), on every surface, and no surface bounds that cost.
  The call logs one WARNING per source naming the rebuild; the warning and
  the cost go away with `medterm4ds data prepare-derived --db <db>`.
- **REST answers 503 at shutdown.** Once the lifespan has exited, every
  handler answers `503 {"detail": "Service is shutting down."}` (it was a
  500 from the shut worker). A call in flight is served to the end, the
  calls still queued are answered, none is cancelled, and `/health`
  reports `starting` after exit.
- **REST request models are strict.** `HierarchyRequest.max_depth`,
  `limit` and `include_retired`, `MappingRequest.max_depth` and
  `max_results_per_code`, `ConceptMapRequest.batch_size`,
  `SampleCodesRequest.per_source` and `SearchNamesRequest.limit` refuse `"true"`, `1.0` and `"5"` with 422.
- **Search: source filter and page.** A source-filtered page is filled
  before it is cut on lexical, hybrid and canonical search (hits of other
  vocabularies no longer push the best match of the requested one out of
  a `count=1` page); a semantic fetch starts at three times the count and
  grows, bounded, until the filter has its rows; `sources` ×
  `result_types` = ∅ answers `[]` without loading the semantic engine.
  In every mode an explicitly empty `sources` (`[]`, `['']`), a bare
  string or a non-string entry is refused, and a `result_types` that is
  not a string or a sequence is a named `TypeError`. CLI `search
  --sources` / `--result-types` split on commas and refuse a value with
  no usable name.
- **Extraction.** The lexical mode's default floor is `probable` (it was
  the configured `certain`); semantic and hybrid keep `certain`; an
  explicit `min_grade` wins in every mode, and
  `MEDTERM4DS_EXTRACTION_MIN_GRADE` is read on the batch path too. A NER
  label is read stripped and a comma-separated string is split. `$extract`
  with `text` as `valueInteger` answers 400; `format=annotated` refuses
  CSV / JSONL output.
- **Input validation on the Python API.** `validate_source_sab` /
  `validate_code_nonempty` and every service that calls them (lookup,
  mapping, resolution, patient-friendly, optimize, discovery, name search)
  refuse a lone UTF-16 surrogate with a named `ValueError`. `CodeRef.
  from_pair` raises a named `TypeError` for anything but a 2-item
  sequence; `terms.lookup(None)` raises `TypeError`; a call on a closed
  `Terminology` raises `RuntimeError`. `drugs_for_indication` validates
  `relationship_types`, `limit ≥ 1` and `max_depth` 0..8 by name;
  `descendant_depth` is 1..3; `discover` with a code refuses a source the
  database does not carry; `iter_concept_map(target_source=...)` refuses a
  registered code-system name and `terminology_search` / `cross_reference`
  refuse a `sources` / `to_sources` that is not a sequence (a generator or
  a set no longer serves). In a batch, one invalid element is a not-found
  row and one WARNING; a single invalid ref still raises.
- **FHIR.** `$lookup` merges the patient-friendly artifact files of one
  source (a code in two files logs a WARNING), skips a non-regular file,
  emits no property for a whitespace-only value, never emits
  `canonical-code` without `canonical-system`, and answers for the ATC
  OID and for `http://www.nlm.nih.gov/research/rxnorm` (the advertised
  RxNorm URI is unchanged). `$translate` to a target the database lacks
  answers 400 (it was 500); POST `$translate` refuses unknown query
  parameters. ValueSet `$validate-code` refuses a malformed `date` with
  400 and accepts `version` / `systemVersion` as no-ops in a batch like
  on the route. `$closure` without a `name` answers 400 on both paths. A
  batch entry whose url does not parse is one 400 entry; an empty batch
  response has no `entry`; a batch `$expand` entry accepts a Parameters
  `valueSet` body. Request bodies carrying a lone surrogate as raw CESU-8
  bytes answer 400.
- **CLI.** `bulk map` / `conceptmap mapping` refuse a target source the
  database lacks with one `Error:` line before any output file;
  `--source` / `--code` with a non-UTF-8 argv byte is a clean `Error:`
  line. `data prepare-derived` stamps `terminology_release` in the
  manifest.
- **The DuckDB range admits 2.0.1: `duckdb>=0.9.0,<2.0.2`** (was
  `<2.0.1`). The earlier cap mirrored fhir4ds, whose DuckDB extension needs
  an exact version; medterm4ds loads no DuckDB extension, so it follows
  fhir4ds to the latest patch of each minor line. The CI matrix now runs the
  full suite on 1.5.6 and 2.0.1 (it ran on 1.5.5, 1.5.6 and 2.0.0), so an
  install of medterm4ds and fhir4ds resolves one DuckDB. 1.5.5 and 2.0.0
  are no longer tested. The floor is unchanged.
- **`torch` is capped below 2.14** (`torch>=2.0.0,<2.14` in the `search`,
  `all` and `dev` extras). torch 2.14 removes `torch.jit.script`, which
  the GLiNER model load path uses. The cap goes once GLiNER supports
  torch 2.14; the development lock is unaffected.
- **A semantic search with a source filter fetches what the filter
  needs.** It fetched a fixed three times the requested count and applied
  the filter afterwards, so hits from other vocabularies could push the
  best match of the requested vocabulary out of the page (`count=1`
  returned nothing where `count=5` found it). The fetch now starts at
  three times the count and grows, bounded, until the filter has its rows.
  Internal callers that ask for several times a page keep that over-fetch.

### Fixed

- **Enrichment contract.** `declared_source_version` is recorded, never
  compared: the finding codes `declared_version_differs` and
  `mapping_targets_truncated` no longer exist. `EnrichmentResult.from_dict`
  round-trips an `invalid_code` result. `terminology_snapshot` compares
  `terminology_release`; **a database prepared before this release answers
  `unverified` until `data prepare-derived` is re-run**, and a
  `manifest_mismatch` finding appears after a terminology release flip
  until the rebuild.
- **Hierarchy.** An edge counts when both codes are active (UMLS hangs
  part of the ICD-10 hierarchy on a suppressed atom of an active code, so
  true pairs answered `not-subsumed`); the walk keeps one row per concept
  and depth and stops at the true depth of the hierarchy, cycles
  included (one code's ancestors at depth 40 reached 23 GB and now answer
  in under a second, whatever `max_depth` asks); `get_ancestors_bfs` rows
  carry the BFS layer as `depth`. CDC CPT↔CVX mappings carry the engine's
  preferred terms; `get_code_ttys` lists the lookup's atom first;
  `resolve_df([])` carries the 19 record columns.
- **Patient-friendly names over `connect_remote` keep the caller's
  `resolve_mode`** (the server ran its own copy in `active_only`), and a
  remote miss row reads `name=""`.

## [0.0.17] - 2026-12-14

### Added

- **`MEDTERM4DS_ANCESTOR_FALLBACK`** says where the ancestor fallback of a
  canonical search takes its rows. `prepared` (the default) reads the
  prepared closure table; `auto` walks the raw UMLS tables when that table
  is absent; `off` disables the fallback. An unknown value is refused by
  name.

### Fixed

- **A canonical search or an extraction failed on `lookup.duckdb`.** When
  no anchor matched a query directly, the fallback for broader matches read
  a table that only `data build-duckdb` writes, and a language column that
  neither database builder writes. On the database `mt.connect()` builds by
  default (and the one the terminology demo Space ships) that raised an
  error from Python and answered 503 from the FHIR server; on a fresh
  database from `data build-duckdb` it raised a binder error. Both cases
  now answer. The connection the fallback opens is closed on every path.
  With the default setting a database without the prepared table answers
  no broader matches (one warning says why); `auto` turns them on.
- **The SNOMED hierarchy was inverted on `lookup.duckdb`.** Where the raw
  UMLS tables are read (`lookup.duckdb`; any database without the prepared
  hierarchy tables), `parents`, `children`, `ancestors`, `descendants`,
  `$subsumes` and the `is-a` expansion returned every child as a parent as
  well: type 2 diabetes had 24 parents and the same 24 children, and
  `$subsumes` answered `subsumes` in both directions. Parent and child are
  now told apart by the direction of the row. Other vocabularies that keep
  their hierarchy in the mirrored broader/narrower rows (VANDF, MMSL, UWDA
  and similar) had the narrower half returned as parents and are corrected
  by the same change.


## [0.0.16] - 2026-12-13

### Added

- **The athena concept map (FHIR system + code to OMOP `concept_id`) as one
  Parquet file.** The file is a bulk export of the map behind `$translate` on
  `urn:medterm4ds:athena-conceptmap`; it is served outside `/fhir` and is
  not a resource read (FHIR R4 cannot page a resource this large).
  `medterm4ds.services.athena.build_concept_map_parquet(con, path)` writes
  one row per FHIR system and code (`source_system_uri`, `source_code`,
  `concept_id`; sorted, zstd), and `concept_map_metadata` describes the
  file and the snapshot it was built from. Its rows are exactly the
  answers of the athena `$translate`, so the file and the operation cannot
  disagree. The terminology demo Space builds the file at start and serves
  it: `GET /athena/concept-map` returns the descriptor,
  `GET /athena/concept-map/<release>.parquet` the file (byte ranges and
  `If-None-Match` lists/weak ETags are honoured; a URL that names another
  snapshot release is refused with 404). The cache sidecar records the
  vocabulary selection that built the file so an older build is rebuilt
  rather than served stale, and stale staged files are swept by age rather
  than container process id.
  The descriptor lists only the vocabularies the file holds rows for,
  with the row count per system; a vocabulary without rows (CPT4, which the
  snapshot leaves out for licence reasons) is named as absent instead.
- **`translate_athena_concept(con, system_uri, code)`**: the answer of the
  athena `$translate` for one code, for callers that do not go through
  HTTP.
- **Cut-at-depth and truncation signals**: `CodeResolution` now carries
  `candidates_truncated` when more than 25 candidate replacements exist;
  `ancestors` logs a warning on Python and CLI (`bulk hierarchy` emits one
  summary warning per run) and returns `truncated` on MCP when any seed has
  ancestors past `max_depth`; capped closure tables report
  `incomplete: true`.
- **Search `result_types` on the client facade**: `Terminology.search(...,
  mode=..., result_types=...)` now forwards `result_types`, and MCP/CLI
  search honour `result_types` across modes.

### Changed

- **The default terminology release is 2026.12.9.1** (was 2026.11.14.2). It
  adds bare `CMP` on the comprehensive metabolic panel and bare `BMP` on the
  basic metabolic panel. The encoder space and the render policy are
  unchanged, so no other artifact moves. Set
  `MEDTERM4DS_TERMINOLOGY_RELEASE` to stay on the previous release.
- **Bare "BMP" returns the basic metabolic panel first.** The abbreviation
  is on both the lab panel and the ATC class of bone morphogenetic proteins,
  which tie on score; the tie rule used to put the drug class first. For this
  one surface the panel now comes first, with the drug class still returned
  right after it. Every other tie keeps the existing type priority.
- **`$lookup` for an unknown code answers HTTP 400.** FHIR R4 shows the
  case as an error: 400 Bad Request with an OperationOutcome whose issue
  code is `not-found`. The operation answered 200 with that same
  OperationOutcome, so a client that branched on the status took a missing
  code for a hit. The body is unchanged; a batch entry carries the 400 and
  the outcome in its own response. `$validate-code` is unchanged: there an
  unknown code is a successful answer of `result=false`.
- **A `Terminology` instance is safe when several threads use it.** The
  facade holds one database connection, which keeps one result set at a time;
  overlapping calls used to return rows of another call or raise. Every public
  method now serves one call at a time per instance (a re-entrant lock owned by
  the instance: a method may call another of the same instance, and two
  instances never wait for each other). Callers that need parallel queries
  still open one instance per thread.
- **Extraction no longer codes a lab mention as a medication.** A mention
  is first searched within its label's categories and, when nothing clears
  the grade floor, again with no category constraint. Through that second
  search a lab abbreviation with no lab anchor was coded as the best anchor
  of any category: "CBC and CMP drawn." coded CMP as the chemotherapy drug
  cyclophosphamide. The second search now keeps two restrictions: a lab or
  vital-sign mention cannot resolve to a medication or drug-class anchor, and
  an immunization mention cannot resolve to a drug-class anchor. A dose
  denominator typed as a lab ("m2" in "500 mg/m2") is no longer coded as a
  lab. A mention that needs the second search still resolves through it.
- **The athena `$translate` and FHIR registry resolve more systems.** CVX
  (`http://hl7.org/fhir/sid/cvx`), ICD-9-CM and ICD-9 Procedure
  (`http://hl7.org/fhir/sid/icd-9-cm`), ICD-10
  (`http://hl7.org/fhir/sid/icd-10`) and NDC
  (`http://hl7.org/fhir/sid/ndc`) are registered in `SYSTEM_TO_FHIR_URI`
  with their OID aliases, display names and `ICD-9-CM` source alias.
  `DEFAULT_VOCABULARIES` for `data ingest-athena` and ConceptMap exports
  now matches the full mapped vocabulary table (adding CVX, ICD9CM,
  ICD9Proc, ICD10 and NDC; the CPT licence gate is unchanged).
- **A code carried by two concepts has one answer.** The athena
  `$translate` takes the standard concept first and then the lowest
  concept id; it took an arbitrary one of the rows. ICD-9 Procedure joins
  the native-identity vocabularies so its codes report `equivalent` like
  its siblings.
- **`$subsumes` walks upward from the candidate descendant** instead of
  enumerating all descendants of a broad top-level ancestor (cutting broad
  SNOMED `$subsumes` latency from ~37.5 s to ~0.2 s while keeping identical
  results).
- **Explicit input bounds**: patient-friendly `max_depth` is capped at `5`
  across Python, CLI, MCP and REST; search `count`/`limit` is capped at
  `MAX_SEARCH_COUNT` (`200`) across Python, CLI, MCP and FHIR; an empty
  `optimize` code list now raises a validation error on every surface
  including REST (`400`); `MEDTERM4DS_SOURCES` with no served sources in
  the database is refused at server start instead of reporting ready.
- **`optimize(output_format="flat")` no longer emits excluded codes as
  includes**: when a compact rollup would require exclusions, `flat` lists
  the covered codes individually rather than dropping the exclusion.
- **Obsolete SNOMED `moved_to` links are no longer treated as clinical
  replacements**: those codes resolve as `historical` instead of pointing
  to Extension Namespace placeholder concepts.
- **The terminology demo Space takes port ranges in `DEMO_ALLOWED_ORIGINS`**
  (`http://localhost:5170-5179`), so local test suites can run on any port of
  a range. Exact entries still work. An entry that is not a well-formed origin
  stops the Space at start instead of matching nothing.

### Fixed

- **The athena `$translate` refused HCPCS.** The vocabulary table held the
  HCPCS OID while the operation looks a system up by its canonical URI.
  The table now carries `http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets`;
  the OID is still accepted as an input.
- **Canonical search ancestor fallback was dead whenever `MEDTERM4DS_DB`
  was set** (including the terminology demo Space): passing `config=None`
  to `duckdb.connect` raised a `TypeError` that was swallowed. Omitting
  `config` when no thread pin is set restores `broader` fallback matches.
- **Extraction false positives and parity**: bare verb predicates
  ("insulin injected.", "lisinopril prescribed.") are no longer coded or
  glued onto their subjects, while real single-token findings
  ("jaundiced", "infected", "Paralyzed", "fatigued", "confused",
  "Bruised", "Ulcerated") and short `-eed` nouns ("bleed") stay coded;
  lower-case common words matching bare all-caps acronym surfaces
  ("left arm" → `ARM` Anorectal Manometry) are capped at `possible` and
  derived fallback queries keep their label constraint; batch and single
  extraction now agree on slash-separated mentions ("CBC /CMP drawn.");
  `annotated` output links concepts by span offsets; split unit fragments
  ("dL") pass through the mention filter.
- **Search and extraction startup & thread safety**: lazy loads in
  `SearchService` use per-resource locks plus a single-flight release
  resolution lock so warm lexical searches no longer wait behind a cold
  semantic load; `NlpPipeline` builds into locals and publishes `_nlp`
  last; a bad `MEDTERM4DS_EXTRACTION_MIN_GRADE` warns at import instead of
  breaking `import medterm4ds` for every surface; library source names
  (`SNOMED CT`, `RXN`, `ICD-10-CM`) work in every search mode.
- **NDC resolution and hierarchy**: FHIR `$lookup` of an NDC now returns
  the resolved RxNorm system and code (which passes `$validate-code`);
  `resolve` honours `resolve_mode` across all surfaces; `hierarchy` and
  bulk ancestor exports translate NDC seeds cleanly; historical lookup
  uses the `best_atoms` preferred rank when prepared tables exist; the NDC
  digit check accepts ASCII digits only.
- **Patient-friendly names and `$lookup` properties**: `$lookup` emits
  each property code once (engine `tty` wins), omits empty artifact
  strings, strips lone surrogates before XML rendering, discovers
  artifacts for all registered systems, and degrades only on
  `duckdb.Error` in the six prepared resolvers; sources without a custom
  strategy (ATC, MSH, OMIM, ICD10) return their preferred term instead of
  the raw code.
- **FHIR surface, batch parity and multi-app isolation**: JSON bodies
  carrying lone surrogate escapes (values or keys) answer `400` on FHIR
  and REST instead of `500`; POST and batch `$translate` merge query and
  body parameters (body wins) and batch `$translate` requires
  `targetSystem`; batch `$subsumes` derives `system` from `codingA`/`codingB`;
  batch `$closure` rejects unknown parameters; batch entry paths are
  percent-decoded; requests arriving during startup or shutdown answer
  `503` without freezing the event loop; each FHIR app owns its own athena
  connection and stops without clearing another live app's closures or
  search service; the demo Space warms the canonical family best-effort so
  lexical, hybrid and `$extract` remain ready.
- **Discovery, staging and client boundaries**: `code_ttys`, `discover`,
  `cross_reference`, `search_athena_concepts` and `get_athena_*` validate
  inputs, cap limits and escape `ILIKE` wildcards; `search_names` caps its
  not-found diagnostic; `recover_parked_dir` re-checks completeness before
  removing a remnant; `Terminology` methods accept generators and lists of
  integer codes while rejecting dicts, booleans and floats with a named
  `TypeError`; remote `optimize` returns `covered_codes` matching the
  local engine.

## [0.0.15] - 2026-11-30

### Added

- **Opt-in thread-pool pinning**: `MEDTERM4DS_NATIVE_THREADS=N` pins the
  torch (intra- and inter-op) and faiss thread pools, sizes the DuckDB
  connections medterm4ds opens itself, and forwards the value to
  `OMP_NUM_THREADS` / `MKL_NUM_THREADS` / `OPENBLAS_NUM_THREADS`. Unset or
  `0` pins nothing, as before the knob existed. It bounds thread
  oversubscription when several processes share a machine; it is not a
  stability measure (it costs wall time: ~45% in one benchmark with three
  concurrent legs). Separate from `MEDTERM4DS_THREADS`, which sizes DuckDB
  for the bundled apps.

### Changed

- **`transformers` 5.x allowed** (`>=4.30.0,<6`, was `<5`), gated on the
  full suite before the change. The old cap came from gliner 0.2.27, whose
  extraction scores collapsed on transformers 5 [287f00e]; gliner 0.2.30
  does not. Tested: search, hybrid, canonical and API on transformers
  5.15.0 / torch 2.7.1 / faiss-cpu 1.14.3 / numpy 2.2.6 /
  huggingface-hub 1.27.0 (Python 3.10); extraction on transformers 5.15.0
  + gliner 0.2.30 (Python 3.13, spaCy 3.8; full suite 9,567 passed,
  0 failed); and the full suite on transformers 5.20.2, the version a
  fresh install resolves today under `<6`, with gliner 0.2.30 /
  huggingface-hub 2.5.0 / tokenizers 0.23.3 (Python 3.13; 9,576 passed,
  0 failed). uv.lock changes only in the specifier: it still resolves
  transformers 4.57.6 + gliner 0.2.28.

### Fixed

- **An empty `HF_TOKEN` no longer breaks Hugging Face downloads.** The
  value was passed to the hub raw, so `HF_TOKEN=""` became the token `""`
  and went on the wire as `Authorization: Bearer ` (nothing after the
  space). huggingface-hub 0.x sent it; huggingface-hub 1.x (the line
  transformers 5 requires) rejects it on every request, so a fresh install
  could not provision its models and `$search` answered 503. Typical
  trigger: a CI pipeline that injects an unset secret as an empty string
  (`HF_TOKEN: ${{ secrets.HF_TOKEN }}` in a fork). Empty now means no
  token. [5cf7431]
- **An interrupted `data cache-refresh --terminology` no longer leaves no
  active release.** The refresh renames the active release to
  `.stale-<release>-<pid>` before its multi-GB download and renamed it back
  only from an `except Exception` handler, so a Ctrl-C (KeyboardInterrupt)
  or a kill left nothing active: the next search fell back to the legacy
  layout (a `ManifestError` against the serving embedding space) or started
  the whole download again. The release is now put back on any exit, and
  readers (`terminology.resolve`, `terminology.download`, and the refresh's
  own layout detection) first restore a release left by a refresh whose
  process no longer exists, dropping that refresh's partial download. A
  refresh that is still running is left alone. On Windows a leftover is
  never restored (the process check is POSIX-only).
- **Extraction installs on Python <= 3.11.** The extras that pull in
  medspacy (`extraction`, `all`, `dev`) now pin
  `numpy<2; python_version < "3.12"`. medspacy resolves spaCy 3.7 there,
  whose wheels are built against NumPy 1.x, and a resolver that maximizes
  NumPy pairs it with thinc 8.2.4, the last release that does not cap
  NumPy: consistent on paper, but `import medspacy` fails at runtime with
  "numpy.dtype size changed". With the pin a fresh resolution takes numpy
  1.26.4 and thinc 8.2.5. Extraction tests (313) pass on Python 3.10 with
  transformers 5.15.0 / torch 2.7.1 / faiss-cpu 1.14.3 / gliner 0.2.30.
  uv.lock changes only NumPy below 3.12 (1.26.4); 3.12 and up keep 2.4.6.
- **A failed `data prepare-derived` is no longer reported as current.** The
  command recorded the prepared-schema version in the manifest before it
  built the tables, and `--replace` drops the previous schema first. A
  builder that failed, or a run that was killed, left a half-built schema
  whose manifest said it was up to date, so the runtime enabled the
  prepared paths on it. The version is now written only after every table
  was built. Until then the manifest carries a `building:` marker, which
  the runtime reads as stale: prepared paths stay off and one warning says
  to rebuild. [28a4977]
- **A blank `MEDTERM4DS_SOURCES` no longer starts a server with no
  sources.** `MEDTERM4DS_SOURCES=""` (a CI pipeline that injects an unset
  variable as an empty string) or `","` gave the MCP, API and FHIR servers
  an empty source list: the cache was built with nothing in it and every
  lookup answered not-found, with no error. A blank value now means the
  default inventory. [84cb35b]
- **A failed `prepare_cache` no longer leaves a half-built cache.** When a
  statement failed midway (for example out of memory while building the
  relationship table), the new code table and an empty relationship table
  stayed in place: lookups kept answering, every hierarchy answer was
  silently empty, and a retry failed with "mrconso already exists" instead
  of the real cause. The temporary tables are now removed on any exit and
  the cause is raised again. `prepare_cache` also normalizes source names
  (`snomed` is `SNOMEDCT_US`), refuses an empty list, warns about a
  requested source that has no codes in the database, and defaults to the
  same inventory as the servers, so ATC is served through it. [15ec179,
  680a401]
- **A blank `MEDTERM4DS_*` pin means unset.** An exported-but-empty
  variable was read as an empty value by the pins that did not go through
  the shared helpers. `MEDTERM4DS_HF_REVISION=""` made the cache directory
  the cache root, so an artifact cache from before revisions had
  directories was used as if it were a revision, without the warning that
  exists for it, and the terminology release was never fetched.
  `MEDTERM4DS_HOME=""` moved the database cache to the working directory,
  `MEDTERM4DS_LAYOUT=""` turned the terminology layout off, a blank memory
  profile failed the servers at startup, and a blank
  `MEDTERM4DS_FHIR_API_PORT`, `MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS` or
  `MEDTERM4DS_NER_THRESHOLD` crashed the import. All of these now read as
  unset. `MEDTERM4DS_NER_MODEL_REVISION` keeps its meaning: empty disables
  the pin. [7586cd0]
- **Staging directories left by killed downloads are removed.** Every
  download stages into a directory named with its process id. A killed
  process cannot remove its own, and nothing else did, so each one stayed
  on disk (a partial model download is gigabytes). The split-layout
  download also left its staging directory behind on an ordinary failure.
  Each download now removes the staging directories of processes that no
  longer exist before creating its own, and cleans up its own on failure.
  The associations and athena snapshots get the recovery the terminology
  release already had: a release parked by a refresh that was killed is
  put back by the next reader. A parked terminology release that is
  superseded is removed instead of staying behind as an orphan, and a unit
  name containing glob characters is now found. [56f7902]
- **`optimize` checks its `relationship` argument.** Any string was
  accepted and echoed in the result. Only `isa` selects a hierarchy, so
  `is-a` (the FHIR spelling) and any typo returned every input code as its
  own rule with reduction 0.0, which looks like an input without a
  hierarchy. `is-a` is now accepted for `isa`; any other value must exist
  as a relationship of the source in the database, otherwise it is a
  `ValueError` that names the value. The CLI help and the MCP and REST
  descriptions say so. [2e9d4a5, 8a45dda, bf424b0]
- **`optimize` reports input codes that are not in the source.** Such a
  code (a typo, or a code with a space around it) is kept as its own
  include rule, because an optimizer must not drop a code; it now also
  logs one warning that names the codes. The result is unchanged.
  [b1cc31d]
- **Engine settings.** `memory_limit` without a unit (`512`) was accepted
  and failed when the connection opened, with a DuckDB parser error; it is
  now a `ValueError` at the boundary. A `temp_directory` that contains an
  apostrophe opened the connection instead of failing on the malformed
  statement. [9bb9b20, bcaa9cc]
- **Mappings report each same-CUI target code once.** The prepared
  crosswalk tables hold one row per target atom, and every reader mapped
  rows one to one. A target concept with six active atoms (ICD-10-CM E11
  to SNOMEDCT_US 44054006) came back as six identical mappings, `$translate`
  emitted six identical matches, and `max_results_per_code` was spent on
  duplicates. [f5bc8e0]
- **A historical lookup keeps the atom's term type.** A lookup with
  `resolve_mode="historical"` returned `tty=None` for an obsolete atom that
  has one (the RxNorm brand 128793, "Vicodin", TTY BN). [0898e04]
- **`bytes` is rejected as a code.** `lookup("SNOMEDCT_US", b"44054006")`
  was accepted as a sequence of codes and answered with one not-found row
  per byte. It now raises `TypeError`, as an integer code already did.
  [e6f84e9]
- **The source labels `ICD-10-CM` and `ICD-10-PCS` are accepted.** The
  official hyphenated spellings were missing from the label map, so they
  were silent not-founds on the Python surface while the FHIR surface
  accepted the canonical URIs. [7074e45]
- **The hierarchy service rejects empty and URI-form sources and empty
  codes.** It answered a success-shaped `[]` where lookup, mapping and
  patient-friendly raise, and logged "prepared tables stale" for the
  source `''`. An unknown but well-formed source still answers `[]`.
  [0b53b2b]
- **`$lookup` survives a malformed patient-friendly baseline file.** A
  well-formed JSON file whose top level is not an object was reported as
  loaded at startup, and every `$lookup` for that code system then failed
  with a text/plain 500. A non-string `canonical_system`, `name` or `tty`
  in an entry did the same. The loader now requires a code-to-entry object
  and otherwise reports the source as missing, with a warning that names
  the file. [332d0eb]
- **`patient_friendly` says what `max_depth=0` still returns.** `max_depth`
  bounds the broader-hierarchy walk only. The RxNorm group/ingredient
  ladder does not read it, so an RxNorm brand still answers at match depth
  3. The service warning, the CLI warning and both help strings promised
  "exact/same-CUI matches only". Wording only; no behaviour change.
  [4101cee]
- **`Terminology.search` forwards the caller's filters.** `tty_filters` was
  dropped, so a caller asking for preferred terms got unfiltered rows with
  no signal, and an explicitly empty `sources` was turned into "every
  vocabulary". An empty `sources` now raises as the service does. A TTY
  filter together with an intelligent mode (`lexical`, `semantic`,
  `hybrid`, `canonical`) raises: those modes match codes, not atoms.
  [41f3b3c]
- **Unknown result types are rejected in every search mode.** Lexical,
  semantic and hybrid search intersected unknown names away and returned
  an empty result, so `result_types=["bogus"]` was indistinguishable from
  "no match" while canonical mode raised. One request drew opposite
  verdicts on `$search`: 200 with `total=0` on lexical and hybrid, 400 on
  canonical. All modes now raise a `ValueError` that names the valid
  types. [713d74f]
- **`medterm4ds search` canonicalizes displays when `MEDTERM4DS_DB` is
  set.** The engine settings were read from arguments the search parser
  does not define; the error was swallowed and results shipped the raw
  index display, which is the matched atom text (several codes all read
  "Metformin"). [de7f07b]
- **LOINC surrogate codes stay out of name search.** `MTHU*` codes are
  UMLS-assigned stand-ins for unpublished LOINC parts, not LOINC codes.
  The implicit `http://loinc.org/vs` expansion already excluded them;
  name search still offered them, so 8 of the first 100
  `$expand?filter=creatinine` results were not LOINC codes. Other
  vocabularies' `MTHU` codes are untouched. [c5b60fb]
- **TTY filters are validated.** `tty_filters=[]`, `[""]` or `" , "`
  silently returned unfiltered results, and an unknown TTY returned an
  empty result that looked like "no match". A filter with no non-blank
  entry now raises `ValueError`, and so does a filter none of whose TTYs
  exist in the database (the error names them). A TTY that exists but not
  in the selected vocabularies is still a real empty result. [c743d02]
- **Discovery validates its arguments.** An explicitly empty source filter
  (`sources=[]`, `""`, `" , "`) returned an empty result where an unknown
  source raises. A source given as a FHIR URI or OID got a generic "not
  found"; the message now says a UMLS source abbreviation is expected. A
  float, boolean, string or `None` passed as `query`, `limit` or
  `per_source` was compared or failed deeper down; it now raises
  `TypeError` at the boundary. This covers source stats, sample codes,
  name search and cross-reference. [b1784e8]
- **`discover` and `cross_reference` validate their arguments.**
  `cross_reference(to_sources=[])` fell through to the default targets, an
  unknown `from_source` returned an empty success, and `mode=None`
  crashed. `discover` accepted a float `depth` or `limit`, and an unknown
  code came back as the root of the result as if it existed; the root is
  now the usual missing-code shape (null fields) with no descendants.
  [31e385f]
- **Sources without hierarchy rows are no longer called stale.** The
  prepared-table gate logged "stale or partial; rebuild" on every hierarchy
  call for CVX, whose strategy declares no hierarchy, and for HCPCS, which
  declares one but has no hierarchy rows in UMLS 2026AA. Rebuilding cannot
  add rows to either. The warning now fires only when the raw relationship
  table holds hierarchy rows for the source that the prepared table lacks.
  [6d4d22d]
- **One over-long mention no longer fails the whole `extract` call.** A
  mention longer than the search query limit (a pasted URL or blob that
  the model typed as an entity) raised the search layer's query-length
  error for the whole document: Python raised, and FHIR `$extract`
  answered 400 for a text well under its own size cap. Such a span cannot
  resolve and is now dropped like any other unresolved mention. [072b322]
- **`result_types` is a hard filter in every extraction mode.** In the
  lexical, semantic and hybrid modes a `result_types` made only of names
  the category indexes cannot serve (`drug_class`, `symptom`, `vital`) was
  intersected to an empty set and the filter silently skipped:
  `result_types=["vital"]` returned drugs and diagnoses. Such a request
  now raises `ValueError` naming the served categories, as the search
  surface does. [af665cb]
- **`extract` validates per-call `ner_labels`.** An empty list reached the
  model as its own `IndexError` on Python and MCP, and a blank label was
  accepted and left the mention's vocabulary unconstrained. The labels
  must now be a non-empty list of non-blank strings. `None` keeps the
  pipeline defaults and a bare string is the single-label form. [b2d1961]
- **The default code sample works on a partial database.** `sample_codes()`
  with no sources (Python, MCP, REST and the CLI) asked for the whole
  standard inventory and failed on every source the database lacks
  (`source(s) not found in this database: 'HCPCS', 'CVX', 'ATC'`), for
  example on a database built from part of UMLS. It now samples the
  standard inventory as far as the database carries it, and a database
  with none of it from every source it has. An explicit `sources` list is
  checked as before.
- **The athena `$translate` answer names its target system.** Through
  `urn:medterm4ds:athena-conceptmap` each match carried `"system": "ATHENA"`
  in `match.concept`: an internal label, not a system URI. The map translates
  to `urn:athena:concept-id`, and the match now says so.
- **Cache and download repairs.** The interrupted-refresh recovery parsed
  the process id in a leftover's name with `str.isdigit()`, which is true
  for characters such as a superscript two that `int()` rejects, so such a
  directory next to an absent release aborted the recovery [575acda]. A
  blank string passed as the explicit athena token reached the hub as a
  malformed `Authorization` header on huggingface_hub 1.x [bba3f34]. The
  opt-in thread pin ran after `from gliner import GLiNER` had already
  loaded torch, so the variables it exports arrived too late for the
  OpenMP runtime that import had started [2094cbb].
- **The FHIR API answers an unreadable request body with a 400, never a
  500.** A `Parameters` body with `parameter: 5` or `parameter: null`, a
  parameter `name` that is not a string, `codeableConcept.coding: 5`, a
  `$closure` coding whose `system` or `code` is a number, or a `$expand`
  compose block with a null or non-string `system` reached the client as a
  bare `500 Internal Server Error` (`text/plain`), and the batch endpoint
  turned each into a per-entry 500. Every reader now goes through one
  boundary: such a member reads as absent and the request follows the
  operation's own missing-parameter path, a 400 `OperationOutcome`; a
  compose `system` that is not a string is a 400 that names the element.
  [2126e06]
- **`/fhir/metadata` advertises the address clients can call.** The
  advertised address is now the FHIR service base URL,
  `<scheme>://<host>:<port>[/prefix]/fhir`. Before, the HF Space (bound to
  `0.0.0.0`) advertised `http://0.0.0.0:7860`, a deployment behind an https
  proxy advertised the http scheme of the internal request,
  `implementation.url` stopped at the host although every REST interface
  lives under `/fhir`, and `TerminologyCapabilities.url` pointed at a path
  the server does not serve (it is now `<base>/metadata?mode=terminology`).
  `MEDTERM4DS_API_HOST` naming a server is advertised; a wildcard bind
  address, or nothing configured, advertises the request's own address,
  read through `X-Forwarded-Proto` and `X-Forwarded-Host` when a proxy set
  them. An unusable host (another scheme, a userinfo, a query, a missing
  host, a port out of range) or port (`MEDTERM4DS_FHIR_API_PORT` outside
  1-65535) is one named error at startup; before, a host with a path
  prefix produced `https://example.org/fhir:8001`, a bare `https://` failed
  with "not enough values to unpack", and the port was read three ways.
  The value is not repeated in the message, because a userinfo may hold a
  secret. [cddbf93]
- **The FHIR API refuses a body it will not read before parsing it.** A
  body in a media type the server does not read (XML, form data,
  `text/plain`) answered 422 `Parameter 'unknown': Input should be a valid
  dictionary`: the JSON parser's complaint about a request that had no
  parameter problem. It is now `415 Unsupported Media Type`. A body over
  10 MB (the REST facade's limit, now one shared value) is `413`; before,
  a 20 MB Bundle was parsed. Both are an `OperationOutcome` in the
  negotiated format. A batch Bundle carries at most 1000 entries (413
  above): each entry runs an operation in turn on the single database
  connection. [d69df0a]
- **Two FHIR refusals say what the request lacked.** A POST whose body
  failed validation was reported as a parameter the request never had
  (`Parameter 'unknown': Field required` with no body, `Parameter '42':
  JSON decode error` for bytes that are not JSON); the body is now named as
  the body. A path no route matches echoed the whole client-supplied
  resource type into the diagnostics (5,000 characters of path became
  5,198 characters of `OperationOutcome`) and called a supported type
  unsupported (`/fhir/metadata/` said `metadata` was not supported). The
  echoed type is bounded to 64 characters and a supported type name, or
  `metadata`, gets the path where it is served. [a7f580b]
- **Media-type parameters on `_format` are ignored.**
  `_format=application/fhir+xml; fhirVersion=4.0` asked for XML and was
  answered JSON: the value was compared whole, so a `fhirVersion` or
  `charset` parameter made the requested format unrecognised. The same
  string in `Accept` was honoured. Parameters are now ignored on `_format`
  as they are on `Accept`. [6027c63]
- **Only an address is taken from `X-Forwarded-Host`.** With no address
  configured, `/fhir/metadata` advertises the request's own address and
  reads it through `X-Forwarded-Host` behind a proxy. The header was used as
  given, so a value carrying a scheme and a path was advertised as
  `http://https://evil.example.org/x/fhir` and one carrying a userinfo as
  `http://user:pw@evil.example.org/fhir`. Only an authority (host, or
  host:port) is taken from the header; anything else is ignored and the
  request's own host is advertised. [f33a016]
- **`ValueSet/$validate-code` resolves the implicit value set URL of every
  code system.** FHIR R4 names the value set of all codes of a code system
  `<system-url>/vs`, and `$expand` resolves it for every advertised system.
  `$validate-code` did not: `http://snomed.info/sct/vs` was read as an
  intensional SNOMED URL with the root concept `vs` (400, "Unknown root
  concept 'vs'") and `http://loinc.org/vs` was called unresolvable. The form
  now scopes membership to the whole code system. [c3954df]
- **A method a path does not serve is reported as not-supported.** A
  request with a method the path does not serve (DELETE on an instance
  path, PUT on `/fhir/metadata`) answered 405 with issue.code `processing`
  and the text "Method Not Allowed". It is now `not-supported`, like the
  405 the read-only handlers issue themselves, and the text names the
  method, the path and the methods the path serves. [db4404a]
- **Advertised search parameters name their definitions.**
  `CapabilityStatement.rest.resource.searchParam` listed `url`, `version`,
  `name`, `title` and `status` without `definition`, which FHIR R4 requires
  for the standard parameters. Each now carries its canonical
  `SearchParameter` URL. [42c0ae6]
- **`$subsumes` is promised only for a code system whose hierarchy the
  database holds.** `TerminologyCapabilities` advertised
  `subsumption: true` from the source strategy alone, so HCPCS promised it
  on UMLS 2026AA, which carries no HCPCS hierarchy rows: every HCPCS
  `$subsumes` answers `not-subsumed`. The set is computed once at startup
  from the served database (the prepared `walk_edges` table, else the raw
  relationship table). [04f9de3]
- **The semantic search engine is created once under the service's lock.**
  `SearchService` checked for an existing engine and built one when none
  was found without holding its lock, so first-time searches that arrived
  together could each construct a SapBERT engine. The check and the
  construction now run under the same lock the index loads use. [d206e53]
- **`MEDTERM4DS_OFFLINE` is read as a boolean.** `0`, `false` and `no` all
  turned offline mode on, so an operator who asked for the network was told
  the cache was missing. The variable now takes `1/true/yes/on`; any other
  value means online. [2916138]
- **A `result_types` filter reaches the search before the list is cut.** In
  the lexical, semantic and hybrid modes `extract` fetched its five best
  rows over every category and filtered afterwards, so a filter whose rows
  ranked sixth or later returned nothing. The filter is now applied by the
  search itself, as it is on the search surface. A name the chosen mode
  cannot serve is refused before the model runs. [f3b877e, 21448b5]
- **`optimize` no longer reports valid codes as unknown on a prepared
  server.** The input checks read the shadow tables `prepare_cache` builds
  for its own sources, so for any other source the database seemed to hold
  no codes for it and every valid code was reported as not in the source.
  The checks read the raw tables. [ab1adbe]
- **A kept derived table is not stamped with a version it was not built
  for.** `data prepare-derived --no-replace` rebuilt nothing but recorded
  the package's schema version, so tables built by an older version read as
  current. The version row now keeps the version that built the kept tables
  and the report names them; a replace run stamps the new version. A run
  that rebuilds nothing also no longer marks a complete schema as being
  rebuilt when it is interrupted. [e25c6ab]
- **A cache swap parks the previous copy until the new one has landed.**
  The split layout's families and model units, and the legacy family
  refresh, deleted the live copy before moving the staged copy into place;
  a failure or a kill in between left no copy. The previous copy is parked
  under a recoverable name, restored when the move fails, and removed only
  afterwards; the next download puts back a unit a killed swap left parked.
  A parked unit is also put back behind an incomplete remnant, recovery
  tolerates a second process recovering the same unit, and a staging name
  with a number no process could own no longer stops every sweep. [6bd7cf6,
  eab3ab1]
- **A prepared connection keeps a shadow another engine built.** A failed
  `prepare_cache` dropped the three shadow tables whether or not it had
  created them, so a second engine on a prepared connection took the first
  engine's shadow away. Only the tables the call created are dropped. The
  default source inventory now lives in `core` (the engine no longer
  imports the service layer for it). [c704184, dafc39e]
- **FHIR: a code that is not a string is not a code.** A `Coding.code` or
  compose concept code of another type was converted with `str()`: a code
  of `{"a": 1}` became a contains entry, a coding whose code was a list was
  looked up as a code nobody sent, and a numeric excluded code became an
  exclusion key. Compose concept codes and displays of another type are
  refused with 400; the coding readers answer only for two strings.
  [9076b42]
- **FHIR: unreadable JSON is reported with the parser's reason.** A body
  that was cut short was reported as `Request body 16: JSON decode error`;
  it is now `Request body is not valid JSON: ...`. [58421e6]
- **FHIR: an https address without a port variable is advertised as
  written.** `MEDTERM4DS_API_HOST=https://fhir.example.org` was advertised
  as `https://fhir.example.org:8001/fhir`, a port no client reaches with
  TLS. A set `MEDTERM4DS_FHIR_API_PORT` is still appended. [ec31110]
- **FHIR: a patient-friendly artifact that is not UTF-8 degrades with a
  warning** instead of stopping the server with a traceback. [c6be230]
- **REST facade: bodies are bounded and refused before they are parsed.**
  The facade checked `Content-Length` alone, so a streamed body was parsed
  whole and a form body was answered 422 as if it were a malformed object.
  It now answers 413 over 10,000,000 bytes (declared or measured) and 415
  for a non-JSON media type, like the FHIR server. An unusable
  `MEDTERM4DS_API_PORT` is one named error. [562dcd1, e1ecec0]
- **A source-presence question is answered by a presence probe.** The
  default code sample and `cross_reference` counted a source's codes to
  learn whether the database carried it (a full scan for SNOMED CT); the
  local engine now answers from one memoized probe. The hierarchy checks
  share one memoized probe as well. [839a722, c704184]
- **`Terminology.search` accepts any iterable of names as `sources`**; an
  empty one is still refused. [0d9de9d]
- **`hierarchy_df()` walks the depth `hierarchy()` walks.** The two are one
  traversal in two shapes, but the DataFrame form still defaulted to one
  level where the list form (and every other surface) walks five, and it
  could not ask for retired concepts. It now defaults to 5 and accepts
  `include_retired`. [a3cc2cf]
- **`$translate` no longer hashes the whole atom table.** The reader that
  reports each same-CUI target code once joined `mt4ds.best_atoms` beside
  the filter on the edge table, so DuckDB built a hash table over all 18
  million atoms on every call: a `$translate` took 490 ms where it took
  305 ms before. The filtered edges now feed the join from a CTE (323 ms to
  342 ms). [e348a4e]

### Notes

- **An environment on Python <= 3.11 that already carries NumPy 2 cannot
  import medspacy until its packages are reinstalled under the pin above.**
  Upgrading medterm4ds alone does not change installed versions (the
  shared dev user-site is such an environment). Search and hybrid are
  unaffected.

## [0.0.14] - 2026-11-21

### Added

- **Athena serving (OMOP vocabulary)**: `$translate` on
  `urn:medterm4ds:athena-conceptmap` now answers from a pinned local
  Parquet snapshot of the Athena CDM vocabulary (no ingest step) when
  the engine DB carries no `athena_*` tables; table-backed DBs keep
  working unchanged. CPT content is excluded from snapshots by
  default (licensing); build via `scripts/build_athena_parquet.py`.
- **Associations `$translate`**:
  `urn:medterm4ds:associations-conceptmap` — condition ↔
  medication/lab/procedure associations from the published graph,
  `relatedto` equivalence, engine-canonical displays; Parquet-mirror
  bundles load through DuckDB when the release advertises
  `parquet_mirror` (JSON fallback for older tags).
- **Thread safety (FHIR4-22/FHIR4-23)**: native inference
  (SapBERT/GLiNER forward passes) and lazy index builds are
  lock-serialized; concurrent `$search`/`$extract` fan-out and
  caller-thread library bursts are safe in one process. Torch +
  DuckDB co-load in one process is a supported pattern (one thread
  per DuckDB connection).

### Fixed

- **Athena `$translate` source aliases (EV1404)**: the OID and
  trailing-slash spellings of the source system are accepted like
  every other operation (previously a 400).
- **Associations 503 handling (CR2-002)**: a drifted Parquet bundle
  reports a fail-loud 503 with the cache-refresh remedy instead of an
  unhandled 500.
- **Canonical index lazy init (CR2-001)**: double-checked locking —
  concurrent first consumers can no longer observe a partially-built
  canonical index (previously a transient result=false empty).

### Changed

- **DuckDB dependency range widened to `>=0.9.0,<2.0.1`** (was `<2`):
  DuckDB 2.0.0 is verified by the CI `duckdb-versions` matrix (full
  suite on 1.5.5, 1.5.6, 2.0.0). Unblocks consumers that default to
  duckdb>=2.0.0 (fhir4ds `v2[terminology]`/`[ner]` on py3.11+). The
  `<2.0.1` cap mirrors fhir4ds's temporary pin (DuckDB 2.0.1 enforces
  exact-version extension loading) for default-version parity across
  the two projects; lift once 2.0.1 lands in the CI matrix and
  fhir4ds ships per-patch 2.0.x extension slots.

### Notes

- POST `$translate` expects a JSON Parameters body (or use GET /
  batch Bundles); form-encoded POST bodies are rejected on every map,
  as in prior releases.
- Demo Space: origin refusals now carry an `X-Allowlist-Expected`
  diagnostic header; the default allowlist adds localhost:46201 dev
  origins.
## [0.0.13] - 2026-11-15

### Changed

- **Terminology default release 2026.11.14.2** (encoder space
  unchanged, `esp_f6c5c18d5f3ee3b5` — no model re-download): supersedes
  2026.11.12.2.

### Fixed

- **Extraction**: conjunction splits survive fused separators
  ("CBC /CMP" — the tokenizer fuses a space-then-slash into the
  following word, which previously dropped both concepts);
  qualifier-preserving conjunction bases — "history of CBC and CMP"
  keeps its qualifier part instead of resolving the stripped base;
  comparator-head variants strip identically on the pipeline and
  manual-span paths.
- **Search**: source aliases (SNOMED↔SNOMEDCT_US, RXNORM↔ATC,
  LNC↔LOINC) widen on lexical, semantic, and hybrid modes too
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
  resolve both parts everywhere; unknown-parameter guards cover every
  terminology operation's GET and POST routes; ValueSet `$validate-code`
  accepts the spec's `valueSet` parameter; malformed compose bodies
  (non-list `include`/`concept`/`filter`/`exclude`) return 400
  OperationOutcomes instead of server errors; `$lookup` validates date
  parameters.
- **CLI**: bulk hierarchy validates max-depth before creating any
  artifacts; athena ingest failures return clean errors; `extract
  --min-grade` defers to the service.
- **MCP**: bare-string code arguments are rejected instead of exploding
  into per-character codes; a directory passed as the database path
  fails with a named remedy.
- **Packaging**: installs without the extraction extra import cleanly
  (no spaCy requirement on the base/CLI/FHIR paths); the sdist manifest
  no longer lists content it cannot ship (`/scripts` — gitignored, so
  the entry shipped nothing).

## [0.0.12] - 2026-11-11

### Changed

- **Terminology default release 2026.11.12.2** (encoder space unchanged,
  `esp_f6c5c18d5f3ee3b5`): supersedes 2026.11.11.1, which carried a
  plain-`pain` anchor regression — bare "pain" resolves to the bare LOINC
  `Pain` (LP75331-6) anchor at 1.0 again, with "Chronic Pain" in the
  symptom-filtered set.
- **HF Space repointed to the terminology release layout**: the demo
  container provisions search/extract artifacts from
  `fhir4ds/terminology` releases (`MEDTERM4DS_LAYOUT=terminology` +
  `MEDTERM4DS_TERMINOLOGY_DIR` on the persistent volume) instead of the
  legacy per-dir pins; the Dockerfile no longer `COPY`s the gitignored
  `scripts/` tree (clean-checkout docker builds work again), and the
  unused `rank-bm25` requirement was dropped. Patient-friendly JSON
  reports still come from `joelmontavon/medterm4ds-data` (they are
  release reports, not terminology artifacts).
- **New `--version` flag** on the CLI (single-sourced from
  `medterm4ds.__version__`); MCP `health()` now reports `version`,
  terminology-release pinned/default source, and embedding-model-dir pin
  state.

### Fixed

- **Extraction correctness**: conjunction-split parts ("CBC with differential") no
  longer resolve to inverted ("WITHOUT Differential") anchors on any of
  the three paths; the legacy single-span canonical path now routes
  through the same tie rule / ConText lab override / qualifier-abstention
  logic as batches (same span can no longer resolve LAB alone and
  MEDICATION in a batch); W/O qualifier folding is case-insensitive
  ("CBC W/O Differential").
- **Canonical search**: `canonical()` alias hits now return the merged
  alias+embedding candidate list (deduped, count-capped) matching the
  batch path — `$search?query=HLD` returns the full page, not 1 row;
  `canonical_batch` runs the embedding-space consistency check and the
  group-dictionary pass it was missing; the ancestor-fallback source
  filter widens source aliases (SNOMED↔SNOMEDCT_US, RXNORM↔ATC,
  LNC↔LOINC) up front via one shared map
  (`core.normalize.SOURCE_SAB_ALIASES`).
- **FHIR**: `$extract` wraps service ValueError/RuntimeError as 400/503
  OperationOutcomes (was 500 text/plain); the LOINC SAB spelling in
  canonical artifacts no longer leaks as a raw `Coding.system` (mapped
  through the URI alias); the concepts-space check latch can no longer
  be permanently skipped by one transient failure.
- **CLI safety**: `data cache-refresh` stages downloads before swapping
  (an offline failure no longer deletes cache families and report
  success; a partial swap is detectable by a missing provenance
  marker); `--db` directory/missing paths, bulk numeric knobs
  (`--batch-size 0` etc.), and athena commands all fail with clean
  diagnostics; extract/search wrap RuntimeError cleanly; `--split` +
  `--terminology` are rejected as mutually exclusive.
- **MCP/Athena**: `athena_subsumes` refuses athena-less databases
  before the equal-ids short-circuit (no fabricated "equivalent");
  `athena_descendants`/`ancestors` validate limit/max_depth loudly;
  `discover` rejects out-of-range depth instead of silently clamping.

### Added

- Python version classifiers (3.10–3.13) in package metadata.
- Regression coverage across this release's fixes (unit + conformance
  suites; the full FHIR conformance suite now stands at 8124 passed /
  0 failed).

### Post-release hardening (2026-11-12)

Follow-up fixes shipped after the initial 0.0.12 publication. No API,
data, or version changes — the default terminology release is
2026.11.12.2 (the entry above originally stated 2026.11.12.1; corrected).

- **FHIR API robustness**: `$extract` GET and POST error paths return
  proper FHIR OperationOutcomes instead of failing as internal server
  errors; unknown query parameters on `$search` and `$extract` are
  rejected with a 400 OperationOutcome instead of silently ignored;
  whitespace-only `$extract` text returns 400; `$expand` tolerates null
  compose list fields (`include`/`concept`/`filter`/`exclude`) and null
  `coding` arrays in submitted ValueSets without crashing; batch
  `$expand` echoes `expansion.params` like the single-request path; an
  invented `contextTac` parameter is now classified as unknown while the
  spec's `contextDirection` is honored.
- **Canonical search determinism**: single-request canonical search no
  longer depends on index layout when candidates tie exactly at the
  count boundary (methotrexate resolves to the medication consistently
  at count=1, matching batch and larger-count results); vaccine-class
  twin concepts keep their class-anchor priority; tie detection in
  extraction shares one tolerance across layers, so last-digit float
  noise can no longer defeat the lab-override rule.
- **Extraction (NER) fixes**: Title-case "Without" (LOINC style) now
  triggers the without-qualifier inversion guard instead of bypassing
  it; "and/or" conjunctions resolve both parts ("CBC and/or CMP") with
  no wasted lookups; "w/o" and "w/" abbreviations are folded on both
  sides of the inversion detector.
- **Resolve/lookup validation**: `client.resolve()` and every consumer
  surface now share the same empty/whitespace source and code
  diagnostics — single calls fail loudly, batches isolate the bad entry
  with a warning; a batch containing one NDC code no longer flips
  active-only suppression for other same-source obsolete codes in the
  same batch; mapping lookups reject null or non-string entries with a
  clear error.
- **Terminology cache safety**: a failed `data cache-refresh` download
  restores the previous good release unconditionally (the good release
  can no longer be left stranded under a staging name); split-layout
  data downloads swap per unit, so a bad data-revision pin or a partial
  new-revision download cannot destroy sibling revisions; `--split` +
  `--terminology` together exit with a clean error; whitespace-only
  release/dir pins are treated as unset; a symlinked cache base
  directory fails with a clear error naming the path; the demo Space
  honors its terminology layout pin from first start.
- **CLI hardening**: a corrupt or non-DuckDB `--db` file fails with
  "is not a valid DuckDB database file" on every read command; queries
  against a database missing its derived tables now suggest the build
  command instead of a raw traceback; `--max-results-per-code` rejects
  zero/negative values before any work starts.
- **MCP tools**: `search_athena_concepts` checks that athena vocabulary
  tables exist before probing vocabularies; `health()` no longer runs
  database probes on the caller's thread and reports an athena-less
  database as absent rather than failing; evidence-domain tools
  validate query and limit inputs before any client construction (no
  work happens for rejected calls); non-string sources (e.g. a list)
  are rejected at the shared validation boundary; `athena_descendants`
  `max_depth` and `discover`'s canonical source are validated loudly.
- **Packaging/docs**: README release tag corrected to 2026.11.12.2,
  matching the default terminology release served by the code; package
  version metadata verified consistent; the demo container builds from
  a clean checkout.

## [0.0.11] - 2026-11-09

### Changed

- **Terminology default release 2026.11.08.1**: HCTZ resolves to the
  medication anchor (hydrochlorothiazide) and TMP-SMX / SMZ-TMP /
  SMX-TMP to sulfamethoxazole / trimethoprim — the LOINC lab-ingredient
  tie is broken in the published data (single ownership enforced).
  Obsolete-brand aliases from 2026.11.07.1 included (Glucovance, Vicodin).
- **DuckDB support matrix verified**: full suite green on 1.5.5, 1.5.6
  and 2.0.0. Default installs cap `duckdb<2`; 2.x is opt-in
  (`pip install --no-deps "duckdb>=2.0.0,<3"`) and covered by CI.

### Fixed

- **Leading qualifiers are a fallback query, not the primary one**
  (CR-301): `Left ventricular hypertrophy` no longer resolves to the
  generic `Ventricular Hypertrophy`, and `Upper respiratory infection`
  keeps its concept; `Bilateral pneumonia` still resolves via the
  fallback.
- **Composed-sibling parity**: `Bilateral pneumonia with
  sepsis.` emits both mentions — the sibling fallback now applies the
  qualifier variant per fragment.
- Corpora ratchet tooling moved to `tests/corpora/tools/` so clean
  checkouts keep `scripts/` absent (CI hardening/notebook skips work
  again).

### Changed

- **DuckDB support matrix verified** (2026-11-09): the full test suite
  passes unchanged on **1.5.5, 1.5.6 and 2.0.0** (9058 passed / 0 failed
  on each; also 1.5.3, the lockfile default). Default installs now cap
  `duckdb<2` — 1.x stays the supported default and **2.x is opt-in**
  (`pip install --no-deps "duckdb>=2.0.0,<3"`), covered by a new CI
  matrix job so the claim stays true.

## [0.0.10] - 2026-11-05

### Changed

- **Lexical orphan-surface pass is cached per index**. The
  pass rebuilt `f"{name} {friendly}"` and lowercased it per row on
  every query (180–256ms of pure string construction); it now builds
  `_orphan_surfaces_lower` once per index and pre-filters with a
  longest-token-first plain substring check. Lexical query latency
  180–256ms → 12–56ms.
- **`HYBRID_CANDIDATE_DEPTH` lowered 100 → 25**. A depth
  sweep (benchmarks/results_depth_sweep.md) showed retrieval quality
  flat from depth 10 to 100 while latency is depth-independent;
  25 keeps headroom. Hybrid $search latency ~360ms → ~130–170ms.
- **Lexical posting lookups are v3-index ready**. Exact
  alphanumeric posting keys are tried first (v2 pure ≥3-letter keys
  keep their self+stem dual lookup unchanged); the expensive
  surface-distance sort tier is computed only for rows reaching the
  cut (`_sorted_lazy_surface_tiebreak`, exact-equivalent by boundary
  tie extension); v3 keys not matching the v2 shape with df > 15% are
  pruned from scoring and fall to the orphan pass ('mg' at 40% df).
- **2-character alpha posting keys carry a casing guard**
  (Joel ruling: keep the postings). A 2-char alpha token ('mi', 'iv')
  only scores rows carrying it as-typed or uppercased ('(MI)'); with
  no corroboration the token falls to the orphan pass. Benchmark
  evidence on the v3 candidate indexes vs serving v2: hit@1 63.0%
  unchanged, FP 15.6% → 12.5%, hit@5 85.2% → 81.5% (single residual
  'Tylenol' combo-product case — optional model-side follow-up).
- Golden truth in benchmarks/fusion_benchmark.py accepts brand/product
  rows for brand queries (Joel ruling 2026-10-30: brand rows are the
  correct truth for brand queries).

### Known limitations

- **v3 df-prune ceiling is df-only** (fhir4ds peer review, 2026-11-05):
  a genuinely discriminative alphanumeric term with document frequency
  above 15% (an 'h1n1'-class term in a flu-heavy corpus) is pruned from
  posting-key scoring to the orphan surface pass, changing its rank. Not
  reachable on v2 indexes; revisit with an idf floor alongside the df
  ceiling when v3 serving accumulates real corpora (backlog card,
  v3-serving follow-up).
- `_typed_by_lower` is first-occurrence-wins: a query repeating a token
  in different casings ('mi MI') uses the first spelling for the 2-char
  casing guard. Edge-of-edge; tracked with the CR polish backlog.

## [0.0.9] - 2026-11-03

### Changed

- **Hybrid search is now reciprocal-rank fusion over the UNION of both
  systems' candidates**. The previous cascade (BM25 pool →
  SapBERT re-rank) made lexical recall a hard gate: BM25's tf-tie
  lottery could drop the semantic best row ('lisinopril 5mg' → the
  5mg-tablet row at 0.93 cosine) from the pool entirely. Ranking is now
  `sum 1/(10 + rank)` per system over the union of the per-system
  top-100; ties break by the unified surface key. Confidence
  (`match_grade`) is agreement-aware: `certain` requires BOTH systems to
  carry the row AND cosine ≥ 0.92; `probable` requires cosine ≥ 0.75 or
  a lexical exact-surface match at lexical rank ≤ 3; lexical-only rows
  can never be `certain` (single-evidence ceiling). Benchmark evidence:
  `benchmarks/results_fusion_benchmark.md` (hit@1 53.1% / hit@5 71.9% /
  FP@1 3.1% vs cascade 46.9% / 62.5% / 9.4%; weighted-sum fusion
  rejected — false positives 53–59%). The `score` field stays the
  calibrated underlying value (cosine when semantic saw the row, else
  normalized BM25) — two scales, documented per-row by `match_grade`.
- **Lexical ranking gains an exact-surface tier and unified
  surface-distance tie-break**, and **two-character acronyms and
  alphanumeric tokens are searchable**: tokens
  the index build digitized out of the postings (MI, PE, PT, HbA1c) are
  recovered by a surface pass over indexed names. Rows matched ONLY by
  that pass cap at `probable` — substring coincidences ('MS' matching
  'LC/MS/MS' mass-spec notation) must never grade `certain`.
- **Machine-specific path defaults are gone; one acquisition story**.
  `MEDTERM4DS_CACHE_DIR`-derived defaults resolve through
  `medterm4ds.core.paths` (single source; `~` in env pins expands);
  unset pins mean first-use auto-provisioning from the terminology
  release, and the FHIR startup banner now says so instead of telling
  operators to fix a 503 that would not happen.

### Fixed

- **Hybrid determinism**: the fused sort key now ends with `source`,
  making it a total order — code collisions across systems no longer
  resolve by hash-seed-dependent iteration order. Duplicate identities
  within one system's candidate list keep their best (first) rank.
- **Demo Space hardening**: the rate limiter keys on the
  proxy-appended `x-forwarded-for` hop (the first hop is
  client-supplied and was trivially rotatable to bypass the limit) with
  a key cap against memory exhaustion; a failed model warm-up now
  returns HTTP 503 from `/health` (previously 200 forever, invisible to
  health checks); `POST /fhir` batch envelopes join the model-warm
  gate; the demo web page reports transport errors (429/403/5xx) as
  errors instead of "no results", and its request abort/timeout wiring
  actually takes effect.
- **Public lookup DB gate hardened** (`deploy/scripts/
  verify_lookup_db.py`): the SAB universe must equal the public source
  list (CPT under any label fails), `mrsat` is scanned, 5-digit
  CPT-shaped codes under HCPCS must be zero, unexpected tables fail,
  and per-source row floors make a truncated extract fail loudly. The
  public export builds atomically (`.building` → rename) so an
  interrupted build can never replace a verified DB. (Empirically
  verified: UMLS 2026AA's HCPCS carries zero CPT Level I content — only
  Level II alpha codes and 2-char modifier codes.)

### Added

- **HF Spaces terminology demo** (`deploy/hf-spaces/terminology-demo/`)
  with a live demo page on the website: side-by-side search-mode
  comparison, clinical-note annotation, driven entirely by documented
  FHIR R4 operations. Public lookup export tooling
  (`deploy/scripts/export_lookup_db_public.py`) builds the
  CPT-excluded, open-licensed dataset for it.

### Known limitations

- Brand-name queries ('Tylenol') abstain on the atom surface — alias
  vectors live on the canonical surface; `canonical()` mode resolves
  them. Acronym recall for some expansions (ACS, eGFR → renal GFR labs)
  is bounded by the release index content, not by ranking.

## [0.0.8] - 2026-10-31

### Changed

- **Terminology release tags switched to `yyyy.mm.dd.N`** (per Joel):
  `2026.10.31.1` replaces the `v2026.11.x` scheme. Default release bumped
  to `2026.10.31.1` (canonical `.1341`, wave-9 folded,
  `cdb_2026_10_31@5adb4e8`, without-cpt variant).
- **Artifact source repointed to `fhir4ds/terminology`** (release
  layout): `<family>/<release>/` directories replace
  the `data/<revision>/` split layout and the `cdb_` prefix. Canonical
  concept search now loads `semantic/<release>/anchors.faiss` +
  `anchors_metadata.json` (the canonical family is JSON-only); per-category
  FAISS files are `<category>.faiss` and BM25 files `<category>.json`.
- **Embedding space `esp_468d01ebbab03648` admitted as the serving default**
  (v3-hybrid encoder; render policy `rp_1891c4cb719d`). The release model
  unit carries no manifest, so the space is verified by recomputing the
  content fingerprint (weights + tokenizer md5s) against the directory name
  and the release manifest — a mismatch is a loud `ManifestError`.
- **`mt.connect()` no longer downloads derived search artifacts from the
  retired `joelmontavon/medterm4ds-data` dataset.** Auto-provisioning now
  builds only `lookup.duckdb` (from the user's own UMLS RRF via the NLM
  UTS API); BM25/SapBERT/canonical artifacts self-download from the
  `fhir4ds/terminology` release layout on first use. The redundant
  `MEDTERM4DS_SEARCH_INDEX_DIR`/`_EMBEDDING_MODEL_DIR`/
  `_FHIR4PX_BASELINE` pins provision() used to set are gone (user-set
  values still honored).

### Fixed

- **Batch canonical resolve crashed under the terminology layout**:
  `canonical_batch()` (the extraction batch path) read metadata card
  fields (`anchor_system`/`anchor_code`/`patient_friendly_name`)
  directly, but the release layout's anchors metadata carries only
  `{canonical_id, name}` — every batch extraction resolve died with
  `KeyError`. The `canonical()` fallback chain (metadata → value_sets
  card fields) is now mirrored.
- **`data export-conceptmap` gate ordering and defaults**: the
  closed-enum vocabulary validation ran before the athena
  tables-present check (a table-less DB died with the raw
  CatalogException the check exists to prevent), and it fired on the
  DEFAULT vocabulary set — breaking export on any database ingested
  with a vocabulary subset. The presence check now runs first, and the
  enum gate applies only to explicitly supplied `--vocabularies`;
  the default intersects with the database's carried set.
- **Batch `$validate-code` dispatcher seam** (FA2/AS3, athena-batch3):
  unknown parameters are rejected, per-entry `wings` are validated, and
  `map_url` forwards to the Athena bridge when present — previously the
  batch envelope bypassed validations the direct route enforced.
- **Athena filters fail loud on unknown values** (AD1/AE1): the
  `athena-concepts` domain filter and `export-conceptmap` vocabulary filter
  now validate against the closed enum of legal values — wrong-case or
  unknown domains/vocabularies 400 with the legal set instead of silently
  returning empty results.
- **MCP `athena_*` tools name the remedy** (AM1): opening an athena-only
  database (no UMLS tables) reports the ingest command to run instead of a
  raw startup traceback.

### Added

- `MEDTERM4DS_TERMINOLOGY_{RELEASE,REPO_ID,DIR}` and
  `MEDTERM4DS_RENDER_POLICY_VERSION` env vars; `MEDTERM4DS_LAYOUT` accepts
  `terminology` / `split` / `legacy` (and `auto` = release → split →
  legacy). `medterm4ds data cache-refresh --terminology` re-fetches the
  release; `data cache-info` reports `terminology_layout`.

### Preserved

- Existing legacy/split caches keep serving until explicitly refreshed —
  the repoint never triggers a silent multi-GB re-download on first query.

### Test-only

- Spec-compliance sweep TS-99…TS-108 (10 surfaces pinned, controls-only
  apart from the athena-batch3 fixes above): $extract filter interaction,
  Athena MCP at real scale, athena-concepts domain filter, export
  vocabulary filter, $subsumes LOINC reach, batch Bundle envelope,
  athena identity-vocab equivalence E2E, $subsumes fast-path fallbacks,
  client lookup/resolve cross-surface agreement, data-verify athena
  coexistence (VV1/VV2 pinned). Full registry in
  `docs/maintenance-findings-registry.md`.

## [0.0.7] - 2026-10-27

### Added

- **Athena query surfaces** (stage 2 of the Athena campaign; the
  loader + ConceptMap converter shipped in 0.0.6):
  - Closure-based ancestry: `get_athena_ancestors`/`descendants`
    over CONCEPT_ANCESTOR — EXACT totals (the VS02-01 family's
    answer: one indexed scan, no caps), per-pair min/max depths,
    multi-path ancestors distinguished. Real-data: T2DM = exactly 9
    ancestors in ~10ms.
  - `athena_subsumes` (4-outcome semantics), MCP tools
    `athena_lookup`/`athena_descendants`/`athena_subsumes`/
    `athena_search` (42 tools total), CLI `athena-concepts` +
    `athena-hierarchy`, and the health() `athena` block reporting
    LIVE table facts (present/vocabularies/loaded_at).
  - `$subsumes` Athena fast path behind `MEDTERM4DS_ATHENA_SUBSUMES=1`
    (opt-in only; see the parity measurement below).
- **Runtime `$translate` Athena seam** (stage 4b):
  `url=urn:medterm4ds:athena-conceptmap` translates FHIR
  system+code → `urn:athena:concept-id` with the converter's
  equivalence classes; wrong-target/reverse 400; the DEFAULT
  crosswalk is unchanged.

### Fixed

- **athena-batch2**: pre-batch1 athena databases now raise the
  actionable 're-run data ingest-athena' remedy at the service
  boundary (was a raw BinderException); unknown `--vocabulary`
  filters error loudly listing the carried set.
- Batch wings pinned (not yet fixed — the dispatcher-level FA2 fix
  is the queued fixbatch): the batch bypass matrix is 2 transports ×
  2 rejection families (unknown-params + validation), all pinned
  with the held-contrast proving the per-branch wiring root cause.

### Known Issues

- The `$subsumes` Athena fast-path ruling (LOCKED 2026-10-27): the
  flag stays OFF-default permanently — the 23 real parity
  disagreements are RxNorm definitional (`tradename_of` vs isa-only);
  164x faster but not load-bearing. See
  docs/plans/athena-subsumes-parity-measurement.md.
- Pre-batch1 athena DBs must re-ingest (the AS1 remedy surfaces
  this at use).
- Open spec-comp findings in docs/maintenance-findings-registry.md.

### Benchmarks (fresh, this release)

- Athena closure vs UMLS walk ($subsumes parity set, 254 pairs):
  closure ~10.7ms/pair vs walk ~1,754ms/pair (164x); flag-on and
  flag-off both measured.
- Ingest/export/search ladder unchanged from 0.0.6.

## [0.0.6] - 2026-10-25

### Added

- **OHDSI Athena vocabulary support** (design note
  `docs/plans/athena-vocabulary-support-design.md`; the fhir4ds OMOP
  VD campaign's join source):
  - `medterm4ds data ingest-athena` — loads CONCEPT /
    CONCEPT_ANCESTOR / CONCEPT_RELATIONSHIP / VOCABULARY from an
    Athena download into `athena_*` tables in an existing UMLS
    DuckDB. Header-detects the real CDM v5 ancestor schema;
    semi-joins edge tables to the loaded vocabulary set (zero
    orphan rows at real scale); staging-swap idempotence;
    `athena_meta` provenance; per-vocabulary licensing notice with
    a required `--accept-licenses`. Real-data verified: 4,088,225
    default-vocabulary rows in 16s, 40.7M ancestry rows, zero
    duplicate `(vocabulary_id, concept_code)` pairs.
  - `medterm4ds data export-conceptmap` — the ConceptMap artifact
    for OMOP VD joins. TWO forms: **monolithic** (one resource,
    nested groups per vocabulary — the standard artifact) and
    **thin** (one ConceptMap per mapping row, NDJSON — the scalar
    ON-pair join contract); `--form auto` derives from the output
    extension. Equivalence: identity vocabularies (ICD-10-CM,
    ICD-10-PCS, ATC, HCPCS, NDC) map `equal` regardless of the
    standard_concept flag; deprecated standard concepts
    `unmatched`; RxNorm Extension `relatedto`. Per-group
    vocabulary_version provenance. Both forms verified
    scalar-joinable in duckdb.
- **Engine system-alias extensions**: the HCPCS `urn:oid` and NDC
  `sid` forms now resolve (Athena-bridge URIs are
  `$validate-code`-clean on the same server).

### Fixed

- **athena-batch1** (8 findings from the spec-comp program's Athena
  sweeps, iterations 83-88): real-schema loader failure (AR1,
  HIGH — the loader could not ingest an actual Athena download),
  unfiltered edge tables (AG1), raw tracebacks at the CLI config
  boundaries (AF1/AF2), silently-dropped unknown vocabularies
  (AF3), extension/form mismatch (AF4), engine URI resolution
  (AC1), and the ICD10CM/ATC equivalence gap (AJ1).
- **Spec-comp resolutions carried since v0.0.5**: none beyond
  athena-batch1 (the remaining registry rows are tracked findings;
  12 additional controls-clean surfaces verified through
  iteration 97).

### Known Issues

- Open spec-comp findings in
  `docs/maintenance-findings-registry.md` (the program ledger's
  family census: silent-drop params 13, advertisement 7,
  truncation 5, validation-by-mode 4, miss-encoding 3 — the
  resolution queue for future fixbatches).
- `scripts/` remains gitignored operator-local tooling (v0.0.3
  QA-001): sdist installs skip those tests via skipif guards.

### Benchmarks (fresh, this release)

- Athena ingest (real download, 9 default vocabularies): 4,088,225
  concept rows + 40.7M ancestry + 44.7M relationship rows in 16-39s
  (cold vs warm disk cache); zero orphans post-filter.
- Athena ConceptMap export at scale: thin NDJSON 4,088,225 rows in
  18s (~228k rows/s, 2.2 GB); monolithic 4.1M elements in 12s.
- Search ladder steady-state unchanged from v0.0.5 (lexical ~1ms,
  semantic ~67ms, hybrid ~76ms, canonical ~30ms warm; cold SapBERT
  load ~1min).

## [0.0.5] - 2026-10-21

### Added

- **Embedding-space admission + serving pin** (SapBERT v2 rotation,
  `esp_f6c5c18d5f3ee3b5`): `ACCEPTED_EMBEDDING_SPACES` admits the v2
  space; the serving pin is per-call env-overridable
  (`MEDTERM4DS_EMBEDDING_SPACE`) and a SET-but-unknown pin now fails
  loud (`ManifestError` naming the accepted values) instead of
  silently falling back — with digit-sorting polarity, the old
  lexicographic fallback would have kept serving the OLD space after a
  rotation. `cache-info` reports `serving_space` +
  `serving_space_source` (default vs pinned).
- **Name-basis serving stack** (model team v2026-10-13.0746): display
  names carry per-entry `match_type` provenance (code_name /
  card_overlay / cvx_group); wire md5s `e277ffc9` (associations) and
  `60bb0e8e` (display_names v2), provenance chaining the C1+C2
  `code_names` layers. B-prime hybrid encoder + mixed-pool indexes
  now serve: condition exact 0.733 vs 0.39 on the prior serving stack
  (per the fleet CAMPAIGN_RECORD).

### Fixed

- **Six fail-loud conformance batches** from the nightly spec-comp
  program (iterations 55-82, 28 merged iterations; ~120 findings
  registered, 15 resolved in-batch):
  - `$validate-code` ValueSet url now SCOPES membership (out-of-set
    codes no longer validate TRUE); unresolvable ValueSet urls 400.
  - `$translate` `targetSystem` binds (was a case-mismatch silently
    dropped — every spec-conformant client's target filter ignored)
    and is required per R4 §4.9.13.1; `reverse=true` is consulted
    (match orientation flips, message names the direction; was a
    byte-identical no-op); url/version params resolve against the
    implicit crosswalk map or 400.
  - `$subsumes` coding-only POST is self-identifying; unknown or
    cross-system codes 400 with a $translate pointer (was a confident
    200 not-subsumed).
  - Unknown/unsupported parameters now 400 across `$expand`,
    `$lookup`, `$validate-code`, `$subsumes`, `$translate`,
    `$closure` (GET query + POST bodies) instead of silent drops;
    `version`/`systemVersion` uniformly rejected (single-version
    server); `date` params validated as FHIR dateTime; `$expand`
    echoes `expansion.params` (the applied subset).
  - `$search` `resultTypes` filters on ALL modes (was canonical-only)
    and patient-friendly miss rows are uniform (`match_type="none"`)
    across raw and prepared engine paths.
  - `$closure` typo'd parameter names 400 at the boundary (the
    destructive wipe variant is closed).
- **Serving-pin fail-loud + observability** (K1/K2): garbage
  `MEDTERM4DS_EMBEDDING_SPACE` raises instead of degrading to the old
  space; cache-info exposes the serving space.

### Known Issues

- Open spec-comp findings are tracked in
  `docs/maintenance-findings-registry.md` (severity-ordered, pin
  suites committed): highlights include exact expansion totals under
  BFS caps (`CF-HISTORIAN-VS02-01`), transaction atomicity — a failed
  transaction still commits sibling `$closure` mutations (`B1`/TX1),
  and `$search` `resultTypes` validation differing by mode (`RQ1`).
- The `scripts/` directory remains gitignored operator-local tooling
  (v0.0.3 QA-001): sdist installs skip those tests via skipif guards.

### Benchmarks (fresh, this release)

Steady-state search ladder on the serving stack (5 queries x 3 reps,
count=5): lexical median ~1ms; semantic ~67ms; hybrid ~76ms; canonical
~30ms. One-time cold model load ~54-63s (SapBERT split fetch + load).

## [0.0.4] - 2026-09-08

### Added

- **CDC CPT↔CVX crosswalk in the mapping service**: the CDC single-best
  table (163 rows) is vendored at `medterm4ds/data/cpt_cvx.txt` and merged
  into `get_code_mappings` for the {CPT, CVX} source/target pair —
  `match_type="cdc_cpt_cvx"`, CDC rows win on (source, target) conflicts
  and sort first within the result budget; reverse CVX→CPT is the
  one-to-many inverse. Works on existing databases with no rebuild. The
  12 immune-globulin/antitoxin CVX targets are outside VG.txt's
  vaccine-group scope by design.
- **`group_cvx` persisted in `cvx_metadata`** (VG-005): VG.txt's 5th column
  (the group's own "unspecified" CVX code) is now stored alongside group
  names; the build reads the vendored file instead of downloading.
- **Default HF artifact revision → `v0.0.5`** (canonical build
  2026-08-27: shorthand class aliases — SGLT2i/DPP4i/PPI/ARB resolve
  exactly; CDC vaccine groups; lab SNOMED crosswalk; ICD-10-PCS; guard
  hardening). Unpinned clients fetch it on next touch; operator-managed
  caches (`MEDTERM4DS_CACHE_DIR`) and explicit `MEDTERM4DS_HF_REVISION`
  pins are unaffected.
- **Vendored CDC reference data**: `VG.txt` ships at
  `medterm4ds/data/vg.txt` — the runtime CVX-group cache and the
  `cvx_metadata` build no longer touch the network (the
  `MEDTERM4DS_CVX_GROUP_URL` override and its SSRF allowlist guard are
  obsolete and removed). Refresh by re-downloading into the package.
- **`annotation_fields` on every surface** (QA-005): FHIR `$extract`
  `annotationFields` (GET + POST, validated pre-NER; wrong-typed and dual
  `value[x]` forms rejected), MCP `extract` tool parameter, and CLI
  `--annotation-fields`. Previously Python-API-only; FHIR silently ignored
  the parameter. Wire semantics now match the Python API.
- **Artifact governance — manifests and acceptance registries**
  (Phases 1-2 of docs/plans/artifact-governance-plan.md): every model/data
  unit ships a `manifest.json`; the runtime fingerprints SapBERT
  (weights+tokenizer+pooling+L2+max_length+render policy) into an
  `embedding_space_id`, validates it against an in-code acceptance registry
  at lazy-load, and hard-refuses on mismatch (per-component — lexical and
  canonical-only jobs are never blocked by the semantic gate). GLiNER
  carries a calibration id (`labels`+`threshold`);
  `MEDTERM4DS_NER_ALLOW_UNCALIBRATED=1` overrides with a warning.
- **Artifact governance — split-layout cache** (Phases 3-4):
  `models/<embedding_space_id>/` (content-addressed, registry-pinned) +
  `data/<data_revision>/` (floats to latest, resolved revision logged and
  surfaced in `cache-info`) alongside the legacy flat layout, which keeps
  serving during a deprecation window. `MEDTERM4DS_LAYOUT=legacy` is the
  kill-switch; `MEDTERM4DS_DATA_REVISION` pins a data revision;
  `MEDTERM4DS_SEMANTIC_INDEX_DIR` overrides the per-category FAISS source
  (the automatic bridge reuses the legacy `semantic/` indexes only when
  weights+tokenizer are byte-identical). All downloads are atomic
  (tmp+rename); `medterm4ds data cache-refresh --split [--data-revision R]`
  migrates. Whitespace-only codes on `$translate`/`$lookup`/
  `$validate-code` return 400 instead of 500 (QC-422/QC-324), and the
  CapabilityStatement no longer emits the STU3-only `rest[].url` (rejected
  by fhir.resources in R4).
- Version test derives its expectation from `pyproject.toml` (QA-002) —
  the hardcoded literal shipped stale once and can't again.

### Fixed

- `resolve_device` rejects out-of-range `cuda:<n>` indexes with the
  `MEDTERM4DS_DEVICE`-naming error instead of a torch-internal
  "invalid device ordinal" at model load (QA-003).
- `extract()` validates `annotation_fields` / `result_types` / `min_grade`
  BEFORE any NER work — garbage arguments previously paid the full
  extraction cost before raising (QA-004).
- ConText copula pattern no longer includes "at" — clock times and
  whole-number doses ("given at 8") no longer fire MEASUREMENT
  sentence-wide (integer results like "platelets was 150" keep
  firing).
- FHIR `$extract` POST rejects parameters carrying more than one
  `value[x]` (FHIR R4 param-1) instead of silently dropping the extra
  value.
- Past-the-end `$expand` pages omit `contains` instead of emitting an
  empty array.
- MCP `discover` no longer flags exactly-at-limit result sets as
  truncated (fetch limit+1 pattern).
- CSV reader docstring no longer claims type-preserving round-trips;
  data setup replaces the output database atomically without
  the unlink crash window, with an actionable error when the target is
  held open on Windows.

### Changed

- Resolve paths fetch resolved-atom TTYs in one batch instead of per-code
  engine round-trips.
- Closure-table walks are bounded (10k relations per direction); a cap
  hit marks the closure incomplete with a WARNING instead of walking
  unbounded hierarchies.
- `search_names` source-presence probe is memoized per engine instance.
- The en_core_web_sm parse runs only for texts that have entities, in
  both single and batch paths.
- `SemanticSearchEngine.embed_batch()` is the public batch-embed API;
  the search service no longer touches engine-private attributes
  (ARCH-001). Single-path dedup now shares `_dedup_concepts` with the
  batch path.
- `uv.lock` regenerates with version bumps and the release checklist
  gains lock + stale-literal-grep steps (QA-006).

## [0.0.3] - 2026-08-24

Performance and configurability release for extraction: GPU acceleration,
batch API, and a 2.7x batch-throughput fix found via an instrumented
consumer profile. No breaking changes; no data rebuild required.

### GPU acceleration

- **`MEDTERM4DS_DEVICE`** (default `auto`) places GLiNER and SapBERT on CUDA
  or Apple MPS when available, CPU otherwise. `auto` requires zero
  configuration; an explicit `cuda`/`mps` request that is unavailable raises
  with a clear error instead of silently running CPU. FAISS stays on CPU
  (query-side ANN is sub-millisecond; `faiss-gpu` brings no gain).
- Deterministic pipelines should pin `MEDTERM4DS_DEVICE=cpu` — GPU float
  noise can flip spans sitting exactly on the NER threshold.

### Batch extraction API

- **`extract()` accepts `str | list[str]`** — one result per text, input
  order, any format, single lock acquisition per batch.
- **Cross-text batched GLiNER inference**: sentences from every input are
  pooled into batched forward passes (`MEDTERM4DS_EXTRACT_BATCH_SIZE`,
  default 32).
- **Pooled cross-text canonical resolve**: entity texts are deduplicated
  across the whole batch before SapBERT embedding (`MEDTERM4DS_EMBED_BATCH_SIZE`,
  default 64 — raise on large GPUs). Conjunction-part searches are memoized
  per `(part, result_types, sources)`.
- Batched inference shifts span scores at the last float digits (same drift
  class as GPU-vs-CPU); campaign runs should pick one mode and stay in it.
- Measured on a 50-source drug-label shard (RTX 4090): 2.7x from the fixes
  below alone; combined with batching, single-process throughput went from
  ~1.0 source/min (CPU, per-text) to 7.9 sources/min.

### Performance fixes

- **Head-noun arbiter no longer re-materializes `doc.noun_chunks` per span**
  (50% of batch runtime on drug-label workloads in an instrumented profile —
  `doc.noun_chunks` regenerates the syntax iterator on every property
  access). The chunk list is computed once per doc and threaded through the
  three-signal lab-vs-med arbiter; arbitration results are unchanged.

### Extraction configurability

- **`annotation_fields`** for `format="annotated"` selects and orders inline
  marker fields: `text`, `name`, `type`, `source_code` (`SOURCE:code`),
  `canonical_id`, `status`. Default `["text", "type"]` preserves the
  historical marker exactly; unresolved fields render as `UNKNOWN`.
- **Span metadata now carries `match_grade`** alongside `source`/`code`, so
  accept-vs-withhold decisions no longer need a second lookup.
- **Direct multi-threaded use of the extraction service is now safe**:
  public `find_terms`/`resolve_spans`/`extract` serialize on a service-level
  `RLock` (single-lane, matching the FHIR server's dedicated NER executor).
  Worker-pool consumers must still load models lazily per process (CUDA
  contexts cannot survive `fork()`).

### Other

- Default Hugging Face artifact revision is now `v0.0.2` (Aug-2026 canonical
  indexes with CID corrections; the `v0.0.1` tag was retargeted to the same
  commit so cached installs were already covered). Env override unchanged.

### Known issues

- 191 FHIR conformance test failures are pre-existing at 0.0.2 (verified by
  running the same suites against the v0.0.2 tag: 192 failures there) —
  environmental `fhir.resources`/library drift in the source-read structural
  conformance suites, not product regressions. All other suites pass
  (7,633 tests). The v0.0.2 notes understated this as 4 failures.

## [0.0.2] - 2026-08-16

Systematic QC sweep across 22 domains: 497 defects found, ~340 fixed
(331 during the sweep plus 6 in the final review pass), including 7 CRITICAL
and 83 HIGH-severity fixes. **This release requires a one-time rebuild of
derived tables on existing databases** — see Upgrade notes.

### Breaking changes

- **`mt.connect()` no longer creates a database at a nonexistent path** (default
  `read_only=True` unchanged). A typo'd path previously materialized a silent
  12 KB junk DuckDB file; now `connect()` raises `RuntimeError` with build
  guidance. Paths containing `?` (DuckDB 1.5 URI suffixes, e.g. `…?mode=ro`)
  are also rejected. Build with `medterm4ds data build-duckdb` or omit
  `db_path` to auto-provision. [QC-468]
- **`mt.connect(cache_indexes=...)` default changed `True → False`**, now
  matching the documented server default (`MEDTERM4DS_CACHE_INDEXES=false`).
  Index creation adds ~28 s and ~0.8 GB to a production prepare for little
  gain on read-mostly workloads; pass `cache_indexes=True` explicitly if you
  need temp indexes. [QC-470]
- **`/optimize` response envelope key renamed `result` → `results`**, aligning
  it with the other 12 data endpoints. The v0.0.2 `RemoteApiEngine` still
  accepts the legacy `result` key, but a v0.0.1 engine against a v0.0.2 server
  fails with `RuntimeError` — upgrade engine and server together. [QC-490]
- **Stricter input validation — previously "successful" garbage now errors.**
  Empty/whitespace sources and codes, URI/OID-form sources (`http://…`,
  `urn:oid:…`), and empty `target_sources` now raise `ValueError` from the
  Python service layer (mapping to HTTP 422/400 on the servers, which
  previously returned 500 for an empty source string). An unknown-but-well-formed
  source remains valid (resolves to not-found); a source absent from the
  database returns HTTP 400 instead of empty data. [QC-422, QC-489]
- **`mt.connect()` now honors the documented engine environment variables**
  (`MEDTERM4DS_MEMORY_PROFILE`, `…_MEMORY_LIMIT`, `…_TEMP_DIR`, `…_THREADS`,
  `…_QUERY_CHUNK_SIZE`) as fallback defaults, matching the three servers.
  Explicit arguments always win. [QC-464]
- **`connect(prepare_cache=True)` now prepares ATC too** (9-source
  `DEFAULT_INVENTORY_SOURCES`), so a prepared Python engine answers ATC
  lookups the same way CLI/MCP/API/FHIR do. [QC-469]

### Added

- **`include_retired` opt-out from the active-only hierarchy walks** (the
  QC-238 query-time retired-concept pruning). `get_code_relations` /
  `get_descendants_bfs` / `get_ancestors_bfs` and the
  `parents`/`children`/`ancestors`/`descendants`/`hierarchy` facade methods
  accept `include_retired=True` to include retired/editorial-suppressed
  concepts as walk targets on both the prepared and raw-mrrel engine paths;
  wired through the REST `/hierarchy` request, MCP
  (`get_parents`/`get_children`/`get_ancestors`/`get_descendants`/
  `code_relations`/`discover`), and `domains.terminology.discover`.
  Defaults are unchanged everywhere — active-only.
- **FHIR `$expand` `activeOnly` is honored** (was silently ignored, QC-315).
  `activeOnly=true` matches the server default; `activeOnly=false` includes
  retired concepts for the isa/fhir_vs, implicit-value-set, and intensional
  compose expansions (GET, POST Parameters `valueBoolean`, and `$batch`).
  **Documented divergence from R4**: the spec default for the parameter is
  `false`; this server's default when `activeOnly` is OMITTED narrows to
  active-only, matching the engine-wide QC-238 contract. Filter-based (text
  search) expansions reject `activeOnly=false` with 400 — the search index
  is active-only and cannot cheaply express concept activity.
- **Pinned GLiNER NER model revision** (`knowledgator/gliner-bi-small-v2.0` @
  `3d74c1bf459b8b1c0be1ecbddd679416ce005418`) so Hugging Face weight drift
  can't silently change extraction recall (drift observed 2026-08-14).
  Env overrides preserved: `MEDTERM4DS_NER_MODEL` and
  `MEDTERM4DS_NER_MODEL_REVISION` (empty value unpins).

### Changed

- **Default remote timeout raised 30 s → 300 s.** `connect_remote()` /
  `RemoteApiEngine` now default to `DEFAULT_REMOTE_TIMEOUT = 300.0` — the old
  default was below the server's own measured workload domain (`optimize`/`map`
  over SNOMED 55–82 s; a 10,000-code batch ~415 s cold). The timeout counts
  time queued behind other requests on the single-worker DB executor; pass
  `timeout=600` for bulk batches at the 10,000-code cap. Constructor arguments
  are validated up front (`base_url` must be http(s), `timeout` positive).
  [QC-485]
- **Request caps enforced for real**: 10,000 codes / 256 chars per code /
  64 chars per source / ≤1,000 list items / 10 MB body on the API, and a
  50 MiB client-side response cap on `RemoteApiEngine` (bind wide hierarchy
  walks with `descendants(..., limit=)` — now available on the facade).
  [QC-474, QC-494]
- **Empty-input DataFrame parity**: all `*_df()` methods return a
  correctly-columned 0-row DataFrame on empty or all-missing input instead of
  a 0-column frame.
- **API robustness**: `/health` no longer leaks the DB filesystem path; error
  bodies echoed into `RuntimeError` messages truncate at 2,048 chars (was
  430,291 chars on a 10,001-code batch error); body-size cap actually enforced
  on list length. [QC-477]
- **CLI**: `--limit`/`--threads`/`--memory-limit` garbage values fail with a
  clean one-line error, no raw tracebacks; `--max-depth` no longer silently
  overridden to 1 for `parents`/`children`.

### Fixed

Of ~340 fixes in this release; the most user-visible:

- **Extraction actually runs on clean installs (dependency pin).** The
  previous resolution shipped gliner 0.2.27 with transformers 5.x, which
  silently killed `find_terms` on every lock-based install — callers got
  empty results with no error. Pins are now `gliner>=0.2.28` +
  `transformers>=4.30.0,<5`, and uv.lock resolves gliner 0.2.28.
  [287f00e]
- **Extraction lab-vs-med disambiguation now arbitrates with three signals
  in priority order.** Two higher-precision signals run before the ConText
  tie-breaker: head-noun analysis of the noun phrase containing the span
  (en_core_web_sm dependency parse — "vancomycin level was 8" → lab,
  "vancomycin dose adjusted" → medication) and unit-type detection on the
  number following the span (concentration "5.2 mEq/L" → lab, dose
  "40 mEq" → medication; a bare copula+number pattern — "potassium is
  5.2", no unit, no other cue — is also treated as a MEASUREMENT cue so
  bare lab values arbitrate to lab [cf8920d]). ConText
  MEASUREMENT/ADMINISTRATION cues remain
  the Signal 3 fallback; no signal fired keeps the GLiNER label mapping.
  Evaluation on the 212-item v2 corpus: signals 1-2 fired 62/62 correct, overall
  in-scope accuracy 78.3% → 84.4%, TDM group E 65% → 94%. Requires the new
  `en-core-web-sm` dependency in the `extraction` extra (absent model
  degrades gracefully to ConText-only arbitration).
- **Extraction lab-vs-med disambiguation now uses medspaCy ConText as a
  tie-breaker.** The old analyte heuristic (a 24-name hand list plus an
  administration-verb regex and a TDM "level" adjacency rule) is replaced
  by two custom ConText categories — MEASUREMENT and ADMINISTRATION cue
  lexicons read from sentence context — evaluated at 100% accuracy on
  decided items over a 60-item corpus (the biggest NER wrong-type pattern:
  1,046 lab analytes typed "therapeutic agent"). A measurement-only
  context overrides the GLiNER label to search `lab` anchors
  ("carbamazepine level was 8"), administration-only to `medication`
  ("potassium chloride 20 mEq IV given"), both fire search both and let
  anchor ranking decide, and no decision conservatively keeps the label
  mapping. Also fixes `medspacy.load(disable=...)` → `medspacy_disable=`
  — the old kwarg was silently swallowed, so the unused target matcher
  ran in the pipeline anyway.
- **`search --result-types` with a small `--limit` returned zero results.**
  The CLI applied the category filter client-side AFTER the service had
  truncated to `--limit`, discarding truncated slots instead of backfilling
  (`search "Potassium" --result-types lab --limit 1` → 0 results; `--limit 8`
  → the LOINC potassium anchor at 0.999). The filter now forwards
  service-side for every mode: canonical filters by canonical_id prefix
  (with the existing filter-aware over-fetch), and lexical/semantic/hybrid
  restrict the category indexes searched before retrieval, so `--limit`
  caps the filtered set. Unknown `--result-types` values still return an
  empty result (with a warning on legacy modes), never a crash.
- **Prepared-table correctness** — CPT prepared priority ranked ETCF above PT,
  returning the wrong CUI/display/TTY for ~90% of CPT codes; the RxNorm
  hierarchy was entirely absent from `mt4ds.walk_edges` (0 of 238,329 isa
  edges); LOINC ignored the official multiaxial hierarchy (284,774 `class_of`
  edges); an AUI mismatch silently lost 34,471 PT-child relationships.
  [QC-016, QC-349, QC-350, QC-070 — needs the rebuild below]
- **`resolve_mode` actually works now.** `historical` and `resolve_current`
  produced byte-identical output; CLI `--resolve-mode` was a silent no-op on
  production databases; an NDC-lookup regression in the default mode; SUPPRESS
  'E' (editorial) no longer conflated with 'O' (obsolete); replacement
  candidates are deduped to one row per distinct target (resolution /
  `code_replacements` previously emitted one row per replacement EDGE, so a
  code with two historical names mapping to the same target yielded
  duplicates). [a5dc3a9]
- **ConceptMap `equivalence` mislabeling.** `snomed_fallback`, TTY-traversal
  `group` matches, and 6+ other depth>0 match types were emitted as
  `equivalent`; in a production-scale sample 3,970/3,970 RxNorm rows at
  `match_depth>0` were mislabeled; CVX product→family edges now `narrower`.
  [QC-074, QC-081, QC-094, QC-088, QC-095 — CRITICAL/HIGH]
- **`$closure` no longer OOMs.** ~100 concepts exhausted 32 GB RSS and ran
  >17 min, wedging every other FHIR DB operation; ordinary 3–4 concept payloads
  returned wrong subsumption states on the balanced profile. [QC-261, QC-281]
- **`$expand` correctness**: `offset` no longer silently ignored;
  `compose.exclude` with a `filter` no longer silently ignored;
  `valueset-toocostly` no longer fires on terminal empty pages; filter mode
  returns the preferred term, not the matched synonym; the spec-canonical
  `?fhir_vs=isa/<sctid>` URL form accepted. [QC-241, QC-242, QC-316, QC-258,
  QC-411]
- **`$extract` correctness**: family history now detected (`is_family` was
  ignored); a negated mention can no longer REPLACE the affirmed mention of
  the same condition; the default-mode matrix no longer silently drops
  affirmed concepts; `format=annotated` returns 200 on GET and POST (CLI and MCP too).
- **Valueset optimizer**: dead exclude branch restored;
  `original_count`/`optimized_count`/`reduction` computed on the same basis
  (previously reported up to 98.85% "reduction" on valuesets whose expansion
  *grew*); the lexical tie-break no longer prefers hierarchy ancestors over
  the user's own input code; deep-subtree leaves no longer dropped silently.
- **Search**: empty/whitespace queries no longer return "results" in
  semantic/hybrid/canonical modes; unknown `resultTypes` returns a clean 400
  (was plaintext 500); `result_types` filter works on every path;
  `total_member_count` no longer 0 on every result; accented queries
  (Guillain-Barré, Chédiak) no longer silently return 0 hits.
- **`$subsumes` correctness** (`codeA=parent, codeB=child` returned
  `not-subsumed`; `valueBoolean:true` coerced to the string `'True'` across
  all 5 FHIR POST handlers). [QC-071, QC-056]
- **FHIR XML/batch hardening**: control characters in client codes produced
  not-well-formed XML with HTTP 200; a batch entry with a non-string
  `request.method` crashed before the per-entry isolation boundary.
  [QC-300, QC-284]
- **CSV formula-injection sanitizer no longer permanently mutates data** (the
  leading `'` was baked into cells, so non-Excel consumers re-parsed a
  different value). [QC-373]
- **Schema-skew detection loud**: a version mismatch between the DB manifest
  and the package no longer silently disables the prepared patient-friendly
  path (LNC raises `NotImplementedError` / HTTP 501 with remediation text);
  `umls.*` views no longer bake the build-time catalog filename into their DDL
  (a copy/rename of a built DB broke them). [QC-435, QC-459]
- **Remote/local parity**: `patient_friendly` no longer silently forces
  `resolve_current` on the remote leg regardless of the caller's mode.
  [QC-495]
- **NER wrong-type resolution** (external QC report: 10,433 wrong-type
  extractions). `resolve_spans` now constrains each span's canonical search
  to its GLiNER label's anchor categories first (disorder → condition/symptom,
  therapeutic agent → medication/drug_class, lab test → lab, …) and retries
  unfiltered only when nothing clears the grade floor, so a constraint can
  never reduce recall. This stops diseases resolving to lab anchors
  (diabetes → LOINC LP128793-9) and drugs resolving to their drug-level
  LOINC (carbamazepine → LP16061-1). Ambiguous analytes (creatinine,
  potassium, glucose, …) labeled as drugs prefer lab anchors unless an
  administration context (give/administered/infusion/supplement/…) is
  present; a drug span adjacent to "level(s)/concentration" prefers lab
  (TDM), while plain drug mentions stay drugs. Population terms (adults,
  women, men, children, infants, elderly, neonates, males, females) are
  added to the NER false-positive blocklist (previously extracted as
  disorders). Explicit caller `result_types` remains a hard filter.
- **Closure-accelerated walks returned `[]` for RXNORM/ATC/MSH (HIGH).** `walk_closure_table()` dispatched to
  `mt4ds.walk_closure_limited` whenever the table existed and depth ≤ 5,
  with no per-source coverage probe — for a source with zero closure rows
  every ancestor walk silently returned `[]` (hierarchy-assisted mappings,
  prepared `walk` paths, and the SNOMED patient-friendly fallback) while
  `mt4ds.walk_edges` had the edges. The dispatch now probes per source
  (memoized `LIMIT 1`, warning on the miss) and falls back to the
  `walk_edges` BFS path, so answers are correct on ANY prepared DB
  regardless of build vintage. The build-side seed whitelist is also derived
  from `SOURCE_STRATEGIES` (was a hardcoded 6-source list excluding
  RXNORM/ATC/MSH), so the closure table gains those sources on the NEXT
  rebuild — a 0.9 rebuild that predates this change serves those sources via
  the BFS fallback (correct, unaccelerated); `PREPARED_SCHEMA_VERSION`
  intentionally stays 0.9 so an in-flight rebuild's output is not gated
  stale for this.
- **`$extract` POST now expresses the four `include*` booleans (HIGH).** A POSTed `{name: "includeNegated", valueBoolean: true}` was
  silently dropped and defaulted to `false` with no 400 (POST was the only
  dead surface; GET and the CLI worked). The booleans are extracted through
  a parallel `valueBoolean` channel, and a wrong-typed scalar for them
  (`valueInteger`, `valueString`, …) now 400s naming `valueBoolean`
  (inverse of the scalar-value contract; `valueBoolean: null` still means
  absent).
- **`_EngineState` broad excepts narrowed.** The three remaining
  `except Exception: logger.debug` blocks (prepare-cache index DDL, SNOMED
  parent-link cache table/index) are now `except duckdb.Error` +
  `logger.warning`, so programming bugs propagate and degraded paths are
  operator-visible (EC-20 treatment).

### Known issues

- **Pre-existing environment failure**: `tests/test_fhir_conformance.py` —
  4 tests fail with pydantic `rest.0.url Extra inputs are not permitted`
  (`fhir.resources` library-version drift, not a code regression). Fix by
  pinning the `fhir.resources` version.
- **GLiNER model drift**: the default NER model
  (`knowledgator/gliner-bi-small-v2.0`) had its HF weights re-downloaded
  after the test baseline was captured, causing 3 environmental failures in
  `tests/test_extraction.py::TestFindTerms`. **Recommendation**: pin the model
  revision via `MEDTERM4DS_NER_MODEL` post-release.
- **Deferred (mitigated)**: executor fairness / head-of-line blocking on the
  single DB executor (QC-492/QC-410) — the 300 s default and `timeout=600`
  guidance mitigate the reported starvation timeline; architectural fix
  queued post-release.

### Upgrade notes

**REQUIRED — rebuild derived tables on every existing database** (prepared
schema 0.8 → 0.9). Without it you keep running on stale prepared tables with
known data defects (CPT wrong-display, missing RxNorm/MSH hierarchy, partial
ATC, retired SNOMED concepts in crosswalks), and LNC patient-friendly raises
`NotImplementedError` (HTTP 501 on the servers) on the version gate — loud by
design:

```bash
medterm4ds data prepare-derived --db data/umls_current.duckdb
# (= mt.prepare_umls_duckdb(db, replace=True); stamps manifest
#  prepared_schema_version=0.9)
medterm4ds data verify --db data/umls_current.duckdb   # no version mismatch
```

Expected effects: `mt4ds.walk_edges` gains RXNORM (~238 K isa edges), MSH
(~15 K), ATC → ~6,982, LNC +~284 K `class_of`; CPT 87143 lookup displays the
PT; `map('ICD10CM','E11.9')→SNOMED` returns no retired concepts; prepared
patient-friendly is re-enabled (restoring the ~0.8 s prepared path vs the
~6.5 s legacy fallback measured on the pre-rebuild database).

Also on upgrade: pair engine and server versions (the `/optimize` envelope
change breaks v0.0.1 engines against a v0.0.2 server); pass
`cache_indexes=True` to `mt.connect()` if you relied on temp indexes; fix any
code that passed URI-form sources or empty strings expecting success-shaped
nulls.

uv.lock was regenerated (gliner 0.2.28, transformers 4.57.6) and excludes
`en-core-web-sm` — the spaCy model is not on PyPI and cannot be locked
(`pyproject.toml` documents the separate install). `medterm4ds[extraction]`
users who want the Signal-1 head-noun arbiter must also run:

```bash
uv pip install "en-core-web-sm>=3.7,<4" \
  --find-links https://github.com/explosion/spacy-models/releases
```

(the pipeline degrades gracefully to ConText-only arbitration without it;
[3b5323f]).

## [0.0.1] - 2026-07-14

### Breaking changes

- **Tuple convention unified to `(source, code)`.** `CodeRef.from_pair()` and
  `as_pair()` now use `(source, code)` order — same as the dataclass field order,
  same as the Terminology facade, same as FHIR Coding `{system, code}`. The
  legacy `(code, source)` convention that caused silent source/code swaps was
  removed. If you pass tuples to service functions, flip the order.

- **`$search` mode label simplified.** The FHIR `$search` response previously
  returned `"semantic-fallback"` in `expansion.search.mode` when hybrid search
  fell back to semantic-only. Now always returns the requested mode (`"hybrid"`).

### Added

- **FHIR R4 terminology-service spec compliance**: 18 spec chunks across
  terminology-service.html, codesystem.html, valueset.html, conceptmap.html,
  and per-operation definition pages — 2546 conformance probes, 4-personality
  QA rotation (SKEPTIC + HISTORIAN + EXPLORER + TERMINOLOGIST). All 18 chunks
  pass across all 4 personalities; 72 bugs found, 69 fixed during the run.
- **FHIR R4 batch endpoint** (`POST /fhir`) per §3.7 — submit a Bundle of
  operations in one HTTP round-trip with per-entry error isolation. CapabilityStatement
  now advertises `batch` + `transaction` in `rest[].interaction`.
- **XML response support** via `_format=xml` query param or
  `Accept: application/fhir+xml` header. New `engines/fhir/xml.py` serializer.
  CapabilityStatement advertises `format: ["json", "xml"]`.
- **CapabilityStatement** endpoint at `/fhir/metadata` (and `?mode=terminology`
  for TerminologyCapabilities) per FHIR R4 §3.2.1.0. Advertises supported systems
  via `capabilitystatement-supported-system` extension, canonical HL7
  OperationDefinition URIs, and per-resource interactions + search params.
- **Canonical `_canonical_system_uri` helper** in `engines.fhir.__init__` —
  single source of truth for the client-input-as-canonical URI drift pattern.
  Applied on every `_do_*` handler's Out `system` field.
- **Canonical `_equivalence` module** (`engines/fhir/equivalence.py`) — unifies
  the engine → R4 ConceptMapEquivalence translation across both the $translate
  HTTP surface and the ConceptMap export surface. Closed-enum membership
  assertion at module load applies uniformly to both.
- **Closed-enum registries** (`FHIR_R4_CONCEPT_MAP_EQUIVALENCE`,
  `FHIR_R4_FILTER_OPERATORS`) in `engines.fhir.__init__`, imported by both
  production code and tests — registry-as-contract pattern eliminates
  closed-enum drift.
- **`mt.connect()` auto-provisioning.** Omit `db_path` to trigger one-time
  setup: builds `lookup.duckdb` from UMLS RRF (~8 min), downloads derived
  artifacts from HF (~2 min), caches in `~/.medterm4ds/`.
- **Cache management:** `mt.cache_info()`, `mt.cache_versions()`, `mt.cache_clear()`.
- **Interactive setup wizard:** `python -m medterm4ds.setup`.
- **`/health` endpoint** on the FHIR server — pure async liveness probe (<5ms).
- **`$extract` endpoint** on the FHIR server — GLiNER NER + medspaCy ConText.
- **Request-timing middleware** on the FHIR server.
- **`FHIR_VS_MAX_DEPTH` env var** + canonical `valueset-toocostly` truncation extension.
- **`MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS` env var** — cap on `$extract` input.
- **Docker `HEALTHCHECK`** + OCI labels.
- **`scripts/rebuild_fhir_docker.sh`** — one-command rebuild + restart.
- **`LocalDuckDBEngine` mixin composition** — 2173-line god class → 9 focused mixins.
- **`get_descendants_bfs()` / `is_descendant()`** — O(nodes) BFS for hierarchy walks.
- **GLiNER NER model** (`knowledgator/gliner-bi-small-v2.0`, which superseded
  the earlier `E3-JSI/gliner-multi-med-ner-synthetic-v1` default later in the
  0.0.1 cycle) replaces d4data.
- **`.github/workflows/publish.yml`** — PyPI publish on tag push via trusted publishing.
- **Systemic `duckdb.Error` exception handler** — every per-operation `_do_*`
  handler now has a 503-OperationOutcome boundary for transient DB failures.

### Changed

- **`$subsumes` performance:** 5min+ timeout → ~750ms (BFS with early-exit).
- **`$expand?fhir_vs=isa` performance:** 5min+ timeout → <1s (layer-by-layer BFS).
- **`$search` consolidated** to `services.search.SearchService` (was duplicated).
- **NER model switched to GLiNER** — catches acronyms (T2DM, CKD) d4data missed.
- **Error messages sanitized** — control chars stripped, 256-char cap.
- **`duckdb` + `huggingface_hub`** now hard dependencies.
- **HCPCS canonical URI** corrected from
  `http://terminology.hl7.org/CodeSystem/hcpcs-Level-II` to
  `http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets` (old URI retained
  as alias for backwards compatibility).
- **`canonical_system_uri`** applied to all `$lookup`/`$validate-code`/
  `$translate`/`$expand` Out `system` fields — clients receive the canonical
  FHIR URI regardless of input alias form.
- **All FHIR routes funnel through `_fhir_response`** — uniform
  `application/fhir+json` / `application/fhir+xml` Content-Type on success
  and error paths.
- **`expansion.timestamp` and `CapabilityStatement.date`** now dynamic
  (were hardcoded stale literals).
- **CapabilityStatement.version** sourced from `medterm4ds.__version__`
  (was hardcoded).
- **`_PatientFriendlyCache`** now loads all 8 patient-friendly artifacts
  (cpt, cvx, hcpcs, icd10cm, icd10pcs, lnc, rxnorm, snomedct_us) — was 5.
- **`_all_systems_except`** now derives from `SYSTEM_TO_FHIR_URI` (was hardcoded).
- **`$subsumes` mixed-system check** normalizes through `canonical_system_uri`
  before comparing — accepts alias URIs (urn:oid:...) as same-system.

### Security

- CVX URL SSRF guard (https + cdc.gov allowlist).
- `$extract` input length cap (100K chars).
- `$expand` count validation tightened (POST: reject <1 and >1000; batch
  dispatcher now raises ValueError on invalid count instead of silently
  substituting default).
- HF Spaces auth divergence documented in SECURITY.md.
- Patient-friendly cache parse failures now log at WARNING (was INFO) —
  output-degrading failures must be operator-visible.

### Fixed

- Silent truncation when `$expand` count=1 and root fills budget.
- `_expand_intensional` truncation flag was computed but never emitted.
- `ClosureTable.to_parameter_list` missing lock.
- `get_closure_manager()` singleton init race.
- Silent `except: pass` blocks → logged warnings (3 sites).
- `RemoteAPIEngine.get_code_relations` missing `limit` param (Protocol drift).
- MCP `extract` tool bypassing the single-worker executor.
- FHIR startup banner not appearing in `docker logs`.
- `_extract` `Bundle.entry.fullUrl` now uses `urn:uuid:<uuid4>` per FHIR R4
  §3.1.0.1.4 (was non-conformant relative `CodeSystem/<system>-<code>` form).
- `_load_bm25_indexes` exception narrowed to `(json.JSONDecodeError, OSError)`
  (was broad `Exception`).
- `_expand_intensional` docstring + comment spelling: `descendent-of` (Latin,
  per spec) — was common-English `descendant-of`.

### Earlier in 0.0.1 (Tier A/B/C refactor)

### Architecture refactor (Tier C)

### Security

- CVX URL SSRF guard (https + cdc.gov allowlist).
- `$extract` input length cap (100K chars).
- `$expand` count validation tightened (POST: reject <1 and >1000).
- HF Spaces auth divergence documented in SECURITY.md.

### Fixed

- Silent truncation when `$expand` count=1 and root fills budget.
- `_expand_intensional` truncation flag was computed but never emitted.
- `ClosureTable.to_parameter_list` missing lock.
- `get_closure_manager()` singleton init race.
- Silent `except: pass` blocks → logged warnings (3 sites).
- `RemoteAPIEngine.get_code_relations` missing `limit` param (Protocol drift).
- MCP `extract` tool bypassing the single-worker executor.
- FHIR startup banner not appearing in `docker logs`.

### Earlier in 0.0.1 (Tier A/B/C refactor, continued)

### Architecture refactor (Tier C)
- Split `engines/duckdb/engine.py` from 5,362 lines into 6 focused modules: `hierarchy.py`, `mappings.py`, `resolution.py`, `patient_friendly.py`, `indications.py`, plus a leaner `engine.py` (2,127 lines, -60%). No behavioral change; verified via full regression suite and chain-of-custody diff against pre-refactor output.
- Moved `drugs_for_indication` SQL out of the domain layer (`domains/terminology.py`) into `engines/duckdb/indications.py`. Domain layer now calls `engine.get_drugs_for_indication()` via protocol, eliminating `getattr(engine, "con")` protocol leakage.
- Consolidated duplicate constants: `_BROAD_CHV_NAMES`, `_BROAD_MEDLINEPLUS_NAMES` now imported from `sources.base` (was redefined in engine). Identity tests enforce the consolidation.
- Removed `engines/medterm_baseline/` parity adapter and all 4 parity/benchmark scripts. The fhir4px regression suite replaces the old medterm comparison.

### Regression test suite
- Added `tests/regression/` with 5 tiers (80 tests): curated clinical fixtures (15), build smoke + count pins (20), cross-deliverable consistency (3), per-record invariants (17), full content golden parity (17), TTY-pinned (7), drugs_for_indication parity (1). Runs against real `umls_current.duckdb` in ~12 min; hermetic CI unaffected (markers gate inclusion).
- Added `tests/regression/golden/` helpers for per-deliverable canonicalization (strip timestamps, sort unordered lists) and structured diff reporting.
- Added `pinned_meta.json` with exact record counts + SHA256 hashes + UMLS release pin for every fhir4px deliverable.

### Production fixes (Tier A)
- Fixed `atc.atc_name` non-determinism in `build_fhir4px_embedding_index.py` (214 medication records swapped names between runs). Added `atc_name` to the ROW_NUMBER ORDER BY.
- Reconciled RxNorm ingredient scope: added SCDC/SBDC/SBDF TTYs to `build_fhir4px_rxnorm_ingredients.py`. Mismatches vs embedding_index dropped from 13,797 to 0.
- Expanded SNOMED condition TUIs: added T033 (Finding) and T184 (Symptom) to `_CONDITION_TUIS`. Condition embedding grew 201K → 245K records.

### RxNorm TTY fix
- Fixed `_source_atom_order_sql` (missing RxNorm case) and `build_fhir4px_patient_friendly.py` (incomplete inline TTY priority). 11,410 RxNorm codes corrected from SY/TMSY/PSN to canonical TTYs (SBD/SCD/SCDG/etc.). Medication embedding grew from 124,540 to 135,469 (previously-hidden codes now correctly included).

### Security hardening (Tier B)
- Fixed zip-slip in `download_release(extract=True)`: validates each archive member stays inside `extract_dir`.
- Added HTTP body-size caps (50 MB) to all external HTTP responses (evidence.py, api/engine.py, data_setup.py) to prevent OOM from compromised endpoints.
- Sanitized `/health` endpoint: no longer leaks DB filesystem path.
- Added request-size caps (10k codes) to all API batch endpoints.
- Mitigated CSV formula injection: string values starting with `=/+/-/@` are prefixed with a single quote.
- Expanded openFDA Lucene escaping: all Lucene metacharacters escaped (was only `"`).
- Documented API/MCP exposure model in `SECURITY.md`: localhost-only multi-process sidecar (binds to `127.0.0.1` by default).

### Data deliverable updates
- Added `tty` field to `patient_friendly_rxnorm.json` entries (RxNorm term type code for downstream code-selection priority).
- Added `canonical_code`/`canonical_system` to all 8 `patient_friendly_*.json` files. SNOMED conditions resolve to shortest ICD-10 sharing CUI (e.g., 44054006 → E11). All other sources default to self.
- Updated `data-delivery-spec.md` to v3.1 with current counts, TTY distribution, and new field documentation.

- Added `scripts/filter_embedding_index.py` to filter an existing embedding index JSONL to a specific list of (source, code) pairs. Reads a CSV with `source` and `code` columns; useful for producing per-ValueSet indices on demand.
- Generated the Encounter Type ValueSet lookup and index: `valueset_2.16.840.1.113762.1.4.1267.23_patient_friendly.csv` (231 of 233 codes — 99.1% — patient-friendly name coverage) and `embedding_index_valueset_encounter_type.jsonl` (231 records filtered from the full index, 0.2 MB).
- Added T058 (Health Care Activity) to the SNOMED procedure TUI set in `scripts/build_embedding_index_full.py`. Adds 7.7K new SNOMED codes covering patient encounters, evaluations, and care-plan activities. Without this, 60 codes in the Encounter Type ValueSet were missing from the index. Full index grew from 623K to 631K records.
- Applied fhir4px MEDTERM4DS_FOLLOWUP_CHANGES to `scripts/build_embedding_index_full.py`:
  - ICD10PCS hierarchy entries are cleaned: the `@`-template format is flattened to `Imaging - Veins - Computerized Tomography ...`. Same for ICD10PCS synonyms — the HX atom's `@`-format string is replaced with its space-joined cleaned form. Verified: zero `@` symbols remain in any ICD10PCS hierarchy or synonym.
  - ICD10PCS root section names ("Imaging", "Medical and Surgical", "Radiation Therapy", etc.) are surfaced as priority synonyms — these are the patient-friendly bucket names per the spec.
  - LOINC CLASS abbreviation is replaced with a human-readable name in hierarchy (e.g., `MICRO` → `Microbiology`, `HEM/BC` → `Hematology`, `CHEM` → `Chemistry`). The readable name is also prepended as a priority synonym. Curated mapping for the top-30 CLASS values plus common vital-sign `.ATOM` classes.
  - Spec change #3 (LOINC parent group/panel concepts) was investigated but not implemented: PAR walks from LNC codes land on Metathesaurus part atoms (e.g., MTHU "Chemistry") which duplicate the CLASS info already surfaced. The LOINC group/panel structure (e.g., "Acylcarnitines" as a parent of specific acylcarnitine tests) is not in UMLS mrrel; implementing change #3 would require loading the LOINC source files (Group.csv / MultiAxialGroup.csv) into the DuckDB.
- Applied fhir4px MEDTERM4DS_INDEX_SPEC changes to `scripts/build_embedding_index_full.py`. The full index grows from 546K to 623K records and now produces per-category splits:
  - RXNORM TTY filter expanded to include BN, PIN, SCDC, SBDC, SBDF, BPCK, GPCK on top of IN/MIN/SCDG/SCD/SBD. Brand-name records (BN/SBDC/SBDF/BPCK/SBD) carry the **generic ingredient** as `friendly_name` via the resolver crosswalk — e.g., BN "Lastacaft" has friendly_name "Alcaftadine".
  - LOINC COMPONENT added as `vectors.synonyms[0]` for LNC records (sourced from `mrsat.ATN='LOINC_COMPONENT'`) and surfaced as a top-level `component` field.
  - Combination-drug individual ingredients added as priority synonyms for RXNORM MIN/SCD/SBD/SCDG/SCDC/SBDC/SBDF/BPCK/GPCK records (sourced from Table 2 decomposition). A query mentioning only one ingredient of a combination product can now match.
  - Added top-level `tty` field (also kept under `code.tty`).
  - Added `body_structure` category for SNOMED anatomy TUIs (T023/T024/T025/T026/T029/T030/T031). 40K SNOMED anatomy codes newly addressable.
  - Split the full index into per-category files alongside the main full index: `embedding_index_{condition,lab,medication,procedure,vaccine,body_structure}.jsonl`.
- Added `scripts/build_embedding_index_full.py` to produce `reports/fhir4px/embedding_index_full.jsonl` — the clinically-addressable companion to `embedding_index.jsonl`. Reads Table 1 (patient_friendly_names.csv) and emits one JSON record per addressable code: ICD10CM all 98K, ICD10PCS leaf-only ~80K (codes with no PAR/RB children), SNOMED TUI-filtered ~194K (condition/lab/procedure/medication/vaccine TUIs, plus CVX crosswalk), LNC TTY=LN only 104K, RXNORM TTY in {IN,MIN,SCDG,SCD,SBD} 46K, CPT/HCPCS/CVX all. Same 4-vector schema as the canonical index, plus a new `procedure` category for ICD10PCS/CPT/HCPCS/SNOMED procedures. ATC for SCD/SBD resolved via Table 2 decomposition (rxnorm_ingredient_decomposition.csv) since has_ingredient edges in this UMLS build don't directly link IN to SCD. 546K records, 361 MB, ~43s build.
- Added `scripts/load_mrconso_lat.py` to add a `lat` column to the existing `mrconso` table, populated from the LAT field in UMLS MRCONSO.RRF. One-time schema enrichment (~10s), idempotent. Result: 59.5% of atoms are ENG; the remaining 40% are SPA, POR, FRE, DUT, CZE, JPN, RUS, GER, ITA, POL, etc.
- Updated `scripts/build_embedding_index.py` to filter synonyms to `lat='ENG'`. Non-English atoms (MSHCZE, MSHRUS, LNC-ES-MX, SCTSPA, etc.) are no longer included in synonym vectors. Embedding index file size drops from 134 MB to 117 MB; synonym coverage 60.5% → 60.4% (negligible loss, since the dropped atoms were rarely in the top-K by source priority anyway).
- Added `scripts/build_embedding_index.py` to produce `reports/fhir4px/embedding_index.jsonl` from `canonical_codes.csv`. Each canonical code becomes one JSON record with 4 vector texts (technical, synonyms, friendly, hierarchy) plus metadata (semantic_types, ATC levels for medications, candidate_count, rule). Synonyms capped at K=8 per code, prioritized by source (MSH > MEDLINEPLUS > CHV > SNOMEDCT_US > ICD10CM > RXNORM > LNC). Hierarchy is source-specific 3-level ancestor chain. Output is 117 MB across 196,509 records.
- Added `scripts/load_mrsty.py` to load UMLS MRSTY.RRF into the local DuckDB as a `mrsty(cui, tui, sty)` table. One-time build, 3.9M rows, ~12s.
- Added TUI-driven SNOMED → target-system routing in `LocalDuckDBEngine._map_snomed_codes` and `_map_snomed_broader`. When MRSTY is loaded, SNOMED concept crosswalks are filtered by semantic type so a Pharmacologic Substance (T121) routes to RXNORM rather than LNC, a Disease (T047) routes to ICD10CM, a Lab Procedure (T059) routes to LNC, and a Therapeutic Procedure (T061) routes to CPT/ICD10PCS. CVX is also added as a target and preferred when a shared-CUI crosswalk exists (vaccines share generic substance TUIs and are detected via crosswalk presence). When MRSTY is absent, the legacy priority-only routing is preserved.
- Added `category=vaccine` to `canonical_codes.csv` for CVX codes plus a SNOMED-with-CVX-crosswalk fallback. Re-introduced SNOMED canonical candidates per category, gated by MRSTY TUI (e.g. SNOMED conditions only considered when no ICD10CM candidate exists). Added a `semantic_types` column to the enriched `patient_friendly_names.csv` carrying the comma-separated TUIs per CUI.
- Replaced the `drugs_for_indication` context-only stub with a UMLS Metathesaurus relationship walker that resolves medications for a condition via `may_treat` / `may_prevent` / `may_diagnose` / `contraindicated_with_disease` edges. The new uniform response shape drops `drug_name_context`, `reason`, and the `terminology_context_only` status; both success and fallback branches now return the same key set (`source`, `code`, `status`, `relationship_types`, `target_source`, `target_ttys`, `max_depth`, `include_product_groups`, `result_count`, `results`, `diagnosis_context`).
- Hardened the indication walker: substring-prone cycle detection now uses delimited membership; MIN (Multiple Ingredient) RxNorm targets get their real ingredient count instead of a default of 1; the recursive path uses a uniform ` -> ` delimiter so `path.split(" -> ")` yields clean segments; ORDER BY and dedup ROW_NUMBER tiebreakers were made deterministic.
- Added input validation for `drugs_for_indication`: empty `condition` and `code` without `source` (including `source=""`) now raise upfront instead of crashing deep in the call stack.
- Removed the unused `_rxnorm_product_group_expansions` helper.
- Stabilized patient-friendly naming around UMLS-only hierarchy traversal and removed synthetic hierarchy edge generation.
- Archived the old final-resolution materialization path; the live prepared runtime resolver is now the canonical patient-friendly path.
- Added smart title casing for patient-friendly `name` output while preserving `technical_name` source casing, clinical units, acronyms, mixed-case terms, and systematic chemical names.
- Added `--ignore-name-case` to the patient-friendly benchmark comparison so semantic regressions can be separated from display-case differences.
- Recorded the current all-source patient-friendly runtime baseline: 1,127,094 reviewed production codes in 3:47.17 wall time with `--memory-profile fast`.
- Refreshed CI compatibility by updating stale display expectations and lint issues.

### Initial codebase

- Added Medical Terminology for Data Science package identity and GPL-3.0-only license metadata.
- Added a notebook-first `Terminology` facade with `connect(...)`, `connect_remote(...)`, typed result methods, and DataFrame helpers.
- Added a local DuckDB terminology engine for low-memory local execution. `LocalLite*` names remain compatibility aliases for early pre-release users.
- Added exact lookup, hierarchy traversal, same-CUI mapping, and bounded broader/narrower mapping.
- Added patient-friendly name resolution for ICD-10, SNOMED CT, RxNorm, LOINC, CVX, CPT, and HCPCS.
- Added JSONL, CSV, and FHIR R4 ConceptMap outputs.
- Added source inventory, TTY inspection, and name search discovery tools.
- Added CLI, FastAPI, MCP, remote API engine, shared bulk exports, and DataFrame helpers.
- Added versioned public output schemas and real-data smoke scripts.
- Added executable notebook examples and notebook smoke testing against a synthetic DuckDB fixture.
- Added Hatch build/publish workflow and fresh-venv wheel install smoke testing.
- Added Docusaurus documentation with Python notebook quickstarts, terminology notes, UMLS licensing guidance, and release docs.
- Added MCP-compatible terminology, drug, and external evidence tool names. UMLS-backed tools return terminology results; external evidence tools return structured unavailable responses until data adapters are configured.
