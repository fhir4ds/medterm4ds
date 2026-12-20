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
4. version mismatch is a finding, not an error/substitution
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

    def test_invariant_4_version_mismatch_is_finding_not_substitution(
        self, engine: LocalDuckDBEngine
    ) -> None:
        (res,) = enrich_codes(
            [EnrichmentInput(system="ICD10CM", code="E11.9",
                             declared_source_version="2024-ICD-10-CM")],
            engine,
        )
        assert "declared_version_differs" in res.findings
        # the answer is still served against the live release, unchanged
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
