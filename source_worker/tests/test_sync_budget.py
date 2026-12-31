"""A turn that paces its reader to the share a server answers: the steps it spaces,
the renewals it sends and when, a renewal the server does not answer, the upstream's
rate-limit answer it reports, a share that runs out inside a listing page read in parts,
by its rate or held back, a server without shares, and the table reader, which a share
paces only at a declared rate. Every wait is on a scripted clock."""

from __future__ import annotations

import asyncio
import bisect
import json
import random
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import pytest
from loom_source_worker import sync
from loom_source_worker.budget import FEATURE, Pacer, observation
from loom_source_worker.conformance.fake_upstream import Faults, Recorded
from loom_source_worker.conformance.harness import Subject
from loom_source_worker.conformance.spec import Conformance
from loom_source_worker.loom_client import DOCUMENT_TURNS, ToolCallerLoom
from loom_source_worker.page_step import PageStep
from loom_source_worker.readers.http_mapped import HttpSite
from loom_source_worker.service_backend import ServiceBackend
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import ReaderError, SourceReader, SyncDocument, ToolResult
from mapped_fakes import Clock, Origin, binding
from mapped_fakes import profile as mapped_profile
from table_fakes import Table, profile
from test_mapped_page_step import _IDS, _Api, _listing
from test_sync_engine import _Backend, _Clock, _refused, _Server, _Upstream
from test_sync_qualify_turn import _report
from test_table_reader import _Held, _rows
from test_table_reader import password as password  # the fixture

_THROTTLED = {"status": 429, "headers": {"retry-after": "30"}}
_BUDGET_FIELDS = ("budget_want_rps", "rate_limit_answers")
# A year or a zone offset too large for a datetime: a date parser raises OverflowError.
OUT_OF_RANGE_DATES = (
    "Mon, 01 Jan 99999999999 00:00:00 GMT",
    "Mon, 01 Jan 2026 00:00:00 +999999999999999999",
)


class _Shares(_Server):
    """`_Server` of a build that answers shares: its claims list the feature, and each
    exchange that asks for a share is answered `rps` a second for `lease_s`, a renewal's
    with the fields of `renewed` over them. With `qualify` its claims ask the turn to
    qualify its spec, and list the contract that stores the report. `at` keeps the clock
    at each request."""

    def __init__(self, clock: _Clock | Clock, rps: float = 2.0, **fields: Any) -> None:
        super().__init__(**fields)
        self.clock, self.rps, self.lease_s = clock, rps, 5.0
        self.renewed: dict[str, float] = {}
        self.qualify: dict[str, str] | None = None
        self.at: list[tuple[str, float]] = []

    async def call_tool(self, request: dict[str, Any]) -> ToolResult:
        self.at.append((request["op"].rsplit(".", 1)[-1], self.clock.t))
        return await super().call_tool(request)

    def _share(self, arguments: dict[str, Any], answer: ToolResult) -> ToolResult:
        if not answer.is_error and "budget_want_rps" in arguments:
            answer.structured["budget"] = {"rps": self.rps, "ends_in_s": self.lease_s}
        return answer

    def _claim(self, arguments: dict[str, Any]) -> ToolResult:
        answer = self._share(arguments, super()._claim(arguments))
        answer.structured["server_features"] = [FEATURE]
        if self.qualify is not None:
            answer.structured["server_features"].append(sync.CONTRACT_V2)
            answer.structured["source"]["qualify"] = self.qualify
        return answer

    def _stored(self, arguments: dict[str, Any]) -> ToolResult:
        return self._share(arguments, super()._stored(arguments))

    def _put(self, arguments: dict[str, Any]) -> ToolResult:
        return self._share(arguments, super()._put(arguments))

    def _commit(self, arguments: dict[str, Any]) -> ToolResult:
        return self._share(arguments, super()._commit(arguments))

    def _renew(self, arguments: dict[str, Any]) -> ToolResult:
        if self._lost(arguments):
            return _refused("CLAIM_LOST")
        answer = self._share(arguments, ToolResult({"source_id": "source-1"}, [], False))
        if "budget" in answer.structured:
            answer.structured["budget"] |= self.renewed
        return answer


