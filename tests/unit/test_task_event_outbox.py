"""The task-event outbox under the Postgres authority (server/tasks/store/pg_task_outbox.py,
schemas/pg_migrations/076_task_outbox.sql), its send worker
(server/tasks/workers/task_event_send.py), its erasure step and the reads that consult
it (`repo.events_since`, `repo.task_history`), on fakes: a row round-trips an event
whole, a claim takes only rows no earlier send can land, a round is one insert under the
claim's lease whose rows are deleted guarded by that claim, a refusal is narrowed to its
row and parks it at the attempt limit with its fence, a send ClickHouse did not answer or
the pass's deadline cut off ends the pass and holds off the next claim, a cursor page
stops before its scope's bound, read first, and the erasure step deletes what nobody can
send and waits out the rest. ClickHouse-only reads send nothing to Postgres. CH-free and
Postgres-free.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import namespace_labels
from server.core import org_registry, pg, pg_lease, rmt_carry
from server.core.label_scope import KEPT_PRIVATE_TEXT
from server.erasure.store import steps_pg
from server.memory.app import labels
from server.observability import pg_pipeline
from server.tasks.api.models_task import TaskUpdatesInput
from server.tasks.app import common, per_item, reads, watch_routes
from server.tasks.app import wakeups as task_wakeups
from server.tasks.domain.cursors import LAG_SECONDS
from server.tasks.store import pg_task_outbox, repo
from server.tasks.store.pg_task_outbox import Claimed, PageEnd
from server.tasks.workers import task_event_send, webhook_deliver
from tests.unit.ch_fake import RecordingCH, server_error

MIGRATION = Path(__file__).parents[2] / "schemas/pg_migrations/076_task_outbox.sql"
ORG = "acme"
TS = datetime(2030, 1, 2, 3, 4, 5, 678000, tzinfo=UTC)
LEASE_END = datetime(2030, 1, 2, 3, 5, tzinfo=UTC)
HOLDER = "x@example.com"
NOTE = "drawn from a restricted page"


def _event(seq: int, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "org": ORG,
        "inbox": "work",
        "namespace": "team",
        "task_id": uuid.UUID(int=seq),
        "seq": seq,
        "event": "status",
        "from_status": "todo",
        "to_status": "in_progress",
        "actor": "process:bot",
        "agent": "bot",
        "from_subject": "alice@example.com",
        "fence": 1,
        "version": seq,
        "reason": "",
        "patch": "{}",
        "note": "",
        "ts": TS,
    }
    row.update(over)
    return row


def _claimed(seq: int, org: str = ORG) -> Claimed:
    row = pg_task_outbox.decode(pg_task_outbox.encode(_event(seq, org=org)))
    return Claimed(org, seq, "work", str(uuid.UUID(int=seq)), LEASE_END, row)


class _Pg:
    """The module-level pg reads and writes, recorded; a read answers `rows`, or their
    first for a one-row read."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        self.rows: list[Any] = []
        for name in ("fetch", "fetchrow", "fetchval", "execute"):
            monkeypatch.setattr(pg, name, self._recorder(name))

    def _recorder(self, name: str) -> Any:
        async def call(sql: str, *args: Any) -> Any:
            self.sent.append((sql, args))
            if name == "fetch":
                return self.rows
            if name == "execute":
                return "OK"
            return self.rows[0] if self.rows else None

        return call


# ---------------------------------------------------------------- the table and its rows


def test_the_table_leads_its_keys_with_org_and_keeps_the_claim_walk_on_seq() -> None:
    ddl = MIGRATION.read_text()
    assert "PRIMARY KEY (org, seq)" in ddl
    assert re.search(r"CREATE INDEX IF NOT EXISTS outbox_seq\s+ON loom.task_outbox \(seq\)", ddl)
    assert "lease_until timestamptz," in ddl and "lease_until timestamptz NOT" not in ddl
    # A parked row always keeps the time its last send started by.
    assert "CHECK (lease_until <> 'infinity' OR fenced_until IS NOT NULL)" in ddl
    for index in ("(org, inbox, seq)", "(org, from_subject, seq)", "(org, task_id, seq)"):
        assert index in ddl
    # The backlog counts the parked rows by this index, which a claim leaves out.
    assert re.search(r"\(seq\)\s+WHERE fenced_until IS NOT NULL;", ddl)


def test_an_event_round_trips_whole_with_the_defaults_task_events_fills() -> None:
    event = _event(7, note="a\x00b \U0001f600", reason="r\ud800")
    text = pg_task_outbox.encode(event)
    assert text.isascii() and "\x00" not in text  # Postgres stores it
    row = pg_task_outbox.decode(text)
    assert row["note"] == "a\x00b \U0001f600"  # a NUL is ClickHouse's to keep
    assert row["reason"] == "r?"  # a lone surrogate encodes in no insert
    assert row["ts"] == TS and row["task_id"] == str(uuid.UUID(int=7))
    assert (row["user_id"], row["session_id"], row["source_class"]) == ("-", "-", "")
    for column in set(event) - {"note", "reason", "task_id"}:
        assert row[column] == event[column], column  # type: ignore[literal-required]


def test_an_events_line_reaches_task_events_whole() -> None:
    """A kept line's event keeps its holder through the outbox, so the watch stream and a
    notice read it as kept; an event without a line takes the defaults, so the rows of one
    send carry the same columns."""
    lined = {**_event(7), "item_set_id": 2**63 + 5, "kept_person": "x@example.com"}
    row = pg_task_outbox.decode(pg_task_outbox.encode(lined))  # type: ignore[arg-type]
    assert (row["item_set_id"], row["kept_person"]) == (2**63 + 5, "x@example.com")
    plain = pg_task_outbox.decode(pg_task_outbox.encode(_event(8)))
    assert (plain["item_set_id"], plain["kept_person"]) == (0, "")
    assert set(plain) == set(row)


