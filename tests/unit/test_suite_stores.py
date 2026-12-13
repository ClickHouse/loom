"""A namespace's regression suites under the Postgres authority, while a build that
writes ClickHouse alone may serve: every write commits to both stores in one Postgres
transaction under the namespace's lock, with a committed send row before each
ClickHouse insert; every read adds Postgres's rows to the ClickHouse tail's; the
erasure waits out live send rows (docs/architecture/rolling-upgrades.md, rule 249)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from server.core import ch, leases, pg, rmt_carry
from server.core.errors import BackendUnavailableError, OverloadedError
from server.erasure.store import steps_ledgers, steps_pg
from server.knowledge.api.models_suites import (
    KnowledgeSuitesAddDraftInput,
    KnowledgeSuitesDismissDraftsInput,
    KnowledgeSuitesPublishInput,
    KnowledgeSuitesSubmitResultsInput,
)
from server.knowledge.app import suite_drafts as drafts_app
from server.knowledge.app import suite_results as results_app
from server.knowledge.app import suite_stores
from server.knowledge.app import suites as suites_app
from server.knowledge.store import pg_suites, suite_drafts, suite_results
from server.knowledge.store import suites as suites_repo
from server.settings import settings
from tests.unit.principals import acting_as, principal

ADMIN = principal("admin", namespaces=("ns",), subject="lead@example.com", service_account=False)
AT = datetime(2026, 12, 1, 12, 0, 0)
KEY = "billing/refunds"
SHA = "a" * 64
# The real claim: `_Stores` replaces it with one that records its place in the log.
_HOLDING = leases.holding


def _head(revision: int, **fields: Any) -> dict[str, Any]:
    return {
        "suite": "billing",
        "revision": revision,
        "required": 0,
        "required_revision": revision,
        "documents_revision": 0,
        "source_uris": [],
        "source_uri_prefixes": [],
        "memory_keys": [KEY],
        "memory_key_prefixes": [],
        "case_kinds": ["expect"],
        "case_ids": ["refund-window"],
        "written_by": "human:lead@example.com",
        "written_at": AT,
        "cases": '[{"case_id":"refund-window","kind":"expect","origin":[],"prompt":"p"}]',
        **fields,
    }


# --- the write's transaction ----------------------------------------------------------


class _T:
    """A dedicated session: records each statement in `log`; `lost` ends the backend,
    so the next statement on it fails; `busy` refuses the lock past lock_timeout."""

    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.lost = False
        self.busy = False
        self.commit_lost = False
        self.timeouts: list[float | None] = []
        self.settings: tuple[Any, ...] = ()

    def is_closed(self) -> bool:
        return self.lost

    async def execute(self, sql: str, *args: Any, **kw: Any) -> str:
        self.timeouts.append(kw.get("timeout"))
        if self.commit_lost and sql == "COMMIT":
            self.lost = True
        if self.lost:
            raise asyncpg.ConnectionDoesNotExistError("connection was closed")
        if "set_config" in sql:
            self.settings = args
            self.log.append("pg: SET LOCAL")
        elif "pg_advisory_xact_lock" in sql:
            if self.busy:
                raise asyncpg.LockNotAvailableError("lock timeout")
            self.log.append("pg: lock shared" if "_shared" in sql else "pg: lock")
        elif sql.startswith("INSERT INTO loom.suite_"):
            self.log.append("pg: INSERT " + sql.split()[2])
        elif sql.startswith("DELETE FROM loom.suite_sends"):
            self.log.append("pg: DELETE send row")
        else:
            self.log.append("pg: " + sql)
        return "OK"

    async def fetch(self, sql: str, *args: Any, **kw: Any) -> list[Any]:
        self.timeouts.append(kw.get("timeout"))
        if self.lost:
            raise asyncpg.ConnectionDoesNotExistError("connection was closed")
        return [{"k": 1}]


class _Stores:
    """Both stores as a write sees them: the session, the pool's send rows, the reads
    of `suite_stores` and the ClickHouse inserts, all in one `log`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.log: list[str] = []
        self.conn = _T(self.log)
        self.classes: list[str] = []
        self.sends: list[tuple[str, str, float]] = []
        self.inserted: list[dict[str, Any]] = []
        self.heads: list[dict[str, Any]] = []
        self.ch_top = 0
        self.ch_fails: BaseException | None = None
        self.after_send: Any = None
        self.after_ch: Any = None

        @asynccontextmanager
        async def dedicated(*, session_class: str = "short", **_: Any) -> AsyncIterator[Any]:
            self.classes.append(session_class)
            yield self.conn

        async def execute(sql: str, *args: Any) -> str:
            assert sql.startswith("WITH gone AS (DELETE FROM loom.suite_sends"), sql
            self.sends.append((args[0], args[1], args[3]))
            self.log.append("pool: send row")
            if self.after_send:
                self.after_send()
            return "INSERT 0 1"

        async def read(*a: Any, **k: Any) -> Any:
            self.log.append("read")
            return list(self.heads)

        async def head(*a: Any, **k: Any) -> Any:
            self.log.append("read")
            return self.heads[-1] if self.heads else None

        async def top(*a: Any, **k: Any) -> int:
            return self.ch_top

        async def nothing(*a: Any, **k: Any) -> Any:
            return []

        async def counts(*a: Any, **k: Any) -> dict[str, int]:
            return {}

        async def ids(org: str, ns: str, suite: str, case_ids: Any, **k: Any) -> list[str]:
            self.log.append("read")
            return list(case_ids)

        async def ch_insert(rows: list[dict[str, Any]]) -> None:
            self.log.append("ch: insert")
            if self.ch_fails is not None:
                raise self.ch_fails
            self.inserted += rows
            if self.after_ch:
                await self.after_ch()

        @asynccontextmanager
        async def claim(*a: Any, **k: Any) -> AsyncIterator[bool]:
            self.log.append("claim")
            yield True

        async def fleet(*a: Any, **k: Any) -> bool:
            return True

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "dedicated", dedicated)
        monkeypatch.setattr(pg, "execute", execute)
        monkeypatch.setattr(pg, "is_outage", lambda e: False)
        for name in ("heads", "heads_with_ids", "selections"):
            monkeypatch.setattr(suite_stores, name, read)
        monkeypatch.setattr(suite_stores, "head", head)
        monkeypatch.setattr(suite_stores, "pending", nothing)
        monkeypatch.setattr(suite_stores, "pending_counts", counts)
        monkeypatch.setattr(suite_stores, "pending_ids", ids)
        monkeypatch.setattr(suites_repo, "max_revision", top)
        for store in (suites_repo, suite_results, suite_drafts):
            monkeypatch.setattr(store, "insert_rows", ch_insert)
        monkeypatch.setattr(suites_app.leases, "holding", claim)
        monkeypatch.setattr(suites_app.machines, "fleet_at", fleet)
        monkeypatch.setattr(suites_app, "get_client", lambda: object())
        monkeypatch.setattr(results_app, "get_client", lambda: object())
        monkeypatch.setattr(drafts_app, "get_client", lambda: object())
        monkeypatch.setattr(suites_app, "existing_run_ids", nothing)


