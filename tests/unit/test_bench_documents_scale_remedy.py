"""bench/documents_scale_remedy.py and bench/documents_scale_corpus.py: the remedy rule,
the reader classes, the granule cut, the leak probe, the index row, the access models and
the corpus list. No server and no spend; the SQL cases run on clickhouse-local and skip
without it."""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import documents_scale as ds
from bench import documents_scale_corpus as cf
from bench import documents_scale_remedy as rm
from server.knowledge.domain.access_list import AccessList, to_json
from tests.unit.clickhouse_local import CLICKHOUSE, run

ROWS = 1_000_000


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _CH:
    """A ClickHouse client that answers every query with `answer(sql, parameters)` and
    records its commands."""

    def __init__(self, answer: Callable[[str, dict[str, Any]], list[tuple[Any, ...]]]) -> None:
        self.answer = answer
        self.commands: list[str] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None, **_kw: Any) -> _Result:
        return _Result(self.answer(sql, parameters or {}))

    def command(self, sql: str, **_kw: Any) -> None:
        self.commands.append(sql)


def _run(
    ch: Any = None, *, corpus: cf.CorpusSpec | None = None, size: str = "full", mirror: int = ROWS
) -> ds.Run:
    options = ds.Permissioned(corpus=corpus, mirror_rows=mirror, target_rows=ROWS)
    shape = ds.SIZES[size]
    return ds.Run("http://x", {}, ch, shape, 1.0, random.Random(0), {}, permissioned=options)


def _bench(run: ds.Run, kind: cf.AccessKind = "grouped", queries: int = 3) -> rm.Bench:
    lay, readers = cf.layout(kind, ROWS)
    probes = [r for r in readers if not r.sweep]
    return rm.Bench(
        run,
        kind,
        ROWS,
        [cf.Query(str(i), f"query {i}", [float(i)]) for i in range(queries)],
        probes,
        {r.name: r.share for r in probes},
        {r.name: [(i, int(ROWS * r.share))] for i, r in enumerate(probes)},
        "",
    )


def _cell(
    remedy: rm.Remedy,
    corpus: cf.AccessKind,
    share: float,
    *,
    variant: str = "codes x3, x5",
    p95: tuple[float, float] = (100.0, 200.0),
    cpu: float = 50.0,
    recall: float | None = 1.0,
    cache: int = 0,
    reader: str = "",
    **kw: Any,
) -> rm.Cell:
    rates = [
        rm.RateRow(rate, 300, {}, ms, ms, ms, judged_p95_ms=ms)
        for rate, ms in zip(ds.RATES, p95, strict=True)
    ]
    name = reader or f"R{share * 100:g}"
    return rm.Cell(
        remedy,
        variant,
        corpus,
        name,
        share,
        cache,
        rates,
        cpu_ms=cpu,
        recall_mean=recall,
        recall_worst=recall,
        **kw,
    )


def _passing() -> list[rm.Cell]:
    """A′ passes on the grouped model at every share, A on the random one at 10%, 1%
    and 0.1%, and A at 100% on the grouped one, which stands for both."""
    return [
        *(_cell("A'", "grouped", s) for s in rm.SHARES),
        _cell("A", "grouped", 1.0),
        *(_cell("A", "random", s) for s in rm.SHARES[1:]),
    ]


def _deployment(*readers: rm.ReaderSets, rows: int = ROWS) -> rm.Distribution:
    return rm.Distribution(rows, readers)


# A reader of every row, readers of one large set at 10%, 1% and 0.1%, and random-list
# readers at the same shares, each in sets of one row.
_SHAPED = _deployment(
    rm.ReaderSets((ROWS,)),
    *(rm.ReaderSets((int(ROWS * s),)) for s in rm.SHARES[1:]),
    *(rm.ReaderSets((1,) * int(ROWS * s), random_list=True) for s in rm.SHARES[1:]),
)


