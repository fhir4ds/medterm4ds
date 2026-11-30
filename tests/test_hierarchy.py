from __future__ import annotations

import duckdb
import pytest

from medterm4ds import CodeRef, get_ancestors, get_children, get_descendants, get_parents
from medterm4ds.engines.duckdb import LocalDuckDBEngine
from medterm4ds.services.hierarchy import get_code_relations, get_descendants_bfs


def _make_hierarchy_db(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE mrconso (
            CODE VARCHAR,
            TTY VARCHAR,
            STR VARCHAR,
            AUI VARCHAR,
            SUPPRESS VARCHAR,
            SAB VARCHAR,
            CUI VARCHAR
        )
        """
    )
    con.execute(
        """
        CREATE TABLE mrrel (
            AUI1 VARCHAR,
            AUI2 VARCHAR,
            RELA VARCHAR,
            REL VARCHAR
        )
        """
    )
    con.executemany(
        "INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("E11.9", "PT", "Type 2 diabetes mellitus", "ICD_E119", "N", "ICD10CM", "C_E119"),
            ("E11", "PT", "Type 2 diabetes mellitus", "ICD_E11", "N", "ICD10CM", "C_E11"),
            ("E00-E89", "PT", "Endocrine diseases", "ICD_E00", "N", "ICD10CM", "C_E00"),
            ("208", "PT", "COVID-19 vaccine", "CVX_208", "N", "CVX", "C_CVX"),
            ("200", "PT", "Vaccine group", "CVX_200", "N", "CVX", "C_CVX_PARENT"),
            ("S37.06", "HT", "Major laceration of kidney", "ICD_S3706", "N", "ICD10CM", "C_S3706"),
            ("S37.0", "HT", "Injury of kidney", "ICD_S370", "N", "ICD10CM", "C_S370"),
            ("0010U", "PT", "Specific CPT procedure", "CPT_0010U", "N", "CPT", "C_CPT_CHILD"),
            ("0010", "PT", "CPT procedure parent", "CPT_0010", "N", "CPT", "C_CPT_PARENT"),
            ("E11.9", "PT", "Suppressed duplicate", "ICD_SUP", "Y", "ICD10CM", "C_SUP"),
            # include_retired fixture: a RETIRED (SUPPRESS='Y') child of E11.
            # Default active-only walks must never surface E11.R; the
            # include_retired=True walks must.
            ("E11.R", "PT", "Retired diabetic disorder", "ICD_E11R", "Y", "ICD10CM", "C_E11R"),
        ],
    )
    con.executemany(
        "INSERT INTO mrrel VALUES (?, ?, ?, ?)",
        [
            ("ICD_E119", "ICD_E11", "isa", "PAR"),
            ("ICD_E11", "ICD_E00", "isa", "PAR"),
            ("CVX_208", "CVX_200", "isa", "PAR"),
            ("ICD_S3706", "ICD_S370", "isa", "PAR"),
            ("ICD_E11R", "ICD_E11", "isa", "PAR"),
            # Real UMLS CPT edges are REL='PAR' RELA='inverse_isa' (child in
            # AUI1, parent in AUI2) mirrored by REL='CHD' RELA='isa'. The old
            # fixture row carried a fabricated REL='AUI' which does not exist
            # in mrrel; updated per the QC-349/350 REL-authoritative contract.
            ("CPT_0010U", "CPT_0010", "inverse_isa", "PAR"),
        ],
    )


def test_direct_parents_and_children():
    con = duckdb.connect(database=":memory:")
    try:
        _make_hierarchy_db(con)
        engine = LocalDuckDBEngine(con)

        parents = get_parents([("ICD10CM", "E11.9")], engine=engine)
        children = get_children([CodeRef("ICD10CM", "E11")], engine=engine)
    finally:
        con.close()

    assert [row.to_dict() for row in parents] == [
        {
            "source": "ICD10CM",
            "code": "E11.9",
            "source_display": "Type 2 diabetes mellitus",
            "target_source": "ICD10CM",
            "target_code": "E11",
            "target_display": "Type 2 diabetes mellitus",
            "relationship": "parent",
            "depth": 1,
            "rel": "PAR",
            "rela": "isa",
            "source_cui": "C_E119",
            "target_cui": "C_E11",
            "source_aui": "ICD_E119",
            "target_aui": "ICD_E11",
        }
    ]
    assert [(row.relationship, row.source.code, row.target.code, row.depth) for row in children] == [
        ("child", "E11", "E11.9", 1)
    ]


def test_ancestors_descendants_and_missing_values():
    con = duckdb.connect(database=":memory:")
    try:
        _make_hierarchy_db(con)
        engine = LocalDuckDBEngine(con)

        ancestors = get_ancestors([CodeRef("ICD10CM", "E11.9")], engine=engine, max_depth=2)
        descendants = get_descendants([CodeRef("ICD10CM", "E00-E89")], engine=engine, max_depth=2)
        missing = get_code_relations(
            [CodeRef("CVX", "NOPE"), CodeRef("ICD10CM", "NOPE")],
            engine=engine,
            direction="ancestor",
            max_depth=2,
        )
    finally:
        con.close()

    assert [(row.target.code, row.relationship, row.depth) for row in ancestors] == [
        ("E11", "ancestor", 1),
        ("E00-E89", "ancestor", 2),
    ]
    assert [(row.target.code, row.relationship, row.depth) for row in descendants] == [
        ("E11", "descendant", 1),
        ("E11.9", "descendant", 2),
    ]
    assert missing == []


def test_relations_preserve_mixed_source_input_order():
    con = duckdb.connect(database=":memory:")
    try:
        _make_hierarchy_db(con)
        engine = LocalDuckDBEngine(con)

        parents = get_parents(
            [
                CodeRef("ICD10CM", "E11.9"),
                CodeRef("CVX", "208"),
                CodeRef("ICD10CM", "E11"),
            ],
            engine=engine,
        )
    finally:
        con.close()

    assert [(row.source.source, row.source.code, row.target.code) for row in parents] == [
        ("ICD10CM", "E11.9", "E11"),
        ("CVX", "208", "200"),
        ("ICD10CM", "E11", "E00-E89"),
    ]


def test_hierarchy_uses_source_specific_relationship_rules_and_icd_umls_parent_relation():
    con = duckdb.connect(database=":memory:")
    try:
        _make_hierarchy_db(con)
        engine = LocalDuckDBEngine(con)

        icd_parent = get_parents([CodeRef("ICD10CM", "S37.06")], engine=engine)
        cpt_parent = get_parents([CodeRef("CPT", "0010U")], engine=engine)
    finally:
        con.close()

    assert [(row.target.code, row.rel, row.rela, row.depth) for row in icd_parent] == [
        ("S37.0", "PAR", "isa", 1)
    ]
    assert [(row.target.code, row.rel, row.rela, row.depth) for row in cpt_parent] == [
        ("0010", "PAR", "inverse_isa", 1)
    ]


def test_get_code_relations_rejects_non_string_direction():
    """QC-048 (MEDIUM): direction=None / direction=int must raise TypeError,
    not leak AttributeError("'NoneType' object has no attribute 'strip'")."""
    con = duckdb.connect(database=":memory:")
    try:
        _make_hierarchy_db(con)
        engine = LocalDuckDBEngine(con)
        with pytest.raises(TypeError):
            get_code_relations(
                [CodeRef("ICD10CM", "S37.06")],
                engine=engine,
                direction=None,  # type: ignore[arg-type]
                max_depth=1,
            )
        with pytest.raises(TypeError):
            get_code_relations(
                [CodeRef("ICD10CM", "S37.06")],
                engine=engine,
                direction=42,  # type: ignore[arg-type]
                max_depth=1,
            )
    finally:
        con.close()


def test_get_code_relations_rejects_string_max_depth_and_negative_limit():
    """QC-051 (MEDIUM): max_depth='5' must raise TypeError.
    QC-053 (LOW): limit=-1 must raise ValueError at service boundary
    (not duckdb.BinderException leaking from SQL)."""
    con = duckdb.connect(database=":memory:")
    try:
        _make_hierarchy_db(con)
        engine = LocalDuckDBEngine(con)
        # QC-051: string max_depth
        with pytest.raises(TypeError):
            get_code_relations(
                [CodeRef("ICD10CM", "S37.06")],
                engine=engine,
                direction="children",
                max_depth="5",  # type: ignore[arg-type]
            )
        # QC-053: negative limit
        with pytest.raises(ValueError):
            get_code_relations(
                [CodeRef("ICD10CM", "S37.06")],
                engine=engine,
                direction="children",
                max_depth=1,
                limit=-1,
            )
    finally:
        con.close()


# -- include_retired (QC-238 opt-out) tests --

def test_include_retired_raw_path_superset():
    """include_retired=True returns a strict superset on the raw-mrrel path.

    The synthetic DB has no mt4ds prepared tables, so get_code_relations
    exercises the raw mrrel/mrconso CTE (SUPPRESS pruning). Default walks
    must exclude the retired E11.R child; include_retired=True must include
    it as a walk target.
    """
    con = duckdb.connect(database=":memory:")
    try:
        _make_hierarchy_db(con)
        engine = LocalDuckDBEngine(con)

        active = get_descendants(
            [CodeRef("ICD10CM", "E00-E89")], engine=engine, max_depth=2
        )
        with_retired = get_descendants(
            [CodeRef("ICD10CM", "E00-E89")], engine=engine, max_depth=2,
            include_retired=True,
        )
        retired_children = get_children(
            [CodeRef("ICD10CM", "E11")], engine=engine, include_retired=True
        )
    finally:
        con.close()

    active_codes = {row.target.code for row in active}
    retired_codes = {row.target.code for row in with_retired}
    assert active_codes == {"E11", "E11.9"}
    assert active_codes < retired_codes
    assert retired_codes == {"E11", "E11.9", "E11.R"}
    # Direct children of E11 with the flag include the retired child.
    assert {row.target.code for row in retired_children} == {"E11.9", "E11.R"}


def test_include_retired_bfs_superset():
    """include_retired=True on the BFS walk (the FHIR $expand route)."""
    con = duckdb.connect(database=":memory:")
    try:
        _make_hierarchy_db(con)
        engine = LocalDuckDBEngine(con)
        seed = CodeRef("ICD10CM", "E00-E89")

        active, _ = get_descendants_bfs(seed, engine, max_depth=2)
        with_retired, _ = get_descendants_bfs(
            seed, engine, max_depth=2, include_retired=True
        )
    finally:
        con.close()

    active_codes = {r.target.code for r in active}
    retired_codes = {r.target.code for r in with_retired}
    assert active_codes < retired_codes
    assert retired_codes - active_codes == {"E11.R"}
    # QC-432: BFS relations carry the true layer depth.
    depths = {r.target.code: r.depth for r in with_retired}
    assert depths == {"E11": 1, "E11.9": 2, "E11.R": 2}


def test_include_retired_production_superset(umls_db_path):
    """Production regression: SNOMED 404684003 (Disease) walk.

    Depth-2 full walk: the active-only set must be a STRICT subset of the
    retired-included set, with retired concepts present and the count
    growing (QC-238 measured 8,069 retired SNOMED concepts at depth 3).
    Depth-3 bounded walk: retired concepts must appear even under a cap.
    """
    con = duckdb.connect(str(umls_db_path), read_only=True)
    try:
        engine = LocalDuckDBEngine(con)
        seed = CodeRef("SNOMEDCT_US", "404684003")

        active, _ = get_descendants_bfs(seed, engine, max_depth=2)
        with_retired, _ = get_descendants_bfs(
            seed, engine, max_depth=2, include_retired=True
        )
        retired_codes = {
            row[0]
            for row in con.execute(
                "SELECT DISTINCT code FROM mt4ds.best_atoms "
                "WHERE source = 'SNOMEDCT_US' AND is_active = false"
            ).fetchall()
        }
        bounded, _ = get_descendants_bfs(
            seed, engine, max_depth=3, limit=5000, include_retired=True
        )
    finally:
        con.close()

    active_codes = {r.target.code for r in active}
    retired_included_codes = {r.target.code for r in with_retired}
    assert len(active_codes) > 0
    assert active_codes < retired_included_codes
    assert len(retired_included_codes) > len(active_codes)
    assert len(retired_included_codes & retired_codes) > 0
    bounded_retired = {r.target.code for r in bounded} & retired_codes
    assert len(bounded) == 5000
    assert len(bounded_retired) > 0



@pytest.fixture
def hierarchy_db():
    con = duckdb.connect(database=":memory:")
    try:
        _make_hierarchy_db(con)
        yield con
    finally:
        con.close()


class TestEv1507HierarchyInputValidation:
    """EV1507-1 (QC-03 SKEPTIC): the hierarchy service accepted an empty or
    URI-form source and an empty code and answered success-shaped `[]` (with a
    misleading "prepared tables are stale" warning), while lookup, mapping,
    patient-friendly and resolve raise the canonical errors (QC-422/414/431).
    The EC-19 rule: every service that takes (source, code) pairs calls the two
    canonical validators.
    """

    @pytest.mark.parametrize(
        "fn", [get_parents, get_children, get_ancestors, get_descendants]
    )
    @pytest.mark.parametrize("code", ["", "   "])
    def test_empty_code_is_rejected(self, hierarchy_db, fn, code):
        with pytest.raises(ValueError, match="code must be a non-empty string"):
            fn([("ICD10CM", code)], engine=LocalDuckDBEngine(hierarchy_db))

    @pytest.mark.parametrize("source", ["", "   ", "http://hl7.org/fhir/sid/icd-10-cm", "urn:oid:2.16.840.1.113883.6.90"])
    def test_malformed_source_is_rejected(self, hierarchy_db, source):
        engine = LocalDuckDBEngine(hierarchy_db)
        with pytest.raises(ValueError, match="source"):
            get_ancestors([(source, "E11.9")], engine=engine)
        with pytest.raises(ValueError, match="source"):
            get_code_relations([CodeRef(source=source, code="E11.9")], engine=engine, direction="parents")

    def test_unknown_well_formed_source_is_still_an_honest_empty(self, hierarchy_db):
        # The documented lookup doctrine: an unknown but well-formed SAB is a
        # not-found, not an error.
        assert get_ancestors([("NOSUCH", "E11.9")], engine=LocalDuckDBEngine(hierarchy_db)) == []

    def test_one_bad_ref_in_a_batch_fails_the_whole_call(self, hierarchy_db):
        # Same contract as lookup/mapping: malformed input is a caller error.
        with pytest.raises(ValueError, match="code must be a non-empty string"):
            get_parents([("ICD10CM", "E11.9"), ("ICD10CM", "")], engine=LocalDuckDBEngine(hierarchy_db))
