"""The terminology-demo Space provisions its data at container start
(`deploy/hf-spaces/terminology-demo/startup_data.py`, loaded by path).

The lookup database and the terminology release are required: when either
cannot be provisioned the container fails loudly. The athena snapshot is
optional: it comes from a private repo that the Space reads with its own
token, and a Space without that access must still serve lookup, search and
extract, with the athena ConceptMap answering its no-data remedy.
"""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path

import pytest

from medterm4ds.services import athena_snapshot

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "deploy" / "hf-spaces" / "terminology-demo" / "startup_data.py"

# The sdist ships tests/ but not deploy/, so in that tree there is no script
# to load. Skip at module level, as tests/test_athena_parquet.py does.
if not SCRIPT.is_file():
    pytest.skip(
        "deploy/hf-spaces/terminology-demo/startup_data.py not present (sdist)",
        allow_module_level=True,
    )


@pytest.fixture
def startup(tmp_path, monkeypatch):
    """The startup module with its paths inside tmp_path."""
    cache = tmp_path / "cache"
    monkeypatch.setenv("MEDTERM4DS_DB", str(tmp_path / "lookup.duckdb"))
    monkeypatch.setenv("MEDTERM4DS_CACHE_DIR", str(cache))
    monkeypatch.delenv("DEMO_HF_TOKEN", raising=False)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    spec = importlib.util.spec_from_file_location("terminology_demo_startup_data", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_failed_athena_download_does_not_stop_the_other_services(startup, monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(startup, "ensure_lookup_db", lambda: calls.append("lookup"))
    monkeypatch.setattr(startup, "ensure_terminology_release", lambda: calls.append("terminology"))

    def no_token_for_the_private_repo():
        calls.append("athena")
        raise PermissionError("403 Client Error: Forbidden")

    monkeypatch.setattr(startup, "ensure_athena_snapshot", no_token_for_the_private_repo)
    with caplog.at_level(logging.ERROR, logger="terminology-demo.startup-data"):
        startup.ensure_data()  # must not raise
    assert calls == ["lookup", "terminology", "athena"]
    assert any("athena" in record.message and record.levelno == logging.ERROR for record in caplog.records)


@pytest.mark.parametrize("required", ["ensure_lookup_db", "ensure_terminology_release"])
def test_a_missing_required_dataset_still_stops_startup(startup, monkeypatch, required):
    def boom():
        raise RuntimeError("required data is missing")

    for name in ("ensure_lookup_db", "ensure_terminology_release"):
        monkeypatch.setattr(startup, name, lambda: None)
    monkeypatch.setattr(startup, required, boom)
    monkeypatch.setattr(startup, "ensure_athena_snapshot", lambda: None)
    with pytest.raises(RuntimeError, match="required data is missing"):
        startup.ensure_data()


def test_athena_snapshot_is_fetched_with_the_demo_token_into_the_cache_dir(startup, monkeypatch):
    seen = {"present": False, "downloads": []}

    def is_present(base):
        return seen["present"]

    def download(cache_root, *, token=None):
        seen["downloads"].append((cache_root, token))
        seen["present"] = True
        return cache_root / "athena" / "2099.01.01.9"

    monkeypatch.setattr(athena_snapshot, "is_present", is_present)
    monkeypatch.setattr(athena_snapshot, "download", download)
    monkeypatch.setenv("DEMO_HF_TOKEN", "demo-token")
    monkeypatch.setenv("HF_TOKEN", "other-token")
    startup.ensure_athena_snapshot()
    assert seen["downloads"] == [(startup.CACHE_DIR, "demo-token")]


def test_athena_snapshot_already_present_is_left_alone(startup, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("download must not run when the snapshot is present")

    monkeypatch.setattr(athena_snapshot, "is_present", lambda base: True)
    monkeypatch.setattr(athena_snapshot, "download", unexpected)
    startup.ensure_athena_snapshot()


def test_athena_snapshot_incomplete_after_download_is_an_error(startup, monkeypatch):
    monkeypatch.setattr(athena_snapshot, "is_present", lambda base: False)
    monkeypatch.setattr(athena_snapshot, "download", lambda cache_root, *, token=None: cache_root)
    monkeypatch.setenv("DEMO_HF_TOKEN", "demo-token")
    with pytest.raises(RuntimeError, match="incomplete"):
        startup.ensure_athena_snapshot()
