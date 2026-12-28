#!/usr/bin/env python3
"""Release-vs-release latency battery (previous tag as the control).

Recorded medterm4ds numbers do not reproduce across days (repo AGENTS.md,
"Benchmarks"): only two runs from the same session are comparable. This
driver keeps the two arms in one session and interleaves them.

Arms. ``--arm`` runs the battery once in a fresh process with one source
tree first on ``sys.path`` and writes its raw samples to JSON. The default
mode is the driver: for each round it launches the candidate and the
control as subprocesses (order flipped every round: A/B, B/A, ...), pools
the samples per probe across rounds and reports the median and spread.

The two arms share everything but the source: the interpreter and the
site-packages of this repo's ``.venv``, the UMLS database, the terminology
release stack (``~/.cache/medterm4ds/terminology/<release>/``), the env
and the thread/memory pins. Run the control from a worktree of its tag::

    git worktree add /tmp/opencode/bench/control <previous-tag>
    .venv/bin/python benchmarks/release_ab_bench.py \
        --candidate . --control /tmp/opencode/bench/control --out results.json

Probes cover the FHIR fixture battery of ``scripts/run_fhir_benchmarks.py``
(its probe functions are reused as they are) and the real-data paths the
release touched: search with and without a source filter, hierarchy
walks, code resolution, optimize and the FHIR operations over TestClient.
The ``--only`` flag selects a group.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path("data/umls_current.duckdb")
DUCKDB_MEMORY_LIMIT = "12GB"
DUCKDB_THREADS = 8
NATIVE_THREADS = 8

SNOMED = "http://snomed.info/sct"
ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"

# (mode, sources, count) over SEARCH_QUERIES
SEARCH_QUERIES = ("metformin", "chest pain", "hemoglobin a1c")
SEARCH_GRID = tuple(
    (mode, sources, count)
    for mode in ("lexical", "semantic", "hybrid", "canonical")
    for sources, count in ((None, 20), (["RXNORM"], 1), (["RXNORM"], 5), (["RXNORM"], 20))
)


def _search_probe_name(mode: str, sources, count: int) -> str:
    return f"search {mode} sources={'RXNORM' if sources else 'all'} count={count}"


# ---------------------------------------------------------------------------
# One timed probe
# ---------------------------------------------------------------------------

class Recorder:
    def __init__(self) -> None:
        self.samples: dict[str, list[float]] = {}
        self.meta: dict[str, object] = {}

    def add(self, name: str, values: list[float]) -> None:
        self.samples.setdefault(name, []).extend(values)

    def timed(self, name: str, fn, *, warmup: int, repeat: int, check=None) -> None:
        """Time ``fn`` ``repeat`` times after ``warmup`` throwaway calls.

        ``check`` receives the first result; a false return aborts the arm
        (a probe that silently answers something else is not a measurement).
        """
        first = fn()
        for _ in range(warmup - 1):
            fn()
        if check is not None and not check(first):
            raise RuntimeError(f"probe {name!r}: unexpected result {first!r}")
        values = []
        for _ in range(repeat):
            t0 = time.perf_counter()
            fn()
            values.append((time.perf_counter() - t0) * 1000.0)
        self.add(name, values)


# ---------------------------------------------------------------------------
# Probe groups
# ---------------------------------------------------------------------------

def run_fixture(rec: Recorder, repeat: int) -> None:
    """The FHIR fixture battery of scripts/run_fhir_benchmarks.py.

    The harness file is this tree's on both arms (the previous tag may not
    carry ``scripts/``); the arm's own code serves every request.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_fhir_benchmarks as rfb

    rfb.ITERATIONS = repeat
    cold = rfb.measure_cold_engine_load()
    rec.meta["fixture_cold_engine"] = cold
    with rfb.build_client() as client:
        # The probe list of rfb.main(), named by output key.
        probes = [
            ("$lookup (CS, valid SNOMED)", "fixture $lookup", rfb.probe_lookup_cs_valid),
            ("$validate-code (CS)", "fixture $validate-code", rfb.probe_validate_cs_valid),
            ("$subsumes (parent-child)", "fixture $subsumes", rfb.probe_subsumes_parent_child),
            ("$expand (filter text)", "fixture $expand filter", rfb.probe_expand_filter),
            ("$expand (?fhir_vs=isa URL)", "fixture $expand isa", rfb.probe_expand_intensional),
            ("$expand (explicit list)", "fixture $expand list", rfb.probe_expand_explicit_list),
            ("$validate-code (ValueSet)", "fixture $validate-code VS", rfb.probe_validate_vs),
            ("$translate (SNOMED->ICD-10-CM)", "fixture $translate", rfb.probe_translate_snomed_icd10),
            ("$closure (init + add)", "fixture $closure", rfb.probe_closure_init),
            ("Serialization JSON", "fixture $lookup json", rfb.probe_serialization_json),
            ("Serialization XML", "fixture $lookup xml", rfb.probe_serialization_xml),
        ]
        for _name, out, fn in probes:
            result = fn(client)
            statuses = result.get("statuses")
            if statuses and any(s >= 400 for s in statuses):
                raise RuntimeError(f"probe {out!r}: statuses {statuses}")
            rec.add(out, result["warm_samples_ms"])
    sys.path.pop(0)
    del sys.modules["run_fhir_benchmarks"]