@pytest.fixture
def both(monkeypatch: pytest.MonkeyPatch) -> _Stores:
    return _Stores(monkeypatch)


def _publish(expected: int = 0) -> Any:
    body = KnowledgeSuitesPublishInput(
        org="o",
        namespace="ns",
        suite="billing",
        expected_revision=expected,
        memory_keys=[KEY],
        memory_key_prefixes=[],
        cases=[{"case_id": "refund-window", "kind": "expect", "prompt": "p", "expectation": "e"}],
    )
    with acting_as(ADMIN):
        return asyncio.run(suites_app.handle_knowledge_suites_publish(body))


def _submit() -> Any:
    body = KnowledgeSuitesSubmitResultsInput(
        org="o",
        namespace="ns",
        suite="billing",
        revision=1,
        memory_key=KEY,
        content_sha256=SHA,
        outcomes=[{"case_id": "refund-window", "candidate": "pass"}],
        config={"model": "m"},
    )
    with acting_as(ADMIN):
        return asyncio.run(results_app.handle_knowledge_suites_submit_results(body))


def _add_draft() -> Any:
    body = KnowledgeSuitesAddDraftInput(
        org="o",
        namespace="ns",
        memory_key=KEY,
        case={"kind": "expect", "prompt": "p", "expectation": "e"},
    )
    with acting_as(ADMIN):
        return asyncio.run(drafts_app.handle_knowledge_suites_add_draft(body))


def _dismiss() -> Any:
    body = KnowledgeSuitesDismissDraftsInput(
        org="o", namespace="ns", suite="billing", case_ids=["draft-0123456789ab"]
    )
    with acting_as(ADMIN):
        return asyncio.run(drafts_app.handle_knowledge_suites_dismiss_drafts(body))


