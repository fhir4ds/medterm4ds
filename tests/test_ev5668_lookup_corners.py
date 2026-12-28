"""QC-01 lookup (v0.0.18 loop): EV5668 (EXPLORER).

A failing regression test per issue, written before its fix.
"""

from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pytest

import medterm4ds as mt
from medterm4ds import CodeRef
from medterm4ds.core.config import local_duckdb_config
from medterm4ds.engines.duckdb.engine import LocalDuckDBEngine

pytest.importorskip("fastapi")
from starlette.testclient import TestClient  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent))
from slim_lookup_fixture import build_lookup_db  # noqa: E402

S, DM = "SNOMEDCT_US", "44054006"
# An obsolete RxNorm brand: every atom suppressed, TTY BN.
OBSOLETE = ("128793", "BN", "Vicodin", "A10351185", "O", "RXNORM", "C0483514")
# One RxNorm code with a brand synonym (PSN) and a semantic clinical drug (SBD): the
# prepared lookup ranks SBD first; the generic TTY order put PSN first.
TWO_ATOM_CODE = "1483726"
ATC_ATOMS = [
    (TWO_ATOM_CODE, "PSN", "Elixsure Cough DM 7.5 MG/ML Oral Solution", "A1484", "N", "RXNORM", "C1"),
    (TWO_ATOM_CODE, "SBD", "dextromethorphan hydrobromide 7.5 MG/ML Oral Solution", "A1483", "N", "RXNORM", "C1"),
]


def _db(tmp_path: Path, *, with_obsolete: bool, with_two_atoms: bool = False) -> Path:
    path = tmp_path / "umls.duckdb"
    build_lookup_db(path)
    con = duckdb.connect(str(path))
    if with_obsolete:
        con.execute("INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)", OBSOLETE)
    if with_two_atoms:
        con.executemany("INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)", ATC_ATOMS)
    con.close()
    return path


# ---------------------------------------------------------------------------
# EV5668-1 (MEDIUM) — the historical TTY over the REST wire
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def rest(tmp_path_factory):
    from medterm4ds.apps.api import ApiSettings, create_app

    db_path = _db(tmp_path_factory.mktemp("ev5668"), with_obsolete=True)
    settings = ApiSettings(db_path=db_path, sources=("RXNORM", "SNOMEDCT_US"), prepare_cache=False)
    with TestClient(create_app(settings)) as client:
        yield client


def test_resolve_rows_carry_the_atom_ttys_ev5668_1(rest):
    row = rest.post(
        "/resolve",
        json={"codes": [{"source": "RXNORM", "code": "128793"}], "resolve_mode": "historical"},
    ).json()["results"][0]
    assert row["status"] == "historical"
    assert row["input_tty"] == "BN"
    assert "resolved_tty" in row


def test_remote_facade_keeps_the_historical_tty_ev5668_1(tmp_path):
    from medterm4ds.apps.api import ApiSettings, create_app

    db_path = _db(tmp_path, with_obsolete=True)
    settings = ApiSettings(db_path=db_path, sources=("RXNORM",), prepare_cache=False)
    with TestClient(create_app(settings)) as client:
        remote = mt.connect_remote(
            "http://rest.invalid", transport=lambda path, payload: client.post(path, json=payload).json(),
        )
        over_wire = remote.lookup("RXNORM", "128793", resolve_mode="historical")
        over_wire_resolve = remote.resolve("RXNORM", "128793", resolve_mode="historical")
    local = mt.connect(db_path)
    try:
        here = local.lookup("RXNORM", "128793", resolve_mode="historical")
    finally:
        local.close()
    assert over_wire.tty == here.tty == "BN"
    assert over_wire_resolve.input_tty == "BN"


