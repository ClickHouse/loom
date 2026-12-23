"""`session.receipt` over a recorded ClickHouse: whose rows it counts, what one failed half
leaves, and what a later page checks again."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from server.code.app.call_identity import OwnPrincipals
from server.core import request_work
from server.core.errors import BackendTimeoutError, ValidationError
from server.insights.api.models_session import SessionReceiptInput, SessionReceiptOutput
from server.insights.app import session_receipt as app
from server.observability import degradations
from server.operations.base import Role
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
        self.places: set[str] = set()  # another person's own
        self.ledger: list[dict[str, Any]] = []
        self.turns: list[dict[str, Any]] = []
        self.served: list[dict[str, Any]] = []
        self.reach_asked = 0


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> Session:
    ch = ch_fake.RecordingCH()
    s = Session(ch)

    def namespaces(rows: list[dict[str, Any]], **kw: Any) -> list[dict[str, Any]]:
        return [{"ns": ns, **kw} for ns in sorted({r["ns"] for r in rows})]

    ch.on("FROM loom.agent_runs", [])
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

    async def readable_among(org: str, asked: Any, *, unverified: str) -> list[str]:
        s.reach_asked += 1
        return sorted(s.readable.intersection(asked))

    async def row_reach(org: str, ns: str, role: Role) -> bool:
        assert role is Role.ADMIN
        return ns in s.admin

    async def others_places(org: str, asked: Any) -> frozenset[str]:
        return frozenset(s.places.intersection(asked))

    async def own_principals(org: str) -> OwnPrincipals:
        return OWN

    monkeypatch.setattr(app, "readable_among", readable_among)
    monkeypatch.setattr(app, "row_reach", row_reach)
    monkeypatch.setattr(app, "others_places", others_places)
    monkeypatch.setattr(app, "own_principals", own_principals)
    monkeypatch.setattr(app, "utc_now", lambda: NOW)
    app._RECEIPTS.clear()
    return s


def ask(**kw: Any) -> tuple[SessionReceiptOutput, list[str]]:
    """One request, with what it noted as degraded."""

    async def one() -> tuple[SessionReceiptOutput, list[str]]:
        degradations.begin()
        request_work.begin()
        body = {"org": "o", "session_id": "s", **kw}
        out = await app.handle_session_receipt(SessionReceiptInput(**body))
        return out, degradations.current()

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

    def late(*_: Any) -> list[dict[str, Any]]:
        raise BackendTimeoutError("late")

    routes = session.ch._routes
    kept = next(r for r in routes if r.needle == fails)
    answer, kept.answer = kept.answer, late
    out, noted = ask()
    assert [name for name in ("cost", "reads") if getattr(out, name) is not None] == [left]
    assert any(effect in note for note in noted)
    # Not kept: the next read asks again.
    kept.answer = answer
    out, noted = ask()
    assert out.cost is not None and out.reads is not None and not noted
    # Neither half: the error, not an empty receipt.
    for route in routes:
        if route.needle in (LEDGER_COST, SERVINGS):
            route.answer = late
    app._RECEIPTS.clear()
    with pytest.raises(BackendTimeoutError):
        ask()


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
