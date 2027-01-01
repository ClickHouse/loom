"""A call addressed by a correction's id answers a caller who may not read the correction
as it answers an id that holds no correction: the same answer, the same statements and
the same figures, so the `ch` and `pg` parts of `Server-Timing` and the ledger row's
`out_ch_*` and `out_pg_*` columns never tell another person's correction from none.
Whether the caller administers the namespace is decided before the read, in both worlds;
for anyone else the read runs as private work (`ch.uncounted_in_request`), since only
the row says whether the caller opened it. A maintainer's read stays counted.

The calls: `knowledge.corrections.get` (`read_correction`), `cancel` (`cancel_correction`)
and `checkpoint` and `close` (`_own`). `knowledge.corrections.apply` reads the correction
only once the caller passed as an admin of the namespace, who reads every correction.
The statements are those the fakes note, on the store of the authority under test: a
correction read with the rows it found, ClickHouse at 100 bytes a row and Postgres at
1 ms and 1 ms more for each row it returned, and the grant read of an admin check."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from pydantic import BaseModel

from server.auth import authz, context
from server.auth.jwt import AuthInfo
from server.core import ch, diagnostics, pg, request_work
from server.core.datetimes import naive_utc_now
from server.core.errors import NotFoundError
from server.knowledge.api.models_corrections import (
    CorrectionLimits,
    KnowledgeCorrectionsCancelInput,
    KnowledgeCorrectionsCheckpointInput,
    KnowledgeCorrectionsCloseInput,
    KnowledgeCorrectionsGetInput,
)
from server.knowledge.app import corrections as corrections_app
from server.knowledge.app import record_writes, report_refs
from server.knowledge.store import corrections as corrections_store
from server.knowledge.store import pg_corrections
from server.observability.event_args import request_work_columns
from server.operations.base import Role
from server.transport.http import server_timing_header

ORG, NS = "o", "ns"
# The id each world asks about: another person's correction in one world, nothing in the other.
CID = "cor-" + "0" * 20 + "-01"
RUN = f"run:{uuid.UUID(int=7)}"
TAG = "knowledge.corrections.get req-1"


def _correction(opener: str) -> dict[str, Any]:
    """An open correction `opener` opened on one run, as the store answers it: it holds no
    stage and no plan, so serving it reads nothing past its inputs."""
    now = naive_utc_now()
    return {
        "org": ORG,
        "namespace": NS,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "correction_id": CID,
        "version": 1,
        "attempt": 1,
        "opened_by": f"human:{opener}",
        "people": [opener],
        "report_ids": [],
        "run_id": "",
        "inputs": json.dumps([{"ref": RUN, "kind": "run", "revision": 3, "sha256": "a" * 64}]),
        "limits": json.dumps(CorrectionLimits().model_dump(exclude={"max_idle_s"})),
        "max_idle_s": 3600,
        "state": "open",
        "result": "",
        "reason": "",
        "stages": "[]",
        "cost_usd": 0.0,
        "plan": "",
        "plan_sha256": "",
        "plan_state": "",
        "plan_items": 0,
        "applied_items": 0,
        "outcomes": "[]",
        "decided_by": "",
        "decision_reason": "",
        "actor": f"human:{opener}",
        "source_class": "asserted",
        "opened_at": now,
        "updated_at": now,
    }


class _World:
    """loom.corrections by id, and every statement noted in order with whether it ran in
    private work."""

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

    def found(self, correction_id: str) -> dict[str, Any] | None:
        row = self.rows.get(correction_id)
        self.note("correction", int(row is not None))
        return dict(row) if row else None

    # ClickHouse: `corrections_store.latest`.
    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        assert f"FROM {corrections_store.TABLE} FINAL" in sql, sql
        return self.found(params["id"])

    # Postgres: the read of the head.
    async def pg_latest(self, org: str, namespace: str, correction_id: str) -> Any:
        return self.found(correction_id)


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
    monkeypatch.setattr(pg_corrections, "latest", w.pg_latest)

    async def reach(org: str, namespace: str, required_role: Role = Role.VIEWER) -> bool:
        """A role check of the caller (`authz.row_reach`): one grant read, then the
        token's role decides, as for a namespace that holds no grant row."""
        w.note("grant", 0)
        auth = context.current_auth()
        assert auth is not None
        return max(auth.roles) >= required_role

    monkeypatch.setattr(authz, "row_reach", reach)

    async def same(org: str, subject: str) -> str:
        return subject

    monkeypatch.setattr(record_writes, "folded_person", same)

    async def ready() -> bool:
        return True

    monkeypatch.setattr(corrections_app, "every_replica_stores_corrections", ready)

    async def unchanged(
        scope: dict[str, Any], refs: list[str], *, admin: bool, person: str | None
    ) -> dict[str, int | None]:
        return dict.fromkeys(refs, 3)

    monkeypatch.setattr(report_refs, "revisions_now", unchanged)

    @asynccontextmanager
    async def holding(name: str, **_: Any) -> AsyncIterator[bool]:
        w.sent.append(("claim", diagnostics.codes_only()))
        yield True

    monkeypatch.setattr(record_writes.leases, "holding", holding)

    _as(monkeypatch, "bob", Role.WRITER)
    return w