class _Slow(_Upstream):
    """A reader whose every fetch takes `fetch_s` on the clock, and whose fetch of a
    `throttled` document, and removal check of a `throttled_removals` one, is answered
    429 with `throttle_headers`."""

    def __init__(self, documents: dict[str, str], clock: _Clock, fetch_s: float) -> None:
        super().__init__(documents, page_size=5)
        self.clock, self.fetch_s = clock, fetch_s
        self.fetched_at: list[float] = []
        self.throttled: set[str] = set()
        self.throttled_removals: set[str] = set()
        self.throttle_headers = {"Retry-After": "30"}

    def _limited(self) -> ReaderError:
        return ReaderError("rate_limited", observation=observation(429, self.throttle_headers))

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        self.fetched_at.append(self.clock.t)
        if document_id in self.throttled:
            raise self._limited()
        return await super().fetch(document_id, deadline=deadline)

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        if document_id in self.throttled_removals:
            raise self._limited()
        return await super().removed(document_id, deadline=deadline)


def _documents(count: int) -> dict[str, str]:
    return {f"doc-{n:02d}": f"text {n}" for n in range(count)}


def _holding(server: _Server, upstream: _Slow) -> None:
    """Hold each document at the revision a fetch answers, which the listing does not
    name: every document is fetched, and none is put, so no exchange renews the share
    while the reader goes through a page."""
    upstream.revisions = False
    for document_id, text in upstream.documents.items():
        server.hold(document_id, upstream.revision(document_id), text)


async def _turn(
    server: _Server, upstream: SourceReader | _Backend, clock: _Clock | Clock
) -> TurnReport:
    async def sleep(seconds: float) -> None:
        clock.t += seconds

    return await run_turn(
        ToolCallerLoom(server.call_tool, org="acme", sleep=sleep),
        upstream if isinstance(upstream, _Backend) else _Backend(upstream),
        readers=["mcp_mapped"],
        digests=["d" * 64],
        limits=SyncLimits(),
        now=clock,
        sleep=sleep,
        rand=random.Random(3),
    )


def _carried(server: _Server, op: str) -> list[dict[str, Any]]:
    return [arguments for arguments in server.sent(op) if set(_BUDGET_FIELDS) & set(arguments)]


async def test_a_turn_paces_its_reader_and_renews_while_a_page_is_held() -> None:
    """Fails when two fetches go closer than the share allows, when a slow reader's
    turn sends no renewal, or when a commit is sent only to renew the share."""
    clock = _Clock()
    server, upstream = _Shares(clock, rps=2.0), _Slow(_documents(12), clock, fetch_s=0.0)
    report = await _turn(server, upstream, clock)
    assert report.outcome == "done"
    gaps = [b - a for a, b in zip(upstream.fetched_at, upstream.fetched_at[1:], strict=False)]
    assert min(gaps) >= 0.5 - 1e-9

    clock, baseline = _Clock(), _Server()
    upstream = _Slow(_documents(12), clock, fetch_s=0.0)
    _holding(baseline, upstream)
    await _turn(baseline, upstream, clock)
    clock = _Clock()
    slow, upstream = _Shares(clock, rps=2.0), _Slow(_documents(12), clock, fetch_s=3.0)
    _holding(slow, upstream)
    assert (await _turn(slow, upstream, clock)).outcome == "done"
    assert len(upstream.fetched) == 12 and not slow.sent("put")
    assert slow.sent("renew")
    assert all(one["budget_want_rps"] >= 1.0 for one in slow.sent("renew"))
    assert len(slow.sent("commit")) == len(baseline.sent("commit"))


async def test_the_upstreams_rate_limit_answer_reaches_the_last_commit() -> None:
    """Fails when a 429 the reader met is not reported before the share is released, or
    when its last commit asks for a share."""
    clock = _Clock()
    server, upstream = _Shares(clock), _Slow(_documents(4), clock, fetch_s=0.0)
    upstream.throttled = {"doc-02"}
    report = await _turn(server, upstream, clock)
    assert (report.outcome, report.error) == ("done", "rate_limited")
    last = server.sent("commit")[-1]
    assert last["done"] and "budget_want_rps" not in last
    assert last["rate_limit_answers"] == [_THROTTLED]
    reported = [one.get("rate_limit_answers", []) for _, one in server.requests]
    assert sum(map(len, reported)) == 1


async def test_a_rate_limit_a_removal_check_met_ends_the_turn_and_reaches_the_last_commit() -> None:
    """Fails when the turn steps on after a removal check met the upstream's rate limit,
    or when the answer is not reported on the last commit."""
    clock = _Clock()
    server, upstream = _Shares(clock), _Slow(_documents(4), clock, fetch_s=0.0)
    _holding(server, upstream)
    upstream.fails = {"doc-01": "protocol"}
    upstream.throttled_removals = {"doc-01"}
    report = await _turn(server, upstream, clock)
    assert (report.outcome, report.error) == ("done", "rate_limited")
    assert upstream.fetched == ["doc-00", "doc-01"]
    assert server.sent("commit")[-1]["rate_limit_answers"] == [_THROTTLED]