def _sample_codes(db: Path, n: int = 5000) -> list[tuple[str, str]]:
    """``n`` real (SAB, CODE) pairs of four vocabularies, deterministic."""
    import duckdb

    con = duckdb.connect(
        str(db),
        read_only=True,
        config={"memory_limit": DUCKDB_MEMORY_LIMIT, "threads": DUCKDB_THREADS},
    )
    try:
        rows = con.execute(
            """
            SELECT SAB, CODE FROM mrconso
            WHERE SAB IN ('SNOMEDCT_US', 'ICD10CM', 'RXNORM', 'LNC')
            GROUP BY SAB, CODE
            ORDER BY hash(SAB || CODE)
            LIMIT ?
            """,
            [n],
        ).fetchall()
    finally:
        con.close()
    if len(rows) < n:
        raise RuntimeError(f"sampled {len(rows)} codes, wanted {n}")
    return [(str(s), str(c)) for s, c in rows]


def run_search(rec: Recorder, repeat: int) -> None:
    import medterm4ds as mt
    from medterm4ds.services import search as sm

    terms = mt.connect(
        DB_PATH, memory_limit=DUCKDB_MEMORY_LIMIT, threads=DUCKDB_THREADS, read_only=True
    )
    try:
        svc = sm.get_search_service()
        for mode, sources, count in SEARCH_GRID:

            def search(query, mode=mode, sources=sources, count=count):
                return svc.search(query, mode=mode, sources=sources, count=count)

            name = _search_probe_name(mode, sources, count)
            samples = []
            # Rows answered per query: an empty page is a behaviour of the
            # arm (recorded in meta "search_rows"), not a failed measurement.
            rec.meta.setdefault("search_rows", {})[name] = {
                q: len(search(q)) for q in SEARCH_QUERIES
            }  # also the warm-up before timing
            for i in range(repeat):
                t0 = time.perf_counter()
                search(SEARCH_QUERIES[i % len(SEARCH_QUERIES)])
                samples.append((time.perf_counter() - t0) * 1000.0)
            rec.add(name, samples)
    finally:
        terms.close()


def run_hierarchy(rec: Recorder, repeat: int) -> None:
    import medterm4ds as mt

    terms = mt.connect(
        DB_PATH, memory_limit=DUCKDB_MEMORY_LIMIT, threads=DUCKDB_THREADS, read_only=True
    )
    try:
        cases = [
            ("hierarchy ancestors ICD10CM E11.9 depth 40", "ICD10CM", "E11.9"),
            ("hierarchy ancestors SNOMED 44054006 depth 40", "SNOMEDCT_US", "44054006"),
        ]
        for name, source, code in cases:
            rec.timed(
                name,
                lambda s=source, c=code: terms.hierarchy(s, c, direction="ancestors", max_depth=40),
                warmup=2,
                repeat=repeat,
                check=lambda r: len(r) > 0,
            )
        rec.timed(
            "hierarchy descendants SNOMED 73211009 depth 3 limit 200",
            lambda: terms.hierarchy(
                "SNOMEDCT_US", "73211009", direction="descendants", max_depth=3, limit=200
            ),
            warmup=2,
            repeat=repeat,
            check=lambda r: len(r) == 200,
        )
    finally:
        terms.close()


