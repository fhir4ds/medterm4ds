"""The terminology demo Space serves the OMOP code -> concept_id map as one
Parquet file (`deploy/hf-spaces/terminology-demo/athena_concept_map.py` and the
routes of its `demo_app.py`, both loaded by path).

The file is built from the athena snapshot the Space has loaded and kept on
the volume with a sidecar that names that snapshot. A cache that does not
describe the loaded snapshot is rebuilt, never served.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY = REPO_ROOT / "deploy" / "hf-spaces" / "terminology-demo"

# The sdist ships tests/ but not deploy/, so in that tree there is no script
# to load. Skip at module level, as tests/test_space_startup_data.py does.
if not (DEPLOY / "athena_concept_map.py").is_file():
    pytest.skip("deploy/hf-spaces/terminology-demo/athena_concept_map.py not present (sdist)",
                allow_module_level=True)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, DEPLOY / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


acm = _load("athena_concept_map")

CVX = "http://hl7.org/fhir/sid/cvx"
ALLOWED = "https://allowed.example"


class _Snapshot:
    """What the map builder needs from the loaded athena snapshot."""

    def __init__(self, release: str, manifest: dict, rows: list[tuple]) -> None:
        self.release = release
        self.manifest = manifest
        self._con = duckdb.connect()
        self.con = self._con
        self.con.execute(
            "CREATE TABLE athena_concept (concept_id BIGINT, concept_name VARCHAR, "
            "standard_concept VARCHAR, invalid_reason VARCHAR, vocabulary_id VARCHAR, "
            "concept_code VARCHAR)"
        )
        self.con.executemany("INSERT INTO athena_concept VALUES (?, ?, ?, ?, ?, ?)", rows)

    def close(self) -> None:
        self._con.close()


def _snapshot(release="2026.11.16.1", built="2026-12-01T00:00:00Z", rows=None) -> _Snapshot:
    return _Snapshot(
        release,
        {"release": release, "built_at": built, "row_counts": {"concept": len(rows or [])}},
        rows
        or [
            (141, "Influenza, seasonal, injectable", "S", None, "CVX", "141"),
            (201826, "Type 2 diabetes mellitus", "S", None, "SNOMED", "44054006"),
        ],
    )


class _Counting:
    """The snapshot's connection, recording the statements it is asked to run."""

    def __init__(self, con) -> None:
        self._con = con
        self.queries: list[str] = []

    def execute(self, sql, *args, **kwargs):
        self.queries.append(sql)
        return self._con.execute(sql, *args, **kwargs)


def _count_queries(snapshot: _Snapshot) -> _Snapshot:
    snapshot.con = _Counting(snapshot._con)
    return snapshot