def _get() -> Awaitable[Any]:
    return corrections_app.handle_knowledge_corrections_get(
        KnowledgeCorrectionsGetInput(org=ORG, namespace=NS, correction_id=CID)
    )


def _cancel() -> Awaitable[Any]:
    return corrections_app.handle_knowledge_corrections_cancel(
        KnowledgeCorrectionsCancelInput(
            org=ORG, namespace=NS, correction_id=CID, reason="The host stopped."
        )
    )


def _checkpoint() -> Awaitable[Any]:
    return corrections_app.handle_knowledge_corrections_checkpoint(
        KnowledgeCorrectionsCheckpointInput(
            org=ORG, namespace=NS, correction_id=CID, stage="read", outcome="completed"
        )
    )


def _close() -> Awaitable[Any]:
    return corrections_app.handle_knowledge_corrections_close(
        KnowledgeCorrectionsCloseInput(
            org=ORG,
            namespace=NS,
            correction_id=CID,
            result="no_correction_needed",
            reason="Nothing is wrong.",
        )
    )


_CALLS: dict[str, Callable[[], Awaitable[Any]]] = {
    "get": _get,
    "cancel": _cancel,
    "checkpoint": _checkpoint,
    "close": _close,
}

_AUTHORITIES = [pytest.param(True, id="postgres"), pytest.param(False, id="clickhouse")]


async def _counted(world: _World, call: Callable[[], Awaitable[Any]]) -> tuple[Any, ...]:
    """The answer (or the refusal), the statements sent, the counted work, the
    `Server-Timing` and the ledger row's work columns of one call in its own HTTP request."""
    world.sent.clear()
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        try:
            answer = await call()
        except NotFoundError as e:
            answer = (type(e).__name__, e.status_code, e.to_detail())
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
async def test_another_person_s_correction_reads_as_no_correction(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool, call: str
) -> None:
    """Fails when a call addressed by a correction's id counts a correction the caller may
    not read on the request: the correction's rows and bytes, or its Postgres time, would
    tell that correction from no correction in the `Server-Timing`, the ledger row and the
    statements the request sends, while the answer is the same."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    missing = await _counted(world, _CALLS[call])
    world.rows[CID] = _correction("alice")
    found = await _counted(world, _CALLS[call])
    assert found == missing
    assert found[1] == [("grant", False), ("correction", True)]


@pytest.mark.parametrize("postgres", _AUTHORITIES)
async def test_a_maintainer_s_read_of_a_correction_stays_counted(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when the read a maintainer is answered from leaves the request's figures: a
    maintainer reads every correction of the namespace, so the read is theirs to count,
    decided before it runs."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    world.rows[CID] = _correction("alice")
    _as(monkeypatch, "carol", Role.ADMIN)
    answer, sent, work, timing, _ = await _counted(world, _get)
    assert answer["found"] is True
    assert sent == [("grant", False), ("correction", False)]
    # The grant read and the correction's read, which found one row.
    if postgres:
        assert work[3:] == (2, 3.0) and "pg;dur=" in timing
    else:
        assert work[:3] == (2, 1, 100) and "ch;dur=" in timing


@pytest.mark.parametrize("call", ["get", "cancel"])
@pytest.mark.parametrize("postgres", _AUTHORITIES)
async def test_the_opener_is_served_with_the_rest_counted(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool, call: str
) -> None:
    """Fails when the opener is not served their own correction, or when the admin check
    and what follows the first read are no longer counted: the first read is the one
    private statement, since only its row says the correction is theirs. A cancel reads
    the correction again under its claim, counted."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    world.rows[CID] = _correction("alice")
    _as(monkeypatch, "alice", Role.WRITER)
    written: list[dict[str, Any]] = []

    async def write(row: dict[str, Any], *_: Any, **__: Any) -> None:
        written.append(row)

    monkeypatch.setattr(corrections_app, "write_version", write)
    answer, sent, _, _, _ = await _counted(world, _CALLS[call])
    assert answer["correction"]["opened_by"] == "human:alice"
    assert sent[:2] == [("grant", False), ("correction", True)]
    if call == "cancel":
        assert sent[2:] == [("claim", False), ("correction", False)]
        assert [r["state"] for r in written] == ["cancelled"]
