"""A live source's search operation joins the live legs of `search.query`: one leg per live
source, its best search operation by card rank, the legs run at once through the broker
and capped, and each row served only with an http or https link, its excerpt cut, under
the hit budget; the rows' bytes are given back when the search returns."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import reach as auth_reach
from server.knowledge.app import live_search
from server.live.app import broker, registrations, search_ops
from server.live.domain import cards, jsonrows, mapped
from server.live.domain.model import (
    EngineAnswer,
    Leg,
    LegContext,
    LegFailure,
    LegResult,
    LegStats,
    Operation,
    Param,
    Registration,
    ResultTable,
    Spec,
)
from server.live.domain.sqltext import words
from server.memory.api.models_loom_search import LiveRowHit, LiveSearchResults, SearchOutput
from server.memory.app.loom_search.fanout import _LiveSection
from server.settings import settings
from tests.fixtures.live.audit import audit_rows
from tests.fixtures.live.clickhouse import clickhouse_registration, source_row
from tests.fixtures.live.registrations import ScriptedReach, reach
from tests.unit._search_plan import SEARCHED

MIB = 1 << 20
HIT_COLUMNS = (("id", "String"), ("title", "String"), ("url", "String"), ("content", "String"))


def _op(
    op_id: str = "find",
    *,
    kind: str = "search",
    title: str = "Find rows",
    description: str = "Rows whose text holds a phrase.",
    tags: tuple[str, ...] = (),
    audience: tuple[str, ...] = (),
    params: Sequence[Param] = (Param("query", "string", required=True, max_length=200),),
    columns: Sequence[tuple[str, str]] = HIT_COLUMNS,
) -> Operation:
    return Operation(
        id=op_id,
        kind=kind,  # type: ignore[arg-type]
        title=title,
        description=description,
        tags=tags,
        audience=audience,
        body={"sql": "SELECT id, title, url, content FROM db.events"},
        params=tuple(params),
        columns=tuple(columns),
    )


def _row(n: int, url: str | None = None, **values: Any) -> dict[str, Any]:
    return {
        "id": f"e{n}",
        "title": f"Event {n}",
        "url": url if url is not None else f"https://events.example.com/{n}",
        "content": f"timeout in step {n}",
        **values,
    }


class _Upstream:
    """Each live source's search answers the rows a test sets for it, projected to the
    leg's columns and up to its row bound, their bytes reserved as an engine reserves
    them; every leg it ran is kept."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.legs: list[Leg] = []
        self.held: list[int] = []
        # Raised instead of an answer when set.
        self.failure: Callable[[], LegFailure] | None = None

    async def __call__(self, leg: Leg, ctx: LegContext, /) -> EngineAnswer:
        assert leg.operation is not None
        self.legs.append(leg)
        if self.failure is not None:
            raise self.failure()
        builder = jsonrows.TableBuilder(
            leg.operation.columns,
            fields=leg.fields,
            max_bytes=MIB,
            max_rows=leg.max_rows,
            reserve=broker.reserve_result_bytes,
        )
        names = [name for name, _ in leg.operation.columns]
        for row in self.rows.get(leg.registration.source_name, []):
            if not builder.add([row.get(name) for name in names]):
                break
        self.held.append(broker._RESULTS.reserved)
        return EngineAnswer(
            table=builder.build(exact=builder.stopped is None),
            bytes=builder.bytes,
            stats=LegStats(elapsed_ms=1, upstream_calls=1),
        )


