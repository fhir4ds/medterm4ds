"""EV5696 — QC-11 cross-service-concurrency.

EV5696-1 / EV5696-2 (LOW): the REST app answered 500 text/plain
(``RuntimeError: cannot schedule new futures after shutdown``) for a request
that arrived while the lifespan exited or after it, and cancelled a call that
was still queued. The FHIR twin answers 503 (EV5663-6); the REST surface had
neither the lane guard nor the wait-without-cancel shutdown.
"""
from __future__ import annotations

import asyncio
import threading

import httpx
import pytest

from medterm4ds.apps.api import ApiSettings, create_app

pytest.importorskip("fastapi")

CODES = [{"source": "ICD10CM", "code": "E11.9"}]


def _app(tmp_path):
    from test_api_app import _make_duckdb, _settings

    db_path = tmp_path / "umls.duckdb"
    _make_duckdb(db_path)
    return create_app(_settings(db_path, prepare_cache=False))


def _is_503(response: httpx.Response) -> bool:
    return (
        response.status_code == 503
        and response.headers["content-type"].startswith("application/json")
        and "detail" in response.json()
    )


def test_requests_at_lifespan_exit_answer_503_not_500_ev5696_1(tmp_path):
    app = _app(tmp_path)
    state = app.state
    entered = threading.Event()
    release = threading.Event()

    async def scenario():
        lifespan = app.router.lifespan_context(app)
        async with lifespan:
            real = state.engine.get_code_infos

            def gated(*args, **kwargs):
                entered.set()
                assert release.wait(30), "the gate was never released"
                return real(*args, **kwargs)

            state.engine.get_code_infos = gated
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                in_flight = asyncio.create_task(client.post("/lookup", json={"codes": CODES}))
                while not entered.is_set():
                    await asyncio.sleep(0.01)
                queued = asyncio.create_task(client.post("/lookup", json={"codes": CODES}))
                await asyncio.sleep(0.1)  # the queued request waits on the worker
                exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
                # The exit drains the worker on the event loop until EV5696-2;
                # open the gate before the exit reaches the drain.
                state.engine.get_code_infos = real
                release.set()
                first, second = await asyncio.gather(in_flight, queued)
                await exiting
                late = await client.post("/lookup", json={"codes": CODES})
                health = await client.get("/health")
        return first, second, late, health

    first, second, late, health = asyncio.run(scenario())
    assert first.status_code == 200, first.text
    assert _is_503(second), (second.status_code, second.text)
    assert _is_503(late), (late.status_code, late.text)
    assert health.status_code == 200 and health.json()["ready"] is False


def test_health_answers_while_the_exit_waits_for_the_call_in_flight_ev5696_2(tmp_path):
    """The exit drains the worker off the event loop (EV5663-7 on the REST app)."""
    app = _app(tmp_path)
    state = app.state
    entered = threading.Event()
    release = threading.Event()

    async def scenario():
        lifespan = app.router.lifespan_context(app)
        async with lifespan:
            real = state.engine.get_code_infos

            def gated(*args, **kwargs):
                entered.set()
                assert release.wait(30), "the gate was never released"
                return real(*args, **kwargs)

            state.engine.get_code_infos = gated
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                in_flight = asyncio.create_task(client.post("/lookup", json={"codes": CODES}))
                while not entered.is_set():
                    await asyncio.sleep(0.01)
                exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
                await asyncio.sleep(0.1)  # the exit has closed the lane and is draining
                assert not exiting.done()
                health = await asyncio.wait_for(client.get("/health"), 5)
                await asyncio.sleep(0.1)
                assert not exiting.done()
                state.engine.get_code_infos = real
                release.set()
                first = await in_flight
                await exiting
        return health, first

    health, first = asyncio.run(scenario())
    assert first.status_code == 200, first.text
    assert health.status_code == 200 and health.json()["ready"] is False
