"""`session.receipt` and `session.list` over a recorded ClickHouse: whose rows they count, what
one failed read leaves, and what a later page checks again."""

from __future__ import annotations

import asyncio
import re
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from server.auth import fail_closed
from server.auth.context import current_auth_var
from server.auth.directory import ClassificationUnavailable, repositories_read
from server.auth.jwt import AuthInfo
from server.code.app import coding_session_reach, session_walk
from server.code.app.call_identity import OwnPrincipals
from server.core import label_scope, pg, request_work
from server.core.ch import statement_timeout_var
from server.core.errors import BackendTimeoutError, ValidationError
from server.core.label_scope import LabelScope
from server.insights.api.models_session import (
    SessionListInput,
    SessionListOutput,
    SessionListRow,
    SessionReceiptInput,
    SessionReceiptOutput,
)
from server.insights.app import session_list
from server.insights.app import session_receipt as app
from server.memory.app import key_holders
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.search import pg_validation
from server.memory.store import reads, usage
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from tests.unit import ch_fake

NOW = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
CONN = "mcp-" + "a" * 40
SHA = "a" * 64
OWN = OwnPrincipals(subjects=["ana"], actors=["human:ana"])

LEDGER_NAMES = "match(run, {session_form:String})"
LEDGER_COST = "countIf(mine) AS own_n"
SHARED = "HAVING uniqExact(session_id) > 1"
CALL_FACTS = "max(trig) AS trigger_v"
LEDGER_LABELS = "SELECT DISTINCT row_labels"
RECEIPT_NAMES = "SELECT DISTINCT ns"
SERVINGS = "groupUniqArray(4)(run)"
SERVED_ANY = "SELECT 1 AS served"
OWN_CALL = "SELECT 1 AS own_call"
TURNS = "FROM loom.agent_turn_usage"
HEADS = "FROM loom.memory\n"
SIGNALS = "FROM loom.memory_usage_events"
STATES = "FROM loom.run_state"


def ledger_row(ns: str, part: str, usd: str, **kw: Any) -> dict[str, Any]:
    zero = dict.fromkeys(("in_sum", "out_sum", "embed_sum", "unpriced_sum", "estimated_n"), 0)
    first = NOW - timedelta(hours=2)
    row = {"ns": ns, "part": part, "own_n": 1 if part == "request" else 0}
    return {**row, **zero, "usd_sum": Decimal(usd), "first_at": first, "last_at": NOW, **kw}


def turn_row(ns: str, usd: str) -> dict[str, Any]:
    first = NOW - timedelta(hours=2)
    row = {"ns": ns, "unpriced": 0, "usd_sum": Decimal(usd), "in_sum": 1, "out_sum": 1}
    return {**row, "client": "claude-code", "first_at": first, "last_at": NOW}


def served_row(ns: str, key: str, n: int) -> dict[str, Any]:
    return {
        "ns": ns,
        "mem_key": key,
        "answer": f"r{n}",
        "request": f"r{n}",
        "served_at": NOW - timedelta(minutes=60 - n),
        "operation_v": "memory.search",
        "version_v": 1,
        "sha_v": SHA,
        "runs_v": ["R"],
        "own_v": 1,
    }


class Session:
    """The rows a session has, and the roles its caller holds."""

    def __init__(self, ch: ch_fake.RecordingCH) -> None:
        self.ch = ch
        self.readable = {"team"}
        self.admin: set[str] = set()
        # whose viewer check, and whose admin check, could not be verified
        self.unverified: set[str] = set()
        self.admin_unverified: set[str] = set()
        self.places: set[str] = set()  # another person's own
        self.ledger: list[dict[str, Any]] = []
        self.turns: list[dict[str, Any]] = []
        self.served: list[dict[str, Any]] = []
        self.runs: list[dict[str, Any]] = []
        self.own = OWN
        self.reach_asked = 0

    def answers(self, needle: str, answer: Any) -> Any:
        """Gives the read `needle` another answer; the one it had."""
        route = next(r for r in self.ch._routes if r.needle == needle)
        had, route.answer = route.answer, answer
        return had

    def fails(self, needle: str) -> Any:
        """Makes the read `needle` time out; the answer it had."""

        def late(*_: Any) -> list[dict[str, Any]]:
            raise BackendTimeoutError("late")

        return self.answers(needle, late)


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> Session:
    ch = ch_fake.RecordingCH()
    s = Session(ch)

    def namespaces(rows: list[dict[str, Any]], **kw: Any) -> list[dict[str, Any]]:
        return [{"ns": ns, **kw} for ns in sorted({r["ns"] for r in rows})]

    ch.on(RUNS_ROUTE, lambda sql, p: _runs_read(s.runs, sql, p))
    ch.on(LEDGER_NAMES, lambda *_: namespaces(s.ledger, conn_of=[(CONN, "ana")]))
    ch.on(LEDGER_COST, lambda *_: s.ledger)
    ch.on(SHARED, [])
    ch.on(CALL_FACTS, [])
    ch.on(LEDGER_LABELS, [])
    ch.on(RECEIPT_NAMES, lambda *_: namespaces(s.served))
    ch.on(SERVINGS, lambda *_: s.served)
    ch.on(TURNS, lambda *_: s.turns)
    ch.on(HEADS, [])
    ch.on(SIGNALS, [])
    ch.on(STATES, [])
    ch.install(monkeypatch, "server.tasks.app.coding_sessions")

    async def row_reach(org: str, ns: str, role: Role) -> bool | None:
        if role is Role.VIEWER:
            s.reach_asked += 1
            return None if ns in s.unverified else ns in s.readable
        assert role is Role.ADMIN
        return None if ns in s.admin_unverified else ns in s.admin

    async def others_places(org: str, asked: Any) -> frozenset[str]:
        return frozenset(s.places.intersection(asked))

    async def own_principals(org: str) -> OwnPrincipals:
        return s.own

    monkeypatch.setattr(coding_session_reach, "row_reach", row_reach)
    monkeypatch.setattr(coding_session_reach, "others_places", others_places)
    monkeypatch.setattr(app, "own_principals", own_principals)
    monkeypatch.setattr(app, "utc_now", lambda: NOW)
    app._RECEIPTS.clear()
    return s


RUN_NAMESPACES = "min(started_at) AS began"
RUNS_PAGE = "LIMIT 1 BY namespace, run_id"
# A read of the runs, not a check of a request of the caller's own over them.
RUNS_ROUTE = re.compile(r"\A(?![\s\S]*AS own_call)[\s\S]*FROM loom\.agent_runs")


