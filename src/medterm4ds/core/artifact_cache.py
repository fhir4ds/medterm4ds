"""Artifact-cache operations for the HF-hosted search artifacts.

Companion to ``services.search``'s revision-keyed cache layout: reports
what is cached, force-refreshes a revision, and lists the repository's
available revisions. Used by the ``medterm4ds data cache-*`` CLI commands.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from medterm4ds.core.env import env_str
from medterm4ds.core.staging import STALE_PREFIX, recover_parked_dir, sweep_staging

ARTIFACT_FAMILIES = ("canonical", "semantic", "lexical")

PROVENANCE_FILENAME = "artifact_provenance.json"


def _effective_paths() -> dict[str, Any]:
    """Import search lazily (heavy module) and summarize the cache layout."""
    from medterm4ds.services import search as _search

    return {
        "cache_dir": str(_search._CACHE_DIR),
        "revision_keyed": _search._CACHE_REVISION_KEYED,
        "repo_id": _search._HF_REPO_ID,
        "revision": _search._HF_REVISION,
        "provenance_path": str(Path(_search._CACHE_DIR) / PROVENANCE_FILENAME),
    }


def read_provenance(cache_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Read the provenance marker for a cache dir (None if absent)."""
    path = Path(cache_dir) / PROVENANCE_FILENAME if cache_dir else None
    if path is None:
        path = Path(_effective_paths()["provenance_path"])
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def cache_info() -> dict[str, Any]:
    """Report the effective cache layout and per-family state."""
    info = _effective_paths()
    root = Path(info["cache_dir"])
    info["mode"] = (
        "revision-keyed (HF-managed)" if info["revision_keyed"]
        else "operator-managed (MEDTERM4DS_CACHE_DIR; used as-is)"
    )
    info["provenance"] = read_provenance(root)
    families: dict[str, dict[str, Any]] = {}
    for fam in ARTIFACT_FAMILIES:
        fam_dir = root / fam
        if fam_dir.is_dir():
            files = [p for p in fam_dir.iterdir() if p.is_file()]
            families[fam] = {
                "present": True,
                "files": len(files),
                "bytes": sum(p.stat().st_size for p in files),
                # Artifact-governance (plan §6.4): surface the family's
                # manifest when present so incident correlation can see
                # embedding_space_id / data_revision / lineage without
                # loading the artifacts (fhir4ds ask). Legacy layout has
                # no manifests — "absent" keeps current semantics.
                "manifest": read_manifest_summary(fam_dir),
            }
        else:
            families[fam] = {"present": False}
    info["families"] = families
    info["split_layout"] = _split_layout_summary()
    info["terminology_layout"] = _terminology_summary()
    return info


def _split_layout_summary() -> dict[str, Any]:
    """Split models/<space>/ + data/<revision>/ cache state (Phase 3)."""
    from medterm4ds.services import search as _search

    summary: dict[str, Any] = {
        "mode": _search._LAYOUT_ENV,
        "split_root": str(_search._SPLIT_ROOT),
    }
    # K2 (maintenance 2026-10-05): surface the serving-pin knob's
    # effective value so rotation state (and K1-class typos) are
    # observable from cache-info. pin_status distinguishes "default"
    # (no explicit pin) from "pinned" (explicit env pin).
    from medterm4ds.core.artifact_manifest import (
        DEFAULT_SERVING_EMBEDDING_SPACE,
        serving_embedding_space,
    )

    effective_space = serving_embedding_space()
    summary["serving_space"] = effective_space
    summary["serving_space_source"] = (
        "pinned (MEDTERM4DS_EMBEDDING_SPACE)"
        if env_str("MEDTERM4DS_EMBEDDING_SPACE") is not None
        else f"default ({DEFAULT_SERVING_EMBEDDING_SPACE})"
    )
    models_dir = _search._SPLIT_ROOT / _search.MODELS_DIRNAME
    if models_dir.is_dir():
        spaces = {}
        for d in sorted(models_dir.iterdir()):
            if d.is_dir():
                spaces[d.name] = read_manifest_summary(d)
        summary["models"] = spaces
    else:
        summary["models"] = {}
    data_dir = _search._SPLIT_ROOT / _search.DATA_DIRNAME
    if data_dir.is_dir():
        revs = {}
        for d in sorted(data_dir.iterdir(), key=lambda p: _search._natural_key(p.name)):
            if d.is_dir():
                revs[d.name] = read_manifest_summary(d)
        summary["data"] = revs
        local_latest = _search._local_latest_data_dir()
        if local_latest is not None:
            summary["resolved_data_revision"] = local_latest.name
        if _search._DATA_REVISION_ENV:
            summary["pinned_data_revision"] = _search._DATA_REVISION_ENV
    else:
        summary["data"] = {}
    return summary


