"""`session.receipt` and `session.list` over a recorded ClickHouse: whose rows they count, what
one failed read leaves, and what a later page checks again."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from server.auth import fail_closed
from server.code.app import coding_session_reach
from server.code.app.call_identity import OwnPrincipals
from server.core import label_scope, pg, request_work
from server.core.ch import statement_timeout_var
from server.core.errors import BackendTimeoutError, ValidationError
from server.core.label_scope import LabelScope
from server.core.session_sql import SessionRows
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

    ch.on("FROM loom.agent_runs", lambda *_: s.runs)
    ch.on(LEDGER_NAMES, lambda *_: namespaces(s.ledger, conn_of=[(CONN, "ana")]))
    ch.on(LEDGER_COST, lambda *_: s.ledger)
    ch.on(SHARED, [])
    ch.on(CALL_FACTS, [])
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
    order past `after`, one past the bound. A read that names no `after` gets the first
    page, which a read with no order may list too."""

    def page(sql: str, params: Any) -> list[dict[str, Any]]:
        after = params.get("after", "")
        return [{"ns": ns} for ns in sorted(names) if ns > after][:513]

    return page


def test_a_namespace_past_the_first_page_it_is_served_from_marks_the_cut(
    session: Session,
) -> None:
    """Fails when namespaces the caller does not read fill the first page of the namespaces
    a session was served from and a memory it is served from a namespace past them is left
    out with no cut marked. A namespace past the page that it does not read, or where it
    sees no receipt it is served, marks none, however many lie there."""
    hidden = [f"h{i:03d}" for i in range(513)]
    session.answers(RECEIPT_NAMES, _paged([*hidden, "zz"]))
    session.answers(SERVINGS, lambda sql, p: [r for r in session.served if r["ns"] in p["ns"]])
    served_in: set[str] = {"zz"}
    session.ch.on(
        SERVED_ANY, lambda sql, p: [{"served": 1}] if served_in.intersection(p["ns"]) else []
    )
    session.ledger = [ledger_row("team", "request", "1")]
    session.served = [served_row("team", "k", 1), served_row("zz", "z", 2)]
    session.readable = {"team", "zz"}

    def truncated() -> bool:
        app._RECEIPTS.clear()
        out, noted = ask()
        assert out.coverage is not None and noted == []
        assert [r.request_id for r in out.reads or []] == ["r1"]
        return out.coverage.truncated

    assert truncated() is True
    served_in.clear()
    assert truncated() is False
    session.readable = {"team"}
    assert truncated() is False