def _runs_read(runs: list[dict[str, Any]], sql: str, params: Any) -> list[dict[str, Any]]:
    """A read of `loom.agent_runs` as the store makes it: a page of the namespaces the
    session's runs lie in, in name order past the cursor, among the names it is bounded
    to; the runs in `(namespace, run_id)` order, of the namespaces it names or of every
    namespace; the pairs still in the session; or the rows of a run."""

    def pair(r: dict[str, Any]) -> tuple[str, str]:
        return r["namespace"], r["run_id"]

    def bound(prefix: str) -> set[str] | None:
        parts = [v for k, v in params.items() if k == prefix or k.startswith(f"{prefix}_")]
        return {name for part in parts for name in part} if parts else None

    if RUN_NAMESPACES in sql:
        among = bound("among")
        began: dict[str, datetime] = {}
        for r in runs:
            if r["namespace"] > params["after"] and (among is None or r["namespace"] in among):
                began[r["namespace"]] = min(r["started_at"], began.get(r["namespace"], NOW))
        listed = [{"namespace": ns, "began": began[ns]} for ns in sorted(began)]
        return listed[: params["lim"]]
    if RUNS_PAGE in sql:
        names = bound("ns")
        named = (r for r in runs if names is None or r["namespace"] in names)
        return sorted(named, key=pair)[: params["lim"]]
    if "pairs" in params:
        return [r for r in runs if pair(r) in {tuple(p) for p in params["pairs"]}]
    return runs


def ask(**kw: Any) -> tuple[SessionReceiptOutput, list[str]]:
    """One request, with what it noted as degraded."""
    out, noted, _ = ask_marked(**kw)
    return out, noted


def ask_marked(**kw: Any) -> tuple[SessionReceiptOutput, list[str], bool]:
    """One request, with what it noted as degraded and whether its row is the server's
    (`fail_closed.answered_unverified`)."""

    async def one() -> tuple[SessionReceiptOutput, list[str], bool]:
        degradations.begin()
        request_work.begin()
        body = {"org": "o", "session_id": "s", **kw}
        out = await app.handle_session_receipt(SessionReceiptInput(**body))
        return out, degradations.current(), fail_closed.answered_unverified()

    return asyncio.run(one())


NOTHING = {"empty_reason": "no_such_session", "cost": None, "reads": None, "coverage": None}


def test_a_target_is_one_of_session_and_run(session: Session) -> None:
    for body in ({"session_id": "-"}, {"run_id": "r"}):
        with pytest.raises(ValidationError):
            ask(**body)
    assert session.ch.calls == []


def test_nothing_visible_reads_as_no_such_session(session: Session) -> None:
    missing, _ = ask(session_id="other")
    assert missing.model_dump().items() >= NOTHING.items()

    def hidden() -> dict[str, Any]:
        return ask()[0].model_dump() | {"session_id": "other"}

    # In a namespace the caller does not read, and in another person's own place, an
    # administered one too.
    session.ledger = [ledger_row("theirs", "request", "1")]
    assert hidden() == missing.model_dump()
    session.readable, session.admin, session.places = {"theirs"}, {"theirs"}, {"theirs"}
    assert hidden() == missing.model_dump()
    # In one it reads, where the session's calls are all another person's.
    session.admin, session.places = set(), set()
    session.ledger, session.turns = [ledger_row("theirs", "worker", "1")], [turn_row("theirs", "9")]
    assert hidden() == missing.model_dump()


