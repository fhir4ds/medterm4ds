"""QC-08 optimize (EV1522 SKEPTIC): lifecycle and optimize-rule regressions.

Every test builds its own synthetic DuckDB or throw-away directory tree; none
touches the operator's cache or database.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import duckdb
import huggingface_hub
import pytest

import medterm4ds.core.staging as staging_mod
import medterm4ds.core.terminology as term
from medterm4ds.core.config import local_duckdb_config
from medterm4ds.core.models import CodeRef
from medterm4ds.core.staging import dead_pid_dirs, recover_parked_dir, sweep_staging
from medterm4ds.engines.duckdb import LocalDuckDBEngine
from medterm4ds.engines.duckdb import prepared as prepared_mod
from medterm4ds.services import search as search_mod
from medterm4ds.services.optimize import optimize_codes

ROWS = [
    ("73211009", "PT", "Diabetes mellitus", "A73211009", "N", "SNOMEDCT_US", "C0011849"),
    ("44054006", "PT", "Type 2 diabetes mellitus", "A44054006", "N", "SNOMEDCT_US", "C0011847"),
    ("E11", "HT", "Type 2 diabetes mellitus", "AE11", "N", "ICD10CM", "C0011847"),
    ("E11.9", "HT", "Type 2 diabetes mellitus with complications", "AE119", "N", "ICD10CM", "C0011847"),
    ("E11.65", "HT", "Type 2 diabetes mellitus with hyperglycemia", "AE1165", "N", "ICD10CM", "C0011847"),
    ("860975", "SCD", "24 HR metformin 500 MG Oral Tablet", "A860975", "N", "RXNORM", "C0978484"),
    ("A10AB01", "PT", "insulin (human)", "AA10AB01", "N", "ATC", "C0000001"),
]
RELS = [
    ("A44054006", "A73211009", "isa", "PAR"),
    ("AE119", "AE11", "isa", "PAR"),
    ("AE1165", "AE11", "isa", "PAR"),
]


def _mkdb(path: Path, *, mrrel: bool = True) -> Path:
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE mrconso (CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR, "
        "SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR)"
    )
    con.executemany("INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)", ROWS)
    if mrrel:
        con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
        con.executemany("INSERT INTO mrrel VALUES (?, ?, ?, ?)", RELS)
    con.close()
    return path


def _engine(db: Path, **overrides):
    con = duckdb.connect(str(db))
    return con, LocalDuckDBEngine(con, config=local_duckdb_config("low", **overrides))


def _temp_tables(con) -> list[str]:
    rows = con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE database_name = 'temp' "
        "AND schema_name = 'main'"
    ).fetchall()
    return sorted(row[0] for row in rows)


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


# -- prepare_mt4ds_schema: the version stamp is a completion marker --------


class TestPreparedSchemaStamp:
    def test_failed_builder_leaves_the_schema_stamped_as_not_current(self, tmp_path, caplog):
        """A builder that fails (or a prepare that is killed) leaves some mt4ds
        tables missing. The manifest used to record the package's version
        BEFORE the builders ran, so the runtime staleness gate reported the
        half-built schema as current."""
        con = duckdb.connect(str(_mkdb(tmp_path / "db.duckdb")))
        try:
            prepared_mod.prepare_mt4ds_schema(con, replace=True)

            def dying_builder(con, *, replace):
                raise RuntimeError("disk full")

            saved = prepared_mod._TABLE_BUILDERS
            prepared_mod._TABLE_BUILDERS = [
                dying_builder if builder is prepared_mod._prepare_walk_edges else builder
                for builder in saved
            ]
            try:
                report = prepared_mod.prepare_mt4ds_schema(con, replace=True)
            finally:
                prepared_mod._TABLE_BUILDERS = saved
            assert report["errors"]
            version = con.execute(
                "SELECT value FROM mt4ds.prepare_manifest WHERE key = 'prepared_schema_version'"
            ).fetchone()[0]
            assert version != prepared_mod.PREPARED_SCHEMA_VERSION
            with caplog.at_level(logging.WARNING):
                engine = LocalDuckDBEngine(con)
                flags = [engine._prepared_schema_version_is_current() for _ in range(2)]
            assert flags == [False, False]
            assert sum("does not match package" in rec.message for rec in caplog.records) == 1

            # A successful rebuild restores the stamp.
            report = prepared_mod.prepare_mt4ds_schema(con, replace=True)
            assert report["errors"] == []
            assert report["prepared_schema_version"] == prepared_mod.PREPARED_SCHEMA_VERSION
            assert LocalDuckDBEngine(con)._prepared_schema_version_is_current() is True
        finally:
            con.close()

    def test_no_replace_does_not_call_tables_of_another_version_current(self, tmp_path):
        """``--no-replace`` keeps every table that exists. Tables built by
        another schema version were then stamped with this package's version,
        so the staleness gate could no longer tell them apart."""
        con = duckdb.connect(str(_mkdb(tmp_path / "db.duckdb")))
        try:
            prepared_mod.prepare_mt4ds_schema(con, replace=True)
            con.execute(
                "UPDATE mt4ds.prepare_manifest SET value = '0.9' "
                "WHERE key = 'prepared_schema_version'"
            )
            report = prepared_mod.prepare_mt4ds_schema(con, replace=False)
            assert report["errors"] == []
            assert report["kept_from_other_version"]
            assert report["prepared_schema_version"] == "0.9"
            stamped = con.execute(
                "SELECT value FROM mt4ds.prepare_manifest WHERE key = 'prepared_schema_version'"
            ).fetchone()[0]
            assert stamped == "0.9"
            assert LocalDuckDBEngine(con)._prepared_schema_version_is_current() is False

            prepared_mod.prepare_mt4ds_schema(con, replace=True)
            stamped = con.execute(
                "SELECT value FROM mt4ds.prepare_manifest WHERE key = 'prepared_schema_version'"
            ).fetchone()[0]
            assert stamped == prepared_mod.PREPARED_SCHEMA_VERSION
            assert LocalDuckDBEngine(con)._prepared_schema_version_is_current() is True
        finally:
            con.close()

    def test_interrupted_no_replace_run_leaves_a_current_schema_current(self, tmp_path):
        """A run that rebuilds nothing must not mark a complete schema as
        being rebuilt: an interrupt in that run disabled every prepared path
        until the operator prepared again."""
        con = duckdb.connect(str(_mkdb(tmp_path / "db.duckdb")))
        try:
            prepared_mod.prepare_mt4ds_schema(con, replace=True)

            def interrupted_builder(con, *, replace):
                raise KeyboardInterrupt

            saved = prepared_mod._TABLE_BUILDERS
            prepared_mod._TABLE_BUILDERS = [
                interrupted_builder if builder is prepared_mod._prepare_walk_edges else builder
                for builder in saved
            ]
            try:
                with pytest.raises(KeyboardInterrupt):
                    prepared_mod.prepare_mt4ds_schema(con, replace=False)
            finally:
                prepared_mod._TABLE_BUILDERS = saved
            stamped = con.execute(
                "SELECT value FROM mt4ds.prepare_manifest WHERE key = 'prepared_schema_version'"
            ).fetchone()[0]
            assert stamped == prepared_mod.PREPARED_SCHEMA_VERSION
            assert LocalDuckDBEngine(con)._prepared_schema_version_is_current() is True
        finally:
            con.close()

    def test_successful_prepare_reports_the_stamped_version(self, tmp_path):
        con = duckdb.connect(str(_mkdb(tmp_path / "db.duckdb")))
        try:
            report = prepared_mod.prepare_mt4ds_schema(con, replace=True)
            assert report["errors"] == []
            stamped = con.execute(
                "SELECT value FROM mt4ds.prepare_manifest WHERE key = 'prepared_schema_version'"
            ).fetchone()[0]
            assert stamped == prepared_mod.PREPARED_SCHEMA_VERSION
            assert report["prepared_schema_version"] == stamped
        finally:
            con.close()


# -- prepare_cache: the temp-table shadow ---------------------------------


class TestPrepareCacheShadow:
    def test_rejects_an_empty_source_list(self, tmp_path):
        con, engine = _engine(_mkdb(tmp_path / "db.duckdb"))
        try:
            with pytest.raises(ValueError, match="at least one source"):
                engine.prepare_cache([])
            assert _temp_tables(con) == []
            assert engine.cache_prepared is False
        finally:
            con.close()

    def test_normalizes_source_names_and_warns_about_absent_ones(self, tmp_path, caplog):
        con, engine = _engine(_mkdb(tmp_path / "db.duckdb"))
        try:
            with caplog.at_level(logging.WARNING):
                engine.prepare_cache(["atc", "NOPE"])
            infos = engine.get_code_infos([CodeRef("ATC", "A10AB01"), CodeRef("RXNORM", "860975")])
            # 'atc' was served through its UMLS abbreviation; a source that is
            # not in the request (RXNORM) is not visible through the shadow.
            assert [bool(info) for info in infos] == [True, False]
            warnings = [rec.message for rec in caplog.records if "NOPE" in rec.message]
            assert len(warnings) == 1
        finally:
            con.close()

    def test_failure_leaves_no_half_shadow(self, tmp_path):
        """The mrrel build failing (here: no mrrel table) used to leave the
        temp mrconso and an EMPTY temp mrrel behind: lookups kept working
        while every hierarchy answer was silently empty, and the retry failed
        with 'mrconso already exists' instead of the real cause."""
        con, engine = _engine(_mkdb(tmp_path / "norel.duckdb", mrrel=False))
        try:
            ref = CodeRef("SNOMEDCT_US", "44054006")
            with pytest.raises(duckdb.CatalogException, match="mrrel"):
                engine.prepare_cache()
            assert _temp_tables(con) == []
            assert engine.cache_prepared is False
            base_tables = sorted(r[0] for r in con.execute("SHOW TABLES").fetchall())
            assert base_tables == ["mrconso"]  # the base table survived the rollback
            # The unprepared connection is honest about the missing table.
            with pytest.raises(duckdb.CatalogException, match="mrrel"):
                engine.get_code_relations([ref], direction="ancestors", max_depth=1)
            # A retry reports the cause again, not 'mrconso already exists'.
            with pytest.raises(duckdb.CatalogException, match="mrrel does not exist"):
                engine.prepare_cache()
            # Once the cause is fixed the same connection prepares normally.
            con.execute("CREATE TABLE mrrel (AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR)")
            con.executemany("INSERT INTO mrrel VALUES (?, ?, ?, ?)", RELS)
            engine.prepare_cache()
            assert _temp_tables(con) == ["mrconso", "mrrel"]
            relations = engine.get_code_relations([ref], direction="ancestors", max_depth=1)
            assert [rel.target.code for rel in relations] == ["73211009"]
        finally:
            con.close()


    def test_a_failure_does_not_drop_a_shadow_another_engine_owns(self, tmp_path):
        """The failure handler dropped the three shadow tables whether or not
        this call had created them: a second engine on a prepared connection
        failed on 'already exists' and took the first engine's shadow away."""
        con, first = _engine(_mkdb(tmp_path / "db.duckdb"))
        try:
            first.prepare_cache(("SNOMEDCT_US",))
            second = LocalDuckDBEngine(con, config=local_duckdb_config("low"))
            with pytest.raises(duckdb.Error):
                second.prepare_cache(("ICD10CM",))
            assert _temp_tables(con) == ["mrconso", "mrrel"]
        finally:
            con.close()

    def test_the_engine_takes_the_default_inventory_from_core(self):
        """The engine imported the service layer for one constant; engines
        sit below services."""
        import inspect

        import medterm4ds.core.normalize as core_normalize
        import medterm4ds.engines.duckdb._mixins._EngineState as engine_state
        import medterm4ds.services.inventory as inventory

        assert core_normalize.DEFAULT_INVENTORY_SOURCES is inventory.DEFAULT_INVENTORY_SOURCES
        assert "medterm4ds.services" not in inspect.getsource(engine_state)