class _Sources:
    """The live sources a test registers: each one's registration and approved spec."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, upstream: _Upstream) -> None:
        self.specs: dict[tuple[str, str], Spec] = {}
        self.regs: list[Registration] = []
        self.asked: list[list[str]] = []
        self.spec_reads: list[str] = []

        async def rows(org: str, namespaces: Sequence[str]) -> list[Any]:
            self.asked.append(list(namespaces))
            return [source_row(r) for r in self.regs if r.namespace in namespaces]

        async def active_spec(reg: Registration) -> Spec | None:
            self.spec_reads.append(reg.source_name)
            return self.specs.get((reg.namespace, reg.source_name))

        monkeypatch.setattr(registrations, "rows", rows)
        monkeypatch.setattr(registrations, "active_spec", active_spec)
        monkeypatch.setattr(search_ops, "_runner", lambda _engine: upstream)

    def add(self, name: str, *ops: Operation, namespace: str = "team", tier: str = "") -> None:
        reg = clickhouse_registration(name, namespace=namespace, active_spec=f"spec-{name}")
        reg = replace(reg, tier=tier)
        self.regs.append(reg)
        self.specs[(namespace, name)] = Spec(
            digest=reg.active_spec,
            namespace=namespace,
            source_name=name,
            operations={op.id: op for op in ops},
        )


@pytest.fixture
def upstream() -> _Upstream:
    return _Upstream()


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch, upstream: _Upstream) -> _Sources:
    audit_rows(monkeypatch)
    return _Sources(monkeypatch, upstream)


@pytest.fixture
def caller(monkeypatch: pytest.MonkeyPatch) -> ScriptedReach:
    scripted = reach()
    monkeypatch.setattr(broker, "request_reach", lambda _auth: scripted)
    return scripted


def _ids(legs: Sequence[Leg]) -> list[tuple[str, str]]:
    return [
        (leg.registration.source_name, leg.operation.id if leg.operation else "") for leg in legs
    ]


# ---- the operation's card


def test_joins_search_takes_a_search_the_words_alone_call() -> None:
    assert cards.joins_search(_op())
    assert cards.joins_search(_op(columns=HIT_COLUMNS[:3]))  # the excerpt is optional
    optional = Param("service", "string")
    assert cards.joins_search(_op(params=(Param("query", "string"), optional)))
    for refused in (
        _op(kind="query"),
        _op(columns=(("id", "String"), ("title", "String"))),
        _op(params=(Param("query", "int", required=True),)),
        _op(params=(Param("words", "string", required=True),)),
        _op(params=(Param("query", "string"), Param("service", "string", required=True))),
        _op(
            params=(
                Param("query", "string"),
                Param("start", "datetime", pair="end"),
                Param("end", "datetime", pair="start"),
            )
        ),
    ):
        assert not cards.joins_search(refused), refused


def test_card_rank_puts_a_named_id_first_then_shared_words_then_the_id() -> None:
    named = _op("timeouts_by_message", title="Messages", description="Rows by text.")
    shared = _op("by_text", title="Timeout messages", description="Gateway timeout rows.")
    one = _op("another", title="Timeout rows")
    other = _op("alpha", title="Timeout rows")
    unrelated = _op("aaa", title="Deploys")
    asked = words("gateway timeout timeouts_by_message")
    ranked = sorted(
        [unrelated, other, one, shared, named], key=lambda op: cards.card_rank(asked, op)
    )
    assert [op.id for op in ranked] == ["timeouts_by_message", "by_text", "alpha", "another", "aaa"]


# ---- the legs


async def test_each_source_joins_with_its_best_search_operation(
    sources: _Sources, caller: ScriptedReach
) -> None:
    sources.add(
        "logs",
        _op("recent_lines", title="Recent lines"),
        _op("timeouts", title="Timeout lines", tags=("topic:timeout",)),
        _op("count", kind="query"),
    )
    sources.add("tickets", _op("find", title="Tickets"))
    sources.add("metrics", _op("series", kind="query"))
    legs = await search_ops.search_legs("acme", ["team"], "timeout", caller)
    # Logs ranks first: an operation of it shares a word with the search.
    assert _ids(legs) == [("logs", "timeouts"), ("tickets", "find")]
    first = legs[0]
    assert first.id == "live:team/logs" and first.kind == "op"
    assert first.params == {"query": "timeout"}
    assert first.fields == ("id", "title", "url", "content")
    assert first.registration.source_name == "logs"


async def test_a_source_leaves_out_what_the_caller_or_the_words_cannot_use(
    sources: _Sources,
) -> None:
    sources.add(
        "logs",
        _op("timeout_lines", title="Timeout lines", audience=("subject:bob@example.com",)),
        _op("short", title="Lines", params=(Param("query", "string", max_length=3),)),
        _op("plain", title="Lines", columns=HIT_COLUMNS[:3]),
    )
    sources.add("hidden", _op("find"), namespace="other")
    sources.add("unread", _op("find"), namespace="gone")
    caller = reach(other=False, gone=None)
    legs = await search_ops.search_legs("acme", ["team", "other", "gone"], "timeout", caller)
    # Outside its audience, the best operation is passed over; `short` cannot take the
    # words.
    assert _ids(legs) == [("logs", "plain")]
    assert legs[0].fields == cards.SEARCH_COLUMNS
    # A source whose namespace the caller does not read, or could not be read, has no
    # leg, and no spec of it is read.
    assert await search_ops.search_legs("acme", ["other", "gone"], "timeout", caller) == []
    assert sources.spec_reads == ["logs"]


async def test_under_an_audience_an_operation_kept_to_a_subject_or_a_role_is_passed_over(
    sources: _Sources,
) -> None:
    """The caller is bob and holds every role, but an audience that narrows the search
    reads as a viewer and is no subject: the operations kept to bob or to admins are
    passed over for the open one."""
    sources.add(
        "logs",
        _op("timeout_admins", title="Timeout lines", audience=("role:admin",)),
        _op("timeout_bob", title="Timeout lines", audience=("subject:bob@example.com",)),
        _op("plain", title="Lines"),
    )
    bob = reach(subject="bob@example.com")
    alone = await search_ops.search_legs("acme", ["team"], "timeout", bob)
    assert _ids(alone) == [("logs", "timeout_admins")]
    cut = replace(bob, audience="group:g", narrowed=True)
    assert _ids(await search_ops.search_legs("acme", ["team"], "timeout", cut)) == [
        ("logs", "plain")
    ]


async def test_an_unreadable_caller_reads_no_registration(
    sources: _Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources.add("logs", _op())
    monkeypatch.setattr(broker, "request_reach", lambda _auth: reach(unreadable=True))
    assert await search_ops.search("acme", ["team"], "timeout", top_k=5) == ([], [])
    monkeypatch.setattr(broker, "request_reach", lambda _auth: reach(org="globex"))
    assert await search_ops.search("acme", ["team"], "timeout", top_k=5) == ([], [])
    assert sources.asked == []


# ---- the run


async def test_the_legs_run_together_capped_and_fill_the_budget_by_rank(
    sources: _Sources, upstream: _Upstream, caller: ScriptedReach, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_live_search_max_sources", 2)
    monkeypatch.setattr(settings, "knowledge_live_search_max_hits", 100)
    sources.add("zeta", _op("timeouts", title="Timeout rows"))
    sources.add("beta", _op("find"))
    sources.add("gamma", _op("find"))
    upstream.rows = {name: [_row(n) for n in range(6)] for name in ("zeta", "beta", "gamma")}
    rows, legs = await search_ops.search("acme", ["team"], "timeout", top_k=5)
    # The source whose operation shares the search's word ranks first, the others by
    # name. Each of the two legs run reads its share of the 5 rows, 3; the first fills 3
    # of them and the second the 2 left.
    assert [leg.max_rows for leg in upstream.legs] == [3, 3]
    assert [(r.source_name, r.state, r.reason, r.rows) for r in legs] == [
        ("zeta", "searched", None, 3),
        ("beta", "searched", None, 2),
        ("gamma", "skipped", "source_limit", 0),
    ]
    assert [(r.op, r.id) for r in rows] == [
        ("team/zeta/timeouts", "e0"),
        ("team/zeta/timeouts", "e1"),
        ("team/zeta/timeouts", "e2"),
        ("team/beta/find", "e0"),
        ("team/beta/find", "e1"),
    ]
    assert rows[0] == LiveRowHit(
        op="team/zeta/timeouts",
        namespace="team",
        source="zeta",
        id="e0",
        title="Event 0",
        url="https://events.example.com/0",
        content="timeout in step 0",
    )
    # The rows' bytes were held while the legs ran, and every one is given back.
    assert min(upstream.held) > 0
    assert broker._RESULTS.reserved == 0


async def test_a_source_held_for_its_tier_leaves_the_cap_and_the_budget_to_the_others(
    sources: _Sources, upstream: _Upstream, caller: ScriptedReach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the leg of a source held for its environment tier, which serves nothing,
    takes a place under the source cap or a share of the row budget, or runs."""
    monkeypatch.setattr(settings, "environment_tier", "staging")
    monkeypatch.setattr(settings, "knowledge_live_search_max_sources", 1)
    monkeypatch.setattr(settings, "knowledge_live_search_max_hits", 100)
    # Ranked first by name, and held: a production source on a staging deployment.
    sources.add("alpha", _op("find"), tier="production")
    sources.add("beta", _op("find"))
    upstream.rows = {name: [_row(n) for n in range(12)] for name in ("alpha", "beta")}
    rows, legs = await search_ops.search("acme", ["team"], "timeout", top_k=10)
    assert [(leg.registration.source_name, leg.max_rows) for leg in upstream.legs] == [("beta", 10)]
    assert [(r.source_name, r.state, r.reason, r.rows) for r in legs] == [
        ("beta", "searched", None, 10),
        ("alpha", "unavailable", "tier_mismatch", 0),
    ]
    assert {r.source for r in rows} == {"beta"} and len(rows) == 10