def read_manifest_summary(directory: Path) -> dict[str, Any]:
    """Best-effort manifest summary for cache-info (never raises).

    Returns {"status": "absent"} for the legacy layout, {"status":
    "present", ...provenance keys} for governed artifacts, and a
    malformed marker (validation problems still surface at component
    load with the full ManifestError).
    """
    from medterm4ds.core.artifact_manifest import read_manifest

    try:
        manifest = read_manifest(directory)
    except Exception as exc:  # noqa: BLE001 — reporting path, not a control path
        return {"status": "malformed", "error": str(exc)}
    if manifest is None:
        return {"status": "absent"}
    summary: dict[str, Any] = {"status": "present"}
    for key in ("artifact_kind", "embedding_space_id", "data_revision",
                "render_policy_version"):
        if key in manifest:
            summary[key] = manifest[key]
    lineage = manifest.get("index_lineage")
    if isinstance(lineage, dict):
        summary["index_lineage"] = {
            k: lineage[k]
            for k in ("embedding_space_id", "built_against_canonical_build")
            if k in lineage
        }
    return summary


def _terminology_summary() -> dict[str, Any]:
    """Local fhir4ds/terminology release state (default artifact layout)."""
    from medterm4ds.core import terminology as _term
    from medterm4ds.services import search as _search

    root = _search._terminology_root()
    rel = _term.release()
    expected = _term.base_dir(root, rel)
    summary: dict[str, Any] = {
        "enabled": _search._LAYOUT_TERMINOLOGY,
        "repo_id": _term.repo_id(),
        "release": rel,
        "cache_root": str(root),
        "expected_dir": str(expected),
        "present": _term.is_present(expected),
    }
    # EV07-QA-11 (LOW): mirror the split layout's serving_space_source
    # marker for the two v0.0.12 rotation knobs so pinned-vs-default
    # state (and K1-class typos) are observable from cache-info.
    summary["release_source"] = (
        "pinned (MEDTERM4DS_TERMINOLOGY_RELEASE)"
        if _term.release_explicitly_pinned()
        else f"default ({_term.DEFAULT_TERMINOLOGY_RELEASE})"
    )
    summary["embedding_model_dir_pinned"] = bool(
        env_str("MEDTERM4DS_EMBEDDING_MODEL_DIR")
    )
    if summary["present"]:
        summary["manifest"] = read_manifest_summary(expected)
        try:
            resolved = _term.resolve(root)
        except Exception as exc:  # noqa: BLE001 — reporting path
            summary["resolved"] = {"status": "invalid", "error": str(exc)}
        else:
            if resolved is not None:
                summary["resolved"] = {
                    "status": "ok",
                    "embedding_space_id": resolved.space_id,
                    "model_dir": str(resolved.model),
                }
    return summary


