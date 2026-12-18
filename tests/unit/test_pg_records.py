"""The records head's job payload and its Postgres steps (server/memory/store/pg_records.py):
the rows a `record.publish` job carries survive jsonb exactly, each under its record's entry
so a scrub by record or by user takes it, a conflict row is sent only while both its
halves are held, and the publish pages go records, fields, then conflicts. The statements
run against Postgres in tests/integration/test_pg_records.py."""

from __future__ import annotations

import contextlib
import json
import math
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest

from server.core import jobs, pg
from server.memory.store import pg_records
from server.memory.workers import pg_delivery
from server.settings import settings
from server.workers import pg_publish_jobs

NOW = datetime(2026, 3, 1, 12, 30, 5)
PRIOR = "00000000-0000-0000-0000-0000000000a1"
NEW = "00000000-0000-0000-0000-0000000000a2"


def _record(rid: str, *, user_id: str = "u1", version: int = 2, **over: Any) -> dict[str, Any]:
    row = {
        "record_id": UUID(rid),
        "org": "acme",
        "namespace": "team",
        "schema_id": UUID(int=7),
        "schema_name": "vendor",
        "memory_key": "vendor:acme",
        "memory_id": None,
        "identity_agent": "agent-1",
        "user_id": user_id,
        "session_id": "-",
        "record_json": json.dumps({"name": "Acme"}),
        "status": "active",
        "valid_at": NOW,
        "valid_to": None,
        "version": version,
        "created_at": NOW,
        "updated_at": NOW,
        "tombstoned_at": None,
    }
    return row | over


def _field(rid: str, name: str = "rating", **over: Any) -> dict[str, Any]:
    row = {
        "org": "acme",
        "namespace": "team",
        "schema_name": "vendor",
        "record_id": UUID(rid),
        "field_name": name,
        "field_type": "number",
        "value_string": "",
        "value_number": 4.5,
        "value_bool": False,
        "value_state": "value",
        "evidence_id": None,
        "version": 2,
        "created_at": NOW,
        "tombstoned_at": None,
    }
    return row | over


def _conflict(**over: Any) -> dict[str, Any]:
    row = {
        "org": "acme",
        "namespace": "team",
        "schema_name": "vendor",
        "memory_key": "vendor:acme",
        "field_name": "rating",
        "prior_value": '"the prior user\'s rating"',
        "incoming_value": "4.5",
        "prior_record_id": PRIOR,
        "incoming_record_id": NEW,
        "prior_memory_id": None,
        "incoming_memory_id": None,
        "detected_at": NOW,
        "resolved_at": None,
        "version": 2,
        "tombstoned_at": None,
    }
    return row | over


def _jsonb(payload: dict[str, Any]) -> dict[str, Any]:
    """The payload as jsonb gives it back: strict JSON, no text Postgres refuses."""
    assert not pg.unstorable(payload)
    return json.loads(json.dumps(payload, allow_nan=False))


def _same(got: list[dict[str, Any]], want: list[dict[str, Any]]) -> None:
    assert len(got) == len(want)
    for g, w in zip(got, want, strict=True):
        assert set(g) == set(w)
        for col, val in w.items():
            if isinstance(val, float) and math.isnan(val):
                assert math.isnan(g[col]), col
            elif isinstance(val, UUID):
                assert g[col] == str(val), col
            else:
                assert g[col] == val, col


def test_a_payload_round_trips_what_jsonb_cannot_hold_as_it_is() -> None:
    """Text with a NUL or a lone surrogate, a float that is not finite and a time each come
    back as the insert needs them, and the payload holds none of them as such."""
    records = [
        _record(PRIOR, record_json='{"name": "Ac\x00me"}', version=1),
        _record(NEW, record_json='{"name": "\ud800"}', valid_to=NOW),
    ]
    fields = [
        _field(NEW, "nan", value_number=math.nan),
        _field(NEW, "inf", value_number=math.inf),
        _field(NEW, "-inf", value_number=-math.inf),
        _field(NEW, "text", value_string="a\x00b", evidence_id=UUID(int=9)),
    ]
    stored = _jsonb(pg_records.encode_payload(records, fields))
    got_records, got_fields, conflicts = pg_records.decode_payload(stored)
    _same(got_records, records)
    _same(got_fields, fields)
    assert conflicts == []
    assert got_records[1]["valid_to"] == NOW and got_records[1]["memory_id"] is None


def test_a_time_in_any_column_comes_back_as_a_time() -> None:
    """A time is tagged in the payload, so a column no list names decodes as one."""
    record = _record(NEW, reviewed_at=NOW.replace(tzinfo=UTC))
    ((got,), _, _) = pg_records.decode_payload(_jsonb(pg_records.encode_payload([record])))
    assert got["reviewed_at"] == NOW