@pytest.mark.parametrize("date", OUT_OF_RANGE_DATES)
@pytest.mark.parametrize("header", ["Retry-After", "Date"])
async def test_an_out_of_range_rate_limit_date_ends_the_turn_as_a_rate_limit(
    header: str, date: str
) -> None:
    """Fails when a 429 whose Retry-After or Date is too large for a datetime raises out
    of the turn: the worker would stop, and the source, due again, would stop it on
    every turn."""
    clock = _Clock()
    server, upstream = _Shares(clock), _Slow(_documents(4), clock, fetch_s=0.0)
    upstream.throttled = {"doc-02"}
    upstream.throttle_headers = {"Retry-After": "Mon, 01 Jan 2026 00:00:30 GMT", header: date}
    report = await _turn(server, upstream, clock)
    assert (report.outcome, report.error) == ("done", "rate_limited")
    [answer] = server.sent("commit")[-1]["rate_limit_answers"]
    assert answer["headers"][header.lower()] == date


async def test_a_renewal_a_replica_without_the_op_refuses_is_a_wait() -> None:
    """Fails when a 404 on `renew`, from a replica of the build before, ends the turn
    or lets a fetch go before the pacer renewed again one share's length later."""
    clock = _Clock()
    server, upstream = _Shares(clock), _Slow(_documents(6), clock, fetch_s=3.0)
    _holding(server, upstream)
    server.scripted["renew"] = [_refused("UNKNOWN_OP")]
    report = await _turn(server, upstream, clock)
    assert report.outcome == "done" and report.counts["unchanged"] == 6
    renewals = [at for op, at in server.at if op == "renew"]
    assert len(renewals) >= 2 and renewals[1] - renewals[0] >= server.lease_s
    held = [at for at in upstream.fetched_at if renewals[0] <= at < renewals[1]]
    assert held == []


async def test_a_renewal_over_the_servers_rate_limit_waits_its_retry_after() -> None:
    """Fails when a 429 on `renew` ends the turn, or when a fetch goes before the wait it
    asked for has passed and a renewal was answered."""
    clock = _Clock()
    server, upstream = _Shares(clock), _Slow(_documents(6), clock, fetch_s=3.0)
    _holding(server, upstream)
    limited = _refused("RATE_LIMITED", retry_after_s=20)
    server.scripted["renew"] = [limited, limited]
    report = await _turn(server, upstream, clock)
    assert report.outcome == "done" and report.counts["unchanged"] == 6
    renewals = [at for op, at in server.at if op == "renew"]
    # One wait of the client's, one hold of the pacer's, then the renewal answered.
    assert renewals[2] - renewals[0] >= 40.0
    fetched = [at for at in upstream.fetched_at if renewals[0] <= at < renewals[2]]
    assert fetched == []


async def test_a_server_without_shares_gets_no_budget_field_and_no_renewal() -> None:
    """Fails when a turn against a server of the build before sends a field after its
    claim that the server does not read, sends `renew`, or waits for a share."""
    clock = _Clock()
    server, upstream = _Server(), _Slow(_documents(12), clock, fetch_s=0.0)
    upstream.throttled = {"doc-05"}
    report = await _turn(server, upstream, clock)
    assert report.outcome == "done"
    assert server.sent("claim")[0]["budget_want_rps"] == 1.0
    assert not server.sent("renew")
    for op in ("stored", "put", "commit"):
        assert _carried(server, op) == []
    assert clock.t == 0.0


class _Qualified(_Backend):
    """`_Backend` of a spec the turn qualifies before its listing, on a reader of its own."""

    def qualification_plan(self, binding: SyncBinding) -> Subject:  # type: ignore[override]
        async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
            return _Upstream({"a": "text a"})

        return Subject("a" * 64, Conformance(words=("listing",)), make_reader, "service")