def cache_refresh(
    revision: str | None = None,
    *,
    families: tuple[str, ...] = ARTIFACT_FAMILIES,
    split: bool = False,
    data_revision: str | None = None,
    terminology: bool | None = None,
    associations: bool = False,
    athena: bool = False,
) -> dict[str, Any]:
    """Force-download artifact families for a revision.

    Deletes the revision's cache subtree first so the download cannot be
    satisfied by stale files (the lazy loader never re-pulls existing
    paths). Only meaningful in revision-keyed mode; in operator-managed
    mode this raises rather than deleting a pipeline-managed directory.

    ``split=True`` migrates to the split layout instead: downloads
    models/<accepted space>/ + data/<latest or data_revision> from the
    repo's main branch (atomically, per family unit) on top of the legacy
    families. After the migration, layout resolution prefers the split
    artifacts; the legacy dirs become deletable.

    Returns a summary dict; raises RuntimeError/ImportError on failure.
    """
    from medterm4ds.services import search as _search

    # EV07-QA-12 (LOW): the split branch below returns before the
    # terminology flag is consulted, silently dropping an explicit
    # --terminology. Reject the combination loudly instead.
    if split and terminology is True:
        # RuntimeError (not ValueError): this is an operational conflict
        # the @_data_cli_errors CLI envelope must surface as a clean
        # error, and the envelope deliberately lets ValueErrors (programming
        # bugs) propagate as tracebacks (EV03-QA-05).
        raise RuntimeError(
            "--split and --terminology are mutually exclusive layouts; "
            "run them separately"
        )
    if split and associations:
        # Same conflict class as --split/--terminology (EV07-QA-12).
        raise RuntimeError(
            "--split and --associations are mutually exclusive; run "
            "them separately"
        )
    if split and athena:
        # Same conflict class as --split/--terminology (EV07-QA-12).
        raise RuntimeError(
            "--split and --athena are mutually exclusive; run them "
            "separately"
        )

    if not _search._CACHE_REVISION_KEYED and revision is None:
        raise RuntimeError(
            "MEDTERM4DS_CACHE_DIR is set (operator-managed layout); "
            "cache-refresh would delete pipeline-managed files. Refresh "
            "that directory with its owning pipeline instead, or unset "
            "MEDTERM4DS_CACHE_DIR to use the revision-keyed cache."
        )

    # Associations stage (FDD §3.3): standalone repo with its own
    # release pin; download() itself is stages-then-swaps (atomic
    # tmp+rename, never pre-deletes). Runs BEFORE the other stages so a
    # failure leaves every existing cache untouched.
    associations_report: dict[str, Any] | None = None
    if associations:
        from medterm4ds.services import associations as _assoc

        _assoc.download(_assoc.associations_root())
        associations_report = {
            "repo_id": _assoc.repo_id(),
            "release": _assoc.release(),
        }

    # Athena snapshot stage (athena FDD decision C): standalone repo
    # with its own release pin; download() itself is stages-then-swaps
    # (atomic tmp+rename, never pre-deletes). Runs BEFORE the other
    # stages so a failure leaves every existing cache untouched.
    athena_report: dict[str, Any] | None = None
    if athena:
        from medterm4ds.services import athena_snapshot as _snap

        _snap.download(_snap.athena_root())
        athena_report = {
            "repo_id": _snap.repo_id(),
            "release": _snap.release(),
        }

    if split:
        return _cache_refresh_split(data_revision=data_revision)

    from medterm4ds.core import terminology as _term

    if terminology is None:
        term_base = _term.base_dir(_search._terminology_root())
        # A refresh killed mid-download leaves the release in .stale-*: put
        # it back before deciding whether this layout exists at all.
        _term.recover_interrupted_refresh(term_base)
        terminology = _search._LAYOUT_ENV == "terminology" or (
            _search._LAYOUT_TERMINOLOGY and _term.is_present(term_base)
        )
    if (associations or athena) and not terminology:
        # An associations/athena-only refresh must not silently also
        # refresh another layout (surprise multi-GB download). CR-001:
        # keyed on `not terminology` AFTER auto-resolution — the CLI
        # passes terminology=False (never None), so the previous `is
        # None` guard never fired from the CLI and --associations fell
        # through to the legacy family refresh. --athena shares the
        # exact trap and this guard.
        layouts = "+".join(
            name for name, on in (
                ("associations", associations),
                ("athena", athena),
            ) if on
        )
        report: dict[str, Any] = {"layout": layouts}
        if associations_report is not None:
            report["associations"] = associations_report
        if athena_report is not None:
            report["athena"] = athena_report
        return report
    if terminology:
        if not _search._LAYOUT_TERMINOLOGY:
            raise RuntimeError(
                "terminology refresh requested but MEDTERM4DS_LAYOUT="
                f"{_search._LAYOUT_ENV} disables that layout"
            )
        root = _search._terminology_root()
        base = _term.base_dir(root)
        _term.recover_interrupted_refresh(base)
        # EV07-QA-01 (HIGH): never delete before the download succeeds —
        # rename the existing release aside, restore it if the download
        # fails, and only remove it once the fresh download has landed
        # (download() itself is atomic via tmp+rename).
        stale: Path | None = None
        if base.exists():
            stale = _term.stale_release_dir(base)
            base.rename(stale)
        try:
            resolved = _term.download(root)
        except BaseException:
            # EV03-QA-04 (HIGH): restore UNCONDITIONALLY. download()
            # renames tmp→base BEFORE its own resolve check — when that
            # resolve fails, base holds the failed download's output
            # (junk), not operator data. Clear it so the good release
            # stranded in .stale-* comes back; the restore must not
            # depend on base's existence.
            # BaseException, not Exception: a Ctrl-C or SystemExit during
            # the download must put the release back too, or nothing is
            # active afterwards.
            if stale is not None:
                shutil.rmtree(base, ignore_errors=True)
                stale.rename(base)
            raise
        if stale is not None:
            shutil.rmtree(stale, ignore_errors=True)
        report = {
            "layout": "terminology",
            "repo_id": resolved.repo_id,
            "release": resolved.release,
            "cache_dir": str(resolved.base),
            "embedding_space_id": resolved.space_id,
            "families": ["canonical", "lexical", "semantic", "model"],
        }
        if associations_report is not None:
            report["associations"] = associations_report
        if athena_report is not None:
            report["athena"] = athena_report
        return report

    repo_id = _search._HF_REPO_ID
    rev = revision or _search._HF_REVISION
    cache_root = (
        Path(_search._CACHE_DIR) if revision is None
        else (Path.home() / ".cache" / "medterm4ds") / rev
    )
    # With MEDTERM4DS_CACHE_DIR unset the cache dir is already revision-
    # keyed; with an explicit --revision we key under the DEFAULT root so
    # an explicit refresh never writes into an operator-managed dir.
    if _search._CACHE_REVISION_KEYED and revision is not None:
        default_root = Path.home() / ".cache" / "medterm4ds"
        if Path(_search._CACHE_DIR).parent != default_root:
            cache_root = default_root / rev

    patterns: list[str] = [f"{fam}/*" for fam in families]

    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        raise ImportError(
            "huggingface_hub is required for cache-refresh. "
            "Install with: pip install huggingface_hub"
        ) from None
    import datetime

    # EV07-QA-01 (HIGH): stage the download into a sibling dir and swap
    # each family only after it succeeded — never delete-first. On any
    # failure (download error, hub silently returning an empty local_dir,
    # missing family dirs) the existing families and provenance marker
    # remain untouched.
    staging = cache_root.parent / f".refresh-{cache_root.name}-{os.getpid()}"
    cache_root.mkdir(parents=True, exist_ok=True)  # rename(2) needs the dst parent
    # A killed refresh cannot clean its staging dir up: sweep the dead ones.
    sweep_staging(cache_root.parent, f".refresh-{cache_root.name}-")
    # A swap killed after a family was parked left that family missing.
    for fam in families:
        recover_parked_dir(cache_root / fam)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        snapshot_download(
            repo_id=repo_id,
            revision=rev,
            repo_type="model",
            local_dir=str(staging),
            allow_patterns=patterns,
            token=env_str("HF_TOKEN"),
        )
        missing = [fam for fam in families if not (staging / fam).is_dir()]
        if missing:
            raise RuntimeError(
                "snapshot_download produced no family dir(s) "
                f"{missing} for revision {rev} (network failure or "
                "empty revision); existing cache left untouched."
            )
        # Unlink the provenance marker BEFORE the swap loop: a kill or
        # error between os.replace calls leaves a mixed-revision cache,
        # and the missing marker makes that observable ("refresh
        # incomplete") instead of silently serving a stale revision tag.
        provenance = cache_root / PROVENANCE_FILENAME
        provenance.unlink(missing_ok=True)
        # Each family's previous copy is parked until its new one has
        # landed, and a family whose swap did not land gets its old copy
        # back: deleting first left that family missing until the next
        # successful refresh.
        parked: list[tuple[Path, Path]] = []
        try:
            for fam in families:
                target = cache_root / fam
                if target.exists():
                    park = cache_root / f"{STALE_PREFIX}{fam}-{os.getpid()}"
                    target.rename(park)
                    parked.append((park, target))
                os.replace(staging / fam, target)
        except BaseException:
            for park, target in reversed(parked):
                if not target.exists():
                    park.rename(target)
            raise
        finally:
            # A park that was put back is gone; one whose new copy landed
            # is no longer needed.
            for park, _target in parked:
                shutil.rmtree(park, ignore_errors=True)
        provenance.write_text(json.dumps({
            "repo_id": repo_id,
            "revision": rev,
            "downloaded_at": datetime.datetime.now().isoformat(timespec="seconds"),
        }, indent=2))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    report = {
        "cache_dir": str(cache_root),
        "revision": rev,
        "repo_id": repo_id,
        "families": list(families),
    }
    if associations_report is not None:
        report["associations"] = associations_report
    if athena_report is not None:
        report["athena"] = athena_report
    return report