def test_a_run_names_no_session_the_caller_sees_nothing_of(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer kept for the session's id echoes it; the one for a run of it does not."""

    async def session_of(org: str, run_id: str) -> str:
        return "s"

    monkeypatch.setattr(app, "_session_of", session_of)
    session.ledger = [ledger_row("team", "worker", "1")]
    by_id, by_run = ask()[0], ask(session_id="", run_id="R")[0]
    assert (by_id.session_id, by_run.session_id) == ("s", "")
    assert by_id.empty_reason == by_run.empty_reason == "no_such_session"


def test_worker_spend_needs_a_row_of_ones_own(session: Session) -> None:
    session.readable = {"team", "other"}
    session.ledger = [
        ledger_row("team", "request", "0.01"),
        ledger_row("team", "worker", "0.02"),
        ledger_row("other", "worker", "0.4"),
    ]
    session.turns = [turn_row("team", "4"), turn_row("other", "50")]
    out, _ = ask()
    assert out.cost is not None and out.cost.total is not None
    assert (out.cost.loom_background.usd, out.cost.total.usd, out.own) == (0.02, 4.03, True)
    # A memory served to the caller there is a row of its own too.
    session.served = [served_row("other", "k", 1)]
    app._RECEIPTS.clear()
    out, _ = ask()
    assert out.cost is not None and out.cost.loom_background.usd == 0.42
    # An admin sees all of a session none of whose calls is its own.
    session.served, session.admin = [], {"other"}
    session.ledger = [ledger_row("other", "request", "1", own_n=0)]
    app._RECEIPTS.clear()
    out, _ = ask()
    assert (out.empty_reason, out.own) == ("", False)


@pytest.mark.parametrize(
    ("fails", "effect", "left"),
    [(LEDGER_COST, "cost_unread", "reads"), (SERVINGS, "reads_unread", "cost")],
)
def test_one_half_failing_leaves_the_other(
    session: Session, fails: str, effect: str, left: str
) -> None:
    session.ledger = [ledger_row("team", "request", "0.01")]
    session.served = [served_row("team", "k", 1)]
    answer = session.fails(fails)
    out, noted = ask()
    assert [name for name in ("cost", "reads") if getattr(out, name) is not None] == [left]
    assert any(effect in note for note in noted)
    # Not kept: the next read asks again.
    session.answers(fails, answer)
    out, noted = ask()
    assert out.cost is not None and out.reads is not None and not noted
    # Neither half: the error, not an empty receipt.
    for half in (LEDGER_COST, SERVINGS):
        session.fails(half)
    app._RECEIPTS.clear()
    with pytest.raises(BackendTimeoutError):
        ask()


@pytest.mark.parametrize("fails", [LEDGER_COST, SERVINGS])
def test_a_failed_half_is_no_missing_session(session: Session, fails: str) -> None:
    """The caller's only rows are in the half that failed: the read says it failed, not that
    the session does not exist."""
    if fails == LEDGER_COST:
        session.ledger = [ledger_row("team", "request", "0.01")]
    else:
        session.served = [served_row("team", "k", 1)]
    session.fails(fails)
    with pytest.raises(BackendTimeoutError):
        ask()


def test_unread_run_states_leave_the_receipt(session: Session) -> None:
    begun = {"namespace": "team", "run_id": "R", "started_at": NOW - timedelta(hours=1)}
    session.runs = [{**begun, "completed_at": None, "metadata": "{}"}]
    session.ledger = [ledger_row("team", "request", "0.01")]
    session.served = [served_row("team", "k", 1)]
    state = {"namespace": "team", "run_id": "R", "actor": "human:ana", "last_activity_at": NOW}
    state |= {"client": "codex", "repo_name": "acme/app", "branch": "main"}
    session.answers(STATES, [state])
    out, noted = ask()
    assert (out.client, out.repo, out.branch, noted) == ("codex", "acme/app", "main", [])
    app._RECEIPTS.clear()
    session.fails(STATES)
    out, noted = ask()
    assert (out.client, out.repo, out.branch) == ("", "", "")
    assert out.cost is not None and out.reads is not None
    assert any("runs_unread" in note for note in noted)


@pytest.mark.parametrize(
    ("module", "most", "needle"),
    [(reads, "_HEADS_MAX", HEADS), (usage, "_SIGNALS_MAX", SIGNALS)],
)
def test_a_cut_read_of_what_became_of_a_memory_fails(
    session: Session, monkeypatch: pytest.MonkeyPatch, module: Any, most: str, needle: str
) -> None:
    """A head or a report left out would read as a deleted memory or as one of no use."""
    head = {"namespace": "team", "memory_key": "k", "mid": "m", "head_version": 1, "gone": 0}
    head |= {"head_status": "active", "head_sha": SHA, "head_pinned": 0, "head_verified": 0}
    rows = {HEADS: head, SIGNALS: {"ns": "team", "mid": "m", "outcome": "used", "at": NOW}}
    for route, row in rows.items():
        session.answers(route, [row])
    session.ledger = [ledger_row("team", "request", "0.01")]
    session.served = [served_row("team", "k", 1)]
    monkeypatch.setattr(module, most, 1)
    out, _ = ask()
    assert out.reads is not None
    (item,) = out.reads[0].items
    assert (item.since, item.used) == ("current", True)
    app._RECEIPTS.clear()
    session.answers(needle, [rows[needle]] * 2)
    out, noted = ask()
    assert out.reads is None and out.cost is not None
    assert any("reads_unread" in note for note in noted)


def list_sessions(**kw: Any) -> SessionListOutput:
    return list_marked(**kw)[0]


def list_marked(**kw: Any) -> tuple[SessionListOutput, bool]:
    """One listing, and whether its row is the server's."""

    async def one() -> tuple[SessionListOutput, bool]:
        degradations.begin()
        request_work.begin()
        out = await session_list.handle_session_list(SessionListInput(org="o", **kw))
        return out, fail_closed.answered_unverified()

    return asyncio.run(one())


def test_a_session_an_unverified_check_alone_hides_marks_the_request(session: Session) -> None:
    """A receipt that answers no such session because a check of the caller's grant could
    not be verified, as a viewer or as an admin, notes it and marks the request the
    server's: an outage of the grants is no missing session. A receipt the other namespaces
    still show, and a session that is not there, mark nothing."""
    session.ledger = [ledger_row("team", "request", "1")]
    session.unverified = {"team"}
    out, noted, marked = ask_marked()
    assert out.model_dump().items() >= NOTHING.items()
    assert marked and any("session_reach_unverified" in note for note in noted)
    # The caller administers the namespace, where the session made no call of its own.
    session.unverified, session.admin_unverified = set(), {"team"}
    session.ledger, session.turns = [ledger_row("team", "worker", "1")], [turn_row("team", "9")]
    out, noted, marked = ask_marked()
    assert out.empty_reason == "no_such_session" and marked
    session.admin = {"team"}
    session.admin_unverified = set()
    assert ask_marked()[0].empty_reason == ""
    # Another namespace answers: the receipt is whole without the unverified one.
    session.readable, session.unverified = {"team", "other"}, {"other"}
    session.ledger = [ledger_row("team", "request", "1"), ledger_row("other", "request", "2")]
    session.turns = []
    app._RECEIPTS.clear()
    out, noted, marked = ask_marked()
    assert out.empty_reason == "" and out.cost is not None
    assert {tuple(st.params["ns"]) for st in session.ch.statements(LEDGER_COST)} == {("team",)}
    assert any("session_reach_unverified" in note for note in noted) and not marked
    session.ledger = []
    out, noted, marked = ask_marked(session_id="other")
    assert out.model_dump().items() >= NOTHING.items() and not marked


def test_a_listing_an_unverified_check_alone_empties_marks_the_request(session: Session) -> None:
    """No session is listed, and a check that decides what is listed could not be verified:
    the request is the server's. That is the viewer check of the namespace asked, or its
    admin check for an admin with no session of their own there; with no namespace asked,
    the viewer check of one of the caller's runs' namespaces while the other holds no
    session of theirs, but not an admin check, which then decides nothing listed. A
    namespace the caller does not read marks nothing."""
    empty = SessionListOutput(sessions=[])
    session.unverified = {"team"}
    assert list_marked(namespace="team") == (empty, True)
    session.unverified, session.admin_unverified = set(), {"team"}
    assert list_marked(namespace="team") == (empty, True)

    def runs_in(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"namespace": "x"}, {"namespace": "y"}] if "SELECT DISTINCT" in sql else []

    session.answers(STATES, runs_in)
    session.readable, session.admin_unverified, session.unverified = {"x", "y"}, set(), {"x"}
    assert list_marked() == (empty, True)
    session.unverified, session.admin_unverified = set(), {"y"}
    assert list_marked() == (empty, False)
    session.admin_unverified, session.readable = set(), set()
    assert list_marked(namespace="team") == (empty, False)


