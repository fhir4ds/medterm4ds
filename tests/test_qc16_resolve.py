"""QC-05 resolve (EV5645 / EV5646 / EV5647) regression tests.

One synthetic database serves every test: the raw UMLS tables (``mrconso``,
``mrrel``, ``mrsat``) and, for the prepared variants, ``mt4ds.best_atoms`` and
``mt4ds.code_replacements``.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from medterm4ds import connect
from medterm4ds.core.models import CodeRef, CodeResolution
from medterm4ds.engines.duckdb import LocalDuckDBEngine

SNOMED = "http://snomed.info/sct"
RXNORM_URI = "http://www.nlm.nih.gov/research/umls/rxnorm"
NDC_URI = "http://hl7.org/fhir/sid/ndc"

# Obsolete SNOMED product whose only edge is ``moved_to`` a namespace concept.
BITTER_FSN_AUI = "A00000002"
BITTER_PT_AUI = "A00000009"
NAMESPACES_AUI = "A416516009"
# Obsolete SNOMED code with a ``replaced_by`` edge.
OLD_AUI = "A74863000"
NEW_AUI = "A409702008"

_MRCONSO_ROWS = [
    # The fully specified name carries the LOWER AUI: a lowest-AUI tie-break
    # returns it, the prepared rank returns the preferred term.
    ("100000000", "OAF", "BITTER-3 (product)", BITTER_FSN_AUI, "O", "SNOMEDCT_US", "C_BITTER"),
    ("100000000", "OAP", "BITTER-3", BITTER_PT_AUI, "O", "SNOMEDCT_US", "C_BITTER"),
    ("416516009", "PT", "Extension Namespace 1000009", NAMESPACES_AUI, "N", "SNOMEDCT_US", "C_NS"),
    ("74863000", "PT", "Old procedure", OLD_AUI, "O", "SNOMEDCT_US", "C_OLD"),
    ("409702008", "PT", "Procedure of appendix", NEW_AUI, "N", "SNOMEDCT_US", "C_NEW"),
    ("74400000", "PT", "Retired without successor", "A74400000", "O", "SNOMEDCT_US", "C_NONE"),
    # Obsolete code with 30 mapped_to candidates (exceeds the candidate cap).
    ("74900000", "PT", "Widely mapped", "A74900000", "O", "SNOMEDCT_US", "C_MANY"),
    ("74400001", "PT", "Active procedure", "A74400001", "N", "SNOMEDCT_US", "C_ACT"),
    ("44054006", "PT", "Type 2 diabetes mellitus", "A44054006", "N", "SNOMEDCT_US", "C_DM2"),
    ("860975", "SY", "metformin 500 MG Oral Tablet", "A86097501", "N", "RXNORM", "C_MET"),
    ("860975", "SCD", "24 HR metformin 500 MG Oral Tablet", "A860975", "N", "RXNORM", "C_MET"),
]
_MRREL_ROWS = [
    (BITTER_FSN_AUI, NAMESPACES_AUI, "moved_to", "RO"),
    (OLD_AUI, NEW_AUI, "replaced_by", "RO"),
]
_MRSAT_ROWS = [
    ("860975", "RXNORM", "NDC", "12345678901"),
]
# mt4ds.best_atoms: (source, code, aui, cui, tty, name, suppress, is_active, rank)
_BEST_ATOM_ROWS = [
    ("SNOMEDCT_US", "100000000", BITTER_PT_AUI, "C_BITTER", "OAP", "BITTER-3", "O", False, 1),
    ("SNOMEDCT_US", "100000000", BITTER_FSN_AUI, "C_BITTER", "OAF", "BITTER-3 (product)", "O", False, 2),
    ("SNOMEDCT_US", "416516009", NAMESPACES_AUI, "C_NS", "PT", "Extension Namespace 1000009", "N", True, 1),
    ("SNOMEDCT_US", "74863000", OLD_AUI, "C_OLD", "PT", "Old procedure", "O", False, 1),
    ("SNOMEDCT_US", "409702008", NEW_AUI, "C_NEW", "PT", "Procedure of appendix", "N", True, 1),
    ("SNOMEDCT_US", "74400000", "A74400000", "C_NONE", "PT", "Retired without successor", "O", False, 1),
    ("SNOMEDCT_US", "74400001", "A74400001", "C_ACT", "PT", "Active procedure", "N", True, 1),
    ("SNOMEDCT_US", "44054006", "A44054006", "C_DM2", "PT", "Type 2 diabetes mellitus", "N", True, 1),
    ("SNOMEDCT_US", "74900000", "A74900000", "C_MANY", "PT", "Widely mapped", "O", False, 1),
    *[
        ("SNOMEDCT_US", f"75{i:07d}", f"A75{i:07d}", f"C75{i:07d}", "PT", f"Candidate {i}", "N", True, 1)
        for i in range(30)
    ],
    ("RXNORM", "860975", "A860975", "C_MET", "SCD", "24 HR metformin 500 MG Oral Tablet", "N", True, 1),
    ("RXNORM", "860975", "A86097501", "C_MET", "SY", "metformin 500 MG Oral Tablet", "N", True, 2),
]
# mt4ds.code_replacements: (source, old_code, new_code, rela)
_MANY_CANDIDATES = [
    ("SNOMEDCT_US", "74863000", "409702008", "replaced_by"),
    ("SNOMEDCT_US", "100000000", "416516009", "moved_to"),
    *[
        ("SNOMEDCT_US", "74900000", f"75{i:07d}", "mapped_to")
        for i in range(30)
    ],
]


def _make_db(path: Path, *, prepared: bool) -> None:
    con = duckdb.connect(str(path))
    con.execute("""CREATE TABLE mrconso (
        CODE VARCHAR, TTY VARCHAR, STR VARCHAR, AUI VARCHAR,
        SUPPRESS VARCHAR, SAB VARCHAR, CUI VARCHAR
    )""")
    con.executemany("INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)", _MRCONSO_ROWS)
    con.execute("""CREATE TABLE mrrel (
        AUI1 VARCHAR, AUI2 VARCHAR, RELA VARCHAR, REL VARCHAR
    )""")
    con.executemany("INSERT INTO mrrel VALUES (?, ?, ?, ?)", _MRREL_ROWS)
    con.execute("""CREATE TABLE mrsat (
        CODE VARCHAR, SAB VARCHAR, ATN VARCHAR, ATV VARCHAR
    )""")
    con.executemany("INSERT INTO mrsat VALUES (?, ?, ?, ?)", _MRSAT_ROWS)
    if prepared:
        con.execute("CREATE SCHEMA mt4ds")
        con.execute("""CREATE TABLE mt4ds.best_atoms (
            source VARCHAR, code VARCHAR, aui VARCHAR, cui VARCHAR, tty VARCHAR,
            name VARCHAR, suppress VARCHAR, is_active BOOLEAN, rank BIGINT
        )""")
        con.executemany("INSERT INTO mt4ds.best_atoms VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", _BEST_ATOM_ROWS)
        con.execute("""CREATE TABLE mt4ds.code_replacements (
            source VARCHAR, old_code VARCHAR, new_code VARCHAR, rela VARCHAR
        )""")
        con.executemany("INSERT INTO mt4ds.code_replacements VALUES (?, ?, ?, ?)", _MANY_CANDIDATES)
    con.close()


@pytest.fixture(params=[False, True], ids=["raw", "prepared"])
def db_path(tmp_path, request):
    path = tmp_path / f"resolve_{request.param}.duckdb"
    _make_db(path, prepared=request.param)
    return path


def _engine(path: Path) -> LocalDuckDBEngine:
    con = duckdb.connect(str(path))
    return LocalDuckDBEngine(con)


# ---------------------------------------------------------------------------
# EV5645-1 (HIGH): FHIR $lookup of an NDC paired the RxNorm code with the NDC URI
# ---------------------------------------------------------------------------


def _ndc_lookup_responses(client) -> list[dict]:
    query = "system=http://hl7.org/fhir/sid/ndc&code=12345-6789-1"
    responses = [client.get(f"/fhir/CodeSystem/$lookup?{query}")]
    responses.append(client.post("/fhir/CodeSystem/$lookup", json={
        "resourceType": "Parameters",
        "parameter": [
            {"name": "system", "valueUri": NDC_URI},
            {"name": "code", "valueCode": "12345-6789-1"},
        ],
    }))
    responses.append(client.post("/fhir/CodeSystem/$lookup", json={
        "resourceType": "Parameters",
        "parameter": [{
            "name": "coding",
            "valueCoding": {"system": NDC_URI, "code": "12345-6789-1"},
        }],
    }))
    batch = client.post("/fhir", json={
        "resourceType": "Bundle",
        "type": "batch",
        "entry": [{
            "request": {"method": "GET", "url": f"CodeSystem/$lookup?{query.replace('12345-6789-1', '12345678901')}"},
        }],
    })
    assert batch.status_code == 200, batch.text
    assert batch.json()["entry"][0]["response"]["status"].startswith("200"), batch.text
    responses.append(batch)
    return responses


def _parameters(response) -> dict[str, object]:
    body = response.json()
    if body["resourceType"] == "Bundle":
        body = body["entry"][0]["resource"]
    assert body["resourceType"] == "Parameters", body
    return {part["name"]: part for part in body["parameter"]}


class TestEv5645_1FhirLookupNdcPair:
    @pytest.fixture
    def client(self, tmp_path):
        pytest.importorskip("fastapi")
        from starlette.testclient import TestClient

        from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

        path = tmp_path / "ndc.duckdb"
        _make_db(path, prepared=False)
        settings = FhirApiSettings(
            db_path=path,
            memory_profile="fast",
            prepare_cache=False,
            search_index_dir=str(tmp_path / "no_index"),
        )
        with TestClient(create_fhir_app(settings)) as test_client:
            yield test_client

    @pytest.mark.parametrize("shape", ["GET", "POST system+code", "POST coding", "batch"])
    def test_out_system_and_code_are_a_pair_that_exists(self, client, shape):
        index = ["GET", "POST system+code", "POST coding", "batch"].index(shape)
        response = _ndc_lookup_responses(client)[index]
        parts = _parameters(response)
        assert (parts["system"]["valueUri"], parts["code"]["valueCode"]) == (RXNORM_URI, "860975")
        assert parts["name"]["valueString"] == "RxNorm"
        assert parts["display"]["valueString"] == "24 HR metformin 500 MG Oral Tablet"

    def test_returned_pair_passes_the_servers_own_validate_code(self, client):
        parts = _parameters(_ndc_lookup_responses(client)[0])
        validation = client.get("/fhir/CodeSystem/$validate-code", params={
            "system": parts["system"]["valueUri"],
            "code": parts["code"]["valueCode"],
        })
        assert validation.json()["parameter"][0]["valueBoolean"] is True, validation.text

    def test_same_source_lookup_keeps_the_queried_system(self, client):
        parts = _parameters(client.get(
            "/fhir/CodeSystem/$lookup", params={"system": SNOMED, "code": "44054006"},
        ))
        assert (parts["system"]["valueUri"], parts["code"]["valueCode"]) == (SNOMED, "44054006")

    def test_builder_derives_the_system_from_the_returned_code(self):
        from medterm4ds.core.models import CodeInfo
        from medterm4ds.engines.fhir.responses import build_parameters_lookup

        parts = _parameters_of(build_parameters_lookup(
            CodeInfo(code=CodeRef("RXNORM", "860975"), name="24 HR metformin 500 MG Oral Tablet"),
            system_uri=NDC_URI,
        ))
        assert (parts["system"]["valueUri"], parts["code"]["valueCode"]) == (RXNORM_URI, "860975")


def _parameters_of(resource: dict) -> dict[str, dict]:
    return {part["name"]: part for part in resource["parameter"]}


# ---------------------------------------------------------------------------
# EV5645-2 (LOW): resolve_mode had no effect on the resolve surface
# ---------------------------------------------------------------------------


class TestEv5645_2ResolveModeIsHonoured:
    def test_active_only_answers_active_codes_only(self, db_path):
        with connect(db_path) as terms:
            obsolete = terms.resolve("SNOMEDCT_US", "74863000", resolve_mode="active_only")
            active = terms.resolve("SNOMEDCT_US", "74400001", resolve_mode="active_only")
        assert obsolete.status == "not_found"
        assert obsolete.resolved is None
        assert active.status == "active"
        assert active.resolved.code == "74400001"

    def test_historical_and_default_return_the_replacement(self, db_path):
        with connect(db_path) as terms:
            default = terms.resolve("SNOMEDCT_US", "74863000")
            historical = terms.resolve("SNOMEDCT_US", "74863000", resolve_mode="historical")
            current = terms.resolve("SNOMEDCT_US", "74863000", resolve_mode="resolve_current")
        for row in (default, historical, current):
            assert (row.status, row.resolved.code) == ("replaced", "409702008")

    def test_active_only_batch_matches_single_calls(self, db_path):
        with connect(db_path) as terms:
            rows = terms.resolve(
                [("SNOMEDCT_US", "74863000"), ("SNOMEDCT_US", "74400001")], resolve_mode="active_only",
            )
        assert [row.status for row in rows] == ["not_found", "active"]

    def test_service_validates_the_mode(self, db_path):
        from medterm4ds.services.resolution import resolve_codes as service_resolve_codes

        with pytest.raises(ValueError, match="resolve_mode"):
            service_resolve_codes([("SNOMEDCT_US", "74863000")], _engine(db_path), resolve_mode="bogus")

    def test_rest_resolve_honours_the_payload_mode(self, tmp_path):
        pytest.importorskip("fastapi")
        from starlette.testclient import TestClient

        from medterm4ds.apps.api import ApiSettings, create_app

        path = tmp_path / "api.duckdb"
        _make_db(path, prepared=False)
        settings = ApiSettings(
            db_path=path,
            sources=("SNOMEDCT_US",),
            memory_profile="fast",
            prepare_cache=False,
        )
        payload = {"codes": [{"source": "SNOMEDCT_US", "code": "74863000"}]}
        with TestClient(create_app(settings)) as client:
            default = client.post("/resolve", json=payload)
            active_only = client.post("/resolve", json={**payload, "resolve_mode": "active_only"})
            bogus = client.post("/resolve", json={**payload, "resolve_mode": "bogus"})
        assert default.json()["results"][0]["status"] == "replaced"
        assert active_only.json()["results"][0]["status"] == "not_found"
        assert bogus.status_code == 400


# ---------------------------------------------------------------------------
# EV5645-3 (LOW): code-input boundary on the facade
# ---------------------------------------------------------------------------


class TestEv5645_3CodeInputBoundary:
    @pytest.mark.parametrize("method", ["lookup", "resolve", "ancestors", "patient_friendly"])
    def test_a_non_string_list_item_is_a_named_type_error(self, db_path, method):
        # CR-005: an int is coerced (``test_an_int_list_item_is_coerced``);
        # every other non-string item is still refused by name.
        with connect(db_path) as terms:
            with pytest.raises(TypeError, match="sequence of strings.*float"):
                getattr(terms, method)("SNOMEDCT_US", [74863000.0])

    def test_an_int_list_item_is_coerced_as_code_ref_does(self, db_path):
        """CR-005: EV5645-3's check narrowed the list form to strings while
        ``CodeRef`` kept coercing an int (the documented ``208`` -> ``'208'``)."""
        with connect(db_path) as terms:
            rows = terms.resolve("SNOMEDCT_US", [74863000])
        assert [(row.input.code, row.status) for row in rows] == [("74863000", "replaced")]

    @pytest.mark.parametrize("bad_item", [["74863000"], None, {"code": "74863000"}])
    def test_every_non_string_item_is_refused(self, db_path, bad_item):
        with connect(db_path) as terms:
            with pytest.raises(TypeError, match="sequence of strings"):
                terms.resolve("SNOMEDCT_US", [bad_item])

    def test_a_generator_of_strings_is_answered_not_dropped(self, db_path):
        with connect(db_path) as terms:
            rows = terms.resolve("SNOMEDCT_US", (code for code in ["74863000", "74400001"]))
        assert [(row.input.code, row.status) for row in rows] == [
            ("74863000", "replaced"), ("74400001", "active"),
        ]

    def test_a_generator_with_a_bad_item_is_a_named_type_error(self, db_path):
        with connect(db_path) as terms:
            with pytest.raises(TypeError, match="sequence of strings.*float"):
                terms.lookup("SNOMEDCT_US", (code for code in ["74863000", 1.0]))

    def test_a_nested_list_in_the_source_less_form_is_a_named_type_error(self, db_path):
        with connect(db_path) as terms:
            with pytest.raises(TypeError, match=r"\(source, code\) tuples.*list"):
                terms.resolve([["SNOMEDCT_US", "74863000"]])


# ---------------------------------------------------------------------------
# EV5645-4 (LOW): the NDC digit gate admitted non-ASCII digits
# ---------------------------------------------------------------------------


class TestEv5645_4NdcDigitGate:
    @pytest.mark.parametrize("code", ["²573013301", "１２３４５６７８９０１", "١٢٣٤٥٦٧٨٩٠١", "00573-0133-²1", "0057³-0133-01"])
    def test_non_ascii_digits_are_invalid_ndc(self, code):
        from medterm4ds.engines.duckdb._engine_base import _ndc_candidates

        assert _ndc_candidates(code) == []

    @pytest.mark.parametrize(
        "code, expected",
        [
            ("12345-6789-1", ["12345678901"]),
            ("12345678901", ["12345678901"]),
            (" 12345 6789 01 ", ["12345678901"]),
        ],
    )
    def test_ascii_forms_still_resolve(self, code, expected):
        from medterm4ds.engines.duckdb._engine_base import _ndc_candidates

        assert _ndc_candidates(code) == expected

    def test_live_classification(self, db_path):
        con = duckdb.connect(str(db_path))
        engine = LocalDuckDBEngine(con)
        try:
            resolution = engine.resolve_codes([CodeRef("NDC", "²573013301")])[0]
        finally:
            con.close()
        assert resolution.match_type == "invalid_ndc"


# ---------------------------------------------------------------------------
# EV5646-1 (MEDIUM): the historical atom ignored the prepared rank
# ---------------------------------------------------------------------------


class TestEv5646_1HistoricalAtomUsesPreparedRank:
    def test_prepared_rank_decides_the_historical_display(self, tmp_path):
        path = tmp_path / "rank.duckdb"
        _make_db(path, prepared=True)
        con = duckdb.connect(str(path))
        engine = LocalDuckDBEngine(con)
        try:
            snomed = engine._lookup_any_code(CodeRef("SNOMEDCT_US", "100000000"))
            rxnorm = engine._lookup_any_code(CodeRef("RXNORM", "860975"))
            rows = engine.resolve_codes([CodeRef("RXNORM", "860975")])
        finally:
            con.close()
        assert (snomed.name, snomed.tty, snomed.aui) == ("BITTER-3", "OAP", BITTER_PT_AUI)
        assert (rxnorm.name, rxnorm.tty) == ("24 HR metformin 500 MG Oral Tablet", "SCD")
        assert rows[0].input_display == "24 HR metformin 500 MG Oral Tablet"

    def test_without_prepared_tables_the_raw_order_is_unchanged(self, tmp_path):
        path = tmp_path / "rank_raw.duckdb"
        _make_db(path, prepared=False)
        con = duckdb.connect(str(path))
        engine = LocalDuckDBEngine(con)
        try:
            atom = engine._lookup_any_code(CodeRef("SNOMEDCT_US", "100000000"))
        finally:
            con.close()
        assert atom.name == "BITTER-3 (product)"

    def test_historical_lookup_and_resolve_agree(self, tmp_path):
        path = tmp_path / "rank_facade.duckdb"
        _make_db(path, prepared=True)
        with connect(path) as terms:
            info = terms.lookup("SNOMEDCT_US", "100000000", resolve_mode="historical")
            row = terms.resolve("SNOMEDCT_US", "100000000")
        assert (info.name, info.tty) == ("BITTER-3", "OAP")
        assert row.input_display == "BITTER-3"


# ---------------------------------------------------------------------------
# EV5646-2 (MEDIUM): moved_to namespace concepts served as replacements
# ---------------------------------------------------------------------------


class TestEv5646_2MovedToIsNotAReplacement:
    def test_moved_to_is_not_a_replacement_rela(self):
        from medterm4ds.engines.duckdb._engine_base import _REPLACEMENT_RELAS
        from medterm4ds.engines.duckdb.prepared import _REPLACEMENT_RELAS as builder_relas

        assert "moved_to" not in _REPLACEMENT_RELAS
        assert "moved_to" not in builder_relas

    def test_a_moved_to_only_code_is_historical_on_both_paths(self, db_path):
        with connect(db_path) as terms:
            row = terms.resolve("SNOMEDCT_US", "100000000")
            current = terms.lookup("SNOMEDCT_US", "100000000", resolve_mode="resolve_current")
        assert row.status == "historical"
        assert row.replacement_relationship is None
        assert row.candidates == ()
        # Without the prepared rank (raw path) the historical atom is the
        # generic TTY order's, see EV5646-1.
        prepared = db_path.name == "resolve_True.duckdb"
        assert (current.name, current.suppress) == (("BITTER-3" if prepared else "BITTER-3 (product)"), "O")

    def test_other_relas_still_resolve(self, db_path):
        with connect(db_path) as terms:
            row = terms.resolve("SNOMEDCT_US", "74863000")
        assert (row.status, row.resolved.code, row.replacement_relationship) == (
            "replaced", "409702008", "replaced_by",
        )


# ---------------------------------------------------------------------------
# EV5647-1 (LOW): per-code statements in the historical loop
# ---------------------------------------------------------------------------


class TestEv5647_1BatchedStatements:
    def _counted_engine(self, path: Path):
        con = duckdb.connect(str(path))
        engine = LocalDuckDBEngine(con)
        counts = {"ready": 0, "get_code_infos": 0}
        real_get_code_infos = engine.get_code_infos
        real_ready = engine._code_replacements_ready

        def counting_ready():
            counts["ready"] += 1
            return real_ready()

        def counting_get_code_infos(codes):
            counts["get_code_infos"] += 1
            return real_get_code_infos(codes)

        engine._code_replacements_ready = counting_ready
        engine.get_code_infos = counting_get_code_infos
        return con, engine, counts

    def test_the_readiness_probe_runs_once_per_batch(self, tmp_path):
        path = tmp_path / "batch.duckdb"
        _make_db(path, prepared=True)
        con, engine, counts = self._counted_engine(path)
        try:
            rows = engine.resolve_codes([
                CodeRef("SNOMEDCT_US", code) for code in ("74863000", "100000000", "74400000", "74400001")
            ])
        finally:
            con.close()
        assert [row.status for row in rows] == ["replaced", "historical", "historical", "active"]
        assert counts["ready"] == 1

    def test_active_codes_are_looked_up_in_one_batch(self, tmp_path):
        path = tmp_path / "batch_raw.duckdb"
        _make_db(path, prepared=False)
        con, engine, counts = self._counted_engine(path)
        try:
            engine.resolve_codes([CodeRef("SNOMEDCT_US", code) for code in ("74863000", "74400001")])
        finally:
            con.close()
        assert counts["get_code_infos"] == 1

    def test_batch_and_single_calls_agree(self, db_path):
        con = duckdb.connect(str(db_path))
        engine = LocalDuckDBEngine(con)
        refs = [CodeRef("SNOMEDCT_US", code) for code in ("74863000", "100000000", "74400001")]
        try:
            batch = engine.resolve_codes(refs)
            singles = [engine.resolve_codes([ref])[0] for ref in refs]
        finally:
            con.close()
        assert batch == singles


# ---------------------------------------------------------------------------
# EV5647-2 (LOW): candidate list capped at 25 without a signal
# ---------------------------------------------------------------------------


class TestEv5647_2CandidateCapSignal:
    def test_a_cut_candidate_list_is_flagged(self, tmp_path):
        path = tmp_path / "cap.duckdb"
        _make_db(path, prepared=True)
        con = duckdb.connect(str(path))
        engine = LocalDuckDBEngine(con)
        try:
            row = engine.resolve_codes([CodeRef("SNOMEDCT_US", "74900000")])[0]
        finally:
            con.close()
        assert row.status == "ambiguous"
        assert len(row.candidates) == 25
        assert row.candidates_truncated is True
        assert row.to_dict()["candidates_truncated"] is True

    def test_a_complete_candidate_list_is_not_flagged(self, db_path):
        con = duckdb.connect(str(db_path))
        engine = LocalDuckDBEngine(con)
        try:
            rows = engine.resolve_codes([CodeRef("SNOMEDCT_US", "74863000"), CodeRef("SNOMEDCT_US", "FAKE")])
        finally:
            con.close()
        assert all(row.candidates_truncated is False for row in rows)
        assert all("candidates_truncated" in row.to_dict() for row in rows)


# ---------------------------------------------------------------------------
# EV5647-3 (LOW): hierarchy ignored the NDC -> RXNORM translation
# ---------------------------------------------------------------------------


class _RecordingHierarchyEngine:
    """Answers resolution like the real engine and records what is walked."""

    def __init__(self, resolution: CodeResolution | None) -> None:
        self._resolution = resolution
        self.walked: list[CodeRef] = []

    def resolve_codes(self, codes):
        return [self._resolution for _ in codes]

    def get_code_relations(self, codes, **kwargs):
        self.walked.extend(codes)
        return []


class TestEv5647_3HierarchyTranslatesNdc:
    def test_the_translated_code_is_walked(self):
        from medterm4ds.core.models import Provenance
        from medterm4ds.services.hierarchy import get_ancestors

        resolution = CodeResolution(
            input=CodeRef("NDC", "12345-6789-1"),
            resolved=CodeRef("RXNORM", "153008"),
            status="ndc_resolved",
            match_type="ndc_to_rxcui",
            matched_via=Provenance.from_steps("ndc_to_rxcui", []),
        )
        engine = _RecordingHierarchyEngine(resolution)
        get_ancestors([("NDC", "12345-6789-1")], engine=engine, max_depth=2)
        assert engine.walked == [CodeRef("RXNORM", "153008")]

    def test_an_unresolved_ndc_is_walked_as_given(self):
        from medterm4ds.core.models import Provenance
        from medterm4ds.services.hierarchy import get_ancestors

        resolution = CodeResolution(
            input=CodeRef("NDC", "²573013301"),
            resolved=None,
            status="not_found",
            match_type="invalid_ndc",
            matched_via=Provenance.from_steps("invalid_ndc", []),
        )
        engine = _RecordingHierarchyEngine(resolution)
        get_ancestors([("NDC", "²573013301")], engine=engine, max_depth=2)
        assert engine.walked == [CodeRef("NDC", "²573013301")]

    def test_facade_ancestors_of_an_ndc_does_not_crash_in_the_cut_check(self):
        from medterm4ds.client import Terminology
        from medterm4ds.core.models import CodeRelation, Provenance

        resolution = CodeResolution(
            input=CodeRef("NDC", "00573-0133-01"),
            resolved=CodeRef("RXNORM", "153008"),
            status="ndc_resolved",
            match_type="ndc_to_rxcui",
            matched_via=Provenance.from_steps("ndc_to_rxcui", []),
        )

        class WalkingEngine(_RecordingHierarchyEngine):
            def __init__(self):
                super().__init__(resolution)

            def get_code_relations(self, codes, direction="ancestors", **kwargs):
                self.walked.extend(codes)
                # One ancestor on the last level: the cut check then asks
                # for its parents, keyed by the code the row names.
                if direction != "ancestors":
                    return []
                return [
                    CodeRelation(
                        source=codes[0], target=CodeRef("RXNORM", "1171346"),
                        relationship="ancestor", depth=1,
                    )
                    for _ in codes
                ]

        terms = Terminology(WalkingEngine())
        rows = terms.ancestors("NDC", "00573-0133-01", max_depth=1)
        assert [(row.source.source, row.source.code) for row in rows] == [("RXNORM", "153008")]

    def test_a_non_ndc_input_never_needs_resolution(self):
        from medterm4ds.services.hierarchy import get_ancestors

        class NoResolutionEngine:
            def get_code_relations(self, codes, **kwargs):
                return []

        assert get_ancestors([("RXNORM", "860975")], engine=NoResolutionEngine(), max_depth=2) == []
