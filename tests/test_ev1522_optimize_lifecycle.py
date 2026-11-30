"""QC-08 optimize (EV1522 SKEPTIC): lifecycle and optimize-rule regressions.

Every test builds its own synthetic DuckDB or throw-away directory tree; none
touches the operator's cache or database.
"""

from __future__ import annotations

import logging
from pathlib import Path

import duckdb
import pytest

from medterm4ds.core.config import local_duckdb_config
from medterm4ds.core.models import CodeRef
from medterm4ds.engines.duckdb import LocalDuckDBEngine
from medterm4ds.engines.duckdb import prepared as prepared_mod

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