def test_without_sign_in_both_ops_call_a_session_ones_own(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No caller has a principal then, and each row holds the placeholder its table stores
    for none. With sign-in on such a row is nobody's."""

    def ledger(_: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [ledger_row("team", "request", "1", own_n=int("" in params["own_subjects"]))]

    def states(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "-" not in params["own_actors"]:
            return []
        if "SELECT DISTINCT namespace" in sql:
            return [{"namespace": "team"}]
        row = {"sid": "s", "client_v": "codex", "actor_v": "-", "repo_v": "", "branch_v": ""}
        return [{**row, "first_at": NOW, "last_at": NOW}]

    session.own, session.admin = OwnPrincipals([], []), {"team"}
    session.ledger = [ledger_row("team", "request", "1")]
    session.answers(LEDGER_COST, ledger)
    session.answers(STATES, states)
    session.ch.on("AS served", [])
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert ask()[0].own is True
    assert [s.own for s in list_sessions().sessions] == [True]
    app._RECEIPTS.clear()
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    assert ask()[0].own is False
    assert list_sessions().sessions == []


def test_the_sentinel_namespace_lists_ones_own_anywhere(session: Session) -> None:
    """A namespace of "-" names none, as "" does: the list is the caller's own sessions in
    each namespace their runs named, while the input keeps the name as it was sent."""

    def states(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT DISTINCT namespace" in sql:
            return [{"namespace": "team"}]
        row = {
            "sid": "s",
            "client_v": "codex",
            "actor_v": "human:ana",
            "repo_v": "",
            "branch_v": "",
        }
        return [{**row, "first_at": NOW, "last_at": NOW}]

    session.answers(STATES, states)
    session.ch.on("AS served", [])
    assert SessionListInput(org="o", namespace="-").namespace == "-"
    listed = list_sessions(namespace="-").sessions
    assert [(s.session_id, s.own) for s in listed] == [("s", True)]
    assert listed == list_sessions().sessions


def test_a_branch_that_names_none_lists_no_session(session: Session) -> None:
    """One of control characters alone is cleaned to nothing, which the statement would read
    as no branch asked for."""
    assert list_sessions(namespace="team", branch="\x07").sessions == []
    assert session.ch.statements(STATES) == []
    assert list_sessions(namespace="team", branch="main").sessions == []
    (statement,) = session.ch.statements(STATES)
    assert statement.params["branch"] == "main"


@pytest.mark.parametrize(
    ("holds", "served"),
    [
        ({"readable": {"team", "library"}, "admin": {"team", "library"}}, 3),
        ({"readable": {"team", "library"}, "admin": {"team"}}, 1),  # the caller's own
        ({"admin": {"team"}}, 0),
        ({"readable": {"team", "library"}, "admin": {"team", "library"}, "places": {"library"}}, 0),
    ],
)
def test_a_count_follows_the_namespace_the_memories_came_from(
    session: Session, holds: dict[str, set[str]], served: int
) -> None:
    """The session ran in the team and was served from the library alone."""
    vars(session).update(holds)
    row = {"sid": "s", "client_v": "codex", "actor_v": "human:bob", "repo_v": "", "branch_v": ""}
    session.answers(STATES, [{**row, "first_at": NOW, "last_at": NOW}])
    session.ch.on("AS own_served", [{"sid": "s", "ns": "library", "served": 3, "own_served": 1}])
    listed = list_sessions(namespace="team").sessions
    assert [(s.session_id, s.memories_served) for s in listed] == [("s", served)]


def test_a_session_list_answers_the_fields_asked_for(session: Session) -> None:
    """Fails when a list without `fields` loses one, a projected row loses the id that
    session.receipt takes, or an unknown name is dropped without a word."""
    row = {"sid": "s", "client_v": "codex", "actor_v": "ana", "repo_v": "", "branch_v": "main"}
    session.answers(STATES, [{**row, "first_at": NOW, "last_at": NOW}])
    session.ch.on("AS served", [])
    (whole,) = list_sessions(namespace="team").model_dump()["sessions"]
    assert set(whole) == set(SessionListRow.model_fields)
    asked = list_sessions(namespace="team", fields=["branch"]).model_dump()
    assert asked["sessions"] == [{"session_id": "s", "branch": "main"}]
    for readable in ({"team"}, set()):  # also where the list would be empty
        session.readable = readable
        with pytest.raises(ValidationError, match="unknown field secret"):
            list_sessions(namespace="team", fields=["secret"])


def test_a_moved_label_scope_reads_again(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """A lapsed label hides a memory's heads and leaves the reach as it was."""
    unheld: dict[str, tuple[str, ...]] = {}

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=tuple(sorted(set(targets))), unheld=dict(unheld))

    monkeypatch.setattr(label_scope, "scope", scope)
    session.served = [served_row("team", "k", 1)]
    ask()
    ask()
    assert len(session.ch.statements(HEADS)) == 1
    unheld["team"] = ("group:eng",)
    ask()
    assert len(session.ch.statements(HEADS)) == 2


def test_the_span_holds_the_counts_alone(session: Session) -> None:
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    session.served = [served_row("team", f"k{n}", n) for n in range(3)]
    with provider.get_tracer(__name__).start_as_current_span("receipt"):
        ask(limit=1)
    with provider.get_tracer(__name__).start_as_current_span("list"):
        list_sessions(namespace="team")
    assert [dict(span.attributes or {}) for span in exporter.get_finished_spans()] == [
        {"loom.session.results": 3, "loom.session.truncated": False},
        {"loom.session.results": 0, "loom.session.truncated": False},
    ]
    provider.shutdown()


def test_page_two_reruns_the_gate(session: Session) -> None:
    session.served = [served_row("team", f"k{n}", n) for n in range(5)]
    first, _ = ask(limit=2)
    assert first.reads is not None and first.totals is not None
    assert ([r.request_id for r in first.reads], first.totals.memories) == (["r0", "r1"], 5)
    read = len(session.ch.statements(SERVINGS))
    second, _ = ask(limit=2, cursor=first.next_cursor)
    third, _ = ask(limit=2, cursor=second.next_cursor)
    assert second.reads is not None and third.reads is not None
    assert [r.request_id for r in (*second.reads, *third.reads)] == ["r2", "r3", "r4"]
    assert third.next_cursor == ""
    # Cut from the receipt page 1 built, after the reach was asked again.
    assert (len(session.ch.statements(SERVINGS)), session.reach_asked) == (read, 3)
    session.readable = set()
    revoked, _ = ask(limit=2, cursor=first.next_cursor)
    assert (revoked.empty_reason, revoked.reads) == ("no_such_session", None)


def test_the_cost_alone_reads_no_memory(session: Session) -> None:
    session.served = [served_row("team", "k", 1)]
    out, _ = ask(include=["cost"])
    assert (out.reads, out.totals, out.own) == (None, None, True)
    assert out.cost is not None
    assert session.ch.statements(HEADS) == [] and session.ch.statements(CALL_FACTS) == []


def test_each_statement_binds_its_tables_spelling(session: Session) -> None:
    """A ledger row and a receipt hold the token's bare subject, a run's live state the
    actor: a statement that bound the other spelling would find no row of the caller's."""
    session.ledger = [ledger_row("team", "request", "0.01")]
    session.served = [served_row("team", "k", 1)]
    ask()
    for needle, column in ((LEDGER_COST, "subject"), (CALL_FACTS, "subject"), (SERVINGS, "actor")):
        (statement,) = session.ch.statements(needle)
        assert f"lowerUTF8({column}) IN {{own_subjects:Array(String)}}" in statement.sql
        assert (statement.params["own_subjects"], statement.params["admin"]) == (["ana"], [])
    # The unnamed work of the caller's own connection is looked for by its run.
    (cost,) = session.ch.statements(LEDGER_COST)
    assert cost.params["conns"] == [CONN] and "{conns:Array(String)}" in cost.sql
    # A row for each part of each namespace read, however many there are.
    (turns,) = session.ch.statements(TURNS)
    assert (cost.params["lim"], turns.params["lim"]) == (3, 1)


def test_an_administered_namespace_reached_only_by_hidden_receipts_shows_no_session(
    session: Session,
) -> None:
    """Fails when the administrator of a namespace the session reached only through receipts
    of memories its labels hide gets an empty receipt where a session with nothing there
    answers as one that does not exist: the namespaces of the receipts are read unjudged,
    and the judged servings hold none of them."""
    session.admin = {"team"}
    nothing = ask()[0]
    session.answers(RECEIPT_NAMES, [{"ns": "team"}])
    app._RECEIPTS.clear()
    hidden = ask()[0]
    assert hidden.model_dump() == nothing.model_dump()
    assert hidden.empty_reason == "no_such_session"
    # A memory the caller is served there, or a call there, shows the session.
    for served, ledger in (
        ([served_row("team", "k", 1)], []),
        ([], [ledger_row("team", "x", "1")]),
    ):
        session.served, session.ledger = served, ledger
        app._RECEIPTS.clear()
        assert ask()[0].empty_reason == ""


def _paged(names: list[str]) -> Any:
    """The namespaces a session was served from, as the read of them lists them: in name
    order past `after`, one past the bound."""

    def page(sql: str, params: Any) -> list[dict[str, Any]]:
        after = params.get("after", "")
        return [{"ns": ns} for ns in sorted(names) if ns > after][:513]

    return page


def _paged_calls(names: list[str]) -> Any:
    """The namespaces a session's calls were made in, as the read of them lists them: in
    name order past `after`, one past the bound."""

    def page(sql: str, params: Any) -> list[dict[str, Any]]:
        after = params.get("after", "")
        return [{"ns": ns, "conn_of": []} for ns in sorted(names) if ns > after][:513]

    return page


def _run(ns: str, run_id: str, started: datetime = NOW - timedelta(hours=1)) -> dict[str, Any]:
    begun = {"namespace": ns, "run_id": run_id, "started_at": started}
    return {**begun, "completed_at": None, "metadata": "{}"}


def test_a_namespace_past_a_first_page_the_caller_does_not_read_is_read(
    session: Session,
) -> None:
    """Fails when namespaces the caller does not read fill the first page of those a
    session's calls were made in, or it was served from, and one past them that it reads
    is left out: the first page then decides what the receipt reads. The walk reads past
    them, keeps the one it reads, and marks no cut."""
    hidden = [f"h{i:03d}" for i in range(513)]
    session.answers(LEDGER_NAMES, _paged_calls([*hidden, "zc"]))
    session.answers(RECEIPT_NAMES, _paged([*hidden, "zs"]))
    session.answers(SERVINGS, lambda sql, p: [r for r in session.served if r["ns"] in p["ns"]])
    session.answers(LEDGER_COST, lambda sql, p: [r for r in session.ledger if r["ns"] in p["ns"]])
    session.ledger = [ledger_row("zc", "request", "1")]
    session.served = [served_row("zs", "z", 2)]
    session.readable = {"zc", "zs"}
    out, noted = ask()
    assert out.empty_reason == "" and out.cost is not None and noted == []
    assert [r.request_id for r in out.reads or []] == ["r2"]
    assert out.coverage is not None and out.coverage.truncated is False
    (cost,) = session.ch.statements(LEDGER_COST)
    assert cost.params["ns"] == ["zc", "zs"]
    for needle in (LEDGER_NAMES, RECEIPT_NAMES):
        assert [s.params["after"] for s in session.ch.statements(needle)] == ["", "h512"]


def test_namespaces_the_caller_reads_past_the_bound_answer_truncated_not_missing(
    session: Session,
) -> None:
    """Fails when a session whose calls lie in more namespaces the caller reads than one
    receipt reads, with nothing shown in those it reads and a request of its own past
    them, answers as one that does not exist: the cut shows the session."""
    names = [f"a{i:03d}" for i in range(520)]
    session.answers(LEDGER_NAMES, _paged_calls(names))
    session.ch.on(OWN_CALL, lambda sql, p: [{"own_call": 1}] if "a519" in p["ns"] else [])
    session.readable = set(names)
    out, noted = ask()
    assert out.empty_reason == "" and noted == []
    assert out.coverage is not None and out.coverage.truncated is True
    assert [s.params["ns"] for s in session.ch.statements(OWN_CALL)] == [
        names[512:513],
        names[513:520],
    ]


def test_a_namespace_past_the_bound_it_is_served_from_marks_the_cut(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the cut follows how many namespaces a session was served from rather than
    where past the bound the caller is served a memory: one past the bound that it reads
    marks the cut where it is served from it, judged where labels may hide a row, as its
    servings are. A namespace it does not read, however many, marks none, and each page is
    read after the last name of the one before."""
    first = [f"n{i:03d}" for i in range(512)]
    hidden = [f"p{i:03d}" for i in range(513)]
    session.answers(RECEIPT_NAMES, _paged([*first, *hidden, "zz"]))
    served_in: set[str] = set(hidden)
    session.ch.on(
        SERVED_ANY, lambda sql, p: [{"served": 1}] if served_in.intersection(p["ns"]) else []
    )
    session.ledger = [ledger_row("team", "request", "1")]
    session.readable = session.admin = {"team", *first}

    def truncated() -> bool:
        app._RECEIPTS.clear()
        session.ch.calls.clear()
        out, noted = ask()
        assert out.coverage is not None and noted == []
        return out.coverage.truncated

    def checks() -> list[tuple[list[str], list[str] | None]]:
        """The namespaces each check of the cut read, and those it judged."""
        return [(s.params["ns"], s.params.get("judged")) for s in session.ch.statements(SERVED_ANY)]

    def pages() -> list[str]:
        return [s.params["after"] for s in session.ch.statements(RECEIPT_NAMES)]

    assert truncated() is False and checks() == [] and pages() == ["", "p000", "zz"]
    session.readable = {"team", *first, "p001"}
    assert truncated() is True and checks() == [(["p001"], None)] and pages() == ["", "p000"]
    served_in.clear()
    assert truncated() is False and checks() == [(["p001"], None)]
    assert pages() == ["", "p000", "zz"]
    # Where the labels may hide a row, the namespaces it reads past the bound are judged.
    monkeypatch.setattr(label_scope, "_labels_possible", AsyncMock(return_value=True))
    monkeypatch.setattr(key_holders, "reads_every_memory_set_in", AsyncMock(return_value=set()))
    served_in.add("p001")
    assert truncated() is True and checks()[-1] == (["p001"], ["p001"])


def test_calls_past_the_bound_mark_the_cut_only_where_the_caller_is_shown_one(
    session: Session,
) -> None:
    """Fails when the namespaces a session's calls were made in mark the cut by how many
    there are: more than one read lists, those past the bound all hidden from the caller,
    must answer not truncated, and the calls of every namespace it reads within the bound
    are read. A namespace past the bound that it reads marks the cut where it is shown a
    call there: a request of its own, or any call of one it administers, with no
    statement. Another person's request where it only views marks none."""
    first = [f"a{i:03d}" for i in range(512)]
    hidden = [f"h{i:03d}" for i in range(600)]
    session.answers(LEDGER_NAMES, _paged_calls([*first, *hidden, "zz"]))
    own_in: set[str] = set()
    session.ch.on(
        OWN_CALL, lambda sql, p: [{"own_call": 1}] if own_in.intersection(p["ns"]) else []
    )
    costed: list[list[str]] = []

    def cost(sql: str, params: Any) -> list[dict[str, Any]]:
        costed.append(params["ns"])
        return session.ledger

    session.answers(LEDGER_COST, cost)
    session.ledger = [ledger_row("a000", "request", "1")]
    session.readable = set(first)

    def truncated() -> bool:
        app._RECEIPTS.clear()
        session.ch.calls.clear()
        costed.clear()
        out, noted = ask()
        assert out.coverage is not None and noted == []
        return out.coverage.truncated

    def pages() -> list[str]:
        return [s.params["after"] for s in session.ch.statements(LEDGER_NAMES)]

    def checks() -> list[list[str]]:
        return [s.params["ns"] for s in session.ch.statements(OWN_CALL)]

    assert truncated() is False and pages() == ["", "h000", "h513"] and checks() == []
    assert costed == [first]
    session.readable = {*first, "zz"}
    assert truncated() is False and checks() == [["zz"]]
    own_in.add("zz")
    assert truncated() is True and checks() == [["zz"]]
    own_in.clear()
    session.admin = {"zz"}
    assert truncated() is True and checks() == []


def test_runs_past_the_bound_mark_the_cut_only_where_the_receipt_shows_one(
    session: Session,
) -> None:
    """Fails when the runs of a session mark the cut by how many there are, or are read by
    how many lie where the caller is shown none. The namespaces the runs lie in are read
    page by page, past those the caller does not read, and the runs only among those it
    reads. More runs there than one read lists mark the cut where the receipt would show
    a run past the bound: in a namespace the caller administers, with no statement, or
    where it holds a request of its own in the session, over every run there. Another
    person's run where it only views, or in another person's own place, marks none."""
    hidden = [f"h{i:03d}" for i in range(600)]
    session.runs = [_run(ns, "r000") for ns in hidden]
    session.runs += [_run("team", f"r{i:03d}") for i in range(256)]
    session.runs += [_run("x-hidden", f"r{i:04d}") for i in range(2000)]
    session.ledger = [ledger_row("team", "request", "1")]
    own_in: set[str] = set()
    session.ch.on(
        OWN_CALL, lambda sql, p: [{"own_call": 1}] if own_in.intersection(p["ns"]) else []
    )

    def truncated() -> bool:
        app._RECEIPTS.clear()
        session.ch.calls.clear()
        out, noted = ask()
        assert out.coverage is not None and noted == []
        return out.coverage.truncated

    def pages() -> list[str]:
        return [s.params["after"] for s in session.ch.statements(RUN_NAMESPACES)]

    def runs_read() -> list[list[str]]:
        return [s.params["ns"] for s in session.ch.statements(RUNS_PAGE)]

    def checks() -> list[tuple[list[str], list[str]]]:
        every_run = "run_id IN (SELECT run_id FROM loom.agent_runs"
        statements = session.ch.statements(OWN_CALL)
        assert all(every_run in s.sql for s in statements)
        return [(s.params["ns"], s.params["runs"]) for s in statements]

    assert truncated() is False and pages() == ["", "h512"] and runs_read() == [["team"]]
    assert checks() == []
    session.runs.append(_run("zz", "r000"))
    session.readable = {"team", "zz"}
    assert truncated() is False and checks() == [(["zz"], [])]
    assert runs_read() == [["team", "zz"]]
    own_in.add("zz")
    assert truncated() is True and checks() == [(["zz"], [])]
    own_in.clear()
    session.admin = {"zz"}
    assert truncated() is True and checks() == []
    session.admin, session.places = set(), {"zz"}
    assert truncated() is False and checks() == [] and runs_read() == [["team"]]


def test_runs_in_more_namespaces_than_one_walk_keeps_mark_the_cut_where_shown(
    session: Session,
) -> None:
    """Fails when runs in more namespaces the caller reads than one walk keeps mark the
    cut by how many there are: a namespace past the bound marks it where the caller holds
    a request of its own in the session there, each page past the bound checked once. The
    runs are read among the namespaces kept, and those past their bound are checked in
    one statement over the namespaces they lie in, unless the namespaces marked the cut."""
    names = [f"a{i:03d}" for i in range(520)]
    session.runs = [_run(ns, "r000") for ns in names]
    session.ledger = [ledger_row("a000", "request", "1")]
    session.readable = set(names)
    own_in: set[str] = set()
    session.ch.on(
        OWN_CALL, lambda sql, p: [{"own_call": 1}] if own_in.intersection(p["ns"]) else []
    )

    def truncated() -> bool:
        app._RECEIPTS.clear()
        session.ch.calls.clear()
        out, noted = ask()
        assert out.coverage is not None and noted == []
        return out.coverage.truncated

    def checks() -> list[list[str]]:
        return [s.params["ns"] for s in session.ch.statements(OWN_CALL)]

    walked = [names[512:513], names[513:]]
    assert truncated() is False and checks() == [*walked, names[256:512]]
    (read,) = session.ch.statements(RUNS_PAGE)
    assert sorted(n for k, v in read.params.items() if k.startswith("ns") for n in v) == names[:512]
    own_in.add("a300")
    assert truncated() is True and checks() == [*walked, names[256:512]]
    own_in.clear()
    own_in.add("a519")
    assert truncated() is True and checks() == walked


def test_a_viewer_with_no_rows_in_a_session_of_many_runs_sees_no_session(
    session: Session,
) -> None:
    """Fails when a viewer with no row of its own in a session of more runs than one
    receipt reads, all of them another person's in a namespace it only views, is told
    anything but what a session that does not exist answers."""
    session.runs = [_run("team", f"r{i:03d}") for i in range(300)]
    session.ch.on(OWN_CALL, [])
    many, noted = ask()
    session.runs = []
    app._RECEIPTS.clear()
    assert many.model_dump() == ask()[0].model_dump()
    assert many.empty_reason == "no_such_session" and noted == []


def test_a_session_of_many_runs_is_read_within_the_walks_seconds(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when how long the walk of a session's runs takes follows how many runs lie
    where the caller is shown none: thousands of another person's runs in a namespace it
    only views, and in one it does not read, take a few statements, so a viewer with no
    row answers as for a session that does not exist, within the walk's seconds, where
    each read of the runs takes a tenth of them."""
    clock = [0.0]
    monkeypatch.setattr(session_walk, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(session_walk, "deadline", lambda op: clock[0] + 1.0)

    def runs_read(sql: str, params: Any) -> list[dict[str, Any]]:
        clock[0] += 0.1
        return _runs_read(session.runs, sql, params)

    session.answers(RUNS_ROUTE, runs_read)
    session.runs = [_run("hidden", f"h{i:04d}") for i in range(5000)]
    session.runs += [_run("team", f"r{i:04d}") for i in range(5000)]
    session.ch.on(OWN_CALL, [])
    out, noted = ask()
    assert out.empty_reason == "no_such_session" and noted == []
    assert len([s for s in session.ch.calls if RUNS_ROUTE.search(s.sql)]) == 3
    assert len(session.ch.statements(OWN_CALL)) == 1


def test_a_run_the_caller_does_not_reach_widens_no_read(session: Session) -> None:
    """Fails when the id or the start of a run in a namespace the caller does not read
    decides what its reads match: a run it does not reach gives no run id to match and
    no earlier start to read from."""
    session.runs = [
        _run("hidden", "H", started=NOW - timedelta(hours=100)),
        _run("team", "R", started=NOW - timedelta(hours=3)),
    ]
    session.ledger = [ledger_row("team", "request", "1")]
    ask(since_hours=24)
    for needle in (LEDGER_NAMES, RECEIPT_NAMES, LEDGER_COST):
        statement = session.ch.statements(needle)[0]
        assert statement.params["runs"] == ["R"]
        assert statement.params["since"] == NOW + timedelta(seconds=1) - timedelta(hours=24)


def test_the_pages_of_a_listed_reach_are_read_among_its_names(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a token that lists the namespaces it reads walks every namespace of the
    org: each page of runs and namespaces is read among the names it lists, its
    repositories and the collections. A token whose gate admits past its list reads
    every namespace."""
    scoped = AuthInfo(
        subject="ana",
        org="o",
        namespaces=("team",),
        roles=(Role.VIEWER,),
        ns_roles=(("team", "viewer"),),
        is_service_account=False,
    )
    repositories = AsyncMock(return_value=frozenset({"repo"}))
    monkeypatch.setattr(
        session_walk, "directory", lambda: SimpleNamespace(repositories=repositories)
    )
    session.ledger = [ledger_row("team", "request", "1")]
    needles = (LEDGER_NAMES, RECEIPT_NAMES, RUN_NAMESPACES)

    def asked_as(auth: AuthInfo | None) -> None:
        app._RECEIPTS.clear()
        session.ch.calls.clear()
        token = current_auth_var.set(auth)
        try:
            ask()
        finally:
            current_auth_var.reset(token)

    asked_as(scoped)
    for needle in needles:
        (statement,) = session.ch.statements(needle)
        assert "namespace IN {among:Array(String)}" in statement.sql
        assert "startsWith(namespace, {collections:String})" in statement.sql
        assert statement.params["among"] == ["repo", "team"]
    assert repositories.await_count == 1
    # More names than one form field carries are bound in as many parameters as it takes.
    many = {f"repo-{i:05d}-{'x' * 24}" for i in range(4000)}
    repositories.return_value = frozenset(many)
    asked_as(scoped)
    for needle in needles:
        (statement,) = session.ch.statements(needle)
        assert "OR namespace IN {among_1:Array(String)}" in statement.sql
        bound = [v for k, v in statement.params.items() if k.startswith("among")]
        assert sorted(name for part in bound for name in part) == sorted({*many, "team"})
    asked_as(None)
    for needle in needles:
        (statement,) = session.ch.statements(needle)
        assert "among" not in statement.params and "{among:" not in statement.sql


@pytest.mark.parametrize(
    "token",
    [
        {"creator": "bob"},
        {"namespaces": ("team", "*")},
        {"ns_roles": (("team", "viewer"), ("*", "viewer"))},
        {"ns_roles": ()},
        "registry_unread",
    ],
    ids=["delegated", "wildcard_claim", "wildcard_role", "flat", "registry_unread"],
)
def test_a_reach_past_a_list_is_read_over_the_org(
    monkeypatch: pytest.MonkeyPatch, token: dict[str, Any] | str
) -> None:
    """Fails when `listed_reach` bounds the walks to a list a gate admits past: a delegated
    token, a claim or role of `*`, a flat token, or an org whose repository registry could
    not be read walks every namespace."""
    claims: dict[str, Any] = {
        "subject": "ana",
        "org": "o",
        "namespaces": ("team",),
        "roles": (Role.VIEWER,),
        "ns_roles": (("team", "viewer"),),
        "is_service_account": False,
    }
    repositories = AsyncMock(return_value=frozenset({"repo"}))
    if isinstance(token, dict):
        claims.update(token)
    else:
        repositories.side_effect = ClassificationUnavailable("unread")
    monkeypatch.setattr(
        session_walk, "directory", lambda: SimpleNamespace(repositories=repositories)
    )
    held = current_auth_var.set(AuthInfo(**claims))
    try:
        assert asyncio.run(session_walk.listed_reach("o")) is None
        with session_walk.registry_once("o"):
            # Only where the list reads the registry do the gate's checks share its read.
            assert (repositories_read() is None) is (token != "registry_unread")
    finally:
        current_auth_var.reset(held)


def test_a_page_past_the_first_that_fails_leaves_the_receipt_degraded(
    session: Session, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed read past the first page fails the receipt, or runs outside the
    walk's seconds: the receipt answers with no cut marked and notes `cut_unread`. A
    program's own error there is logged with its traceback, a store's is not. Where the
    runs are cut already, no check past the bound is read."""
    found = [f"n{i:03d}" for i in range(513)]
    bounds: list[float] = []
    failure: list[Exception] = [BackendTimeoutError("late")]

    def served(sql: str, params: Any) -> list[dict[str, Any]]:
        bounds.append(statement_timeout_var.get())
        raise failure[0]

    session.answers(RECEIPT_NAMES, _paged([*found, "zz"]))
    session.ch.on(SERVED_ANY, served)
    session.ledger = [ledger_row("team", "request", "1")]
    session.served = [served_row("team", "k", 1)]
    session.readable, session.admin = {"team", *found, "zz"}, {"team", *found}
    with caplog.at_level("ERROR", logger=session_walk.__name__):
        out, noted = ask()
    assert out.empty_reason == "" and out.cost is not None and out.reads is not None
    assert out.coverage is not None and out.coverage.truncated is False
    assert any(note.startswith("session: cut_unread") for note in noted)
    assert not caplog.records
    # The check ran inside the walk's seconds; none is 0.
    assert bounds and 0 < bounds[0] <= 60

    failure[0] = TypeError("a program's own error")
    app._RECEIPTS.clear()
    with caplog.at_level("ERROR", logger=session_walk.__name__):
        out, noted = ask()
    assert out.coverage is not None and out.coverage.truncated is False
    assert any(note.startswith("session: cut_unread") for note in noted)
    [logged] = caplog.records
    assert logged.exc_info is not None and logged.exc_info[0] is TypeError

    # More runs the caller reaches than one read lists: cut, with no check past the bound.
    session.runs = [_run("team", f"r{i:03d}") for i in range(257)]
    app._RECEIPTS.clear()
    session.ch.calls.clear()
    out, noted = ask()
    assert out.coverage is not None and out.coverage.truncated is True
    assert session.ch.statements(SERVED_ANY) == session.ch.statements(OWN_CALL) == []
    assert not noted


def test_a_walk_past_its_seconds_reads_no_further(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the pages past the first are read on past the walk's seconds: a page not
    started in time is not read, and the receipt answers with no cut marked and
    `cut_unread` noted."""
    monkeypatch.setattr(session_walk, "deadline", lambda op: time.monotonic() - 1)
    hidden = [f"h{i:03d}" for i in range(513)]
    session.answers(RECEIPT_NAMES, _paged([*hidden, "zz"]))
    session.ledger = [ledger_row("team", "request", "1")]
    session.readable = {"team", "zz"}
    out, noted = ask()
    assert out.empty_reason == "" and out.coverage is not None
    assert out.coverage.truncated is False
    assert any(note.startswith("session: cut_unread") for note in noted)
    assert [s.params["after"] for s in session.ch.statements(RECEIPT_NAMES)] == [""]
    # With nothing shown, the walk's error answers, not a missing session.
    session.ledger = []
    app._RECEIPTS.clear()
    with pytest.raises(BackendTimeoutError):
        ask()


def test_a_check_out_of_time_while_the_callers_principals_are_read_leaves_the_receipt(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check past the runs' bound that runs out of time while the read of the
    caller's own principals is still running cancels that read, and the receipt fails
    with it: the check ends with no cut, noted `cut_unread`, and the receipt answers from
    the rest."""

    async def slow(org: str) -> OwnPrincipals:
        await asyncio.sleep(0.3)
        return OWN

    monkeypatch.setattr(app, "own_principals", slow)
    monkeypatch.setattr(session_walk, "deadline", lambda op: time.monotonic() + 0.1)
    session.runs = [_run("team", f"r{i:03d}") for i in range(300)]
    session.ledger = [ledger_row("alpha", "request", "1")]
    session.readable = {"team", "alpha"}
    session.ch.on(OWN_CALL, [])
    out, noted = ask()
    assert out.empty_reason == "" and out.cost is not None
    assert out.coverage is not None and out.coverage.truncated is False
    assert any(note.startswith("session: cut_unread") for note in noted)
    assert session.ch.statements(OWN_CALL) == []


def test_a_grant_check_past_the_first_page_notes_nothing(session: Session) -> None:
    """Fails when a grant check of a namespace past the first page that could not be
    verified notes `session_reach_unverified` or marks the request: whether there is
    such a page follows namespaces the caller may not read. The walk ends there with no
    cut, noted `cut_unread`."""
    hidden = [f"h{i:03d}" for i in range(513)]
    session.answers(RECEIPT_NAMES, _paged([*hidden, "zz"]))
    session.ledger = [ledger_row("team", "request", "1")]
    session.unverified = {"zz"}
    out, noted, marked = ask_marked()
    assert out.empty_reason == "" and out.coverage is not None
    assert out.coverage.truncated is False and not marked
    assert any(note.startswith("session: cut_unread") for note in noted)
    assert not any("session_reach_unverified" in note for note in noted)


def test_the_cache_follows_the_namespaces_the_walk_kept(session: Session) -> None:
    """Fails when a receipt cached from one set of namespaces answers a request whose
    walk kept another: a namespace past the first page that the caller now reads is read
    within the cache's seconds."""
    hidden = [f"h{i:03d}" for i in range(513)]
    session.answers(RECEIPT_NAMES, _paged([*hidden, "zz"]))
    session.answers(SERVINGS, lambda sql, p: [r for r in session.served if r["ns"] in p["ns"]])
    session.ledger = [ledger_row("team", "request", "1")]
    session.served = [served_row("team", "k", 1), served_row("zz", "z", 2)]
    assert [r.request_id for r in ask()[0].reads or []] == ["r1"]
    session.readable = {"team", "zz"}
    assert [r.request_id for r in ask()[0].reads or []] == ["r1", "r2"]


def test_servings_a_failed_wait_withheld_answer_its_error_where_nothing_else_shows(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the administrator of a namespace the session reached only through
    receipts the judgment could not read, its wait for Postgres having failed, is told the
    session does not exist: the wait's error is raised, as for a half that failed. A call
    there still shows the session, with the servings withheld and noted."""
    session.admin = {"team"}
    session.answers(RECEIPT_NAMES, [{"ns": "team"}])
    monkeypatch.setattr(label_scope, "_labels_possible", AsyncMock(return_value=True))
    monkeypatch.setattr(key_holders, "reads_every_memory_set_in", AsyncMock(return_value=set()))

    async def behind(*a: Any, **kw: Any) -> bool:
        raise ProjectionBehindError("behind")

    monkeypatch.setattr(pg_validation, "admit_review_rows", behind)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    with pytest.raises(ProjectionBehindError):
        ask()
    session.ledger = [ledger_row("team", "x", "1")]
    app._RECEIPTS.clear()
    out, noted = ask()
    assert out.empty_reason == "" and out.reads == []
    assert any(note.startswith("session: servings_unpublished") for note in noted)
