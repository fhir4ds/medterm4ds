"""The OMOP code -> concept_id map answers exactly like the athena ``$translate``.

The map is the Parquet file the terminology demo Space serves (one row per
FHIR system and code: ``source_system_uri, source_code, concept_id``) and
the operation is the same answer one code at a time. Both read one shared
selection, so a row of the file is what ``$translate`` returns for that
code. The vocabulary table behind both carries a canonical FHIR system URI
for every vocabulary the release has that FHIR names.
"""

from __future__ import annotations

import duckdb
import pytest

pytest.importorskip("medterm4ds.services.athena")

from medterm4ds.engines.fhir import canonical_system_uri, fhir_uri_to_system  # noqa: E402
from medterm4ds.services.athena import (  # noqa: E402
    ATHENA_VOCAB_TO_FHIR,
    CONCEPT_MAP_VOCABULARIES,
    NATIVE_IDENTITY_VOCABS,
    build_concept_map,
    build_concept_map_parquet,
    concept_map_metadata,
    concept_map_row_count,
    concept_map_system_counts,
    ingest_athena,
    iter_thin_concept_map_rows,
    translate_athena_concept,
)

CVX = "http://hl7.org/fhir/sid/cvx"
CPT = "http://www.ama-assn.org/go/cpt"
ICD9 = "http://hl7.org/fhir/sid/icd-9-cm"
ICD10 = "http://hl7.org/fhir/sid/icd-10"
HCPCS = "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets"
NDC = "http://hl7.org/fhir/sid/ndc"
RXNORM = "http://www.nlm.nih.gov/research/umls/rxnorm"
SNOMED = "http://snomed.info/sct"

# concept_id, name, domain, vocabulary, class, standard, code, invalid_reason
ROWS = [
    (141, "Influenza, seasonal, injectable", "Drug", "CVX", "CVX", "S", "141", ""),
    (201606, "Diabetes mellitus without complication", "Condition", "ICD9CM", "3-dig nonbill code", "S", "250.00", ""),
    (45550358, "Cholera due to Vibrio cholerae", "Condition", "ICD10", "ICD10 code", "S", "A00.0", ""),
    (200492, "Venous catheterization", "Procedure", "ICD9Proc", "CPT4", "S", "38.93", ""),
    # one code carried by both ICD-9 vocabularies: the standard concept wins
    (7000001, "Shared, standard", "Procedure", "ICD9Proc", "CPT4", "S", "SHARED-1", ""),
    (7000002, "Shared, non-standard", "Condition", "ICD9CM", "3-dig nonbill code", None, "SHARED-1", ""),
    # one code twice in one vocabulary, both non-standard: the lower id wins
    (8000002, "Duplicate, higher id", "Procedure", "ICD9Proc", "CPT4", None, "DUP-9", ""),
    (8000001, "Duplicate, lower id", "Procedure", "ICD9Proc", "CPT4", None, "DUP-9", ""),
    (40163924, "24 HR metformin 500 MG Oral Tablet", "Drug", "NDC", "11-digit NDC", None, "00093-7180-98", ""),
    (40163925, "Annual wellness visit", "Procedure", "HCPCS", "HCPCS", "S", "G0438", ""),
    (201826, "Type 2 diabetes mellitus", "Condition", "SNOMED", "Clinical Finding", "S", "44054006", ""),
    (21060909, "Metformin", "Drug", "RxNorm", "Ingredient", "S", "6809", ""),
    (3000001, "A non-standard source code", "Drug", "RxNorm Extension", "NDC", None, "RXE-1", ""),
    (4000001, "Type Concept", "Type Concept", "Type Concept", "Type Concept", "S", "TC-1", ""),
]
VOCABS = ("SNOMED", "RxNorm", "RxNorm Extension", "CVX", "ICD9CM", "ICD9Proc", "ICD10", "NDC", "HCPCS")
HEADER = (
    "concept_id\tconcept_name\tdomain_id\tvocabulary_id\t"
    "concept_class_id\tstandard_concept\tconcept_code\t"
    "valid_start_date\tvalid_end_date\tinvalid_reason\n"
)


