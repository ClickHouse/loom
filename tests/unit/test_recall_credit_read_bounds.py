"""A credit addressed by key lands on a row the read could serve.

The recall credit of a `memory.search` and the cited-used credit and contradicted mark of
a `memory.ask` name a key, and the newest live row of the key takes them
(`usage.newest_key_ids`). `usage.record_usage_for_keys` makes that pick inside the
request's read scope and the read's agent, user, session, session set and run, so a read
bounded to one of them raises no counter on another's row of the key."""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    bind_request_read_filters,
)
from server.memory.api.models_ask import MemoryAskInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import after_write
from server.memory.app.ask import handler as ask_handler
from server.memory.app.search import telemetry
from server.memory.store import pg_memory, served, usage
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import acting_as, principal

# One key, four live rows, oldest first: the reader's in its session and run, the
# reader's in another session and run, another user's, and another agent's, the newest of
# the key.
OWN, OWN_OTHER_SESSION, OTHER_USER, OTHER_AGENT = (
    "00000000-0000-0000-0000-00000000000a",
    "00000000-0000-0000-0000-00000000000b",
    "00000000-0000-0000-0000-00000000000c",
    "00000000-0000-0000-0000-00000000000d",
)
_ROWS = (
    (OWN, "a", "u1", "s1", "r1", "2026-01-01 00:00:00"),
    (OWN_OTHER_SESSION, "a", "u1", "s2", "r2", "2026-01-02 00:00:00"),
    (OTHER_USER, "a", "u2", "s1", "r1", "2026-01-03 00:00:00"),
    (OTHER_AGENT, "b", "u1", "s1", "r1", "2026-01-04 00:00:00"),
)

OWN_USER = ReadFilters("own_user", "u1", None)
OWN_SESSION = ReadFilters("own_session", "u1", "s1")


def _table() -> LocalCH:
    return LocalCH(
        ddl("memory"),
        *(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            f" memory_id, value, version, run_id, updated_at) VALUES ('o', 'n', '{agent}',"
            f" '{user}', '{session}', 'k', '{memory_id}', 'v', 1, '{run}', '{updated}')"
            for memory_id, agent, user, session, run, updated in _ROWS
        ),
    )


@pytest.fixture
def credited(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The memory ids the credits of a case land on, with the key's rows on the table."""
    landed: list[str] = []

    async def event(*, memory_id: str, **_: Any) -> None:
        landed.append(memory_id)

    monkeypatch.setattr(usage, "record_usage_event", event)
    table = _table()
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: table)
    return landed


async def _written(monkeypatch: pytest.MonkeyPatch, scope: ReadFilters, write: Any) -> None:
    """Run `write`, which schedules a credit, as a request of `scope`, and the credit."""
    pending: list[Any] = []
    monkeypatch.setattr(after_write, "schedule", lambda coro, **_: pending.append(coro))
    auth = principal("viewer", org="o", namespaces=("n",))
    try:
        with acting_as(auth):
            bind_request_read_filters(auth, scope)
            write()
            for coro in pending:
                await coro
    finally:
        bind_request_read_filters(None, WHOLE_NAMESPACE)


def _search(**bound: Any) -> MemorySearchInput:
    return MemorySearchInput(**{"org": "o", "namespace": "n", "agent": "a", "query": "q", **bound})


def _ask(**bound: Any) -> MemoryAskInput:
    return MemoryAskInput(**{"org": "o", "namespace": "n", "agent": "a", "query": "q", **bound})


_HIT = SimpleNamespace(namespace="n", memory_key="k")

