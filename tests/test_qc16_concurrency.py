"""QC-11 cross-service-concurrency (v0.0.16).

EV5663 (SKEPTIC) and EV5664 / EV5665 (HISTORIAN / EXPLORER). A failing
regression test per issue, written before its fix. HTTP concurrency probes
go through httpx ``ASGITransport`` + ``asyncio.gather`` (TestClient serves
one request at a time). Synthetic databases only.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import duckdb
import pytest

pytest.importorskip("fastapi")
import httpx  # noqa: E402

from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app  # noqa: E402

SNOMED = "http://snomed.info/sct"
ATHENA_MAP = "urn:medterm4ds:athena-conceptmap"
CONCEPT_ID = "urn:athena:concept-id"
DEPLOY = Path(__file__).resolve().parents[1] / "deploy" / "hf-spaces" / "terminology-demo"


def _make_db(path: Path) -> None:
    con = duckdb.connect(str(path))
    con.execute("""CREATE TABLE mrconso (
        CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,
        SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR
    )""")
    con.executemany(
        "INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("73211009", "PT", "Diabetes mellitus", "A73211009", "N", "SNOMEDCT_US", "C0011849"),
            ("44054006", "PT", "Type 2 diabetes mellitus", "A44054006", "N", "SNOMEDCT_US", "C0011847"),
        ],
    )
    con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
    con.execute("INSERT INTO mrrel VALUES ('A44054006', 'A73211009', 'isa', 'PAR')")
    con.close()


def _fhir_app(root: Path, name: str):
    db = root / f"{name}.duckdb"
    _make_db(db)
    return create_fhir_app(FhirApiSettings(
        db_path=db,
        search_index_dir=str(root / f"no_index_{name}"),
        prepare_cache=False,
    ))


def _lookup_url(code: str = "44054006") -> str:
    return f"/fhir/CodeSystem/$lookup?system=urn:oid:2.16.840.1.113883.6.96&code={code}"


def _is_503_outcome(response: httpx.Response) -> bool:
    return (
        response.status_code == 503
        and response.headers["content-type"].startswith("application/fhir+json")
        and response.json().get("resourceType") == "OperationOutcome"
    )


def _run_threads(count: int, target) -> list:
    barrier = threading.Barrier(count, timeout=20)
    results: list = [None] * count
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        barrier.wait()
        try:
            results[index] = target()
        except BaseException as exc:  # reported by the test
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not errors, errors
    return results


# ---------------------------------------------------------------------------
# EV5663-4 (MEDIUM) — recover_parked_dir deletes the unit another reader put back
# ---------------------------------------------------------------------------

def _park_unit(base: Path) -> Path:
    shutil.rmtree(base, ignore_errors=True)
    parked = base.parent / f".stale-{base.name}-999999"
    shutil.rmtree(parked, ignore_errors=True)
    (parked / "sub").mkdir(parents=True)
    (parked / "manifest.json").write_text("{}")
    (parked / "sub" / "data.bin").write_text("unit")
    return parked


@pytest.mark.parametrize("forced", [False, True])
def test_two_readers_never_lose_the_parked_unit_ev5663_4(tmp_path, monkeypatch, forced):
    from medterm4ds.core import staging

    base = tmp_path / "cache" / "unit"
    rounds = 20 if forced else 60
    lost = put_back = 0
    for _ in range(rounds):
        _park_unit(base)
        barrier = threading.Barrier(2, timeout=20)
        original = staging._complete_mtime

        def mtime(path, _original=original, _barrier=barrier):
            value = _original(path)
            # Both readers have listed the leftovers before either restores.
            _barrier.wait()
            return value

        if forced:
            monkeypatch.setattr(staging, "_complete_mtime", mtime)
        try:
            results = _run_threads(2, lambda: staging.recover_parked_dir(base))
        finally:
            monkeypatch.setattr(staging, "_complete_mtime", original)
        put_back += sum(1 for result in results if result is True)
        if not staging.is_present(base) or not (base / "sub" / "data.bin").is_file():
            lost += 1
    assert lost == 0, f"unit lost in {lost} of {rounds} rounds"
    assert put_back == rounds, results
    # Nothing is left parked beside the unit that was put back.
    assert [p.name for p in base.parent.iterdir() if p.name != base.name] == []


def test_a_reader_holding_the_claim_leaves_a_recoverable_leftover_ev5663_4(tmp_path, monkeypatch):
    """A reader killed between claiming the leftover and the swap: the unit
    is still a dead-pid parked copy the next reader puts back."""
    from medterm4ds.core import staging

    base = tmp_path / "cache" / "unit"
    parked = _park_unit(base)
    real_rename = Path.rename
    interrupted = False

    def rename(self, target):
        nonlocal interrupted
        if self.parent == base.parent and Path(target) == base and not interrupted:
            interrupted = True
            raise SystemExit("killed before the swap")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises(SystemExit):
        staging.recover_parked_dir(base)
    monkeypatch.setattr(Path, "rename", real_rename)
    assert not staging.is_present(base)
    claim = base.parent / f".stale-{base.name}-{os.getpid()}"
    assert not parked.exists()
    assert staging.is_present(claim)
    # The owner is alive: its parked copy is not a leftover.
    assert staging.recover_parked_dir(base) is False
    assert staging.is_present(claim)
    # The owner died: the claim is what the next reader puts back.
    claim.rename(parked)
    assert staging.recover_parked_dir(base) is True
    assert staging.is_present(base)
    assert (base / "sub" / "data.bin").is_file()


# ---------------------------------------------------------------------------
# EV5663-2 / EV5663-3 (LOW) — unlocked lazy loads in services/extraction.py
# ---------------------------------------------------------------------------

def test_pipeline_loads_once_under_a_cold_burst_ev5663_2(monkeypatch):
    from medterm4ds.services.extraction import NlpPipeline

    loads: list[int] = []

    def load(self):
        loads.append(threading.get_ident())
        time.sleep(0.05)
        self._nlp = object()

    monkeypatch.setattr(NlpPipeline, "_load", load)
    pipeline = NlpPipeline()
    _run_threads(8, pipeline._ensure_loaded)
    assert loads == [loads[0]]
    assert pipeline._nlp is not None


def test_extraction_service_is_one_per_process_under_a_cold_burst_ev5663_3(monkeypatch):
    from medterm4ds.services import extraction

    built: list[int] = []

    class SlowService:
        def __init__(self):
            built.append(threading.get_ident())
            time.sleep(0.05)

    monkeypatch.setattr(extraction, "ExtractionService", SlowService)
    monkeypatch.setattr(extraction, "_service", None)
    services = _run_threads(8, extraction.get_extraction_service)
    assert len(built) == 1
    assert all(service is services[0] for service in services)


# ---------------------------------------------------------------------------
# EV5663-5 (LOW) — McpRuntime.open() from two threads leaks a connection
# ---------------------------------------------------------------------------

def test_mcp_runtime_opens_once_from_two_threads_ev5663_5(tmp_path, monkeypatch):
    from medterm4ds.apps.mcp import McpRuntime, McpSettings

    db = tmp_path / "umls.duckdb"
    _make_db(db)
    opened: list = []
    real_connect = duckdb.connect

    def connect(*args, **kwargs):
        con = real_connect(*args, **kwargs)
        opened.append(con)
        return con

    monkeypatch.setattr(duckdb, "connect", connect)
    runtime = McpRuntime(McpSettings(
        db_path=db, sources=("SNOMEDCT_US",), memory_profile="fast", prepare_cache=False,
    ))
    _run_threads(2, runtime.open)
    try:
        assert len(opened) == 2  # one probe + one serving connection
    finally:
        runtime.close()
    for con in opened:
        with pytest.raises(duckdb.Error):
            con.execute("SELECT 1").fetchall()


# ---------------------------------------------------------------------------
# EV5663-6 / EV5663-7 (LOW) — requests at lifespan exit; the loop freezes
# ---------------------------------------------------------------------------

def test_requests_at_lifespan_exit_answer_503_and_the_loop_keeps_running(tmp_path):
    app = _fhir_app(tmp_path, "exit")
    entered = threading.Event()
    release = threading.Event()
    state = app.state

    async def scenario():
        lifespan = app.router.lifespan_context(app)
        async with lifespan:
            engine = state.engine
            real_lookup = engine.get_code_infos

            def gated(*args, **kwargs):
                entered.set()
                assert release.wait(30), "the gate was never released"
                return real_lookup(*args, **kwargs)

            engine.get_code_infos = gated
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                in_flight = asyncio.create_task(client.get(_lookup_url()))
                while not entered.is_set():
                    await asyncio.sleep(0.01)
                queued = asyncio.create_task(client.get(_lookup_url("73211009")))
                await asyncio.sleep(0.1)  # the queued request is waiting on the lane
                exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
                # EV5663-7: the loop answers while the in-flight call is held.
                await asyncio.wait_for(asyncio.sleep(0.05), 5)
                assert not exiting.done()
                release.set()
                first, second = await asyncio.gather(in_flight, queued)
                await exiting
                late = await client.get(_lookup_url())
        return first, second, late

    first, second, late = asyncio.run(scenario())
    assert first.status_code == 200, first.text
    assert _is_503_outcome(second), second.text
    assert _is_503_outcome(late), late.text


# ---------------------------------------------------------------------------
# EV5664-1 (MEDIUM) — the athena snapshot connection is shared by every app
# ---------------------------------------------------------------------------

class _FakeCon:
    def __init__(self, name):
        self.name = name
        self.closed = False

    def close(self):
        self.closed = True


class _StubSnapshot:
    def __init__(self):
        self.con = _FakeCon("process singleton")
        self.opened: list[_FakeCon] = []

    def open_connection(self):
        connection = _FakeCon(f"own {len(self.opened)}")
        self.opened.append(connection)
        return connection


def test_each_fhir_app_owns_and_closes_its_athena_connection_ev5664_1(tmp_path, monkeypatch):
    from medterm4ds.services import athena, athena_snapshot

    stub = _StubSnapshot()
    monkeypatch.setattr(athena_snapshot, "get_athena_snapshot", lambda: stub)
    queried: list[_FakeCon] = []

    def translate(con, source_uri, code):
        queried.append(con)
        return None

    monkeypatch.setattr(athena, "translate_athena_concept", translate)
    apps = [_fhir_app(tmp_path, f"athena_{index}") for index in range(2)]

    async def ask(client):
        return await client.get("/fhir/ConceptMap/$translate", params={
            "url": ATHENA_MAP, "system": SNOMED, "code": "44054006",
            "targetsystem": CONCEPT_ID,
        })

    async def scenario():
        transports = [httpx.ASGITransport(app=app) for app in apps]
        async with apps[0].router.lifespan_context(apps[0]):
            async with apps[1].router.lifespan_context(apps[1]):
                async with (
                    httpx.AsyncClient(transport=transports[0], base_url="http://a") as a,
                    httpx.AsyncClient(transport=transports[1], base_url="http://b") as b,
                ):
                    responses = [
                        await ask(a), await ask(b), await ask(a), await ask(b),
                    ]
        return responses

    responses = asyncio.run(scenario())
    assert [response.status_code for response in responses] == [200] * 4, [r.text for r in responses]
    assert len(queried) == 4
    assert queried[0] is queried[2] and queried[1] is queried[3]
    assert queried[0] is not queried[1]
    assert all(con is not stub.con for con in queried)
    assert len(stub.opened) == 2
    assert all(con.closed for con in stub.opened)


# ---------------------------------------------------------------------------
# EV5665-1 (LOW) — stopping one app drops the live app's search service
# ---------------------------------------------------------------------------

def test_stopping_the_first_app_keeps_the_live_app_s_search_service_ev5665_1(tmp_path):
    from medterm4ds.services import search as search_module

    first = _fhir_app(tmp_path, "first")
    second = _fhir_app(tmp_path, "second")
    search_module.reset_search_service()

    async def scenario():
        nonlocal live, after_first_stops
        first_lifespan = first.router.lifespan_context(first)
        second_lifespan = second.router.lifespan_context(second)
        await first_lifespan.__aenter__()
        await second_lifespan.__aenter__()
        live = search_module._service
        assert "no_index_second" in str(live._bm25_dir)
        await first_lifespan.__aexit__(None, None, None)
        after_first_stops = search_module._service
        await second_lifespan.__aexit__(None, None, None)

    live = after_first_stops = None
    asyncio.run(scenario())
    assert after_first_stops is live
    assert search_module._service is None


def test_stopping_one_app_keeps_the_closure_the_live_app_built_cr003(tmp_path):
    """CR-003: the first app's exit cleared the process-wide manager, so the
    live app's client got 200 with a fresh empty table."""
    from medterm4ds.engines.fhir.closure import get_closure_manager

    first = _fhir_app(tmp_path, "closure_first")
    second = _fhir_app(tmp_path, "closure_second")
    manager = get_closure_manager()
    for name in ("cr003-live", "cr003-shared", "cr003-first-only"):
        manager.reset(name)
    add = {"resourceType": "Parameters", "parameter": [
        {"name": "concept", "valueCoding": {"system": SNOMED, "code": "44054006"}},
    ]}

    async def post(client, name):
        return await client.post("/fhir/CodeSystem/$closure", params={"name": name}, json=add)

    async def concepts(client, name):
        response = await client.post("/fhir/CodeSystem/$closure", params={"name": name}, json={
            "resourceType": "Parameters", "parameter": [
                {"name": "concept", "valueCoding": {"system": SNOMED, "code": "73211009"}},
            ],
        })
        assert response.status_code == 200, response.text
        return sorted(
            p["valueCoding"]["code"] for p in response.json()["parameter"] if p["name"] == "concept"
        )

    async def scenario():
        first_lifespan = first.router.lifespan_context(first)
        second_lifespan = second.router.lifespan_context(second)
        await first_lifespan.__aenter__()
        await second_lifespan.__aenter__()
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=first), base_url="http://a") as a,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=second), base_url="http://b") as b,
        ):
            for name in ("cr003-live", "cr003-shared"):
                assert (await post(b, name)).status_code == 200
            for name in ("cr003-shared", "cr003-first-only"):
                assert (await post(a, name)).status_code == 200
            await first_lifespan.__aexit__(None, None, None)
            answers = {
                "live": await concepts(b, "cr003-live"),
                "shared": await concepts(b, "cr003-shared"),
                "tables": sorted(manager.list_names()),
            }
            # The last app to stop releases what it used.
            await second_lifespan.__aexit__(None, None, None)
            answers["tables_after_last"] = sorted(manager.list_names())
            return answers

    answers = asyncio.run(scenario())
    # The live app's table and the one both apps used still hold their concepts.
    assert answers["live"] == ["44054006", "73211009"]
    assert answers["shared"] == ["44054006", "73211009"]
    assert "cr003-first-only" not in answers["tables"]
    assert "cr003-live" in answers["tables"] and "cr003-shared" in answers["tables"]
    for name in ("cr003-live", "cr003-shared", "cr003-first-only"):
        assert name not in answers["tables_after_last"]