def test_a_grouped_deployment_takes_a_prime_with_its_fallback() -> None:
    choice = rm.choose(_passing(), _SHAPED, cut=0.25)
    assert choice.evidence == "" and choice.blocked == []
    assert choice.remedy == {
        "ranges 10% large sets": "A'",  # a set of 100,000 rows or more
        "ranges 1%": "A'",
        "ranges 0.1%": "A'",
        "fallback 100% large sets": "A",
        "fallback 10% random lists": "A",
        "fallback 1% random lists": "A",
        "fallback 0.1% random lists": "A",
    }
    assert set(choice.why_not) == {"C", "B"}
    assert choice.why_not["C"].startswith("C: CPU does not bind (A' at most 50 ms a search")
    assert choice.why_not["B"] == "B: not measured at x1000 (no x1000 row)"
    assert choice.distribution == "deployment" and choice.final


def test_the_fallback_must_pass_on_the_random_corpus() -> None:
    cells = _passing()
    slow = next(c for c in cells if c.remedy == "A" and c.corpus == "random" and c.share == 0.01)
    slow.rates[1].judged_p95_ms = 7212.0
    choice = rm.choose(cells, _SHAPED, cut=0.25)
    assert "A'" not in choice.remedy.values()
    assert "fallback 1% random lists" in choice.blocked
    assert choice.why_not["A"] == "A: p95 at 10/s on random 1% was 7,212 ms, above 6,000 ms"
    assert choice.why_not["A'"] == "A': its fallback A fails on the random model"
    # a deployment with no reader at a fallback share still needs A at 10%, 1% and 0.1%
    grouped_only = _deployment(*(rm.ReaderSets((int(ROWS * s),)) for s in rm.SHARES[1:]))
    assert rm.choose(cells, grouped_only, cut=0.25).remedy == {}