def test_an_event_reads_with_the_milliseconds_task_events_keeps() -> None:
    stamped = TS.replace(microsecond=678901)  # a seq's microseconds
    row = pg_task_outbox.decode(pg_task_outbox.encode(_event(7, ts=stamped)))
    assert row["ts"] == TS


async def test_the_events_are_inserted_in_the_writers_transaction() -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []

    class _Conn:
        async def execute(self, sql: str, *args: Any) -> None:
            sent.append((sql, args))

    events = [_event(1), _event(2, inbox="other")]
    await pg_task_outbox.insert(_Conn(), events)  # type: ignore[arg-type]
    await pg_task_outbox.insert(_Conn(), [])
    [(sql, args)] = sent
    assert sql.startswith("INSERT INTO loom.task_outbox") and "unnest(" in sql
    assert args[1] == [1, 2] and args[3] == ["work", "other"]
    assert [pg_task_outbox.decode(t)["seq"] for t in args[6]] == [1, 2]


# ---------------------------------------------------------------- the store's statements


async def test_a_claim_takes_rows_no_earlier_send_can_land_past_its_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _Pg(monkeypatch)
    monkeypatch.setattr(pg, "insert_bound_s", lambda: 80.0)
    fake.rows = [
        {
            "org": org,
            "seq": seq,
            "inbox": "work",
            "task_id": uuid.UUID(int=seq),
            "lease_until": LEASE_END,
            "row": pg_task_outbox.encode(_event(seq, org=org)),
        }
        for org, seq in (("b", 9), ("a", 3), ("c", 5))
    ]
    claims = await pg_task_outbox.claim(["gone"], limit=5000, lease_s=30, after=2)
    assert [(c.org, c.seq) for c in claims] == [("a", 3), ("c", 5), ("b", 9)]
    [(sql, args)] = fake.sent
    assert "t.seq > $4" in sql and "ORDER BY t.seq LIMIT $2 FOR UPDATE SKIP LOCKED" in sql
    # test_task_outbox_model's claimable rule: never claimed, or the lease or a retried
    # row's fence ended the insert bound ago; a parked row's lease is 'infinity'.
    assert (
        "COALESCE(GREATEST(t.lease_until, t.fenced_until), '-infinity') "
        "<= now() - make_interval(secs => $5)"
    ) in sql
    assert org_registry.pg_refused_sql("t.org", 1) in sql
    assert args == (["gone"], 5000, 30.0, 2, 80.0)


async def test_a_delete_and_a_refusal_match_the_claims_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _Pg(monkeypatch)
    await pg_task_outbox.delete_sent([_claimed(1), _claimed(2)])
    await pg_task_outbox.delete_sent([])
    fake.rows = [True]
    parked = await pg_task_outbox.count_refusal(
        _claimed(3), server_error("Cannot parse input", code=27), max_attempts=10
    )
    assert parked
    (delete, delete_args), (refusal, refusal_args) = fake.sent
    assert "o.lease_until = d.lease_until" in delete
    assert delete_args == ([ORG, ORG], [1, 2], [LEASE_END, LEASE_END])
    assert "AND lease_until = $3" in refusal and "'infinity'" in refusal
    assert "attempts + 1 >= $5" in refusal
    # Parking keeps when its send started by: before now and by the lease's end.
    assert "fenced_until = CASE WHEN attempts + 1 >= $5 THEN LEAST(lease_until, now())" in refusal
    assert refusal_args[:3] == (ORG, 3, LEASE_END) and refusal_args[4] == 10
    assert "27" in refusal_args[3] and "parse" not in refusal_args[3]


async def test_a_page_end_is_the_scopes_oldest_unsent_or_the_lag_behind_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _Pg(monkeypatch)
    now_us = 1_900_000_000_000_000
    lag_us = LAG_SECONDS * 1_000_000
    fake.rows = [{"oldest": None, "now_us": now_us}]
    assert await pg_task_outbox.page_end(
        ORG, inbox="work", from_subject=None, since=5, lag_s=LAG_SECONDS
    ) == PageEnd(now_us - lag_us + 1, unsent=False)
    fake.rows = [{"oldest": 40, "now_us": now_us}]
    assert await pg_task_outbox.page_end(
        ORG, inbox="work", from_subject="alice", since=5, lag_s=LAG_SECONDS
    ) == PageEnd(40, unsent=True)
    # An unsent event past the lag's end stops no page before the lag does.
    fake.rows = [{"oldest": now_us, "now_us": now_us}]
    assert await pg_task_outbox.page_end(
        ORG, inbox="work", from_subject=None, since=5, lag_s=LAG_SECONDS
    ) == PageEnd(now_us - lag_us + 1, unsent=False)
    (one, one_args), (both, both_args), _ = fake.sent
    assert one.count("SELECT seq FROM loom.task_outbox") == 1 and "inbox = $3" in one
    assert both.count("SELECT seq FROM loom.task_outbox") == 2 and "from_subject = $4" in both
    # Each probe starts past the cursor and passes over a parked row.
    assert both.count("seq > $2") == 2
    assert both.count("lease_until IS DISTINCT FROM 'infinity'") == 2
    assert "statement_timestamp()" in both
    assert one_args == (ORG, 5, "work") and both_args == (ORG, 5, "work", "alice")