def test_the_cut_reads_each_page_past_the_first_and_judges_as_the_servings_do(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the namespaces of the first page, which the servings read, are checked for
    the cut, or when a page past it is not read after the last name of the one before: the
    cut follows the namespaces past the first page the caller reads, one check for each
    page that holds one, judged where its labels may hide a row, as its servings are."""
    first = [f"n{i:03d}" for i in range(513)]
    past = [f"p{i:03d}" for i in range(513)]
    session.answers(RECEIPT_NAMES, _paged([*first, *past, "zz"]))
    served_in: set[str] = set(past)
    session.ch.on(
        SERVED_ANY, lambda sql, p: [{"served": 1}] if served_in.intersection(p["ns"]) else []
    )
    session.ledger = [ledger_row("team", "request", "1")]
    session.readable = session.admin = {"team", *first}

    def truncated() -> bool:
        app._RECEIPTS.clear()
        session.ch.calls.clear()
        coverage = ask()[0].coverage
        assert coverage is not None
        return coverage.truncated

    def checks() -> list[tuple[list[str], list[str] | None]]:
        """The namespaces each check of the cut read, and those it judged."""
        return [(s.params["ns"], s.params.get("judged")) for s in session.ch.statements(SERVED_ANY)]

    def pages() -> list[str]:
        return [s.params["after"] for s in session.ch.statements(RECEIPT_NAMES)]

    assert truncated() is False and checks() == [] and pages() == ["", "n512", "p512"]
    session.readable = {"team", *first, "p001", "zz"}
    assert truncated() is True and checks() == [(["p001"], None)] and pages() == ["", "n512"]
    served_in.clear()
    assert truncated() is False and checks() == [(["p001"], None), (["zz"], None)]
    # Where the labels may hide a row, the namespaces it reads past the page are judged.
    monkeypatch.setattr(label_scope, "_labels_possible", AsyncMock(return_value=True))
    monkeypatch.setattr(key_holders, "reads_every_memory_set_in", AsyncMock(return_value=set()))
    served_in.add("zz")
    assert truncated() is True and checks()[-1] == (["zz"], ["zz"])


def _paged_calls(names: list[str]) -> Any:
    """The namespaces a session's calls were made in, as the read of them lists them: in
    name order past `after`, one past the bound."""

    def page(sql: str, params: Any) -> list[dict[str, Any]]:
        after = params.get("after", "")
        return [{"ns": ns, "conn_of": []} for ns in sorted(names) if ns > after][:513]

    return page


def test_calls_past_the_first_page_mark_the_cut_only_where_the_caller_is_shown_one(
    session: Session,
) -> None:
    """Fails when the namespaces a session's calls were made in mark the cut by how many
    there are: more than one read lists, those past the first page all hidden from the
    caller, must answer not truncated, and the calls of the first page are all read. A
    namespace past the page that it reads marks the cut where it is shown a call there: a
    request of its own, or any call of one it administers, with no statement. Another
    person's request where it only views marks none."""
    first = [f"a{i:03d}" for i in range(513)]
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

    assert truncated() is False and pages() == ["", "a512", "h512"] and checks() == []
    # The cost half reads every namespace of the first page the caller reads.
    assert costed == [first]
    session.readable = {*first, "zz"}
    assert truncated() is False and checks() == [["zz"]]
    own_in.add("zz")
    assert truncated() is True and checks() == [["zz"]]
    own_in.clear()
    session.admin = {"zz"}
    assert truncated() is True and checks() == []


def test_a_cut_that_cannot_be_read_leaves_the_receipt_degraded(
    session: Session, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed check of the namespaces past the first page fails the receipt,
    or runs outside the halves' latency budget: the check is read beside the halves, under
    the same statement timeout, and when it fails the receipt answers with no cut marked
    and notes `cut_unread`. A program's own error there is logged with its traceback, a
    store's is not. Where the runs are already cut, no page past the first is read."""
    found = [f"n{i:03d}" for i in range(513)]
    bounds: dict[str, float] = {}
    failure: list[Exception] = [BackendTimeoutError("late")]

    def served(sql: str, params: Any) -> list[dict[str, Any]]:
        bounds["check"] = statement_timeout_var.get()
        raise failure[0]

    def cost(sql: str, params: Any) -> list[dict[str, Any]]:
        bounds["cost"] = statement_timeout_var.get()
        return session.ledger

    session.answers(RECEIPT_NAMES, _paged([*found, "zz"]))
    session.ch.on(SERVED_ANY, served)
    session.answers(LEDGER_COST, cost)
    session.ledger = [ledger_row("team", "request", "1")]
    session.served = [served_row("team", "k", 1)]
    session.readable, session.admin = {"team", *found, "zz"}, {"team", *found}
    with caplog.at_level("ERROR", logger=app.__name__):
        out, noted = ask()
    assert out.empty_reason == "" and out.cost is not None and out.reads is not None
    assert out.coverage is not None and out.coverage.truncated is False
    assert any(note.startswith("session: cut_unread") for note in noted)
    assert not caplog.records
    # The check and the cost half ran under one statement timeout; none is 0.
    assert bounds["check"] == bounds["cost"] > 0

    failure[0] = TypeError("a program's own error")
    app._RECEIPTS.clear()
    with caplog.at_level("ERROR", logger=app.__name__):
        out, noted = ask()
    assert out.coverage is not None and out.coverage.truncated is False
    assert any(note.startswith("session: cut_unread") for note in noted)
    [logged] = caplog.records
    assert logged.exc_info is not None and logged.exc_info[0] is TypeError

    # More runs than one read lists: cut, and no page past the first is read.
    session.answers(LEDGER_NAMES, _paged_calls([*found, "zz"]))
    monkeypatch.setattr(app, "runs_of_session", AsyncMock(return_value=([], True)))
    app._RECEIPTS.clear()
    session.ch.calls.clear()
    out, noted = ask()
    assert out.coverage is not None and out.coverage.truncated is True
    assert [s.params["after"] for s in session.ch.statements(RECEIPT_NAMES)] == [""]
    assert [s.params["after"] for s in session.ch.statements(LEDGER_NAMES)] == [""]
    assert session.ch.statements(SERVED_ANY) == session.ch.statements(OWN_CALL) == []
    assert not noted


def test_pages_past_the_halves_budget_fail_the_cut(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the pages past the first are read on past the seconds the halves are
    given: a page not started in time fails the check, which the receipt answers with no
    cut marked and `cut_unread` noted."""
    monkeypatch.setattr(app, "_MIN_HALF_S", -1.0)
    rows = SessionRows("o", "s", (), ("team",), (), ("ana",), NOW, NOW)
    found = [f"n{i:03d}" for i in range(513)]
    for firsts in (app._Firsts(called=found), app._Firsts(served=found)):
        with pytest.raises(BackendTimeoutError):
            asyncio.run(app._past_cap(rows, firsts, -1.0))
    assert session.ch.calls == []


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