async def test_one_window_bounds_choosing_the_legs_and_running_them(
    sources: _Sources, caller: ScriptedReach, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources.add("logs", _op())
    listed, run = registrations.rows, broker.run
    entered: list[float] = []
    deadlines: list[float] = []

    async def slow_rows(org: str, namespaces: Sequence[str]) -> list[Any]:
        entered.append(time.monotonic())
        await asyncio.sleep(0.05)
        return await listed(org, namespaces)

    async def spy_run(legs: Sequence[Leg], deadline: float, reach: Any) -> list[LegResult]:
        deadlines.append(deadline)
        return await run(legs, deadline, reach)

    monkeypatch.setattr(registrations, "rows", slow_rows)
    monkeypatch.setattr(broker, "run", spy_run)
    _, [leg] = await search_ops.search("acme", ["team"], "timeout", top_k=5, deadline_s=1.0)
    assert leg.state == "searched"
    # The window started before the live sources were read, not once they were.
    assert deadlines[0] <= entered[0] + 1.0
    # Reading them past the window ends the search before any leg runs.
    with pytest.raises(TimeoutError):
        await search_ops.search("acme", ["team"], "timeout", top_k=5, deadline_s=0.01)
    assert len(deadlines) == 1


async def test_an_error_the_words_cause_never_opens_the_breaker(
    sources: _Sources, upstream: _Upstream, caller: ScriptedReach
) -> None:
    sources.add("logs", _op())

    def failure(code: int | None) -> Callable[[], LegFailure]:
        detail = {"class": "other", "identifier": ""}
        return lambda: LegFailure(
            "unavailable", "upstream_error", detail=detail, code=code, answered=code is not None
        )

    async def outcome() -> tuple[str, str | None]:
        _, [leg] = await search_ops.search("acme", ["team"], "disk full", top_k=5)
        return leg.state, leg.reason

    # A needle the statement refuses (ClickHouse's BAD_ARGUMENTS), past the failures that
    # open the breaker: every search still reaches the source.
    upstream.failure = failure(36)
    for _ in range(settings.live_breaker_failures + 1):
        assert await outcome() == ("unavailable", "upstream_error")
    # A failure with no code says the source is unhealthy, and opens it.
    upstream.failure = failure(None)
    for _ in range(settings.live_breaker_failures):
        assert await outcome() == ("unavailable", "upstream_error")
    assert await outcome() == ("unavailable", "breaker_open")


async def test_rows_without_an_http_link_are_dropped_and_counted(
    sources: _Sources, upstream: _Upstream, caller: ScriptedReach
) -> None:
    sources.add("logs", _op())
    upstream.rows = {
        "logs": [
            _row(0, "javascript:alert(1)"),
            _row(1, "ftp://files.example.com/1"),
            _row(2, "https://events.example.com/2\nnext"),
            _row(3, "https://"),
            _row(4, "http://events.example.com/4", content="x" * 500, title="t" * 2000),
            _row(5, id=""),
            _row(6, id="i" * 1025),
            _row(7, "HTTPS://events.example.com/7?q=a#b"),
        ]
    }
    rows, [leg] = await search_ops.search("acme", ["team"], "timeout", top_k=10)
    assert [r.id for r in rows] == ["e4", "e7"]
    assert len(rows[0].content) == cards.HIT_EXCERPT_MAX
    assert len(rows[0].title) == cards.HIT_TITLE_MAX
    assert (leg.rows, leg.withheld) == (2, {"unplaceable": 6})


async def test_a_body_free_search_reads_no_excerpt(
    sources: _Sources, upstream: _Upstream, caller: ScriptedReach
) -> None:
    sources.add("logs", _op())
    upstream.rows = {"logs": [_row(0)]}
    [row], _ = await search_ops.search("acme", ["team"], "timeout", top_k=5, bodies=False)
    assert upstream.legs[0].fields == cards.SEARCH_COLUMNS
    assert row.content == ""


async def test_a_mapped_search_reads_its_hits_from_the_columns_its_item_roles_name(
    sources: _Sources, upstream: _Upstream, caller: ScriptedReach
) -> None:
    columns = (("link", "String"), ("subject", "String"), ("sender", "String"), *HIT_COLUMNS[3:])
    roles = mapped.MappedItemRoles(id="link", title="subject", url="link")
    sources.add("mail", replace(_op(columns=columns), body={"item": roles}))
    link = "https://mail.example.com/m1"
    upstream.rows = {
        "mail": [
            {"link": link, "subject": "Checkout timeout", "sender": "a", "content": "at 9:00"},
            {"link": "", "subject": "No link", "sender": "b", "content": ""},
        ]
    }
    [row], [leg] = await search_ops.search("acme", ["team"], "timeout", top_k=5)
    assert upstream.legs[0].fields == ("link", "subject", "link", "content")
    assert (row.id, row.title, row.url, row.content) == (link, "Checkout timeout", link, "at 9:00")
    assert (leg.rows, leg.withheld) == (1, {"unplaceable": 1})


def test_a_leg_that_did_not_search_serves_none_of_its_rows() -> None:
    table = ResultTable(
        columns=tuple(HIT_COLUMNS),
        rows=(("e0", "Event 0", "https://events.example.com/0", ""),),
        total=1,
        total_exact=False,
    )
    cut = LegResult(
        id="live:team/logs",
        namespace="team",
        registration_id="src-team-logs",
        source_name="logs",
        engine="clickhouse",
        operation_id="find",
        credential_mode="service",
        state="cut_off",
        reason="bytes",
        rows=1,
        bytes=40,
        locators=(),
        table=table,
    )
    rows, [leg] = search_ops._fill([cut], 5)
    assert rows == [] and (leg.state, leg.rows, leg.bytes) == ("cut_off", 0, 0)
    served, [kept] = search_ops._fill([replace(cut, state="searched", reason=None)], 5)
    assert [r.id for r in served] == ["e0"] and kept.rows == 1


# ---- the section


def _plan(bodies: str = "excerpt", selection: Any = None) -> Any:
    return SimpleNamespace(
        namespaces=["team"],
        repo_namespace="",
        org="acme",
        query="timeout",
        top_k=5,
        live_deadline_s=1.0,
        selection=selection,
        input=SimpleNamespace(bodies=bodies),
    )


def _connected(found: live_search.LiveResult | None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def search(*_a: Any, **_kw: Any) -> live_search.LiveResult | None:
        return found

    async def publish(result: Any) -> Any:
        return result

    monkeypatch.setattr(live_search, "search", search)
    monkeypatch.setattr(live_search, "publish", publish)


@pytest.mark.parametrize(
    ("found", "skipped"),
    [
        (None, "not_configured"),
        (live_search.LiveResult((), 0.0, reason="not_served"), "not_permitted"),
    ],
)
async def test_the_section_serves_search_rows_beside_connected_sources(
    sources: _Sources,
    upstream: _Upstream,
    caller: ScriptedReach,
    monkeypatch: pytest.MonkeyPatch,
    found: live_search.LiveResult | None,
    skipped: str,
) -> None:
    _connected(found, monkeypatch)
    # Nothing to search: the section is skipped for the connected sources' reason.
    empty = await _LiveSection().run(_plan())
    assert empty.value is None and (empty.leg.state, empty.leg.reason) == ("skipped", skipped)

    sources.add("logs", _op())
    upstream.rows = {"logs": [_row(0), _row(1, "file:///etc/passwd")]}
    result = await _LiveSection().run(_plan())
    assert isinstance(result.value, LiveSearchResults)
    assert result.value.results == [] and [r.id for r in result.value.op_results] == ["e0"]
    assert (result.leg.state, result.leg.reason) == ("searched", None)
    assert [(c.leg, c.state, c.hits) for c in result.legs] == [("live:logs", "searched", 1)]
    assert result.withheld == {"unplaceable": 1}
    assert [r.source_name for r in result.live_legs] == ["logs"]


async def test_under_an_audience_the_section_searches_no_connected_source(
    sources: _Sources, upstream: _Upstream, caller: ScriptedReach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connected sources read as one person, so an audience that narrows the request
    leaves them out whether or not the caller has one: the section is skipped for the
    audience, and once a search operation searched it is partly searched for it."""
    _connected(live_search.LiveResult((), 0.0, reason="not_served"), monkeypatch)
    group = auth_reach.Reach(
        org="acme", audience=auth_reach.Audience("group", name="g", sent="group:g")
    )
    with auth_reach.bound(group):
        empty = await _LiveSection().run(_plan())
        assert empty.value is None
        assert (empty.leg.state, empty.leg.reason) == ("skipped", "audience")

        sources.add("logs", _op())
        upstream.rows = {"logs": [_row(0)]}
        result = await _LiveSection().run(_plan())
    assert result.value is not None and [r.id for r in result.value.op_results] == ["e0"]
    assert (result.leg.state, result.leg.reason) == ("partial", "audience")
    assert [(c.leg, c.state, c.hits) for c in result.legs] == [("live:logs", "searched", 1)]


async def test_the_section_lists_connected_legs_before_search_legs(
    sources: _Sources, upstream: _Upstream, caller: ScriptedReach, monkeypatch: pytest.MonkeyPatch
) -> None:
    connected = LegResult(
        id="live:team/drive",
        namespace="team",
        registration_id="src-drive",
        source_name="drive",
        engine="native",
        operation_id="",
        credential_mode="connected",
        state="unavailable",
        reason=None,
        rows=0,
        bytes=0,
        locators=(),
    )
    _connected(live_search.LiveResult((), 0.0, legs=(connected,)), monkeypatch)
    sources.add("logs", _op())
    upstream.rows = {"logs": [_row(0)]}
    result = await _LiveSection().run(_plan(bodies="none"))
    assert [(c.leg, c.state) for c in result.legs] == [
        ("live:drive", "unavailable"),
        ("live:logs", "searched"),
    ]
    assert result.leg.state == "partial"
    assert result.value is not None and result.value.op_results[0].content == ""


async def test_a_source_filter_runs_no_search_operation(
    sources: _Sources, upstream: _Upstream, caller: ScriptedReach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a source filter only the selected connected sources are asked, and no live
    source is one of them: no live source is read and no search operation runs."""
    selections: list[Any] = []

    async def search(*_a: Any, selection: Any = None, **_kw: Any) -> None:
        selections.append(selection)

    monkeypatch.setattr(live_search, "search", search)
    sources.add("logs", _op())
    upstream.rows = {"logs": [_row(0)]}
    picked = SimpleNamespace(sources=(SimpleNamespace(namespace="team", name="drive"),))
    result = await _LiveSection().run(_plan(selection=picked))
    assert selections == [[("team", "drive")]]
    assert sources.asked == [] and upstream.legs == []
    assert result.value is None
    assert (result.leg.state, result.leg.reason) == ("skipped", "not_configured")


# ---- the wire and the MCP text


def _payload(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return SearchOutput.model_validate(
        {"live": {"op_results": list(rows)}, "coverage": SEARCHED}
    ).model_dump(mode="json")


def test_a_row_hit_is_bounded_and_takes_no_other_field() -> None:
    from pydantic import ValidationError

    hit = {
        "op": "team/logs/find",
        "namespace": "team",
        "source": "logs",
        "id": "e0",
        "title": "Event 0",
        "url": "https://events.example.com/0",
    }
    assert LiveRowHit.model_validate(hit).model_dump() == {
        **hit,
        "content": "",
        "live": True,
        "source_class": "external",
    }
    for field, limit in (("id", 1024), ("title", 1024), ("url", 4096), ("content", 200)):
        LiveRowHit.model_validate({**hit, field: "x" * limit})
        with pytest.raises(ValidationError):
            LiveRowHit.model_validate({**hit, field: "x" * (limit + 1)})
    for invalid in ({**hit, "id": ""}, {**hit, "live": False}, {**hit, "credential": "x"}):
        with pytest.raises(ValidationError):
            LiveRowHit.model_validate(invalid)


def test_mcp_renders_rows_under_the_live_hits_fenced() -> None:
    """A row's line names its operation, then holds its title, link and excerpt in one
    fence under the note; a client whose model reads `structuredContent` gets the row's
    title and excerpt fenced there."""
    from server.memory.domain.prompt_fence import UNTRUSTED_NOTE
    from server.transport import lean_results
    from server.transport.mcp_tools import search_answer

    row = {
        "op": "team/logs/find",
        "namespace": "team",
        "source": "logs",
        "id": "e0",
        "title": "Gateway\ntimeout",
        "url": "https://events.example.com/0",
        "content": "upstream  timed out",
    }
    payload = _payload([row])
    answer = search_answer(payload, {"query": "timeout"}, "team")
    text = answer["content"][0]["text"]
    assert text.startswith(UNTRUSTED_NOTE)
    line = text.split("Live source hits:\n", 1)[1].splitlines()[0]
    fenced = re.fullmatch(
        r"  - \[team/logs/find\] <<data content ([0-9a-f]{8})>> (.*) <</data \1>>", line
    )
    assert fenced is not None, line
    assert fenced[2] == "Gateway timeout https://events.example.com/0 upstream timed out"
    resp = lean_results.fence_structured({"jsonrpc": "2.0", "id": 1, "result": answer}, "codex")
    (hit,) = resp["result"]["structuredContent"]["live"]["op_results"]
    assert hit["source_class"] == "external" and hit["url"] == row["url"]
    assert hit["title"].startswith("<<data title ") and hit["content"].startswith("<<data content ")
    lean = search_answer(payload, {"query": "timeout", "bodies": "none"}, "team")
    assert "timed out" not in lean["content"][0]["text"]
    assert "content" not in lean["structuredContent"]["live"]["op_results"][0]
    assert payload["live"]["op_results"][0]["content"] == "upstream  timed out"
