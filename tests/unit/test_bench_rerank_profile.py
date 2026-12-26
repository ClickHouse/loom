"""bench/rerank_profile.py: the percentiles and the timeout rule, the excerpts it sends,
the timing of one head against a scripted endpoint, and what a run refuses, sends and
records, with no server, endpoint or network.

A defect these fail on: an interpolated or maximum p95, a timeout rounded down, warm-up
calls counted, a concurrent call timed from before its turn or more calls in flight than
the concurrency, a body built apart from the search's (unsorted, or a `top_n` other than
the head), a failed call timed as a latency, a fetch a deployment default reranker, a
section collapse or a literal pass changes, a fetch that asks the vector leg for more
candidates than its index read takes, a run on too few queries, a head too few queries
fill found only after the smaller heads were timed, an out-of-range option, a head or
excerpt range other than the one its setting takes, an endpoint URL that carries a
credential, a plain-HTTP or tokenless endpoint off loopback sent to without
`--allow-insecure`, a token or URL printed, a report that holds query or excerpt text or
leaves out the budget its budget heads are read against, and a table line the page's
docs test cannot read."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from bench import rerank_profile as rp
from bench.scale_load import nearest_rank
from server.core.vectors.index import domain as vi
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app.knowledge_search import page_rows
from server.knowledge.app.search_legs import fused_rows
from server.knowledge.domain.chunking import chunk_context, rerank_excerpt
from server.memory.app.rerank import common_shape_body
from server.settings import Settings, settings
from tests.unit._docs_tables import table
from tests.unit.clock_fake import ManualClock

LOOM = "http://loom.example.com"
ENDPOINT = "https://reranker.example.com/rerank"
TOKEN = "profile-bearer-secret"
LOOM_KEY = "loom-api-key"
QUERY = "how long do refunds take"
# The clients a run builds, which a test hands its scripted server to.
_CLIENTS = {"Client": httpx.Client, "AsyncClient": httpx.AsyncClient}
CONTENT = "Acme refunds settle within fourteen days of the request. " * 60


def _hits(n: int) -> list[dict[str, Any]]:
    """`n` hits, each shorter than the one before."""
    return [
        {
            "title": "Acme handbook",
            "section_path": ["Billing", "Refunds"],
            "content": f"{i} {CONTENT[: 2400 - 40 * i]}",
        }
        for i in range(n)
    ]


def test_nearest_rank_takes_the_rank_without_interpolating() -> None:
    values = [float(v) for v in range(100, 0, -1)]
    assert nearest_rank(values, 0.50) == 50
    assert nearest_rank(values, 0.95) == 95
    assert nearest_rank(values, 0.07) == 7  # 0.07 * 100 is 7.000000000000001
    with pytest.raises(ValueError):
        nearest_rank([], 0.95)


def test_the_timeout_is_one_and_a_half_p95_rounded_up_to_ten_ms() -> None:
    assert rp.timeout_for(336) == 0.51
    assert rp.timeout_for(100) == 0.15
    assert rp.timeout_for(101) == 0.16


def test_a_hit_becomes_the_excerpt_the_search_sends() -> None:
    [hit] = _hits(1)
    context = chunk_context("Acme handbook", "", "Billing > Refunds")
    assert rp.excerpts([hit], 800) == [rerank_excerpt(context, hit["content"], 800)]
    assert len(rp.excerpts([hit], 800)[0]) == 800


def test_queries_are_read_from_lines_or_a_beir_file(tmp_path: Path) -> None:
    plain = tmp_path / "queries.txt"
    plain.write_text("# a comment\nrefund time\n\nregion list\n")
    assert rp.read_queries(plain) == ["refund time", "region list"]
    beir = tmp_path / "queries.jsonl"
    beir.write_text('{"_id": "q1", "text": "refund time"}\n\n{"_id": "q2", "text": "regions"}\n')
    assert rp.read_queries(beir) == ["refund time", "regions"]


def _endpoint(
    clock: ManualClock, seen: list[dict[str, Any]], reply: Callable[[int], Any]
) -> httpx.MockTransport:
    """An endpoint that answers each call `reply(call number)` after 200 ms of `clock`."""

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        clock.advance(0.2)
        return httpx.Response(200, json=reply(len(seen)))

    return httpx.MockTransport(handle)


def _time(
    transport: httpx.MockTransport, clock: ManualClock, head: int, warm: int, concurrency: int = 1
) -> rp.HeadRow:
    batches = [(f"{QUERY} {i}", rp.excerpts(_hits(head), 4000)) for i in range(100)]

    async def go() -> rp.HeadRow:
        async with httpx.AsyncClient(transport=transport) as client:
            return await rp.time_head(
                client,
                ENDPOINT,
                batches,
                head,
                concurrency=concurrency,
                warm=warm,
                budget_s=1.0,
                skipped=7,
                clock=clock,
            )

    return asyncio.run(go())


def test_a_head_is_timed_over_its_calls_after_the_warm_up() -> None:
    clock, seen = ManualClock(), list[dict[str, Any]]()
    row = _time(_endpoint(clock, seen, lambda _: {"results": []}), clock, head=30, warm=2)
    assert len(seen) == 102  # the two warm-up calls, then each query once
    assert (row.queries, row.skipped, row.p50_ms, row.p95_ms) == (100, 7, 200, 200)
    assert row.pairs_per_s == round(30 * 100 / 20.0)
    assert (row.timeout_s, row.budget_head) == (0.3, row.pairs_per_s)
    # the body the search sends: the documents, given longest first, go shortest first
    sent = rp.excerpts(_hits(30), 4000)
    for body in seen:
        assert body == common_shape_body(body["query"], sent)[0]
        assert body["top_n"] == 30 and body["documents"] == sent[::-1]


class _SideBySide:
    """An endpoint on `clock` that answers each call 200 ms after it arrives, the calls in
    flight running side by side, and counts the most in flight at once."""

    def __init__(self, clock: ManualClock) -> None:
        self.clock, self.in_flight, self.most = clock, 0, 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        done = self.clock() + 0.2
        self.in_flight += 1
        self.most = max(self.most, self.in_flight)
        await asyncio.sleep(0)  # the calls let in beside this one arrive too
        self.clock.advance(max(0.0, done - self.clock()))
        self.in_flight -= 1
        return httpx.Response(200, json={"results": []})


def test_concurrent_calls_are_timed_from_their_turn_not_their_wait() -> None:
    clock = ManualClock()
    endpoint = _SideBySide(clock)
    row = _time(httpx.MockTransport(endpoint), clock, head=30, warm=0, concurrency=4)
    assert endpoint.most == 4
    # four at a time: 25 rounds of 200 ms, and each call's own 200 ms, not its wait
    assert clock() == pytest.approx(100 / 4 * 0.2)
    assert (row.p50_ms, row.p95_ms) == (200, 200)
    assert row.pairs_per_s == round(30 * 100 / clock())


@pytest.mark.parametrize(
    "answer",
    [
        lambda n: httpx.Response(500) if n == 40 else httpx.Response(200, json={"results": []}),
        lambda n: httpx.Response(200, json={"ranked": []} if n == 40 else {"results": []}),
    ],
    ids=["a 500", "no results list"],
)
def test_one_failed_call_fails_the_head_with_the_count(
    answer: Callable[[int], httpx.Response],
) -> None:
    clock, seen = ManualClock(), []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        clock.advance(0.2)
        return answer(len(seen))

    with pytest.raises(SystemExit, match="1 of 102 calls at head 30 failed"):
        _time(httpx.MockTransport(handle), clock, head=30, warm=2)


class _Wires:
    """Loom's search and the endpoint, each answering from what the test set, and the
    calls each received with their headers."""

    def __init__(
        self, hits: int = 45, search: dict[str, Any] | None = None, endpoint: str = ENDPOINT
    ) -> None:
        self.hits, self.search, self.endpoint = hits, search or {}, endpoint
        self.searches: list[dict[str, Any]] = []
        self.search_auth: set[str | None] = set()
        self.ranked: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(LOOM):
            assert request.url.path == "/v1/knowledge.search"
            self.searches.append(sent := json.loads(request.content))
            self.search_auth.add(request.headers.get("authorization"))
            results = _hits(self.hits)[: sent["top_k"]]
            return httpx.Response(200, json={"results": results, **self.search})
        assert str(request.url) == self.endpoint
        self.ranked.append(request)
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.9}]})


def _run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    wires: _Wires,
    *extra: str,
    queries: int = 100,
    url: str | None = ENDPOINT,
    token: str | None = TOKEN,
) -> int:
    for name, real in _CLIENTS.items():

        def wired(*a: Any, _real: Any = real, **kw: Any) -> Any:
            return _real(*a, transport=httpx.MockTransport(wires), **kw)

        monkeypatch.setattr(httpx, name, wired)
    for name, value in ((rp.URL_ENV, url), (rp.TOKEN_ENV, token)):
        monkeypatch.delenv(name, raising=False)
        if value is not None:
            monkeypatch.setenv(name, value)
    path = tmp_path / "queries.txt"
    path.write_text("".join(f"{QUERY} {i}\n" for i in range(queries)))
    argv = ["--base-url", LOOM, "--org", "acme", "--namespace", "docs", "--queries", str(path)]
    argv += ["--label", "small English cross-encoder", "--params-m", "22", "--precision", "int8"]
    argv += ["--cores", "16", "--placement", "dedicated", "--heads", "20,30,40", *extra]
    return rp.main(argv)


def test_a_run_fetches_unreranked_heads_and_records_timings_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wires, out = _Wires(), tmp_path / "profile.json"
    argv = ("--token", LOOM_KEY, "--budget-s", "0.5", "--out", str(out), "--markdown")
    assert _run(monkeypatch, tmp_path, wires, *argv) == 0
    assert len(wires.searches) == 100 and wires.search_auth == {f"Bearer {LOOM_KEY}"}
    fetch = {"rerank": "none", "collapse_sections": False, "literal": "off", "top_k": 40}
    fetch |= {"org": "acme", "namespace": "docs", "namespace_scope": "this"}
    assert all(body.items() >= fetch.items() for body in wires.searches)
    # the fetch asks its legs for the rows a search reranking the largest head asks for,
    # which keep the vector leg on its index read
    asked = page_rows(KnowledgeSearchInput.model_validate(wires.searches[0]), 0)
    assert asked == page_rows(KnowledgeSearchInput(org="acme", namespace="docs", query=QUERY), 40)
    per_row = settings.vector_hnsw_rescore_multiplier
    assert vi.candidate_count(fused_rows(asked), per_row) <= settings.vector_index_candidate_ceiling
    # each head: five warm-up calls, then each query once
    assert [len(json.loads(r.content)["documents"]) for r in wires.ranked[::105]] == [20, 30, 40]
    assert {r.headers["authorization"] for r in wires.ranked} == {f"Bearer {TOKEN}"}
    report = out.read_text()
    assert QUERY not in report and "Acme" not in report and "refunds" not in report
    held = json.loads(report)
    assert [row["head"] for row in held["rows"]] == [20, 30, 40]
    # the budget each row's budget head is read against is in the report
    assert held["instrument"]["budget_s"] == 0.5
    assert all(row["budget_head"] == row["pairs_per_s"] // 2 for row in held["rows"])
    printed = capsys.readouterr()
    assert TOKEN not in printed.out + printed.err and ENDPOINT not in printed.out + printed.err
    lines = [line for line in printed.out.splitlines() if line.startswith("|")]
    assert len(lines) == 3 and all(len(line.split(" | ")) == len(rp.COLUMNS) for line in lines)


def test_a_table_line_is_a_row_of_the_pages_table(tmp_path: Path) -> None:
    inst = rp.Instrument(
        model="small English cross-encoder",
        params_m=22,
        precision="int8",
        cores=16,
        placement="dedicated",
        concurrency=1,
        excerpt_chars=800,
        warm=5,
        budget_s=1.0,
        machine="aarch64",
        cpu_count=32,
        load_1m_start=0.1,
        load_1m_end=1.2,
    )
    row = rp.HeadRow(30, 120, 0, 150, 336, 190, 0.51, 190)
    page = tmp_path / "page.md"
    header = "| " + " | ".join(rp.COLUMNS) + " |\n|" + " --- |" * len(rp.COLUMNS) + "\n"
    page.write_text("# Page\n\n## Table\n\n" + header + rp.markdown_row(inst, row) + "\n")
    [parsed] = table(page, "## Table", list(rp.COLUMNS))
    assert parsed == {
        "Model": "small English cross-encoder",
        "Parameters": "22M",
        "Precision": "int8",
        "Cores": "16",
        "Placement": "dedicated",
        "Head": "30",
        "Concurrency": "1",
        "Queries": "120",
        "p50 ms": "150",
        "p95 ms": "336",
        "Pairs/s": "190",
        "Timeout s": "0.51",
    }


@pytest.mark.parametrize(
    ("url", "says"),
    [
        (None, f"set {rp.URL_ENV}"),
        ("http://user:pw@reranker.example.com/rerank", "carries a credential or a query"),
        ("http://reranker.example.com/rerank?key=pw", "carries a credential or a query"),
        ("ftp://reranker.example.com/rerank", "is not an http(s) URL"),
    ],
    ids=["unset", "userinfo", "query", "not http"],
)
def test_an_endpoint_url_is_required_and_carries_no_credential(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    url: str | None,
    says: str,
) -> None:
    wires = _Wires()
    with pytest.raises(SystemExit) as stop:
        _run(monkeypatch, tmp_path, wires, url=url)
    printed = capsys.readouterr()
    assert says in str(stop.value) and "pw" not in str(stop.value) + printed.out + printed.err
    # only a URL that carries a credential is told where a token goes
    assert (rp.TOKEN_ENV in str(stop.value)) == ("credential" in says)
    assert wires.searches == [] and wires.ranked == []


@pytest.mark.parametrize(
    ("url", "token", "says"),
    [
        ("http://reranker.example.com/rerank", TOKEN, "is plain HTTP"),
        (ENDPOINT, None, f"has no token in {rp.TOKEN_ENV}"),
    ],
    ids=["plain http", "no token"],
)
def test_an_endpoint_a_restricted_search_refuses_takes_allow_insecure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, url: str, token: str | None, says: str
) -> None:
    refused = _Wires(endpoint=url)
    with pytest.raises(SystemExit) as stop:
        _run(monkeypatch, tmp_path, refused, url=url, token=token)
    assert says in str(stop.value) and "--allow-insecure" in str(stop.value)
    assert "example.com" not in str(stop.value)
    assert refused.searches == [] and refused.ranked == []
    sent = _Wires(endpoint=url)
    assert _run(monkeypatch, tmp_path, sent, "--allow-insecure", url=url, token=token) == 0
    assert len(sent.ranked) == 3 * 105


def test_a_loopback_endpoint_takes_plain_http_and_no_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    url = "http://127.0.0.1:8080/rerank"
    wires = _Wires(endpoint=url)
    assert _run(monkeypatch, tmp_path, wires, url=url, token=None) == 0
    assert len(wires.ranked) == 3 * 105
    assert all("authorization" not in r.headers for r in wires.ranked)


def test_the_head_and_excerpt_ranges_are_the_ones_their_settings_take() -> None:
    for field, low, high in (
        ("knowledge_search_rerank_top", rp.HEAD_MIN, rp.HEAD_MAX),
        ("knowledge_search_rerank_excerpt_chars", rp.EXCERPT_MIN, rp.EXCERPT_MAX),
    ):
        for taken in (low, high):
            assert getattr(Settings(_env_file=None, **{field: taken}), field) == taken
        for refused in (low - 1, high + 1):
            with pytest.raises(ValidationError, match=field):
                Settings(_env_file=None, **{field: refused})


def test_too_few_queries_or_hits_and_an_ignored_field_refuse_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(SystemExit, match="99 queries: a row needs at least 100"):
        _run(monkeypatch, tmp_path, _Wires(), queries=99)
    short = _Wires(hits=29)
    with pytest.raises(SystemExit, match="^head 30: 0 queries have 30 hits; head 40: 0 queries"):
        _run(monkeypatch, tmp_path, short)
    assert short.ranked == [], "a head too few queries fill is refused before any call"
    with pytest.raises(SystemExit, match="ignored .*collapse_sections"):
        _run(monkeypatch, tmp_path, _Wires(search={"ignored_args": ["collapse_sections"]}))
    for bad in (
        "--min-queries=99",
        "--warm=-1",
        "--budget-s=0",
        f"--excerpt-chars={rp.EXCERPT_MIN - 1}",
        f"--excerpt-chars={rp.EXCERPT_MAX + 1}",
        f"--heads={rp.HEAD_MIN - 1},30",
    ):
        wires = _Wires()
        with pytest.raises(SystemExit):
            _run(monkeypatch, tmp_path, wires, bad)
        assert wires.searches == [], bad
