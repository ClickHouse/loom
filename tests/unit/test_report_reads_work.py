"""A read addressed by a report's id answers a caller who may not read the report as it
answers an id that holds no report: the same answer, the same statements and the same
figures, so the `ch` and `pg` parts of `Server-Timing` and the ledger row's `out_ch_*` and
`out_pg_*` columns never tell another person's report from none. Whether the caller
administers the namespace is decided before the read, in both worlds; for anyone else
the read runs as private work (`ch.uncounted_in_request`), since a report another person
filed is theirs to read only as a maintainer. A maintainer's read stays counted.

The reads: `knowledge.reports.get` (whose rule `run.revision_runs` shares), the related
reports it lists, `knowledge.reports.evidence`, a `report:` reference
(`report_refs.read_each`, `readable_reports`) and a suite case's report origin
(`reports.readable_by_caller`). The statements are those the fakes note, on the store of
the authority under test: a report read with the rows it found, ClickHouse at 100 bytes a
row and Postgres at 1 ms and 1 ms more for each row it returned, and the grant read of an
admin check. Each label scope taken is noted too, and whether it was taken in private
work."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from pydantic import BaseModel

from server.auth import authz, context
from server.auth.jwt import AuthInfo
from server.core import ch, diagnostics, label_scope, pg, request_work
from server.core.errors import NotFoundError
from server.core.label_scope import LabelScope
from server.knowledge.api.models_reports import (
    KnowledgeReportsEvidenceInput,
    KnowledgeReportsGetInput,
)
from server.knowledge.app import record_writes, report_refs
from server.knowledge.app import reports as reports_app
from server.knowledge.store import pg_reports
from server.knowledge.store import reports as reports_store
from server.observability.event_args import request_work_columns
from server.operations.base import Role
from server.transport.http import server_timing_header

ORG, NS = "o", "ns"
# The id each world asks about: another person's report in one world, nothing in the other.
OTHERS = "a" * 32
# The caller's own report, which names OTHERS as related.
OWN = "b" * 32
RUN = str(uuid.UUID(int=7))
SCOPE = {"org": ORG, "namespace": NS, "agent": "-", "user_id": "-", "session_id": "-"}
TAG = "knowledge.reports.get req-1"


def _report(report_id: str, reporter: str, **columns: Any) -> dict[str, Any]:
    """A report of kind `missing` with no target: reading it reads nothing else."""
    return {
        **reports_app.blank_version(ORG, NS, reporter),
        "report_id": report_id,
        "kind": "missing",
        **columns,
    }


class _World:
    """loom.knowledge_reports by id, and every statement and label scope noted in order
    with whether it ran in private work."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.sent: list[tuple[str, bool]] = []

    def note(self, what: str, found: int) -> None:
        self.sent.append((what, diagnostics.codes_only()))
        if pg.enabled():
            request_work.note_pg_statement(1.0 + found)
        else:
            request_work.note_ch_summary(
                {"read_rows": found, "read_bytes": 100 * found, "elapsed_ns": 1_000_000}
            )

    def found(self, ids: list[str]) -> list[dict[str, Any]]:
        return [dict(self.rows[i]) for i in ids if i in self.rows]

    # ClickHouse: `reports_store.latest`, `latest_many` and `reporters`.
    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        assert f"FROM {reports_store.TABLE} FINAL" in sql, sql
        rows = self.found([params["id"]])
        self.note("report", len(rows))
        return rows[0] if rows else None

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert f"FROM {reports_store.TABLE} FINAL" in sql, sql
        if "pairs" in params:
            rows = self.found([i for ns, i in params["pairs"] if ns == NS])
            self.note("reporters", len(rows))
            return [
                {"namespace": NS, "report_id": r["report_id"], "reporter": r["reporter"]}
                for r in rows
            ]
        rows = self.found(params["ids"])
        self.note("reports", len(rows))
        return rows

    # Postgres: the same reads of the heads.
    async def pg_latest(self, org: str, namespace: str, report_id: str) -> Any:
        rows = self.found([report_id])
        self.note("report", len(rows))
        return rows[0] if rows else None

    async def pg_latest_many(self, org: str, namespace: str, ids: Any) -> list[dict[str, Any]]:
        rows = self.found(list(ids))
        self.note("reports", len(rows))
        return rows

    async def pg_reporters(self, org: str, pairs: Any) -> dict[tuple[str, str], str]:
        rows = self.found([i for ns, i in pairs if ns == NS])
        self.note("reporters", len(rows))
        return {(NS, r["report_id"]): r["reporter"] for r in rows}