@pytest.mark.parametrize(
    ("fields", "conflicts", "named"),
    [
        pytest.param([_field(PRIOR)], [], f"a field row names record {PRIOR}", id="a field"),
        pytest.param([], [_conflict()], f"a conflict row names record {PRIOR}", id="a prior"),
    ],
)
def test_a_row_of_a_record_the_payload_lacks_is_refused_by_name(
    fields: list[dict[str, Any]], conflicts: list[dict[str, Any]], named: str
) -> None:
    with pytest.raises(ValueError, match=named):
        pg_records.encode_payload([_record(NEW)], fields, conflicts)


def test_a_payload_indexes_each_record_under_its_namespace_and_user() -> None:
    """The jobs' memory index reads each record id once, under the user who wrote it: an
    erasure of that user, or a redaction of that record, finds the job."""
    records = [_record(PRIOR, user_id="u1", version=1), _record(NEW, user_id="u2")]
    payload = pg_records.encode_payload(records, [_field(NEW)], [_conflict()])
    named = jobs._indexed(payload, "-")
    index = zip(named.memory_namespaces, named.memory_users, named.memory_ids, strict=True)
    assert sorted((ns, user, str(mid)) for ns, user, mid in index) == [
        ("team", "u1", PRIOR),
        ("team", "u2", NEW),
    ]


def test_a_conflict_row_is_sent_only_while_both_halves_are_held() -> None:
    """The prior record's value sits under the prior record's entry: a scrub of the prior
    writer's rows leaves no text of it and no conflict row, and a scrub of the new record's
    leaves no conflict row either."""
    records = [_record(PRIOR, user_id="u1", version=1), _record(NEW, user_id="u2")]
    conflict = _conflict()
    payload = _jsonb(pg_records.encode_payload(records, [_field(NEW)], [conflict]))
    assert set(payload["memories"]["team"]) == {"u1", "u2"}
    assert pg_records.decode_payload(payload)[2] == [conflict]

    without_prior = json.loads(json.dumps(payload))
    del without_prior["memories"]["team"]["u1"]
    assert "the prior user" not in json.dumps(without_prior)
    assert pg_records.decode_payload(without_prior)[2] == []

    without_new = json.loads(json.dumps(payload))
    del without_new["memories"]["team"]["u2"]
    records_left, fields_left, conflicts_left = pg_records.decode_payload(without_new)
    assert [r["record_id"] for r in records_left] == [PRIOR]
    assert (fields_left, conflicts_left) == ([], [])


def _job(payload: dict[str, Any]) -> jobs.Job:
    return jobs.Job(
        org="acme",
        id=uuid4(),
        kind=pg_records.KIND,
        namespace="team",
        payload=_jsonb(payload),
        attempts=1,
        token=1,
        created_at=NOW.replace(tzinfo=UTC),
        deadline=0.0,
    )


def _batch() -> list[jobs.Job]:
    """Two jobs: three records between them, three fields and a conflict."""
    records = [_record(PRIOR, user_id="u1", version=1), _record(NEW, user_id="u2")]
    fields = [_field(NEW, f"f{n}") for n in range(3)]
    return [
        _job(pg_records.encode_payload(records, fields, [_conflict()])),
        _job(pg_records.encode_payload([_record(str(UUID(int=5)))])),
    ]


# A page of at most two rows: the records, the fields, then the conflict.
_PAGES = [
    (pg_records.RECORDS, 2),
    (pg_records.RECORDS, 1),
    (pg_records.FIELDS, 2),
    (pg_records.FIELDS, 1),
    (pg_records.CONFLICTS, 1),
]


async def test_the_pages_go_records_then_fields_then_conflicts() -> None:
    """A record write's inserts land in this order on the ClickHouse-only path too; a page
    holds at most `page` rows of one projection."""
    pages = [(table, len(rows)) async for table, rows in pg_records.publish_rows(_batch(), 2)]
    assert pages == _PAGES


async def test_the_delivery_worker_sends_each_record_page_to_its_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, int]] = []

    async def insert(table: str, rows: list[dict[str, Any]]) -> None:
        sent.append((table, len(rows)))

    monkeypatch.setattr(pg_publish_jobs, "insert", insert)
    monkeypatch.setattr(settings, "pg_publish_insert_rows", 2)
    (publisher,) = [p for p in pg_delivery.PUBLISHERS if p.kind == pg_records.KIND]
    assert publisher.source == "record"
    assert publisher.send is not None
    await publisher.send(_batch())
    assert sent == _PAGES