_TAIL = ["pool: send row", "pg: INSERT", "ch: insert", "pg: DELETE send row", "pg: COMMIT"]


def _shape(log: list[str]) -> list[str]:
    return [line.rsplit(" loom.", 1)[0] for line in log]


def test_a_publish_runs_its_steps_in_order_on_a_short_session(both: _Stores) -> None:
    out = _publish()
    assert (out.written, out.revision) == (True, 1)
    assert both.classes == ["short"]
    assert _shape(both.log) == [
        "pg: BEGIN",
        "pg: SET LOCAL",
        "pg: lock",
        "claim",
        "read",
        "read",
        *_TAIL,
    ]
    assert "pg: INSERT loom.suite_revisions" in both.log
    # one id, the same in both stores
    assert len(both.inserted) == 1 and both.inserted[0]["id"]


@pytest.mark.parametrize("write", [_submit, _add_draft, _dismiss])
def test_results_and_drafts_send_only_after_a_statement_on_the_transaction(
    both: _Stores, write: Any
) -> None:
    both.heads = [_head(1)]
    write()
    assert both.classes == ["short"]
    # shared: writes of these kinds to one namespace do not wait for each other
    assert _shape(both.log)[:3] == ["pg: BEGIN", "pg: SET LOCAL", "pg: lock shared"]
    assert _shape(both.log)[-5:] == _TAIL
    assert "claim" not in both.log


def test_the_transaction_sets_its_bounds(both: _Stores) -> None:
    _publish()
    idle, lock, statement = both.conn.settings
    assert idle == f"{pg.idle_across_ch_write_ms()}ms"
    assert lock == f"{pg_suites.SUITES_LOCK_WAIT_MS}ms"
    assert statement == f"{pg_suites.SUITES_LOCK_WAIT_MS + 1000}ms"
    # every statement on the session has a client bound past the server's
    assert both.conn.timeouts and all(
        t is not None and t > (pg_suites.SUITES_LOCK_WAIT_MS + 1000) / 1000
        for t in both.conn.timeouts
    )


def test_the_idle_bound_outlasts_a_read_with_the_send_row_and_an_insert() -> None:
    insert_ms = rmt_carry.send_bound_s() * 1000
    statement_s = settings.pg_statement_timeout_ms / 1000
    # a pool place, a new connection, and the statement to the pool's command_timeout
    pooled_ms = (pg.acquire_wait_s() + statement_s + (statement_s + 1)) * 1000
    # before a result or draft write's Postgres insert, and after it
    assert pg.idle_across_ch_write_ms() >= pg.idle_across_ch_read_ms() + pooled_ms
    assert pg.idle_across_ch_write_ms() >= insert_ms


def test_the_idle_bound_is_none_when_reads_are_unbounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "idle_across_ch_read_ms", lambda: 0)
    assert pg.idle_across_ch_write_ms() == 0


class _Lease:
    """A claim the fake take hands out: its release notes its ClickHouse bound."""

    def __init__(self, name: str, bounds: list[float]) -> None:
        self.name = name
        self.bounds = bounds
        self.renewed_at = time.monotonic()

    def let_expire(self) -> None:
        pass

    async def release(self) -> None:
        self.bounds.append(ch.class_timeout_s("ddl"))  # an ALTER ... DELETE


