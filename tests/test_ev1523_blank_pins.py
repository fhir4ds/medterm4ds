"""QC-08 optimize (EV1523 HISTORIAN): a blank MEDTERM4DS_* pin is unset.

``core.env`` documents the contract: an exported-but-empty variable does not
override a documented default. Several pins were still read with a raw
``os.getenv(name, default)``, which returns the empty string. The worst was
``MEDTERM4DS_HF_REVISION=""``: the cache directory became the cache ROOT, a
pre-revision artifact cache sitting there was adopted as servable, and the
warning that exists to prevent exactly that did not fire.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import medterm4ds.core.artifact_manifest as am
import medterm4ds.core.paths as paths
import medterm4ds.core.provision as provision
import medterm4ds.core.terminology as term

BLANKS = ["", " ", "\t"]

FUNCTION_PINS = [
    ("MEDTERM4DS_HF_REVISION", paths.LEGACY_REVISION, paths.hf_revision),
    ("MEDTERM4DS_HF_REPO_ID", "fhir4ds/medterm4ds", paths.hf_repo_id),
    ("MEDTERM4DS_TERMINOLOGY_REPO_ID", term.DEFAULT_TERMINOLOGY_REPO_ID, term.repo_id),
    ("MEDTERM4DS_RENDER_POLICY_VERSION", term.DEFAULT_RENDER_POLICY_VERSION,
     term.render_policy_version),
    ("MEDTERM4DS_EMBEDDING_SPACE", am.DEFAULT_SERVING_EMBEDDING_SPACE,
     am.serving_embedding_space),
    ("MEDTERM4DS_EMBEDDING_SPACE", am.DEFAULT_SERVING_EMBEDDING_SPACE,
     am.effective_embedding_space),
]

_ENV_KEYS = ("MEDTERM4DS_HF_REVISION", "MEDTERM4DS_LAYOUT")


def _reload_search(monkeypatch):
    """Reload services.search under the current environment (see the fixture)."""
    import medterm4ds.services.search as search_mod

    return importlib.reload(search_mod)


@pytest.fixture(autouse=True)
def _restore_search_module():
    """importlib.reload mutates the search module in place; put the real
    environment back and re-execute it once more (the test_artifact_cache
    pattern), or later tests read a dead tmp cache dir."""
    saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
    saved_home = Path.home
    yield
    for key, value in saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    Path.home = saved_home
    import medterm4ds.services.search as search_mod

    importlib.reload(search_mod)


@pytest.mark.parametrize("blank", BLANKS)
@pytest.mark.parametrize(("name", "default", "reader"), FUNCTION_PINS)
def test_blank_pin_reads_as_its_default(monkeypatch, blank, name, default, reader):
    monkeypatch.setenv(name, blank)
    assert reader() == default


def test_non_blank_pin_still_wins(monkeypatch):
    monkeypatch.setenv("MEDTERM4DS_HF_REVISION", "v9.9.9")
    assert paths.hf_revision() == "v9.9.9"


def test_blank_home_is_the_default_cache_home(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("MEDTERM4DS_HOME", "")
    assert provision.resolve_cache_home() == tmp_path / ".medterm4ds"
    monkeypatch.setenv("MEDTERM4DS_HOME", str(tmp_path / "elsewhere"))
    assert provision.resolve_cache_home() == tmp_path / "elsewhere"


@pytest.mark.parametrize(
    "settings_path",
    [
        "medterm4ds.apps.mcp.McpSettings",
        "medterm4ds.apps.api.ApiSettings",
        "medterm4ds.apps.fhir_api.FhirApiSettings",
    ],
)
def test_blank_memory_profile_is_the_server_default(monkeypatch, tmp_path, settings_path):
    import importlib

    module, _, name = settings_path.rpartition(".")
    settings = getattr(importlib.import_module(module), name)
    monkeypatch.setenv("MEDTERM4DS_DB", str(tmp_path / "db.duckdb"))
    monkeypatch.setenv("MEDTERM4DS_MEMORY_PROFILE", "")
    assert settings.from_env().memory_profile == "fast"


def test_blank_hf_revision_does_not_adopt_a_prerevision_cache(monkeypatch, tmp_path):
    """A cache from before revisions had directories sits at the cache root.
    With the revision pin exported empty, the cache directory WAS the root:
    those un-attributed artifacts counted as present, so the terminology
    release was never fetched, and the warning that names them never ran."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / ".cache" / "medterm4ds"
    (root / "semantic").mkdir(parents=True)
    (root / "semantic" / "model.safetensors").write_bytes(b"pre-revision")
    monkeypatch.setenv("MEDTERM4DS_HF_REVISION", "")
    mod = _reload_search(monkeypatch)
    assert mod._CACHE_DIR == root / paths.LEGACY_REVISION
    assert mod._local_artifacts_present() is False