# The read scope of the request, what its body names, and the row its credit lands on.
# The body names agent `a` where it names none.
_READS = [
    pytest.param(OWN_USER, {"user_id": "u1"}, OWN_OTHER_SESSION, id="own_user"),
    pytest.param(OWN_USER, {}, OWN_OTHER_SESSION, id="own_user_by_the_token_alone"),
    pytest.param(OWN_SESSION, {"user_id": "u1", "session_id": "s1"}, OWN, id="own_session"),
    pytest.param(WHOLE_NAMESPACE, {"user_id": "u1", "session_id": "s1"}, OWN, id="named_session"),
    pytest.param(WHOLE_NAMESPACE, {"user_id": "u1", "run_id": "r1"}, OWN, id="named_run"),
    pytest.param(WHOLE_NAMESPACE, {}, OTHER_USER, id="named_agent"),
    pytest.param(WHOLE_NAMESPACE, {"agent": "b"}, OTHER_AGENT, id="other_agent"),
]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(("scope", "bound", "row"), _READS)
async def test_a_searchs_recall_credit_lands_on_a_row_the_search_could_serve(
    monkeypatch: pytest.MonkeyPatch,
    credited: list[str],
    scope: ReadFilters,
    bound: dict[str, Any],
    row: str,
) -> None:
    """Fails when the recall credit of a search bounded to an agent, a user, a session or
    a run lands on the newest row of the key, another's: that row's `recall_count` then
    counts a search that could not read it."""
    request = _search(**bound)
    await _written(monkeypatch, scope, lambda: telemetry._schedule_recall_credit(request, [_HIT]))
    assert credited == [row]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("bound", "row"),
    [
        pytest.param({"user_id": "u1", "session_ids": ["s1"]}, OWN, id="session_set"),
        pytest.param({"agent": "*"}, OTHER_AGENT, id="every_agent"),
        pytest.param({"scope": "shared"}, OTHER_AGENT, id="shared_rows"),
    ],
)
async def test_a_searchs_credit_follows_its_session_set_and_names_an_agent_only_when_private(
    monkeypatch: pytest.MonkeyPatch, credited: list[str], bound: dict[str, Any], row: str
) -> None:
    """A search bounded to a session set credits a row of the set. One that reads every
    agent, or the shared rows, bounds its pick to no agent, as its fact leg does."""
    request = _search(**bound)
    await _written(
        monkeypatch, WHOLE_NAMESPACE, lambda: telemetry._schedule_recall_credit(request, [_HIT])
    )
    assert credited == [row]


def _cited(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr("server.memory.app.ask.result._keys_cited", lambda answer, hits: ["k"])
    return SimpleNamespace(
        abstain=False,
        source="synthesized",
        answer="x [k]",
        results=[_HIT],
        consistency="contradicted",
        contradicted_key="k",
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("credit", ["_schedule_cited_used", "_record_contradiction"])
@pytest.mark.parametrize(("scope", "bound", "row"), _READS)
async def test_an_asks_credit_lands_on_a_row_the_ask_could_serve(
    monkeypatch: pytest.MonkeyPatch,
    credited: list[str],
    credit: str,
    scope: ReadFilters,
    bound: dict[str, Any],
    row: str,
) -> None:
    """Fails when the cited-used credit or the contradicted mark of an ask bounded to an
    agent, a user, a session or a run lands on another's row of the key."""
    request = _ask(**bound)
    answered = _cited(monkeypatch)
    await _written(monkeypatch, scope, lambda: getattr(ask_handler, credit)(request, answered))
    assert credited == [row]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("credit", ["recall", "_schedule_cited_used", "_record_contradiction"])
async def test_a_scheduled_credit_keeps_the_read_scope_of_its_request(
    monkeypatch: pytest.MonkeyPatch, credited: list[str], credit: str
) -> None:
    """The body names no user and the token is bounded to one, so the request's read scope
    alone keeps the credit on that user's rows. The credit runs as the task the scheduler
    starts, after the request has ended: fails when that task reads another scope than
    the request's, as one started with an empty context reads the whole namespace."""
    answered = _cited(monkeypatch)
    auth = principal("viewer", org="o", namespaces=("n",))
    try:
        with acting_as(auth):
            bind_request_read_filters(auth, OWN_USER)
            if credit == "recall":
                telemetry._schedule_recall_credit(_search(), [_HIT])
            else:
                getattr(ask_handler, credit)(_ask(), answered)
    finally:
        bind_request_read_filters(None, WHOLE_NAMESPACE)
    assert await after_write.drain() == 1
    assert credited == [OWN_OTHER_SESSION]


_BOUNDS = {"user_id", "session_id", "session_ids", "run_id"}


def _required(function: Any) -> set[str]:
    return {
        name
        for name, p in inspect.signature(function).parameters.items()
        if p.kind is p.KEYWORD_ONLY and p.default is p.empty
    }


def test_the_credit_funnel_requires_the_read_scope_and_the_reads_bounds() -> None:
    """A caller that names no scope or bound fails at the call instead of crediting the
    newest row of the key under any identity, and so does a caller of either pick or of
    the served row's writer."""
    assert _required(usage.record_usage_for_keys) == {"event_type", "scope", "read_agent", *_BOUNDS}
    assert _required(usage.newest_key_ids) == {"scope", "agent", *_BOUNDS}
    assert _required(served.record_served) == {"agent", "scope"}
    assert _required(pg_memory.newest_live_ids) == {"scope", "agent", *_BOUNDS}


class _Statements:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, dict(params or {})))
        return []