def run_resolution(rec: Recorder, repeat: int) -> None:
    import medterm4ds as mt

    codes = _sample_codes(DB_PATH)
    terms = mt.connect(
        DB_PATH, memory_limit=DUCKDB_MEMORY_LIMIT, threads=DUCKDB_THREADS, read_only=True
    )
    try:
        rec.timed(
            "resolve 5000 codes",
            lambda: mt.resolve_codes(codes, terms.engine),
            warmup=1,
            repeat=min(repeat, 2),
            check=lambda r: len(r) == len(codes),
        )
    finally:
        terms.close()


def run_optimize(rec: Recorder, repeat: int) -> None:
    import logging

    import medterm4ds as mt

    # The active rule warns per source; it is logged, not measured.
    logging.getLogger("medterm4ds").setLevel(logging.ERROR)
    terms = mt.connect(
        DB_PATH, memory_limit=DUCKDB_MEMORY_LIMIT, threads=DUCKDB_THREADS, read_only=True
    )
    try:
        codes = [("SNOMEDCT_US", "44054006"), ("SNOMEDCT_US", "46635009"), ("SNOMEDCT_US", "25074002")]
        rec.timed(
            "optimize SNOMED 3 codes",
            lambda: mt.optimize_codes(codes, engine=terms.engine, source="SNOMEDCT_US"),
            warmup=1,
            repeat=repeat,
            check=lambda r: len(r.rules) >= 1,
        )
    finally:
        terms.close()


def run_fhir_real(rec: Recorder, repeat: int) -> None:
    from starlette.testclient import TestClient

    from medterm4ds.apps.fhir_api import FhirApiSettings, create_fhir_app

    settings = FhirApiSettings(
        db_path=DB_PATH.resolve(),
        memory_limit=DUCKDB_MEMORY_LIMIT,
        threads=DUCKDB_THREADS,
        prepare_cache=False,
    )
    with TestClient(create_fhir_app(settings)) as client:
        def get(path, **params):
            def _do():
                r = client.get(path, params=params, headers={"Accept": "application/fhir+json"})
                if r.status_code != 200:
                    raise RuntimeError(f"{path} {params}: {r.status_code} {r.text[:200]}")
                return r

            return _do

        def post(path, body):
            def _do():
                r = client.post(path, json=body, headers={"Accept": "application/fhir+json"})
                if r.status_code != 200:
                    raise RuntimeError(f"{path}: {r.status_code} {r.text[:200]}")
                return r

            return _do

        closure_n = [0]

        def closure():
            closure_n[0] += 1
            name = f"ab-closure-{closure_n[0]}"
            post(
                "/fhir/CodeSystem/$closure",
                {"resourceType": "Parameters", "parameter": [{"name": "name", "valueString": name}]},
            )
            return post(
                "/fhir/CodeSystem/$closure",
                {
                    "resourceType": "Parameters",
                    "parameter": [
                        {"name": "name", "valueString": name},
                        {"name": "concept", "valueCoding": {"system": SNOMED, "code": "44054006"}},
                        {"name": "concept", "valueCoding": {"system": SNOMED, "code": "73211009"}},
                    ],
                },
            )

        batch = {
            "resourceType": "Bundle",
            "type": "batch",
            "entry": [
                {"request": {"method": "GET", "url": f"CodeSystem/$lookup?system={SNOMED}&code=44054006"}}
                for _ in range(10)
            ],
        }
        probes = [
            ("$lookup SNOMED", get("/fhir/CodeSystem/$lookup", system=SNOMED, code="44054006"), 2),
            ("$search metformin", get("/fhir/CodeSystem/$search", system=SNOMED, query="metformin", count=5), 2),
            ("$expand isa SNOMED", get("/fhir/ValueSet/$expand", url=f"{SNOMED}?fhir_vs=isa/73211009"), 2),
            ("$subsumes parent-child", get("/fhir/CodeSystem/$subsumes", system=SNOMED, codeA="73211009", codeB="44054006"), 2),
            ("$subsumes depth 8", get("/fhir/CodeSystem/$subsumes", system=SNOMED, codeA="64572001", codeB="44054006"), 2),
            ("$translate SNOMED->ICD-10-CM", get("/fhir/ConceptMap/$translate", system=SNOMED, code="44054006", targetsystem=ICD10CM), 3),
            ("$closure add 2 concepts", closure, 2),
            ("batch 10 $lookup", post("/fhir", batch), 2),
        ]
        for name, fn, warm in probes:
            rec.timed(name, fn, warmup=warm, repeat=repeat)