def test_blank_layout_is_auto(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("MEDTERM4DS_LAYOUT", "")
    mod = _reload_search(monkeypatch)
    assert mod._LAYOUT_ENV == "auto"
    assert mod._LAYOUT_TERMINOLOGY is True


def test_whitespace_dir_override_does_not_skip_the_release_check(monkeypatch, tmp_path):
    """A whitespace-only MEDTERM4DS_TERMINOLOGY_DIR is no pin for base_dir, but
    resolve() read it raw: the directory was treated as pinned and its
    manifest release adopted, so a directory named for one release that holds
    another was served under a false identity."""
    monkeypatch.setenv("MEDTERM4DS_TERMINOLOGY_DIR", "  ")
    monkeypatch.delenv("MEDTERM4DS_TERMINOLOGY_RELEASE", raising=False)
    base = tmp_path / "terminology" / term.DEFAULT_TERMINOLOGY_RELEASE
    base.mkdir(parents=True)
    (base / "manifest.json").write_text(json.dumps({"release": "1999.01.01.1"}))
    assert term.base_dir(tmp_path) == base
    with pytest.raises(term.TerminologyLayoutError, match="declares release '1999.01.01.1'"):
        term.resolve(tmp_path)


def test_blank_call_time_extraction_override_is_unset(monkeypatch):
    from medterm4ds.services import extraction

    monkeypatch.setenv("MEDTERM4DS_EXTRACTION_MIN_GRADE", "")
    assert extraction._env_min_grade_override() is None


def test_blank_import_time_pins_do_not_crash_the_import(tmp_path):
    """MEDTERM4DS_FHIR_API_PORT, MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS and
    MEDTERM4DS_NER_THRESHOLD are parsed at import time; exported empty they
    raised ValueError from int('') / float('') and the module could not be
    imported at all."""
    names = [
        "MEDTERM4DS_FHIR_API_PORT", "MEDTERM4DS_MAX_EXTRACT_TEXT_CHARS",
        "MEDTERM4DS_API_HOST", "MEDTERM4DS_API_SCHEME", "MEDTERM4DS_NER_THRESHOLD",
        "MEDTERM4DS_NER_MODEL", "MEDTERM4DS_EXTRACTION_MODE",
        "MEDTERM4DS_EXTRACTION_MIN_GRADE",
    ]
    code = (
        "import medterm4ds.apps.fhir_api as f, medterm4ds.services.extraction as e, "
        "medterm4ds.apps.api as a\n"
        "print(f.MAX_EXTRACT_TEXT_CHARS, e.DEFAULT_THRESHOLD, e.DEFAULT_NER_MODEL, "
        "e.DEFAULT_SEARCH_MODE, e.DEFAULT_MIN_GRADE)\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEDTERM4DS_")}
    env.update(dict.fromkeys(names, ""))
    env["HOME"] = str(tmp_path)
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr[-600:]
    assert out.stdout.split() == [
        "50000", "0.15", "knowledgator/gliner-bi-small-v2.0", "canonical", "certain",
    ]