async def test_a_page_end_past_bigints_range_probes_at_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _Pg(monkeypatch)
    fake.rows = [{"oldest": None, "now_us": 1_900_000_000_000_000}]
    await pg_task_outbox.page_end(ORG, inbox="work", from_subject=None, since=2**64, lag_s=2)
    [(_, args)] = fake.sent
    assert args == (ORG, 2**63 - 1, "work")


async def test_a_page_end_needs_a_scope_and_one_postgres_cannot_store_holds_no_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _Pg(monkeypatch)
    with pytest.raises(ValueError):
        await pg_task_outbox.page_end(ORG, inbox=None, from_subject=None, since=0, lag_s=2)
    end = await pg_task_outbox.page_end(ORG, inbox="a\x00", from_subject=None, since=0, lag_s=2)
    assert end is None and not fake.sent


async def test_history_reads_the_tasks_unsent_events(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Pg(monkeypatch)
    fake.rows = [{"row": pg_task_outbox.encode(_event(4))}]
    assert await pg_task_outbox.history(ORG, "not-a-uuid", limit=5) == []
    [row] = await pg_task_outbox.history(ORG, str(uuid.UUID(int=4)), limit=5)
    assert row["seq"] == 4
    [(sql, args)] = fake.sent
    assert "org = $1 AND task_id = $2 AND seq > $3 ORDER BY seq LIMIT $4" in sql
    assert args == (ORG, str(uuid.UUID(int=4)), 0, 5)
    # A later page binds its since as given: dropping it would repeat the unsent events
    # at or before since_seq.
    await pg_task_outbox.history(ORG, str(uuid.UUID(int=4)), since=7, limit=5)
    assert fake.sent[-1][1] == (ORG, str(uuid.UUID(int=4)), 7, 5)


async def test_the_backlog_counts_waiting_and_parked_and_ages_the_oldest_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _Pg(monkeypatch)
    fake.rows = [{"pending": 6, "parked": 1, "oldest": 12.5}]
    reading = await pg_task_outbox.backlog(5, ["held"])
    assert (reading.pending, reading.parked, reading.oldest_age_s, reading.capped) == (
        5,
        1,
        12.5,
        True,
    )
    [(sql, args)] = fake.sent
    assert sql.count("lease_until IS DISTINCT FROM 'infinity'") == 2 and args == (6, ["held"])
    # The parked count reads the fenced rows' index alone.
    assert "fenced_until IS NOT NULL AND lease_until = 'infinity'" in sql
    # The oldest leaves out what no claim takes: a suspended, deleting or deleted org's,
    # by an ordered walk of outbox_seq.
    assert f"{org_registry.pg_refused_sql('t.org', 2)} ORDER BY t.seq LIMIT 1" in sql


# ---------------------------------------------------------------- the send worker


class _CH:
    """ClickHouse's inserts: each one recorded with its lease, refusing the rows whose
    seq is in `refuse` and raising `down` while it is set."""

    def __init__(self) -> None:
        self.inserts: list[tuple[list[int], dict[str, Any], bool]] = []
        self.rows: list[dict[str, Any]] = []
        self.refuse: set[int] = set()
        self.down: BaseException | None = None
        self.hangs = False

    async def insert(self, table: str, rows: list[dict[str, Any]], *, settings: Any) -> None:
        assert table == "loom.task_events"
        seqs = [int(r["seq"]) for r in rows]
        self.inserts.append((seqs, settings, rmt_carry.sent_under_lease()))
        self.rows += rows
        if self.hangs:
            await asyncio.Event().wait()
        if self.down is not None:
            raise self.down
        if self.refuse & set(seqs):
            raise server_error("Cannot parse input", code=27)


class _Outbox:
    """pg_task_outbox's statements over an in-memory table: seq -> org of the rows a claim
    may take."""

    def __init__(self, rows: dict[int, str]) -> None:
        self.rows = rows
        self.claims: list[tuple[list[str], int]] = []
        self.reads: list[list[str]] = []
        self.deleted: list[int] = []
        self.refusals: list[int] = []
        self.parks: set[int] = set()

    async def claim(
        self, refused: list[str], *, limit: int, lease_s: float, after: int
    ) -> list[Claimed]:
        self.claims.append((list(refused), after))
        seqs = sorted(s for s, org in self.rows.items() if s > after and org not in refused)
        return [_claimed(s, self.rows.pop(s)) for s in seqs[:limit]]

    async def delete_sent(self, claims: list[Claimed]) -> None:
        self.deleted += [c.seq for c in claims]

    async def count_refusal(self, c: Claimed, error: BaseException, *, max_attempts: int) -> bool:
        self.refusals.append(c.seq)
        return c.seq in self.parks

    async def backlog(self, cap: int, refused: list[str]) -> pg_pipeline.Backlog:
        self.reads.append(list(refused))
        return pg_pipeline.Backlog(len(self.rows), 0, None)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> _Outbox:
        for name in ("claim", "delete_sent", "count_refusal", "backlog"):
            monkeypatch.setattr(pg_task_outbox, name, getattr(self, name))
        return self


@pytest.fixture
def walk(monkeypatch: pytest.MonkeyPatch) -> task_event_send._Walk:
    """The worker's walk, fresh; a test moves its times to the moment a lease passed."""
    w = task_event_send._Walk()
    monkeypatch.setattr(task_event_send, "_walk", w)
    monkeypatch.setattr(pg, "insert_bound_s", lambda: 80.0)
    return w


def _refusing(monkeypatch: pytest.MonkeyPatch, refused: list[str] | None) -> None:
    async def work_refused() -> list[str] | None:
        return refused

    monkeypatch.setattr(org_registry, "work_refused", work_refused)


async def test_a_round_sends_every_orgs_rows_in_one_insert_under_the_claims_lease(
    monkeypatch: pytest.MonkeyPatch, walk: task_event_send._Walk
) -> None:
    outbox = _Outbox({1: "a", 2: "b", 3: "c", 4: "gone"}).install(monkeypatch)
    _refusing(monkeypatch, ["gone"])
    ch = _CH()
    result = task_event_send.SendResult()
    await task_event_send.send_once(result, ch=ch)
    [(seqs, settings, leased)] = ch.inserts
    assert seqs == [1, 2, 3] and leased
    assert settings["insert_deduplication_token"].startswith("task.events:")
    assert outbox.claims[0] == (["gone"], 0)
    assert outbox.deleted == [1, 2, 3] and outbox.rows == {4: "gone"}
    assert (result.claimed, result.sent, result.refused, result.left) == (3, 3, 0, 0)


async def test_a_kept_lines_event_is_sent_with_its_holder_and_served_as_kept(
    monkeypatch: pytest.MonkeyPatch, walk: task_event_send._Walk
) -> None:
    """The send carries a kept line's event into loom.task_events whole, so the watch
    stream serves a reader other than its holder the placeholder, and a notice no text."""
    lined = {**_event(1, note=NOTE, reason=NOTE), "item_set_id": 5, "kept_person": HOLDER}
    row = pg_task_outbox.decode(pg_task_outbox.encode(lined))
    claims = [Claimed(ORG, 1, "work", str(uuid.UUID(int=1)), LEASE_END, row)]
    outbox = _Outbox({}).install(monkeypatch)

    async def claim(refused: list[str], *, limit: int, lease_s: float, after: int) -> Any:
        return [claims.pop()] if claims else []

    monkeypatch.setattr(pg_task_outbox, "claim", claim)
    _refusing(monkeypatch, [])
    ch = _CH()
    await task_event_send.send_once(task_event_send.SendResult(), ch=ch)
    [sent] = ch.rows
    assert (sent["item_set_id"], sent["kept_person"]) == (5, HOLDER) and outbox.deleted == [1]
    for holds, text in ((True, NOTE), (False, KEPT_PRIVATE_TEXT)):
        monkeypatch.setattr(labels, "holds_line", lambda kept, holds=holds: holds)
        frame = json.loads(watch_routes.frame_event(sent).split("data: ", 1)[1])  # type: ignore[arg-type]
        assert (frame["note"], frame["reason"]) == (text, text)
    notice = webhook_deliver.notice_body(ORG, "work", 0, [sent])  # type: ignore[list-item]
    assert NOTE.encode() not in notice and KEPT_PRIVATE_TEXT.encode() not in notice


async def test_a_claim_is_leased_for_the_lease_setting(
    monkeypatch: pytest.MonkeyPatch, walk: task_event_send._Walk
) -> None:
    """Fails when a round's claim is not leased for `task_event_send_lease_seconds`."""
    outbox = _Outbox({1: ORG}).install(monkeypatch)
    leases: list[float] = []

    async def claim(refused: list[str], *, limit: int, lease_s: float, after: int) -> Any:
        leases.append(lease_s)
        return await outbox.claim(refused, limit=limit, lease_s=lease_s, after=after)

    monkeypatch.setattr(pg_task_outbox, "claim", claim)
    monkeypatch.setattr(task_event_send.settings, "task_event_send_lease_seconds", 45)
    _refusing(monkeypatch, [])
    await task_event_send.send_once(task_event_send.SendResult(), ch=_CH())
    assert leases and set(leases) == {45.0}


def test_the_sender_runs_at_its_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the worker's row does not read `task_event_send_interval_seconds`."""
    from server.workers.registry import worker_spec

    monkeypatch.setattr(task_event_send.settings, "task_event_send_interval_seconds", 7)
    assert worker_spec("task_event_send").interval_seconds == 7


async def test_a_round_leaves_the_rows_of_an_org_suspended_since_its_claim(
    monkeypatch: pytest.MonkeyPatch, walk: task_event_send._Walk
) -> None:
    outbox = _Outbox({1: "a", 2: "b"}).install(monkeypatch)
    _refusing(monkeypatch, [])
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org != "b")
    ch = _CH()
    result = task_event_send.SendResult()
    await task_event_send.send_once(result, ch=ch)
    assert [seqs for seqs, _, _ in ch.inserts] == [[1]]
    assert outbox.deleted == [1] and result.left == 1


