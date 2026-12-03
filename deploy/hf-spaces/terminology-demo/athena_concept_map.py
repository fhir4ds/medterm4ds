"""The OMOP code -> concept_id map of the terminology demo Space.

The Space builds the map at container start from the athena snapshot it
serves, keeps it on the volume beside a sidecar that names the snapshot it
was built from, and serves it as one Parquet file. A cache whose sidecar
does not describe the loaded snapshot is rebuilt, never served: the rows
are the answers of the athena ``$translate`` (one shared selection in
``medterm4ds.services.athena``), and that operation reads the loaded
snapshot.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import resource
import time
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


def _describes(sidecar: dict[str, Any], release: str, fingerprint: str) -> bool:
    snapshot = sidecar.get("snapshot")
    return (
        sidecar.get("format") == "medterm4ds-athena-concept-map-v2"
        and sidecar.get("release") == release
        and isinstance(snapshot, dict)
        and snapshot.get("fingerprint") == fingerprint
    )


def build_and_cache(snapshot: Any, cache_root: str | os.PathLike[str]) -> dict[str, Any]:
    """Return the sidecar of the map for ``snapshot``, building it when the
    cache does not hold a complete map of exactly this snapshot.

    ``snapshot`` is the loaded ``AthenaSnapshot`` (release, manifest and the
    connection the server answers from). The sidecar is written after the
    file, so a sidecar that exists always describes a complete file; a file
    whose checksum no longer matches is rebuilt too.
    """
    from medterm4ds.services.athena import (
        build_concept_map_parquet,
        concept_map_metadata,
        concept_map_system_counts,
        manifest_fingerprint,
    )

    release = str(snapshot.release)
    fingerprint = manifest_fingerprint(snapshot.manifest)
    target = map_dir(cache_root, release)
    parquet, sidecar = target / PARQUET_NAME, target / SIDECAR_NAME
    if parquet.is_file() and sidecar.is_file():
        try:
            cached = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        if (
            isinstance(cached, dict)
            and _describes(cached, release, fingerprint)
            and cached.get("md5") == _file_md5(parquet)
        ):
            return cached
        logger.info("athena concept map cache for release %s does not match the snapshot; rebuilding", release)

    target.mkdir(parents=True, exist_ok=True)
    staged = target / f".{PARQUET_NAME}.tmp-{os.getpid()}"
    try:
        build_concept_map_parquet(snapshot.con, staged)
        counts = concept_map_system_counts(snapshot.con, staged)
        meta = concept_map_metadata(staged, sum(counts.values()), snapshot.manifest, counts)
        os.replace(staged, parquet)
    finally:
        if staged.exists():
            staged.unlink()
    staged_sidecar = target / f".{SIDECAR_NAME}.tmp-{os.getpid()}"
    staged_sidecar.write_text(json.dumps(meta, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(staged_sidecar, sidecar)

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