async def _read_in_parts(
    failing: Callable[[dict[str, str]], bool],
    *,
    renewed: Mapping[str, float] | None = None,
    qualifies: bool = False,
) -> tuple[TurnReport, _Shares, Origin]:
    """One turn of a page number listing that sends its page size, 4 a page, whose
    upstream answers 500 to each request `failing` names, under a share of one step
    every 2 s, a renewal's with the fields of `renewed` over it, in a turn that reads for
    5 s. With `qualifies` the turn qualifies its spec first. The server holds every
    document at its listed revision, so the turn fetches none."""
    clock = Clock()
    api = _Api()
    api.failing = failing
    site = Origin(api)
    raw = _listing("page_number")
    options = site.options(clock=clock, sleep=clock.sleep)
    held = HttpSite(mapped_profile("http_mapped", raw), **options)
    reader = held.reader(binding("http_mapped", page_step=PageStep(floor=1, retries=3)))
    server = _Shares(clock, rps=0.5)
    server.turn_ends_in_s = sync.COMMIT_RESERVE_S + 5
    server.renewed = dict(renewed or {})
    if qualifies:
        server.qualify = {"stage": "live", "reason": "first"}
    for one in _IDS:
        server.hold(one, "r1", f"text {one}")
    backend = _Qualified(reader) if qualifies else _Backend(reader)
    return await _turn(server, backend, clock), server, site


async def test_a_share_that_runs_out_inside_the_first_page_read_in_parts_ends_timeout() -> None:
    """Fails when a turn whose share ran out between the parts of its first page, asked
    smaller after the declared size failed, ends `partial` with no error: the next turn
    starts that page again under the same share and stops at the same part, and so does
    every turn after it, so the source lists nothing and shows no error."""
    report, server, site = await _read_in_parts(lambda params: params["per_page"] != "1")

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "timeout")
    # Page 1 fails at 4 at 0 s and at 2 at 2 s, and reads its first part at 1 at 4 s; the
    # share's next step, at 6 s, is past the turn's end.
    assert site.targets() == [
        "/v1/pages?page=1&per_page=4",
        "/v1/pages?page=1&per_page=2",
        "/v1/pages?page=1&per_page=1",
    ]
    assert server.checkpoint == ""


@pytest.mark.parametrize("renewed", [{"paused_for_s": 30.0}, {"rps": 0.0}], ids=["paused", "at_0"])
async def test_a_share_paused_or_renewed_at_0_inside_a_page_ends_partial(
    renewed: Mapping[str, float],
) -> None:
    """Fails when a turn whose share the server paused, or renewed at 0, until the turn's
    end while its first page was read smaller ends `timeout`: the share's rate alone left
    the page more time, and the next turn, under the share the server answers then, reads
    on."""
    report, server, site = await _read_in_parts(
        lambda params: params["per_page"] != "1", renewed=renewed
    )

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    # Page 1 fails at 4 at 0 s and at 2 at 2 s; the renewal at 4 s holds the try at 1 past
    # the turn's end, where the share's rate alone would send it at 4 s.
    assert site.targets() == ["/v1/pages?page=1&per_page=4", "/v1/pages?page=1&per_page=2"]
    assert server.checkpoint == ""


async def test_a_share_a_qualification_drew_on_before_a_page_read_in_parts_ends_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the step a qualification took of the share before the listing counts
    toward the share that ran out inside the listing's first page: the turn ends `timeout`
    where the next turn, which does not qualify, has the share's whole time for the page."""
    monkeypatch.setattr(sync.harness, "qualify", _report(read_upstream=True))
    report, server, site = await _read_in_parts(
        lambda params: params["per_page"] == "4", qualifies=True
    )

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    # The qualification's read takes the share's step at 0 s. Page 1 fails at 4 at 2 s and
    # reads its first part at 2 at 4 s; the share's next step, at 6 s, is past the turn's
    # end, two intervals after the listing's first step.
    assert site.targets() == ["/v1/pages?page=1&per_page=4", "/v1/pages?page=1&per_page=2"]
    assert server.checkpoint == ""
    assert "qualification" in server.commits[-1]


async def test_a_share_that_runs_out_inside_a_page_after_a_commit_ends_partial() -> None:
    """Fails when a turn whose share ran out between the parts of a page, once the turn
    had committed the page before it, ends `timeout`: the next turn starts at the page
    that was cut with its whole share and reads on."""
    report, server, site = await _read_in_parts(
        lambda params: params["per_page"] == "4" and params["page"] != "1"
    )

    assert (report.outcome, report.listing, report.error) == ("done", "partial", "")
    # Page 1 reads whole at 0 s; page 2 fails at 4 at 2 s and reads its first part at 2,
    # page 3 at that size, at 4 s.
    assert site.targets() == [
        "/v1/pages?page=1&per_page=4",
        "/v1/pages?page=2&per_page=4",
        "/v1/pages?page=3&per_page=2",
    ]
    assert json.loads(server.checkpoint)["cursor"] == "2"


class _Before(Pacer):
    """The pacing of a worker of the build before shares: none. It reads no field of an
    answer, so a turn sends and parses what a turn of that build does."""

    def take(self, answer: Mapping[str, Any], *, features: frozenset[str] | None = None) -> bool:
        return False