def _mini_dir(tmp_path):
    d = tmp_path / "athena-mini"
    d.mkdir()
    lines = [HEADER.rstrip("\n")]
    for cid, name, domain, vocab, klass, std, code, invalid in ROWS:
        std_cell = std if std is not None else ""
        lines.append(
            f"{cid}\t{name}\t{domain}\t{vocab}\t{klass}\t{std_cell}\t{code}\t19700101\t20991231\t{invalid}"
        )
    (d / "CONCEPT.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (d / "CONCEPT_ANCESTOR.csv").write_text(
        "ancestor_concept_id\tdescendant_concept_id\tmin_levels_of_separation\tmax_levels_of_separation\n"
        "141\t141\t0\t0\n",
        encoding="utf-8",
    )
    (d / "CONCEPT_RELATIONSHIP.csv").write_text(
        "concept_id_1\tconcept_id_2\trelationship_id\tvalid_start_date\tvalid_end_date\tinvalid_reason\n"
        "141\t141\tSelf\t19700101\t20991231\t\n",
        encoding="utf-8",
    )
    (d / "VOCABULARY.csv").write_text(
        "vocabulary_id\tvocabulary_name\tvocabulary_reference\tvocabulary_version\tvocabulary_concept_id\n"
        + "".join(f"{v}\t{v}\thttp://example.org\t{v}-v1\t1\n" for v in sorted(set(VOCABS) | {"Type Concept"})),
        encoding="utf-8",
    )
    return d


@pytest.fixture(scope="module")
def ingested(tmp_path_factory):
    db = tmp_path_factory.mktemp("athena-map") / "athena.duckdb"
    con = duckdb.connect(str(db))
    ingest_athena(con, str(_mini_dir(tmp_path_factory.mktemp("csv"))), vocabularies=VOCABS, accept_licenses=True)
    yield con
    con.close()


def _target_code(body: dict) -> str | None:
    for param in body.get("parameter", []):
        if param.get("name") == "match":
            for part in param.get("part", []):
                if part.get("name") == "concept":
                    return str(part["valueCoding"]["code"])
    return None


class TestVocabularyTable:
    """Every vocabulary the release carries that FHIR names has its canonical system URI."""

    @pytest.mark.parametrize(
        "vocab,uri",
        [
            ("CVX", CVX),
            ("ICD9CM", ICD9),
            ("ICD9Proc", ICD9),
            ("ICD10", ICD10),
            ("NDC", NDC),
            ("HCPCS", HCPCS),
        ],
    )
    def test_uri(self, vocab, uri):
        assert ATHENA_VOCAB_TO_FHIR[vocab] == uri

    def test_hcpcs_is_the_uri_the_translate_looks_up(self):
        """$translate canonicalizes the client's system first; the table must hold that spelling."""
        oid = "urn:oid:2.16.840.1.113883.6.14"
        assert canonical_system_uri(oid) == ATHENA_VOCAB_TO_FHIR["HCPCS"]
        assert fhir_uri_to_system(oid) == "HCPCS"

    def test_ndc_is_a_default_vocabulary(self):
        from medterm4ds.services.athena import DEFAULT_VOCABULARIES

        assert "NDC" in DEFAULT_VOCABULARIES
        assert "NDC" in NATIVE_IDENTITY_VOCABS

    def test_new_vocabularies_have_a_licence_note(self):
        from medterm4ds.services.athena import LICENSE_FAMILIES

        for vocab in ("CVX", "ICD9CM", "ICD9Proc", "ICD10"):
            assert "UNKNOWN" not in LICENSE_FAMILIES[vocab]

    def test_map_vocabularies(self):
        vocabs = [v for v, _ in CONCEPT_MAP_VOCABULARIES]
        assert "RxNorm Extension" not in vocabs
        assert {"CVX", "ICD9CM", "ICD9Proc", "ICD10", "NDC", "HCPCS"} <= set(vocabs)
        # one FHIR system for the two ICD-9 vocabularies, one for RxNorm
        shared = {uri for _, uri in CONCEPT_MAP_VOCABULARIES}
        assert len(shared) == len(CONCEPT_MAP_VOCABULARIES) - 1
        assert ICD9 in shared and RXNORM in shared