def run_rest(rec: Recorder, repeat: int) -> None:
    from starlette.testclient import TestClient

    from medterm4ds.apps.api import ApiSettings, create_app

    settings = ApiSettings(
        db_path=DB_PATH.resolve(), memory_limit=DUCKDB_MEMORY_LIMIT, threads=DUCKDB_THREADS,
        prepare_cache=False,
    )
    payload = {
        "codes": [
            {"source": "ICD10CM", "code": "E11.9"},
            {"source": "SNOMEDCT_US", "code": "44054006"},
        ]
    }
    with TestClient(create_app(settings)) as client:
        def resolve():
            r = client.post("/resolve", json=payload)
            if r.status_code != 200:
                raise RuntimeError(f"/resolve {r.status_code} {r.text[:200]}")
            return r

        resolve()
        samples = []
        for _ in range(repeat):
            t0 = time.perf_counter()
            resolve()
            samples.append((time.perf_counter() - t0) * 1000.0)
        rec.add("REST /resolve 2 codes", samples)


GROUPS = ("fixture", "search", "hierarchy", "resolution", "optimize", "fhir", "rest")


def run_arm(args) -> int:
    rec = Recorder()
    repo_root = Path(args.src).resolve()
    import medterm4ds

    package_file = Path(medterm4ds.__file__).resolve()
    if repo_root / "src" not in package_file.parents:
        raise RuntimeError(f"arm imports medterm4ds from {package_file}, not {repo_root / 'src'}")
    repeat = args.repeat
    only = set(args.only.split(",")) if args.only else set(GROUPS)
    t0 = time.perf_counter()
    if "fixture" in only:
        run_fixture(rec, repeat)
    if "search" in only:
        run_search(rec, repeat)
    if "hierarchy" in only:
        run_hierarchy(rec, min(repeat, 8))
    if "resolution" in only:
        run_resolution(rec, min(repeat, 3))
    if "optimize" in only:
        run_optimize(rec, min(repeat, 2))
    if "fhir" in only:
        run_fhir_real(rec, repeat)
    if "rest" in only:
        run_rest(rec, repeat)

    from importlib.metadata import version

    rec.meta.update(
        {
            "medterm4ds_file": str(package_file),
            "medterm4ds_version": medterm4ds.__version__,
            "python": sys.version.split()[0],
            "duckdb": version("duckdb"),
            "torch": version("torch"),
            "faiss": version("faiss-cpu"),
            "numpy": version("numpy"),
            "wall_s": round(time.perf_counter() - t0, 1),
        }
    )
    Path(args.out).write_text(json.dumps({"samples": rec.samples, "meta": rec.meta}))
    print(f"[arm {args.arm}] {len(rec.samples)} probes in {rec.meta['wall_s']} s -> {args.out}")
    return 0


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

def _git(*args: str, cwd: Path) -> str:
    return subprocess.check_output(["git", *args], cwd=str(cwd), text=True).strip()


def _spread(values: list[float]) -> tuple[float, float]:
    s = sorted(values)
    return (
        s[int(0.25 * (len(s) - 1))],
        s[int(0.75 * (len(s) - 1))],
    )