async def test_a_shut_cell_gate_claims_nothing(
    monkeypatch: pytest.MonkeyPatch, walk: task_event_send._Walk
) -> None:
    outbox = _Outbox({1: "a"}).install(monkeypatch)
    _refusing(monkeypatch, None)
    await task_event_send.send_once(task_event_send.SendResult(), ch=_CH())
    assert outbox.claims == [] and outbox.reads == [[]]  # the backlog is still read


async def test_a_refusal_is_narrowed_to_its_row_and_parks_it_at_the_limit(
    monkeypatch: pytest.MonkeyPatch, walk: task_event_send._Walk, caplog: pytest.LogCaptureFixture
) -> None:
    outbox = _Outbox({s: ORG for s in range(1, 6)}).install(monkeypatch)
    outbox.parks = {4}
    _refusing(monkeypatch, [])
    ch = _CH()
    ch.refuse = {2, 4}
    result = task_event_send.SendResult()
    await task_event_send.send_once(result, ch=ch)
    sent = [seqs for seqs, _, _ in ch.inserts]
    assert sent[0] == [1, 2, 3, 4, 5] and [2] in sent and [4] in sent
    assert all(leased for _, _, leased in ch.inserts)
    assert sorted(outbox.deleted) == [1, 3, 5]
    assert sorted(outbox.refusals) == [2, 4]
    assert (result.sent, result.refused, result.parked) == (3, 2, 1)
    assert "parked, and a cursor may pass it" in caplog.text and "seq=4" in caplog.text


