"""Origin allow-list of the terminology demo Space.

``DEMO_ALLOWED_ORIGINS`` is a comma-separated list of origins. An entry is
either exact (``https://fhir4ds.com``, ``http://localhost:3000``) or a port
range on one host (``http://localhost:5170-5179``). An entry that is not a
well-formed origin is refused when the Space starts, so a typo cannot
silently allow nothing.

The list is a speed bump against other sites' browsers, not authentication:
``Origin`` is supplied by the browser and a non-browser client ignores it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

DEFAULT_ALLOWED_ORIGINS = (
    "https://terminology.fhir4ds.com,https://fhir4ds.com,https://www.fhir4ds.com,"
    "http://localhost:3000-3009,http://127.0.0.1:3000-3009,"
    "http://localhost:5170-5179,http://127.0.0.1:5170-5179,"
    "http://localhost:5190-5199,http://127.0.0.1:5190-5199,"
    "http://localhost:5290-5299,http://127.0.0.1:5290-5299,"
    "http://localhost:46201,https://localhost:46201,https://fhir4ds.github.io"
)


@dataclass(frozen=True)
class OriginRule:
    """One allowed origin. ``low == high`` for an exact port."""

    scheme: str
    host: str
    low: int
    high: int

    @property
    def text(self) -> str:
        """The entry as it is listed: a range shows as a range."""
        port = "" if self.low == self.high and self.high == 0 else f":{self.low}"
        if self.high > self.low:
            port = f":{self.low}-{self.high}"
        return f"{self.scheme}://{self.host}{port}"

    def matches(self, origin: str) -> bool:
        parts = urlsplit(origin)
        if parts.scheme != self.scheme or (parts.hostname or "").lower() != self.host:
            return False
        if parts.path or parts.query or parts.fragment or "@" in parts.netloc:
            return False
        try:
            port = parts.port
        except ValueError:  # a port that is not a number is not this rule's
            return False
        if self.high == 0:
            return port is None
        return port is not None and self.low <= port <= self.high


# A host name: letters, digits, dots and hyphens. No wildcard.
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")


def _parse(entry: str) -> OriginRule:
    parts = urlsplit(entry)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not _HOST.fullmatch(host):
        raise ValueError(f"DEMO_ALLOWED_ORIGINS: {entry!r} is not an origin (expected scheme://host[:port[-port]])")
    if parts.path or parts.query or parts.fragment or "@" in parts.netloc:
        raise ValueError(f"DEMO_ALLOWED_ORIGINS: {entry!r} is not an origin (no path, query, fragment or userinfo)")
    # The port text is kept as written: urlsplit gives None for a range.
    port_text = _port_text(parts)
    if not port_text:
        return OriginRule(parts.scheme, host, 0, 0)
    low_text, dash, high_text = port_text.partition("-")
    if not dash:
        high_text = low_text
    elif high_text == "":
        raise ValueError(f"DEMO_ALLOWED_ORIGINS: {entry!r} has a port range without an upper end")
    for text in (low_text, high_text):
        if not text.isdigit():
            raise ValueError(f"DEMO_ALLOWED_ORIGINS: {entry!r} has a port that is not a number or a range")
    low, high = int(low_text), int(high_text)
    if not 1 <= low <= high <= 65535:
        raise ValueError(
            f"DEMO_ALLOWED_ORIGINS: {entry!r} has a port range that is empty or outside 1-65535"
        )
    return OriginRule(parts.scheme, host, low, high)


def _port_text(parts) -> str:
    """The port part of the entry as written (``urlsplit().port`` rejects a range)."""
    netloc = parts.netloc
    if ":" not in netloc:
        return ""
    return netloc.rsplit(":", 1)[1]


def parse_allowed_origins(raw: str | None) -> tuple[OriginRule, ...]:
    """Parse ``DEMO_ALLOWED_ORIGINS``; the default list when it is unset."""
    text = DEFAULT_ALLOWED_ORIGINS if raw is None else raw
    rules = []
    for entry in text.split(","):
        entry = entry.strip()
        if entry:
            rules.append(_parse(entry))
    return tuple(rules)


def is_allowed(rules: tuple[OriginRule, ...], origin: str | None) -> bool:
    """True when ``origin`` is on the list. No ``Origin`` header is not an
    allowed origin: the caller decides what a request without one means."""
    if origin is None:
        return False
    return any(rule.matches(origin) for rule in rules)


ALLOWED_RULES: tuple[OriginRule, ...] = parse_allowed_origins(os.getenv("DEMO_ALLOWED_ORIGINS"))


def origin_is_allowed(origin: str | None) -> bool:
    return is_allowed(ALLOWED_RULES, origin)
