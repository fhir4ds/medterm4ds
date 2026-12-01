"""``HF_TOKEN=""`` must mean "no token", never an empty bearer header.

huggingface_hub builds ``Authorization: Bearer <token>`` from whatever it is
handed. Every hub call site in medterm4ds used to pass ``os.getenv("HF_TOKEN")``
raw, so an exported-but-empty ``HF_TOKEN`` produced ``Authorization: Bearer ``
(trailing space). The requests-based hub (0.x) sent it and the request went
through anonymously; the httpx-based hub (1.x, the line transformers 5
requires) rejects it with ``LocalProtocolError: Illegal header value`` on
EVERY request, so a fresh install could not provision its models
(2026-11-28: ``$search`` answered 503 on a consumer stack with hub 1.27.0).

These tests pin the fix at both ends: what the hub would put on the wire for
an empty token, and what each call site hands the hub.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import medterm4ds
from medterm4ds.core import artifact_cache, terminology
from medterm4ds.core.env import env_str
from medterm4ds.services import associations, athena_snapshot, search

_DOWNLOAD_SITES = {
    "search._hf_download": (search, "_hf_download"),
    "search._hf_download_atomic": (search, "_hf_download_atomic"),
    "artifact_cache.cache_refresh": (artifact_cache, "cache_refresh"),
    "terminology.download": (terminology, "download"),
    "associations.download": (associations, "download"),
    "athena_snapshot.download": (athena_snapshot, "download"),
}


def _site_kwargs(site: str, tmp_path: Path) -> dict:
    match site:
        case "search._hf_download":
            return {"allow_patterns": ["lexical/*"]}
        case "search._hf_download_atomic":
            return {
                "allow_patterns": ["lexical/*"],
                "target_root": tmp_path,
                "family": "lexical",
                "revision": "2026.11.14.2",
            }
        case "artifact_cache.cache_refresh":
            return {"revision": "2026.11.14.2"}
        case _:
            return {"cache_root": tmp_path}


class _HubReached(Exception):
    """Stops a download function at the hub call, before any file work.

    A plain ``Exception`` on purpose: it is what a real hub error looks
    like to the function under test, so the function's own failure handling
    (``cache_refresh`` restoring a release it moved aside) runs unchanged.
    Bypassing that handling with a ``BaseException`` once left the shared
    dev cache without its active terminology release.
    """


@pytest.fixture(autouse=True)
def _no_real_cache(monkeypatch, tmp_path):
    """Keep everything these functions derive from the home directory, or
    from the terminology cache root, inside the test's own directory."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setattr(search, "_terminology_root", lambda: tmp_path / "terminology")


def _capture_snapshot_token(monkeypatch) -> list:
    seen = []

    def spy(**kwargs):
        seen.append(kwargs["token"])
        raise _HubReached

    monkeypatch.setattr("huggingface_hub.snapshot_download", spy)
    return seen


def test_empty_env_token_is_no_token(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "")
    assert env_str("HF_TOKEN") is None
    monkeypatch.setenv("HF_TOKEN", "hf_abc")
    assert env_str("HF_TOKEN") == "hf_abc"


def test_hub_builds_an_illegal_bearer_header_from_an_empty_token():
    """The root of the failure: ``""`` is a token to the hub, not an absence."""
    from huggingface_hub.utils import build_hf_headers

    assert build_hf_headers(token="")["authorization"] == "Bearer "


def test_empty_env_token_builds_no_bearer_header(monkeypatch):
    from huggingface_hub.utils import build_hf_headers

    monkeypatch.setenv("HF_TOKEN", "")
    headers = build_hf_headers(token=env_str("HF_TOKEN"))
    assert "authorization" not in {key.lower() for key in headers}


@pytest.mark.parametrize("site", sorted(_DOWNLOAD_SITES))
def test_download_sites_hand_the_hub_no_token_for_empty_env(monkeypatch, tmp_path, site):
    monkeypatch.setenv("HF_TOKEN", "")
    seen = _capture_snapshot_token(monkeypatch)
    module, function = _DOWNLOAD_SITES[site]
    with pytest.raises(_HubReached):
        getattr(module, function)(**_site_kwargs(site, tmp_path))
    assert seen == [None]


def test_athena_download_keeps_an_explicit_token(monkeypatch, tmp_path):
    monkeypatch.setenv("HF_TOKEN", "")
    seen = _capture_snapshot_token(monkeypatch)
    with pytest.raises(_HubReached):
        athena_snapshot.download(tmp_path, token="hf_explicit")
    assert seen == ["hf_explicit"]


def test_athena_download_treats_an_explicit_blank_token_as_no_token(monkeypatch, tmp_path):
    """The explicit ``token`` argument follows the same rule as the env
    variable: blank means "no token", never a malformed bearer header."""
    monkeypatch.delenv("HF_TOKEN", raising=False)
    seen = _capture_snapshot_token(monkeypatch)
    with pytest.raises(_HubReached):
        athena_snapshot.download(tmp_path, token="   ")
    assert seen == [None]


class _SpyApi:
    """Stands in for ``huggingface_hub.HfApi`` and records its token."""

    tokens: list = []

    def __init__(self, token=None, **_):
        _SpyApi.tokens.append(token)

    def list_repo_files(self, *_args, **_kwargs):
        return ["data/2026.11.14.2/manifest.json"]

    def list_repo_refs(self, *_args, **_kwargs):
        return SimpleNamespace(tags=[], branches=[])


def test_search_resolves_the_latest_revision_with_no_token_for_empty_env(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "")
    monkeypatch.setattr("huggingface_hub.HfApi", _SpyApi)
    _SpyApi.tokens = []
    assert search._remote_latest_data_revision() == "2026.11.14.2"
    assert _SpyApi.tokens == [None]


def test_cache_list_remote_uses_no_token_for_empty_env(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "")
    monkeypatch.setattr("huggingface_hub.HfApi", _SpyApi)
    _SpyApi.tokens = []
    assert set(artifact_cache.cache_list_remote()) == {
        "repo_id",
        "active_revision",
        "tags",
        "branches",
    }
    assert _SpyApi.tokens == [None]


_RAW_HF_TOKEN_READ = re.compile(
    r"""(?:getenv|environ\.get|environ\[)\(\s*["']HF_TOKEN["']"""
)


def test_no_module_reads_hf_token_outside_the_env_helpers():
    """One definition of "is the token set": ``core.env``.

    A raw ``os.getenv("HF_TOKEN")`` anywhere else reintroduces the
    empty-string token.
    """
    package = Path(medterm4ds.__file__).parent
    offenders = sorted(
        str(path.relative_to(package))
        for path in package.rglob("*.py")
        if path.name != "env.py" and _RAW_HF_TOKEN_READ.search(path.read_text())
    )
    assert offenders == []