class _Conn:
    def __init__(self, log: list[Any]) -> None:
        self.log = log

    async def execute(self, sql: str, *args: Any) -> str:
        self.log.append(("execute", sql, args))
        return "DELETE 1"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.log.append(("fetch", sql, args))
        return [{"memory_key": "decision:a", "rid": NEW}]

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()


async def test_a_value_postgres_cannot_store_reads_no_row(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*_a: Any) -> Any:
        raise AssertionError("no row can hold the value: nothing is read")

    monkeypatch.setattr(pg, "fetch", refused)
    writer = ("agent-1", "u1", "-")
    assert await pg_records.writer_heads("acme", "team", ["k\x00"], ["vendor"], writer) == []
    assert await pg_records.pending_records("acme", "te\ud800", ["k"], ["vendor"], writer) == []
    assert await pg_records.writer_heads("acme", "team", [], ["vendor"], writer) == []


async def test_a_key_postgres_cannot_store_leaves_the_other_keys_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        reads.append(args)
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    writer = ("agent-1", "u1", "-")
    keys = ["k\x00", "vendor:acme"]
    await pg_records.writer_heads("acme", "team", keys, ["vendor"], writer)
    await pg_records.pending_records("acme", "team", keys, ["vendor"], writer)
    assert ["vendor:acme"] in reads[0] and ["vendor:acme"] in reads[1]


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """A transaction and a dedicated session on one recording connection; the scrub and
    the wait out recorded in their order."""
    log: list[Any] = []

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[_Conn]:
        yield _Conn(log)
        log.append("commit")

    @contextlib.asynccontextmanager
    async def dedicated(**kw: Any) -> AsyncIterator[_Conn]:
        assert kw == {"session_class": "long"}
        yield _Conn(log)
        log.append("commit")

    async def scrub(conn: Any, org: str, pairs: list[tuple[str, UUID]]) -> list[float]:
        log.append(("scrub", org, pairs))
        return [3.0]

    async def wait_out(leases: list[float]) -> None:
        log.append(("wait_out", leases))

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(jobs, "scrub_memories", scrub)
    monkeypatch.setattr(pg, "wait_out", wait_out)
    return log


async def test_a_redaction_deletes_the_heads_and_scrubs_the_jobs_then_waits_out(
    postgres: list[Any],
) -> None:
    await pg_records.purge_records("acme", "team", "vendor:acme", [NEW, PRIOR, NEW], ["vendor"])
    lock, delete, scrub, commit, wait = postgres
    assert lock[1] == pg_records._LOCK_KEYS and lock[2][2:] == (["vendor"], ["vendor:acme"])
    assert delete[1].startswith("DELETE FROM loom.records")
    assert delete[2][-1] == [UUID(PRIOR), UUID(NEW)]
    assert scrub == ("scrub", "acme", [("team", UUID(PRIOR)), ("team", UUID(NEW))])
    assert (commit, wait) == ("commit", ("wait_out", [3.0]))


async def test_a_redaction_of_no_record_or_an_unstorable_key_touches_nothing(
    postgres: list[Any],
) -> None:
    await pg_records.purge_records("acme", "team", "vendor:acme", [], ["vendor"])
    await pg_records.purge_records("acme", "team", "k\x00", [NEW], ["vendor"])
    assert postgres == []


async def test_the_decision_purge_scrubs_what_it_read_and_every_head_it_deleted(
    postgres: list[Any],
) -> None:
    """A head a write committed after the purge's reads is deleted with the rest, and
    its id scrubbed and answered so the ClickHouse deletes name it. A key Postgres cannot
    store is in no row and costs the others nothing."""
    keys = ["decision:a", "decision:\x00"]
    gone = await pg_records.purge_decision_heads("acme", "team", keys, [PRIOR])
    assert gone == {"decision:a": {NEW}}
    lock, delete, scrub, commit, wait = postgres
    assert lock[2][2:] == (["decision"], ["decision:a"])
    assert "identity_agent = $5 AND user_id = $6" in delete[1]
    assert scrub[2] == [("team", UUID(PRIOR)), ("team", UUID(NEW))]
    assert (commit, wait) == ("commit", ("wait_out", [3.0]))


@pytest.mark.parametrize("scope", ["USER_STEPS", "NAMESPACE_STEPS"])
def test_the_erasure_step_runs_before_the_jobs_fence_and_the_clickhouse_records(
    scope: str,
) -> None:
    """The jobs step cancels the scope's record jobs and waits out their sends, and the
    ClickHouse step then finds every row a send could land: the heads go first."""
    from server.erasure.app import saga_steps

    names = [name for name, _ in getattr(saga_steps, scope)]
    assert "pg_records.delete" in saga_steps.PG_ONLY_STEPS
    at = names.index("pg_records.delete")
    assert at < names.index("pg_cell_jobs.delete") < names.index("records.tombstone")