class TestServerSourceSettings:
    @pytest.mark.parametrize(
        "settings_path",
        [
            "medterm4ds.apps.mcp.McpSettings",
            "medterm4ds.apps.api.ApiSettings",
            "medterm4ds.apps.fhir_api.FhirApiSettings",
        ],
    )
    def test_blank_sources_env_means_the_default_inventory(
        self, monkeypatch, tmp_path, settings_path
    ):
        """MEDTERM4DS_SOURCES set but blank (the CI `${VAR:-}` shape) used to
        prepare an EMPTY shadow: a server that answers not-found for everything."""
        import importlib

        module, _, name = settings_path.rpartition(".")
        settings = getattr(importlib.import_module(module), name)
        from medterm4ds.services.inventory import DEFAULT_INVENTORY_SOURCES

        monkeypatch.setenv("MEDTERM4DS_DB", str(tmp_path / "db.duckdb"))
        for raw in ("", " ", " , "):
            monkeypatch.setenv("MEDTERM4DS_SOURCES", raw)
            assert settings.from_env().sources == DEFAULT_INVENTORY_SOURCES

    def test_sources_env_still_parses_a_list(self, monkeypatch, tmp_path):
        from medterm4ds.apps.mcp import McpSettings

        monkeypatch.setenv("MEDTERM4DS_DB", str(tmp_path / "db.duckdb"))
        monkeypatch.setenv("MEDTERM4DS_SOURCES", " rxnorm , atc ")
        assert McpSettings.from_env().sources == ("RXNORM", "ATC")