def _as(monkeypatch: pytest.MonkeyPatch, subject: str, role: Role) -> None:
    auth = AuthInfo(
        subject=subject, org=ORG, namespaces=(NS,), roles=(role,), is_service_account=False
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    """bob, a writer of the namespace and no maintainer, owns `OWN`."""
    w = _World()
    w.rows[OWN] = _report(OWN, "bob", related=[OTHERS])
    monkeypatch.setattr(reports_store, "_default_client", lambda: w)
    monkeypatch.setattr(pg_reports, "latest", w.pg_latest)
    monkeypatch.setattr(pg_reports, "latest_many", w.pg_latest_many)
    monkeypatch.setattr(pg_reports, "reporters", w.pg_reporters)

    async def reach(org: str, namespace: str, required_role: Role = Role.VIEWER) -> bool:
        """A role check of the caller (`authz.row_reach`): one grant read, then the
        token's role decides, as for a namespace that holds no grant row."""
        w.note("grant", 0)
        auth = context.current_auth()
        assert auth is not None
        return max(auth.roles) >= required_role

    monkeypatch.setattr(authz, "row_reach", reach)

    async def scope(org: str, targets: Any) -> LabelScope:
        w.sent.append(("label scope", diagnostics.codes_only()))
        return LabelScope(targets=tuple(sorted(targets)))

    monkeypatch.setattr(label_scope, "scope", scope)

    async def same(org: str, subject: str) -> str:
        return subject

    monkeypatch.setattr(record_writes, "folded_person", same)

    async def ready() -> bool:
        return True

    monkeypatch.setattr(reports_app, "every_replica_stores_reports", ready)

    _as(monkeypatch, "bob", Role.WRITER)
    return w


def _get(report_id: str) -> Callable[[], Awaitable[Any]]:
    return lambda: reports_app.handle_knowledge_reports_get(
        KnowledgeReportsGetInput(org=ORG, namespace=NS, report_id=report_id)
    )


def _evidence() -> Awaitable[Any]:
    return reports_app.handle_knowledge_reports_evidence(
        KnowledgeReportsEvidenceInput(
            org=ORG, namespace=NS, report_id=OTHERS, evidence=[f"run:{RUN}"]
        )
    )


_READS: dict[str, Callable[[], Awaitable[Any]]] = {
    "get": _get(OTHERS),
    "related reports of the caller's own": _get(OWN),
    "evidence": _evidence,
    "report reference": lambda: report_refs.read_each(
        SCOPE, [f"report:{OTHERS}"], admin=False, person="bob"
    ),
    "reports referenced": lambda: report_refs.readable_reports(
        ORG, NS, [OTHERS], admin=False, person="bob"
    ),
    "suite case origin": lambda: reports_app.readable_by_caller(ORG, {(NS, OTHERS)}),
}

_AUTHORITIES = [pytest.param(True, id="postgres"), pytest.param(False, id="clickhouse")]


async def _counted(world: _World, read: Callable[[], Awaitable[Any]]) -> tuple[Any, ...]:
    """The answer (or the refusal), the statements sent, the counted work, the
    `Server-Timing` and the ledger row's work columns of one read in its own HTTP request."""
    world.sent.clear()
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        try:
            answer = await read()
        except NotFoundError as e:
            answer = (type(e).__name__, str(e))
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


@pytest.mark.parametrize("read", list(_READS))
@pytest.mark.parametrize("postgres", _AUTHORITIES)
async def test_another_person_s_report_reads_as_no_report(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool, read: str
) -> None:
    """Fails when a read addressed by a report's id counts a report the caller may not
    read on the request, or decides after the read what to ask next: the report's rows
    and bytes, the label scope its admission takes, or the admin check asked only when
    a report of someone else is there, would tell that report from no report in the
    `Server-Timing`, the ledger row and the statements the request sends, while the
    answer is the same."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    missing = await _counted(world, _READS[read])
    world.rows[OTHERS] = _report(OTHERS, "alice")
    found = await _counted(world, _READS[read])
    assert found == missing


@pytest.mark.parametrize("postgres", _AUTHORITIES)
async def test_a_maintainer_s_read_of_a_report_stays_counted(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when the read a maintainer is answered from leaves the request's figures:
    a maintainer reads every report of the namespace, so the report's read is theirs to
    count, decided before it runs."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    world.rows[OTHERS] = _report(OTHERS, "alice")
    _as(monkeypatch, "carol", Role.ADMIN)
    answer, sent, work, timing, _ = await _counted(world, _get(OTHERS))
    assert answer["found"] is True
    assert ("report", False) in sent
    if postgres:
        assert work[3] >= 1 and "pg;dur=" in timing
    else:
        assert work[:3] >= (1, 1, 100) and "ch;dur=" in timing


@pytest.mark.parametrize("postgres", _AUTHORITIES)
async def test_a_reporter_reads_their_own_report_with_the_rest_counted(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when the reporter is not served their own report, or when the admin check
    that decides their read is no longer counted: their report's read is the one private
    statement, since only its row says it is theirs."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    answer, sent, _, _, _ = await _counted(world, _get(OWN))
    assert answer["found"] is True and answer["report"]["filed_by_me"] is True
    assert sent[0] == ("grant", False)
    assert ("report", True) in sent