def test_a_failed_search_install_leaves_no_live_entry_cr017(monkeypatch):
    """CR-017: ``install()`` raising left a ``live`` entry in the registry."""
    from medterm4ds.apps import fhir_api

    monkeypatch.setattr(fhir_api, "_search_installs", [])

    def boom():
        raise RuntimeError("install failed")

    assert fhir_api._search_installs == []
    with pytest.raises(RuntimeError, match="install failed"):
        fhir_api._claim_search_service(boom)
    assert fhir_api._search_installs == []


# ---------------------------------------------------------------------------
# EV5665-2 (LOW) — the Space's warm-up thread outlives its app's lifespan
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    root = tmp_path_factory.mktemp("space")
    names = ("MEDTERM4DS_DB", "MEDTERM4DS_CACHE_DIR", "DEMO_ALLOWED_ORIGINS", "DEMO_PROVISION_DATA")
    previous = {name: os.environ.get(name) for name in names}
    os.environ["MEDTERM4DS_DB"] = str(root / "lookup.duckdb")
    os.environ["MEDTERM4DS_CACHE_DIR"] = str(root / "cache")
    os.environ["DEMO_ALLOWED_ORIGINS"] = "https://a.example"
    os.environ["DEMO_PROVISION_DATA"] = "false"
    sys.path.insert(0, str(DEPLOY))
    try:
        module = importlib.import_module("demo_app")
    finally:
        sys.path.remove(str(DEPLOY))
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    yield module
    sys.modules.pop("demo_app", None)