def test_c_is_considered_only_where_cpu_binds() -> None:
    large = _deployment(rm.ReaderSets((ROWS // 10,)), rm.ReaderSets((ROWS // 1000,)))
    cells = [c for c in _passing() if not (c.remedy == "A'" and c.share == 0.1)]
    cells += [_cell("A'", "grouped", 0.1, cpu=1200.0), _cell("C", "grouped", 0.1, cpu=11.0)]
    choice = rm.choose(cells, large, cut=0.25, c_min_rows=100_000)
    # the 10% class's one set is large: C; the 0.1% class's is not, so it keeps A′
    assert choice.remedy == {"ranges 10% large sets": "C", "ranges 0.1%": "A'"}
    cells[-2].cpu_ms = 900.0
    choice = rm.choose(cells, large, cut=0.25, c_min_rows=100_000)
    assert choice.remedy == {"ranges 10% large sets": "A'", "ranges 0.1%": "A'"}
    assert choice.why_not["C"] == (
        "C: CPU does not bind (A' at most 900 ms a search; the bound is 1,000 ms)"
    )


def test_b_serves_only_random_list_readers_at_ten_percent_after_x1000() -> None:
    cells = _passing()
    for c in cells:
        if c.remedy == "A" and c.corpus == "random" and c.share in (0.1, 0.01):
            c.recall_mean = 0.9  # A misses at 10% and 1% on random lists
    b = [_cell("B", "random", s, variant="post-filter x100") for s in (0.1, 0.01)]
    choice = rm.choose(cells + b, _SHAPED, cut=0.25)
    assert "B" not in choice.remedy.values()
    assert choice.why_not["B"] == "B: not measured at x1000 (no x1000 row)"
    x1000 = _cell("B", "random", 0.1, variant="x1000", reader="R10")
    choice = rm.choose([*cells, *b, x1000], _SHAPED, cut=0.25)
    assert choice.remedy["fallback 10% random lists"] == "B"
    # never below 10%, however well B does there
    assert "fallback 1% random lists" in choice.blocked


def test_random_vectors_choose_nothing() -> None:
    assert rm.evidence_of(_run()) == "not evidence: random vectors"
    spec = cf.CorpusSpec("c", "m", 4, 10, {"f": "0"})
    assert rm.evidence_of(_run(corpus=spec, size="fifth")) == "not evidence: below the target size"
    assert rm.evidence_of(_run(corpus=spec, mirror=ROWS - 1)) == (
        "not evidence: below the target size"
    )
    assert rm.evidence_of(_run(corpus=spec)) == ""
    for reason in ("not evidence: random vectors", "not evidence: below the target size"):
        cells = _passing()
        for c in cells:
            c.evidence = reason
        choice = rm.choose(cells, _SHAPED, cut=0.25)
        assert choice.remedy == {} and choice.blocked == [] and choice.evidence == reason


def test_a_leaking_remedy_is_never_chosen() -> None:
    cells = _passing()
    cells[1].leaked = True  # A′ at 10%
    choice = rm.choose(cells, _SHAPED, cut=0.25)
    assert "A'" not in choice.remedy.values()
    assert choice.why_not["A'"] == "A': a planted row reached a reader its filter must refuse"


def test_cache_changed_results_rows_are_not_chosen() -> None:
    off = _cell("A'", "grouped", 0.1, cpu=40.0)
    on = _cell("A'", "grouped", 0.1, cpu=10.0, cache=1, cache_changed_results=True)
    cell, _why = rm._Rows([off, on]).passes("A'", "grouped", 0.1)
    assert cell is off
    on.cache_changed_results = False
    assert rm._Rows([off, on]).passes("A'", "grouped", 0.1)[0] is on
    # with only the changed row passing, nothing passes
    off.recall_mean = 0.5
    on.cache_changed_results = True
    assert rm._Rows([off, on]).passes("A'", "grouped", 0.1)[0] is None


def test_reader_classes_follow_the_distribution() -> None:
    rows = 1_500_000
    three = rm.ReaderSets((5_000, 5_000, 5_000), count=4)
    scattered = rm.ReaderSets((1,) * 9_000, count=2, random_list=True)
    classes = rm.reader_classes(_deployment(three, scattered, rows=rows), 0.25, c_min_rows=100)
    assert classes == [
        rm.ReaderClass("fallback", 0.01, 2, True, False),
        rm.ReaderClass("ranges", 0.01, 4, False, True),
    ]


def test_the_granule_cut_is_interpolated_between_bracketing_sweep_points() -> None:
    # (granule share, A′ CPU, A CPU): A′ crosses A between 0.1 and 0.3
    points = [(0.3, 120.0, 100.0), (0.01, 5.0, 100.0), (0.1, 20.0, 100.0), (0.6, 300.0, 100.0)]
    assert rm.granule_cut(points) == pytest.approx(0.26)


def test_no_crossing_gives_one() -> None:
    assert rm.granule_cut([(0.01, 5.0, 100.0), (0.9, 99.0, 100.0)]) == 1.0
    cells = [
        _cell(remedy, "grouped", 0.01, reader="S4", cpu=cpu, sweep=True, granule_share=g)
        for remedy, cpu, g in (("A'", 5.0, 0.01), ("A", 100.0, None))
    ]
    assert rm._cut(cells) == (
        1.0,
        "A' stays cheaper than A at every swept granule share: the cut is 1.0",
    )


def test_multipliers_keep_the_shortlist_floor() -> None:
    # LIMIT 10 at x3 or x5 would rescore 30 or 50 rows: the 90-row floor sends both alike
    assert dict(rm.codes(3))["vector_search_index_fetch_multiplier"] == pytest.approx(9.05)
    assert dict(rm.codes(5)) == dict(rm.codes(3))
    assert dict(rm.codes(30))["vector_search_index_fetch_multiplier"] == 30
    names = [v.name for v in rm.variants("grouped", ROWS) if v.remedy == "A"]
    assert names == ["exact", "codes x3, x5", "codes x10", "codes x30", "codes x100"]


def test_a_planted_row_returned_to_another_reader_fails_the_leg(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    b = _bench(_run(_CH(lambda sql, p: [(0,)])))
    reader = b.readers[1]

    def send(*_a: Any, **_kw: Any) -> rm.Sent:
        # query 2 returns its planted row, which only the leak principal may read
        return rm.Sent([1.0], results={0: {5: 0.1}, 2: {b.planted(2): 0.0}}, leaked={2})

    monkeypatch.setattr(rm, "send_statements", send)
    monkeypatch.setattr(rm, "flush_logs", lambda ch, log: None)
    monkeypatch.setattr(rm, "logged", lambda ch, comment, since: dict.fromkeys(_LOGGED, 1.0))
    cell, _sent = rm.measure_cell(b, rm.variants("grouped", ROWS)[1], reader, 0)
    line = f"LEAK A codes x3, x5 grouped {reader.name} 2"
    assert cell.leaked and b.leaks == [line] and line in capsys.readouterr().out

    # the leg's row misses on it, so the run exits 1
    def measure(run: ds.Run, kind: str, spec: Any, cells: list[rm.Cell], save: Any) -> rm.Bench:
        cells.append(cell)
        return b

    monkeypatch.setattr(rm, "measure_model", measure)
    monkeypatch.setattr(rm, "index_row", lambda run, workers: {"misses": []})
    monkeypatch.setattr(rm.cf, "stage", lambda ch, spec: 0)
    monkeypatch.setattr(rm.cf, "require_rows", lambda *a: None)
    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    run = _run(b.run.ch)
    run.tokens = ds.Tokens(ops={"Authorization": "Bearer t"})
    run.permissioned = ds.Permissioned(access=("grouped",), mirror_rows=ROWS)
    result: dict[str, Any] = {"legs": {}}
    assert ds.run_legs(run, ["permissioned"], str(tmp_path / "r.json"), result) == 1
    assert result["legs"]["permissioned"]["misses"] == [line]
    assert "DROP DATABASE IF EXISTS bench_remedy SYNC" in b.run.ch.commands


_LOGGED = ("statements", "p50_ms", "p95_ms", "cpu_us", "bytes", "rows", "marks")
_LOGGED += ("graph", "misses", "no_graph")


def test_a_failed_positive_control_marks_the_remedy_not_evidence() -> None:
    b = _bench(_run(_CH(lambda sql, p: [(b.planted(0),), (7,)])), queries=2)
    a_codes = rm.variants("grouped", ROWS)[1]
    assert rm.control(b, a_codes, 1) == "query 1 returned 1000001 first"
    found = iter([[(b.planted(0),)], [(b.planted(1),)]])
    b.run.ch = _CH(lambda sql, p: next(found))
    assert rm.control(b, a_codes, 1) == ""

    cells = _passing()
    rm._not_evidence(cells, "random", "A", "query 1 returned 7 first")
    marked = [c for c in cells if c.evidence]
    assert {(c.remedy, c.corpus) for c in marked} == {("A", "random")}
    choice = rm.choose(cells, _SHAPED, cut=0.25)
    assert choice.remedy == {}
    assert choice.evidence.startswith("not evidence: the leak probe cannot see this remedy's rows")
    # the control reads the variant with the fewest candidates, and x1000 apart
    controlled = rm._controlled(rm.variants("grouped", ROWS))
    assert [(v.remedy, v.name) for v in controlled] == [
        ("A", "codes x3, x5"),
        ("A'", "codes x3, x5"),
        ("C", "graph per large set"),
        ("B", "post-filter x10"),
        ("B", "x1000"),
    ]


def test_shares_off_target_refuse_the_run() -> None:
    _lay, readers = cf.layout("grouped", 100_000)
    r1 = next(r for r in readers if r.name == "R1")
    ch = _CH(lambda sql, p: [(100_000, 1_070)])
    with pytest.raises(SystemExit, match=r"R1 reads 1\.07% of rows; the model asks for 1\.00%"):
        cf.assert_shares(ch, "t", [r1])
    assert cf.assert_shares(_CH(lambda sql, p: [(100_000, 1_010)]), "t", [r1]) == {"R1": 0.0101}


def test_b_x1000_without_the_raised_cap_is_not_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not rm.x1000_cap_taken(_CH(lambda sql, p: [(1000,)]))
    assert rm.x1000_cap_taken(_CH(lambda sql, p: [(rm.X1000_CAP,)]))
    b = _bench(_run(_CH(lambda sql, p: [(1000,)])), "random")
    cells: list[rm.Cell] = []
    x1000 = [v for v in rm.variants("random", ROWS) if v.name == "x1000"]
    rm._measure_variants(b, x1000, cells, cells.append)
    assert [(c.reader, c.evidence, c.rates) for c in cells] == [
        (r.name, rm.NO_CAP, []) for r in b.readers
    ]
    choice = rm.choose([*_passing(), *cells], _SHAPED, cut=0.25)
    assert choice.why_not["B"] == (
        "B: not measured at x1000 (the server did not take max_limit_for_vector_search_queries)"
    )
    # with the cap taken, a statement that searched no graph scanned past it: not measured
    logged = {**dict.fromkeys(_LOGGED, 4.0), "no_graph": 1.0}
    monkeypatch.setattr(rm, "send_statements", lambda *a, **kw: rm.Sent([1.0]))
    monkeypatch.setattr(rm, "flush_logs", lambda ch, log: None)
    monkeypatch.setattr(rm, "logged", lambda ch, comment, since: logged)
    scanned, _sent = rm.measure_cell(b, x1000[0], b.readers[0], 0)
    assert scanned.evidence == (
        "not measured: 1 of 4 statements at 1/s searched no graph (the engine scanned past "
        "its candidate cap)"
    )
    assert rm.x1000_missing([scanned]) == scanned.evidence


def test_the_index_row_misses_when_a_statement_searched_no_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("vector_search_status"):
            return httpx.Response(200, json={"eligible": True, "serving": True})
        return httpx.Response(200, json={"results": []})

    transport = httpx.MockTransport(answer)
    client, async_client = httpx.Client, httpx.AsyncClient
    monkeypatch.setattr(rm.httpx, "Client", lambda **kw: client(transport=transport, **kw))
    monkeypatch.setattr(
        rm.httpx, "AsyncClient", lambda **kw: async_client(transport=transport, **kw)
    )

    async def loop(
        total: int, rate: float, cap: int, one: Callable[[int], Awaitable[None]]
    ) -> tuple[int, float]:
        for i in range(total):
            await one(i)
        return 0, 0.0

    monkeypatch.setattr(rm, "open_loop", loop)
    monkeypatch.setattr(rm, "flush_logs", lambda ch, log: None)
    run = _run(_CH(lambda sql, p: [(60, 3)]))
    row = rm.index_row(run, {rm.INDEX_WORKER})
    assert row["misses"] == ["index not used: 3 of 60 statements searched no graph"]
    # the method is set back once the row is measured
    assert paths[-1] == "/v1/knowledge.vector_search_set"
    run.ch = _CH(lambda sql, p: [(60, 0)])
    assert rm.index_row(run, {rm.INDEX_WORKER})["misses"] == []
    assert "not registered" in rm.index_row(run, set())["not_built"]


def _listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes) -> str:
    """A corpus list of one corpus whose one file holds `body`; its digest."""
    digest = hashlib.sha256(body).hexdigest()
    spec = {"name": "tiny", "model": "m", "dims": 4, "rows": 10, "files": {"f.parquet": digest}}
    listing = tmp_path / "corpora.json"
    listing.write_text(json.dumps({"corpora": [spec]}))
    monkeypatch.setattr(cf, "CORPORA_FILE", listing)
    cf.corpora.cache_clear()
    return digest


def test_an_unlisted_corpus_or_a_wrong_digest_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = cf.corpora()["encyclopedia-1536"]  # the committed list parses
    assert (listed.dims, listed.rows, len(listed.files)) == (1536, 1_000_000, 26)
    assert set(listed.columns) == set(cf.FIELDS)
    digest = _listed(tmp_path, monkeypatch, b"the listed bytes")
    try:
        with pytest.raises(SystemExit, match="corpus other is not listed"):
            cf.check("other", tmp_path)
        with pytest.raises(SystemExit, match="f.parquet is not in"):
            cf.check("tiny", tmp_path)
        (tmp_path / "f.parquet").write_bytes(b"other bytes")
        with pytest.raises(SystemExit, match=f"the list says {digest}"):
            cf.check("tiny", tmp_path)
        (tmp_path / "f.parquet").write_bytes(b"the listed bytes")
        assert cf.check("tiny", tmp_path).name == "tiny"
    finally:
        cf.corpora.cache_clear()


def test_a_corpus_smaller_than_the_target_is_refused() -> None:
    spec = cf.CorpusSpec("tiny", "m", 4, 10, {"f.parquet": "0"})
    with pytest.raises(SystemExit, match="holds 999 rows outside the hold-out; --mirror-rows"):
        cf.require_rows(_CH(lambda sql, p: [(999,)]), spec, 1000, "--mirror-rows")
    cf.require_rows(_CH(lambda sql, p: [(1000,)]), spec, 1000, "--mirror-rows")


def test_the_mirror_row_sql_matches_to_json_parts() -> None:
    # The SQL is the head, the emails, the middle, the groups and the tail of `to_json`'s
    # own rendering: joined around two compact arrays they are `to_json` again.
    head, middle, tail = cf._access_json_parts()
    emails, groups = ("a@example.com", "b@example.com"), ("team-1@example.com",)
    rendered = head + json.dumps(list(emails)) + middle + json.dumps(list(groups)) + tail
    assert rendered.replace(", ", ",") == to_json(AccessList(emails=emails, groups=groups))


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_mirror_row_sql_matches_to_json() -> None:
    emails = ["b@example.com", "a@example.com", "b@example.com"]
    groups = ["team-2@example.com", "all@example.com"]
    sql = "SELECT " + cf.access_json_sql("{e:Array(String)}", "{g:Array(String)}") + " AS j"
    (row,) = run([], sql, {"e": emails, "g": groups})
    assert row["j"] == to_json(AccessList(emails=tuple(emails), groups=tuple(groups)))


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("kind", cf.ACCESS_KINDS)
def test_each_reader_reads_its_share_to_one_row(kind: cf.AccessKind) -> None:
    rows = 1_000_000  # the grouped model's small rows split evenly over its 1,000 teams
    lay, readers = cf.layout(kind, rows)
    counted = ", ".join(
        f"countIf(hasAny(acl_keys, {{k{i}:Array(String)}})) AS n{i}" for i in range(len(readers))
    )
    sql = (
        f"SELECT count() AS total, uniqExact(set_id) AS sets, {counted} FROM (SELECT "
        f"{lay.keys} AS acl_keys, {lay.set_id} AS set_id FROM (SELECT number AS r "
        f"FROM numbers({rows})))"
    )
    (row,) = run([], sql, {f"k{i}": list(r.keys) for i, r in enumerate(readers)})
    assert row["total"] == rows
    for i, r in enumerate(readers):
        assert abs(int(row[f"n{i}"]) - r.share * rows) <= 1, r.name
    # a grouped row is in one of 1,003 sets; most random-list rows are a set of their own
    assert int(row["sets"]) == 1003 if kind == "grouped" else int(row["sets"]) > 0.7 * rows