class TestTranslateSelection:
    def test_standard_concept_first_across_the_icd9_vocabularies(self, ingested):
        row = translate_athena_concept(ingested, ICD9, "SHARED-1")
        assert row[0] == 7000001 and row[4] == "ICD9Proc"

    def test_lowest_concept_id_when_no_standard_concept(self, ingested):
        row = translate_athena_concept(ingested, ICD9, "DUP-9")
        assert row[0] == 8000001

    def test_unknown_code_is_none(self, ingested):
        assert translate_athena_concept(ingested, CVX, "no-such-code") is None

    def test_system_without_vocabulary_is_refused(self, ingested):
        with pytest.raises(ValueError, match="no Athena vocabulary correspondence"):
            translate_athena_concept(ingested, "http://example.org/unknown", "141")

    def test_rxnorm_extension_codes_do_not_answer_from_rxnorm(self, ingested):
        assert translate_athena_concept(ingested, RXNORM, "RXE-1") is None
        assert translate_athena_concept(ingested, RXNORM, "6809")[0] == 21060909

    # EV5633-3: a non-string code typed the DuckDB comparison and raised a
    # ConversionException quoting an unrelated row's code.
    @pytest.mark.parametrize("bad_code", [44054006, ["44054006"], ("44054006",), None])
    def test_non_string_code_is_a_type_error(self, ingested, bad_code):
        with pytest.raises(TypeError, match="code must be a string"):
            translate_athena_concept(ingested, SNOMED, bad_code)

    def test_string_codes_are_looked_up_as_before(self, ingested):
        assert translate_athena_concept(ingested, SNOMED, "44054006")[0] == 201826


class TestEv5634_1Icd9ProcIdentity:
    """ICD-9 Procedure is a native-identity vocabulary (the release carries
    it as standard): its non-standard rows answer equal, like ICD10PCS."""

    @pytest.mark.parametrize(
        "resource",
        [
            # each builder, reduced to the (code, equivalence) rows of ICD-9
            lambda con: [
                (e["code"], e["target"][0]["equivalence"])
                for g in build_concept_map(con)["group"] if g["source"] == ICD9
                for e in g["element"]
            ],
            lambda con: [
                (e["code"], e["target"][0]["equivalence"])
                for r in iter_thin_concept_map_rows(con) if r["group"][0]["source"] == ICD9
                for e in r["group"][0]["element"]
            ],
        ],
        ids=["resource", "thin"],
    )
    def test_resource_builders_answer_equal_for_icd9proc(self, ingested, resource):
        icd9 = dict(resource(ingested))
        # standard and non-standard ICD-9 Procedure rows alike
        assert icd9["38.93"] == "equal"
        assert icd9["DUP-9"] == "equal"
        # the diagnosis vocabulary answers as before
        assert icd9["250.00"] == "equal"


class TestEv5634_2DefaultExportCoversTheMap:
    """The default export and the map one URL names carry the same systems."""

    def test_default_resource_covers_every_carried_map_vocabulary(self, ingested):
        from medterm4ds.services.athena import DEFAULT_VOCABULARIES

        sources = {g["source"] for g in build_concept_map(ingested)["group"]}
        assert sources == {
            uri for vocab, uri in ATHENA_VOCAB_TO_FHIR.items()
            if vocab in VOCABS and vocab in DEFAULT_VOCABULARIES
        }
        assert {CVX, ICD9, ICD10, NDC} <= sources

    def test_default_thin_export_covers_every_carried_map_vocabulary(self, ingested):
        sources = {r["group"][0]["source"] for r in iter_thin_concept_map_rows(ingested)}
        assert {CVX, ICD9, ICD10, NDC} <= sources


