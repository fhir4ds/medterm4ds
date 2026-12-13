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
# No system hands out a larger pid (Linux stops at 4,194,304). A decimal
# suffix beyond it is a leftover nobody wrote, and os.kill would turn it into
# an OverflowError.
MAX_PID = 4_194_304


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
    The number must also be one a process could have owned.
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
        if not suffix.isdecimal() or len(suffix) > 7:
            continue
        pid = int(suffix)
        # pid 0 is not a process (kill(0, 0) addresses the whole process group).
        if not 0 < pid <= MAX_PID or pid_is_running(pid):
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


def _complete_mtime(path: Path) -> float | None:
    """Modification time of a complete unit; None when it is incomplete or
    another process just removed or renamed it."""
    try:
        if not is_present(path):
            return None
        return path.stat().st_mtime
    except OSError:
        return None


def _park_again(claim: Path, parked: Path) -> None:
    """Give a claimed leftover back its parked name (best effort: a name
    that is taken again is already a parked copy a later reader finds)."""
    try:
        claim.rename(parked)
    except OSError:
        pass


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
    if is_present(base):
        for path in stale:
            shutil.rmtree(path, ignore_errors=True)
        return False
    dated = [(mtime, path) for path in stale if (mtime := _complete_mtime(path)) is not None]
    if not dated:
        for path in stale:
            shutil.rmtree(path, ignore_errors=True)
        return False
    newest = max(dated)[1]
    # EV5663-4: take the leftover before looking at the unit's place. Two
    # readers can have listed the same leftover; the rename succeeds for
    # one of them and the other stops here, instead of finding the unit the
    # first one just put back and removing it as a remnant. The claim is
    # named after this process, so a reader killed holding it leaves a
    # dead-pid parked copy that the next reader puts back.
    claim = base.parent / f"{STALE_PREFIX}{base.name}-{os.getpid()}"
    try:
        newest.rename(claim)
    except OSError:
        # Another reader put it back first, or this process parks a copy
        # of the same unit itself: nothing left to do here.
        return False
    if is_present(base):
        # A reader holding another leftover of this unit put a complete one
        # back while this one was claimed: the place is served.
        _park_again(claim, newest)
        return False
    if is_present(base):
        # CR-002: a reader holding another leftover of this unit put a
        # complete one back between the two looks at the unit's place. That
        # unit is not this reader's to remove; the claim is parked again.
        _park_again(claim, newest)
        return False
    if base.exists() or base.is_symlink():
        # What sits at the unit's place is not a complete unit: the remnant
        # of a removal or of a download that was interrupted. It is removed
        # first, so that an interrupt here leaves the parked unit for the
        # next reader to put back.
        if base.is_dir() and not base.is_symlink():
            shutil.rmtree(base, ignore_errors=True)
        else:
            try:
                base.unlink()
            except OSError:
                _park_again(claim, newest)
                return False
    try:
        claim.rename(base)
    except OSError:
        # Another reader put a complete unit back first (an older leftover
        # listed after this one): the place is taken, and the claim goes
        # back to where a later reader finds it.
        _park_again(claim, newest)
        return False
    pid = newest.name.rsplit("-", 1)[1]
    shutil.rmtree(base.parent / f"{TMP_PREFIX}{base.name}-{pid}", ignore_errors=True)
    for path in stale:
        if path != newest:
            shutil.rmtree(path, ignore_errors=True)
    return True