# -- memory profile honoring ---------------------------------------------


class TestTempDirectoryPragma:
    def test_apostrophe_in_temp_directory_is_honored(self, tmp_path):
        path = tmp_path / "o'brien"
        con, engine = _engine(_mkdb(tmp_path / "db.duckdb"), temp_directory=path)
        try:
            observed = con.execute("SELECT current_setting('temp_directory')").fetchone()[0]
            assert observed == str(path)
        finally:
            con.close()


class TestMemoryLimitValidator:
    @pytest.mark.parametrize("value", ["0", "512", "1.5"])
    def test_value_without_a_unit_is_rejected_here(self, value):
        """DuckDB rejects a bare number ("Unknown unit for memory"); the
        validator accepted it and the error surfaced when the connection
        opened, as a DuckDB parser error instead of the named ValueError."""
        from medterm4ds.core.config import validate_memory_limit

        with pytest.raises(ValueError, match="with a unit"):
            validate_memory_limit(value)

    @pytest.mark.parametrize("value", ["512MB", "4GB", "0.5gb", " 1 GiB ", "1024B"])
    def test_sized_values_pass(self, value):
        from medterm4ds.core.config import validate_memory_limit

        assert validate_memory_limit(value) == value


# -- optimize rules: the relationship argument ---------------------------


