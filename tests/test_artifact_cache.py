"""Tests for the revision-keyed artifact cache and cache-* operations."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest


def _reload_search(monkeypatch, cache_dir=None, revision=None):
    """Reload services.search with controlled env and return the module."""
    monkeypatch.delenv("MEDTERM4DS_CACHE_DIR", raising=False)
    monkeypatch.delenv("MEDTERM4DS_HF_REVISION", raising=False)
    if cache_dir is not None:
        monkeypatch.setenv("MEDTERM4DS_CACHE_DIR", cache_dir)
    if revision is not None:
        monkeypatch.setenv("MEDTERM4DS_HF_REVISION", revision)
    import medterm4ds.services.search as search_mod

    return importlib.reload(search_mod)


_ENV_KEYS = ("MEDTERM4DS_CACHE_DIR", "MEDTERM4DS_HF_REVISION")


@pytest.fixture(autouse=True)
def _restore_search_module():
    """importlib.reload mutates the search module IN PLACE — the test-time
    _CACHE_DIR (a dead tmp dir, possibly holding empty fixture files) stays
    live for every later test in the process, and extraction tests then read
    an empty canonical JSON (JSONDecodeError, 12 failures in full-suite
    runs while passing alone). monkeypatch cannot undo a reload, so this
    finalizer restores the real env + Path.home FIRST (its finalizer runs
    before monkeypatch's LIFO undo) and re-executes the module once more
    under the operator's actual environment."""
    import os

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


class TestCacheLayout:
    def test_default_cache_is_revision_keyed(self, monkeypatch, tmp_path):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        mod = _reload_search(monkeypatch, revision="v0.0.4")
        assert mod._CACHE_REVISION_KEYED is True
        assert mod._CACHE_DIR == tmp_path / ".cache" / "medterm4ds" / "v0.0.4"

    def test_operator_managed_dir_used_as_is(self, monkeypatch, tmp_path):
        mod = _reload_search(monkeypatch, cache_dir=str(tmp_path / "managed"))
        assert mod._CACHE_REVISION_KEYED is False
        assert mod._CACHE_DIR == tmp_path / "managed"
        # Revision keying must NOT leak into operator-managed paths
        assert "v0.0.2" not in str(mod.DEFAULT_CANONICAL_VALUE_SETS_PATH)

    def test_switching_revision_changes_cache_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        # Capture values, not module refs: importlib.reload mutates the
        # shared module object in place, so earlier refs see later state.
        a = str(_reload_search(monkeypatch, revision="v0.0.2")._CACHE_DIR)
        b = str(_reload_search(monkeypatch, revision="v0.0.4-canonical")._CACHE_DIR)
        assert a != b
        assert a.endswith("v0.0.2")
        assert b.endswith("v0.0.4-canonical")


class TestProvenanceAndRefresh:
    def test_refresh_writes_provenance_and_files(self, monkeypatch, tmp_path):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        _reload_search(monkeypatch, revision="vX-test")

        import medterm4ds.core.artifact_cache as ac

        def fake_snapshot(*, repo_id, revision, repo_type, local_dir,
                          allow_patterns, token):
            d = Path(local_dir)
            for fam in allow_patterns:
                sub = d / fam.rstrip("/*")
                sub.mkdir(parents=True, exist_ok=True)
                (sub / "artifact.bin").write_bytes(b"x" * 16)
            return str(d)

        monkeypatch.setattr(
            "huggingface_hub.snapshot_download", fake_snapshot, raising=False)
        # import path inside artifact_cache does `from huggingface_hub import
        # snapshot_download` at call time, so patch the module attribute.
        import huggingface_hub

        monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot)

        report = ac.cache_refresh(revision=None)
        assert report["revision"] == "vX-test"
        prov = json.loads(
            (tmp_path / ".cache" / "medterm4ds" / "vX-test"
             / ac.PROVENANCE_FILENAME).read_text())
        assert prov["revision"] == "vX-test"
        assert prov["repo_id"]

    def test_refresh_refuses_operator_managed_dir(self, monkeypatch, tmp_path):
        managed = tmp_path / "managed"
        managed.mkdir()
        _reload_search(monkeypatch, cache_dir=str(managed))
        import medterm4ds.core.artifact_cache as ac

        with pytest.raises(RuntimeError, match="operator-managed"):
            ac.cache_refresh(revision=None)

    def test_refresh_replaces_stale_files(self, monkeypatch, tmp_path):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        _reload_search(monkeypatch, revision="vY-test")
        import medterm4ds.core.artifact_cache as ac

        stale = (tmp_path / ".cache" / "medterm4ds" / "vY-test" / "canonical")
        stale.mkdir(parents=True)
        (stale / "stale.bin").write_bytes(b"old")

        import huggingface_hub

        def fake_snapshot(*, local_dir, allow_patterns, **kw):
            for fam in allow_patterns:
                sub = Path(local_dir) / fam.rstrip("/*")
                sub.mkdir(parents=True, exist_ok=True)
                (sub / "fresh.bin").write_bytes(b"new")
            return local_dir

        monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot)
        ac.cache_refresh(revision=None)
        assert not (stale / "stale.bin").exists()
        assert (stale / "fresh.bin").exists()

    def test_refresh_mid_swap_failure_leaves_no_provenance(
        self, monkeypatch, tmp_path
    ):
        """CR-SHOULD-FIX-1: a raise between family swaps must NOT leave the
        OLD provenance marker over a mixed-revision cache. The marker is
        unlinked before the swap loop, so a partially-swapped cache is
        detectable by its missing marker ("refresh incomplete")."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        _reload_search(monkeypatch, revision="vM-swap")
        import medterm4ds.core.artifact_cache as ac

        root = tmp_path / ".cache" / "medterm4ds" / "vM-swap"
        fam = root / "canonical"
        fam.mkdir(parents=True)
        (fam / "existing.bin").write_bytes(b"keep")
        (root / ac.PROVENANCE_FILENAME).write_text('{"revision": "old"}')

        import huggingface_hub

        def fake_snapshot(*, local_dir, allow_patterns, **kw):
            for pattern in allow_patterns:
                sub = Path(local_dir) / pattern.rstrip("/*")
                sub.mkdir(parents=True, exist_ok=True)
                (sub / "fresh.bin").write_bytes(b"new")
            return local_dir

        monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot)

        real_replace = os.replace
        calls = []

        def flaky_replace(src, dst):
            calls.append(dst)
            if len(calls) == 2:
                raise OSError("simulated kill mid-swap")
            return real_replace(src, dst)

        monkeypatch.setattr(ac.os, "replace", flaky_replace)
        with pytest.raises(OSError, match="simulated kill mid-swap"):
            ac.cache_refresh(revision=None)
        # First family was swapped to the new revision, the rest stay old —
        # a mixed cache — but the stale marker is GONE (observable, not
        # silently mislabeled).
        assert not (root / ac.PROVENANCE_FILENAME).exists()
        assert not [
            p for p in root.parent.iterdir() if p.name.startswith(".refresh-")
        ]


    def test_refresh_mid_swap_failure_leaves_no_family_missing(
        self, monkeypatch, tmp_path
    ):
        """Each family's previous copy was deleted just before its new copy
        was moved into place. A failure at that move left the family
        missing until the next successful refresh; the family now gets its
        previous copy back."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        _reload_search(monkeypatch, revision="vM-keep")
        import medterm4ds.core.artifact_cache as ac

        root = tmp_path / ".cache" / "medterm4ds" / "vM-keep"
        import huggingface_hub

        generation = ["old"]

        def fake_snapshot(*, local_dir, allow_patterns, **kw):
            for pattern in allow_patterns:
                sub = Path(local_dir) / pattern.rstrip("/*")
                sub.mkdir(parents=True, exist_ok=True)
                (sub / f"{generation[0]}.bin").write_bytes(b"x")
            return local_dir

        monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot)

        ac.cache_refresh(revision=None)  # a complete cache to refresh over
        families = sorted(
            name for name in os.listdir(root)
            if (root / name).is_dir() and not name.startswith(".")
        )
        generation[0] = "new"
        real_replace = os.replace
        calls = []

        def flaky_replace(src, dst):
            calls.append(dst)
            if len(calls) == 2:
                raise OSError("simulated kill mid-swap")
            return real_replace(src, dst)

        monkeypatch.setattr(ac.os, "replace", flaky_replace)
        with pytest.raises(OSError, match="simulated kill mid-swap"):
            ac.cache_refresh(revision=None)
        assert len(families) >= 2
        swapped, kept = [], []
        for name in families:
            files = sorted(p.name for p in (root / name).iterdir())
            assert files in (["new.bin"], ["old.bin"]), (name, files)
            (swapped if files == ["new.bin"] else kept).append(name)
        # The first family landed; the one whose move failed and every
        # family after it keep their previous copy.
        assert len(swapped) == 1 and len(kept) == len(families) - 1
        assert not [p for p in root.iterdir() if p.name.startswith(".stale-")]

    def test_refresh_download_failure_preserves_cache(self, monkeypatch, tmp_path):
        """EV07-QA-01: a failing snapshot_download must leave the existing
        families and provenance marker untouched (delete-first was the
        hazard) and clean up the staging dir."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        _reload_search(monkeypatch, revision="vW-fail")
        import medterm4ds.core.artifact_cache as ac

        root = tmp_path / ".cache" / "medterm4ds" / "vW-fail"
        fam = root / "canonical"
        fam.mkdir(parents=True)
        (fam / "existing.bin").write_bytes(b"keep")
        (root / ac.PROVENANCE_FILENAME).write_text('{"revision": "old"}')

        import huggingface_hub

        def boom(**kw):
            raise RuntimeError("hub unreachable")

        monkeypatch.setattr(huggingface_hub, "snapshot_download", boom)
        with pytest.raises(RuntimeError, match="hub unreachable"):
            ac.cache_refresh(revision=None)
        assert (fam / "existing.bin").read_bytes() == b"keep"
        prov = json.loads((root / ac.PROVENANCE_FILENAME).read_text())
        assert prov["revision"] == "old"
        assert not [
            p for p in root.parent.iterdir() if p.name.startswith(".refresh-")
        ]

    def test_refresh_empty_download_preserves_cache(self, monkeypatch, tmp_path):
        """EV07-QA-01: huggingface_hub silently "returns the existing
        local_dir" when the hub is unreachable — a download that produced
        no family dirs must fail loud, never rewrite provenance."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        _reload_search(monkeypatch, revision="vW-empty")
        import medterm4ds.core.artifact_cache as ac

        root = tmp_path / ".cache" / "medterm4ds" / "vW-empty"
        fam = root / "canonical"
        fam.mkdir(parents=True)
        (fam / "existing.bin").write_bytes(b"keep")
        (root / ac.PROVENANCE_FILENAME).write_text('{"revision": "old"}')

        import huggingface_hub

        def silent_noop(**kw):
            return kw["local_dir"]

        monkeypatch.setattr(huggingface_hub, "snapshot_download", silent_noop)
        with pytest.raises(RuntimeError, match="family dir"):
            ac.cache_refresh(revision=None)
        assert (fam / "existing.bin").read_bytes() == b"keep"
        prov = json.loads((root / ac.PROVENANCE_FILENAME).read_text())
        assert prov["revision"] == "old"

    def test_associations_only_refresh_does_not_fall_through(
        self, monkeypatch, tmp_path,
    ):
        """CR-001 (HIGH): the CLI passes terminology=False (never None —
        argparse store_true), so the associations-only early return keyed
        on ``terminology is None`` never fired from the CLI and
        ``data cache-refresh --associations`` fell through to the legacy
        family refresh (cache delete + multi-GB re-download)."""
        import medterm4ds.core.artifact_cache as ac
        import medterm4ds.services.associations as assoc_mod
        import medterm4ds.services.search as search_mod

        monkeypatch.setattr(search_mod, "_CACHE_REVISION_KEYED", True)
        downloaded = []
        monkeypatch.setattr(
            assoc_mod, "download",
            lambda root: downloaded.append(root) or tmp_path,
        )

        def _no_legacy(*args, **kwargs):
            raise AssertionError(
                "associations-only refresh must not run the legacy "
                "family refresh"
            )

        import huggingface_hub

        monkeypatch.setattr(huggingface_hub, "snapshot_download", _no_legacy)

        report = ac.cache_refresh(associations=True, terminology=False)
        assert downloaded, "associations download stage must run"
        assert report["layout"] == "associations"
        assert "cache_dir" not in report and "families" not in report

    def test_refresh_rejects_split_with_terminology(self, monkeypatch, tmp_path):
        """EV07-QA-12: --split + --terminology is a flag conflict — the
        split branch previously returned before consulting the flag,
        silently dropping the terminology refresh.
        EV03-QA-05 (2026-11-12): the mutex raises RuntimeError (an
        operational conflict), NOT ValueError — @_data_cli_errors
        deliberately lets ValueErrors (programming bugs) escape as
        tracebacks, so a ValueError here dumped a raw traceback from the
        CLI (the exact QC-445 shape the envelope exists to prevent)."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        _reload_search(monkeypatch, revision="vX-mut")
        import medterm4ds.core.artifact_cache as ac

        with pytest.raises(RuntimeError, match="mutually exclusive"):
            ac.cache_refresh(split=True, terminology=True)

    def test_split_terminology_mutex_enveloped_by_cli(
        self, monkeypatch, tmp_path
    ):
        """EV03-QA-05: through the CLI runner the mutex must surface as a
        clean SystemExit one-liner, never a raw ValueError traceback."""
        import argparse

        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        _reload_search(monkeypatch, revision="vX-mut2")
        from medterm4ds.apps import cli

        args = argparse.Namespace(
            revision=None, split=True, data_revision=None, terminology=True
        )
        with pytest.raises(SystemExit, match="mutually exclusive"):
            cli.run_data_cache_refresh(args)

    def test_terminology_refresh_restores_after_renames_then_fails(
        self, monkeypatch, tmp_path
    ):
        """EV03-QA-04 (HIGH): when download() renames tmp→base and THEN
        fails its own resolve, the except-path restore must be
        UNCONDITIONAL — base holds the failed download's junk, and the
        operator's good release is stranded in .stale-* unless that junk
        is cleared before restoring."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setenv("MEDTERM4DS_LAYOUT", "terminology")
        monkeypatch.setenv("MEDTERM4DS_TERMINOLOGY_RELEASE", "2099.01.01.1")
        _reload_search(monkeypatch, revision="vT-stale")
        import medterm4ds.core.artifact_cache as ac
        import medterm4ds.core.terminology as term
        import medterm4ds.services.search as search_mod

        root = search_mod._terminology_root()
        base = term.base_dir(root)
        base.mkdir(parents=True)
        (base / "good.txt").write_text("good release")

        def renames_then_fails(dl_root):
            # Reproduce the historian shape: download() swaps its (junk)
            # tmp dir onto base BEFORE its own resolve check raises.
            if base.exists():
                import shutil as _shutil

                _shutil.rmtree(base)
            base.mkdir(parents=True)
            (base / "junk.bin").write_bytes(b"x")
            raise term.TerminologyLayoutError(
                f"download completed but release is not resolvable at {base}"
            )

        monkeypatch.setattr(term, "download", renames_then_fails)
        with pytest.raises(term.TerminologyLayoutError, match="not resolvable"):
            ac.cache_refresh(terminology=True)
        # The good release is back at base, junk gone, no .stale leftover.
        assert (base / "good.txt").read_text() == "good release"
        assert not (base / "junk.bin").exists()
        assert not [
            p for p in base.parent.iterdir() if p.name.startswith(".stale-")
        ]

    @pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
    def test_interrupted_terminology_refresh_keeps_the_active_release(
        self, monkeypatch, tmp_path, interrupt
    ):
        """A Ctrl-C during the multi-GB download raises a BaseException.
        The restore path caught ``Exception`` only, so the release stayed
        renamed to ``.stale-*`` and nothing was active afterwards."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setenv("MEDTERM4DS_LAYOUT", "terminology")
        monkeypatch.setenv("MEDTERM4DS_TERMINOLOGY_RELEASE", "2099.01.01.2")
        _reload_search(monkeypatch, revision="vT-int")
        import medterm4ds.core.artifact_cache as ac
        import medterm4ds.core.terminology as term
        import medterm4ds.services.search as search_mod

        root = search_mod._terminology_root()
        base = term.base_dir(root)
        base.mkdir(parents=True)
        (base / "good.txt").write_text("good release")

        def interrupted(dl_root):
            raise interrupt()

        monkeypatch.setattr(term, "download", interrupted)
        with pytest.raises(interrupt):
            ac.cache_refresh(terminology=True)
        assert (base / "good.txt").read_text() == "good release"
        assert not [
            p for p in base.parent.iterdir() if p.name.startswith(".stale-")
        ]

    def test_refresh_recovers_a_killed_refresh_before_detecting_the_layout(
        self, monkeypatch, tmp_path
    ):
        """After a refresh was killed mid-download no release is active.
        An auto-layout ``cache_refresh()`` used to read that as "no
        terminology layout" and refresh the legacy families instead; it
        must put the stranded release back first, then refresh it."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setenv("MEDTERM4DS_TERMINOLOGY_RELEASE", "2099.01.01.3")
        _reload_search(monkeypatch, revision="vT-recover")
        import medterm4ds.core.artifact_cache as ac
        import medterm4ds.core.terminology as term
        import medterm4ds.services.search as search_mod

        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        root = search_mod._terminology_root()
        base = term.base_dir(root)
        base.mkdir(parents=True)
        (base / "manifest.json").write_text("{}")
        stale = base.parent / f".stale-{base.name}-{dead.pid}"
        base.rename(stale)

        import huggingface_hub

        def no_legacy_refresh(**_kwargs):
            raise AssertionError("the stranded terminology release was not recovered")

        monkeypatch.setattr(huggingface_hub, "snapshot_download", no_legacy_refresh)
        refreshed = []

        def fake_download(dl_root):
            refreshed.append(dl_root)
            return types.SimpleNamespace(
                repo_id="fhir4ds/terminology", release="2099.01.01.3",
                base=base, space_id="esp_x",
            )

        monkeypatch.setattr(term, "download", fake_download)
        report = ac.cache_refresh()
        assert report["layout"] == "terminology"
        assert refreshed == [root]


class TestCacheInfo:
    def test_info_reports_families(self, monkeypatch, tmp_path):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        _reload_search(monkeypatch, revision="vZ-info")
        import medterm4ds.core.artifact_cache as ac

        fam = tmp_path / ".cache" / "medterm4ds" / "vZ-info" / "canonical"
        fam.mkdir(parents=True)
        (fam / "canonical_anchor_value_sets.json").write_bytes(b"x" * 100)
        info = ac.cache_info()
        assert info["mode"].startswith("revision-keyed")
        assert info["families"]["canonical"]["present"] is True
        assert info["families"]["lexical"]["present"] is False
