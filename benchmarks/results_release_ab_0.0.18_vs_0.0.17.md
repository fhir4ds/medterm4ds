# Release A/B latency: v0.0.18 (49dac92) vs v0.0.17 (cef983b)

Run 2026-12-27T19:18:00+00:00 by `benchmarks/release_ab_bench.py` (5 rounds, A/B then B/A, 15 timed calls per probe per round, samples pooled across rounds; median and interquartile range in ms). Candidate = `chore/v0.0.18-ai-loop` at 49dac92; control = tag `1c167d5` (v0.0.17) in a detached worktree. Same interpreter and site-packages (repo `.venv`), same `data/umls_current.duckdb`, same terminology release 2026.12.9.1 stack, `MEDTERM4DS_NATIVE_THREADS=8`, DuckDB `threads=8`, `memory_limit=12GB`.

Versions (both arms): Python 3.13.13, duckdb 1.5.3, torch 2.12.1, faiss-cpu 1.14.3, numpy 2.4.6; arm imports: candidate `/home/jmontavon/src/medterm4ds/src/medterm4ds/__init__.py`, control `/tmp/opencode/bench/control/src/medterm4ds/__init__.py`. Machine: Linux-6.18.33.2-microsoft-standard-WSL2-x86_64-with-glibc2.35, 32 CPUs, 1-min load average 5.8 at start (shared box). Failed arm runs: 0.

Numbers are comparable only within this session (AGENTS.md, Benchmarks); rerun both arms to compare against another release.

