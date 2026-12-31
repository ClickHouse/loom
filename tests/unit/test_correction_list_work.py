"""A listing of the corrections a caller below admin opened answers the same, with the
same statements and the same figures, whatever other people's corrections the namespace
holds: the `ch` and `pg` parts of `Server-Timing` and the ledger row's `out_ch_*` and
`out_pg_*` columns never grow with corrections the caller may not read, and neither the
page nor its cursor moves with them.

The reads: `knowledge.corrections.list` (`list_corrections`) and the worklist's
corrections (`worklist.corrections_waiting`). On ClickHouse each filters its opener on
`opened_by`, which the sort key does not hold, so it reads every correction of the
namespace's key range; under the Postgres authority the read of the waiting corrections
reads the waiting index of the whole namespace, and whether a report's corrections are
read through its index depends on how many corrections of anyone name it. The
statements are those the fakes note, on the store of the authority under test:
ClickHouse at 100 bytes for each row of the namespace's key range, Postgres at 1 ms and
1 ms more for each index entry the statement visits, and the grant read of an admin
check."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel

from server.auth import authz, context
from server.auth.jwt import AuthInfo
from server.core import ch, diagnostics, pg, request_work
from server.core.cursors import decode_bound_cursor
from server.knowledge.api.models_corrections import KnowledgeCorrectionsListInput
from server.knowledge.app import corrections as corrections_app
from server.knowledge.app import worklist as knowledge_worklist
from server.knowledge.store import corrections as corrections_store
from server.knowledge.store import pg_corrections
from server.memory.domain.worklist import Caller as WorklistCaller
from server.observability.event_args import request_work_columns
from server.operations.base import Role
from server.settings import settings
from server.transport.http import server_timing_header

ORG, NS = "o", "ns"
REPORT = "r1"
TAG = "knowledge.corrections.list req-1"
AT = datetime(2026, 3, 1)
# The Postgres walk's cap, so a few corrections show where a walk stops.
CAP = 3


def _correction(n: int, opener: str, *, reports: list[str], waiting: bool) -> dict[str, Any]:
    """Correction `n` of `opener`, closed, changed `n` seconds after `AT`: with a plan that
    awaits review when `waiting`."""
    return {
        "org": ORG,
        "namespace": NS,
        "correction_id": f"cor-{n:020d}-01",
        "version": 2,
        "state": "closed",
        "result": "awaiting_review" if waiting else "no_correction_needed",
        "plan_state": "awaiting_review" if waiting else "",
        "plan_items": 2 if waiting else 0,
        "applied_items": 0,
        "opened_by": f"human:{opener}",
        "report_ids": reports,
        "attempt": 1,
        "cost_usd": 0.0,
        "max_idle_s": 3600,
        "opened_at": AT,
        "updated_at": AT + timedelta(seconds=n),
        "interrupted": False,
    }


# bob's five corrections: the oldest and the newest name the report, the second and the
# fourth wait for review.
BOBS = [
    _correction(n, "bob", reports=[REPORT] if n in (1, 5) else [], waiting=n in (2, 4))
    for n in range(1, 6)
]
# alice's three, each on the report and waiting: with bob's two, more corrections than
# the cap name the report.
ALICES = [_correction(n, "alice", reports=[REPORT], waiting=True) for n in range(10, 10 + CAP)]

_LISTED = (*corrections_store.LIST_COLUMNS, "interrupted")
_WAITING = ("correction_id", "plan_state", "plan_items", "applied_items", "updated_at")


def _key(row: dict[str, Any]) -> tuple[datetime, str]:
    return row["updated_at"], row["correction_id"]


def _newest_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=_key, reverse=True)


def _waits(row: dict[str, Any]) -> bool:
    return bool(row["interrupted"]) or row["plan_state"] in ("awaiting_review", "partly_applied")


class _World:
    """loom.corrections, and every statement noted in order with whether it ran in
    private work."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = list(BOBS)
        self.sent: list[tuple[str, bool]] = []

    def note(self, what: str, visited: int) -> None:
        self.sent.append((what, diagnostics.codes_only()))
        if pg.enabled():
            request_work.note_pg_statement(1.0 + visited)
        else:
            request_work.note_ch_summary(
                {"read_rows": visited, "read_bytes": 100 * visited, "elapsed_ns": 1_000_000}
            )

    def of(self, opener: str | None) -> list[dict[str, Any]]:
        return [r for r in self.rows if opener is None or r["opened_by"] == opener]

    # ClickHouse: the list and the waiting read each read the namespace's key range.
    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        assert f"FROM {corrections_store.TABLE} FINAL" in sql, sql
        assert set(params) <= {"org", "ns", "actor", "report", "waiting", "n"}, params
        rows = self.of(params.get("actor"))
        if "count() OVER ()" in sql:
            self.note("waiting", len(self.rows))
            kept = sorted((r for r in rows if _waits(r)), key=_key)
            return [
                {**{c: r[c] for c in _WAITING}, "interrupted": False, "total": len(kept)}
                for r in kept[: params["n"]]
            ]
        self.note("list", len(self.rows))
        if "report" in params:
            rows = [r for r in rows if params["report"] in r["report_ids"]]
        return [{c: r[c] for c in _LISTED} for r in _newest_first(rows)[: params["n"]]]

    # Postgres: the list's statements on its snapshot's connection.
    async def fetchval(self, sql: str, *args: Any) -> Any:
        assert sql == pg_corrections._NAMED_PAST_CAP, sql
        _, _, report, cap = args
        named = [r for r in self.rows if report in r["report_ids"]]
        self.note("named", min(len(named), cap + 1))
        return 1 if len(named) > cap else None

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        if sql.startswith("WITH named AS MATERIALIZED"):
            report, limit = args[2], args[-1]
            opener = args[3] if len(args) == 5 else None
            named = [r for r in self.rows if report in r["report_ids"]]
            self.note("by_report", len(named))
            rows = [r for r in named if opener is None or r["opened_by"] == opener]
            return [{c: r[c] for c in _LISTED} for r in _newest_first(rows)[:limit]]
        if sql.endswith("LIMIT 2"):
            _, _, opener, offset = args
            walked = _newest_first(self.of(opener))
            self.note("resume", min(len(walked), offset + 2))
            return [
                {"updated_at": r["updated_at"], "correction_id": r["correction_id"]}
                for r in walked[offset : offset + 2]
            ]
        assert "opened_by = $3" in sql, sql
        if "report_ids @>" in sql:
            _, _, opener, cap, report, limit = args
        else:
            (_, _, opener, cap, limit), report = args, None
        walked = _newest_first(self.of(opener))[:cap]
        self.note("walk", len(walked))
        rows = [r for r in walked if report is None or report in r["report_ids"]]
        return [{c: r[c] for c in _LISTED} for r in rows[:limit]]

    # Postgres: the read of the waiting corrections, over the waiting index.
    async def pg_fetch(self, sql: str, *args: Any) -> list[Any]:
        assert pg_corrections.WAITING in sql, sql
        opener, limit = args[2:] if len(args) == 4 else (None, args[2])
        self.note("waiting", len([r for r in self.rows if _waits(r)]))
        kept = sorted((r for r in self.of(opener) if _waits(r)), key=_key)
        return [
            {**{c: r[c] for c in _WAITING}, "interrupted": False, "total": len(kept)}
            for r in kept[:limit]
        ]