def run_driver(args) -> int:
    arms = {"candidate": Path(args.candidate).resolve(), "control": Path(args.control).resolve()}
    scratch = Path(args.scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    env_base = dict(os.environ)
    env_base["MEDTERM4DS_NATIVE_THREADS"] = str(NATIVE_THREADS)
    for k in ("MEDTERM4DS_SEARCH_INDEX_DIR", "MEDTERM4DS_EMBEDDING_MODEL_DIR",
              "MEDTERM4DS_CANONICAL_PATH", "MEDTERM4DS_CANONICAL_INDEX", "MEDTERM4DS_CANONICAL_META",
              "MEDTERM4DS_CACHE_DIR", "MEDTERM4DS_TERMINOLOGY_RELEASE", "MEDTERM4DS_TERMINOLOGY_DIR"):
        env_base.pop(k, None)

    pooled: dict[str, dict[str, list[float]]] = {a: {} for a in arms}
    metas: dict[str, dict] = {}
    failures: list[str] = []
    for rnd in range(1, args.rounds + 1):
        order = list(arms) if rnd % 2 else list(reversed(arms))
        for arm in order:
            out = scratch / f"{arm}-{rnd}.json"
            env = dict(env_base, PYTHONPATH=str(arms[arm] / "src"))
            cmd = [
                sys.executable, str(Path(__file__).resolve()), "--arm", arm,
                "--src", str(arms[arm]), "--out", str(out),
                "--repeat", str(args.repeat), "--scratch", str(scratch),
            ]
            if args.only:
                cmd += ["--only", args.only]
            for attempt in (1, 2):
                t0 = time.perf_counter()
                proc = subprocess.run(cmd, env=env, cwd=str(args.cwd), capture_output=True, text=True)
                if proc.returncode == 0:
                    break
                sys.stderr.write(f"[round {rnd} {arm}] attempt {attempt} failed ({proc.returncode})\n{proc.stderr[-2000:]}\n")
            else:
                failures.append(f"round {rnd} {arm}")
                continue
            data = json.loads(out.read_text())
            metas[arm] = data["meta"]
            metas[arm]["round_s"] = round(time.perf_counter() - t0, 1)
            for name, values in data["samples"].items():
                pooled[arm].setdefault(name, []).extend(values)
            print(f"[round {rnd} {arm}] ok in {metas[arm]['round_s']} s", flush=True)
    if failures:
        sys.stderr.write(f"failed arms: {failures}\n")

    names = sorted(set(pooled["candidate"]) | set(pooled["control"]))
    rows = []
    for name in names:
        row = {"probe": name}
        for arm in arms:
            v = pooled[arm].get(name, [])
            row[arm] = {
                "median_ms": round(statistics.median(v), 3) if v else None,
                "q1_ms": round(_spread(v)[0], 3) if v else None,
                "q3_ms": round(_spread(v)[1], 3) if v else None,
                "n": len(v),
            }
        c, k = row["candidate"]["median_ms"], row["control"]["median_ms"]
        row["ratio"] = round(c / k, 3) if c and k else None
        rows.append(row)
    report = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "candidate_head": _git("rev-parse", "--short", "HEAD", cwd=arms["candidate"]),
        "control_head": _git("rev-parse", "--short", "HEAD", cwd=arms["control"]),
        "rounds": args.rounds,
        "repeat": args.repeat,
        "order": "A/B, B/A, ... (candidate first in odd rounds)",
        "env": {
            "MEDTERM4DS_NATIVE_THREADS": NATIVE_THREADS,
            "duckdb_threads": DUCKDB_THREADS,
            "duckdb_memory_limit": DUCKDB_MEMORY_LIMIT,
            "db": str(DB_PATH),
        },
        "machine": {
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "loadavg_1m_start": os.getloadavg()[0],
        },
        "arms": metas,
        "rows": rows,
        "failures": failures,
    }
    Path(args.out).write_text(json.dumps(report, indent=1))
    print(f"wrote {args.out}: {len(rows)} probes, {len(failures)} failed arm runs")
    return 1 if failures else 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--candidate", default=".", help="source tree of the release under test")
    p.add_argument("--control", help="worktree of the previous tag")
    p.add_argument("--out", default="release_ab_results.json")
    p.add_argument("--scratch", default="/tmp/opencode/bench/arms")
    p.add_argument("--cwd", default=".", help="where the arms run (holds data/umls_current.duckdb)")
    p.add_argument("--rounds", type=int, default=5)
    p.add_argument("--repeat", type=int, default=15)
    p.add_argument("--only", default="", help="comma list of: " + ",".join(GROUPS))
    p.add_argument("--arm", help=argparse.SUPPRESS)
    p.add_argument("--src", help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.arm:
        return run_arm(args)
    if not args.control:
        p.error("--control is required")
    return run_driver(args)


if __name__ == "__main__":
    sys.exit(main())