| probe | candidate median (ms) | candidate IQR | control median (ms) | control IQR | ratio |
|---|---:|---|---:|---|---:|
| $closure add 2 concepts | 0.001 | 0.000–0.001 | 0.001 | 0.000–0.001 | 1.00 |
| $expand isa SNOMED | 108.0 | 105.5–110.6 | 95.402 | 93.674–98.197 | 1.13 |
| $lookup SNOMED | 13.499 | 12.929–14.127 | 13.332 | 12.909–13.786 | 1.01 |
| $search metformin | 28.560 | 27.116–29.632 | 29.742 | 28.729–31.278 | 0.96 |
| $subsumes depth 8 | 476.9 | 473.0–485.2 | 373.1 | 369.4–381.9 | 1.28 |
| $subsumes parent-child | 100.9 | 98.877–102.2 | 90.777 | 88.826–95.190 | 1.11 |
| $translate SNOMED->ICD-10-CM | 646.9 | 641.2–656.1 | 646.2 | 641.3–657.7 | 1.00 |
| REST /resolve 2 codes | 22.573 | 21.930–23.200 | 22.462 | 21.922–22.873 | 1.00 |
| batch 10 $lookup | 125.4 | 124.4–127.2 | 125.1 | 124.0–129.3 | 1.00 |
| fixture $closure | 25.119 | 23.633–26.411 | 21.196 | 20.161–22.209 | 1.19 |
| fixture $expand filter | 4.879 | 4.740–5.142 | 4.866 | 4.728–5.079 | 1.00 |
| fixture $expand isa | 9.591 | 9.012–10.509 | 8.369 | 8.029–8.679 | 1.15 |
| fixture $expand list | 0.869 | 0.774–0.962 | 0.897 | 0.855–0.959 | 0.97 |
| fixture $lookup | 2.203 | 2.123–2.299 | 2.184 | 2.088–2.359 | 1.01 |
| fixture $lookup json | 2.242 | 2.195–2.335 | 2.203 | 2.131–2.318 | 1.02 |
| fixture $lookup xml | 2.269 | 2.170–2.419 | 2.233 | 2.153–2.417 | 1.02 |
| fixture $subsumes | 5.822 | 5.635–6.196 | 5.439 | 5.296–5.832 | 1.07 |
| fixture $translate | 3.382 | 3.296–3.576 | 3.321 | 3.243–3.466 | 1.02 |
| fixture $validate-code | 2.193 | 2.134–2.309 | 2.115 | 2.053–2.225 | 1.04 |
| fixture $validate-code VS | 2.209 | 2.142–2.330 | 2.215 | 2.130–2.340 | 1.00 |
| hierarchy ancestors ICD10CM E11.9 depth 40 | 93.866 | 92.252–97.770 | 86.479 | 83.106–90.153 | 1.08 |
| hierarchy ancestors SNOMED 44054006 depth 40 | 1590.2 | 1569.5–1603.9 | 428.9 | 422.2–434.8 | 3.71 |
| hierarchy descendants SNOMED 73211009 depth 3 limit 200 | 165.3 | 161.1–167.4 | 149.7 | 147.2–155.1 | 1.10 |
| optimize SNOMED 3 codes | 21550.6 | 21344.1–21827.2 | 34457.7 | 34382.3–34995.2 | 0.62 |
| resolve 5000 codes | 19795.4 | 19721.8–19822.2 | 19754.0 | 19733.3–19783.1 | 1.00 |
| search canonical sources=RXNORM count=1 | 46.239 | 33.979–48.077 | 47.288 | 46.137–48.763 | 0.98 |
| search canonical sources=RXNORM count=20 | 45.478 | 44.183–47.190 | 45.639 | 44.279–46.948 | 1.00 |
| search canonical sources=RXNORM count=5 | 46.679 | 44.981–48.126 | 46.788 | 45.691–48.306 | 1.00 |
| search canonical sources=all count=20 | 31.347 | 29.735–43.736 | 48.293 | 46.954–49.851 | 0.65 |
| search hybrid sources=RXNORM count=1 | 45.686 | 42.775–141.5 | 36.459 | 25.895–42.353 | 1.25 |
| search hybrid sources=RXNORM count=20 | 39.981 | 35.024–90.610 | 42.884 | 39.047–50.734 | 0.93 |
| search hybrid sources=RXNORM count=5 | 41.928 | 38.900–133.7 | 39.938 | 28.964–44.670 | 1.05 |
| search hybrid sources=all count=20 | 116.9 | 97.112–143.4 | 101.2 | 86.673–140.7 | 1.16 |
| search lexical sources=RXNORM count=1 | 1.646 | 0.372–1.742 | 2.049 | 1.963–2.219 | 0.80 |
| search lexical sources=RXNORM count=20 | 2.323 | 0.467–2.718 | 4.499 | 4.224–14.150 | 0.52 |
| search lexical sources=RXNORM count=5 | 1.670 | 0.441–1.842 | 2.323 | 2.244–2.452 | 0.72 |
| search lexical sources=all count=20 | 13.082 | 5.878–56.485 | 13.235 | 5.925–56.897 | 0.99 |
| search semantic sources=RXNORM count=1 | 20.603 | 18.488–75.686 | 18.801 | 17.773–20.209 | 1.10 |
| search semantic sources=RXNORM count=20 | 22.919 | 20.087–79.385 | 20.227 | 19.561–22.198 | 1.13 |
| search semantic sources=RXNORM count=5 | 21.597 | 19.025–95.021 | 18.744 | 17.870–20.637 | 1.15 |
| search semantic sources=all count=20 | 78.519 | 77.058–80.336 | 78.967 | 76.516–81.358 | 0.99 |

Search rows answered per query (rows differ only where v0.0.17 returned an empty or short page under `sources=['RXNORM']`):