class TestOptimizeRelationship:
    @pytest.fixture
    def engine(self, tmp_path):
        con, engine = _engine(_mkdb(tmp_path / "db.duckdb"))
        yield engine
        con.close()

    def test_is_a_is_the_isa_relationship(self, engine):
        codes = [("ICD10CM", "E11.9"), ("ICD10CM", "E11.65")]
        expected = optimize_codes(codes, engine=engine).to_dict()
        assert expected["rules"] == [
            {"include_source": "ICD10CM", "include": "E11", "exclude": []}
        ]
        aliased = optimize_codes(codes, engine=engine, relationship="is-a").to_dict()
        assert aliased["rules"] == expected["rules"]

    def test_relationship_that_matches_nothing_is_rejected(self, engine):
        """'bogus' used to be echoed into the result while silently disabling
        the hierarchy: every code came back as its own rule."""
        with pytest.raises(ValueError, match="bogus"):
            optimize_codes([("ICD10CM", "E11.9")], engine=engine, relationship="bogus")

    def test_relationship_check_names_the_value_when_mrrel_is_missing(self, engine):
        """Without an mrrel table the check itself used to raise DuckDB's
        catalog error; the operator must still hear which value is wrong."""
        engine.con.execute("DROP TABLE mrrel")
        with pytest.raises(ValueError, match="bogus"):
            optimize_codes([("ICD10CM", "E11.9")], engine=engine, relationship="bogus")


