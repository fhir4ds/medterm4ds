"""The OMOP code -> concept_id map of the terminology demo Space.

The Space builds the map at container start from the athena snapshot it
serves, keeps it on the volume beside a sidecar that names the snapshot it
was built from, and serves it as one Parquet file. A cache whose sidecar
does not describe the loaded snapshot AND the code's selection is rebuilt,
never served: the rows are the answers of the athena ``$translate`` (one
shared selection in ``medterm4ds.services.athena``), and that operation
reads the loaded snapshot. A selection that changes between two builds of
one release (a vocabulary added to the code) changes those rows, so the
snapshot alone does not identify a valid cache.

Each build stages its files under a name of its own and removes them on
every exit. A process killed mid-build cannot; a later build removes the
staged files that are older than a build can take (by age, not by pid: a
pid says nothing about a process in another container on the same volume).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import resource
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger("terminology-demo")

CACHE_SUBDIR = "athena-concept-map"
PARQUET_NAME = "concept_map.parquet"
SIDECAR_NAME = "concept_map.json"
URL_PREFIX = "/athena/concept-map"


def map_dir(cache_root: str | os.PathLike[str], release: str) -> Path:
    """Directory of the map built from snapshot ``release``."""
    return Path(cache_root) / CACHE_SUBDIR / str(release)


def _file_md5(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


_FORMAT = "medterm4ds-athena-concept-map-v2"


def _describes(
    sidecar: dict[str, Any], release: str, fingerprint: str, selection: str,
) -> bool:
    snapshot = sidecar.get("snapshot")
    return (
        sidecar.get("format") == _FORMAT
        and sidecar.get("release") == release
        and isinstance(snapshot, dict)
        and snapshot.get("fingerprint") == fingerprint
        and sidecar.get("selection") == selection
    )


# A build stages its files, writes them and renames them within seconds (the
# README: about half a second on a 32-thread host). A staged file older than
# this was left by a build that is not running any more.
STAGED_LIVE_WINDOW_SECONDS = 10 * 60


def _staged_path(target: Path, name: str) -> Path:
    """A staged file only this build writes to: the pid and the random tail
    tell two builds apart. The pid is a name, not a liveness signal (see
    ``_sweep_dead_staged``)."""
    return target / f".{name}.tmp-{os.getpid()}-{uuid.uuid4().hex}"


def _sweep_dead_staged(target: Path) -> list[Path]:
    """Remove the staged files ``.<name>.tmp-...`` of builds that are over.

    CR-009: the decision is the file's age, never its pid. A pid names a
    process in one container's namespace: on a volume two containers see
    (one bucket mounted read-write into two Spaces), the pid of a build in
    flight elsewhere is not running here and its file was deleted under
    it, and a leftover whose pid happened to match a live process here was
    never removed. A file younger than ``STAGED_LIVE_WINDOW_SECONDS`` may
    be a build in flight and stays; a name of another shape is not ours
    and stays."""
    removed: list[Path] = []
    cutoff = time.time() - STAGED_LIVE_WINDOW_SECONDS
    for path in target.iterdir():
        for name in (PARQUET_NAME, SIDECAR_NAME):
            prefix = f".{name}.tmp-"
            if not path.name.startswith(prefix) or path.is_dir():
                continue
            try:
                staged_at = path.stat().st_mtime
            except FileNotFoundError:
                continue  # renamed into place or removed by its own build
            if staged_at > cutoff:
                continue
            path.unlink(missing_ok=True)
            removed.append(path)
    return removed


def build_and_cache(snapshot: Any, cache_root: str | os.PathLike[str]) -> dict[str, Any]:
    """Return the sidecar of the map for ``snapshot``, building it when the
    cache does not hold a complete map of exactly this snapshot.

    ``snapshot`` is the loaded ``AthenaSnapshot`` (release, manifest and the
    connection the server answers from). The sidecar is written after the
    file, so a sidecar that exists always describes a complete file; a file
    whose checksum no longer matches is rebuilt too, as is one built by
    another selection of the code.
    """
    from medterm4ds.services.athena import (
        build_concept_map_parquet,
        concept_map_metadata,
        concept_map_selection_fingerprint,
        concept_map_system_counts,
        concept_map_vocabulary_counts,
        manifest_fingerprint,
    )

    release = str(snapshot.release)
    fingerprint = manifest_fingerprint(snapshot.manifest)
    selection = concept_map_selection_fingerprint()
    target = map_dir(cache_root, release)
    parquet, sidecar = target / PARQUET_NAME, target / SIDECAR_NAME
    if parquet.is_file() and sidecar.is_file():
        try:
            cached = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        if (
            isinstance(cached, dict)
            and _describes(cached, release, fingerprint, selection)
            and cached.get("md5") == _file_md5(parquet)
        ):
            return cached
        logger.info("athena concept map cache for release %s does not match the snapshot and the selection; rebuilding", release)

    target.mkdir(parents=True, exist_ok=True)
    for path in _sweep_dead_staged(target):
        logger.info("removed a staged athena concept map file older than a build takes: %s", path)
    staged_parquet = _staged_path(target, PARQUET_NAME)
    staged_sidecar = _staged_path(target, SIDECAR_NAME)
    try:
        build_concept_map_parquet(snapshot.con, staged_parquet)
        counts = concept_map_system_counts(snapshot.con, staged_parquet)
        meta = concept_map_metadata(
            staged_parquet, sum(counts.values()), snapshot.manifest, counts,
            concept_map_vocabulary_counts(snapshot.con, staged_parquet),
        )
        staged_sidecar.write_text(
            json.dumps(meta, indent=1, sort_keys=True) + "\n", encoding="utf-8",
        )
        # The file goes first: a sidecar that exists always describes a
        # complete file, so a failure between the two leaves no sidecar
        # naming a file that is not there (the next start rebuilds).
        os.replace(staged_parquet, parquet)
        os.replace(staged_sidecar, sidecar)
    finally:
        # BaseException-safe: an interrupt or a kill by signal that Python
        # still handles removes what this build staged.
        for staged in (staged_parquet, staged_sidecar):
            staged.unlink(missing_ok=True)

    _drop_other_releases(target)
    return meta


def _drop_other_releases(keep: Path) -> None:
    """Best effort: remove the maps of other releases. They are never served
    (the served path is derived from the loaded release), so they only use
    the volume. A directory that holds anything unexpected is left alone."""
    for other in keep.parent.iterdir():
        if not other.is_dir() or other.name == keep.name:
            continue
        try:
            for name in (PARQUET_NAME, SIDECAR_NAME):
                (other / name).unlink(missing_ok=True)
            other.rmdir()
        except OSError as exc:
            logger.warning("could not remove the athena concept map cache %s: %s", other, exc)


def ensure_athena_concept_map(cache_root: str | os.PathLike[str]) -> dict[str, Any] | None:
    """Startup step: build (or validate) the map when the athena snapshot is
    loaded, or log why there is none. The Space keeps serving lookup,
    search and extract without it; the map routes answer 503."""
    from medterm4ds.services.athena_snapshot import get_athena_snapshot

    try:
        snapshot = get_athena_snapshot()
    except Exception as exc:  # noqa: BLE001 - the Space must start without the map
        logger.info(
            "athena concept map is not served: no athena snapshot is loaded (%s: %s)",
            type(exc).__name__, exc,
        )
        return None
    started = time.perf_counter()
    try:
        meta = build_and_cache(snapshot, cache_root)
    except Exception:  # noqa: BLE001 - a failed build must not stop the Space
        logger.exception("athena concept map was not built; /athena/concept-map answers 503")
        return None
    # What the step cost this container, for the descriptor route: these
    # numbers belong to this run, so they are not part of the cached file.
    report = {
        "seconds": round(time.perf_counter() - started, 2),
        "peak_rss_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
        "duckdb_threads": int(snapshot.con.execute(
            "SELECT current_setting('threads')").fetchone()[0]),
    }
    logger.info(
        "athena concept map ready for snapshot release %s: %s rows, %s bytes, md5 %s, in %.1fs",
        meta["release"], meta["row_count"], meta["size_bytes"], meta["md5"],
        report["seconds"],
    )
    return {**meta, "build": report}


def cached_file(cache_root: str | os.PathLike[str], meta: dict[str, Any], name: str) -> Path:
    """Path of a served file for the map described by ``meta``."""
    return map_dir(cache_root, meta["release"]) / name


def files_present(cache_root: str | os.PathLike[str], meta: dict[str, Any]) -> bool:
    """Whether the Parquet file and the sidecar of the map described by
    ``meta`` are both on the volume."""
    return all(
        cached_file(cache_root, meta, name).is_file()
        for name in (PARQUET_NAME, SIDECAR_NAME)
    )
