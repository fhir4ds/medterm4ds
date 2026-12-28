"""AMUX-315 terminology enrichment — contract + service tests (design §7–§8).

Runs against the slim ``lookup.duckdb`` fixture (three-table schema, no
``mt4ds``) via the real ``LocalDuckDBEngine`` — mock-free per the suite
convention. Variant databases are derived from the fixture by adding
rows (ambiguous NDC, suppressed atom, second same-CUI SNOMED atom) so
every outcome class of the contract is exercised.

Design invariants verified here (FEATURE_TERMINOLOGY_ENRICHMENT.md §7):
1. release + contract_version on every result
2. ambiguous is never automatic
3. source codings preserved (input echoed per occurrence)
4. a declared version is recorded, never substituted and never compared
   across id kinds (no finding)
5. repeat runs idempotent
6. automatic enrichment carries provenance
7. the service performs no SQL of its own (AST source audit)
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import duckdb
import pytest
from slim_lookup_fixture import build_lookup_db

from medterm4ds.core.enrichment_contract import (
    ENRICHMENT_CONTRACT_VERSION,
    ENRICHMENT_OUTCOMES,
    EnrichmentInput,
    EnrichmentResult,
    enrichment_contract_json_schema,
)
from medterm4ds.engines.duckdb.engine import LocalDuckDBEngine
from medterm4ds.services.enrichment import (
    DEFAULT_CATALOGUE,
    MODE_AUTOMATIC,
    MODE_CANDIDATES_ONLY,
    CatalogueEntry,
    EnrichmentPolicy,
    enrich_codes,
)

RELEASE = "2026.12.9.1"  # core.terminology default when env is clean


@pytest.fixture(autouse=True)
def _clean_release_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEDTERM4DS_TERMINOLOGY_RELEASE", raising=False)


def _engine(db: Path) -> LocalDuckDBEngine:
    return LocalDuckDBEngine(duckdb.connect(str(db), read_only=True))


@pytest.fixture()
def engine(tmp_path: Path) -> LocalDuckDBEngine:
    return _engine(build_lookup_db(tmp_path / "lookup.duckdb"))


def _add_rows(db: Path, table: str, rows: list[tuple]) -> None:
    con = duckdb.connect(str(db))
    try:
        con.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(rows[0]))})", rows)
    finally:
        con.close()


class TestContractModels:
    def test_input_rejects_empty_and_uri_free_fields(self) -> None:
        with pytest.raises(ValueError):
            EnrichmentInput(system=" ", code="E11.9")
        with pytest.raises(ValueError):
            EnrichmentInput(system="ICD10CM", code="")
        with pytest.raises(ValueError):
            EnrichmentInput(system="ICD10CM", code="E11.9", service_date="2026/01/02")

    def test_result_rejects_unknown_outcome_and_missing_release(self) -> None:
        inp = EnrichmentInput(system="ICD10CM", code="E11.9")
        with pytest.raises(ValueError):
            EnrichmentResult(input=inp, outcome="definitely-enriched", lookup=None,
                             canonical_display=None, terminology_release=RELEASE)
        with pytest.raises(ValueError):
            EnrichmentResult(input=inp, outcome="candidate", lookup=None,
                             canonical_display=None, terminology_release="")

    def test_round_trip(self, engine: LocalDuckDBEngine) -> None:
        (res,) = enrich_codes(
            [EnrichmentInput(system="ICD10CM", code="E11.9",
                             declared_source_version="old")],
            engine,
        )
        restored = EnrichmentResult.from_dict(res.to_dict())
        assert restored == res
        assert restored.contract_version == ENRICHMENT_CONTRACT_VERSION

    def test_invalid_result_round_trips(self, engine: LocalDuckDBEngine) -> None:
        # CR5-003: a malformed coding yields input=None ("input": null on
        # the wire). The loader dereferenced it unconditionally, so a
        # consumer could not round-trip any batch holding one.
        (res,) = enrich_codes([{"system": "ICD10CM", "code": " "}], engine)
        assert res.input is None and res.outcome == "invalid_code"
        wire = res.to_dict()
        assert wire["input"] is None
        assert EnrichmentResult.from_dict(wire) == res

    def test_every_finding_code_is_one_the_service_can_emit(self) -> None:
        # CR5-012: FINDING_TARGETS_TRUNCATED was defined and never
        # produced (the automatic cap downgrades to `candidate`), so a
        # consumer waiting on it would wait forever. The contract exports
        # exactly the codes the service raises.
        from medterm4ds.core import enrichment_contract as contract

        exported = {
            name: value for name, value in vars(contract).items()
            if name.startswith("FINDING_")
        }
        assert sorted(exported.values()) == [
            "code_replaced", "no_mapping_targets", "release_label_mismatch",
        ]

    def test_schema_declares_every_outcome_and_required_fields(self) -> None:
        schema = enrichment_contract_json_schema()
        assert set(schema["required"]) == {
            "input", "outcome", "lookup", "canonical_display", "targets",
            "terminology_release", "contract_version", "findings",
        }
        assert set(schema["properties"]["outcome"]["enum"]) == set(ENRICHMENT_OUTCOMES)


class TestOutcomes:
    def test_ndc_to_rxnorm_auto_with_provenance(self, engine: LocalDuckDBEngine) -> None:
        (res,) = enrich_codes([EnrichmentInput(system="NDC", code="00093726710")], engine)
        assert res.outcome == "auto_enriched"
        (t,) = res.targets
        assert (t.source, t.code, t.relationship) == ("RXNORM", "6809", "equivalent")
        assert t.fhir_equivalence == "equivalent"
        assert t.system_uri == "http://www.nlm.nih.gov/research/umls/rxnorm"
        assert t.provenance  # invariant 6

    def test_icd10cm_to_snomed_same_cui_auto(self, engine: LocalDuckDBEngine) -> None:
        (res,) = enrich_codes([EnrichmentInput(system="ICD10CM", code="E11.9")], engine)
        assert res.outcome == "auto_enriched"
        (t,) = res.targets
        assert (t.source, t.code) == ("SNOMEDCT_US", "44054006")
        assert t.provenance  # invariant 6

    def test_fhir_uri_system_accepted(self, engine: LocalDuckDBEngine) -> None:
        (res,) = enrich_codes(
            [EnrichmentInput(system="http://hl7.org/fhir/sid/icd-10-cm", code="E11.9")],
            engine,
        )
        assert res.outcome == "auto_enriched"

    def test_validation_only_source_is_validated_not_recoded(
        self, engine: LocalDuckDBEngine
    ) -> None:
        (res,) = enrich_codes([EnrichmentInput(system="RXNORM", code="860977")], engine)
        assert res.outcome == "validated"
        assert res.targets == ()
        assert res.canonical_display is not None

    def test_unknown_code_is_unresolved_with_finding(
        self, engine: LocalDuckDBEngine
    ) -> None:
        (res,) = enrich_codes([EnrichmentInput(system="ICD10CM", code="ZZZ99")], engine)
        assert res.outcome == "unresolved"
        assert "no_mapping_targets" in res.findings
        assert res.lookup is None

    def test_unknown_system_uri_is_invalid_code(self, engine: LocalDuckDBEngine) -> None:
        (res,) = enrich_codes(
            [EnrichmentInput(system="http://example.org/nope", code="X")], engine
        )
        assert res.outcome == "invalid_code"

    def test_multiple_same_cui_targets_downgrade_to_candidate(
        self, tmp_path: Path
    ) -> None:
        db = build_lookup_db(tmp_path / "multi.duckdb")
        _add_rows(
            db,
            "mrconso",
            [("44054007", "PT", "Diabetes mellitus type 2 (other)", "A44054007",
              "N", "SNOMEDCT_US", "C0014674")],
        )
        (res,) = enrich_codes([EnrichmentInput(system="ICD10CM", code="E11.9")], _engine(db))
        assert res.outcome == "candidate"
        assert {t.code for t in res.targets} == {"44054006", "44054007"}

    def test_candidates_only_mode_never_automatic(self, engine: LocalDuckDBEngine) -> None:
        policy = EnrichmentPolicy(
            catalogue=(
                CatalogueEntry(
                    source="ICD10CM", target="SNOMEDCT_US",
                    mode=MODE_CANDIDATES_ONLY,
                ),
            )
        )
        (res,) = enrich_codes(
            [EnrichmentInput(system="ICD10CM", code="E11.9")], engine, policy=policy
        )
        assert res.outcome == "candidate"
        assert res.targets  # the proposal is still there, for review

    def test_ambiguous_ndc_is_never_automatic(self, tmp_path: Path) -> None:
        # invariant 2: one NDC on two RxNorm codes -> ambiguous, no target.
        db = build_lookup_db(tmp_path / "amb.duckdb")
        _add_rows(
            db,
            "mrconso",
            [("999999", "SCD", "Ambiguous drug", "A999999", "N", "RXNORM", "C999999")],
        )
        _add_rows(
            db,
            "mrsat",
            [("6809", "RXNORM", "NDC", "00000000000"),
             ("999999", "RXNORM", "NDC", "00000000000")],
        )
        (res,) = enrich_codes(
            [EnrichmentInput(system="NDC", code="00000000000")], _engine(db)
        )
        assert res.outcome == "ambiguous"
        assert res.targets == ()

    def test_suppressed_atom_reports_inactive(self, tmp_path: Path) -> None:
        db = build_lookup_db(tmp_path / "supp.duckdb")
        con = duckdb.connect(str(db))
        try:
            con.execute(
                "INSERT INTO mrconso VALUES ('777', 'PT', 'Retired concept', 'A777',"
                " 'O', 'ICD10CM', 'C777')"
            )
        finally:
            con.close()
        (res,) = enrich_codes([EnrichmentInput(system="ICD10CM", code="777")], _engine(db))
        assert res.outcome == "inactive"
        assert res.lookup is not None and res.lookup["suppress"] == "O"

    def test_replaced_code_reports_inactive_not_validated(self, tmp_path: Path) -> None:
        # CR-001 regression: an obsolete code WITH a current replacement
        # (mrrel RELA replaced_by) must not fall through to 'validated'
        # with the obsolete display.
        db = build_lookup_db(tmp_path / "repl.duckdb")
        con = duckdb.connect(str(db))
        try:
            con.execute(
                "INSERT INTO mrconso VALUES"
                " ('777', 'PT', 'Retired concept', 'A777', 'O', 'ICD10CM', 'C777'),"
                " ('778', 'PT', 'Current concept', 'A778', 'N', 'ICD10CM', 'C777')"
            )
            con.execute(
                "INSERT INTO mrrel VALUES ('A777', 'A778', 'replaced_by', 'RB')"
            )
        finally:
            con.close()
        (res,) = enrich_codes([EnrichmentInput(system="ICD10CM", code="777")], _engine(db))
        assert res.outcome == "inactive"
        assert "code_replaced" in res.findings
        assert res.outcome != "validated"


class TestInvariants:
    def test_invariant_1_release_and_contract_version_everywhere(
        self, engine: LocalDuckDBEngine
    ) -> None:
        inputs = [
            EnrichmentInput(system="NDC", code="00093726710"),
            EnrichmentInput(system="ICD10CM", code="E11.9"),
            EnrichmentInput(system="ICD10CM", code="ZZZ99"),
            EnrichmentInput(system="http://example.org/nope", code="X"),
            EnrichmentInput(system="RXNORM", code="860977"),
        ]
        results = enrich_codes(inputs, engine)
        assert {r.outcome for r in results} <= set(ENRICHMENT_OUTCOMES)
        for r in results:
            assert r.terminology_release == RELEASE
            assert r.contract_version == ENRICHMENT_CONTRACT_VERSION
            # structural shape of the schema's required fields
            d = r.to_dict()
            for field_ in enrichment_contract_json_schema()["required"]:
                assert field_ in d

    def test_invariant_3_source_coding_preserved_per_occurrence(
        self, engine: LocalDuckDBEngine
    ) -> None:
        # duplicate tuple with different service_date/context: each
        # occurrence echoes ITS OWN input; clinical fields are shared.
        a, b = enrich_codes(
            [
                EnrichmentInput(system="NDC", code="00093726710",
                                service_date="2026-01-01", context="pharmacy"),
                EnrichmentInput(system="NDC", code="00093726710",
                                service_date="2026-06-01"),
            ],
            engine,
        )
        assert a.input.service_date == "2026-01-01"
        assert a.input.context == "pharmacy"
        assert b.input.service_date == "2026-06-01"
        assert b.input.context is None
        assert a.targets == b.targets
        assert a.outcome == b.outcome == "auto_enriched"

    def test_invariant_4_declared_version_is_recorded_not_compared(
        self, engine: LocalDuckDBEngine
    ) -> None:
        # CR5-004: the declaration is a CODE-SYSTEM version; the release
        # stamp is a terminology release. The service compared the two,
        # so every real declaration raised `declared_version_differs` — a
        # finding that could never be absent. The declaration rides on
        # the result; the answer is served against the live release.
        for declared in ("2024-ICD-10-CM", "2025", RELEASE):
            (res,) = enrich_codes(
                [EnrichmentInput(system="ICD10CM", code="E11.9",
                                 declared_source_version=declared)],
                engine,
            )
            assert res.findings == ()
            assert res.input.declared_source_version == declared
            assert res.terminology_release == RELEASE
            assert res.outcome == "auto_enriched"

    def test_invariant_5_repeat_run_idempotent(self, engine: LocalDuckDBEngine) -> None:
        inputs = [
            EnrichmentInput(system="NDC", code="00093726710"),
            EnrichmentInput(system="ICD10CM", code="E11.9"),
            EnrichmentInput(system="SNOMEDCT_US", code="44054006"),
        ]
        first = enrich_codes(inputs, engine)
        second = enrich_codes(inputs, engine)
        assert [r.to_dict() for r in first] == [r.to_dict() for r in second]

    def test_invariant_7_service_performs_no_sql(self) -> None:
        spec = importlib.util.find_spec("medterm4ds.services.enrichment")
        source = Path(spec.origin).read_text()
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in {
                "execute", "executemany", "sql", "query"
            }:
                assert not isinstance(node.value, ast.Name) or node.value.id not in {
                    "con", "engine", "connection"
                }, f"raw SQL access: {ast.dump(node)}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "duckdb_connect"


class TestPublicApi:
    """CR5-007: the contract and the service are reachable from the package."""

    NAMES = (
        "enrich_codes", "EnrichmentPolicy", "EnrichmentInput", "EnrichmentResult",
        "EnrichmentTarget", "CatalogueEntry", "DEFAULT_CATALOGUE",
        "ENRICHMENT_CONTRACT_VERSION", "enrichment_contract_json_schema",
    )

    def test_exported_from_services_and_top_level(self) -> None:
        import medterm4ds
        from medterm4ds import services

        for name in self.NAMES:
            assert name in services.__all__, name
            assert getattr(services, name) is not None
            assert name in medterm4ds.__all__, name
            assert getattr(medterm4ds, name) is getattr(services, name)
        assert len(medterm4ds.__all__) == len(set(medterm4ds.__all__))
        assert len(services.__all__) == len(set(services.__all__))

    def test_readme_example_runs_on_the_public_path(
        self, engine: LocalDuckDBEngine
    ) -> None:
        import medterm4ds as mt

        results = mt.enrich_codes(
            [
                {"system": "NDC", "code": "00093726710"},
                {"system": "http://hl7.org/fhir/sid/icd-10-cm", "code": "E11.9"},
                {"system": "ICD10CM", "code": " "},           # malformed
            ],
            engine,
        )
        assert [r.outcome for r in results] == [
            "auto_enriched", "auto_enriched", "invalid_code",
        ]
        assert [(t.source, t.code) for t in results[0].targets] == [("RXNORM", "6809")]
        assert [(t.source, t.code) for t in results[1].targets] == [
            ("SNOMEDCT_US", "44054006"),
        ]
        assert results[2].invalid_reason
        wire = [r.to_dict() for r in results]
        assert [mt.EnrichmentResult.from_dict(d) for d in wire] == results


class TestPolicy:
    def test_default_catalogue_is_v0_shape(self) -> None:
        mapping = {(e.source, e.target): e.mode for e in DEFAULT_CATALOGUE}
        assert mapping[("NDC", "RXNORM")] == MODE_AUTOMATIC
        assert mapping[("ICD10CM", "SNOMEDCT_US")] == MODE_AUTOMATIC
        for src in ("ICD10CM", "ICD10PCS", "CPT", "HCPCS", "NDC",
                    "SNOMEDCT_US", "RXNORM"):
            assert mapping[(src, None)] is not None  # validation-only present

    def test_digest_stable_and_sensitive(self) -> None:
        base = EnrichmentPolicy()
        assert base.digest() == EnrichmentPolicy().digest()
        changed = EnrichmentPolicy(
            catalogue=(CatalogueEntry(source="ICD10CM", target="SNOMEDCT_US",
                                      mode=MODE_CANDIDATES_ONLY),)
        )
        assert changed.digest() != base.digest()

    def test_result_carries_policy_digest(self, engine: LocalDuckDBEngine) -> None:
        policy = EnrichmentPolicy()
        (res,) = enrich_codes(
            [EnrichmentInput(system="ICD10CM", code="E11.9")], engine, policy=policy
        )
        assert res.policy_digest == policy.digest()

    def test_policy_validation(self) -> None:
        with pytest.raises(ValueError):
            EnrichmentPolicy(automatic_max_targets=0)
        with pytest.raises(ValueError):
            EnrichmentPolicy(catalogue=())
        with pytest.raises(ValueError):
            CatalogueEntry(source="ICD10CM", target="SNOMEDCT_US", mode="maybe")


class TestBatchSemantics:
    def test_empty_batch(self, engine: LocalDuckDBEngine) -> None:
        assert enrich_codes([], engine) == []

    def test_one_bad_input_does_not_break_the_batch(
        self, engine: LocalDuckDBEngine
    ) -> None:
        results = enrich_codes(
            [
                EnrichmentInput(system="ICD10CM", code="E11.9"),
                EnrichmentInput(system="http://example.org/nope", code="X"),
                EnrichmentInput(system="SNOMEDCT_US", code="44054006"),
            ],
            engine,
        )
        assert [r.outcome for r in results] == [
            "auto_enriched", "invalid_code", "validated",
        ]

    def test_dict_inputs_accepted(self, engine: LocalDuckDBEngine) -> None:
        (res,) = enrich_codes(
            [{"system": "ICD10CM", "code": "E11.9"}], engine
        )
        assert res.outcome == "auto_enriched"


class TestReviewMT35R01:
    """Repeated / versioned inputs must not change the clinical outcome."""

    def test_repeated_identical_inputs_match_single_run(self, engine) -> None:
        single = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)[0]
        a, b = enrich_codes(
            [{"system": "ICD10CM", "code": "E11.9"}] * 2, engine
        )
        for r in (a, b):
            assert r.outcome == single.outcome == "auto_enriched"
            assert r.targets == single.targets
            assert len(r.targets) == 1  # not duplicated by repetition

    def test_distinct_declared_versions_share_clinical_answer(self, engine) -> None:
        single = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)[0]
        a, b = enrich_codes(
            [
                {"system": "ICD10CM", "code": "E11.9",
                 "declared_source_version": "2024"},
                {"system": "ICD10CM", "code": "E11.9",
                 "declared_source_version": "2025"},
            ],
            engine,
        )
        for r in (a, b):
            assert r.outcome == single.outcome == "auto_enriched"
            assert r.targets == single.targets and len(r.targets) == 1
            assert r.findings == single.findings == ()
        assert a.input.declared_source_version == "2024"
        assert b.input.declared_source_version == "2025"

    def test_repeated_ndc_inputs_stay_automatic(self, engine) -> None:
        results = enrich_codes(
            [{"system": "NDC", "code": "00093726710"}] * 3, engine
        )
        assert all(r.outcome == "auto_enriched" for r in results)
        assert all(len(r.targets) == 1 for r in results)

    def test_mixed_batch_repeats_and_aliases(self, engine) -> None:
        single = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)[0]
        results = enrich_codes(
            [
                {"system": "http://hl7.org/fhir/sid/icd-10-cm", "code": "E11.9"},
                {"system": "ICD10CM", "code": "ZZZ99"},
                {"system": "ICD10CM", "code": "E11.9"},
            ],
            engine,
        )
        assert results[0].outcome == results[2].outcome == single.outcome
        assert results[0].targets == results[2].targets == single.targets
        assert results[1].outcome == "unresolved"


class TestReviewMT35R02:
    """One malformed coding must never abort the batch."""

    def test_whitespace_code_is_isolated(self, engine) -> None:
        results = enrich_codes(
            [
                {"system": "ICD10CM", "code": "E11.9"},
                {"system": "ICD10CM", "code": " "},
            ],
            engine,
        )
        assert results[0].outcome == "auto_enriched"
        assert results[1].outcome == "invalid_code"
        assert results[1].input is None
        assert results[1].invalid_reason

    def test_missing_and_malformed_fields_isolated(self, engine) -> None:
        results = enrich_codes(
            [
                {"code": "E11.9"},                      # missing system
                {"system": "ICD10CM"},                  # missing code
                {"system": "ICD10CM", "code": 5},       # wrong type
                "not-a-dict",                           # wrong container
                {"system": "ICD10CM", "code": "E11.9"},  # valid neighbor
            ],
            engine,
        )
        assert [r.outcome for r in results[:4]] == ["invalid_code"] * 4
        assert all(r.invalid_reason for r in results[:4])
        assert results[4].outcome == "auto_enriched"

    def test_bad_service_date_isolated(self, engine) -> None:
        results = enrich_codes(
            [
                {"system": "ICD10CM", "code": "E11.9",
                 "service_date": "2026/01/02"},
                {"system": "ICD10CM", "code": "E11.9"},
            ],
            engine,
        )
        assert results[0].outcome == "invalid_code"
        assert results[1].outcome == "auto_enriched"


class TestReviewMT35R03:
    """Release stamp provenance: verified against the engine manifest.

    The seam is ``prepared.read_release_manifest`` (one manifest row).
    ``test_prepared_schema.py`` covers that the stamp is written.
    """

    READER = "medterm4ds.engines.duckdb.prepared.read_release_manifest"

    def _patch_manifest(
        self, monkeypatch: pytest.MonkeyPatch, value: dict, calls: list | None = None
    ) -> None:
        def fake_read(con):
            if calls is not None:
                calls.append(1)
            return dict(value)

        monkeypatch.setattr(self.READER, fake_read)

    def test_slim_db_stamp_is_unverified(self, engine) -> None:
        # No mt4ds schema at all: the real reader answers None, and
        # nothing heavier than one manifest lookup runs.
        (res,) = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)
        assert res.release_verification == "unverified"
        assert engine._enrichment_release_manifest == {
            "terminology_release": None, "umls_release": None,
        }

    def test_umls_release_alone_is_reported_never_compared(
        self, engine, monkeypatch
    ) -> None:
        # CR5-006: 2026AB is a UMLS release, not a terminology release.
        # Comparing it with the label answered manifest_mismatch (plus the
        # release_label_mismatch finding) on every production row.
        self._patch_manifest(
            monkeypatch, {"terminology_release": None, "umls_release": "2026AB"}
        )
        (res,) = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)
        assert res.release_verification == "unverified"
        assert res.findings == ()

    def test_manifest_match_and_mismatch(self, engine, monkeypatch) -> None:
        self._patch_manifest(
            monkeypatch,
            {"terminology_release": RELEASE, "umls_release": "2026AB"},
        )
        (res,) = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)
        assert res.release_verification == "manifest_verified"
        assert "release_label_mismatch" not in res.findings

        # clear the per-engine manifest memo to observe a new manifest
        del engine._enrichment_release_manifest
        self._patch_manifest(
            monkeypatch,
            {"terminology_release": "2026.11.14.2", "umls_release": "2026AB"},
        )
        (res2,) = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)
        assert res2.release_verification == "manifest_mismatch"
        assert "release_label_mismatch" in res2.findings

    def test_probe_failure_is_unverified_and_not_memoized(
        self, engine, monkeypatch, caplog
    ) -> None:
        # CR5-005: a transient duckdb.Error is logged, answers unverified
        # for THAT call, and is retried on the next one — it used to be
        # memoized for the engine's life.
        import logging as _logging

        calls: list = []

        def flaky(con):
            calls.append(1)
            if len(calls) == 1:
                raise duckdb.ConnectionException("probe failure")
            return {"terminology_release": RELEASE, "umls_release": None}

        monkeypatch.setattr(self.READER, flaky)
        with caplog.at_level(_logging.WARNING):
            (first,) = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)
            (second,) = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)
        assert first.release_verification == "unverified"
        assert first.outcome == "auto_enriched"  # identity probe never blocks
        assert second.release_verification == "manifest_verified"
        assert len(calls) == 2
        assert "manifest identity probe failed" in caplog.text

    def test_probe_programming_error_propagates(self, engine, monkeypatch) -> None:
        # CR5-005: only duckdb.Error is an operational probe failure; a
        # bug in the reader must not be swallowed as "unverified".
        def bug(con):
            raise TypeError("programming bug")

        monkeypatch.setattr(self.READER, bug)
        with pytest.raises(TypeError, match="programming bug"):
            enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)
        assert not hasattr(engine, "_enrichment_release_manifest")

    def test_probe_does_not_run_the_schema_verification(
        self, engine, monkeypatch
    ) -> None:
        # CR5-005: verify_mt4ds_schema COUNT(*)s every source table; the
        # first enrich_codes call must not pay for it.
        def heavy(con):
            raise AssertionError("schema verification ran for a release stamp")

        monkeypatch.setattr(
            "medterm4ds.engines.duckdb.prepared.verify_mt4ds_schema", heavy
        )
        (res,) = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)
        assert res.release_verification == "unverified"

    def test_manifest_probe_memoized_per_engine(self, engine, monkeypatch) -> None:
        # RR-1: the manifest identity is probed once per engine, not per
        # enrich_codes call (label stays live, manifest does not).
        calls: list = []
        self._patch_manifest(
            monkeypatch, {"terminology_release": RELEASE, "umls_release": None},
            calls,
        )
        for _ in range(3):
            enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)
        assert len(calls) == 1

    def test_engine_without_connection_is_clean_unverified(
        self, monkeypatch, caplog
    ) -> None:
        # RR-2: remote-style engines (no .con) answer unverified without
        # warning spam.
        import logging as _logging

        from medterm4ds.services.schema_reporting import terminology_snapshot

        class _Remoteish:
            pass

        with caplog.at_level(_logging.WARNING):
            snap = terminology_snapshot(_Remoteish())  # type: ignore[arg-type]
        assert snap["verification"] == "unverified"
        assert snap["manifest_release"] is None
        assert not [r for r in caplog.records if r.levelno >= _logging.WARNING]

    def test_mismatch_finding_also_on_invalid_results(
        self, engine, monkeypatch
    ) -> None:
        # RR-3: invalid_code results carry the snapshot mismatch finding too.
        self._patch_manifest(monkeypatch, {"terminology_release": "other-release"})
        (res,) = enrich_codes(
            [{"system": "ICD10CM", "code": " "}], engine
        )
        assert res.outcome == "invalid_code"
        assert "release_label_mismatch" in res.findings

    def test_env_label_change_visible_in_stamp(self, engine, monkeypatch) -> None:
        monkeypatch.setenv("MEDTERM4DS_TERMINOLOGY_RELEASE", "fake-A")
        (a,) = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)
        monkeypatch.setenv("MEDTERM4DS_TERMINOLOGY_RELEASE", "fake-B")
        (b,) = enrich_codes([{"system": "ICD10CM", "code": "E11.9"}], engine)
        assert a.terminology_release == "fake-A"
        assert b.terminology_release == "fake-B"
        # both unverified against a slim DB: the label alone is not evidence
        assert a.release_verification == b.release_verification == "unverified"


class TestReviewF123R06PolicyParser:
    """Strict policy parsing: misspelled safety knobs must be rejected."""

    def test_misspelled_field_rejected(self) -> None:
        with pytest.raises(ValueError, match="unknown policy fields"):
            EnrichmentPolicy.from_dict({"automatic_max_target": 0})

    def test_non_dict_rejected(self) -> None:
        with pytest.raises(TypeError):
            EnrichmentPolicy.from_dict("automatic")

    def test_bad_resolve_mode_rejected(self) -> None:
        with pytest.raises(ValueError, match="resolve_mode"):
            EnrichmentPolicy.from_dict({"resolve_mode": "yolo"})

    def test_bad_cap_rejected(self) -> None:
        with pytest.raises(ValueError, match="automatic_max_targets"):
            EnrichmentPolicy.from_dict({"automatic_max_targets": 0})

    def test_catalogue_entry_unknown_field_rejected(self) -> None:
        with pytest.raises(ValueError, match="unknown catalogue entry fields"):
            EnrichmentPolicy.from_dict(
                {"catalogue": [{"source": "ICD10CM", "targets": "SNOMEDCT_US"}]}
            )

    def test_duplicate_catalogue_pair_rejected(self) -> None:
        with pytest.raises(ValueError, match="duplicate catalogue entry"):
            EnrichmentPolicy.from_dict(
                {
                    "catalogue": [
                        {"source": "ICD10CM", "target": "SNOMEDCT_US"},
                        {"source": "ICD10CM", "target": "SNOMEDCT_US",
                         "mode": "candidates_only"},
                    ]
                }
            )

    def test_empty_relationship_set_rejected(self) -> None:
        with pytest.raises(ValueError, match="automatic_relationships"):
            EnrichmentPolicy.from_dict(
                {
                    "catalogue": [
                        {"source": "ICD10CM", "target": "SNOMEDCT_US",
                         "automatic_relationships": []}
                    ]
                }
            )

    def test_non_string_relationship_elements_rejected(self) -> None:
        # RR-4: [1, 2] must not silently never-match.
        with pytest.raises(TypeError, match="non-empty"):
            EnrichmentPolicy.from_dict(
                {
                    "catalogue": [
                        {"source": "ICD10CM", "target": "SNOMEDCT_US",
                         "automatic_relationships": [1, 2]}
                    ]
                }
            )

    def test_round_trip_valid_policy(self) -> None:
        policy = EnrichmentPolicy.from_dict(
            {"catalogue": [{"source": "ICD10CM", "target": "SNOMEDCT_US"}]}
        )
        assert policy.catalogue[0].mode == "automatic"
        assert policy.digest()