class TestOptimizeUnknownCodes:
    def test_unknown_codes_are_kept_and_reported(self, tmp_path, caplog):
        """An input code that is not in the source stays in the result as its
        own rule (the value set must not shrink), but nothing said so: a typo
        or a code with a space around it entered the value set silently."""
        con, engine = _engine(_mkdb(tmp_path / "db.duckdb"))
        try:
            codes = ["E11.9", "ZZZ999", " E11.9 "]
            with caplog.at_level(logging.WARNING):
                result = optimize_codes([("ICD10CM", c) for c in codes], engine=engine)
            assert sorted(rule.include.code for rule in result.rules) == sorted(codes)
            messages = [rec.message for rec in caplog.records if "are not in source" in rec.message]
            assert len(messages) == 1
            assert "2 input code(s)" in messages[0]
            assert "'ZZZ999'" in messages[0] and "' E11.9 '" in messages[0]
        finally:
            con.close()

    def test_known_codes_raise_no_warning(self, tmp_path, caplog):
        con, engine = _engine(_mkdb(tmp_path / "db.duckdb"))
        try:
            with caplog.at_level(logging.WARNING):
                optimize_codes([("ICD10CM", "E11.9"), ("ICD10CM", "E11.65")], engine=engine)
            assert [rec.message for rec in caplog.records if "are not in source" in rec.message] == []
        finally:
            con.close()


    def test_a_source_outside_the_prepared_shadow_is_still_checked_against_the_database(
        self, tmp_path, caplog
    ):
        """prepare_cache shadows mrconso and mrrel with the active atoms of
        its own sources, and every server prepares by default. The optimizer
        read the shadow: a source it does not cover had no codes there, was
        rejected as a source with no codes, had no relationship, and every
        one of its valid codes was reported as not in the source."""
        con, engine = _engine(_mkdb(tmp_path / "db.duckdb"))
        try:
            engine.prepare_cache(("SNOMEDCT_US",))
            assert engine._optimize_source_exists("ICD10CM") is True
            assert engine._relationship_exists("ICD10CM", "PAR") is True
            with caplog.at_level(logging.WARNING):
                optimize_codes([("ICD10CM", "E11.9"), ("ICD10CM", "E11.65")], engine=engine)
            assert [rec.message for rec in caplog.records if "are not in source" in rec.message] == []
        finally:
            con.close()

    def test_a_database_with_only_walk_tables_is_not_an_error(self):
        """The report reads an atom table. A database that carries only the
        prepared walk edges (no mrconso, no mt4ds.atoms) made the report
        raise DuckDB's catalog error; there is nothing to check against."""
        con = duckdb.connect(":memory:")
        try:
            con.execute("CREATE SCHEMA mt4ds")
            con.execute(
                "CREATE TABLE mt4ds.walk_edges (source VARCHAR, from_code VARCHAR, from_aui VARCHAR, "
                "from_cui VARCHAR, from_tty VARCHAR, to_code VARCHAR, to_aui VARCHAR, to_cui VARCHAR, "
                "to_tty VARCHAR, relationship VARCHAR, direction VARCHAR, edge_source VARCHAR)"
            )
            con.execute(
                "INSERT INTO mt4ds.walk_edges VALUES "
                "('ICD10CM', 'E11.9', 'a1', 'c1', 'PT', 'E11', 'a0', 'c0', 'PT', 'isa', 'parent', 'x'), "
                "('ICD10CM', 'E11.65', 'a2', 'c2', 'PT', 'E11', 'a0', 'c0', 'PT', 'isa', 'parent', 'x')"
            )
            engine = LocalDuckDBEngine(con)
            result = optimize_codes(
                [CodeRef("ICD10CM", "E11.9"), CodeRef("ICD10CM", "E11.65")], engine=engine
            )
            assert [rule.include.code for rule in result.rules] == ["E11"]
        finally:
            con.close()


# -- staging directories and parked units --------------------------------