def test_remote_parser_reads_the_ttys_ev5668_1():
    from medterm4ds.engines.api.engine import RemoteApiEngine

    row = {
        "source": "RXNORM", "code": "128793", "status": "historical", "match_type": "historical",
        "input_display": "Vicodin", "input_tty": "BN", "resolved_tty": None,
    }
    engine = RemoteApiEngine("http://rest.invalid", transport=lambda path, payload: {"results": [row]})
    resolution = engine.resolve_codes([CodeRef("RXNORM", "128793")])[0]
    assert resolution.input_tty == "BN"
    assert resolution.resolved_tty is None


def test_to_dict_is_unchanged_ev5668_1():
    from medterm4ds import CodeResolution

    record = CodeResolution(
        input=CodeRef("RXNORM", "128793"), resolved=None, status="historical",
        match_type="historical", input_tty="BN",
    )
    # The two fields stay internal to the hand-off on every other surface.
    assert "input_tty" not in record.to_dict()


# ---------------------------------------------------------------------------
# EV5668-2 (LOW) — code-ttys lists the lookup's atom first
# ---------------------------------------------------------------------------

def _engine(path: Path, *, prepared_atoms: bool) -> LocalDuckDBEngine:
    con = duckdb.connect(str(path), read_only=not prepared_atoms)
    if prepared_atoms:
        con.execute(
            """
            CREATE SCHEMA mt4ds;
            CREATE TABLE mt4ds.atoms AS
            SELECT CODE AS code, SAB AS source, AUI AS aui, CUI AS cui, upper(TTY) AS tty,
                   STR AS name, SUPPRESS AS suppress,
                   CASE WHEN SUPPRESS = 'N' THEN true ELSE false END AS is_active
            FROM mrconso
            """
        )
    return LocalDuckDBEngine(con, config=local_duckdb_config("low"))


@pytest.mark.parametrize("prepared_atoms", [False, True])
def test_code_ttys_first_atom_is_the_lookup_atom_ev5668_2(tmp_path, prepared_atoms):
    engine = _engine(_db(tmp_path, with_obsolete=False, with_two_atoms=True), prepared_atoms=prepared_atoms)
    try:
        info = engine.get_code_infos([CodeRef("RXNORM", TWO_ATOM_CODE)])[0]
        rows = engine.get_code_ttys([CodeRef("RXNORM", TWO_ATOM_CODE)])
    finally:
        engine.con.close()
    assert info is not None and info.tty == "SBD"
    assert [row.tty for row in rows] == ["SBD", "PSN"]
    assert rows[0].aui == info.aui


# ---------------------------------------------------------------------------
# EV5668-3 (LOW) — a closed facade is a named error
# ---------------------------------------------------------------------------

def test_lookup_on_a_closed_facade_is_named_ev5668_3(tmp_path):
    terms = mt.connect(_db(tmp_path, with_obsolete=False))
    assert terms.lookup(S, DM) is not None
    terms.close()
    terms.close()  # idempotent
    with pytest.raises(RuntimeError, match="closed"):
        terms.lookup(S, DM)
    with pytest.raises(RuntimeError, match="closed"):
        terms.lookup_df(S, DM)
    with pytest.raises(RuntimeError, match="closed"):
        terms.resolve(S, DM)


# ---------------------------------------------------------------------------
# CR6-004 — the closed-facade check does not depend on ``__wrapped__``
# ---------------------------------------------------------------------------

def test_close_stays_idempotent_without_wrapped_cr6004(tmp_path, monkeypatch):
    """The check exempted close by ``__wrapped__`` identity; a decorator that
    does not set it made close() itself raise "closed"."""
    wrapped = mt.Terminology.close.__wrapped__
    monkeypatch.delattr(mt.Terminology.close, "__wrapped__")
    try:
        terms = mt.connect(_db(tmp_path, with_obsolete=False))
        terms.close()
        terms.close()  # harmless
        with pytest.raises(RuntimeError, match="closed"):
            terms.lookup(S, DM)
    finally:
        mt.Terminology.close.__wrapped__ = wrapped