async def test_a_send_clickhouse_did_not_answer_ends_the_pass_and_holds_off_the_next_claim(
    monkeypatch: pytest.MonkeyPatch, walk: task_event_send._Walk
) -> None:
    outbox = _Outbox({1: ORG, 2: ORG}).install(monkeypatch)
    _refusing(monkeypatch, [])
    ch = _CH()
    ch.down = TimeoutError()
    before = time.monotonic()
    with pytest.raises(TimeoutError):
        await task_event_send.send_once(task_event_send.SendResult(), ch=ch)
    assert len(ch.inserts) == 1 and outbox.deleted == [] and outbox.refusals == []
    # The rows stay leased: no claim until a lease and the insert bound have passed.
    assert walk.resume_at >= before + 30 + 80
    outbox.rows[3] = ORG
    await task_event_send.send_once(task_event_send.SendResult(), ch=ch)
    assert len(outbox.claims) == 1
    walk.resume_at = time.monotonic()
    ch.down = None
    await task_event_send.send_once(task_event_send.SendResult(), ch=ch)
    assert len(outbox.claims) == 2 and outbox.claims[1][1] == 0 and outbox.deleted == [3]


async def test_a_send_the_pass_deadline_cuts_off_holds_off_the_next_claim(
    monkeypatch: pytest.MonkeyPatch, walk: task_event_send._Walk
) -> None:
    outbox = _Outbox({1: ORG, 2: ORG}).install(monkeypatch)
    _refusing(monkeypatch, [])
    ch = _CH()
    ch.hangs = True  # accepts the insert and never answers
    before = time.monotonic()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):  # the supervisor's pass deadline
            await task_event_send.send_once(task_event_send.SendResult(), ch=ch)
    assert walk.resume_at >= before + 30 + 80
    outbox.rows[3] = ORG
    await task_event_send.send_once(task_event_send.SendResult(), ch=ch)
    assert len(outbox.claims) == 1 and len(ch.inserts) == 1


async def test_a_lease_that_ends_before_the_send_refuses_no_row(
    monkeypatch: pytest.MonkeyPatch, walk: task_event_send._Walk
) -> None:
    outbox = _Outbox({1: ORG}).install(monkeypatch)
    _refusing(monkeypatch, [])
    # The claim's statement outlasted its lease.
    monkeypatch.setattr(pg_lease, "lease_deadline", lambda lease_s, started: started)
    ch = _CH()
    with pytest.raises(pg_lease.PublicationPending):
        await task_event_send.send_once(task_event_send.SendResult(), ch=ch)
    assert ch.inserts == [] and outbox.refusals == [] and outbox.deleted == []


async def test_the_claim_walks_from_below_its_last_seq_and_from_the_head_once_a_lease(
    monkeypatch: pytest.MonkeyPatch, walk: task_event_send._Walk
) -> None:
    lag_us = LAG_SECONDS * 1_000_000
    first = 10 * lag_us
    outbox = _Outbox({first: ORG}).install(monkeypatch)
    _refusing(monkeypatch, [])
    ch = _CH()
    await task_event_send.send_once(task_event_send.SendResult(), ch=ch)
    assert walk.rescan_at > time.monotonic() + 29  # a lease from the first claim
    await task_event_send.send_once(task_event_send.SendResult(), ch=ch)
    walk.rescan_at = time.monotonic()
    await task_event_send.send_once(task_event_send.SendResult(), ch=ch)
    assert [after for _, after in outbox.claims] == [0, first - lag_us, 0]


async def test_the_backlog_is_read_once_a_lease_without_the_refused_orgs_and_sends_on(
    monkeypatch: pytest.MonkeyPatch, walk: task_event_send._Walk
) -> None:
    outbox = _Outbox({}).install(monkeypatch)
    _refusing(monkeypatch, ["held"])
    reads: list[list[str]] = []

    async def backlog(cap: int, refused: list[str]) -> Any:
        reads.append(refused)
        raise pg.PostgresUnavailableError("down")

    monkeypatch.setattr(pg_task_outbox, "backlog", backlog)
    await task_event_send.send_once(task_event_send.SendResult(), ch=_CH())
    assert walk.read_at > time.monotonic() + 29
    await task_event_send.send_once(task_event_send.SendResult(), ch=_CH())
    walk.read_at = time.monotonic()
    await task_event_send.send_once(task_event_send.SendResult(), ch=_CH())
    assert reads == [["held"], ["held"]] and len(outbox.claims) == 3


# ---------------------------------------------------------------- the reads


async def _all(rows: list[Any]) -> list[Any]:
    return rows


# The ClickHouse server's clock of the cursor reads below, in seq's microseconds.
CH_NOW_US = 1_900_000_000_000_000


def _bound(lag_s: int) -> int:
    """The bound a cursor read reads to: the server's clock less the lag."""
    return CH_NOW_US - lag_s * 1_000_000


def _clock_route(ch: RecordingCH) -> None:
    ch.on("now64(6)", lambda sql, params: [{"v": CH_NOW_US}])