class TestStaging:
    def test_dead_pid_dirs_match_by_prefix_and_decimal_pid_only(self, tmp_path):
        live = os.getpid()
        dead = _dead_pid()
        for name in (f".tmp-x-{dead}", f".tmp-x-{live}", ".tmp-x-abc", ".tmp-x-0",
                     f".tmp-x-{dead}a", ".tmp-y-1", f".tmp-x-{dead}.bak"):
            (tmp_path / name).mkdir()
        (tmp_path / f".tmp-x-{dead + 1}").write_text("a file, not a directory")
        assert sorted(p.name for p in dead_pid_dirs(tmp_path, ".tmp-x-")) == [f".tmp-x-{dead}"]
        swept = sweep_staging(tmp_path, ".tmp-x-")
        assert [p.name for p in swept] == [f".tmp-x-{dead}"]
        assert not (tmp_path / f".tmp-x-{dead}").exists()
        assert (tmp_path / f".tmp-x-{live}").exists()

    def test_dead_pid_dirs_do_not_glob_the_unit_name(self, tmp_path):
        dead = _dead_pid()
        (tmp_path / "unit[1]").mkdir()
        (tmp_path / f".tmp-unit[1]-{dead}").mkdir()
        assert [p.name for p in dead_pid_dirs(tmp_path, ".tmp-unit[1]-")] == [
            f".tmp-unit[1]-{dead}"
        ]

    def test_numbers_no_process_could_own_are_left_alone(self, tmp_path):
        """A decimal suffix is not always a pid: one past the range the kernel
        can hand out made os.kill raise OverflowError, and a very long one
        made int() raise ValueError, out of every sweep and recovery."""
        for name in (".stale-x-2147483653", ".stale-x-999999999999"):
            (tmp_path / name).mkdir()
        assert dead_pid_dirs(tmp_path, ".stale-x-") == []
        assert sweep_staging(tmp_path, ".stale-x-") == []
        base = tmp_path / "x"
        assert recover_parked_dir(base) is False
        assert (tmp_path / ".stale-x-2147483653").is_dir()

    def test_recovery_puts_the_unit_back_behind_an_incomplete_remnant(self, tmp_path):
        """A unit whose removal was interrupted is not a unit: a complete
        parked copy must not stay parked behind it."""
        dead = _dead_pid()
        base = tmp_path / "rel"
        base.mkdir()
        (base / "part.bin").write_bytes(b"half of a file")
        parked = self._parked(tmp_path, "rel", dead)
        (parked / "a.bin").write_bytes(b"complete")
        assert recover_parked_dir(base) is True
        assert (base / "manifest.json").is_file()
        assert (base / "a.bin").read_bytes() == b"complete"
        assert not (base / "part.bin").exists()
        assert not parked.exists()

    def test_recovery_survives_a_reader_that_put_the_unit_back_first(self, tmp_path, monkeypatch):
        """Two processes may recover the same parked unit: the second one
        finds it gone between listing and reading its mtime."""
        dead = _dead_pid()
        base = tmp_path / "rel"
        self._parked(tmp_path, "rel", dead)
        real_stat = Path.stat
        listed = []

        def listing_then_gone(directory, name_prefix):
            paths = dead_pid_dirs(directory, name_prefix)
            listed.append(paths)
            return paths

        def racing_stat(self, *args, **kwargs):
            # After the leftovers were listed, the other process renamed them.
            if listed and self.name.startswith(".stale-"):
                raise FileNotFoundError(2, "No such file or directory", str(self))
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(staging_mod, "dead_pid_dirs", listing_then_gone)
        monkeypatch.setattr(Path, "stat", racing_stat)
        assert recover_parked_dir(base) is False

    def _parked(self, parent: Path, release: str, pid: int, *, complete: bool = True) -> Path:
        path = parent / f".stale-{release}-{pid}"
        path.mkdir(parents=True)
        if complete:
            (path / "manifest.json").write_text("{}")
        return path

    def test_recovery_does_not_glob_the_release_name(self, tmp_path):
        dead = _dead_pid()
        self._parked(tmp_path, "rel[1]", dead)
        assert term.recover_interrupted_refresh(tmp_path / "rel[1]") is True
        assert (tmp_path / "rel[1]" / "manifest.json").is_file()

    def test_superseded_leftovers_are_removed_once_a_release_is_present(self, tmp_path):
        dead = _dead_pid()
        base = tmp_path / "2026.11.14.2"
        base.mkdir()
        (base / "manifest.json").write_text("{}")
        self._parked(tmp_path, base.name, dead)
        live = self._parked(tmp_path, base.name, os.getpid())
        incomplete = self._parked(tmp_path, base.name, _dead_pid(), complete=False)
        assert term.recover_interrupted_refresh(base) is False
        assert base.exists() and live.exists()
        assert not (tmp_path / f".stale-{base.name}-{dead}").exists()
        assert not incomplete.exists()

    def test_recovery_puts_back_the_newest_complete_leftover(self, tmp_path):
        release = "2026.11.14.2"
        base = tmp_path / release
        older = self._parked(tmp_path, release, 900_001)      # lower pid, older unit
        newest = self._parked(tmp_path, release, 900_009)
        now = time.time()
        os.utime(older, (now - 5000, now - 5000))
        os.utime(newest, (now - 50, now - 50))
        (tmp_path / f".tmp-{release}-900009").mkdir()
        assert term.recover_interrupted_refresh(base) is True
        # The unit that came back is the newer one and the rest is gone.
        assert abs(base.stat().st_mtime - (now - 50)) < 1
        assert not older.exists()
        assert sorted(p.name for p in tmp_path.iterdir()) == [release]

    def test_a_running_refresh_is_left_alone(self, tmp_path):
        release = "2026.11.14.2"
        base = tmp_path / release
        live = self._parked(tmp_path, release, os.getpid())
        assert term.recover_interrupted_refresh(base) is False
        assert live.exists() and not base.exists()

    def test_split_download_failure_removes_its_staging_dir(self, tmp_path, monkeypatch):
        def failing_download(**kwargs):
            assert Path(kwargs["local_dir"]).is_dir()  # the staging dir exists by now
            raise RuntimeError("network down")

        monkeypatch.setattr(huggingface_hub, "snapshot_download", failing_download)
        split_root = tmp_path / "split"
        split_root.mkdir()
        dead = _dead_pid()
        stale_staging = tmp_path / f".tmp-models-{dead}"
        stale_staging.mkdir()
        with pytest.raises(RuntimeError, match="network down"):
            search_mod._hf_download_atomic(
                ["models/esp_x/*"], target_root=split_root, family="models",
                revision="main", unit_subpath="esp_x",
            )
        assert sorted(p.name for p in tmp_path.iterdir()) == ["split"]

    def test_a_swap_that_cannot_land_puts_the_previous_unit_back(self, tmp_path, monkeypatch):
        """The previous unit was deleted before the staged one was renamed
        into its place. When that rename failed (or the process was killed
        in between) neither unit was left."""
        from medterm4ds.core.artifact_manifest import atomic_rename_dir

        root = tmp_path / "cache"
        (root / "canonical").mkdir(parents=True)
        (root / "canonical" / "manifest.json").write_text('{"unit": "previous"}')
        staged = tmp_path / ".tmp-canonical-1" / "canonical"
        staged.mkdir(parents=True)
        (staged / "manifest.json").write_text('{"unit": "staged"}')
        real_rename = Path.rename

        def failing_rename(self, target):
            if self == staged:
                raise OSError("disk error: the staged unit cannot land")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", failing_rename)
        with pytest.raises(OSError, match="cannot land"):
            atomic_rename_dir(staged, root / "canonical")
        assert (root / "canonical" / "manifest.json").read_text() == '{"unit": "previous"}'
        assert sorted(p.name for p in root.iterdir()) == ["canonical"]

    def test_a_unit_a_killed_swap_parked_is_put_back_before_the_next_download(
        self, tmp_path, monkeypatch
    ):
        """A process killed between parking the previous unit and landing
        the new one left no unit in its place and a dead-pid ``.stale-``
        directory beside it; the next download swept its own staging
        directory and downloaded everything again."""
        import huggingface_hub

        root = tmp_path / "cache"
        dead = _dead_pid()
        # What the killed swap left: the previous unit parked, its place empty.
        parked = root / f".stale-canonical-{dead}"
        parked.mkdir(parents=True)
        (parked / "manifest.json").write_text('{"unit": "previous"}')
        (root / f".tmp-canonical-{dead}").mkdir()

        def failing_snapshot(**kwargs):
            raise RuntimeError("no network")

        monkeypatch.setattr(huggingface_hub, "snapshot_download", failing_snapshot)
        with pytest.raises(RuntimeError, match="no network"):
            search_mod._hf_download_atomic(
                ["canonical/*"], target_root=root, family="canonical", revision="r"
            )
        assert (root / "canonical" / "manifest.json").read_text() == '{"unit": "previous"}'
        assert sorted(p.name for p in root.iterdir()) == ["canonical"]

    def test_terminology_download_sweeps_dead_pid_staging_dirs(self, tmp_path, monkeypatch):
        def failing_download(**kwargs):
            raise RuntimeError("network down")

        monkeypatch.setattr(huggingface_hub, "snapshot_download", failing_download)
        monkeypatch.delenv("MEDTERM4DS_TERMINOLOGY_DIR", raising=False)
        monkeypatch.setenv("MEDTERM4DS_TERMINOLOGY_RELEASE", "2099.01.01.9")
        root = tmp_path / "cache"
        parent = root / "terminology" / "2099.01.01.9"
        parent.parent.mkdir(parents=True)
        dead = _dead_pid()
        (parent.parent / f".tmp-2099.01.01.9-{dead}").mkdir()
        with pytest.raises(RuntimeError, match="network down"):
            term.download(root)
        assert sorted(p.name for p in parent.parent.iterdir()) == []
