---
title: terminology-demo
emoji: 🔎
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
license: other
---

# terminology-demo

Public demo service backing the [medterm4ds docs example](https://terminology.fhir4ds.com/docs/examples/recipes/terminology-search).
Serves the **real medterm4ds FHIR R4 terminology API unmodified**
(`medterm4ds.create_fhir_app`) on free-tier hardware (2 vCPU / 16 GB); the
Space **sleeps after 48 h idle**. It is a demo, not an uptime-bearing API.

Live at: **https://fhir4ds-terminology-demo-server.hf.space**

## API — native FHIR R4 (plus three demo endpoints)

The FHIR surface is the app that ships with medterm4ds; this Space is only
a deployment wrapper (access control, rate limiting, readiness) around it.
Every FHIR route it registers is served as-is:

- `GET /fhir/metadata` — CapabilityStatement (authoritative route list)
- `POST /fhir` — FHIR batch/transaction bundles
- `CodeSystem/$lookup`, `CodeSystem/$validate-code`, `CodeSystem/$search`,
  `CodeSystem/$extract` (GET and POST), `CodeSystem/$subsumes`,
  `CodeSystem/$closure`
- `ValueSet/$validate-code`, `ValueSet/$expand` (plus
  `ValueSet/{id}/$expand` and `ValueSet/{id}/$validate-code`)
- `ConceptMap/$translate` (plus `ConceptMap/{id}/$translate`)
- Resource-level reads/search (`GET/POST /fhir/{type}[/{id}]`)

The FHIR app's own `/docs` (Swagger) and `/openapi.json`, generated from
the real routes, are served at the root.

Demo-only endpoints added by the wrapper:

| Endpoint | Method | Purpose |
|---|---|---|
| `/health` | GET | readiness + version. Reports `db_ready` and `search_ready` separately (cheap: in-memory booleans only); `status: "ready"` only when both are true. **Wins over the FHIR app's own `/health`** (registered first on the composed app) because it carries the split readiness signal |
| `/capabilities` | GET | demo inventory: mounted terminology release, DB sources, surfaced FHIR routes, limits, allow-list, `search_warm` |
| `/athena/concept-map` | GET | the OMOP code → concept_id map this Space serves: release, row count, checksum, the snapshot it was built from, and the URLs of the two files below |
| `/athena/concept-map/<release>.parquet` | GET, HEAD | the map as one Parquet file (see below); byte ranges and `If-None-Match` are honoured |
| `/athena/concept-map/<release>.json` | GET | the same descriptor as a file |

`$search` and `$extract` need the SapBERT/FAISS/GLiNER models; until the
background warm-up finishes they return **503 + Retry-After** instead of
blocking behind a model load.

**Excluded routes: none.** Every route of the FHIR app was exercised within
the free-tier limits (2 vCPU / 16 GB): `$lookup`, `$validate-code`,
`$search` (all four modes), `$extract`, `$subsumes`, `$closure`,
`$expand` (url-form and filter-form), `$translate`, batch `POST /fhir`
and `GET /fhir/metadata` all answer within seconds.

## Access control

No API key in the browser (none to leak). Instead:

- **Origin allow-list** — configurable via the `DEMO_ALLOWED_ORIGINS` env var
  (comma-separated; exact origins or a port range on one host, such as
  `http://localhost:5170-5179` for every port from 5170 to 5179; no wildcards,
  no suffix matching, no `*.fhir4ds.com` patterns; an entry that is not a
  well-formed origin stops the Space at start). `GET /capabilities` lists the
  entries, a range shown as a range. Default:
  `https://terminology.fhir4ds.com` (canonical browser Origin — the docs
  site is GitHub Pages with a CNAME, fronted by Cloudflare for DNS only),
  `https://fhir4ds.com`, `https://www.fhir4ds.com` (main fhir4ds site —
  examples also live there), `http://localhost:3000`,
  `http://localhost:3001` (local dev — the docs site is served on both),
  `http://127.0.0.1:3000` (local dev), and `https://fhir4ds.github.io`
  (Pages default host; harmless, covers previews). The active allow-list
  is printed at startup and exposed in `GET /capabilities`, so operators
  can see what is accepted without reading code. CORS preflight responses
  echo the allow-listed origin; a request with a non-allowed `Origin` gets
  **403**. No credentials are used: no cookies, no Authorization header
  from the page, and `Access-Control-Allow-Credentials` stays off.
- **HF Spaces edge behaviour (important, verified live 2026-11-04):** the
  `*.hf.space` edge proxy **terminates every OPTIONS request itself** —
  the app's runtime log records zero OPTIONS lines while answering
  hundreds of GETs — responding 200 with an `access-control-allow-origin`
  **echoing whatever Origin was sent**. It also **overwrites** the ACAO
  on regular responses with the request-origin echo, even when the app
  sets its own (verified: a 403 refusal with a pinned
  `Access-Control-Allow-Origin: https://terminology.fhir4ds.com` left the
  edge carrying the stranger's origin). No app-side configuration —
  CORSMiddleware, pinned headers, preflight handlers — can change this;
  the app never sees preflights and its CORS headers do not survive the
  edge. The enforcement that actually protects data is the app-level
  **403 on the actual request**: a browser on a non-allowed origin can
  attempt the request (the platform preflight says yes) and can read the
  403 error body, but **no data response is ever returned to it**. For
  spec-conformant preflight refusal, front the Space with a proxy you
  control (e.g. the existing Cloudflare on a custom domain, with a
  transform rule overriding the CORS headers) — that is an owner
  infrastructure decision, not an app change.
- **No-Origin requests are allowed but rate-limited** — `curl`, server-to-
  server clients and HF health probes send no `Origin` header and pass.
- **Per-IP rate limit** — 30 requests/minute sliding window per client IP
  (`DEMO_RATE_LIMIT_PER_MINUTE`), 429 + `Retry-After` beyond. `/health` is
  exempt.

> **This is a speed bump, not authentication.** The `Origin` header is
> browser-supplied and trivially spoofed by any non-browser client. The
> allow-list stops *other websites* from driving their visitors' browsers
> against this Space; it does not make the Space access-controlled, private
> or authenticated. Treat the Space as public.

### Why the browser calls the Space directly

The docs site is hosted on **GitHub Pages, which is static-only** — there is
no server-side proxy, so nothing can hide a key or sign requests. The example
page therefore calls this Space directly, cross-origin, and the origin
allow-list is the **only** browser-side control. Cloudflare sits in front of
the *website* only (DNS for terminology.fhir4ds.com); it does not touch the
Space or its CORS headers, and the app adds no header manipulation that
assumes a proxy. Preflight (`OPTIONS`) is handled explicitly and is cheap:
it never touches the model or the database, so preflight traffic cannot
trigger index loads or double the cold-start cost.

## Data (mounted read-only volumes — NOT baked into the image)

The image contains code only. Two volumes are attached to the Space and
mounted read-only:

1. `/data/lookup.duckdb` — ~217 MB CPT-excluded filtered UMLS DuckDB
   (7 sources: SNOMED CT, ICD-10-CM, ICD-10-PCS, RxNorm, LOINC, HCPCS, CVX)
   built from UMLS 2025AB RRF with `deploy/scripts/export_lookup_db_public.py`
   and verified with `deploy/scripts/verify_lookup_db.py`
   (asserts zero CPT rows/edges).
2. `/data/cache/terminology/2026.10.31.1/` — the `fhir4ds/terminology`
   release 2026.10.31.1 (`without-cpt` variant): `canonical/`, `lexical/`,
   `semantic/` (anchors.faiss 837 MB + per-domain FAISS) and
   `model/esp_468d01ebbab03648/` (SapBERT).

The SapBERT weights and FAISS indexes are loaded from this mount; only the
GLiNER NER weights (~200 MB) are baked into the image at build time.

Note: the mount must contain the **real release directory** (with
`manifest.json` at its root), not symlinks to elsewhere — symlinks pointing
outside the volume resolve to nothing inside the container, the release check
then fails, and the app falls back to trying to download artifacts.

## Licence compliance — IMPORTANT

### CPT exclusion (AMA)

CPT is **excluded entirely** from every artifact this Space serves. The AMA
license (category 3) forbids use of CPT content "in publicly accessible
systems". Both the terminology release (`without-cpt` variant, attested in
its `manifest.json`) and `lookup.duckdb` (verified: zero `SAB='CPT'` rows,
zero edges touching CPT atoms) contain no CPT codes, names, or derived text.

### Required notices (UMLS Metathesaurus license)

This product uses publicly available data courtesy of the U.S. National
Library of Medicine (NLM), National Institutes of Health, Department of
Health and Human Services. Use of the UMLS Metathesaurus is subject to the
UMLS license terms: https://www.nlm.nih.gov/research/umls/licensedcontent/umlslicense.html

- **LOINC(R)** — This material contains content from LOINC(R) Regenstrief.
  Use of LOINC is subject to the LOINC license: https://loinc.org/license/
- **UCUM** — This product includes all or a portion of the UCUM table,
  UCUM codes, and UCUM definitions and is copyright ©1999-2026 Regenstrief
  Institute, Inc. and the Unified Medical Language System (UMLS), and is
  subject to the UCUM license: https://unitsofmeasure.org/license
  (UCUM is distributed with the UMLS Metathesaurus.)
- **SNOMED CT(R)** — This material contains SNOMED CT(R) content from
  SNOMED International. Use of SNOMED CT is subject to SNOMED CT license
  terms: https://www.snomed.org/get-snomed
- **RxNorm** — This product uses publicly available data courtesy of the
  U.S. National Library of Medicine: https://www.nlm.nih.gov/research/umls/rxnorm/
- **ICD-10-CM / ICD-10-PCS / HCPCS** — U.S. Centers for Medicare &
  Medicaid Services; public domain.

### NLM notification (required before distributing UMLS-derived data)

The UMLS license requires notifying NLM before distributing any Metathesaurus
-derived content. Draft email (send from the licence holder's account,
i.e. the account that accepted the UMLS license):

> **To:** umlslicense@nlm.nih.gov
> **Subject:** Notification of distribution of UMLS Metathesaurus derived content
>
> Dear NLM UMLS licensing team,
>
> In accordance with the UMLS Metathesaurus license agreement, we are
> notifying you that we distribute content derived from the UMLS
> Metathesaurus (2025AB) as part of a public demonstration service:
>
> - Service: terminology-demo, a Hugging Face Docker Space at
>   https://fhir4ds-terminology-demo-server.hf.space (source: https://huggingface.co/spaces/fhir4ds/terminology-demo-server)
> - Content distributed: a filtered subset (7 sources: SNOMED CT,
>   ICD-10-CM, ICD-10-PCS, RxNorm, LOINC, HCPCS, CVX; active atoms,
>   hierarchy edges, RxNorm NDC attributes) served via a search/lookup API
>   as read-only DuckDB databases mounted into the service. CPT is excluded.
> - The required license notices for LOINC, UCUM, SNOMED CT, RxNorm and the
>   Metathesaurus attribution are displayed in the Space README at the URL
>   above.
> - Our account under the UMLS license: [LICENSEE ACCOUNT/EMAIL]
>
> Please let us know if any additional steps are required.
>
> Regards,
> [NAME], fhir4ds project

Send this **before** the Space is made public.

## Deploying (status + Joel's remaining steps)

**Done (2026-11-03):** Space created (Docker SDK, cpu-basic, PRO account);
code pushed to the Space repo root (`Dockerfile`, `app.py`,
`startup_data.py`, `requirements.txt`, `README.md`, `NOTICE`); secrets set
(`DEMO_ALLOWED_ORIGINS`, `DEMO_HF_TOKEN`) and variables set
(`DEMO_RATE_LIMIT_PER_MINUTE=30`, `DEMO_LOOKUP_DATASET`);
the CPT-excluded `lookup.duckdb` (207 MB) uploaded to the PRIVATE dataset
**fhir4ds/terminology-demo-data** (never in this public repo — UMLS
redistribution requires the private, token-gated path or a volume mount).

**Data provisioning:** volume mounts win when attached (see below);
otherwise `startup_data.py` fetches `lookup.duckdb` from the private
dataset (with the `DEMO_HF_TOKEN` secret) and the terminology release from
the public `fhir4ds/terminology` repo into the Space's ephemeral `/data`
at container start. Nothing licence-restricted is ever baked into the
image or the public repo.

**Athena snapshot (2026-12-01):** `startup_data.py` also fetches the
athena Parquet snapshot at container start from the PRIVATE model repo
`fhir4ds/athena` (UMLS and SNOMED derived content, CPT excluded; 403 MB,
about 15 s on the HF network) into `/data/cache/athena/<release>/`, read
with the `DEMO_HF_TOKEN` secret (or `HF_TOKEN`). It is optional: when it
cannot be fetched the error is logged and the Space still serves lookup,
search and extract, and the athena ConceptMap (`$translate` with
`url=urn:medterm4ds:athena-conceptmap`) answers 400 with its no-data
remedy. The snapshot itself cannot be downloaded from the Space; the map
below is the only part of it the Space hands out as a file.

**The athena concept map:** the map behind `$translate` on
`urn:medterm4ds:athena-conceptmap` (FHIR system + code → OMOP
`concept_id`). The file is a bulk export of that map, not a FHIR resource:
it is served outside `/fhir`, and `GET /fhir/ConceptMap/...` is not offered
for it, because FHIR R4 reads a resource whole and cannot page one with
millions of rules. The FHIR way to use the map one code at a time is the
operation. When the athena snapshot is loaded, the
Space builds the file from it at container start (about
half a second on a 32-thread host; the descriptor reports the time and the
memory of this container) and keeps it on the volume as
`/data/cache/athena-concept-map/<release>/concept_map.parquet` with a sidecar
`concept_map.json` that names the snapshot release and manifest it was
built from. `GET /athena/concept-map` returns that descriptor. Its `vocabularies` map lists only the
vocabularies the file holds rows for; `system_row_counts` gives the rows per
system and `absent_vocabularies` names the rest with the reason (CPT4 is not
in the snapshot: AMA CPT needs a licence even through athena). The file has
one row per FHIR system and code — `source_system_uri VARCHAR,
source_code VARCHAR, concept_id INTEGER`, zstd, sorted by system and code —
and its rows are exactly what `ConceptMap/$translate` answers for that
code (one shared selection in `medterm4ds.services.athena`), for every
vocabulary with a FHIR system URI except RxNorm Extension: SNOMED CT,
RxNorm, LOINC, ICD-10-CM, ICD-10-PCS, HCPCS, ATC, NDC, CVX, ICD-9-CM and
ICD-9 Procedure (one FHIR system), and ICD-10 (WHO). CPT4 is not in the
snapshot. The file holds codes and concept ids only — no concept names.
A URL names the snapshot release, so a file is immutable
(`Cache-Control: public, max-age=31536000, immutable`, `ETag` = its MD5)
and a URL naming another release is refused with 404. A cached map whose
sidecar does not describe the loaded snapshot is rebuilt before it is
served. The origin allow-list applies as everywhere else. These file
routes are outside the per-minute rate limit: a Parquet reader opens one
file with many small range requests. Without the snapshot the routes answer
503.

**Remaining for Joel — attach volumes (UI-only; the hub API exposes no
volume-mount endpoint as of 2026-11-03):**

1. Open https://huggingface.co/spaces/fhir4ds/terminology-demo-server/settings
2. *Storage* section → mount the repos read-only:
   - dataset `fhir4ds/terminology-demo-data` (private) → `/data`
     (places `lookup.duckdb` at `/data/lookup.duckdb`)
   - model `fhir4ds/terminology` (public) → `/data/cache`
     (the release resolves as `/data/cache/terminology/<release>/`; if the
     mount lands at a different sub-path, set `MEDTERM4DS_TERMINOLOGY_DIR`
     accordingly)
3. Restart the Space. With both volumes attached, the runtime download
   fallback no longer runs and cold start drops by the download time.

**Verify (live):**

```bash
B=https://fhir4ds-terminology-demo-server.hf.space
curl -s $B/health                     # db_ready + search_ready flags
curl -s $B/fhir/metadata              # CapabilityStatement
curl -s -X POST $B/fhir/CodeSystem/\$lookup -H 'Content-Type: application/json' \
     -d '{"resourceType":"Parameters","parameter":[
          {"name":"system","valueUri":"http://snomed.info/sct"},
          {"name":"code","valueCode":"22298006"}]}'
curl -s -X POST $B/fhir/CodeSystem/\$search -H 'Content-Type: application/json' \
     -d '{"resourceType":"Parameters","parameter":[
          {"name":"query","valueString":"heart attack"},
          {"name":"searchMode","valueCode":"hybrid"},
          {"name":"count","valueInteger":3}]}'
```

Hardware: free tier (2 vCPU / 16 GB) is sufficient — everything runs on
CPU (`MEDTERM4DS_MEMORY_PROFILE=low`, DuckDB threads=2).

Cold start (stopped container → query-ready):
- **Live measurement (deployed Space, volumes attached, 2026-11-03):**
  `db_ready` at **t+2 s**, `search_ready` at **t+55 s** after app start.
  First `$search` (hybrid) after ready: **1.3 s**; first `$extract`: 0.4 s.
- Locally (2 vCPU / 16 GB, data on local disk): db_ready ~1-3 s,
  search_ready ~32-42 s. The background warm-up loads the lexical
  indexes, SapBERT, FAISS and the GLiNER/medspaCy pipeline before
  `/health` reports `search_ready: true`. `$search` and `$extract` return
  **503 + Retry-After** until then, rather than blocking behind the model
  load. If warm-up FAILS, `/health` carries a `warm_error` field with the
  reason instead of silently staying "starting".
- On the Space WITHOUT volumes, add the download time for the 207 MB
  lookup DB and the ~4 GB terminology release on first start.
Idle-sleep wake adds Space scheduling on top; allow up to ~2 minutes
(volume-mounted). Health-check start-period is 120 s.

## Building the data artifacts (reproducibility)

```bash
# lookup.duckdb from the local UMLS 2025AB RRF (CPT excluded by design)
python3 deploy/scripts/export_lookup_db_public.py \
    --rrf  data/rrf_2025ab/umls-2025AB-metathesaurus-full.nlm \
    --output lookup.duckdb
python3 deploy/scripts/verify_lookup_db.py --db lookup.duckdb   # gate: zero CPT
```

Terminology release: `fhir4ds/terminology` release `2026.10.31.1`,
`without-cpt` variant (see its `manifest.json` for per-family attestation).