@pytest.mark.parametrize("labelled", [False, True])
async def test_the_pick_binds_the_scope_and_the_bounds_once_each(labelled: bool) -> None:
    """The statement of either pick, with a reader's label condition and with none, carries
    the read scope's terms and the fact leg's agent, user, session and run terms."""
    from server.core import label_scope

    ch = _Statements()
    await usage.newest_key_ids(
        "o",
        {"n": ["k"]},
        scope=OWN_SESSION,
        agent="a",
        user_id="u1",
        session_id="s1",
        session_ids=["s1", "s2"],
        run_id="r1",
        label=label_scope.every_row("n") if labelled else None,
        ch=ch,  # type: ignore[arg-type]
    )
    ((sql, params),) = ch.calls
    for term in (
        "user_id = {scope_uid:String}",
        "session_id = {scope_sid:String}",
        "agent = {agent:String}",
        "user_id = {user_id:String}",
        "session_id = {session_id:String}",
        "session_id IN {session_ids:Array(String)}",
        "run_id = {run_id:String}",
    ):
        assert sql.count(f" AND {term}") == 1, term
    named = ("scope_uid", "scope_sid", "agent", "user_id", "session_id", "run_id")
    assert {k: params[k] for k in named} == {
        "scope_uid": "u1",
        "scope_sid": "s1",
        "agent": "a",
        "user_id": "u1",
        "session_id": "s1",
        "run_id": "r1",
    }
    assert params["session_ids"] == ["s1", "s2"]


_EVERY: dict[str, Any] = {
    "agent": None,
    "user_id": None,
    "session_id": None,
    "session_ids": [],
    "run_id": None,
}


@pytest.mark.parametrize("labelled", [False, True])
async def test_a_pick_bounded_to_nothing_adds_no_term(labelled: bool) -> None:
    """A read of every agent, user, session and run picks among every live row of the
    key: the statement tests none of them and binds none of their values."""
    from server.core import label_scope

    ch = _Statements()
    label = label_scope.every_row("n") if labelled else None
    await usage.newest_key_ids(  # type: ignore[arg-type]
        "o", {"n": ["k"]}, scope=WHOLE_NAMESPACE, label=label, ch=ch, **_EVERY
    )
    ((sql, params),) = ch.calls
    reach = sql.partition("tombstoned_at IS NULL")[2]
    assert reach.split() == ["GROUP", "BY", "namespace,", "memory_key"]
    unbound = {"agent", "user_id", "session_id", "session_ids", "run_id", "scope_uid", "scope_sid"}
    assert not unbound & params.keys()


@pytest.mark.parametrize("labelled", [False, True])
async def test_under_postgres_the_pick_takes_the_same_bounds(
    monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """The heads' pick binds the read scope and the read's agent, user, session, session
    set and run, a head that stores no run read as written for none; a bound Postgres
    cannot store names no head, and no statement is sent."""
    from server.core import label_scope, pg

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    label = label_scope.every_row("n") if labelled else None
    bounds: dict[str, Any] = {
        "agent": "a",
        "user_id": "u1",
        "session_id": "s1",
        "session_ids": ["s1", "s2"],
        "run_id": "r1",
    }
    await pg_memory.newest_live_ids("o", [("n", "k")], scope=OWN_SESSION, label=label, **bounds)
    ((sql, args),) = sent
    assert args[:3] == ("o", ["n"], ["k"])
    # the read scope's user and session, then the read's agent, user, session, set and run
    assert args[3:10] == ("u1", "s1", "a", "u1", "s1", ["s1", "s2"], "r1")
    terms = ("user_id = $", "session_id = $", "c.agent = $", "c.user_id = $", "c.session_id = $")
    for n, term in enumerate(terms, start=4):
        assert sql.count(f" AND {term}{n}") == 1, term
    assert sql.count(" AND c.session_id = ANY($9::text[])") == 1
    assert sql.count(" AND coalesce(c.row->>'run_id', '-') = $10") == 1
    sent.clear()
    await pg_memory.newest_live_ids("o", [("n", "k")], scope=WHOLE_NAMESPACE, label=label, **_EVERY)
    ((plain, plain_args),) = sent
    assert plain_args[:3] == ("o", ["n"], ["k"])
    assert not any(term in plain for term in ("c.agent", "c.user_id", "c.session_id", "run_id"))
    sent.clear()
    for name, bad in [(n, "bad\x00") for n in ("agent", "user_id", "session_id", "run_id")] + [
        ("session_ids", ["bad\x00"])
    ]:
        rows = await pg_memory.newest_live_ids(
            "o", [("n", "k")], scope=WHOLE_NAMESPACE, label=label, **{**bounds, name: bad}
        )
        assert rows == [] and sent == [], name