def _as(monkeypatch: pytest.MonkeyPatch, subject: str, role: Role) -> None:
    auth = AuthInfo(
        subject=subject, org=ORG, namespaces=(NS,), roles=(role,), is_service_account=False
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    """bob, a writer of the namespace and no maintainer, calls."""
    w = _World()
    monkeypatch.setattr(corrections_store, "_default_client", lambda: w)

    @asynccontextmanager
    async def snapshot() -> AsyncIterator[_World]:
        yield w

    monkeypatch.setattr(pg_corrections, "_snapshot", snapshot)
    monkeypatch.setattr(pg, "fetch", w.pg_fetch)
    monkeypatch.setattr(settings, "knowledge_corrections_scan_cap", CAP)

    async def reach(org: str, namespace: str, required_role: Role = Role.VIEWER) -> bool:
        """A role check of the caller (`authz.row_reach`): one grant read, then the
        token's role decides, as for a namespace that holds no grant row."""
        w.note("grant", 0)
        auth = context.current_auth()
        assert auth is not None
        return max(auth.roles) >= required_role

    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(knowledge_worklist, "acting_actor", lambda: "human:bob")
    _as(monkeypatch, "bob", Role.WRITER)
    return w


def _list(**filters: Any) -> Callable[[], Awaitable[Any]]:
    def call() -> Awaitable[Any]:
        return corrections_app.handle_knowledge_corrections_list(
            KnowledgeCorrectionsListInput(org=ORG, namespace=NS, limit=4, **filters)
        )

    return call


def _waiting(role: str = "writer") -> Callable[[], Awaitable[Any]]:
    def call() -> Awaitable[Any]:
        return knowledge_worklist.corrections_waiting(ORG, NS, 1, WorklistCaller(role, "bob"))

    return call


_CALLS: dict[str, Callable[[], Awaitable[Any]]] = {
    "list": _list(),
    "list_by_report": _list(report_id=REPORT),
    "waiting": _waiting(),
}

_AUTHORITIES = [pytest.param(True, id="postgres"), pytest.param(False, id="clickhouse")]


async def _counted(world: _World, call: Callable[[], Awaitable[Any]]) -> tuple[Any, ...]:
    """The answer, the statements sent, the counted work, the `Server-Timing` and the
    ledger row's work columns of one call in its own HTTP request."""
    world.sent.clear()
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        answer = await call()
        timing = server_timing_header(5, narrowed=False)
    if isinstance(answer, BaseModel):
        answer = answer.model_dump()
    work = (
        bag.ch_statements,
        bag.ch_read_rows,
        bag.ch_read_bytes,
        bag.pg_statements,
        bag.pg_elapsed_ms,
    )
    return answer, list(world.sent), work, timing, request_work_columns(bag)


@pytest.mark.parametrize("call", list(_CALLS))
@pytest.mark.parametrize("postgres", _AUTHORITIES)
async def test_other_people_s_corrections_move_no_figure_of_a_listing(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool, call: str
) -> None:
    """Fails when a listing of bob's own corrections counts a read whose rows, bytes or
    Postgres time grow with alice's corrections, or when alice's corrections change the
    page, its cursor or the statements it sends: `Server-Timing` and the ledger row would
    tell whether the namespace holds other people's corrections, and how many."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    alone = await _counted(world, _CALLS[call])
    world.rows += ALICES
    beside = await _counted(world, _CALLS[call])
    assert beside == alone
    # Every read of the corrections is private; the admin check of a list stays counted.
    assert all(private for what, private in beside[1] if what != "grant")
    grants = int(call != "waiting")
    assert beside[2] == ((0, 0, 0, grants, float(grants)) if postgres else (grants, 0, 0, 0, 0.0))


@pytest.mark.parametrize("postgres", _AUTHORITIES)
async def test_bob_s_page_by_report_is_his_own_walk(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when bob's page of the corrections he opened on a report is not read from his
    own corrections alone: under the Postgres authority, through the report's index, whose
    use turns on how many corrections of anyone name the report. There the page walks
    bob's corrections up to the cap and goes on from where that walk stopped; on
    ClickHouse it holds both."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    world.rows += ALICES
    answer, sent, *_ = await _counted(world, _CALLS["list_by_report"])
    ids = [item["correction_id"] for item in answer["items"]]
    scope = [corrections_app.LIST_OP, ORG, NS]
    if not postgres:
        assert ids == [BOBS[4]["correction_id"], BOBS[0]["correction_id"]]
        assert answer["next_cursor"] == "" and [w for w, _ in sent] == ["grant", "list"]
        return
    # The walk reads bob's three newest corrections, of which the newest names the report.
    assert ids == [BOBS[4]["correction_id"]]
    assert decode_bound_cursor(answer["next_cursor"], scope) == (
        BOBS[2]["updated_at"],
        BOBS[2]["correction_id"],
    )
    assert [w for w, _ in sent] == ["grant", "walk", "resume"]


@pytest.mark.parametrize("postgres", _AUTHORITIES)
async def test_an_admin_s_listing_stays_counted(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when an admin's listing, or the worklist's corrections an admin is answered,
    leave the request's figures: an admin reads every correction of the namespace, so
    what the read costs is theirs to count. Under the Postgres authority an admin's page
    by report is still read through the report's index when at most the cap's
    corrections name it."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    world.rows += ALICES[:1]
    _as(monkeypatch, "carol", Role.ADMIN)
    answer, sent, work, timing, _ = await _counted(world, _list(report_id=REPORT))
    assert len(answer["items"]) == 3 and not any(private for _, private in sent)
    if postgres:
        assert [w for w, _ in sent] == ["grant", "named", "by_report"]
        # The grant read, the check of the report's corrections and its page, which
        # visit the three corrections that name the report.
        assert work[3:] == (3, 1.0 + 4.0 + 4.0) and "pg;dur=" in timing
    else:
        assert work[:3] == (2, 6, 600) and "ch;dur=" in timing
    answer, sent, work, _, _ = await _counted(world, _waiting("admin"))
    assert answer[0] == 3 and sent == [("waiting", False)]
    assert (work[3:] if postgres else work[:3]) == ((1, 4.0) if postgres else (1, 6, 600))
