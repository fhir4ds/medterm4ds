"""The terminology demo Space matches origins on its allow-list exactly, so a
suite on ``http://localhost:5176`` was refused although ``5177`` was allowed.
``DEMO_ALLOWED_ORIGINS`` now also takes a port range, ``host:5170-5179``.

``origin_allowlist.py`` is loaded by path (it is a Space module, not part of
the package).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy" / "hf-spaces" / "terminology-demo"

# The sdist ships tests/ but not deploy/: nothing to load there.
if not (DEPLOY / "origin_allowlist.py").is_file():
    pytest.skip("deploy/hf-spaces/terminology-demo/origin_allowlist.py not present (sdist)",
                allow_module_level=True)


def _load():
    spec = importlib.util.spec_from_file_location("origin_allowlist", DEPLOY / "origin_allowlist.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through the module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def allowlist():
    return _load()


RAW = ",".join([
    "https://terminology.fhir4ds.com",
    "http://localhost:3000",           # exact
    "http://127.0.0.1:5170-5179",      # range
    "https://fhir4ds.github.io",       # no port
])


def test_an_exact_entry_matches_only_that_port(allowlist):
    rules = allowlist.parse_allowed_origins(RAW)
    assert allowlist.is_allowed(rules, "http://localhost:3000")
    assert not allowlist.is_allowed(rules, "http://localhost:3001")
    assert not allowlist.is_allowed(rules, "http://127.0.0.1:3000")


def test_a_range_matches_both_ends_and_refuses_outside(allowlist):
    rules = allowlist.parse_allowed_origins(RAW)
    for port in (5170, 5174, 5179):
        assert allowlist.is_allowed(rules, f"http://127.0.0.1:{port}")
    for port in (5169, 5180):
        assert not allowlist.is_allowed(rules, f"http://127.0.0.1:{port}")
    # the host is part of the rule
    assert not allowlist.is_allowed(rules, "http://localhost:5174")


def test_an_entry_without_a_port_and_the_scheme(allowlist):
    rules = allowlist.parse_allowed_origins(RAW)
    assert allowlist.is_allowed(rules, "https://fhir4ds.github.io")
    assert not allowlist.is_allowed(rules, "http://fhir4ds.github.io")
    assert allowlist.is_allowed(rules, "https://terminology.fhir4ds.com")


def test_the_default_list_covers_the_test_port_ranges(allowlist):
    rules = allowlist.parse_allowed_origins(None)
    for host in ("http://localhost", "http://127.0.0.1"):
        for port in (3009, 5176, 5199, 5296):
            assert allowlist.is_allowed(rules, f"{host}:{port}")
    assert allowlist.is_allowed(rules, "https://fhir4ds.com")
    assert not allowlist.is_allowed(rules, "http://localhost:5200")


@pytest.mark.parametrize("entry", [
    "http://localhost:5179-5170",   # reversed
    "http://localhost:0-10",        # port 0
    "http://localhost:5170-70000",  # above 65535
    "http://localhost:51x0-5179",   # not a number
    "http://localhost:5170-",       # open end
    "http://localhost:5170-5179-5190",
    "localhost:5170-5179",          # no scheme
    "ftp://localhost:3000",         # scheme that is not an origin for http
    "http://localhost:3000/path",   # an origin has no path
    "http://user:pw@localhost:3000",
    "http://localhost:3000?x=1",
    "*", "https://*:3000",
])
def test_a_malformed_entry_is_refused_at_startup(allowlist, entry):
    with pytest.raises(ValueError, match="DEMO_ALLOWED_ORIGINS"):
        allowlist.parse_allowed_origins(f"https://fhir4ds.com,{entry}")


def test_blank_entries_are_ignored(allowlist):
    rules = allowlist.parse_allowed_origins("https://fhir4ds.com, , https://www.fhir4ds.com,")
    assert len(rules) == 2


def test_rules_show_ranges_as_ranges(allowlist):
    rules = allowlist.parse_allowed_origins(RAW)
    assert [rule.text for rule in rules] == [
        "https://terminology.fhir4ds.com",
        "http://localhost:3000",
        "http://127.0.0.1:5170-5179",
        "https://fhir4ds.github.io",
    ]


def test_no_origin_header_is_not_decided_here(allowlist):
    rules = allowlist.parse_allowed_origins(RAW)
    assert allowlist.is_allowed(rules, None) is False


# -- the wrapper uses the rule list, not a literal membership test -----------------

def test_the_wrapper_matches_origins_through_the_rules():
    source = (DEPLOY / "demo_app.py").read_text()
    assert "origin not in ALLOWED_ORIGINS" not in source
    assert "origin in ALLOWED_ORIGINS" not in source
    assert source.count("origin_is_allowed(") >= 3