class TestConceptMapParquet:
    @pytest.fixture(scope="class")
    def built(self, ingested, tmp_path_factory):
        path = tmp_path_factory.mktemp("map") / "concept_map.parquet"
        build_concept_map_parquet(ingested, path)
        return path

    def test_schema_order_and_types(self, built):
        con = duckdb.connect()
        rows = con.execute(
            "SELECT * FROM read_parquet(?) ORDER BY source_system_uri, source_code", [str(built)]
        ).fetchall()
        schema = con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(built)]).fetchall()
        con.close()
        assert [(c[0], c[1]) for c in schema] == [
            ("source_system_uri", "VARCHAR"),
            ("source_code", "VARCHAR"),
            ("concept_id", "INTEGER"),
        ]
        assert rows == sorted(rows)
        assert len({(r[0], r[1]) for r in rows}) == len(rows)

    def test_one_row_per_system_and_code(self, built):
        con = duckdb.connect()
        rows = con.execute(
            "SELECT source_system_uri, source_code, concept_id FROM read_parquet(?)", [str(built)]
        ).fetchall()
        con.close()
        as_dict = {(u, c): i for u, c, i in rows}
        assert as_dict[(ICD9, "SHARED-1")] == 7000001
        assert as_dict[(ICD9, "DUP-9")] == 8000001
        assert as_dict[(CVX, "141")] == 141
        assert as_dict[(ICD10, "A00.0")] == 45550358
        assert as_dict[(NDC, "00093-7180-98")] == 40163924
        assert as_dict[(RXNORM, "6809")] == 21060909
        # not in the map: the RxNorm Extension code, the vocabulary without a FHIR system
        assert (RXNORM, "RXE-1") not in as_dict
        assert not any(u.startswith("urn:athena:") for u, _, _ in rows)

    def test_every_row_is_what_translate_answers(self, ingested, built):
        con = duckdb.connect()
        rows = con.execute(
            "SELECT source_system_uri, source_code, concept_id FROM read_parquet(?)", [str(built)]
        ).fetchall()
        con.close()
        for uri, code, concept_id in rows:
            assert translate_athena_concept(ingested, uri, code)[0] == concept_id

    def test_rebuilding_gives_the_same_rows(self, ingested, built, tmp_path):
        again = tmp_path / "again.parquet"
        build_concept_map_parquet(ingested, again)
        con = duckdb.connect()
        first = con.execute("SELECT * FROM read_parquet(?)", [str(built)]).fetchall()
        second = con.execute("SELECT * FROM read_parquet(?)", [str(again)]).fetchall()
        con.close()
        assert first == second

    def test_sidecar_names_the_snapshot_and_the_file(self, ingested, built):
        snapshot = {"release": "2099.01.01", "row_counts": {"concept": 12}}
        rows = concept_map_row_count(ingested, built)
        meta = concept_map_metadata(built, rows, snapshot, concept_map_system_counts(ingested, built))
        assert meta["release"] == "2099.01.01"
        assert meta["snapshot"]["release"] == "2099.01.01"
        assert len(meta["snapshot"]["fingerprint"]) == 32
        assert rows > 0
        assert meta["size_bytes"] == built.stat().st_size
        assert len(meta["md5"]) == 32
        assert meta["vocabularies"]["CVX"] == CVX

    def test_sidecar_promises_only_vocabularies_the_file_holds(self, ingested, built):
        # A vocabulary with no rows in the snapshot (CPT4 is left out for
        # licence reasons) must not be advertised as resolvable.
        counts = concept_map_system_counts(ingested, built)
        meta = concept_map_metadata(built, sum(counts.values()), {"release": "2099.01.01"}, counts)
        present = {vocab for vocab, uri in CONCEPT_MAP_VOCABULARIES if counts[uri] > 0}
        assert set(meta["vocabularies"]) == present and "CVX" in present
        assert meta["system_row_counts"] == counts and sum(counts.values()) > 0
        assert counts[CPT] == 0 and "CPT4" not in meta["vocabularies"]
        assert "licence" in meta["absent_vocabularies"]["CPT4"]
        assert set(meta["absent_vocabularies"]) == {
            vocab for vocab, uri in CONCEPT_MAP_VOCABULARIES if counts[uri] == 0}
        assert sum(counts.values()) == concept_map_row_count(ingested, built)