def _cache_refresh_split(data_revision: str | None = None) -> dict[str, Any]:
    """Migrate the cache to the split layout (models/ + data/ from main)."""
    from medterm4ds.services import search as _search

    model_dir = _search._download_split_model()
    data_dir = _search._download_split_data(data_revision)
    return {
        "cache_dir": str(_search._SPLIT_ROOT),
        "layout": "split",
        "model_dir": str(model_dir),
        "data_dir": str(data_dir),
        "data_revision": data_dir.name,
        "note": (
            "Split layout ready; layout resolution now prefers models/<space>/"
            " + data/<revision>. The legacy revision-keyed families under "
            f"{_search._CACHE_DIR} can be deleted once verified."
        ),
    }


def cache_list_remote() -> dict[str, Any]:
    """List the artifact repo's tags and branches (network call)."""
    from medterm4ds.services import search as _search

    try:
        from huggingface_hub import HfApi
    except ImportError:
        raise ImportError(
            "huggingface_hub is required for cache-list. "
            "Install with: pip install huggingface_hub"
        ) from None
    api = HfApi(token=env_str("HF_TOKEN"))
    refs = api.list_repo_refs(_search._HF_REPO_ID, repo_type="model")
    return {
        "repo_id": _search._HF_REPO_ID,
        "active_revision": _search._HF_REVISION,
        "tags": sorted(t.name for t in refs.tags),
        "branches": sorted(b.name for b in refs.branches),
    }