def _claim_bounds(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """A publish through the real `leases.holding`: the ClickHouse bound its claim's
    take and release run under."""
    bounds: list[float] = []

    async def take(name: str, **_: Any) -> _Lease:
        bounds.append(ch.class_timeout_s("write"))
        return _Lease(name, bounds)

    monkeypatch.setattr(leases, "holding", _HOLDING)
    monkeypatch.setattr(leases, "take", take)
    _publish()
    return bounds


def test_a_publish_takes_and_releases_its_claim_within_the_claim_statement_bound(
    both: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the transaction sits idle across both, before its first read and before its commit
    assert _claim_bounds(monkeypatch) == [leases.statement_bound(suites_app._CLAIM_TTL_S)] * 2


def test_a_clickhouse_only_publish_takes_and_releases_its_claim_as_before(
    both: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    defaults = [ch.class_timeout_s("write"), ch.class_timeout_s("ddl")]
    assert _claim_bounds(monkeypatch) == defaults
    assert both.classes == []


def test_the_send_row_deadline_counts_the_insert_bound_it_runs_under(
    both: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    bounds: list[float] = []
    real = rmt_carry.send_bound_s

    def seen() -> float:
        bounds.append(real())
        return bounds[-1]

    monkeypatch.setattr(rmt_carry, "send_bound_s", seen)
    _publish()
    ((org, ns, until_s),) = both.sends
    assert (org, ns) == ("o", "ns")
    assert until_s == pytest.approx(pg_suites.SEND_START_S + bounds[-1])


def test_a_reset_after_the_send_row_sends_nothing(both: _Stores) -> None:
    """The backend ended (its lock freed) after the send row committed: the INSERT on
    the transaction fails, nothing reaches ClickHouse, the send row stays to expire."""

    def reset() -> None:
        both.conn.lost = True

    both.after_send = reset
    with pytest.raises(pg.PostgresUnavailableError) as raised:
        _submit_with_head(both)
    assert not raised.value.extra["outcome_unknown"]
    assert "ch: insert" not in both.log and both.sends
    assert "pg: COMMIT" not in both.log


def test_a_lost_commit_answer_is_503_with_its_outcome_unknown(both: _Stores) -> None:
    """The ClickHouse row was sent before the commit, so a commit whose answer was lost
    may have landed."""
    both.conn.commit_lost = True
    with pytest.raises(pg.PostgresUnavailableError) as raised:
        _submit_with_head(both)
    assert raised.value.extra["outcome_unknown"]
    assert "ch: insert" in both.log


def _submit_with_head(both: _Stores) -> Any:
    both.heads = [_head(1)]
    return _submit()


def test_a_lock_wait_past_its_bound_answers_503_before_the_claim(both: _Stores) -> None:
    both.conn.busy = True
    with pytest.raises(OverloadedError):
        _publish()
    assert "claim" not in both.log and not both.sends


def test_a_write_past_its_start_bound_rolls_back_unsent(
    both: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = time.monotonic

    def late() -> None:
        monkeypatch.setattr(pg_suites.time, "monotonic", lambda: real() + 60)

    both.after_send = late
    with pytest.raises(OverloadedError):
        _submit_with_head(both)
    assert "ch: insert" not in both.log and "pg: COMMIT" not in both.log


def test_a_failed_insert_rolls_back_and_leaves_the_send_row(both: _Stores) -> None:
    both.ch_fails = BackendUnavailableError("down")
    with pytest.raises(BackendUnavailableError):
        _submit_with_head(both)
    assert both.sends and "pg: DELETE send row" not in both.log
    assert "pg: COMMIT" not in both.log


def test_a_request_cancelled_after_its_insert_still_commits(both: _Stores) -> None:
    both.heads = [_head(1)]

    async def run() -> None:
        started = asyncio.Event()

        async def hold() -> None:
            started.set()
            await asyncio.sleep(0.05)

        both.after_ch = hold
        body = KnowledgeSuitesSubmitResultsInput(
            org="o",
            namespace="ns",
            suite="billing",
            revision=1,
            memory_key=KEY,
            content_sha256=SHA,
            outcomes=[{"case_id": "refund-window", "candidate": "pass"}],
            config={"model": "m"},
        )
        with acting_as(ADMIN):
            task = asyncio.create_task(results_app.handle_knowledge_suites_submit_results(body))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())
    assert both.log[-1] == "pg: COMMIT"


def test_a_publish_numbers_above_every_clickhouse_revision(both: _Stores) -> None:
    # the served head is 2; a lost commit left revision 3 in ClickHouse with an id
    both.heads = [_head(2, case_ids=["refund-window"])]
    both.ch_top = 3
    out = _publish(expected=2)
    assert (out.written, out.revision) == (True, 4)
    # the CAS compares with the served head, not with the unserved row
    assert _publish(expected=3).conflict is True


def test_the_clickhouse_authority_writes_as_before(
    both: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    _publish()
    assert both.log == ["claim", "read", "read", "ch: insert"]
    assert "id" not in both.inserted[0]


@pytest.mark.parametrize(
    ("write", "module", "stamp"),
    [
        (_publish, suites_app, "written_at"),
        (_submit, results_app, "recorded_at"),
        (_add_draft, drafts_app, "drafted_at"),
        (_dismiss, drafts_app, "drafted_at"),
    ],
)
def test_every_write_stamps_whole_milliseconds(
    both: _Stores, monkeypatch: pytest.MonkeyPatch, write: Any, module: Any, stamp: str
) -> None:
    """ClickHouse keeps milliseconds, so Postgres orders the sets of one millisecond as
    ClickHouse does: a passing set never hides a failing one."""
    monkeypatch.setattr(module, "naive_utc_now_ms", lambda: AT.replace(microsecond=123000))
    if write is not _publish:
        both.heads = [_head(1)]
    write()
    assert both.inserted[0][stamp] == AT.replace(microsecond=123000)


# --- the session class ----------------------------------------------------------------


def test_a_fourth_suite_write_with_three_places_answers_503_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "pg_dedicated_max_sessions", 3)
    # a request's wait for a place, `pg_acquire_wait_ms` at its default
    monkeypatch.setattr(pg, "acquire_wait_s", lambda: 0.25)
    opened: list[_T] = []
    release = asyncio.Event()

    async def connect(**_: Any) -> Any:
        conn = _T([])
        opened.append(conn)
        return conn

    async def close(conn: Any) -> None:
        return None

    sent: list[str] = []

    async def send(*a: Any) -> str:
        sent.append("send")
        return "INSERT 0 1"

    monkeypatch.setattr(pg, "connect_dedicated", connect)
    monkeypatch.setattr(pg, "_close", close)
    monkeypatch.setattr(pg, "execute", send)

    async def held() -> None:
        async with pg_suites.writing("o", "ns", exclusive=False):
            await release.wait()

    async def run() -> float:
        writers = [asyncio.create_task(held()) for _ in range(3)]
        await asyncio.sleep(0.05)
        began = time.monotonic()
        with pytest.raises(pg.PgSessionBusyError):
            async with pg_suites.writing("o", "ns", exclusive=False):
                await pg_suites.open_send("o", "ns", 1.0)
        took = time.monotonic() - began
        release.set()
        await asyncio.gather(*writers, return_exceptions=True)
        return took

    took = asyncio.run(run())
    assert took < 0.25 + 0.1 and len(opened) == 3 and not sent


# --- the reads ------------------------------------------------------------------------


def test_heads_merge_by_revision_and_by_the_revision_that_states_the_requirement() -> None:
    mine = [_head(3, required=1, required_revision=2, written_at=AT.replace(tzinfo=UTC))]
    theirs = [_head(4, required=0, required_revision=0, memory_keys=["other"])]
    (merged,) = suite_stores.merge_heads(mine, theirs)
    assert (merged["revision"], merged["memory_keys"], merged["required"]) == (4, ["other"], 1)
    # a revision stated only in ClickHouse (N-1) wins when it is the higher one
    (merged,) = suite_stores.merge_heads(mine, [_head(5, required=0, required_revision=5)])
    assert (merged["revision"], merged["required"]) == (5, 0)
    assert merged["written_at"].tzinfo is None


def test_result_sets_add_across_the_sides_and_the_greater_set_decides() -> None:
    group = {"memory_key": KEY, "suite": "billing", "content_sha256": SHA, "suite_revision": 1}
    mine = [{**group, "sets": 2, "passed": 1, "failed": 0, "unavailable": 0, "newest_at": AT}]
    theirs = [{**group, "sets": 1, "passed": 0, "failed": 1, "unavailable": 0, "newest_at": AT}]
    (merged,) = suite_stores.merge_counts(mine, theirs)
    # a failing set wins a tie
    assert (merged["sets"], merged["failed"]) == (3, 1)
    later = [{**theirs[0], "newest_at": AT - timedelta(seconds=1)}]
    (merged,) = suite_stores.merge_counts(mine, later)
    assert (merged["sets"], merged["failed"], merged["passed"]) == (3, 0, 1)


def test_one_group_adds_its_sets_and_failed_sets() -> None:
    a = {"sets": 2, "failed_sets": 1, "failed": 0, "unavailable": 0, "recorded_at": AT}
    b = {"sets": 1, "failed_sets": 1, "failed": 1, "unavailable": 0, "recorded_at": AT}
    merged = suite_stores.merge_group(a, b)
    assert merged is not None and (merged["sets"], merged["failed_sets"], merged["failed"]) == (
        3,
        2,
        1,
    )
    assert suite_stores.merge_group(None, b) == b and suite_stores.merge_group(None, None) is None


class _Sides:
    """Postgres's side and the ClickHouse tail's of one namespace's suites, each a list
    of rows as its store answers them: the tail's carry `id` ('' for N-1)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.pg_heads: list[dict[str, Any]] = []
        self.ch_rows: list[dict[str, Any]] = []
        self.pg_drafts: list[dict[str, Any]] = []
        self.ch_drafts: list[dict[str, Any]] = []
        monkeypatch.setattr(pg, "enabled", lambda: True)

        async def edge(conn: Any = None) -> Any:
            return None

        async def pg_heads(*a: Any, **k: Any) -> list[dict[str, Any]]:
            return list(self.pg_heads)

        async def ch_selections(org: str, ns: str, *, tail: Any = None, ch: Any = None) -> Any:
            assert tail is not None
            tail_rows = [r for r in self.ch_rows if r["id"] == ""]
            return suite_stores.merge_heads(
                [{k: v for k, v in r.items() if k != "id"} for r in tail_rows]
            )

        monkeypatch.setattr(pg_suites, "boundary", edge)
        monkeypatch.setattr(pg_suites, "heads", pg_heads)
        monkeypatch.setattr(suites_repo, "selections", ch_selections)

        def dismissed(rows: list[dict[str, Any]]) -> set[str]:
            return {r["case_id"] for r in rows if not r["content"]}

        def taken(rows: list[dict[str, Any]]) -> set[str]:
            return {i for r in rows for i in r.get("case_ids", ())}

        async def tail_marks(
            org: str, ns: str, suite: str, tail: Any, ids: Any = None, **k: Any
        ) -> Any:
            marks = dismissed(self.ch_drafts) | taken(self.ch_rows)
            return [(suite, i) for i in sorted(marks) if ids is None or i in ids]

        async def tail_pending(
            org: str, ns: str, suite: str, tail: Any, ids: Any = None, **k: Any
        ) -> Any:
            gone = dismissed(self.ch_drafts) | taken(self.ch_rows)
            return [
                {"suite": suite, **r}
                for r in self.ch_drafts
                if r["content"]
                and r["case_id"] not in gone
                and (ids is None or r["case_id"] in ids)
            ]

        async def checked(org: str, ns: str, edge: Any, pairs: Any, **k: Any) -> Any:
            gone = dismissed(self.pg_drafts) | taken(self.pg_heads)
            return {p for p in pairs if p[1] in gone}

        async def pg_pending(
            org: str,
            ns: str,
            edge: Any,
            suite: str,
            marks: Any,
            lim: int,
            ids: Any = None,
            **k: Any,
        ) -> Any:
            gone = dismissed(self.pg_drafts) | taken(self.pg_heads) | {m[1] for m in marks}
            rows = [r for r in self.pg_drafts if r["content"] and r["case_id"] not in gone]
            return [{"suite": suite, **r} for r in rows if ids is None or r["case_id"] in ids][:lim]

        monkeypatch.setattr(suite_drafts, "tail_marks", tail_marks)
        monkeypatch.setattr(suite_drafts, "tail_pending", tail_pending)
        monkeypatch.setattr(pg_suites, "taken_or_dismissed", checked)
        monkeypatch.setattr(pg_suites, "pending", pg_pending)


@pytest.fixture
def sides(monkeypatch: pytest.MonkeyPatch) -> _Sides:
    return _Sides(monkeypatch)


def test_a_required_suite_in_either_store_holds_its_keys(sides: _Sides) -> None:
    from server.knowledge.app import suite_checks

    # N-1's required suite, only in ClickHouse
    sides.ch_rows = [{**_head(1, required=1), "id": ""}]
    cover = asyncio.run(suite_checks.required_cover("o", "ns"))
    assert cover.covers(KEY)
    # N's, only in Postgres
    sides.ch_rows, sides.pg_heads = [], [_head(1, required=1)]
    assert asyncio.run(suite_checks.required_cover("o", "ns")).covers(KEY)
    # a ClickHouse row with an id (its Postgres commit was lost) holds nothing
    sides.ch_rows, sides.pg_heads = [{**_head(1, required=1), "id": "x"}], []
    assert not asyncio.run(suite_checks.required_cover("o", "ns"))


@pytest.mark.suite_gate
def test_a_document_selection_in_either_store_reads_both_sides_document_sets(
    sides: _Sides, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import suite_checks

    address = "https://docs.example.com/handbook/leave"
    asked: list[tuple[str, str]] = []

    def group(failed: int, at: datetime) -> dict[str, Any]:
        return {
            "memory_key": address,
            "suite": "billing",
            "content_sha256": SHA,
            "suite_revision": 2,
            "sets": 1,
            "passed": 3 - failed,
            "failed": failed,
            "unavailable": 0,
            "newest_at": at,
        }

    async def pg_counts(org: str, ns: str, edge: Any, keys: Any, kind: str, lim: int) -> Any:
        asked.append(("pg", kind))
        return [group(0, AT)]

    async def ch_counts(org: str, ns: str, keys: Any, *, target_kind: str, **k: Any) -> Any:
        assert k["tail"] is not None
        asked.append(("ch", target_kind))
        return [group(1, AT + timedelta(seconds=1))]

    monkeypatch.setattr(pg_suites, "newest_counts", pg_counts)
    monkeypatch.setattr(suite_results, "newest_counts", ch_counts)
    # N's revision 1 in Postgres states the selection; N-1's revision 2 states none
    sides.pg_heads = [_head(1, documents_revision=1, source_uris=[address])]
    sides.ch_rows = [{**_head(2), "id": ""}]
    read = asyncio.run(suite_checks.for_documents("o", "ns", [(address, SHA), (KEY, SHA)]))
    # the sets of both sides add up, and the later one, which fails, decides
    assert read == {(address, SHA): suite_checks.Checks("billing", 2, "failed", 2, 1, 0, False)}
    assert asked == [("pg", "document"), ("ch", "document")]


def _draft(case_id: str, content: str = '{"kind":"expect"}', at: int = 0) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "content": content,
        "drafted_by": "agent:a",
        "drafted_at": AT + timedelta(seconds=at),
    }


def test_a_draft_taken_or_dismissed_on_the_other_side_is_not_pending(sides: _Sides) -> None:
    # a draft only in ClickHouse that a revision only in Postgres takes
    sides.ch_drafts = [_draft("draft-a")]
    sides.pg_heads = [_head(2, case_ids=["draft-a"])]
    assert asyncio.run(suite_stores.pending("o", "ns", "billing")) == []
    # and the reverse
    sides.ch_drafts, sides.pg_heads = [], []
    sides.pg_drafts = [_draft("draft-b")]
    sides.ch_rows = [{**_head(2, case_ids=["draft-b"]), "id": ""}]
    assert asyncio.run(suite_stores.pending("o", "ns", "billing")) == []
    # a dismissal on the other side, both ways
    sides.ch_rows = []
    sides.ch_drafts = [_draft("draft-b", content="")]
    assert asyncio.run(suite_stores.pending("o", "ns", "billing")) == []
    sides.ch_drafts = [_draft("draft-c", at=1)]
    sides.pg_drafts = [_draft("draft-b"), _draft("draft-c", content="")]
    pending = asyncio.run(suite_stores.pending("o", "ns", "billing"))
    assert [r["case_id"] for r in pending] == ["draft-b"]


def test_pending_drafts_merge_oldest_first_and_count_once(sides: _Sides) -> None:
    sides.pg_drafts = [_draft("draft-a", at=2)]
    sides.ch_drafts = [_draft("draft-b", at=1)]
    pending = asyncio.run(suite_stores.pending("o", "ns", "billing"))
    assert [r["case_id"] for r in pending] == ["draft-b", "draft-a"]
    ids = asyncio.run(suite_stores.pending_ids("o", "ns", "billing", ["draft-a", "draft-z"]))
    assert ids == ["draft-a"]


# --- the erasure ----------------------------------------------------------------------


class _EraseConn:
    def __init__(self, log: list[str], live: list[float | None]) -> None:
        self.log = log
        self.live = live

    def transaction(self) -> Any:
        log = self.log

        class _Tx:
            async def __aenter__(self) -> None:
                log.append("begin")

            async def __aexit__(self, kind: Any, *_: Any) -> None:
                log.append("rollback" if kind else "commit")

        return _Tx()

    async def execute(self, sql: str, *args: Any, **_: Any) -> str:
        if "idle_in_transaction" in sql:
            self.log.append("idle")
        elif "pg_advisory_xact_lock(" in sql:
            self.log.append(f"lock {args[0]}")
        elif sql.startswith("DELETE FROM loom.suite_sends"):
            self.log.append("pg delete sends")
        else:
            self.log.append("pg delete " + sql.split()[2])
        return "DELETE 2"

    async def fetch(self, sql: str, *args: Any, **_: Any) -> list[Any]:
        # two namespaces, one key collides with another: each distinct key once, ascending
        return [{"k": -5}, {"k": 9}]

    async def fetchval(self, sql: str, *args: Any) -> Any:
        assert "loom.suite_sends" in sql
        self.log.append("read sends")
        return self.live.pop(0) if self.live else None


def _erasure(monkeypatch: pytest.MonkeyPatch, live: list[float | None]) -> list[str]:
    log: list[str] = []
    conn = _EraseConn(log, live)
    opened = {"now": False}

    @asynccontextmanager
    async def dedicated(*, session_class: str = "short", **_: Any) -> AsyncIterator[Any]:
        assert session_class == "long"
        assert not opened["now"], "a second session while one is open"
        opened["now"] = True
        try:
            yield conn
        finally:
            opened["now"] = False

    async def ch_delete(table: str, **k: Any) -> int:
        log.append("ch delete " + table)
        return 1

    async def sleep(s: float) -> None:
        assert not opened["now"], "no session held while it sleeps"
        log.append(f"sleep {s:.0f}")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_ledgers, "delete_scoped", ch_delete)
    monkeypatch.setattr(steps_ledgers.asyncio, "sleep", sleep)
    return log


def test_the_suites_erasure_deletes_both_stores_under_the_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _erasure(monkeypatch, [])
    removed = asyncio.run(steps_ledgers.delete_knowledge_suites_by_namespace("o", ["b", "a"]))
    assert removed == 3 + 3 * 2
    assert log == [
        "begin",
        "idle",
        "lock -5",
        "lock 9",
        "read sends",
        # every mutation to its end before Postgres's first delete
        "ch delete loom.knowledge_suites",
        "ch delete loom.knowledge_suite_results",
        "ch delete loom.knowledge_suite_drafts",
        "pg delete loom.suite_revisions",
        "pg delete loom.suite_result_sets",
        "pg delete loom.suite_drafts",
        "pg delete sends",
        "commit",
    ]


def test_the_suites_erasure_stays_idle_across_every_mutation_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.store import mutations
    from server.settings import settings

    monkeypatch.setattr(settings, "erasure_mutation_wait_s", 3600)
    log = _erasure(monkeypatch, [])
    conn_sql: list[str] = []
    real = _EraseConn.execute

    async def execute(self: Any, sql: str, *args: Any, **kw: Any) -> str:
        conn_sql.append(sql)
        return await real(self, sql, *args, **kw)

    monkeypatch.setattr(_EraseConn, "execute", execute)
    asyncio.run(steps_ledgers.delete_knowledge_suites_by_namespace("o", "a"))
    [idle] = [q for q in conn_sql if "idle_in_transaction" in q]
    # three mutations that each take their whole wait do not end the session under them
    waits_ms = len(steps_ledgers._SUITE_TABLES) * mutations.scoped_delete_bound_s() * 1000
    assert int(idle.rsplit("=", 1)[1]) >= waits_ms > 3 * 3600 * 1000
    assert log[-1] == "commit"


def test_the_suites_erasure_waits_out_a_live_send_row(monkeypatch: pytest.MonkeyPatch) -> None:
    log = _erasure(monkeypatch, [12.0])
    asyncio.run(steps_ledgers.delete_knowledge_suites_by_namespace("o", "a"))
    first = log.index("read sends")
    assert log[first + 1 : first + 3] == ["rollback", "sleep 12"]
    assert log[-1] == "commit" and "ch delete loom.knowledge_suites" in log[first:]
    assert "ch delete loom.knowledge_suites" not in log[:first]


def test_the_suites_erasure_fails_after_three_tries_with_live_send_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _erasure(monkeypatch, [5.0, 5.0, 5.0])
    with pytest.raises(BackendUnavailableError):
        asyncio.run(steps_ledgers.delete_knowledge_suites_by_namespace("o", "a"))
    # the last try raises at once: a wait it would not use holds the saga
    assert log.count("read sends") == 3 and log.count("sleep 5") == 2
    assert log[-1] == "rollback" and not any(line.startswith("ch delete") for line in log)


def test_the_clickhouse_authority_erases_clickhouse_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    log = _erasure(monkeypatch, [])
    monkeypatch.setattr(pg, "enabled", lambda: False)
    asyncio.run(steps_ledgers.delete_knowledge_suites_by_namespace("o", "a"))
    assert log == [
        "ch delete loom.knowledge_suites",
        "ch delete loom.knowledge_suite_results",
        "ch delete loom.knowledge_suite_drafts",
    ]


def test_a_namespace_census_counts_the_postgres_suite_tables() -> None:
    tables = ("pg:loom.suite_revisions", "pg:loom.suite_result_sets", "pg:loom.suite_drafts")
    assert all(steps_pg.pg_census("namespace")[t] == "knowledge_suites.delete" for t in tables)
    assert not set(tables) & set(steps_pg.pg_census("user_id"))
