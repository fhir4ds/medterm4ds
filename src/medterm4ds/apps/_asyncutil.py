"""Shared async helpers for the medterm4ds app layer.

Both `mcp.py` and `fhir_api.py` need to offload synchronous DuckDB-touching
work to a single-worker ThreadPoolExecutor (DuckDB Python connections are
not thread-safe under concurrent use). This module centralizes that helper
so the two apps don't drift apart.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial


async def run_db(executor: ThreadPoolExecutor, func, *args, **kwargs):
    """Offload a sync call to the given single-worker executor.

    `executor` is per-app (lives on McpRuntime.db_executor or
    app.state.db_executor) so multiple servers in one process get
    independent workers and clean teardown.
    """
    if executor is None:
        # QC-420 (LOW): run_in_executor(None, ...) silently falls back to the
        # loop's DEFAULT executor — post-close straggler tools then ran on a
        # second thread pool against a torn-down runtime (some succeeding,
        # some raising 'engine not ready'). Keep the documented contract:
        # handlers run between open() and close(); a missing executor is a
        # shutdown race, so fail fast.
        raise RuntimeError(
            "db executor is not available (server not opened or already closed)"
        )
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(executor, partial(func, *args, **kwargs))


async def run_lane(state, executor, refused, func, *args, on_lane=None, **kwargs):
    """Run ``func`` on one of the app's single-worker lanes, or refuse.

    EV5696-A1 / CR6-008: the lane rule of the REST and FHIR apps in one
    place. ``state.ready`` says whether the app is serving. It is read
    before the call is queued (``refused()`` answers then) and again on the
    worker right before the call would run (``on_lane``; ``refused`` when
    not given): a call that waited in the queue while the lifespan exited
    is answered there and does not run, instead of failing on the shut
    executor (a 500). The two callbacks build the app's own refusal: REST
    raises ``HTTPException(503)``, FHIR returns an OperationOutcome
    ``Response``.
    """
    if not getattr(state, "ready", False):
        return refused()
    refused_on_lane = on_lane if on_lane is not None else refused

    def guarded():
        if not getattr(state, "ready", False):
            return refused_on_lane()
        return func(*args, **kwargs)

    return await run_db(executor, guarded)


async def drain(executor: ThreadPoolExecutor) -> None:
    """Wait for the lane's worker off the event loop, cancelling nothing.

    The call in flight is served to the end and the calls still queued are
    answered on the worker (by ``run_lane``'s second check); the loop keeps
    serving /health and everything else meanwhile (EV5663-7, EV5696-2).
    """
    await asyncio.to_thread(executor.shutdown, wait=True)
