"""Native thread-pool pinning for the ML serving stack (opt-in).

FHIR4-51 (2026-11-25): fhir4ds' hybrid-search benchmark hit SIGSEGV
(call through a null function pointer) ~2-5 min into long runs on WSL2,
plus intermittent *impossible* pure-Python errors on the search path
(``unicodedata.combining() argument must be a unicode character, not
str_iterator``, ``string index out of range``, ``'int' object is not
callable``). This module was built on the theory that the torch/faiss
OpenMP pools racing DuckDB workers corrupt the process, and pinned the
pools by default. That theory is REFUTED (2026-11-27): the smallest
reproduction — the bare distance loop plus one faiss call per batch,
with no torch, DuckDB or medterm4ds code — faulted the same way, and
its core dump shows one bytecode instruction executing twice with
memory intact: an execution fault below the interpreter on the
reporting machine, not a pool race. The lower crash rate measured
after the pin shipped cannot be attributed to it: the fault comes in
bursts, and the before and after measurements fell in different hours.
Pinning is therefore NOT a stability fix. It is an operator tool for
bounding oversubscription when medterm4ds shares a host with other
pool owners.

The knob:

- ``MEDTERM4DS_NATIVE_THREADS=N`` pins ``torch.set_num_threads`` /
  ``torch.set_num_interop_threads`` / ``faiss.omp_set_num_threads`` at
  engine load and sizes the DuckDB connections the LIBRARY opens.
- Unset (the default) or ``0``: nothing is pinned; every pool keeps
  its own default, as before this module existed.
- The value is also exported to OMP/MKL/OPENBLAS_NUM_THREADS before
  torch/faiss import so late-loading native libs honor it. numpy's
  OpenBLAS builds its pool at ``import numpy``, before medterm4ds
  runs, so only an env var set before Python starts sizes that one.
- Distinct from ``MEDTERM4DS_THREADS``, which remains the DuckDB knob
  for the bundled apps.
"""

from __future__ import annotations

import logging
import os

from medterm4ds.core.env import env_int

logger = logging.getLogger(__name__)

# Env vars that must be set before a native lib loads to be honored by
# its OpenMP runtime; exported when the operator opts in.
_FORWARDED_VARS = ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS")

_applied: int | None = None


def native_thread_count() -> int | None:
    """Resolve the requested thread count WITHOUT importing torch/faiss.

    Pure env parsing, so DuckDB-only paths (``mt.connect()``) can size
    their connections without dragging the ML stack into the process.
    Returns None when the operator did not opt in (unset or ``0``).
    """
    explicit = env_int("MEDTERM4DS_NATIVE_THREADS", minimum=0)
    return explicit or None


def duckdb_thread_config() -> dict[str, int] | None:
    """DuckDB connect ``config=`` for connections the LIBRARY opens.

    Returns None when no pin is configured, which leaves DuckDB's own
    default in place. Connections the HOST opens remain the host's
    responsibility.
    """
    threads = native_thread_count()
    if threads is None:
        return None
    return {"threads": threads}


def apply_thread_pinning() -> int | None:
    """Pin torch/faiss thread pools when the operator opted in; repeatable.

    Returns the applied thread count, or ``None`` when no pin was
    requested. The first successful pin is latched for the process:
    engines call this on every load and the pin is process-wide.
    Invalid values raise a named ``ValueError`` from ``env_int`` at load
    time — a typo'd knob must not silently run unpinned.
    """
    global _applied
    if _applied is not None:
        return _applied

    threads = native_thread_count()
    if threads is None:
        return None

    for var in _FORWARDED_VARS:
        os.environ[var] = str(threads)

    try:
        import torch

        torch.set_num_threads(threads)
        # Interop pool (default = all cores). Must run before interop
        # work starts; "already initialized" is benign — the pin came
        # too late but nothing is corrupted by skipping it.
        try:
            torch.set_num_interop_threads(threads)
        except RuntimeError:
            logger.info(
                "torch interop pool already initialized — "
                "set_num_interop_threads skipped"
            )
    except ImportError:
        pass
    try:
        import faiss

        faiss.omp_set_num_threads(threads)
    except ImportError:
        pass

    logger.info("Native thread pools pinned to %d thread(s)", threads)
    _applied = threads
    return threads
