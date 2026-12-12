"""Shared ``MEDTERM4DS_*`` environment-variable parsing helpers.

QC-467 (LOW): ``_env_int``/``_env_bool`` were triplicated across
``apps/api.py``, ``apps/mcp.py``, and ``apps/fhir_api.py`` with drifting
error behavior — MCP raised a clean named ``ValueError`` for
``MEDTERM4DS_THREADS=abc`` (QC-419) while api/fhir crashed with a raw
``ValueError: invalid literal for int()``, and the fhir copy's comment
claimed parity it did not have. Per GLOBAL_RULES single-source-of-truth,
the hardened helpers live here and every app imports them.

QC-473 (LOW): ``minimum=`` lets call sites reject negative values at parse
time with the variable named (``MEDTERM4DS_THREADS=-1`` previously crashed
all three servers in lifespan with an anonymous
``duckdb.SyntaxException: Must have at least 1 thread!``).
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)


def env_int(name: str, *, minimum: int | None = None) -> int | None:
    """Parse ``name`` as int. Unset/empty -> None; invalid -> named ValueError.

    ``minimum`` (when given) additionally rejects values below it, e.g.
    ``env_int("MEDTERM4DS_THREADS", minimum=1)``.
    """
    value = os.getenv(name)
    if not value:
        return None
    try:
        parsed = int(value)
    except ValueError:
        # QC-419 (LOW): a bare int() error gave the operator no pointer to
        # the misconfigured variable. Name the env var and expected type.
        raise ValueError(
            f"environment variable {name} must be an integer, got {value!r}"
        ) from None
    if minimum is not None and parsed < minimum:
        raise ValueError(
            f"environment variable {name} must be >= {minimum}, got {parsed!r}"
        )
    return parsed


def env_number(name: str, default: int | float, *, minimum: int | float | None = None,
                maximum: int | float | None = None) -> int | float:
    """Read ``name`` as a number of ``default``'s type (int or float).

    For knobs read at import time (QC-16 / EV5652-1, the QA-066/067 rule):
    a non-numeric or out-of-range value must not stop the package from
    importing on every surface. It is reported at WARNING, naming the
    variable, and the ``default`` is used. ``env_int`` stays strict for
    values a server validates when it starts.
    """
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    as_float = isinstance(default, float)
    try:
        parsed = float(value) if as_float else int(value)
    except ValueError:
        parsed = None
    else:
        # ``parsed != parsed`` is NaN, which float('nan') accepts.
        if parsed != parsed:
            parsed = None
        elif minimum is not None and parsed < minimum:
            parsed = None
        elif maximum is not None and parsed > maximum:
            parsed = None
    if parsed is None:
        bounds = ""
        if minimum is not None and maximum is not None:
            bounds = f" between {minimum} and {maximum}"
        elif minimum is not None:
            bounds = f" >= {minimum}"
        elif maximum is not None:
            bounds = f" <= {maximum}"
        logger.warning(
            "%s must be %s%s; got %r. Using the default %r.",
            name, "a number" if as_float else "an integer", bounds, value, default,
        )
        return default
    return parsed


def env_bool(name: str, default: bool) -> bool:
    """Parse ``name`` as a boolean. Unset/blank -> default; else 1/true/yes/on.

    CR-042 (review-5 finding 4): a blank value previously evaluated as an
    explicit ``False``, so ``MEDTERM4DS_PREPARE_CACHE=`` (exported empty)
    silently disabled cache preparation across all three servers. Blank is
    now unset, matching the ``env_str``/``env_int`` contract documented
    above (QC-465 sibling).
    """
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_port(name: str, default: int) -> int:
    """Read ``name`` as a TCP port (an integer from 1 to 65535); unset/blank
    -> ``default``.

    Any other value is a ValueError that names the variable, so an operator
    sees one message where the port is first read instead of a traceback
    from wherever the value was converted.
    """
    raw = env_str(name)
    if raw is None:
        return default
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise ValueError(
            f"{name} must be an integer between 1 and 65535; got {raw!r}."
        )
    return port


def env_str(name: str, default: str | None = None) -> str | None:
    """Read ``name`` as a string; unset/blank -> ``default``.

    Blank values are treated as unset so an exported-but-empty variable
    does not silently override a documented default (QC-465 sibling).
    """
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value


def resolve_device(explicit: str | None = None) -> str:
    """Resolve the torch device for model inference (GLiNER, SapBERT).

    Priority: explicit argument > ``MEDTERM4DS_DEVICE`` env var > ``"auto"``.
    ``"auto"`` picks cuda when available, then mps, then cpu. An explicit
    cuda/mps request that is unavailable raises instead of silently falling
    back — an operator who asked for a GPU should hear about it, not get
    quiet CPU performance.

    torch is imported lazily so this module stays importable without it
    (core env parsing must not require the heavy ML stack).
    """
    value = explicit if explicit is not None else env_str("MEDTERM4DS_DEVICE", "auto")
    value = value.strip().lower()
    if not value:
        value = "auto"

    import torch

    if value == "auto":
        if torch.cuda.is_available():
            return "cuda"
        try:
            if torch.backends.mps.is_available():
                return "mps"
        except AttributeError:
            pass
        return "cpu"

    try:
        dev = torch.device(value)
    except (RuntimeError, ValueError):
        raise ValueError(
            "MEDTERM4DS_DEVICE must be one of auto, cpu, cuda, cuda:<n>, or mps "
            f"(got {value!r})"
        ) from None
    if dev.type == "cuda" and not torch.cuda.is_available():
        raise RuntimeError(
            "MEDTERM4DS_DEVICE requests CUDA but torch.cuda.is_available() is "
            "False — install a CUDA-enabled torch build or set "
            "MEDTERM4DS_DEVICE=cpu"
        )
    # QA-003: an explicit out-of-range index (cuda:99) is an unavailable
    # device request too — is_available() alone lets it through and the
    # failure surfaces later at model.to() as a torch-internal
    # "invalid device ordinal" instead of the env-var-naming message.
    if (
        dev.type == "cuda"
        and dev.index is not None
        and dev.index >= torch.cuda.device_count()
    ):
        raise RuntimeError(
            f"MEDTERM4DS_DEVICE requests cuda:{dev.index} but only "
            f"{torch.cuda.device_count()} CUDA device(s) are available — "
            "use a valid index or set MEDTERM4DS_DEVICE=cuda/cpu"
        )
    if dev.type == "mps":
        try:
            mps_ok = torch.backends.mps.is_available()
        except AttributeError:
            mps_ok = False
        if not mps_ok:
            raise RuntimeError(
                "MEDTERM4DS_DEVICE requests MPS but the backend is unavailable "
                "on this platform — set MEDTERM4DS_DEVICE=cpu"
            )
    return value


__all__ = ["env_bool", "env_int", "env_number", "env_str", "resolve_device"]