class _EmptyService:
    def __getattr__(self, name):
        return lambda *args, **kwargs: []

    def extract(self, *args, **kwargs):
        return []


def test_warm_up_finishing_after_exit_does_not_mark_the_app_ready_ev5665_2(demo, monkeypatch):
    from types import SimpleNamespace

    from medterm4ds.services import extraction, search

    app = SimpleNamespace(state=SimpleNamespace(search_ready=False, warm_error=None))
    token = demo._begin_warm(app)
    demo._end_warm(app, token)  # the lifespan exited while the thread was still running

    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def extract(*args, **kwargs):
        entered.set()
        assert release.wait(30)
        return []

    monkeypatch.setattr(extraction, "get_extraction_service", lambda: SimpleNamespace(extract=extract))
    monkeypatch.setattr(search, "get_search_service", _EmptyService)
    thread = threading.Thread(
        target=_capture, args=(demo._warm_up, (app, token), errors), daemon=True,
    )
    thread.start()
    assert entered.wait(30)
    release.set()
    thread.join(30)
    assert not errors, errors
    assert app.state.search_ready is False


def test_warm_up_finishing_while_the_app_is_up_marks_it_ready_ev5665_2(demo, monkeypatch):
    from types import SimpleNamespace

    from medterm4ds.services import extraction, search

    app = SimpleNamespace(state=SimpleNamespace(search_ready=False, warm_error=None))
    token = demo._begin_warm(app)
    monkeypatch.setattr(extraction, "get_extraction_service", lambda: SimpleNamespace(extract=lambda *a, **k: []))
    monkeypatch.setattr(search, "get_search_service", _EmptyService)
    demo._warm_up(app, token)
    assert app.state.search_ready is True


