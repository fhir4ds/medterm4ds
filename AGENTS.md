# medterm4ds

Clinical terminology layer for the fhir4ds stack: lexical + semantic + canonical
serving over UMLS-derived vocabularies, shipped on PyPI as `medterm4ds`
(v0.0.18). Consumed by fhir4ds (pinned dep) and the canonical curation team.

## Layout
- `src/medterm4ds/` — the library (lexical/semantic/canonical serving, embedding
  model stacks, fail-loud serving pin machinery)
- `docs/.ai_loop/` — full-cycle + QC loop (state: `evolution.json`); role files
  are the process authority
- `deploy/hf-spaces/` — the demo HF Space (fhir-server); its admin/write keys
  live in `.env` at the repo root (gitignored, never commit)
- `tests/` — pytest gates. ONE gate process at a time (stacked pytest runs spawn
  duplicate GLiNER/HF-download storms — fleet rule, medterm4ds iter-107/110)

## Commands
- Install: `.venv/bin/uv sync --frozen --extra dev` (or `pip install medterm4ds==0.0.18` for released)
- DuckDB range follows fhir4ds: the CI `duckdb-versions` matrix tests the
  latest patch of each minor line (now 1.5.6 and 2.0.1); move the matrix and
  the `<x.y.z+1` cap together when fhir4ds moves. medterm4ds loads no
  DuckDB extension. The dev lock stays on 1.5.3.
- Test: `.venv/bin/python -m pytest -x` (serial; see the one-gate rule). The gate
  runs in the repo's lock-built `.venv` (uv-managed CPython 3.13 from `uv.lock`;
  resync: `.venv/bin/uv sync --frozen --extra dev`). Never run it on
  `/usr/bin/python3`: its user-site is the shared consumer runtime (see
  Environments; 2026-11-27: 128 false reds there, 0 in `.venv`).
- Space build: `docker build -f deploy/hf-spaces/fhir-server/Dockerfile ...`
- The AI loop advances via `fleet-loop-v2 status medterm4ds` / amux sends

## Environments
Two environments, one owner each (agreed with the fhir4ds lane, 2026-11-28):
- The shared `/usr/bin/python3` user-site (`~/.local/lib/python3.10/site-packages`)
  is the runtime baseline where released medterm4ds is consumed by fhir4ds.
  Never install, upgrade or downgrade anything there without asking the owner:
  fhir4ds and other projects share it.
- medterm4ds develops and tests only in this repo's `.venv`. The user-site
  carries the PyPI release, not this branch, and its `medspacy` import is
  broken there (NumPy 2 vs spaCy 3.7 wheels) — known, and not ours to fix
  unilaterally.
- Never expose the user-site to an installer through symlinks (a venv whose
  `site-packages` links into it): `uv pip install` then rewrites those
  packages in place inside the user-site (2026-11-28/29: 51 distributions,
  same versions). Test venvs are real copies, and a file count is not an
  integrity check — compare hashes.

## Gotchas
- Default terminology release is 2026.12.9.1 (encoder esp_f6c5c18d5f3ee3b5,
  render policy rp_1891c4cb719d; moved from 2026.11.14.2 on 2026-12-09 by Joel's
  ruling via the canonical lane);
  `data cache-refresh` stages-then-swaps — never pre-deletes families.
- Two database schemas ship: prepared (`data build-duckdb`: has `mt4ds.*`)
  and slim `lookup.duckdb` (`mt.connect()` auto-provision, the Space: only
  mrconso/mrrel/mrsat, no `mt4ds`, no `LAT` column). Code reading either is
  tested against both (`tests/slim_lookup_fixture.py`); v0.0.16 crashed the
  canonical search fallback on the slim one.
- Environment pins: `MEDTERM4DS_EMBEDDING_MODEL_DIR` / `MEDTERM4DS_SPACE` must
  point at the current model stack (see fhir4ds configs).
- Never edit `docs/.ai_loop/` state files by hand; the loop owns them.
- Licensing: demo/public artifacts exclude SNOMED/UMLS-CUI/CPT content
  (Joel ruling 2026-10-30).
- Dev box fault (2026-11-27): "impossible" TypeErrors (`'int' object is not
  callable`, `str_iterator` arguments) or `segfault at 0 ip 0` inside pure-Python
  loops are a machine-level fault on this host (a bytecode instruction executing
  twice; core-dump evidence), not a code bug — rerun in a fresh process. Evidence:
  `~/.local/share/medterm4ds-f51-evidence/`.
- A `$` in a Dockerfile `LABEL` is a variable reference: write `\$lookup`
  (`$$lookup` yields nothing). The fhir-server image described itself as a
  server "with , -code, , , , , , ." until 2026-12-01.
- Benchmarks: run the previous release's tag through the battery in the same
  session as the control. Recorded numbers do not reproduce across days
  (hybrid search 72 ms recorded for v0.0.14, 146-152 ms on the v0.0.14 tag a
  week later); only same-session numbers are comparable.
- The live demo Space (`fhir4ds/terminology-demo-server`) is deployed from
  its own repo on huggingface.co, not from `deploy/hf-spaces/terminology-demo/`:
  a change here is live only after it is pushed there (clone the Space repo,
  copy the changed files, push with the org `HF_TOKEN` from `.env`; the
  `SPACE_*_KEY` values are not git credentials). On 2026-11-16 the athena
  startup hook was added here and never pushed, so the Space served no
  athena until 2026-12-01. Athena is fetched at container start from the
  private model repo `fhir4ds/athena`; the publish script refuses a repo that
  is not private.
- A full gate needs ~30 GB of free disk (2026-12-27): the live `ts109`–`ts111`
  conformance tests each download the 4–5 GB 2026.10.31.1 release into their
  own pytest tmp root, and pytest keeps the last three runs under
  `/tmp/pytest-of-jmontavon`. Check `df -h /` first and stop the run if the
  volume nears full; the box is shared.
- DuckDB accepts `COPY ... TO ?` with a bound path, writes nothing and
  raises nothing. Build the target path with `core.sql.sql_literal` and
  check that the file exists afterwards.