class TestBuildAndCache:
    def test_builds_the_file_and_its_sidecar(self, tmp_path):
        snapshot = _snapshot()
        try:
            meta = acm.build_and_cache(snapshot, tmp_path)
        finally:
            snapshot.close()
        target = tmp_path / "athena-concept-map" / "2026.11.16.1"
        parquet, sidecar = target / "concept_map.parquet", target / "concept_map.json"
        assert parquet.is_file() and sidecar.is_file()
        assert json.loads(sidecar.read_text()) == meta
        assert meta["release"] == "2026.11.16.1"
        assert meta["snapshot"] == {"release": "2026.11.16.1", "fingerprint": meta["snapshot"]["fingerprint"]}
        assert meta["row_count"] == 2
        assert meta["size_bytes"] == parquet.stat().st_size
        con = duckdb.connect()
        assert con.execute("SELECT * FROM read_parquet(?)", [str(parquet)]).fetchall() == [
            (CVX, "141", 141), ("http://snomed.info/sct", "44054006", 201826),
        ]
        con.close()
        assert sorted(p.name for p in target.iterdir()) == ["concept_map.json", "concept_map.parquet"]

    def test_a_matching_cache_is_not_rebuilt(self, tmp_path):
        snapshot = _count_queries(_snapshot())
        try:
            first = acm.build_and_cache(snapshot, tmp_path)
            snapshot.con.queries.clear()
            again = acm.build_and_cache(snapshot, tmp_path)
        finally:
            snapshot.close()
        assert again == first
        assert not any("COPY" in sql for sql in snapshot.con.queries)

    def test_another_snapshot_of_the_same_release_rebuilds(self, tmp_path):
        first = _snapshot()
        second = _snapshot(built="2026-12-02T00:00:00Z")
        try:
            before = acm.build_and_cache(first, tmp_path)
            after = acm.build_and_cache(second, tmp_path)
        finally:
            first.close()
            second.close()
        assert before["snapshot"]["fingerprint"] != after["snapshot"]["fingerprint"]
        assert (tmp_path / "athena-concept-map" / "2026.11.16.1" / "concept_map.json").read_text() != json.dumps(before)

    def test_a_damaged_file_is_rebuilt(self, tmp_path):
        snapshot = _snapshot()
        try:
            meta = acm.build_and_cache(snapshot, tmp_path)
            parquet = acm.cached_file(tmp_path, meta, acm.PARQUET_NAME)
            with parquet.open("r+b") as fh:
                fh.truncate(parquet.stat().st_size // 2)
            again = acm.build_and_cache(snapshot, tmp_path)
        finally:
            snapshot.close()
        assert again["md5"] == meta["md5"]
        assert parquet.stat().st_size == meta["size_bytes"]

    def test_a_file_without_its_sidecar_is_rebuilt(self, tmp_path):
        snapshot = _count_queries(_snapshot())
        try:
            meta = acm.build_and_cache(snapshot, tmp_path)
            acm.cached_file(tmp_path, meta, acm.SIDECAR_NAME).unlink()
            snapshot.con.queries.clear()
            acm.build_and_cache(snapshot, tmp_path)
        finally:
            snapshot.close()
        assert any("COPY" in sql for sql in snapshot.con.queries)

    def test_the_map_of_another_release_is_dropped(self, tmp_path):
        old, new = _snapshot(release="2026.10.01.1"), _snapshot(release="2026.11.16.1")
        try:
            acm.build_and_cache(old, tmp_path)
            acm.build_and_cache(new, tmp_path)
        finally:
            old.close()
            new.close()
        assert [p.name for p in (tmp_path / "athena-concept-map").iterdir()] == ["2026.11.16.1"]

    def test_a_failed_build_leaves_no_file_behind(self, tmp_path):
        snapshot = _snapshot()
        snapshot.con.execute("DROP TABLE athena_concept")
        try:
            with pytest.raises(duckdb.CatalogException):
                acm.build_and_cache(snapshot, tmp_path)
        finally:
            snapshot.close()
        target = tmp_path / "athena-concept-map" / "2026.11.16.1"
        assert not (target / "concept_map.parquet").exists()
        assert not (target / "concept_map.json").exists()


class TestEnsure:
    def test_without_a_snapshot_there_is_no_map(self, tmp_path, monkeypatch):
        from medterm4ds.services import athena_snapshot

        def absent():
            raise athena_snapshot.AthenaSnapshotAbsentError("not provisioned")

        monkeypatch.setattr(athena_snapshot, "get_athena_snapshot", absent)
        assert acm.ensure_athena_concept_map(tmp_path) is None
        assert not (tmp_path / "athena-concept-map").exists()

    def test_with_a_snapshot_the_map_is_ready(self, tmp_path, monkeypatch):
        from medterm4ds.services import athena_snapshot

        snapshot = _snapshot()
        monkeypatch.setattr(athena_snapshot, "get_athena_snapshot", lambda: snapshot)
        try:
            meta = acm.ensure_athena_concept_map(tmp_path)
        finally:
            snapshot.close()
        assert meta["row_count"] == 2
        assert set(meta["build"]) == {"seconds", "peak_rss_mb", "duckdb_threads"}
        assert meta["build"]["duckdb_threads"] >= 1 and meta["build"]["peak_rss_mb"] > 0

    def test_a_failed_build_does_not_stop_the_space(self, tmp_path, monkeypatch):
        from medterm4ds.services import athena_snapshot

        snapshot = _snapshot()
        snapshot.con.execute("DROP TABLE athena_concept")
        monkeypatch.setattr(athena_snapshot, "get_athena_snapshot", lambda: snapshot)
        try:
            assert acm.ensure_athena_concept_map(tmp_path) is None
        finally:
            snapshot.close()


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    """The Space wrapper with its data directories inside tmp_path. Its
    lifespan is not run here (it opens the database and warms the models);
    the map state is set by each test."""
    root = tmp_path_factory.mktemp("space")
    import os

    previous = {k: os.environ.get(k) for k in ("MEDTERM4DS_DB", "MEDTERM4DS_CACHE_DIR", "DEMO_ALLOWED_ORIGINS", "DEMO_PROVISION_DATA")}
    os.environ["MEDTERM4DS_DB"] = str(root / "lookup.duckdb")
    os.environ["MEDTERM4DS_CACHE_DIR"] = str(root / "cache")
    os.environ["DEMO_ALLOWED_ORIGINS"] = ALLOWED
    os.environ["DEMO_PROVISION_DATA"] = "false"
    sys.path.insert(0, str(DEPLOY))
    try:
        module = importlib.import_module("demo_app")
    finally:
        sys.path.remove(str(DEPLOY))
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    (root / "cache").mkdir()
    module.app.state.athena_concept_map = None
    yield module
    sys.modules.pop("demo_app", None)


@pytest.fixture
def served(demo, tmp_path):
    """The wrapper with a map built from a two-row snapshot in its cache."""
    from starlette.testclient import TestClient

    snapshot = _snapshot()
    try:
        meta = acm.build_and_cache(snapshot, Path(demo.CACHE_DIR))
    finally:
        snapshot.close()
    demo.app.state.athena_concept_map = meta
    yield TestClient(demo.app), meta
    demo.app.state.athena_concept_map = None


class TestRoutes:
    def test_no_map_is_a_503_that_names_the_reason(self, demo):
        from starlette.testclient import TestClient

        r = TestClient(demo.app).get("/athena/concept-map")
        assert r.status_code == 503
        assert "athena snapshot" in r.json()["detail"]

    def test_no_map_is_the_same_503_on_every_route(self, demo):
        from starlette.testclient import TestClient

        client = TestClient(demo.app)
        for method, path in (
            ("GET", "/athena/concept-map/2026.11.16.1.parquet"),
            ("HEAD", "/athena/concept-map/2026.11.16.1.parquet"),
            ("GET", "/athena/concept-map/2026.11.16.1.json"),
        ):
            r = client.request(method, path)
            assert r.status_code == 503, (method, path)
            assert r.headers["retry-after"] == "600"

    def test_a_file_removed_while_serving_is_the_map_not_served_503(self, served, demo):
        """EV5635-2: the file is checked when it is served, not only at
        startup; a conditional request cannot 304 a file that is gone."""
        client, meta = served
        directory = acm.map_dir(demo.CACHE_DIR, meta["release"])
        for name, path in (
            (acm.PARQUET_NAME, "/athena/concept-map/2026.11.16.1.parquet"),
            (acm.SIDECAR_NAME, "/athena/concept-map/2026.11.16.1.json"),
        ):
            file = directory / name
            moved = directory / f"{name}.moved"
            file.rename(moved)
            try:
                for method in ("GET", "HEAD") if name == acm.PARQUET_NAME else ("GET",):
                    r = client.request(method, path, headers={"If-None-Match": f'"{meta["md5"]}"'})
                    assert r.status_code == 503, (method, path)
                    assert r.headers["retry-after"] == "600"
            finally:
                moved.rename(file)
        r = client.get("/athena/concept-map/2026.11.16.1.parquet")
        assert r.status_code == 200

    def test_descriptor_names_the_release_the_file_and_the_snapshot(self, served):
        client, meta = served
        r = client.get("/athena/concept-map")
        assert r.status_code == 200
        body = r.json()
        assert body["parquet_url"] == "/athena/concept-map/2026.11.16.1.parquet"
        assert body["json_url"] == "/athena/concept-map/2026.11.16.1.json"
        assert body["row_count"] == 2 and body["md5"] == meta["md5"]
        assert body["snapshot"]["release"] == "2026.11.16.1"
        # The file is the bulk export of the map $translate serves.
        assert body["concept_map_url"] == "urn:medterm4ds:athena-conceptmap"
        assert body["format"] == "medterm4ds-athena-concept-map-v2"

    def test_parquet_is_served_immutable_with_its_checksum(self, served):
        client, meta = served
        r = client.get("/athena/concept-map/2026.11.16.1.parquet")
        assert r.status_code == 200
        assert r.headers["content-type"] == "application/vnd.apache.parquet"
        assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert r.headers["etag"] == f'"{meta["md5"]}"'
        assert r.headers["accept-ranges"] == "bytes"
        assert len(r.content) == meta["size_bytes"]

    def test_sidecar_json_is_served(self, served):
        client, meta = served
        r = client.get("/athena/concept-map/2026.11.16.1.json")
        assert r.status_code == 200
        assert r.headers["content-type"] == "application/json"
        assert r.json() == meta

    def test_first_kilobyte_by_range(self, served):
        client, _ = served
        full = client.get("/athena/concept-map/2026.11.16.1.parquet").content
        assert len(full) > 512
        r = client.get("/athena/concept-map/2026.11.16.1.parquet", headers={"Range": "bytes=0-511"})
        assert r.status_code == 206
        assert len(r.content) == 512
        assert r.content == full[:512]
        assert r.headers["content-range"] == f"bytes 0-511/{len(full)}"
        # a range past the end of the file is cut to the file, as RFC 9110 asks
        r = client.get("/athena/concept-map/2026.11.16.1.parquet", headers={"Range": "bytes=600-5000"})
        assert r.status_code == 206
        assert r.content == full[600:]
        assert r.headers["content-range"] == f"bytes 600-{len(full) - 1}/{len(full)}"

    def test_a_cached_copy_is_not_sent_again(self, served):
        client, meta = served
        etag = client.get("/athena/concept-map/2026.11.16.1.parquet").headers["etag"]
        r = client.get("/athena/concept-map/2026.11.16.1.parquet", headers={"If-None-Match": etag})
        assert r.status_code == 304
        assert r.content == b""
        assert r.headers["etag"] == f'"{meta["md5"]}"'

    def test_head_gives_the_length_without_the_body(self, served):
        client, meta = served
        r = client.head("/athena/concept-map/2026.11.16.1.parquet")
        assert r.status_code == 200
        assert r.content == b""
        assert int(r.headers["content-length"]) == meta["size_bytes"]
        assert r.headers["etag"] == f'"{meta["md5"]}"'
        assert client.head("/athena/concept-map/2026.10.01.1.parquet").status_code == 404

    def test_another_release_is_refused(self, served):
        client, _ = served
        for suffix in (".parquet", ".json"):
            r = client.get(f"/athena/concept-map/2026.10.01.1{suffix}")
            assert r.status_code == 404, suffix
            assert "'2026.11.16.1'" in r.json()["detail"] and "'2026.10.01.1'" in r.json()["detail"]

    def test_allowed_origin_gets_cors_headers_others_are_refused(self, served):
        client, _ = served
        r = client.get("/athena/concept-map/2026.11.16.1.parquet", headers={"Origin": ALLOWED})
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == ALLOWED
        assert "ETag" in r.headers["access-control-expose-headers"]
        assert r.headers["vary"] == "Origin"
        r = client.get("/athena/concept-map/2026.11.16.1.parquet", headers={"Origin": "https://other.example"})
        assert r.status_code == 403
        assert "access-control-allow-origin" not in r.headers
        assert not r.content.startswith(b"PAR1")

    def test_the_map_files_are_not_rate_limited(self, demo, served):
        client, _ = served
        limiter = demo._RateLimiter(3)
        previous = demo._rate_limiter
        demo._rate_limiter = limiter
        try:
            statuses = [
                client.get("/athena/concept-map/2026.11.16.1.parquet",
                           headers={"Range": f"bytes={i * 10}-{i * 10 + 9}"}).status_code
                for i in range(8)
            ]
            other = [client.get("/capabilities").status_code for _ in range(4)]
        finally:
            demo._rate_limiter = previous
        assert statuses == [206] * 8
        assert other[:3] == [200, 200, 200] and other[3] == 429

    def test_capabilities_name_the_map(self, served):
        client, _ = served
        body = client.get("/capabilities").json()
        assert body["athena_concept_map"] == {"url": "/athena/concept-map", "release": "2026.11.16.1"}


class TestFocusedReviewV0016:
    """Focused review of the dev changes for 0.0.16 (CR4-001)."""

    @pytest.mark.parametrize("sent", ['W/"{md5}"', '"other", "{md5}"', "*"])
    def test_a_revalidation_a_browser_may_send_is_answered_304(self, served, sent):
        # RFC 9110 §13.1.2: If-None-Match takes a list, weak tags and *.
        client, meta = served
        url = "/athena/concept-map/2026.11.16.1.parquet"
        r = client.get(url, headers={"If-None-Match": sent.format(md5=meta["md5"])})
        assert r.status_code == 304
        assert r.content == b""

    def test_another_etag_is_sent_again_in_full(self, served):
        client, _meta = served
        url = "/athena/concept-map/2026.11.16.1.parquet"
        assert client.get(url, headers={"If-None-Match": '"not-the-md5"'}).status_code == 200


class TestQc02CacheIdentity:
    """QC-02 (EV5636-1, EV5636-2, EV5638-1, EV5638-2)."""

    ROWS = [
        (141, "Influenza, seasonal, injectable", "S", None, "CVX", "141"),
        (5, "Incision of pleura", None, None, "ICD9CM", "01.31"),
    ]

    def test_a_cache_built_by_another_selection_is_rebuilt(self, tmp_path, monkeypatch):
        """EV5636-1: the snapshot is the same, the code's selection is not.
        The older file does not hold every answer of ``$translate``, so it
        is rebuilt, never served."""
        from medterm4ds.services import athena

        full = athena.CONCEPT_MAP_VOCABULARIES
        snapshot = _snapshot(rows=self.ROWS)
        try:
            monkeypatch.setattr(
                athena, "CONCEPT_MAP_VOCABULARIES",
                tuple(pair for pair in full if pair[0] != "ICD9CM"),
            )
            first = acm.build_and_cache(snapshot, tmp_path)
            assert first["row_count"] == 1
            monkeypatch.setattr(athena, "CONCEPT_MAP_VOCABULARIES", full)
            again = acm.build_and_cache(snapshot, tmp_path)
        finally:
            snapshot.close()
        assert again["row_count"] == 2
        assert again["selection"] != first["selection"]
        assert again["vocabularies"]["ICD9CM"] == "http://hl7.org/fhir/sid/icd-9-cm"

    def test_a_sidecar_without_the_selection_is_rebuilt(self, tmp_path):
        """A sidecar written before the selection was part of the key
        cannot say which selection built its file."""
        snapshot = _count_queries(_snapshot())
        try:
            meta = acm.build_and_cache(snapshot, tmp_path)
            sidecar = acm.cached_file(tmp_path, meta, acm.SIDECAR_NAME)
            del meta["selection"]
            sidecar.write_text(json.dumps(meta))
            snapshot.con.queries.clear()
            again = acm.build_and_cache(snapshot, tmp_path)
        finally:
            snapshot.close()
        assert any("COPY" in sql for sql in snapshot.con.queries)
        assert "selection" in again

    @staticmethod
    def _stage(target, name, age_seconds=None):
        """A staged file as a build names them; ``age_seconds`` backdates a
        leftover (a build in flight has a file that is seconds old)."""
        import os

        path = target / name
        path.write_bytes(b"partial")
        if age_seconds is not None:
            moment = time.time() - age_seconds
            os.utime(path, (moment, moment))
        return path

    def test_staged_files_of_a_dead_build_are_removed(self, tmp_path):
        """EV5636-2: a container killed during a build cannot clean up;
        a later build removes what it left in the release directory."""
        snapshot = _snapshot()
        target = tmp_path / "athena-concept-map" / "2026.11.16.1"
        target.mkdir(parents=True)
        window = acm.STAGED_LIVE_WINDOW_SECONDS
        stale = [
            self._stage(target, f".{acm.PARQUET_NAME}.tmp-4194304-{i}", window + 60)
            for i in range(3)
        ]
        stale.append(self._stage(target, f".{acm.SIDECAR_NAME}.tmp-4194304-abcdef", window + 60))
        try:
            acm.build_and_cache(snapshot, tmp_path)
        finally:
            snapshot.close()
        assert not any(path.exists() for path in stale)

    def test_a_fresh_staged_file_is_never_removed_whatever_its_pid_cr009(self, tmp_path):
        """CR-009: a build in flight in another container has a pid this
        container cannot judge. A staged file younger than the live window
        belongs to a build that may be running; only its age decides."""
        import subprocess

        child = subprocess.Popen(["true"])
        child.wait()
        snapshot = _snapshot()
        target = tmp_path / "athena-concept-map" / "2026.11.16.1"
        target.mkdir(parents=True)
        names = [
            f".{acm.PARQUET_NAME}.tmp-{child.pid}-abcdef",  # dead here, alive elsewhere
            f".{acm.PARQUET_NAME}.tmp-{os.getpid()}-abcdef",
            f".{acm.SIDECAR_NAME}.tmp-{child.pid}-0123456789abcdef0123456789abcdef",
        ]
        for name in names:
            self._stage(target, name)
        try:
            acm.build_and_cache(snapshot, tmp_path)
            assert all((target / name).exists() for name in names)
            # At the end of the window the same files are leftovers.
            for name in names:
                moment = time.time() - acm.STAGED_LIVE_WINDOW_SECONDS - 1
                os.utime(target / name, (moment, moment))
            assert sorted(acm._sweep_dead_staged(target)) == sorted(target / name for name in names)
        finally:
            snapshot.close()
        assert sorted(p.name for p in target.iterdir()) == ["concept_map.json", "concept_map.parquet"]

    def test_concurrent_builds_in_one_process_each_succeed(self, tmp_path, monkeypatch):
        """EV5638-1: two builds staged to one pid-named file, and each
        one's cleanup removed the other's file."""
        import threading

        from medterm4ds.services import athena

        real_build = athena.build_concept_map_parquet
        both_staged = threading.Barrier(2, timeout=30)

        def slow_build(con, path):
            real_build(con, path)
            both_staged.wait()

        monkeypatch.setattr(athena, "build_concept_map_parquet", slow_build)
        errors = []

        def run(built):
            snapshot = _snapshot(built=built)
            try:
                acm.build_and_cache(snapshot, tmp_path)
            except Exception as exc:  # noqa: BLE001 - reported through the assertion
                errors.append(exc)
            finally:
                snapshot.close()

        threads = [threading.Thread(target=run, args=(f"2026-12-0{d}T00:00:00Z",)) for d in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert errors == []
        assert all(not thread.is_alive() for thread in threads)
        target = tmp_path / "athena-concept-map" / "2026.11.16.1"
        assert sorted(p.name for p in target.iterdir()) == ["concept_map.json", "concept_map.parquet"]

    def test_an_interrupted_build_leaves_no_staged_file(self, tmp_path, monkeypatch):
        """BaseException-safe: a KeyboardInterrupt during the build is not
        an ``Exception``, and its staged file is gone all the same."""
        from medterm4ds.services import athena

        def interrupted(con, path):
            raise KeyboardInterrupt

        monkeypatch.setattr(athena, "build_concept_map_parquet", interrupted)
        snapshot = _snapshot()
        try:
            with pytest.raises(KeyboardInterrupt):
                acm.build_and_cache(snapshot, tmp_path)
        finally:
            snapshot.close()
        assert list((tmp_path / "athena-concept-map" / "2026.11.16.1").iterdir()) == []

    def test_a_map_whose_files_are_gone_is_not_advertised(self, served, demo):
        """EV5638-2: the state was set at start; the files were removed
        afterwards. The routes say the map is gone (not that the snapshot
        is not loaded) and /capabilities does not advertise the release."""
        client, meta = served
        directory = acm.map_dir(demo.CACHE_DIR, meta["release"])
        moved = directory / "parked.parquet"
        (directory / acm.PARQUET_NAME).rename(moved)
        try:
            r = client.get("/athena/concept-map")
            assert r.status_code == 503 and r.headers["retry-after"] == "600"
            detail = r.json()["detail"]
            assert "2026.11.16.1" in detail and "are no longer" in detail
            assert "is not loaded" not in detail
            for method, path in (
                ("GET", "/athena/concept-map/2026.11.16.1.parquet"),
                ("HEAD", "/athena/concept-map/2026.11.16.1.parquet"),
                ("GET", "/athena/concept-map/2026.11.16.1.json"),
            ):
                r = client.request(method, path)
                assert r.status_code == 503, (method, path)
            assert client.get("/capabilities").json()["athena_concept_map"] == {
                "url": "/athena/concept-map", "release": None}
        finally:
            moved.rename(directory / acm.PARQUET_NAME)
        assert client.get("/athena/concept-map").status_code == 200
        assert client.get("/capabilities").json()["athena_concept_map"]["release"] == "2026.11.16.1"
