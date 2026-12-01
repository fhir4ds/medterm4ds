# Native memory-corruption crashes in the search path (WSL2) — host-level execution fault

Date: 2026-11-04. Found while benchmarking AMUX-63 (fusion depth sweep).
Board is off for this repo, so this file is the task record. The original
investigation follows as written; see "Resolution (2026-11-28)" at the end
for what the fault turned out to be.

## Symptom

Any process performing more than ~10 `SearchService.hybrid()` (or bare
`lexical()`) calls dies nondeterministically (~30–70% of processes) with
one of:

- absurd `TypeError`s from pure-Python frames, e.g.
  `'set_iterator' object is not callable` at
  `all(t in low for t in q_token_set)` (services/search.py lexical
  surface pass), `'str_ascii_iterator' object is not callable` at
  `"".join(...)` in `_strip_accents` (search.py:696),
  `descriptor 'join' for 'str' objects doesn't apply to a 'code' object`
- `Fatal Python error: _PyEval_EvalFrameDefault: Executing a cache.`
  with `<invalid frame>`
- silent SIGSEGV/SIGABRT; `dmesg` shows the fault inside the CPython
  binary in a refcount increment (`mov eax,[rcx]; inc eax`), and WSL
  `CaptureCrash` entries for the python processes.

These are Python-object corruption symptoms (builtin slots / method
caches holding iterator objects), i.e. native heap corruption, not
logic errors.

## What was ruled out

- **Not depth-dependent** — crashes at HYBRID_CANDIDATE_DEPTH 10/25/100.
- **Not a CPython version bug** — reproduces on uv cpython 3.12.13 and
  3.13.13.
- **Not faiss/torch threading** — persists with
  `OMP_NUM_THREADS=1`, `faiss.omp_set_num_threads(1)`,
  `torch.set_num_threads(1)`, `TOKENIZERS_PARALLELISM=false`.
- **Not faiss/numpy ABI** — numpy 2.2.6 pin did not help; also crashes
  with FAISS never called.
- **Not torch** — crashes with a `lexical()`-only loop, semantic engine
  never ensured (extension modules at crash: `duckdb`, `pydantic_core`
  only).
- **Not duckdb** — stubbing `sys.modules['duckdb']` before import (real
  code never runs) still crashes.
- **Not GC** — `gc.disable()` does not help.
- **Not bytecode cache** — clearing all `__pycache__` +
  `PYTHONDONTWRITEBYTECODE=1` does not help.
- **Not C-level buffer overrun caught by allocator** —
  `PYTHONMALLOC=debug` reports nothing before the crash.
- **Not the code itself under light load** — a synthetic pure-Python
  string/set/unicodedata stress with the same shape passes; loading the
  stack and doing nothing passes; short sequences often pass.

## Environment

WSL2 2.7.12.0, kernel 6.18.33.2-microsoft-standard-WSL2, 32 cores,
64 GB RAM, no EDAC/hardware-error log entries, `.wslconfig` only sets
`vmIdleTimeout=-1` (no autoMemoryReclaim). faiss-cpu 1.14.3,
torch 2.12.1+cu130 (CPU use), transformers 4.57.6, numpy 2.4.6.

## Working hypothesis

Environment-level memory corruption inside the WSL2 VM affecting
long-running python processes, or a native dependency corrupting the
CPython heap in a way that only manifests under the allocation pattern
of the real BM25 surface pass (large working set, many small string/set
allocations). Next steps: gdb/valgrind on a crashing minimal repro, or
reproduce on another host / native Linux box to split machine vs code.

## Practical consequence

Benchmark/sweep runs must be checkpointed and retried in subprocesses
(see `benchmarks/depth_sweep.py`). Long-lived servers may be affected
too — possibly relevant to flakiness seen by the fhir4ds lane.

## Resolution (2026-11-28)

The symptom above is the same fault as fhir4ds's FHIR4-51, and it is not
in medterm4ds. A core dump of a minimal reproduction shows the
interpreter executing one bytecode instruction twice with memory intact.

- **Reproduction**: a loop running this module's `_surface_distance` and
  `_strip_accents` verbatim plus one small faiss call per batch, with
  numpy + faiss-cpu only (no torch, transformers, duckdb or medterm4ds
  code; 31 idle OpenBLAS threads from `import numpy` present). Fault
  after 2 h 07 min.
- **Fault-time registers** (decoded from the core): `rip = 0`; the
  instruction being executed is the inner `FOR_ITER`; `TOP()` is a `str`;
  the stack pointer is one slot above the real iterator, so the loop
  called a string's null `tp_iternext`.
- **The frame is fully consistent**: every local, both DP rows and both
  iterators match an exact recomputation at (i=4, j=10). The value stack
  is exactly what one `LOAD_FAST a` executed twice produces, and the
  string's refcount carries exactly the one orphaned push.
- **Reading**: no user-space mechanism executes a straight-line
  instruction twice while memory stays sane, and the same bytecode had
  run about a billion times cleanly in the bare loop. The fault is below
  the interpreter: the CPU, the interrupt/VM-exit register save-restore
  path, or the hypervisor. Which of those it is, and what triggers it, is
  not identified.

Every item under "What was ruled out" above holds, and so do these:
thread-pool pinning, the number of OpenMP runtimes (the pip stack loads
three), heap corruption, and torch/faiss/DuckDB. None is needed for the
fault.

Occurrence is bursty and varies by orders of magnitude across days on
this host: 2026-11-04, 30-70% of processes after more than 10 calls;
2026-11-25, 7 of 55 fhir4ds legs, all inside three clock hours;
2026-11-27, one fault in 2.1 worker-hours of the reproduction;
2026-11-28, none in more than 125 worker-hours of the same reproduction.
A clean run on this host bounds the rate for its own window only.

Consequences:

- "Impossible" TypeErrors in pure Python, `segfault at 0 ip 0`, or
  `Executing a cache` on this host are this fault. Rerun in a fresh
  process; do not debug them as code.
- The practical consequence above stands and is the only mitigation:
  checkpoint, subprocess isolation, retry, and never a silent failure. A
  fault that lands on a tolerating instruction shows up as a swallowed
  error, so count swallowed failures and treat a nonzero count as a
  fault.
- `MEDTERM4DS_NATIVE_THREADS` (opt-in) sizes thread pools. It is not a
  fix for this.
- Evidence and tools (core, decoder, simulator, farm logs) are kept at
  `~/.local/share/medterm4ds-f51-evidence/` on the dev box; the
  consumer-side record is fhir4ds card FHIR4-51.
