"""bench/content_scale.py and bench/content_scale_run.py: the plan of each rung, a hosted
rung refused before anything is created, the vector-growth leg on small real and generated
vectors, the judge's exit codes on merged results files, and rung L's share grants and
result rows from stubbed searches. No server and no spend."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from bench import content_scale as cli
from bench import content_scale_corpus as corpus
from bench import content_scale_gates as gates
from bench import content_scale_load as load
from bench import content_scale_run as run
from server.knowledge.domain.content_seal import doc_address
from tests.unit.test_bench_content_scale_gates import passing_model, passing_results


def test_plan_names_what_each_rung_judges_holds_and_points_to(capsys) -> None:
    assert cli.main(["plan", "--rung", "H3"]) == 0
    out = capsys.readouterr().out

    assert "starts: no, rung H3 needs" in out
    assert "leakage cases: " + "; ".join(gates.RUNGS["H3"].leakage) in out

    assert cli.main(["plan", "--rung", "H1"]) == 0
    out = capsys.readouterr().out
    assert f"held back: permissions, until the build has {gates.PERMISSION_FEEDS.label}" in out

    assert cli.main(["plan"]) == 0
    out = capsys.readouterr().out
    assert "starts: yes" in out
    assert "reported by bench/prefix_dims.py: dimensions" in out


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        ([], "name their endpoints"),
        (["--writer", "w:1", "--search", "s:1"], "the spend's approval"),
        (["--writer", "w:1", "--search", "s:1", "--approve-spend"], "not in this harness yet"),
    ],
)
def test_a_hosted_rung_is_refused_before_anything_is_created(
    tmp_path, capsys, monkeypatch, extra, why
) -> None:
    def no_run(args: Any) -> None:
        raise AssertionError("a refused rung runs nothing")

    monkeypatch.setattr(run, "rung_l", no_run)
    out = tmp_path / "h1.json"

    assert cli.main(["run", "--rung", "H1", "--out", str(out), *extra]) == 2

    assert why in capsys.readouterr().err
    assert not out.exists()


def test_rung_l_runs_and_writes_its_results(tmp_path, monkeypatch) -> None:
    async def rung_l(args: Any) -> dict[str, Any]:
        return {"rung": "L", "searches": [], "documents": args.documents}

    monkeypatch.setattr(run, "rung_l", rung_l)
    out = tmp_path / "l.json"

    assert cli.main(["run", "--out", str(out), "--documents", "10"]) == 0
    assert json.loads(out.read_text()) == {"rung": "L", "searches": [], "documents": 10}


def test_judge_merges_results_files_and_exits_on_the_rungs_verdict(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(gates.Need, "held", lambda self: self.module is not None)
    results = passing_results()
    first = {k: results[k] for k in ("searches", "ingesting")}
    second = {k: v for k, v in results.items() if k not in first}
    second["searches"] = []
    paths = []
    for name, part in (("a", first), ("b", second)):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(part))
        paths += ["--results", str(path)]
    model = tmp_path / "model.json"
    model.write_text(json.dumps(passing_model()))
    empty = tmp_path / "empty.json"
    empty.write_text("{}")

    assert cli.main(["judge", *paths, "--model", str(model)]) == 0
    assert cli.main(["judge", "--results", str(empty), "--model", str(model)]) == 1
    assert cli.main(["judge", *paths]) == 1  # no model: the lines it gives fail


def test_merged_joins_list_sections_and_takes_the_last_of_any_other(tmp_path) -> None:
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps({"searches": [1], "cost": {"x": 1}}))
    b.write_text(json.dumps({"searches": [2], "cost": {"y": 2}}))

    assert cli.merged([str(a), str(b)]) == {"searches": [1, 2], "cost": {"y": 2}}


def test_the_rig_fits_real_and_generated_vectors(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "REAL_SIZES", (100, 200, 400, 1000))
    monkeypatch.setattr(cli, "HELD_OUT", 1500)
    monkeypatch.setattr(cli, "GENERATOR_SIZES", (200, 600, 2000))
    monkeypatch.setattr(cli.fits, "RESAMPLES", 50)
    spec = corpus.Spec(seed=9, dims=24, topics=32)
    real = np.concatenate([corpus.document_vectors(spec, d) for d in range(250)])[:1600]
    vectors, queries = tmp_path / "v.npy", tmp_path / "q.npy"
    np.save(vectors, real)
    np.save(queries, np.asarray([q.vector for q in corpus.queries(spec, 8)]))
    out = tmp_path / "rig.json"

    assert (
        cli.main(
            ["rig", "--vectors", str(vectors), "--real-queries", str(queries), "--queries", "8",
             "--out", str(out)]
        )
        == 0
    )  # fmt: skip

    found = json.loads(out.read_text())
    assert found["spec"]["dims"] == 24
    [calibrated, *figures] = found["generator_check"]
    assert calibrated["name"] == "calibrated below the held-out size"
    assert calibrated["detail"] == "calibrated on [100, 200, 400, 1000]; held out 1500"
    assert [f["name"] for f in figures] == list(cli.fits.GENERATOR_FIGURES)
    fit = found["vector_growth"]["fit"]
    assert fit["figure"] == "rows for recall 0.95"
    sources = {p[0] for p in fit["points"]}
    passed = all(c["verdict"] == "pass" for c in found["generator_check"])
    assert sources == ({"real", "generator"} if passed else {"real"})
    assert sorted(p[1] for p in fit["points"] if p[0] == "real") == [100, 200, 400, 1000, 1500]


def test_the_rig_needs_the_real_queries_with_the_real_vectors(tmp_path) -> None:
    with pytest.raises(SystemExit, match="go together"):
        cli.main(["rig", "--vectors", str(tmp_path / "v.npy"), "--out", str(tmp_path / "o")])


def test_the_rigs_generated_vectors_are_the_corpuss() -> None:
    spec = corpus.Spec(seed=2, dims=12, topics=4, words=3)

    values, scales = cli._generated(spec, 30)

    rows = np.concatenate([d.vectors for d in corpus.documents(spec, 0, 10)])[:30]
    want_values, want_scales = corpus.int8_rows(rows)
    assert np.array_equal(values, want_values)
    assert np.array_equal(scales, want_scales)


def test_grants_read_their_share_of_each_classs_namespaces() -> None:
    spec = corpus.Spec(seed=4, dims=8, topics=16, words=2)
    total = 40_000
    layout = corpus.Layout("fixed", total)
    counts = [len(corpus.document_vectors(spec, d)) for d in range(total)]

    grants = run.draw_grants(layout, counts, seed=1)

    for cls, namespaces in run.SCOPES.items():
        inside = sum(n for d, n in enumerate(counts) if load.namespace_of(d) in namespaces)
        assert grants[cls][1.0] is None
        for share in gates.SHARES[1:]:
            groups = set(grants[cls][share])
            held = sum(
                n
                for d, n in enumerate(counts)
                if load.namespace_of(d) in namespaces and layout.group_of(d) in groups
            )
            assert abs(held - share * inside) <= corpus.SHARE_TOLERANCE * share * inside
    names = [c.name for c in run.cases(grants)]
    assert len(names) == len(run.SCOPES) * len(gates.SHARES)
    assert "org@0.001" in names


def test_the_truths_chunks_are_the_loaders() -> None:
    spec = corpus.Spec(seed=4, dims=8, topics=16, words=2)
    layout = corpus.Layout("fixed", 20)

    entries = {n: SimpleNamespace(ns_id=100 + i) for i, n in enumerate(load.NAMESPACES)}

    chunks = [c for batch in run.chunks(spec, layout, 20, entries) for c in batch]

    docs = list(corpus.documents(spec, 0, 20))
    assert [c.id for c in chunks] == [
        load.chunk_id(d.index, i) for d in docs for i in range(len(d.texts))
    ]
    assert [c.key for c in chunks] == [
        (100 + d.index % len(load.NAMESPACES), doc_address(d.uri), 0, i)
        for d in docs
        for i in range(len(d.texts))
    ]
    assert all(c.namespace == load.namespace_of(c.id // load.CHUNK_IDS) for c in chunks)
    assert all(c.group == layout.group_of(c.id // load.CHUNK_IDS) for c in chunks)
    # Every ladder document is access-listed: the term statistics count none of them.
    assert not any(c.counted for c in chunks)


async def test_a_search_cell_reports_recall_times_and_reads(monkeypatch) -> None:
    pages = iter(
        [
            # query 0: the early page differs from the complete one
            load.Searched(list(range(9, -1, -1)), 30.0, 0, load.Reads(1, 10, 0.1, 1)),
            load.Searched(list(range(10)), 100.0, 0, load.Reads(2, 20, 0.2, 2)),
            # query 1: short, with no coverage note
            load.Searched([1, 2], 40.0, 0, load.Reads(1, 10, 0.1, 1)),
            load.Searched([1, 2], 200.0, 0, load.Reads(4, 40, 0.4, 4)),
        ]
    )
    caches: list[load.Cache] = []

    async def measured(search: Any, servers: Any, cache: load.Cache) -> load.Searched:
        caches.append(cache)
        return next(pages)

    monkeypatch.setattr(load, "measured", measured)
    monkeypatch.setattr(run, "_last_ms", lambda shape, stage: 10.0)
    queries = corpus.queries(corpus.Spec(dims=8, words=2), 2)
    truth = [list(range(10)), list(range(10))]

    row = await run.search_cell(
        "one", 0.1, [1, 2], load.Cache.COLD, queries, truth, [], gates.LAYOUTS[0]
    )

    assert caches == [load.Cache.COLD] * 4
    assert row["recall"] == pytest.approx(0.6)
    assert row["first_page_recall"] == pytest.approx(0.6)
    assert row["late_change_share"] == 0.5
    assert row["unmarked_short"] == 1
    assert row["bytes"] == 30 and row["gets"] == 3 and row["statements"] == 3
    assert row["complete_ms"] == pytest.approx(150.0)
    assert row["first_result_ms"] == pytest.approx(130.0)
    assert row["first_page_ms"] == pytest.approx(35.0)
    assert (row["class"], row["share"], row["cache"], row["layout"]) == (
        "one",
        0.1,
        "cold",
        gates.LAYOUTS[0],
    )
    # The row is what the gates read.
    results = {"searches": [row]}
    assert gates._rows(results, "one", 0.1, "cold") == [row]


class Client:
    def __init__(self, server: str) -> None:
        self.server = server

    async def query_all(self, sql: str) -> list[dict[str, str]]:
        assert "serverUUID()" in sql
        return [{"id": self.server}]


async def test_a_searchs_reads_are_summed_on_every_server_once(monkeypatch) -> None:
    clients = {"search": Client("a"), "writer": Client("a")}

    async def search_client(shard: int) -> Client:
        return clients["search"]

    async def writer_client(shard: int) -> Client:
        return clients["writer"]

    monkeypatch.setattr(run.content_directory, "search_client", search_client)
    monkeypatch.setattr(run.content_directory, "writer_client", writer_client)
    cell = Client("b")

    # Two endpoints of one server, as the shard's services and a cell may be.
    assert await run.reached(3, cell) == [clients["search"], cell]
    clients["writer"] = Client("c")
    assert await run.reached(3, cell) == [clients["search"], clients["writer"], cell]