def _capture(func, args: tuple, errors: list) -> None:
    try:
        func(*args)
    except BaseException as exc:
        errors.append(exc)


def test_two_readers_with_different_leftovers_keep_the_newer_unit_cr002(tmp_path, monkeypatch):
    """CR-002: R2 holds the older leftover; R1 puts the newer complete unit
    back while R2 stands between the two looks at the unit's place. R2 used
    to take that complete unit for a remnant and delete it."""
    from medterm4ds.core import staging

    base = tmp_path / "cache" / "unit"
    base.parent.mkdir()
    for name, mtime in (("999001", 1000.0), ("999002", 2000.0)):
        parked = base.parent / f".stale-unit-{name}"
        (parked / "sub").mkdir(parents=True)
        (parked / "manifest.json").write_text(name)
        (parked / "sub" / "data.bin").write_text(name * 100)
        os.utime(parked, (mtime, mtime))

    real_present, real_dead, real_pid = staging.is_present, staging.dead_pid_dirs, os.getpid
    local, seen = threading.local(), {}

    def present(path):
        answer = real_present(path)
        if getattr(local, "who", None) == "R2" and path == base:
            local.looks = getattr(local, "looks", 0) + 1
            if local.looks == 2 and answer is False:
                # R1 (another process: its own claim name) runs to its end
                # here, with the full listing.
                local.who = "R1"
                try:
                    seen["R1"] = staging.recover_parked_dir(base)
                finally:
                    local.who = None
                seen["served_after_R1"] = (base / "manifest.json").read_text()
        return answer

    def dead(directory, prefix):
        listed = real_dead(directory, prefix)
        if getattr(local, "who", None) == "R2":
            return [p for p in listed if p.name.endswith("999001")]
        return listed

    def pid():
        # R1 must claim under a name of its own.
        return real_pid() + 1 if getattr(local, "who", None) == "R1" else real_pid()

    monkeypatch.setattr(staging, "is_present", present)
    monkeypatch.setattr(staging, "dead_pid_dirs", dead)
    monkeypatch.setattr(staging.os, "getpid", pid)
    try:
        def as_r2():
            local.who = "R2"
            return staging.recover_parked_dir(base)

        seen["R2"] = _run_threads(1, as_r2)[0]
    finally:
        monkeypatch.setattr(staging.os, "getpid", real_pid)
        monkeypatch.setattr(staging, "is_present", real_present)
        monkeypatch.setattr(staging, "dead_pid_dirs", real_dead)
    assert seen == {"R1": True, "served_after_R1": "999002", "R2": False}
    # The unit R1 put back is what is served; R2's own leftover is parked.
    assert (base / "manifest.json").read_text() == "999002"
    assert (base / "sub" / "data.bin").is_file()
    assert staging.is_present(base.parent / ".stale-unit-999001")
    assert not (base.parent / f".stale-unit-{real_pid()}").exists()
    # The next reader finds the place served and sweeps the older leftover.
    assert staging.recover_parked_dir(base) is False
    assert sorted(p.name for p in base.parent.iterdir()) == ["unit"]