| probe | query | candidate rows | control rows |
|---|---|---:|---:|
| search lexical sources=RXNORM count=1 | hemoglobin a1c | 1 | 0 |
| search lexical sources=RXNORM count=5 | hemoglobin a1c | 3 | 0 |
| search lexical sources=RXNORM count=20 | hemoglobin a1c | 3 | 0 |
| search semantic sources=RXNORM count=1 | hemoglobin a1c | 1 | 0 |
| search semantic sources=RXNORM count=5 | hemoglobin a1c | 5 | 0 |
| search semantic sources=RXNORM count=20 | hemoglobin a1c | 20 | 1 |
| search hybrid sources=RXNORM count=1 | hemoglobin a1c | 1 | 0 |
| search hybrid sources=RXNORM count=5 | hemoglobin a1c | 5 | 0 |
| search hybrid sources=RXNORM count=20 | hemoglobin a1c | 20 | 0 |

## BENCH-001 after fix (2026-12-28)

Same harness, same control (`cef983b`), same method (candidate at `2f09bf0`,
which carries the fix: both walks run level by level over a visited set and
stop when a level adds nothing), `--only hierarchy,optimize,fhir`, 5
interleaved rounds, 15 timed calls per probe per round (hierarchy 8,
optimize 2). Load average 4.8 at the start. 0 failed arm runs. Raw samples
kept in the session scratch; numbers are comparable only within a session,
so the control was rerun here rather than reused from above.

| probe | candidate median (ms) | candidate IQR | control median (ms) | control IQR | ratio | ratio before the fix (above) |
|---|---:|---|---:|---|---:|---:|
| hierarchy ancestors SNOMED 44054006 depth 40 | 186.5 | 182.7–191.8 | 424.9 | 416.1–433.6 | 0.44 | 3.71 |
| hierarchy ancestors ICD10CM E11.9 depth 40 | 75.0 | 73.0–76.3 | 87.6 | 86.1–88.7 | 0.86 | 1.08 |
| hierarchy descendants SNOMED 73211009 depth 3 limit 200 | 130.8 | 128.5–134.6 | 151.0 | 146.9–154.9 | 0.87 | 1.10 |
| $subsumes depth 8 | 289.1 | 285.6–292.6 | 375.8 | 369.2–381.4 | 0.77 | 1.28 |
| $subsumes parent-child | 69.0 | 67.9–71.0 | 91.1 | 89.5–92.7 | 0.76 | 1.11 |
| $expand isa SNOMED | 74.8 | 71.9–76.6 | 95.7 | 93.0–97.2 | 0.78 | 1.13 |
| $closure add 2 concepts | 0.001 | 0.0–0.001 | 0.001 | 0.0–0.001 | 1.00 | 1.00 |
| optimize SNOMED 3 codes | 24 125 | 23 886–24 271 | 39 432 | 38 901–39 441 | 0.61 | 0.62 |
| $lookup SNOMED / batch 10 $lookup | 13.2 / 125.8 | | 13.3 / 125.6 | | 0.99 / 1.00 | 1.01 / 1.00 |
| $translate SNOMED->ICD-10-CM | 646.8 | 640.8–658.1 | 644.6 | 640.0–652.6 | 1.00 | 1.00 |
| $search metformin (in the `fhir` group) | 28.4 | 27.2–30.0 | 31.1 | 29.4–32.2 | 0.91 | — |

Depth ladder on `terms.hierarchy('SNOMEDCT_US','44054006', direction='ancestors')`,
one process per arm, 5 calls per cell after one warm-up call, same session;
rows identical between the arms at every depth:

| max_depth | fixed median ms | v0.0.17 median ms | ratio | before the fix |
|---|---:|---:|---:|---:|
| 3 | 188 | 225 | 0.84 | 1.26 |
| 5 (API default) | 237 | 309 | 0.77 | 1.23 |
| 8 | 185 | 326 | 0.57 | 1.07 |
| 20 | 188 | 444 | 0.42 | 1.96 |
| 40 | 196 | 434 | 0.45 | 3.67 |

ICD-10-CM E11.9 ancestors at depth 40: 81 ms (first call, control 100 ms),
4 rows, equal. The cost no longer depends on `max_depth` (188–237 ms from
depth 3 to 40, the spread is the warm-up order of the cells).
