"""Staging directories for cache downloads.

Every downloader stages into a sibling of its target and names the staging
directory with its own pid (``.tmp-<unit>-<pid>``, ``.refresh-<revision>-<pid>``).
A process that is killed cannot clean its staging directory up, so each
downloader sweeps the staging directories of DEAD processes before creating
its own.

A refresh that must never delete the live unit before the replacement has
landed parks the unit in ``.stale-<unit>-<pid>`` and puts it back when the
download fails. Only an exception can do that; a killed process cannot, so
the next reader puts the unit back (:func:`recover_parked_dir`).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

STALE_PREFIX = ".stale-"
TMP_PREFIX = ".tmp-"


def pid_is_running(pid: int) -> bool:
    """False only when the kernel says no such process exists.

    ``os.kill(pid, 0)`` is POSIX-only (on Windows it terminates the
    process), so there the answer stays True and a leftover is left alone.
    """
    if os.name != "posix":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def dead_pid_dirs(directory: Path, name_prefix: str) -> list[Path]:
    """Directories ``<name_prefix><pid>`` in ``directory`` whose pid is dead.

    Names are matched with ``str.startswith`` (never ``glob``): a unit name
    may contain glob metacharacters. The suffix must be decimal —
    ``isdecimal``, not ``isdigit``: ``"²".isdigit()`` is True but ``int()``
    rejects it, and a leftover nobody wrote must not turn into a ValueError.
    """
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    found: list[Path] = []
    for name in names:
        if not name.startswith(name_prefix):
            continue
        suffix = name[len(name_prefix):]
        if not suffix.isdecimal():
            continue
        pid = int(suffix)
        # pid 0 is not a process (kill(0, 0) addresses the whole process group).
        if pid == 0 or pid_is_running(pid):
            continue
        path = Path(directory) / name
        if path.is_dir() and not path.is_symlink():
            found.append(path)
    return found


def sweep_staging(directory: Path, name_prefix: str) -> list[Path]:
    """Remove the dead-pid staging dirs ``<name_prefix><pid>``; return them."""
    dead = dead_pid_dirs(directory, name_prefix)
    for path in dead:
        shutil.rmtree(path, ignore_errors=True)
    return dead


def is_present(unit: Path) -> bool:
    """A unit is present when it carries its ``manifest.json``."""
    return (unit / "manifest.json").is_file()


def recover_parked_dir(base: Path) -> bool:
    """Put back a unit that a dead refresh left in ``.stale-<unit>-<pid>``.

    Returns True when a unit was put back. A leftover whose refresh is still
    running is not a leftover and is left alone.

    When there is nothing to put back — a unit is present, or no leftover is
    a complete unit — every dead-pid leftover is superseded and is removed:
    a completed refresh deletes its parked copy right after the swap, so one
    that is still here belongs to a process killed at that point.
    """
    stale = dead_pid_dirs(base.parent, f"{STALE_PREFIX}{base.name}-")
    complete = [path for path in stale if is_present(path)]
    if is_present(base) or not complete:
        for path in stale:
            shutil.rmtree(path, ignore_errors=True)
        return False
    newest = max(complete, key=lambda path: path.stat().st_mtime)
    try:
        newest.rename(base)
    except OSError:
        # Another reader put it back first: nothing left to do.
        return False
    pid = newest.name.rsplit("-", 1)[1]
    shutil.rmtree(base.parent / f"{TMP_PREFIX}{base.name}-{pid}", ignore_errors=True)
    for path in stale:
        if path != newest:
            shutil.rmtree(path, ignore_errors=True)
    return True