class _Answering(_Server):
    """`_Server` whose every answer carries this build's `server_features`, with a word
    no build serves yet, and a `budget`, asked for or not."""

    async def call_tool(self, request: dict[str, Any]) -> ToolResult:
        answer = await super().call_tool(request)
        if not answer.is_error:
            answer.structured["server_features"] = [FEATURE, "a_later_word"]
            answer.structured["budget"] = {"rps": 0.0, "ends_in_s": 1.0, "paused_for_s": 30.0}
        return answer


async def test_a_worker_of_the_build_before_ignores_the_budget_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an answer's `server_features` or `budget` changes what a worker that
    reads neither sends, uploads or reports: a worker of the build before keeps its
    readers' pacing against this build's answers, as against its own."""
    monkeypatch.setattr(sync, "Pacer", _Before)
    turns = []
    for server in (_Server(), _Answering()):
        clock = _Clock()
        report = await _turn(server, _Slow(_documents(12), clock, fetch_s=0.0), clock)
        turns.append((report, server.requests, clock.t))
    assert turns[0] == turns[1]
    report, requests, waited = turns[1]
    assert (report.outcome, report.counts["uploaded"], waited) == ("done", 12, 0.0)
    assert not [one for op, one in requests if op != "claim" and set(_BUDGET_FIELDS) & set(one)]


class _TableShares(_Held):
    """A table source's server that answers the turn `budget` as its share."""

    def __init__(self, budget: dict[str, Any]) -> None:
        super().__init__()
        self.budget = budget

    def _share(self, arguments: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
        if "budget_want_rps" in arguments:
            answer["budget"] = dict(self.budget)
        return answer

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Sequence[str] = DOCUMENT_TURNS
    ) -> dict[str, Any]:
        answer = await super().claim(readers, digests, kinds)
        answer.update(server_features=[FEATURE], budget=dict(self.budget))
        return answer

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._share(arguments, await super().stored(arguments))

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._share(arguments, await super().put(arguments))

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._share(arguments, await super().commit(arguments))

    async def renew(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("renew", arguments)
        return self._share(arguments, {"source_id": "source-1"})


class _TimedTable(Table):
    """The scripted table, keeping the clock at each fetch's statement."""

    def __init__(self, clock: _Clock, count: int) -> None:
        super().__init__(_rows(count))
        self.clock = clock
        self.fetched_at: list[float] = []

    async def handle_async_request(self, request: Any) -> Any:
        response = await super().handle_async_request(request)
        if self.sent[-1][0] == "body":
            self.fetched_at.append(self.clock.t)
        return response


async def _table_turn(loom: _TableShares, rows: int, password: Path) -> tuple[_TimedTable, float]:
    """A table source's turn over `rows` rows: the table, and the seconds the turn's
    pacer slept."""
    clock = _Clock()
    clock.t = asyncio.get_running_loop().time()  # the reader's deadline is on the loop's
    table, slept = _TimedTable(clock, rows), [0.0]
    held = profile(password)

    async def sleep(seconds: float) -> None:
        slept[0] += seconds
        clock.t += seconds

    backend = ServiceBackend([held], {"table": table.source})
    loom.digest = held.digest
    report = await run_turn(
        loom,
        backend,
        readers=backend.readers,
        digests=backend.digests,
        limits=SyncLimits(documents_per_turn=rows),
        now=clock,
        sleep=sleep,
        rand=random.Random(5),
    )
    assert report.outcome == "done" and report.counts["uploaded"] == rows
    return table, slept[0]


async def test_table_reader_turn_rate(password: Path) -> None:
    """Fails when a table source's turn, whose database answers no rate limit, waits for
    a share no namespace admin declared (it would read about 18,000 rows an hour), or
    goes past a declared rate."""
    loom = _TableShares({"rps": 5.0, "ends_in_s": 5.0, "declared": False})
    table, slept = await _table_turn(loom, 2000, password)
    assert slept == 0.0 and len(table.fetched_at) == 2000
    assert not loom.sent("renew")
    after_claim = [arguments for op, arguments in loom.ops if op != "claim"]
    assert not [one for one in after_claim if set(_BUDGET_FIELDS) & set(one)]

    loom = _TableShares({"rps": 50.0, "ends_in_s": 5.0, "declared": True})
    table, slept = await _table_turn(loom, 2000, password)
    at = table.fetched_at
    assert len(at) == 2000 and slept >= (2000 - 1) / 50 - 1e-6
    busiest = max(bisect.bisect_left(at, first + 1.0 - 1e-6) - n for n, first in enumerate(at))
    assert busiest <= 50