class TestTranslateThroughTheFhirApp:
    """The operation reaches the same concept through its own route."""

    @pytest.fixture(scope="class")
    def client(self, tmp_path_factory):
        pytest.importorskip("fastapi")
        from starlette.testclient import TestClient

        from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

        from .conftest import _make_conformance_db

        root = tmp_path_factory.mktemp("athena-app")
        db = root / "umls.duckdb"
        _make_conformance_db(db)
        con = duckdb.connect(str(db))
        ingest_athena(con, str(_mini_dir(root)), vocabularies=VOCABS, accept_licenses=True)
        con.close()
        settings = FhirApiSettings(
            db_path=db, memory_profile="low",
            search_index_dir=str(root / "no-index"), prepare_cache=False,
        )
        with TestClient(create_fhir_app(settings)) as c:
            yield c

    def _translate(self, client, system, code):
        r = client.get("/fhir/ConceptMap/$translate", params={
            "url": "urn:medterm4ds:athena-conceptmap",
            "targetsystem": "urn:athena:concept-id",
            "system": system, "code": code,
        })
        assert r.status_code == 200, r.text
        return r.json()

    @pytest.mark.parametrize(
        "system,code,concept_id",
        [
            (CVX, "141", "141"),
            (ICD9, "250.00", "201606"),
            (ICD9, "38.93", "200492"),
            (ICD9, "SHARED-1", "7000001"),
            (ICD10, "A00.0", "45550358"),
            (NDC, "00093-7180-98", "40163924"),
            (HCPCS, "G0438", "40163925"),
            ("urn:oid:2.16.840.1.113883.6.14", "G0438", "40163925"),
        ],
    )
    def test_code_resolves_to_the_map_concept(self, client, system, code, concept_id):
        body = self._translate(client, system, code)
        assert _target_code(body) == concept_id

    def test_unknown_code_is_result_false(self, client):
        body = self._translate(client, CVX, "no-such-code")
        assert _target_code(body) is None


class TestRealSnapshot:
    """The pinned snapshot when this checkout has one (skip otherwise)."""

    @pytest.fixture(scope="class")
    def snapshot(self):
        from medterm4ds.services import athena_snapshot

        try:
            snap = athena_snapshot.get_athena_snapshot()
        except Exception:  # noqa: BLE001 - any absence (not provisioned, offline) skips
            pytest.skip("no athena snapshot on this machine")
        return snap

    def test_map_rows_are_the_translate_answers(self, snapshot, tmp_path):
        import random

        path = tmp_path / "concept_map.parquet"
        build_concept_map_parquet(snapshot.con, path)
        rows = concept_map_row_count(snapshot.con, path)
        con = duckdb.connect()
        sample = con.execute(
            "SELECT source_system_uri, source_code, concept_id FROM read_parquet(?) "
            "USING SAMPLE 3000 ROWS", [str(path)]
        ).fetchall()
        per_vocab = con.execute(
            "SELECT source_system_uri, source_code, concept_id FROM read_parquet(?) "
            "QUALIFY row_number() OVER (PARTITION BY source_system_uri ORDER BY source_code) = 1 "
            "ORDER BY 1", [str(path)]
        ).fetchall()
        dup = con.execute(
            "SELECT count(*) - count(DISTINCT (source_system_uri, source_code)) FROM read_parquet(?)",
            [str(path)],
        ).fetchone()[0]
        con.close()
        assert dup == 0
        random.seed(20261202)
        for uri, code, concept_id in random.sample(sample, min(500, len(sample))) + per_vocab:
            assert translate_athena_concept(snapshot.con, uri, code)[0] == concept_id
        # every map vocabulary the snapshot carries has rows (CPT4 is not in the release)
        carried = set(snapshot.manifest["vocabularies"])
        assert {u for u, _, _ in per_vocab} == {
            uri for vocab, uri in CONCEPT_MAP_VOCABULARIES if vocab in carried
        }
        meta = concept_map_metadata(path, rows, snapshot.manifest, concept_map_system_counts(snapshot.con, path))
        assert meta["row_count"] == rows

    def test_cvx_is_the_same_through_both(self, snapshot, tmp_path):
        path = tmp_path / "cvx.parquet"
        build_concept_map_parquet(snapshot.con, path)
        con = duckdb.connect()
        row = con.execute(
            "SELECT concept_id FROM read_parquet(?) WHERE source_system_uri = ? AND source_code = '141'",
            [str(path), CVX],
        ).fetchone()
        con.close()
        assert row is not None
        assert translate_athena_concept(snapshot.con, CVX, "141")[0] == row[0]


def test_concept_map_metadata_has_one_docstring_naming_its_parts():
    # Focused review of the 0.0.16 dev changes (CR4-002): two docstrings
    # were stacked; the second was a dead string the function never showed.
    import ast
    import inspect

    from medterm4ds.services import athena

    fn = ast.parse(inspect.getsource(athena.concept_map_metadata)).body[0]
    docstrings = [
        s.value.value for s in fn.body
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
    ]
    assert len(docstrings) == 1
    assert "lists only the vocabularies the file holds" in docstrings[0]
    assert "names the vocabularies without rows" in docstrings[0]