def test_a_missing_canonical_family_is_a_warning_not_an_outage_cr010(demo, monkeypatch, caplog):
    """CR-010: one optional family absent kept lexical, hybrid and $extract
    at 503. It is recorded as a warning; the other families are ready."""
    from types import SimpleNamespace

    from medterm4ds.services import extraction, search

    class _WithoutCanonical(_EmptyService):
        def canonical(self, *args, **kwargs):
            raise FileNotFoundError("canonical/ concepts index is absent")

    app = SimpleNamespace(state=SimpleNamespace(search_ready=False, warm_error=None))
    token = demo._begin_warm(app)
    monkeypatch.setattr(extraction, "get_extraction_service", lambda: SimpleNamespace(extract=lambda *a, **k: []))
    monkeypatch.setattr(search, "get_search_service", _WithoutCanonical)
    with caplog.at_level(logging.WARNING, logger="terminology-demo"):
        demo._warm_up(app, token)
    assert app.state.search_ready is True
    assert "canonical" in app.state.canonical_warm_error
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "canonical" in warnings[0].getMessage()
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)


def test_a_failed_main_family_still_keeps_the_app_starting_cr010(demo, monkeypatch):
    from types import SimpleNamespace

    from medterm4ds.services import extraction, search

    class _NoLexical(_EmptyService):
        def lexical(self, *args, **kwargs):
            raise RuntimeError("BM25 index is unreadable")

    app = SimpleNamespace(state=SimpleNamespace(search_ready=False, warm_error=None))
    token = demo._begin_warm(app)
    monkeypatch.setattr(extraction, "get_extraction_service", lambda: SimpleNamespace(extract=lambda *a, **k: []))
    monkeypatch.setattr(search, "get_search_service", _NoLexical)
    demo._warm_up(app, token)
    assert app.state.search_ready is False
    assert "BM25" in app.state.warm_error