def _page_route(ch: RecordingCH, rows: list[dict[str, Any]]) -> None:
    _clock_route(ch)
    ch.on(
        "FROM loom.task_events",
        lambda sql, params: [r for r in rows if r["seq"] > params.get("since", 0)][
            : params["limit"]
        ],
    )


async def test_a_cursor_page_stops_before_its_bound_read_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    ch = RecordingCH()
    order: list[str] = []
    rows = [_event(3), _event(3), _event(4)]  # seq 3 sent twice

    def serve_page(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order.append("page")
        return [r for r in rows if r["seq"] > params["since"]]

    ch.on("FROM loom.task_events", serve_page)
    _clock_route(ch)
    end = [PageEnd(9, unsent=True)]

    async def page_end(org: str, **kw: Any) -> PageEnd:
        order.append("bound")
        assert kw == {"inbox": "work", "from_subject": None, "since": 2, "lag_s": 2}
        return end[0]

    monkeypatch.setattr(pg_task_outbox, "page_end", page_end)

    async def read(keep: Any = _all) -> Any:
        return await repo.events_since(
            ORG, since_seq=2, lag_s=2, warning_scope=None, inbox="work", limit=10, keep=keep, ch=ch
        )

    # Stopped before an unsent event: the read answers its last event, not that one's seq.
    # It passed the second copy of 3.
    page = await read()
    assert [r["seq"] for r in page.events] == [3, 4] and page[1:] == (4, 4, False, True)
    assert order == ["bound", "page"]
    [stopped] = ch.statements("FROM loom.task_events")
    assert "seq < {end:UInt64}" in stopped.sql and stopped.params["end"] == 9

    # An event its reader is not served before the unsent one: the server goes on past
    # it, the reader is answered the last event it is served.
    async def not_4(rows: list[Any]) -> list[Any]:
        return [r for r in rows if r["seq"] != 4]

    page = await read(not_4)
    assert [r["seq"] for r in page.events] == [3] and page[1:] == (4, 3, False, True)
    # The lag behind Postgres's clock is a bound as the server's clock is: the read
    # answers it.
    end[0] = PageEnd(9, unsent=False)
    page = await read()
    assert [r["seq"] for r in page.events] == [3, 4] and page[1:] == (8, 8, False, True)
    bounded = ch.statements("FROM loom.task_events")[-1]
    assert "{end:UInt64}" not in bounded.sql and bounded.params["upto"] == 8
    # An unsent event past the server's bound stops nothing before it.
    end[0] = PageEnd(_bound(2) + 1, unsent=True)
    page = await read()
    assert page[1:] == (_bound(2), _bound(2), False, True)
    assert "{end:UInt64}" not in ch.statements("FROM loom.task_events")[-1].sql


async def test_a_webhook_notice_stopped_before_an_unsent_event_tells_the_last_one_it_carries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres a read stops before the scope's oldest unsent event. Past an event no
    notice carries, the next notice's `since_seq` is the last event this one carried and
    the read goes on past the dropped one: its seq would tell the receiver it happened."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    ch = RecordingCH()
    _page_route(ch, [_event(3), _event(4, item_set_id=7)])
    monkeypatch.setattr(repo, "_default_client", lambda: ch)
    monkeypatch.setattr(pg_task_outbox, "page_end", AsyncMock(return_value=PageEnd(9, True)))

    async def unlabelled(org: str, rows: list[Any]) -> list[Any]:
        return [r for r in rows if not r.get("item_set_id")]

    monkeypatch.setattr(per_item, "unlabelled", unlabelled)
    stored: list[dict[str, Any]] = []

    async def insert_webhook_cursor(row: dict[str, Any]) -> None:
        stored.append(row)

    monkeypatch.setattr(repo, "insert_webhook_cursor", insert_webhook_cursor)
    sent: list[bytes] = []

    async def post(transport: Any, url: str, headers: Any, body: bytes, **kw: Any) -> Any:
        sent.append(body)
        return webhook_deliver.webhooks.Delivery(204)

    monkeypatch.setattr(webhook_deliver.webhooks, "post", post)
    ref = "LOOM_WEBHOOK_SECRET_ACME__WORK"
    inbox = {"org": ORG, "inbox": "work", "webhook_url": "https://x.invalid/h"}
    done = await webhook_deliver._deliver_inbox(
        None,
        {**inbox, "owner_namespace": "team", "webhook_secret_ref": ref},  # type: ignore[arg-type]
        None,
        now=TS,
        env={ref: "k" * 32},
        may_read_on=lambda: False,
    )
    assert done == "delivered"
    assert [e["seq"] for e in json.loads(sent[0])["events"]] == [3]
    assert [(c["last_seq"], c["read_seq"]) for c in stored] == [(3, 4)]


async def test_a_cursor_names_a_scope_under_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    ch = RecordingCH()
    _clock_route(ch)
    with pytest.raises(ValueError):
        await repo.events_since(ORG, since_seq=0, lag_s=2, warning_scope=None, keep=_all, ch=ch)


async def test_clickhouse_only_reads_send_nothing_to_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def refused(*args: Any, **kw: Any) -> Any:
        raise AssertionError("a ClickHouse-only read reached the outbox")

    monkeypatch.setattr(pg_task_outbox, "page_end", refused)
    monkeypatch.setattr(pg_task_outbox, "history", refused)
    ch = RecordingCH()
    rows = [_event(3), _event(3)]
    _page_route(ch, rows)
    page = await repo.events_since(
        ORG, since_seq=0, lag_s=2, warning_scope=None, inbox="work", limit=10, keep=_all, ch=ch
    )
    assert [r["seq"] for r in page.events] == [3, 3]  # as before: no dedup, no bound
    assert "{end:UInt64}" not in ch.statements("FROM loom.task_events")[0].sql
    history = await repo.task_history(ORG, str(uuid.UUID(int=3)), inbox="work", keep=_all, ch=ch)
    assert [r["seq"] for r in history] == [3, 3]


async def test_a_page_whose_events_its_reader_is_not_served_reads_past_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = RecordingCH()
    _page_route(ch, [_event(3), _event(4), _event(5), _event(6)])

    async def odd(rows: list[Any]) -> list[Any]:
        return [r for r in rows if r["seq"] % 2]

    async def none(rows: list[Any]) -> list[Any]:
        return []

    # Every event dropped: nothing served, and the read answers the bound it read to,
    # which tells nothing of them; its second page reads `EVENT_PAGE_ROWS` rows.
    page = await repo.events_since(
        ORG, since_seq=2, lag_s=2, warning_scope=None, limit=2, keep=none, ch=ch
    )
    assert page == ([], _bound(2), _bound(2), False, True)
    limits = [c.params["limit"] for c in ch.statements("FROM loom.task_events")]
    assert limits == [2, repo.EVENT_PAGE_ROWS]
    # A page cut at its limit reads to its last event served, not to the last one read.
    page = await repo.events_since(
        ORG, since_seq=2, lag_s=2, warning_scope=None, limit=1, keep=odd, ch=ch
    )
    assert [r["seq"] for r in page.events] == [3] and page[1:] == (3, 3, True, False)
    page = await repo.events_since(
        ORG, since_seq=3, lag_s=2, warning_scope=None, limit=2, keep=odd, ch=ch
    )
    assert [r["seq"] for r in page.events] == [5]
    assert page[1:] == (_bound(2), _bound(2), False, True)


async def test_a_read_its_reader_is_served_nothing_of_stops_after_its_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader refused a long run of events reads a bounded number of pages per call: the
    server's cursor moves to the last event read, and the next read goes on from there,
    while the read answers no position, which would be the seq of an event it drops."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(repo, "EVENT_PAGE_ROWS", 2)
    ch = RecordingCH()
    _page_route(ch, [_event(seq) for seq in range(3, 30)])

    async def none(rows: list[Any]) -> list[Any]:
        return []

    page = await repo.events_since(
        ORG, since_seq=2, lag_s=2, warning_scope=None, limit=2, keep=none, ch=ch
    )
    assert page == ([], 2 + 2 * repo.EVENT_PAGES_MAX, 0, True, True)
    assert len(ch.statements("FROM loom.task_events")) == repo.EVENT_PAGES_MAX


async def test_updates_read_on_past_pages_their_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More than `EVENT_PAGES_MAX` pages of events the caller is not served sit before one
    it is: the long poll reads on at once and serves it, with no wait for a wake. Each
    cursor read checks the items' lists with an item memo of its own."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(repo, "EVENT_PAGE_ROWS", 2)
    ch = RecordingCH()
    _page_route(ch, [_event(seq) for seq in range(3, 40)])
    monkeypatch.setattr(repo, "_default_client", lambda: ch)
    inbox = {"org": ORG, "inbox": "work", "owner_namespace": "team"}
    monkeypatch.setattr(repo, "fetch_inbox_row", AsyncMock(return_value=inbox))
    monkeypatch.setattr(common, "_in_scope", AsyncMock(return_value=True))
    memos: list[Any] = []

    async def last_only(org: str, rows: list[Any]) -> list[Any]:
        memos.append(namespace_labels.items_memo.get())
        return [r for r in rows if r["seq"] == 39]

    async def wait(key: str, seconds: float) -> float:
        raise AssertionError("an event is ready: the poll never waits")

    monkeypatch.setattr(per_item, "events_served", last_only)
    monkeypatch.setattr(task_wakeups, "wait", wait)
    first = (object(), namespace_labels.ItemMemo())
    bound = namespace_labels.items_memo.set(first)
    try:
        out = await reads.handle_task_updates(
            TaskUpdatesInput(org=ORG, namespace="team", inbox="work", limit=2, wait_seconds=30)
        )
    finally:
        namespace_labels.items_memo.reset(bound)
    assert [e.seq for e in out.events] == [39] and out.next_seq == _bound(LAG_SECONDS)
    assert len(ch.statements("FROM loom.task_events")) > repo.EVENT_PAGES_MAX
    # The pages of one cursor read share a memo; the next read starts its own.
    one_read = [m[1] for m in memos[: repo.EVENT_PAGES_MAX]]
    assert one_read[0] is not first[1] and all(m is one_read[0] for m in one_read)
    assert memos[repo.EVENT_PAGES_MAX][1] is not one_read[0]
    assert all(m[0] is first[0] for m in memos)


async def test_history_serves_an_unsent_event_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    task = str(uuid.UUID(int=1))
    order: list[str] = []

    async def history(org: str, task_id: str, *, since: int, limit: int) -> list[Any]:
        order.append("outbox")
        return [_event(5, task_id=task), _event(7, task_id=task)]

    monkeypatch.setattr(pg_task_outbox, "history", history)
    ch = RecordingCH()

    def landed(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order.append("clickhouse")
        return [_event(2, task_id=task, event="created"), _event(5, task_id=task)]

    ch.on("FROM loom.task_events", landed)
    got = await repo.task_history(ORG, task, inbox="work", limit=3, keep=_all, ch=ch)
    assert [r["seq"] for r in got] == [2, 5, 7]
    assert order == ["outbox", "clickhouse"]  # one deleted after the first read landed


async def test_history_merges_up_to_where_a_full_read_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ClickHouse read that filled its limit with two copies of one event says nothing of
    the events after it: an unsent later event joins the page once ClickHouse's read has
    reached it, so a page read on from the last seq skips no event."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    task = str(uuid.UUID(int=1))
    stored = [_event(3, task_id=task), _event(3, task_id=task), _event(5, task_id=task)]
    unsent = [_event(7, task_id=task)]

    async def history(org: str, task_id: str, *, since: int, limit: int) -> list[Any]:
        return [r for r in unsent if r["seq"] > since][:limit]

    def landed(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [r for r in stored if r["seq"] > params["since"]][: params["limit"]]

    monkeypatch.setattr(pg_task_outbox, "history", history)
    ch = RecordingCH()
    ch.on("FROM loom.task_events", landed)
    first = await repo.task_history(ORG, task, inbox="work", limit=2, keep=_all, ch=ch)
    assert [r["seq"] for r in first] == [3, 5]
    assert [s.params["since"] for s in ch.statements("FROM loom.task_events")] == [0, 3]
    rest = await repo.task_history(
        ORG, task, inbox="work", since_seq=first[-1]["seq"], limit=2, keep=_all, ch=ch
    )
    assert [r["seq"] for r in rest] == [7]


# ---------------------------------------------------------------- the erasure step


class _ErasureConn:
    """An outbox of `free` rows nobody can send and of rows a send may still land
    (`held`: the seconds left on each lease or fence); a wait lets `freed` of the held ones
    go. `late` rows commit after the first delete read, with no send."""

    def __init__(self, free: int, held: list[float], freed: int = 0, late: int = 0) -> None:
        self.free, self.held, self.freed, self.late = free, held, freed, late

    async def execute(self, sql: str, *args: Any) -> str:
        return "SET"

    async def fetchval(self, sql: str, *args: Any) -> Any:
        assert sql == steps_pg._DELETE_UNSENT and args == (ORG, ["team"], 80.0)
        gone, self.free = self.free, 0
        return gone

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        assert sql == steps_pg._LEFT and args == (ORG, ["team"])
        self.free, self.late = self.free + self.late, 0
        return {"n": self.free + len(self.held), "left_s": max(self.held, default=None)}

    def waited(self) -> None:
        self.free += self.freed
        self.held = self.held[self.freed :]


async def _erase(monkeypatch: pytest.MonkeyPatch, conn: _ErasureConn) -> tuple[Any, list[str]]:
    """The step's answer, or what it raised, and what it did in order."""
    order: list[str] = []

    @asynccontextmanager
    async def transaction() -> AsyncIterator[_ErasureConn]:
        yield conn
        order.append("commit")

    async def wait_out(left: list[float]) -> None:
        order.append(f"wait {left}")
        conn.waited()

    async def mark(c: Any, org: str) -> None:
        order.append("mark")

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "wait_out", wait_out)
    monkeypatch.setattr(pg, "insert_bound_s", lambda: 80.0)
    monkeypatch.setattr(steps_pg, "_mark_step", mark)
    try:
        return await steps_pg.delete_pg_task_outbox_by_namespace(ORG, ["team", "a\x00"]), order
    except RuntimeError as e:
        return e, order


def test_the_erasure_step_waits_for_a_parked_rows_send_and_never_for_infinity() -> None:
    # A parked row's lease is 'infinity': its fence is what a send of it started before.
    sends_until = "GREATEST(NULLIF(lease_until, 'infinity'), fenced_until)"
    assert f"COALESCE({sends_until}, '-infinity') <= now()" in steps_pg._DELETE_UNSENT
    assert f"max({sends_until}) - now()" in steps_pg._LEFT
    assert "lease_until = 'infinity'" not in steps_pg._DELETE_UNSENT


async def test_the_erasure_step_deletes_rows_nobody_can_send_and_marks_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removed, order = await _erase(monkeypatch, _ErasureConn(4, []))
    assert removed == 4 and order == ["mark", "commit"]


async def test_the_erasure_step_marks_itself_only_once_no_row_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removed, order = await _erase(monkeypatch, _ErasureConn(1, [], late=1))
    assert removed == 2 and order == ["commit", "wait []", "mark", "commit"]


async def test_the_erasure_step_waits_out_a_held_row_and_deletes_it_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removed, order = await _erase(monkeypatch, _ErasureConn(2, [12.5], freed=1))
    assert removed == 3
    # Nothing is kept across the wait: a step cut off there deletes and waits again.
    assert order == ["commit", "wait [12.5]", "mark", "commit"]


async def test_the_erasure_step_fails_for_the_saga_to_retry_while_a_pass_keeps_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, order = await _erase(monkeypatch, _ErasureConn(0, [5.0]))
    assert isinstance(result, RuntimeError)
    assert order.count("wait [5.0]") == pg.UNSENT_WAITS and "mark" not in order


async def test_the_erasure_step_sends_nothing_for_a_scope_postgres_cannot_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @asynccontextmanager
    async def transaction() -> AsyncIterator[Any]:
        raise AssertionError("no statement")
        yield

    monkeypatch.setattr(pg, "transaction", transaction)
    assert await steps_pg.delete_pg_task_outbox_by_namespace(ORG, "a\x00") == 0
    assert await steps_pg.delete_pg_task_outbox_by_namespace("o\x00", "team") == 0
