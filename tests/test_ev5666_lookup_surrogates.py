"""QC-01 lookup (v0.0.18 loop): EV5666-2 (MEDIUM) and EV5666-3 (LOW).

A failing regression test per issue, written before its fix. EV5666-2: a
lone UTF-16 surrogate in a code or source was a raw DuckDB binder error on
every lookup path and took the batch with it. EV5666-3: ``terms.lookup(None)``
was an unnamed TypeError. The database is the shipped slim ``lookup.duckdb``
schema.
"""

from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pytest

from medterm4ds.core.config import local_duckdb_config
from medterm4ds.engines.duckdb.engine import LocalDuckDBEngine
from medterm4ds.services.lookup import get_code_infos

sys.path.insert(0, str(Path(__file__).parent))
from slim_lookup_fixture import build_lookup_db  # noqa: E402

S, DM = "SNOMEDCT_US", "44054006"


@pytest.fixture(scope="module")
def db_path(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("ev5666") / "lookup.duckdb"
    build_lookup_db(path)
    return path


def _slim_engine(db_path: Path) -> LocalDuckDBEngine:
    con = duckdb.connect(str(db_path), read_only=True)
    return LocalDuckDBEngine(con, config=local_duckdb_config("low"))


# ---------------------------------------------------------------------------
# EV5666-2 (MEDIUM) — a lone surrogate is a named error and an isolated row
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("ref", "field"),
    [
        ((S, "a\ud800b"), "code"),
        ((S, "a\udcffb"), "code"),
        (("SN\udfff", DM), "source"),
    ],
)
def test_single_lone_surrogate_is_a_named_value_error_ev5666_2(ref, field):
    class EngineNeverReached:
        def get_code_infos(self, codes):  # pragma: no cover - must not run
            raise AssertionError("the engine was reached")

    with pytest.raises(ValueError, match=fr"{field} contains a lone UTF-16 surrogate"):
        get_code_infos([ref], engine=EngineNeverReached())


@pytest.mark.parametrize("mode", ["active_only", "historical", "resolve_current"])
def test_batch_isolates_a_lone_surrogate_code_ev5666_2(db_path, mode):
    engine = _slim_engine(db_path)
    try:
        rows = get_code_infos(
            [(S, DM), (S, "a\ud800b"), ("RXNORM", "6809"), ("SN\udfff", DM)],
            engine=engine,
            resolve_mode=mode,
        )
    finally:
        engine.con.close()
    assert rows[0] is not None and rows[0].name == "Diabetes mellitus type 2 (disorder)"
    assert rows[1] is None
    assert rows[2] is not None and rows[2].code.code == "6809"
    assert rows[3] is None


def test_prepared_primitive_names_a_lone_surrogate_ev5666_2(db_path):
    from medterm4ds.services.prepared_primitives import preferred_atom_lookup

    engine = _slim_engine(db_path)
    try:
        with pytest.raises(ValueError, match="surrogate"):
            preferred_atom_lookup(engine.con, S, [DM, "a\ud800b"])
    finally:
        engine.con.close()


def test_cli_lookup_names_a_lone_surrogate_ev5666_2(db_path, capsys):
    from medterm4ds.apps import cli

    base = ["lookup", "--db", str(db_path), "--format", "json"]
    with pytest.raises(SystemExit) as raised:
        cli.main([*base, "--source", S, "--code", DM, "--source", S, "--code", "a\udcffb"])
    assert "surrogate" in str(raised.value)
    assert "Traceback" not in capsys.readouterr().err
    with pytest.raises(SystemExit) as raised:
        cli.main([*base, "--source", "SN\udfff", "--code", DM])
    assert "surrogate" in str(raised.value)


def test_mcp_lookup_names_a_lone_surrogate_ev5666_2():
    from medterm4ds.apps.mcp import build_code_refs

    with pytest.raises(ValueError, match="code contains a lone UTF-16 surrogate"):
        build_code_refs([DM, "a\ud800b"], [S])
    with pytest.raises(ValueError, match="source contains a lone UTF-16 surrogate"):
        build_code_refs([DM], ["SN\udfff"])


# ---------------------------------------------------------------------------
# EV5666-3 (LOW) — lookup(None) is a named error
# ---------------------------------------------------------------------------

def test_lookup_none_is_a_named_type_error_ev5666_3():
    from medterm4ds.client import _code_refs_from_args

    with pytest.raises(TypeError, match="Pass both source and code"):
        _code_refs_from_args(None, None)
    with pytest.raises(TypeError, match="must be a source string"):
        _code_refs_from_args(None, DM)
