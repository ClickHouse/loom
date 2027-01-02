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
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from server.core import jobs, label_scope, pg
from server.core.label_scope import LabelScope
from server.memory.app import record_publish, records
from server.memory.store import pg_records, records_copy
from server.memory.store.decision_purge import EXTRACTOR
from server.memory.workers import pg_delivery
from server.settings import settings
from server.workers import pg_publish_jobs
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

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
        "source_class": "asserted",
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
        "source_class": "imported",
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
    # Each with the label columns a decode gives every row: here, the defaults.
    _same(got_records, [label_scope.head_defaults() | r for r in records])
    _same(got_fields, [label_scope.carried({}, label_scope.DEPENDENT_COLUMNS) | f for f in fields])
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


def _older_build_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """`payload` as a build before records stored a class enqueues it: no class anywhere."""
    for by_user in payload["memories"].values():
        for by_id in by_user.values():
            for entry in by_id.values():
                entry.pop("record_classes", None)
                entry.pop("conflict_classes", None)
    return payload


async def test_a_class_rides_beside_the_rows_so_jobs_of_either_build_share_an_insert() -> None:
    """Fails when a record or conflict row carries its class in the payload: a build that
    predates the column decodes the rows alone and sends them in one insert with its own
    jobs' rows, which ClickHouse's client refuses for their different columns, and so does
    this build for an older job's rows that lack the class."""
    records = [_record(PRIOR, user_id="u1", version=1, source_class="external")]
    records.append(_record(NEW, user_id="u2", source_class="asserted"))
    payload = _jsonb(pg_records.encode_payload(records, [_field(NEW)], [_conflict()]))
    held = json.dumps(payload["memories"]["team"])
    assert '"source_class"' not in held

    got_records, _, (conflict,) = pg_records.decode_payload(payload)
    assert [r["source_class"] for r in got_records] == ["external", "asserted"]
    assert conflict["source_class"] == "imported"

    older = _older_build_payload(pg_records.encode_payload([_record(str(UUID(int=5)))], [], []))
    batch = [_job(older), _job(payload)]
    for table, rows in [p async for p in pg_records.publish_rows(batch, 100)]:
        assert len({frozenset(r) for r in rows}) == 1, table
    (old_row,), _, _ = pg_records.decode_payload(_jsonb(older))
    assert old_row["source_class"] == ""

    # An older build's restamp writes `SELECT *` rows, which hold the class themselves.
    restamped = _older_build_payload(pg_records.encode_payload([_record(NEW)]))
    [entry] = restamped["memories"]["team"]["u1"].values()
    entry["records"][0]["source_class"] = "external"
    (row,), _, _ = pg_records.decode_payload(_jsonb(restamped))
    assert row["source_class"] == "external"


async def test_a_label_rides_beside_the_rows_so_jobs_of_either_build_share_an_insert() -> None:
    """Fails when a record's label columns ride in the rows a write encodes: a build that
    predates them decodes the rows alone and sends them in one insert with its own jobs'
    rows, which ClickHouse's client refuses for their different columns. This build gives
    every record row the four columns and every field row the two: the row's own (a
    restamp copies ClickHouse's row whole, its label in it), else its entry's, else the
    defaults, so the rows of any mix of jobs share their columns."""
    label = {"reach_removed": ["hr#3:default_label"], "label_set_id": 9}
    records = [_record(PRIOR, version=1), _record(NEW)]
    labels = {NEW: label, PRIOR: None}
    payload = _jsonb(pg_records.encode_payload(records, [_field(NEW)], labels=labels))
    entries = payload["memories"]["team"]["u1"]
    for entry in entries.values():
        for row in [*entry["records"], *entry.get("fields", ())]:
            assert not set(label_scope.HEAD_COLUMNS) & set(row)
    assert "label" not in entries[PRIOR]  # the defaults are not stored

    (prior, new), (field,), _ = pg_records.decode_payload(payload)
    assert label_scope.carried(prior) == label_scope.head_defaults()
    assert label_scope.carried(new) == label_scope.carried(label)
    assert {c: field[c] for c in ("label_set_id", "reach_removed")} == label
    assert "input_namespaces" not in field

    # A restamp's rows hold their own label, which wins over the entry's.
    own = label_scope.head_defaults() | {"reach_removed": ["ops#1:default_label"]}
    restamped = pg_records.encode_payload([_record(NEW) | own], labels={NEW: label})
    ((row,), _, _) = pg_records.decode_payload(_jsonb(restamped))
    assert label_scope.carried(row) == own

    older = pg_records.encode_payload([_record(str(UUID(int=5)))], [_field(str(UUID(int=5)))])
    batch = [_job(payload), _job(_older_build_payload(older)), _job(restamped)]
    for table, rows in [p async for p in pg_records.publish_rows(batch, 100)]:
        assert len({frozenset(r) for r in rows}) == 1, table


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


async def test_a_finding_s_record_read_answers_each_storable_keys_head_its_reader_may_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finding's record read under the Postgres authority: one statement binds the keys
    column by column, sorted and once each, leaving out a key Postgres cannot store, keeps
    the newest version of each key (DISTINCT ON the key, `version DESC`) with its writer's
    memory row label (`_WRITER_LABEL`), and serves a head only when the request's label
    scope admits it by that label, as the record write judges the head it folds onto; a
    finding's record write (`for_write`) keeps every head and loads no scope. The rows come
    back as record heads, each with the class it stores ('' for a head an older build
    wrote) and its writer row's removal entries. The fake answers the statement as
    Postgres would over `stored`, `labels` holding each writer row's label fields."""
    other = "00000000-0000-0000-0000-0000000000a3"
    hidden = "00000000-0000-0000-0000-0000000000a4"
    lapsed, held = "ops#1:everyone", "hr#2:everyone"
    stored = [
        _record(PRIOR, version=1, source_class="imported"),
        _record(NEW, version=2, source_class="external"),
        _record(other, memory_key="vendor:globex", version=1, source_class=""),
        _record(hidden, memory_key="vendor:initech", version=1),
        _record(other, namespace="ops", version=3),
    ]
    labels = {NEW: [held], hidden: [lapsed]}
    reads: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        reads.append((sql, args))
        org, *columns = args
        wanted = set(zip(*columns, strict=True))
        newest: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in sorted(stored, key=lambda r: -r["version"]):
            key = (r["namespace"], r["schema_name"], r["memory_key"])
            if r["org"] == org and key in wanted:
                newest.setdefault(key, r)
        return [
            {
                "namespace": r["namespace"],
                "schema_name": r["schema_name"],
                "memory_key": r["memory_key"],
                "rid": str(r["record_id"]),
                "identity_agent": r["identity_agent"],
                "user_id": r["user_id"],
                "session_id": r["session_id"],
                "record_json": r["record_json"],
                "source_class": r["source_class"],
                "input_namespaces": None,
                "reach_removed": labels.get(str(r["record_id"])),
                "label_set_id": None,
                "derived_from_run": None,
            }
            for r in newest.values()
        ]

    scopes: list[list[str]] = []

    async def scope_of(org: str, targets: Any) -> LabelScope:
        scopes.append(sorted(targets))
        return LabelScope(targets=tuple(sorted(targets)), unheld={"team": (lapsed,)})

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(label_scope, "scope", scope_of)
    keys = [
        ("team", "vendor", "vendor:globex"),
        ("team", "vendor", "vendor:acme"),
        ("team", "vendor", "vendor:acme"),
        ("team", "vendor", "vendor:initech"),
        ("team", "vendor", "k\x00"),
        ("team", "vendor", "vendor:none"),
    ]
    heads = await records.target_records("acme", keys)

    ((sql, args),) = reads
    assert "DISTINCT ON (r.namespace, r.schema_name, r.memory_key)" in sql
    assert "LEFT JOIN LATERAL" in sql
    assert sql.endswith("ORDER BY r.namespace, r.schema_name, r.memory_key, r.version DESC")
    assert args == (
        "acme",
        ["team", "team", "team", "team"],
        ["vendor", "vendor", "vendor", "vendor"],
        ["vendor:acme", "vendor:globex", "vendor:initech", "vendor:none"],
    )
    assert scopes == [["team"]]
    assert {
        k: (h.record_id, h.agent, h.source_class, h.reach_removed) for k, h in heads.items()
    } == {
        ("team", "vendor", "vendor:acme"): (NEW, "agent-1", "external", (held,)),
        ("team", "vendor", "vendor:globex"): (other, "agent-1", "", ()),
    }
    assert await records.target_records("acme", [("team", "vendor", "k\x00")]) == {}
    assert len(reads) == 1

    loaded = len(scopes)
    written = await records.target_records("acme", keys, for_write=True)

    assert len(reads) == 2 and len(scopes) == loaded
    assert {k[2]: h.reach_removed for k, h in written.items()} == {
        "vendor:acme": (held,),
        "vendor:globex": (),
        "vendor:initech": (lapsed,),
    }


async def test_a_record_read_by_id_names_the_class_its_postgres_head_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the Postgres head read by id drops the class, or the read serves it
    unfenced: `heads_by_ids` returns each head's stored class, and `memory.record.query`
    names a copied one, `imported` for a head an older build wrote, '' for Loom's own.
    The fake answers the statements as Postgres would over `stored`."""
    ours = "00000000-0000-0000-0000-0000000000a3"
    stored = [
        _record(PRIOR, source_class="external"),
        _record(NEW, memory_key="vendor:globex", source_class=""),
        _record(ours, memory_key="vendor:initech", source_class="asserted"),
    ]
    reads: list[str] = []

    async def fetch(sql: str, org: str, namespace: str, ids: list[UUID]) -> list[dict[str, Any]]:
        reads.append(sql)
        if "loom.record_fields" in sql:
            return []
        return [
            {
                "rid": str(r["record_id"]),
                "memory_key": r["memory_key"],
                "mid": None,
                "record_json": r["record_json"],
                "valid_at": r["valid_at"],
                "valid_to": r["valid_to"],
                "updated_at": r["updated_at"],
                "version": str(r["version"]),
                "source_class": r["source_class"],
            }
            for r in stored
            if (r["org"], r["namespace"]) == (org, namespace) and r["record_id"] in ids
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    heads, _states = await pg_records.heads_by_ids("acme", "team", [PRIOR, NEW, ours])
    assert "source_class" in reads[0]
    assert {h["rid"]: h["source_class"] for h in heads} == {
        PRIOR: "external",
        NEW: "",
        ours: "asserted",
    }
    served = await records._heads_by_ids("acme", "team", [PRIOR, NEW, ours], "")
    assert {r.record_id: r.source_class for r in served} == {
        PRIOR: "external",
        NEW: "imported",
        ours: "",
    }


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
    assert lock[1] == pg.LOCK_RECORD_KEYS and lock[2][2:] == (["vendor"], ["vendor:acme"])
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
    gone = await pg_records.purge_writer_heads(
        "acme", "team", keys, [PRIOR], writer=EXTRACTOR, schemas=["decision"]
    )
    assert gone == {"decision:a": {NEW}}
    lock, delete, scrub, commit, wait = postgres
    assert lock[2][2:] == (["decision"], ["decision:a"])
    assert "identity_agent = $5 AND user_id = $6" in delete[1]
    assert delete[2][2:] == (["decision"], ["decision:a"], *EXTRACTOR)
    assert scrub[2] == [("team", UUID(PRIOR)), ("team", UUID(NEW))]
    assert (commit, wait) == ("commit", ("wait_out", [3.0]))


async def test_a_derived_purge_locks_and_deletes_the_schemas_the_writer_holds(
    postgres: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no schema named, the transaction reads the writer's (schema, key) pairs first
    and takes and deletes exactly those, so another writer's head of the key stays."""

    class _Pairs(_Conn):
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            self.log.append(("fetch", sql, args))
            if sql.startswith("SELECT DISTINCT schema_name"):
                return [{"schema_name": "task", "memory_key": "note:a"}]
            return [{"memory_key": "note:a", "rid": NEW}]

    @contextlib.asynccontextmanager
    async def dedicated(**kw: Any) -> AsyncIterator[_Conn]:
        yield _Pairs(postgres)
        postgres.append("commit")

    monkeypatch.setattr(pg, "dedicated", dedicated)
    writer = ("agent-x", "u1", "s1")
    gone = await pg_records.purge_writer_heads(
        "acme", "team", ["note:a"], [], writer=writer, schemas=None
    )
    assert gone == {"note:a": {NEW}}
    read, lock, delete, *_ = postgres
    assert read[2] == ("acme", "team", ["note:a"], *writer)
    assert lock[2][2:] == (["task"], ["note:a"])
    assert delete[2][2:] == (["task"], ["note:a"], *writer)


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


# ---------------------------------------------------------------- the record write

HELD_AT = datetime(2026, 3, 1, 12, 30, 6, tzinfo=UTC)
WRITER = ("agent-1", "u1", "-")


class _WriteConn:
    """A write transaction's connection: the key's head and its field rows as Postgres
    gives them back, whether the memory head of the head's writer at the key is `high`,
    whether the writer still has a live row and the label of its row at the key (`own`,
    none for no row), and each statement."""

    def __init__(
        self,
        log: list[Any],
        *,
        head: dict[str, Any] | None = None,
        fields: list[dict[str, Any]] | None = None,
        live: bool = True,
        gone: list[dict[str, Any]] | None = None,
        own: dict[str, Any] | None = None,
        high: bool = False,
    ) -> None:
        self.log, self.head, self.fields, self.live = log, head, fields or [], live
        self.gone, self.own, self.high = gone or [], own, high

    async def execute(self, sql: str, *args: Any) -> str:
        self.log.append(("execute", sql, args))
        return "DELETE 1"

    async def executemany(self, sql: str, rows: Any) -> None:
        self.log.append(("executemany", sql, list(rows)))

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.log.append(("fetch", sql, args))
        return self.gone if "DELETE FROM loom.records" in sql else self.fields

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.log.append(("fetchrow", sql, args))
        if "INSERT INTO loom.jobs" in sql:
            return {"id": UUID(int=1), "created_at": HELD_AT}
        if sql == pg_records._WRITER_ROW:
            return {"live": self.live} | (self.own or dict.fromkeys(label_scope.HEAD_COLUMNS))
        return None if self.head is None else {"writer_high": self.high} | self.head

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.log.append(("fetchval", sql, args))
        return UUID(int=2) if "INSERT INTO loom.jobs" in sql else self.live


def _statements(log: list[Any]) -> list[tuple[str, str, Any]]:
    return [s for s in log if isinstance(s, tuple) and isinstance(s[1], str)]


def _payload_of(insert: tuple[str, str, Any]) -> dict[str, Any]:
    """The payload a job insert binds: the mapping that holds the rows."""
    (payload,) = [a for a in insert[2] if isinstance(a, dict) and "memories" in a]
    return payload


def _stored_head(rid: str = PRIOR, **over: Any) -> dict[str, Any]:
    """A head as `_SELECT_HEAD` and `_PUBLISHED` read it: ids as text, times aware, and no
    published label, as a build before that column left it, unless `over` gives one."""
    row = {c: v for c, v in _record(rid).items() if c in pg_records._HEAD}
    aware = {c: row[c].replace(tzinfo=UTC) for c in ("valid_at", "created_at", "updated_at")}
    ids = {"record_id": rid, "schema_id": str(UUID(int=7))}
    return {**row, **aware, **ids, pg_records._PUBLISHED: None} | over


def _inserted_head(log: list[Any]) -> dict[str, Any]:
    """The head the last head insert of `log` stored, as `_stored_head` reads it back: its
    published label as jsonb gives it back."""
    (*_, insert) = [s for s in _statements(log) if s[1] == pg_records._INSERT_HEAD]
    row = dict(zip((*pg_records._HEAD, pg_records._PUBLISHED), insert[2], strict=True))
    ids = {c: str(row[c]) for c in ("record_id", "schema_id")}
    return row | ids | {pg_records._PUBLISHED: json.loads(json.dumps(row[pg_records._PUBLISHED]))}


def _replaced_head(**over: Any) -> dict[str, Any]:
    """A head as a record write reads the one it replaces: with its writer's label fields,
    none for a writer with no memory head at the key (`_WRITER_LABEL`)."""
    label = dict.fromkeys(label_scope.HEAD_COLUMNS)
    return _stored_head(**label) | over


def _stored_field(rid: str = PRIOR) -> dict[str, Any]:
    stored = {c: v for c, v in _field(rid).items() if c in pg_records._FIELD[2:]}
    return {**stored, "record_id": rid, "value_string": json.dumps("")}


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """`pg.transaction` on the connection the test sets, versions drawn as 10, 11, ...,
    and what a write reads before its transaction: WRITER as the writer of the key's head,
    no version of whose memory row ClickHouse holds as `high`."""
    log: list[Any] = []
    versions = iter(range(10, 100))

    def version() -> int:
        log.append("version")
        return next(versions)

    async def head_writers(org: str, namespace: str, schema_name: str, keys: Any) -> list[Any]:
        return [(key, *WRITER) for key in keys]

    async def no_high_version(org: str, namespace: str, keys: Any) -> set[Any]:
        return set()

    monkeypatch.setattr(pg_records, "head_writers", head_writers)
    monkeypatch.setattr(pg_records, "high_identity_keys", no_high_version)
    monkeypatch.setattr(pg_records, "next_version", version)
    monkeypatch.setattr(records_copy, "next_version", version)
    return log


def _transaction(monkeypatch: pytest.MonkeyPatch, conn: _WriteConn) -> None:
    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[_WriteConn]:
        yield conn
        conn.log.append("commit")

    monkeypatch.setattr(pg, "transaction", transaction)


def _build(seen: list[Any]) -> Any:
    def build(
        prior: pg_records.Prior | None, version: int, own: dict[str, Any]
    ) -> pg_records.Written:
        seen.append((prior, version))
        record = _record(NEW, version=version)
        return pg_records.Written(record, [_field(NEW, version=version)], [], "made")

    return build


async def test_a_write_replaces_the_head_under_its_lock_and_holds_its_job(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """The lock first, then the version, so a key's versions follow its commits; the head
    and its fields read; the prior head deleted and its superseded version carried in the
    job beside the new record, which is the new head; the job held by the writer."""
    head = _replaced_head(reach_removed=["k#3:default_label"], label_set_id=Decimal(7))
    conn = _WriteConn(written, head=head, fields=[_stored_field()])
    _transaction(monkeypatch, conn)
    seen: list[Any] = []
    job, made, retired = await pg_records.write(
        _build(seen),
        org="acme",
        namespace="team",
        schema_name="vendor",
        memory_key="vendor:acme",
        writer=WRITER,
        close_at=NOW,
        now=NOW,
    )
    steps = [s if isinstance(s, str) else (s[0], s[1].split()[0]) for s in written]
    assert steps == [
        ("execute", "SET"),  # the lock waits bounded
        ("execute", "SELECT"),  # the record lock
        "version",
        ("fetchrow", "SELECT"),  # the head
        ("fetch", "SELECT"),  # its fields
        ("fetchrow", "SELECT"),  # the writer's own row at the key
        ("execute", "DELETE"),
        ("execute", "INSERT"),  # the new head
        ("executemany", "INSERT"),  # its fields
        ("fetchrow", "WITH"),  # the held job
        "commit",
    ]
    ((prior, version),) = seen
    assert version == 10 and prior.record["record_id"] == PRIOR
    assert prior.record["valid_at"] == NOW and prior.fields[0]["value_string"] == ""
    # The head is read with its writer's memory row's label, which reads judge it by.
    assert pg_records._WRITER_LABEL in written[3][1]
    assert prior.label == {
        "input_namespaces": (),
        "label_set_id": 7,
        "reach_removed": ("k#3:default_label",),
        "derived_from_run": "",
    }
    records, fields, conflicts = pg_records.decode_payload(_jsonb(job.payload))
    closed, new = records
    assert (closed["record_id"], closed["status"], closed["version"]) == (PRIOR, "superseded", 10)
    assert closed["valid_to"] == NOW
    assert (new["record_id"], new["status"], new["version"]) == (NEW, "active", 10)
    assert [f["record_id"] for f in fields] == [NEW] and conflicts == []
    assert written[5][2] == ("acme", "team", "vendor:acme", *WRITER, "vendor")
    head = written[7][2]
    assert head[pg_records._HEAD.index("record_id")] == UUID(NEW)
    assert head[-1] == {}  # published with the defaults, as `build` gave it no label
    assert (job.token, job.attempts, job.kind) == (1, 1, pg_records.KIND)
    held = written[9]
    assert "'running', 1, 1" in held[1]
    assert written[0][1].startswith("SET LOCAL lock_timeout")
    assert made.record["record_id"] == UUID(NEW) and made.made == "made" and not retired
    # A vendor key holds one head, whoever wrote it.
    assert written[3][2] == ("acme", "team", "vendor", "vendor:acme")


# A label as a writer's memory row at a key stores it: an entry, its set, a removal and
# the run the row was derived in.
_ROW_LABEL = {
    "input_namespaces": ["finance#7"],
    "label_set_id": 9,
    "reach_removed": ["hr#3:default_label"],
    "derived_from_run": "run-1",
}


async def test_a_write_publishes_its_close_with_the_label_its_head_was_published_with(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """The head stores the label its version was published with, a removal among it, while
    its writer's memory row at the key has lost that removal since (a declassification).
    Fails when the superseded version the job carries takes the row's label as it is now:
    memory.record.history judges each version by its own label columns, so the close
    would reach the readers the removal left out of the version it closes. The new head
    stores the label its record is published with."""
    declassified = _ROW_LABEL | {"reach_removed": []}
    head = _replaced_head(**declassified) | {
        "label_set_id": Decimal(9),
        pg_records._PUBLISHED: json.loads(json.dumps(_ROW_LABEL)),
    }
    conn = _WriteConn(written, head=head, fields=[_stored_field()])
    _transaction(monkeypatch, conn)

    def build(prior: pg_records.Prior | None, version: int, own: Any) -> pg_records.Written:
        record = _record(NEW, version=version)
        return pg_records.Written(record, [_field(NEW, version=version)], [], "made", declassified)

    job, _, _ = await pg_records.write(
        build,
        org="acme",
        namespace="team",
        schema_name="vendor",
        memory_key="vendor:acme",
        writer=WRITER,
        close_at=NOW,
        now=NOW,
    )
    (closed, new), _, _ = pg_records.decode_payload(_jsonb(job.payload))
    assert (closed["record_id"], closed["status"]) == (PRIOR, "superseded")
    assert label_scope.carried(closed) == _ROW_LABEL
    assert label_scope.carried(new) == declassified and set(closed) == set(new)
    stored = _inserted_head(written)
    assert stored["record_id"] == NEW and stored[pg_records._PUBLISHED] == declassified


async def test_a_close_of_a_head_an_older_build_wrote_takes_its_writers_row_label(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A head a build before `_PUBLISHED` wrote stores no label: its close takes the label
    of its writer's memory row at the key, which the write reads with it
    (`_WRITER_LABEL`). Fails when the close lands with the defaults. The new record, built
    with no label, takes the defaults, and both rows share their columns."""
    head = _replaced_head(**_ROW_LABEL) | {"label_set_id": Decimal(9)}
    conn = _WriteConn(written, head=head, fields=[_stored_field()])
    _transaction(monkeypatch, conn)
    job, _, _ = await pg_records.write(
        _build([]),
        org="acme",
        namespace="team",
        schema_name="vendor",
        memory_key="vendor:acme",
        writer=WRITER,
        close_at=NOW,
        now=NOW,
    )
    (closed, new), _, _ = pg_records.decode_payload(_jsonb(job.payload))
    assert (closed["record_id"], closed["status"]) == (PRIOR, "superseded")
    assert label_scope.carried(closed) == _ROW_LABEL
    assert label_scope.carried(new) == label_scope.head_defaults()
    assert set(closed) == set(new)


async def test_a_writer_with_no_live_row_leaves_no_head(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """decision.record's write after its row's delete: the prior head goes, no new head is
    inserted, and the job carries the new record active and retired, as ClickHouse would
    hold it after a write and the retirement. The write says it retired the record."""
    conn = _WriteConn(written, head=_replaced_head(), live=False)
    _transaction(monkeypatch, conn)
    job, _, retired = await pg_records.write(
        _build([]),
        org="acme",
        namespace="team",
        schema_name="decision",
        memory_key="decision:acme",
        writer=WRITER,
        close_at=NOW,
        now=NOW,
        retire_unless_live=True,
    )
    (live,) = [s for s in _statements(written) if s[1] == pg_records._WRITER_ROW]
    assert live[2] == ("acme", "team", "decision:acme", "agent-1", "u1", "-", "decision")
    assert not any("INSERT INTO loom.records" in s[1] for s in _statements(written))
    records, _, _ = pg_records.decode_payload(_jsonb(job.payload))
    assert [(r["record_id"], r["status"]) for r in records] == [
        (PRIOR, "superseded"),
        (NEW, "active"),
        (NEW, "tombstoned"),
    ]
    assert records[2]["version"] > records[1]["version"] and retired


async def test_a_first_write_of_a_key_has_nothing_to_supersede(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    conn = _WriteConn(written)
    _transaction(monkeypatch, conn)
    seen: list[Any] = []
    job, _, retired = await pg_records.write(
        _build(seen),
        org="acme",
        namespace="team",
        schema_name="vendor",
        memory_key="vendor:acme",
        writer=WRITER,
        close_at=NOW,
        now=NOW,
    )
    assert seen == [(None, 10)]
    # The writer's row is read for its label; whether it is live decides nothing unless
    # the caller asks.
    assert [s[1] for s in _statements(written)].count(pg_records._WRITER_ROW) == 1
    assert not retired
    assert not any(s[1].startswith("DELETE") for s in _statements(written))
    records, _, _ = pg_records.decode_payload(_jsonb(job.payload))
    assert [r["record_id"] for r in records] == [NEW]


def test_the_schemas_keyed_by_writer_are_those_the_migration_leaves_out_of_one_a_key() -> None:
    """`PER_WRITER` and the partial unique index of migration 129 name the same schemas:
    a schema in one and not the other would refuse a second writer's head, or let a key
    of another schema hold two."""
    from pathlib import Path

    sql = (
        Path(__file__).resolve().parents[2] / "schemas/pg_migrations/130_record_writer_heads.sql"
    ).read_text()
    listed = sql.split("schema_name NOT IN (", 1)[1].split(")", 1)[0]
    assert {n.strip().strip("'") for n in listed.split(",")} == pg_records.PER_WRITER
    assert pg_records.PER_WRITER == {"requirement", "hypothesis", "experiment"}


def test_a_head_of_a_schema_keyed_by_writer_stands_for_its_writer() -> None:
    hypothesis = _record(PRIOR, schema_name="hypothesis", memory_key="hyp:a")
    assert pg_records.head_key(hypothesis) == ("hypothesis", "hyp:a", "agent-1", "u1", "-")
    decision = _record(PRIOR, schema_name="decision", memory_key="d")
    assert pg_records.head_key(decision) == ("decision", "d")


async def test_a_hypothesis_write_reads_and_replaces_only_its_writers_head(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """Two writers' hypotheses on one key are two heads: the write reads its own writer's,
    under the key's one lock, and deletes that head by its record id alone."""
    head = _replaced_head(schema_name="hypothesis", memory_key="hyp:a")
    conn = _WriteConn(written, head=head, fields=[_stored_field()])
    _transaction(monkeypatch, conn)
    await pg_records.write(
        _build([]),
        org="acme",
        namespace="team",
        schema_name="hypothesis",
        memory_key="hyp:a",
        writer=("agent-2", "u2", "s2"),
        close_at=NOW,
        now=NOW,
    )
    lock = written[1]
    assert lock[2][2:] == (["hypothesis"], ["hyp:a"])  # one lock a key, whoever writes
    read = written[3]
    assert read[1].endswith(pg_records._KEY_HEADS + pg_records._OF_WRITER)
    assert read[2] == ("acme", "team", "hypothesis", "hyp:a", "agent-2", "u2", "s2")
    (delete,) = [s for s in _statements(written) if s[1].startswith("DELETE")]
    assert delete[1] == pg_records._DELETE_HEAD and delete[2] == ("acme", "team", PRIOR)


def test_a_rewrite_judges_each_writers_head_apart() -> None:
    """A rewrite of one writer's hypothesis is not left because the key holds another
    writer's head too; a row made active while its own writer's head is another record
    is."""
    mine = _record(NEW, schema_name="hypothesis", memory_key="hyp:a", record_id=NEW)
    theirs = _record(
        PRIOR, schema_name="hypothesis", memory_key="hyp:a", record_id=PRIOR, user_id="u2"
    )
    heads = {pg_records.head_key(mine): NEW, pg_records.head_key(theirs): PRIOR}
    rows = {NEW: mine}
    assert pg_records._left(rows, [(NEW, 2)], heads, {NEW: 2}, whole=False) == set()
    heads[pg_records.head_key(mine)] = str(UUID(int=9))
    assert pg_records._left(rows, [(NEW, 2)], heads, {NEW: 2}, whole=False) == {NEW}


class _Sent:
    """The committed inserts of a send, refused while `down`."""

    def __init__(self, down: bool = False) -> None:
        self.tables: list[str] = []
        self.down = down

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        if self.down:
            raise ConnectionError("clickhouse down")
        self.tables.append(table)


def _held_job() -> jobs.Job:
    payload = pg_records.encode_payload([_record(NEW)], [_field(NEW)])
    return jobs.Job(
        org="acme",
        id=UUID(int=1),
        kind=pg_records.KIND,
        namespace="team",
        payload=_jsonb(payload),
        attempts=1,
        token=1,
        created_at=HELD_AT,
        deadline=1e18,
    )


async def test_the_writer_sends_its_job_then_finishes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job's pages go through the publish loop's insert, then the job is deleted as
    one no other run held (`jobs.finish_held`)."""
    sent, done = _Sent(), []

    async def finish_held(job: jobs.Job) -> None:
        assert sent.tables, "finished before its rows were sent"
        done.append(job.id)

    monkeypatch.setattr(pg_publish_jobs, "insert", sent.insert)
    monkeypatch.setattr(jobs, "finish_held", finish_held)
    await record_publish.send_held(_held_job(), record_id=NEW)
    assert sent.tables == [pg_records.RECORDS, pg_records.FIELDS] and done == [UUID(int=1)]


@pytest.mark.parametrize("by", ["client", "driver"])
async def test_a_held_record_job_whose_insert_was_sent_again_is_left_done(
    monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    """Fails when the job is deleted while its first insert may still run on the server: an
    erasure would not wait that insert out."""
    from server.core import rmt_carry

    done: list[str] = []

    async def insert(_table: str, _rows: Any) -> None:
        rmt_carry.note_send("cut")  # its connection dropped before an answer
        if by == "client":
            rmt_carry.note_send("again")
            rmt_carry.note_ended("again")
        else:  # the driver's own resend carries the same id
            rmt_carry.note_ended("cut", resent=True)

    async def complete(job: jobs.Job) -> None:
        done.append("complete")

    async def finish_held(job: jobs.Job) -> None:
        done.append("finish")

    monkeypatch.setattr(pg_publish_jobs, "insert", insert)
    monkeypatch.setattr(jobs, "complete", complete)
    monkeypatch.setattr(jobs, "finish_held", finish_held)
    await record_publish.send_held(_held_job(), record_id=NEW)
    assert done == ["complete"]


async def test_a_job_fenced_during_its_send_leaves_the_write_standing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An erasure's fence raised the token while the rows were sent: the fence waited the
    send out and cleans after it, so the write answers as written."""
    sent = _Sent()

    async def finish_held(job: jobs.Job) -> None:
        raise jobs.JobLost()

    async def fail(job: jobs.Job, error: str, **kw: Any) -> None:
        raise AssertionError("a sent job is not released")

    monkeypatch.setattr(pg_publish_jobs, "insert", sent.insert)
    monkeypatch.setattr(jobs, "finish_held", finish_held)
    monkeypatch.setattr(jobs, "fail", fail)
    await record_publish.send_held(_held_job(), record_id=NEW)
    assert sent.tables == [pg_records.RECORDS, pg_records.FIELDS]


async def test_a_send_that_fails_leaves_the_job_to_the_loop_and_says_the_write_stands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg_lease
    from server.settings import settings

    failed: list[Any] = []

    async def fail(job: jobs.Job, error: str, *, retry_after_s: float | None = None) -> None:
        failed.append((job.id, retry_after_s))

    async def finish_held(job: jobs.Job) -> None:
        raise AssertionError("a job whose send failed is not finished")

    monkeypatch.setattr(pg_publish_jobs, "insert", _Sent(down=True).insert)
    monkeypatch.setattr(jobs, "fail", fail)
    monkeypatch.setattr(jobs, "finish_held", finish_held)
    with pytest.raises(pg_lease.PublicationPending) as raised:
        await record_publish.send_held(_held_job(), record_id=NEW)
    detail = raised.value.to_detail()
    assert detail["committed"] is True and detail["record_id"] == NEW
    assert failed == [(UUID(int=1), settings.pg_delivery_interval_seconds)]


async def test_a_retirement_deletes_only_heads_with_no_live_writer_in_one_transaction(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """The keys' locks in order, one statement that deletes the heads whose writer has no
    live row of the kind, their retired versions in a held job, and the caller's clear,
    all before the commit; a key Postgres cannot hold is not sent."""
    conn = _WriteConn(written, gone=[_replaced_head()])
    _transaction(monkeypatch, conn)

    async def then(c: Any) -> None:
        written.append(("then", c is conn))

    job = await pg_records.retire(
        "acme",
        "team",
        kind="decision",
        schema_name="decision",
        keys=["k2", "k1\x00", "k1"],
        then=then,
    )
    lock, delete = written[0], written[1]
    assert lock[2][2:] == (["decision", "decision"], ["k1", "k2"])
    assert "(DELETE FROM loom.records r" in delete[1] and "NOT EXISTS" in delete[1]
    assert delete[2] == ("acme", "team", "decision", ["k1", "k2"], "decision")
    assert written[-2:] == [("then", True), "commit"]
    assert job is not None
    (retired,) = pg_records.decode_payload(_jsonb(job.payload))[0]
    assert (retired["record_id"], retired["status"]) == (PRIOR, "tombstoned")
    assert retired["tombstoned_at"] is not None

    written.clear()
    conn.gone = []
    assert (
        await pg_records.retire(
            "acme", "team", kind="decision", schema_name="decision", keys=["k1"], then=then
        )
        is None
    )
    assert not any("INSERT INTO loom.jobs" in s[1] for s in _statements(written))
    assert written[-2:] == [("then", True), "commit"]


@pytest.mark.parametrize("status", ["tombstoned", "superseded"])
async def test_a_retirement_publishes_each_close_with_the_label_its_head_was_published_with(
    monkeypatch: pytest.MonkeyPatch, written: list[Any], status: str
) -> None:
    """The delete returns each head with the label it stores and its writer's memory row's
    (`_WRITER_LABEL`): a head that stores one closes with it, though its writer's row has
    lost the removal since, and one a build before `_PUBLISHED` wrote with its writer's
    row's. Fails when a closed version the job carries takes another: memory.record.history
    serves a retired version too, judged by its own label columns."""
    older = str(UUID(int=9))
    declassified = _ROW_LABEL | {"reach_removed": []}
    stored = {pg_records._PUBLISHED: json.loads(json.dumps(_ROW_LABEL))}
    gone = [_replaced_head(**declassified) | stored, _replaced_head(record_id=older, **_ROW_LABEL)]
    conn = _WriteConn(written, gone=gone)
    _transaction(monkeypatch, conn)
    job = await pg_records.retire(
        "acme", "team", kind="decision", schema_name="decision", keys=["k1"], status=status
    )
    assert job is not None
    closes = pg_records.decode_payload(_jsonb(job.payload))[0]
    assert [(c["record_id"], c["status"]) for c in closes] == [(PRIOR, status), (older, status)]
    assert [label_scope.carried(c) for c in closes] == [_ROW_LABEL, _ROW_LABEL]
    assert pg_records._WRITER_LABEL in written[1][1]
    assert f"r.{pg_records._PUBLISHED}" in written[1][1]


async def test_a_restamped_head_stores_the_label_its_row_carries(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A record rewritten in place and made the key's head: its row is the version it
    rewrites, label columns included, which its publication keeps. Fails when the head
    stores another label, which its close would then publish."""
    conn = _WriteConn(written)
    _transaction(monkeypatch, conn)
    row = _record(NEW) | _ROW_LABEL
    held = await pg_records.restamp_heads(
        "acme", "team", "vendor", "vendor:acme", [row], {}, {NEW: 2}, scrub=False, whole=False
    )
    assert held.left == frozenset()
    stored = _inserted_head(written)
    assert stored["record_id"] == NEW and stored[pg_records._PUBLISHED] == _ROW_LABEL


async def test_a_supersede_closes_the_heads_whose_writers_row_no_longer_stands(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """decision.record's supersede: a writer keeps its head only while its row stands
    (active, duplicate or conflicted), and the closed versions are superseded, with no
    tombstone, as a newer record closes one."""
    from server.memory.domain.temporal_sql import LIVE_STATUSES

    conn = _WriteConn(written, gone=[_replaced_head(schema_name="decision")])
    _transaction(monkeypatch, conn)
    job = await pg_records.retire(
        "acme", "team", kind="decision", schema_name="decision", keys=["k1"], status="superseded"
    )
    delete = written[1]
    assert "= ANY($6::text[])" in delete[1]
    assert delete[2] == ("acme", "team", "decision", ["k1"], "decision", list(LIVE_STATUSES))
    assert job is not None
    (closed,) = pg_records.decode_payload(_jsonb(job.payload))[0]
    assert (closed["record_id"], closed["status"]) == (PRIOR, "superseded")
    assert closed["tombstoned_at"] is None and closed["valid_to"] is not None


async def test_the_copy_keeps_a_head_postgres_holds_and_closes_the_rest_by_namespace(
    written: list[Any],
) -> None:
    """Each head stores the label its ClickHouse row carries, which its version was
    published with and its close publishes."""
    conn = _WriteConn(written)
    closed = [
        _record(PRIOR, status="superseded"),
        _record(PRIOR, status="superseded", namespace="other"),
        _record(NEW, status="superseded"),
    ]
    copied = await records_copy.copy_heads(conn, [_record(NEW) | _ROW_LABEL], closed)
    assert copied == 1
    heads, *queued = _statements(written)
    assert heads[0] == "executemany" and heads[1].endswith("ON CONFLICT DO NOTHING")
    ((*_, label),) = heads[2]
    assert label == _ROW_LABEL
    assert [q[2][3] for q in queued] == ["other", "team"]  # one ready job a namespace
    assert all("'running'" not in q[1] for q in queued)


async def test_the_reconcile_raises_a_head_above_the_projection_unless_it_was_replaced(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """The heads are read again under the keys' locks: a head still standing is raised
    above the projection's version and sent with the label its writer's row carries now,
    which it stores as published, and one a write replaced since is neither raised nor
    sent. Fails when the repair sends the label it read before the locks, or the head keeps
    another label, which its close would publish."""

    class _Conn(_WriteConn):
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            self.log.append(("fetch", sql, args))
            if "FROM loom.record_fields" in sql:
                return [{**_stored_field(), "rid": PRIOR}]
            # Now: `a` still holds the head read, with a removal its writer's row took
            # since, and `b` a record written since.
            label = _label_with(_REMOVAL)
            return [
                _replaced_head(record_id=PRIOR, memory_key="a", **label),
                _replaced_head(record_id=str(uuid4()), memory_key="b", **label),
            ]

    conn = _Conn(written)
    _transaction(monkeypatch, conn)
    # Read back from Postgres: the ids as text, with the label read before the locks.
    defaults = label_scope.head_defaults()
    kept = pg_records.Prior(
        _record(PRIOR, version=3, record_id=PRIOR, memory_key="a"), [_field(PRIOR)], defaults
    )
    replaced = pg_records.Prior(_record(NEW, version=3, record_id=NEW, memory_key="b"), [])
    sent = await records_copy.republish("acme", "team", [(kept, 50), (replaced, 2)], [])
    assert sent == (1, 0)
    lock, heads = _statements(written)[:2]
    assert lock[2][3] == heads[2][3] == ["a", "b"]
    raised = [s[2] for s in _statements(written) if s[1].startswith("UPDATE loom.records")]
    # Above the projection's version, with the label sent.
    carried = label_scope.carried(_label_with(_REMOVAL))
    assert [(a[2], a[3], a[4]) for a in raised] == [(PRIOR, 51, carried)]
    (job,) = [s for s in _statements(written) if "INSERT INTO loom.jobs" in s[1]]
    records, fields, _ = pg_records.decode_payload(_jsonb(_payload_of(job)))
    assert [(r["record_id"], r["version"]) for r in records] == [(PRIOR, 51)]
    assert label_scope.carried(records[0]) == carried
    assert [(f["record_id"], f["version"]) for f in fields] == [(PRIOR, 51)]


async def test_the_reconcile_closes_a_record_only_while_its_key_keeps_the_head_it_read(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A write that committed between the reconcile's reads of the heads and of the
    projection changed its key's head: the closings decided for that key are dropped, so
    the write's record stays active. The heads are read again under the keys' locks."""
    other = str(UUID(int=9))

    class _Conn(_WriteConn):
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            self.log.append(("fetch", sql, args))
            if "FROM loom.record_fields" in sql:
                return []
            # Now: `a` still has the head the repair saw, `b` a head written since, `c` one
            # where the repair saw none, and `d` still none.
            heads = {"a": PRIOR, "b": NEW, "c": NEW}
            return [_replaced_head(record_id=r, memory_key=k) for k, r in heads.items()]

    conn = _Conn(written)
    _transaction(monkeypatch, conn)
    closed = [
        (_record(other, memory_key="a", status="superseded"), PRIOR),
        (_record(NEW, memory_key="b", status="superseded"), PRIOR),
        (_record(NEW, memory_key="c", status="tombstoned"), None),
        (_record(other, memory_key="d", status="tombstoned"), None),
    ]
    assert await records_copy.republish("acme", "team", [], closed) == (0, 2)
    lock, heads = _statements(written)[:2]
    assert lock[1] == pg.LOCK_RECORD_KEYS and "FROM loom.records r " in heads[1]
    assert lock[2][3] == heads[2][3] == ["a", "b", "c", "d"]
    (job,) = [s for s in _statements(written) if "INSERT INTO loom.jobs" in s[1]]
    records, _, _ = pg_records.decode_payload(_jsonb(_payload_of(job)))
    assert sorted(r["memory_key"] for r in records) == ["a", "d"]


async def test_the_reconcile_relabels_a_head_only_while_its_key_holds_the_version_it_read(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A write that committed between the reconcile's reads and its record locks replaced
    or rewrote the head the repair chose to send again at its version: that write's job
    carries the label, so the repair sends nothing for its key. A key whose head stands at
    the version read goes again at that version with the label its writer's row carries
    under the lock, which the head stores as published, and no head is raised. Fails when
    the repair skips the read under the locks or sends a head at a version other than the
    one the projection holds."""
    other = str(UUID(int=9))

    class _Conn(_WriteConn):
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            self.log.append(("fetch", sql, args))
            if "FROM loom.record_fields" in sql:
                return [{**_stored_field(), "rid": PRIOR}]
            # Now: `a` still holds the head at the version read, `b` a record written
            # since, `c` the same record rewritten at a later version, and `d` none.
            label = _label_with(_REMOVAL)
            return [
                _replaced_head(record_id=PRIOR, memory_key="a", **label),
                _replaced_head(record_id=NEW, memory_key="b", **label),
                _replaced_head(record_id=other, memory_key="c", version=7, **label),
            ]

    conn = _Conn(written)
    _transaction(monkeypatch, conn)
    read = [(PRIOR, "a"), (str(UUID(int=8)), "b"), (other, "c"), (str(UUID(int=10)), "d")]
    relabelled = [
        pg_records.Prior(_record(r, record_id=r, memory_key=k), [], label_scope.head_defaults())
        for r, k in read
    ]
    assert await records_copy.republish("acme", "team", [], [], relabelled) == (1, 0)
    lock, heads = _statements(written)[:2]
    assert lock[1] == pg.LOCK_RECORD_KEYS and "FROM loom.records r " in heads[1]
    assert lock[2][3] == heads[2][3] == ["a", "b", "c", "d"]
    stored = [s[2] for s in _statements(written) if "UPDATE loom.records" in s[1]]
    assert [a[2:] for a in stored] == [(PRIOR, 2, label_scope.carried(_label_with(_REMOVAL)))]
    (job,) = [s for s in _statements(written) if "INSERT INTO loom.jobs" in s[1]]
    records, fields, _ = pg_records.decode_payload(_jsonb(_payload_of(job)))
    assert [(r["record_id"], r["memory_key"], r["version"]) for r in records] == [(PRIOR, "a", 2)]
    assert label_scope.carried(records[0]) == label_scope.carried(_label_with(_REMOVAL))
    assert [(f["record_id"], f["version"]) for f in fields] == [(PRIOR, 2)]


async def test_the_relabel_stores_the_label_of_a_head_an_older_build_wrote(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A head a build before `_PUBLISHED` wrote stores no label, and the projection holds
    its version with the label its writer's row carries. A page of the relabel reads it
    as storing none (`published_unstored`), and one statement under the key's record lock
    stores that row's label columns on it while it is still that version and stores none,
    which the page counts; nothing is sent, and a page that reads it again stores nothing.
    Fails when the head keeps no label, whose close would take its writer's row's label as
    it is at the close, reaching the readers a removal that row lost since left out."""
    from server.memory.app import records_boot

    shown = _record(PRIOR) | _ROW_LABEL
    head = {k: shown[k] for k in ("org", "namespace", "schema_name", "memory_key")}

    class _Conn(_WriteConn):
        """The head as the store holds it: its published label as the store set it."""

        published: Any = None

        async def execute(self, sql: str, *args: Any) -> str:
            if sql != records_copy._STORE_PUBLISHED:
                return await super().execute(sql, *args)
            self.log.append(("execute", sql, args))
            (self.published,) = json.loads(json.dumps(args[4]))
            return "UPDATE 1"

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            self.log.append(("fetch", sql, args))
            if "FROM loom.record_fields" in sql:
                return []
            return [_replaced_head(**_ROW_LABEL) | {pg_records._PUBLISHED: self.published}]

    async def heads_page(after: Any, limit: int = 0, *, org: Any) -> list[dict[str, Any]]:
        row = head | {"record_id": PRIOR, "published_unstored": conn.published is None}
        return [row] if list(after) < ["acme", "team", PRIOR] else []

    async def no_jobs(*_a: Any) -> set[str]:
        return set()

    async def active_of_keys(*_a: Any, ch: Any) -> list[dict[str, Any]]:
        return [shown]

    conn = _Conn(written)
    _transaction(monkeypatch, conn)
    monkeypatch.setattr(pg, "fetch", conn.fetch)
    monkeypatch.setattr(records_copy, "heads_page", heads_page)
    monkeypatch.setattr(records_copy, "active_of_keys", active_of_keys)
    monkeypatch.setattr(jobs, "open_before", no_jobs)
    start = list(records_copy.HEADS_START)

    def writes() -> list[tuple[str, str, Any]]:
        return [s for s in _statements(written) if s[0] != "fetch"]

    page = await records_boot.relabel_page(start, [], since=HELD_AT, ch=None)
    assert (page.read, page.sent, page.stored) == (1, 0, 1)
    lock, stored = writes()
    assert lock[1] == pg.LOCK_RECORD_KEYS and lock[2][3] == ["vendor:acme"]
    assert stored[1] == records_copy._STORE_PUBLISHED
    assert "r.version = s.version AND r.published_label IS NULL" in stored[1]
    assert stored[2] == ("acme", "team", [UUID(PRIOR)], [2], [_ROW_LABEL])
    assert conn.published == _ROW_LABEL
    written.clear()
    again = await records_boot.relabel_page(start, [], since=HELD_AT, ch=None)
    assert (again.read, again.sent, again.stored) == (1, 0, 0)
    assert writes() == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_first_boots_copy_closes_each_record_with_its_own_label(
    tmp_path: Path, written: list[Any]
) -> None:
    """A key ClickHouse holds two active records of: the copy keeps the newer as the head
    and closes the older, whose row carries a label. Fails when the close lands without
    that label, which memory.record.history judges the version by, or when the label rides
    inside the rows, which an older build would insert beside rows of other columns."""
    from server.erasure.domain.scopes import Unfinished
    from server.memory.app import records_boot

    kept = KeptCH(tmp_path, ddl("memory_records"))
    later = datetime(2026, 3, 2, 12, 0, 0)
    older = _record(PRIOR, version=5) | _ROW_LABEL
    await kept.insert("loom.memory_records", [older, _record(NEW, version=9, valid_at=later)])
    page = await records_boot.heads_step(kept, Unfinished()).page(None)
    assert page.insert is not None and await page.insert(_WriteConn(written)) == 1
    (job,) = [s for s in _statements(written) if "INSERT INTO loom.jobs" in s[1]]
    payload = _payload_of(job)
    (entry,) = payload["memories"]["team"]["u1"].values()
    assert not set(label_scope.HEAD_COLUMNS) & set(entry["records"][0])
    await kept.insert(pg_records.RECORDS, pg_records.decode_payload(_jsonb(payload))[0])
    columns = ", ".join(label_scope.HEAD_COLUMNS)
    (closed,) = await kept.query_all(
        f"SELECT toString(record_id) AS rid, status, {columns} FROM loom.memory_records "
        "WHERE status = 'superseded'"
    )
    assert (closed["rid"], closed["status"]) == (PRIOR, "superseded")
    assert label_scope.carried(closed) == _ROW_LABEL


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_reconcile_sends_a_head_with_its_writers_label_and_a_close_with_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """`loom reconcile` over a head the projection lacks and an active record of the
    projection no head holds: the head goes again with its field rows and the label of its
    writer's memory row at the key, which reads judge the head by (`_WRITER_LABEL`), and
    the record is closed with the label its own row carries. Fails when either lands with
    the defaults, or the label rides inside the rows."""
    from server.memory.app import records_boot

    stray = str(UUID(int=9))
    own = _ROW_LABEL | {"reach_removed": ["ops#2:default_label"]}
    kept = KeptCH(tmp_path, ddl("memory_records"))
    await kept.insert("loom.memory_records", [_record(stray, memory_key="vendor:gone") | own])

    class _Conn(_WriteConn):
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            self.log.append(("fetch", sql, args))
            if "FROM loom.record_fields" in sql:
                return [{**_stored_field(), "rid": PRIOR}]
            return [_replaced_head(**_ROW_LABEL)]

        async def fetchval(self, sql: str, *args: Any) -> Any:
            if sql.startswith("UPDATE loom.records"):
                return 1
            return await super().fetchval(sql, *args)

    conn = _Conn(written)
    _transaction(monkeypatch, conn)
    monkeypatch.setattr(pg, "fetch", conn.fetch)
    keys = [("vendor", "vendor:acme"), ("vendor", "vendor:gone")]
    heads = await records_copy.heads_of_keys("acme", "team", keys)
    assert pg_records._WRITER_LABEL in _statements(written)[0][1]
    active, newest = await records_copy.projection_of_keys("acme", "team", keys, ch=kept)
    stale, closing, relabelled = records_boot._repairs(heads, active, newest)
    assert relabelled == []  # the projection shows no head
    assert await records_copy.republish("acme", "team", stale, closing) == (1, 1)
    (job,) = [s for s in _statements(written) if "INSERT INTO loom.jobs" in s[1]]
    payload = _payload_of(job)
    for entry in payload["memories"]["team"]["u1"].values():
        assert not set(label_scope.HEAD_COLUMNS) & set(entry["records"][0])
    records, fields, _ = pg_records.decode_payload(_jsonb(payload))
    labels = {str(r["record_id"]): (r["status"], label_scope.carried(r)) for r in records}
    assert labels == {PRIOR: ("active", _ROW_LABEL), stray: ("tombstoned", own)}
    dependent = label_scope.DEPENDENT_COLUMNS
    assert [label_scope.carried(f, dependent) for f in fields] == [
        {"label_set_id": 9, "reach_removed": ["hr#3:default_label"]}
    ]


async def _no_hidden_heads(org: str, namespace: str, ids: Any) -> set[str]:
    return set()


async def _no_high_writers(org: str, namespace: str, keys: Any) -> set[Any]:
    """No writer's memory head at a key is `high` (`pg_records.high_writers`)."""
    return set()


async def _history(record_ids: list[str]) -> list[Any]:
    """The versions memory.record.history reads of `record_ids` in namespace `team`, as
    it serves them, before its erasure fence (`records._record_rows`)."""
    rows, states = await records._record_rows("acme", "team", record_ids, history=True)
    return [records._record_out(row, states) for row in rows]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_reconcile_relabels_a_version_published_with_the_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A head the projection holds at its version with the default label columns, as a
    build before label-bearing record jobs published it, while its writer's memory row at
    the key carries a removal. The reconcile sends it again at that version with that
    label, which the head stores as published, and both record tables serve the row sent
    last: memory.record.history gives the holder one version and a reader without the
    removal none. A second pass over the repaired projection sends nothing. Fails when the
    re-send leaves the stale copy served beside it, or when an equal label is sent again."""
    from server.memory.app import records as h
    from server.memory.app import records_boot

    kept = KeptCH(
        tmp_path,
        ddl("memory_records"),
        ddl("memory_record_versions"),
        view("memory_record_versions_mv"),
        ddl("memory_record_fields"),
        # The writers' rows and their versions the history judges a record by: none here.
        ddl("memory"),
        ddl("memory_versions"),
    )
    await kept.insert("loom.memory_records", [_record(PRIOR)])
    reader = [LabelScope(targets=("team",))]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    class _Conn(_WriteConn):
        """The head as the store holds it: its published label as the last update set."""

        published: Any = None

        async def execute(self, sql: str, *args: Any) -> str:
            if sql.startswith("UPDATE loom.records"):
                self.published = json.loads(json.dumps(args[4]))
            return await super().execute(sql, *args)

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            self.log.append(("fetch", sql, args))
            if "FROM loom.record_fields" in sql:
                return [{**_stored_field(), "rid": PRIOR}]
            stored = {pg_records._PUBLISHED: self.published}
            return [_replaced_head(**_label_with(_REMOVAL)) | stored]

    conn = _Conn(written)
    _transaction(monkeypatch, conn)
    monkeypatch.setattr(pg, "fetch", conn.fetch)
    monkeypatch.setattr(label_scope, "_loader", load)
    keys = [("vendor", "vendor:acme")]

    async def repairs() -> Any:
        heads = await records_copy.heads_of_keys("acme", "team", keys)
        active, newest = await records_copy.projection_of_keys("acme", "team", keys, ch=kept)
        return records_boot._repairs(heads, active, newest)

    stale, closing, relabelled = await repairs()
    assert (stale, closing, [p.record["record_id"] for p in relabelled]) == ([], [], [PRIOR])
    assert await records_copy.republish("acme", "team", stale, closing, relabelled) == (1, 0)
    (job,) = [s for s in _statements(written) if "INSERT INTO loom.jobs" in s[1]]
    stored = [s[2] for s in _statements(written) if "UPDATE loom.records" in s[1]]
    assert [a[2:] for a in stored] == [(PRIOR, 2, label_scope.carried(_label_with(_REMOVAL)))]
    records, fields, _ = pg_records.decode_payload(_jsonb(_payload_of(job)))
    assert [(r["record_id"], r["version"]) for r in records] == [(PRIOR, 2)]
    await kept.insert(pg_records.RECORDS, records)
    await kept.insert(pg_records.FIELDS, fields)

    assert (await repairs())[2] == []
    monkeypatch.setattr(h, "get_client", lambda: kept)
    # The client the check of the writers' rows takes by default.
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    (version,) = await _history([PRIOR])
    assert (version.record_id, version.version, version.field_states) == (
        PRIOR,
        "2",
        {"rating": "value"},
    )
    reader[0] = LabelScope(targets=("team",), unheld={"team": (_REMOVAL,)})
    assert await _history([PRIOR]) == []


async def test_a_history_under_postgres_serves_no_version_of_a_record_its_head_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record whose head the request may not read (`hidden_heads`): its versions may
    carry the defaults, as one published before its writer's row took a removal does, so
    memory.record.history reads none of them."""
    from server.memory.app import records as h

    asked: list[Any] = []

    async def hidden_heads(org: str, namespace: str, ids: list[str]) -> set[str]:
        asked.append((org, namespace, ids))
        return set(ids)

    def no_client() -> Any:
        raise AssertionError("no version is read")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_records, "hidden_heads", hidden_heads)
    monkeypatch.setattr(h, "get_client", no_client)
    assert await _history([PRIOR]) == []
    assert asked == [("acme", "team", [PRIOR])]


async def test_a_history_under_postgres_drops_only_the_records_whose_heads_hide_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of two records, one whose head the request may not read (`hidden_heads`): the
    versions and field rows of the other are read and served. Fails when one hidden head
    empties the whole read."""
    from server.memory.app import records as h

    asked: list[list[str]] = []
    version = {"rid": NEW, "schema_name": "vendor", "memory_key": "vendor:globex"}
    version |= {"mid": "", "record_json": "{}", "status": "active", "version": "5"}
    version |= {"identity_agent": "bot", "user_id": "-", "session_id": "-"}

    async def hidden_heads(org: str, namespace: str, ids: list[str]) -> set[str]:
        return {PRIOR}

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_k: Any) -> list[Any]:
            asked.append(params["ids"])
            return [version] if "memory_record_versions" in sql else []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_records, "hidden_heads", hidden_heads)
    monkeypatch.setattr(pg_records, "high_writers", _no_high_writers)
    monkeypatch.setattr(h, "get_client", _CH)
    rows = await _history([PRIOR, NEW])
    assert [(r.record_id, r.version) for r in rows] == [(NEW, "5")]
    assert asked == [[NEW], [NEW]]  # the versions, then their field rows


@pytest.mark.parametrize("spelled", [PRIOR.upper(), PRIOR.replace("-", ""), "{" + PRIOR + "}"])
async def test_a_history_under_postgres_hides_a_record_whatever_its_ids_spelling(
    monkeypatch: pytest.MonkeyPatch, spelled: str
) -> None:
    """A history asked for a hidden record by a spelling of its id other than the
    canonical text Postgres answers with reads none of its versions: `hidden_heads`
    matches the ids as UUIDs and answers the caller's own spelling. Fails when the check
    compares the spelling with Postgres's text, which keeps the id in the read."""
    from server.memory.app import records as h

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"team": (_REMOVAL,)})

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert UUID(PRIOR) in args[2]
        return [{"rid": PRIOR}]  # Postgres's text, lowercase and hyphenated

    def no_client() -> Any:
        raise AssertionError("no version is read")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(h, "get_client", no_client)
    assert await pg_records.hidden_heads("acme", "team", [spelled, NEW]) == {spelled}
    assert await _history([spelled]) == []


@pytest.mark.parametrize("read", ["heads_by_ids", "hidden_heads"])
async def test_a_read_of_heads_by_id_judges_each_by_its_writers_row(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """memory.record.query's hydration keeps to the heads the request may read, and the
    history's check finds those it may not: each tests the writer's memory head at the key
    under the request's label scope, as every other read of the heads does. With a scope
    that leaves out no row, the hydration reads every head and the check reads nothing."""
    statements: list[tuple[str, tuple[Any, ...]]] = []
    reader = [LabelScope(targets=("team",), unheld={"team": (_REMOVAL,)})]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        statements.append((sql, args))
        return []

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "fetch", fetch)
    await getattr(pg_records, read)("acme", "team", [PRIOR])
    ((sql, args),) = statements
    test = pg_records._WRITER_HIDDEN.split("{admits}")[0]
    assert test in sql and ("AND NOT " + test in sql) == (read == "heads_by_ids")
    assert args[:3] == ("acme", "team", [UUID(PRIOR)]) and len(args) > 3
    statements.clear()
    reader[0] = LabelScope(targets=("team",))
    await getattr(pg_records, read)("acme", "team", [PRIOR])
    assert [test in sql for sql, _ in statements] == ([False] if read == "heads_by_ids" else [])


async def test_the_holders_of_a_decision_key_are_the_heads_the_org_wide_scope_admits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The org-wide lookup of the namespaces holding a decision key's head leaves out a
    mirror's, a code store's and a derived shadow's heads, as the ClickHouse lookup's label
    condition does, and judges each head by its writer's memory head at the key under the
    request's org-wide label scope, as every other read of the heads does. With a scope
    that leaves out no row, it applies no writer test."""
    statements: list[tuple[str, tuple[Any, ...]]] = []
    asked: list[tuple[str, ...] | None] = []
    reader = [LabelScope(targets=None, unheld={"team": (_REMOVAL,)})]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append(targets)
        return replace(reader[0], targets=targets)

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        statements.append((sql, args))
        return [{"namespace": "peer"}]

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "fetch", fetch)
    key = "decision:" + "0" * 16
    assert await pg_records.namespaces_holding("acme", "decision", key, limit=11) == ["peer"]
    ((sql, args),) = statements
    test = pg_records._WRITER_HIDDEN.split("{admits}")[0]
    assert asked == [None]
    assert "r.namespace !~ " in sql and "AND NOT " + test in sql
    assert args[:4] == ("acme", "decision", key, 11) and _REMOVAL in str(args[4:])
    statements.clear()
    reader[0] = LabelScope(targets=None)
    await pg_records.namespaces_holding("acme", "decision", key, limit=11)
    ((sql, args),) = statements
    assert "r.namespace !~ " in sql and test not in sql


# ---------------------------------------------------------------- memory.record.write


async def _vendor_schema(org: str, ns: str, name: str) -> dict[str, Any]:
    return {"schema_id": str(UUID(int=7)), "status": "active"}


async def _vendor_fields(org: str, ns: str, sid: str) -> list[dict[str, Any]]:
    """A `vendor` schema keyed by `name`, with a `rating`."""
    field = {"field_type": "string", "required": False, "enum_values": []}
    return [
        {**field, "field_name": "name", "identity": True},
        {**field, "field_name": "rating", "identity": False},
    ]


@pytest.fixture
def record_write(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """memory.record.write under Postgres on a `vendor` schema keyed by `name`: the store's
    write, its anonymous write and the send recorded, and ClickHouse refused."""
    from server.memory.app import records as h

    seen: dict[str, Any] = {"sent": []}

    async def write(build: Any, **kw: Any) -> str:
        seen["write"] = kw
        prior = pg_records.Prior(
            # Filed under the write's own user: a fold keeps no other user's values.
            _record(PRIOR, record_id=PRIOR, user_id="-", record_json=json.dumps({"rating": "4"})),
            [{**_field(PRIOR, field_type="string"), "value_string": "4"}],
        )
        seen["written"] = build(prior, 10, label_scope.head_defaults())
        return "job", seen["written"], seen.get("retired", False)

    async def write_anonymous(written: pg_records.Written) -> str:
        seen["written"] = written
        return "anonymous job"

    async def send_held(job: Any, **made: Any) -> None:
        seen["sent"].append((job, made))

    def no_clickhouse() -> Any:
        raise AssertionError("a record write under Postgres sends ClickHouse nothing itself")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(h, "_schema_by_name", _vendor_schema)
    monkeypatch.setattr(h, "_schema_fields", _vendor_fields)
    monkeypatch.setattr(h, "get_client", no_clickhouse)
    monkeypatch.setattr(pg_records, "write", write)
    monkeypatch.setattr(pg_records, "write_anonymous", write_anonymous)
    monkeypatch.setattr(record_publish, "send_held", send_held)
    return seen


def _write_input(**over: Any) -> Any:
    from server.memory.api.models_records import MemoryRecordWriteInput

    values: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "schema_name": "vendor",
        "agent": "agent-1",
        "fields": {"name": "Acme"},
    }
    values |= over
    values["fields"] = {k: {"value": v} for k, v in values["fields"].items()}
    return MemoryRecordWriteInput(**values)


async def test_a_keyed_write_folds_onto_the_head_and_the_writer_sends_its_job(
    record_write: dict[str, Any],
) -> None:
    """The fold runs on the head the store read under the key's lock: an empty incoming
    field keeps the head's value, and its field row is carried. The answer names the new
    record once its own send is in."""
    from server.memory.app import records as h

    out = await h.handle_memory_record_write(_write_input(fields={"name": "Acme", "rating": ""}))
    kw = record_write["write"]
    assert (kw["org"], kw["namespace"], kw["schema_name"]) == ("acme", "team", "vendor")
    assert kw["memory_key"] == out.memory_key and kw["retire_unless_live"] is False
    assert kw["writer"] == ("agent-1", "-", "-")
    written = record_write["written"]
    assert json.loads(written.record["record_json"]) == {"name": "Acme", "rating": "4"}
    assert {f["field_name"]: f["value_string"] for f in written.fields}["rating"] == "4"
    assert written.record["version"] == 10 and written.record["record_id"] == out.record_id
    assert out.superseded_record_id == PRIOR and not out._retired
    assert record_write["sent"] == [("job", {"record_id": out.record_id})]


# A removal the writer's row at the key carries, which a reader may not hold.
_REMOVAL = "hr#3:default_label"


def _label_with(*removals: str) -> dict[str, Any]:
    """A writer's memory row's label as `_WRITER_LABEL` reads it: `removals`, and nothing
    else."""
    return dict.fromkeys(label_scope.HEAD_COLUMNS) | {"reach_removed": list(removals)}


async def test_a_record_any_op_writes_is_published_with_its_writers_row_label(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A direct memory.record.write, which names no removals, over another writer's
    unlabelled head with another rating. Under Postgres the writer's memory row at the key
    carries a label, and reads judge the head by that row. Fails when the record or its
    field rows go to ClickHouse without that label, where memory.record.query judges each
    row by its own columns, or when the fold quotes the record in a conflict row, which
    every reader of the namespace reads."""
    from server.memory.app import records as h

    sent: list[jobs.Job] = []

    async def send_held(job: jobs.Job, **made: Any) -> None:
        sent.append(job)

    monkeypatch.setattr(h, "_schema_by_name", _vendor_schema)
    monkeypatch.setattr(h, "_schema_fields", _vendor_fields)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(record_publish, "send_held", send_held)
    head = _replaced_head(record_json=json.dumps({"name": "Acme", "rating": "4"}))
    own = _ROW_LABEL | {"label_set_id": Decimal(9)}
    _transaction(monkeypatch, _WriteConn(written, head=head, own=own))
    out = await h.handle_memory_record_write(_write_input(fields={"name": "Acme", "rating": "5"}))
    assert out.superseded_record_id == PRIOR and out.fold["changed"]
    (closed, record), fields, conflicts = pg_records.decode_payload(_jsonb(sent[0].payload))
    assert record["record_id"] == out.record_id
    assert label_scope.carried(record) == _ROW_LABEL
    assert {f["field_name"] for f in fields} == {"name", "rating"}
    dependent = label_scope.DEPENDENT_COLUMNS
    assert [label_scope.carried(f, dependent) for f in fields] == 2 * [
        {"label_set_id": 9, "reach_removed": ["hr#3:default_label"]}
    ]
    assert conflicts == [] and out.conflicts == 0


# How the memory row of a head's writer at the key is `high`: not at all, in the
# authority's head, or in a version ClickHouse holds.
_HIGH = ["", "authority head", "clickhouse version"]


def _high_head(monkeypatch: pytest.MonkeyPatch, written: list[Any], high: str) -> list[Any]:
    """A write transaction over a rated head of WRITER, with the rating's field row,
    whose memory row at the key is `high` as `high` says (`_HIGH`). Returns the identity
    keys the write asked ClickHouse for the versions of."""
    asked: list[Any] = []

    async def high_versions(org: str, namespace: str, keys: Any) -> set[Any]:
        asked.extend(keys)
        return set(keys) if high == "clickhouse version" else set()

    monkeypatch.setattr(pg_records, "high_identity_keys", high_versions)
    head = _replaced_head(record_json=json.dumps({"name": "Acme", "rating": "4"}))
    conn = _WriteConn(written, head=head, fields=[_stored_field()], high=high == "authority head")
    _transaction(monkeypatch, conn)
    return asked


@pytest.mark.parametrize("high", _HIGH)
async def test_a_write_over_a_record_of_a_high_memory_answers_an_empty_fold_under_postgres(
    monkeypatch: pytest.MonkeyPatch, written: list[Any], high: str
) -> None:
    """A memory.record.write under Postgres over a head with another rating, whose writer's
    memory row at the key is `high` in the authority's head, as the write's own head
    statement reads it (`_WRITER_HIGH`), in a version ClickHouse holds, which the write
    asks before its transaction, or in neither. Over a head of neither, the fold names
    the changed field with both values and stores a conflict row. Over the other two it
    answers the empty fold of a first write and stores no conflict row. Fails when the
    answer of a write over such a head, or what it stores beside the record, follows the
    rating it sends."""
    from server.memory.app import records as h

    async def send_held(job: jobs.Job, **made: Any) -> None:
        return None

    monkeypatch.setattr(h, "_schema_by_name", _vendor_schema)
    monkeypatch.setattr(h, "_schema_fields", _vendor_fields)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(record_publish, "send_held", send_held)
    asked = _high_head(monkeypatch, written, high)
    out = await h.handle_memory_record_write(_write_input(fields={"name": "Acme", "rating": "5"}))
    # The one statement that reads that row's sensitivity is the write's own head read.
    (read,) = [s[1] for s in _statements(written) if pg_records._WRITER_HIGH in s[1]]
    assert "FROM loom.records r" in read
    assert asked == [(*WRITER, out.memory_key)]
    if high:
        assert (out.fold, out.conflicts) == ({}, 0)
    else:
        assert out.fold["changed"] == [{"field": "rating", "prior": "4", "incoming": "5"}]
        assert out.conflicts == 1


@pytest.mark.parametrize("high", _HIGH[1:])
@pytest.mark.parametrize("own", [False, True], ids=["another writer", "own record"])
async def test_a_write_by_another_writer_keeps_no_value_of_a_high_memorys_head_under_postgres(
    monkeypatch: pytest.MonkeyPatch, written: list[Any], own: bool, high: str
) -> None:
    """A memory.record.write under Postgres that sends no rating, over a rated head of a
    `high` memory (`_HIGH`), by the head's writer or by another. The record another
    writer publishes holds no rating: reads judge it by its own writer's row. The record
    of the head's own writer keeps the rating. Either write answers the empty fold and
    counts the one field it states; the head's own writer's names the head as the record
    it superseded, and another writer's names none. Fails when another writer's record
    holds the rating, when the answer names the field or counts it, or when another
    writer's answer names the head."""
    from server.memory.app import records as h

    sent: list[jobs.Job] = []

    async def send_held(job: jobs.Job, **made: Any) -> None:
        sent.append(job)

    monkeypatch.setattr(h, "_schema_by_name", _vendor_schema)
    monkeypatch.setattr(h, "_schema_fields", _vendor_fields)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(record_publish, "send_held", send_held)
    _high_head(monkeypatch, written, high)
    # The head's writer is agent-1 for the user u1.
    writer = {"user_id": "u1"} if own else {}
    out = await h.handle_memory_record_write(_write_input(fields={"name": "Acme"}, **writer))
    records_sent, _fields, conflicts = pg_records.decode_payload(_jsonb(sent[0].payload))
    (record,) = [r for r in records_sent if r["record_id"] == out.record_id]
    kept = {"name": "Acme", "rating": "4"} if own else {"name": "Acme"}
    assert json.loads(record["record_json"]) == kept and conflicts == []
    assert (out.fold, out.conflicts, out.field_count) == ({}, 0, 1)
    assert out.superseded_record_id == (PRIOR if own else "")


@pytest.mark.parametrize("high", _HIGH[1:])
async def test_a_write_over_another_writers_head_of_a_high_memory_answers_as_a_first_write(
    monkeypatch: pytest.MonkeyPatch, written: list[Any], high: str
) -> None:
    """A memory.record.write under Postgres by another writer, at a key that holds no
    head and then over a rated head of a `high` memory (`_HIGH`). Both answer the same
    reply apart from the record's id: no superseded record, the empty fold and no
    conflict. Sent with a version the key does not hold, both are refused with the same
    409, which names no current version. The write over the head replaces it all the
    same. Fails when the reply names the head in `superseded_record_id`, or when the
    refusal names its version."""
    from server.core.errors import PreconditionFailedError
    from server.memory.app import records as h

    async def send_held(job: jobs.Job, **made: Any) -> None:
        return None

    monkeypatch.setattr(h, "_schema_by_name", _vendor_schema)
    monkeypatch.setattr(h, "_schema_fields", _vendor_fields)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(record_publish, "send_held", send_held)
    rated = {"name": "Acme", "rating": "5"}
    replies: list[dict[str, Any]] = []
    refusals: list[dict[str, Any]] = []
    for held in (False, True):
        if held:
            _high_head(monkeypatch, written, high)
        else:
            _transaction(monkeypatch, _WriteConn(written))
        with pytest.raises(PreconditionFailedError) as refused:
            await h.handle_memory_record_write(_write_input(fields=rated, if_record_version="7"))
        refusals.append(refused.value.to_detail())
        out = await h.handle_memory_record_write(
            _write_input(fields=rated, if_record_version="absent")
        )
        replies.append(out.model_dump(exclude={"record_id"}))
    assert refusals[0] == refusals[1] and refusals[0]["current_version"] == ""
    assert replies[0] == replies[1]
    assert (replies[0]["superseded_record_id"], replies[0]["fold"]) == ("", {})
    # The head is deleted once, by the write over it.
    assert len([s for s in _statements(written) if s[1] == pg_records._DELETE_HEAD]) == 1


def _heads_in_turn(
    monkeypatch: pytest.MonkeyPatch, written: list[Any], heads: list[dict[str, Any]]
) -> tuple[list[Any], list[jobs.Job]]:
    """A memory.record.write under Postgres at a key whose head was agent-9's when the
    write asked ClickHouse of its writer, and whose transactions then read `heads` under
    the key's lock, one each, in turn. ClickHouse holds no `high` version of any writer's
    memory row. Returns the writers and keys the write asked ClickHouse of, and the jobs
    it sent."""
    from server.memory.app import records as h

    sent: list[jobs.Job] = []
    asked: list[Any] = []

    async def send_held(job: jobs.Job, **made: Any) -> None:
        sent.append(job)

    async def no_high_version(org: str, namespace: str, keys: Any) -> set[Any]:
        asked.extend(keys)
        return set()

    async def earlier_writer(org: str, namespace: str, schema_name: str, keys: Any) -> list[Any]:
        return [(key, "agent-9", "-", "-") for key in keys]

    conn = _WriteConn(written)

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[_WriteConn]:
        # The key's head as each transaction finds it.
        conn.head = heads.pop(0)
        yield conn
        conn.log.append("commit")

    monkeypatch.setattr(h, "_schema_by_name", _vendor_schema)
    monkeypatch.setattr(h, "_schema_fields", _vendor_fields)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(record_publish, "send_held", send_held)
    monkeypatch.setattr(pg_records, "head_writers", earlier_writer)
    monkeypatch.setattr(pg_records, "high_identity_keys", no_high_version)
    return asked, sent


async def test_a_write_asks_of_a_head_stored_since_it_asked_before_it_folds_onto_it(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A memory.record.write under Postgres at a key whose head another writer stored
    after the write asked ClickHouse of the key's head writer: under the key's lock it
    reads a head of WRITER, of whose memory row it asked nothing. It ends that
    transaction with nothing written, asks of WRITER and runs the transaction once more.
    Over the same head, no version of whose writer's row is `high`, the fold names the
    changed field with both values and stores its conflict row. Fails when a write that
    waited on the key's lock behind another writer's first record loses its fold and its
    conflict row, or folds onto a head of a writer it asked nothing of."""
    from server.memory.app import records as h

    rated = _replaced_head(record_json=json.dumps({"name": "Acme", "rating": "4"}))
    heads = [rated, rated]
    asked, sent = _heads_in_turn(monkeypatch, written, heads)
    out = await h.handle_memory_record_write(_write_input(fields={"name": "Acme", "rating": "5"}))
    assert asked == [("agent-9", "-", "-", out.memory_key), (*WRITER, out.memory_key)]
    # Two transactions, and the first wrote nothing.
    first = written[: written.index("commit")]
    assert written.count("commit") == 2 and heads == []
    assert [s[0] for s in _statements(first) if "loom.records r" not in s[1]] == ["execute"] * 2
    assert len([s for s in _statements(written) if s[1] == pg_records._DELETE_HEAD]) == 1
    _records, _fields, conflicts = pg_records.decode_payload(_jsonb(sent[0].payload))
    assert out.fold["changed"] == [{"field": "rating", "prior": "4", "incoming": "5"}]
    assert out.conflicts == 1 and [c["field_name"] for c in conflicts] == ["rating"]


async def test_a_write_that_twice_reads_a_head_it_asked_nothing_of_answers_a_retryable_503(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A memory.record.write under Postgres whose two transactions each read, under the
    key's lock, a head of a writer it asked ClickHouse nothing of: WRITER's, then
    agent-7's. It asks of WRITER after the first. After the second it asks no more and
    answers what a lock wait past `pg_commit_lock_timeout_ms` answers, a 503 to send
    again after a second. Each transaction ends at its read of the head: none reads a
    field row, deletes or stores a head or holds a `record.publish` job, and nothing is
    sent. Fails when the write folds onto, or replaces, a head of a writer it asked
    nothing of."""
    import asyncpg

    from server.memory.app import records as h

    rated = json.dumps({"name": "Acme", "rating": "4"})
    heads = [
        _replaced_head(record_json=rated),
        _replaced_head(record_json=rated, identity_agent="agent-7"),
    ]
    asked, sent = _heads_in_turn(monkeypatch, written, heads)
    key = "vendor:acme"
    write = _write_input(fields={"name": "Acme", "rating": "5"}, memory_key=key)
    with pytest.raises(pg.PostgresUnavailableError) as refused:
        await h.handle_memory_record_write(write)
    with pytest.raises(pg.PostgresUnavailableError) as waited:
        pg._raise_if_unavailable(asyncpg.exceptions.LockNotAvailableError("lock timeout"))
    assert refused.value.to_detail() == waited.value.to_detail()
    assert (refused.value.status_code, refused.value.headers()) == (503, {"Retry-After": "1"})
    assert asked == [("agent-9", "-", "-", key), (*WRITER, key)]
    assert written.count("commit") == 2 and heads == []
    # Each transaction bounds its lock waits, takes the key's lock and reads the head.
    assert [s[0] for s in _statements(written)] == ["execute", "execute", "fetchrow"] * 2
    assert all("FROM loom.records r" in s[1] for s in _statements(written) if s[0] == "fetchrow")
    assert sent == []


async def test_a_write_whose_read_of_the_head_writers_versions_fails_opens_no_transaction(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A memory.record.write under Postgres over a rated head, whose read of the versions
    ClickHouse holds of the head's writer's memory row fails (`_high_versions`), then the
    same write once that read answers. The first raises the read's own error, as the
    transport answers any failed ClickHouse read: no transaction opens, so no head is
    replaced and no `record.publish` job is held or sent. The second replaces the head
    and sends its job. Fails when a write folds onto a head whose writer's versions it
    could not read, or changes a row before that read."""
    from server.core.errors import BackendUnavailableError
    from server.memory.app import records as h

    sent: list[jobs.Job] = []
    down = BackendUnavailableError("ClickHouse did not answer")
    answers: list[Any] = [down, set()]

    async def send_held(job: jobs.Job, **made: Any) -> None:
        sent.append(job)

    async def versions(org: str, namespace: str, keys: Any) -> set[Any]:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return set(answer)

    monkeypatch.setattr(h, "_schema_by_name", _vendor_schema)
    monkeypatch.setattr(h, "_schema_fields", _vendor_fields)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(record_publish, "send_held", send_held)
    monkeypatch.setattr(pg_records, "high_identity_keys", versions)
    head = _replaced_head(record_json=json.dumps({"name": "Acme", "rating": "4"}))
    _transaction(monkeypatch, _WriteConn(written, head=head, fields=[_stored_field()]))
    rated = _write_input(fields={"name": "Acme", "rating": "5"})
    with pytest.raises(BackendUnavailableError) as failed:
        await h.handle_memory_record_write(rated)
    assert failed.value is down
    # No lock taken, no version drawn, no statement and no commit; nothing to send.
    assert written == [] and sent == []
    out = await h.handle_memory_record_write(rated)
    assert out.superseded_record_id == PRIOR and written.count("commit") == 1
    for statement in (pg_records._DELETE_HEAD, pg_records._INSERT_HEAD):
        assert len([s for s in _statements(written) if s[1] == statement]) == 1
    (job,) = sent
    assert job.kind == pg_records.KIND and answers == []


@pytest.mark.parametrize(
    ("schema", "heads", "asked_of"),
    [
        ("vendor", [("agent-9", "-", "-")], [("agent-9", "-", "-")]),
        ("hypothesis", [("agent-9", "-", "-"), WRITER], [WRITER]),
        ("hypothesis", [("agent-9", "-", "-")], []),
        ("hypothesis", [], []),
    ],
    ids=["the key's head", "the writer's own head", "another writer's head alone", "no head"],
)
async def test_a_write_asks_clickhouse_of_the_writers_whose_head_it_may_replace(
    monkeypatch: pytest.MonkeyPatch, schema: str, heads: list[Any], asked_of: list[Any]
) -> None:
    """What a record write under Postgres asks ClickHouse before its transaction
    (`_high_versions`): the versions of the memory row of each writer whose head it may
    replace at the key. That is the writer of the key's head, or for a schema that keeps
    a record for each writer, the writer's own where it holds a head. A first record of
    such a schema, beside another writer's or at a key with no head, asks of no writer.
    Fails when a write that replaces no head asks ClickHouse of a writer before its
    transaction."""
    asked: list[Any] = []

    async def head_writers(org: str, namespace: str, schema_name: str, keys: Any) -> list[Any]:
        return [(key, *writer) for key in keys for writer in heads]

    async def no_high_version(org: str, namespace: str, keys: Any) -> set[Any]:
        asked.extend(keys)
        return set()

    monkeypatch.setattr(pg_records, "head_writers", head_writers)
    monkeypatch.setattr(pg_records, "high_identity_keys", no_high_version)
    versions = await pg_records._high_versions("acme", "team", schema, "k", WRITER)
    assert asked == [(*writer, "k") for writer in asked_of]
    assert versions == dict.fromkeys(asked_of, False)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_reader_a_removal_leaves_out_reads_no_version_of_a_record_written_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """Two writes of one key under Postgres, each with the removal its writer's row carries
    (`removals`): the second reads the first as its head, with that row's label. Their jobs
    land on the production tables, and memory.record.history judges each version by its
    own label columns. Fails when a version, the first record as written or its close, is
    published without the removal: a reader who does not hold it would read the record."""
    from server.memory.app import records as h

    kept = KeptCH(
        tmp_path,
        ddl("memory_records"),
        ddl("memory_record_versions"),
        view("memory_record_versions_mv"),
        ddl("memory_record_fields"),
        # The versions of the writers' rows the history judges a record by: none here.
        ddl("memory_versions"),
    )
    reader = [LabelScope(targets=("team",))]
    sent: list[jobs.Job] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    async def send_held(job: jobs.Job, **made: Any) -> None:
        sent.append(job)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(h, "_schema_by_name", _vendor_schema)
    monkeypatch.setattr(h, "_schema_fields", _vendor_fields)
    monkeypatch.setattr(h, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(record_publish, "send_held", send_held)
    conn = _WriteConn(written, own=_label_with(_REMOVAL))
    _transaction(monkeypatch, conn)
    first = await h.write_record(_write_input(fields={"name": "Acme"}), removals=[_REMOVAL])
    # The head Postgres now holds, read with its writer's row's label.
    conn.head = _inserted_head(written) | _label_with(_REMOVAL)
    rated = _write_input(fields={"name": "Acme", "rating": "5"})
    second = await h.write_record(rated, removals=[_REMOVAL])
    assert second.superseded_record_id == first.record_id
    for table, rows in [p async for p in pg_records.publish_rows(sent, 100)]:
        await kept.insert(table, rows)
    monkeypatch.setattr(h, "get_client", lambda: kept)
    # Each version judged by its own label alone: no head hides the records here.
    monkeypatch.setattr(pg_records, "hidden_heads", _no_hidden_heads)
    monkeypatch.setattr(pg_records, "high_writers", _no_high_writers)
    ids = [first.record_id, second.record_id]

    holder = await _history(ids)
    assert sorted((r.record_id, r.status) for r in holder) == sorted(
        [(first.record_id, "active"), (first.record_id, "superseded")]
        + [(second.record_id, "active")]
    )
    reader[0] = LabelScope(targets=("team",), unheld={"team": (_REMOVAL,)})
    assert await _history(ids) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_record_written_over_after_its_writers_row_lost_a_removal_keeps_it_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A record written while its writer's memory row carries a removal, then written over
    once that row has lost it (a declassification): the new record is published without
    the removal, and the close of the first with it, the label the first was published
    with, which its head stores. Their jobs land on the production tables, where
    memory.record.history judges each version by its own label columns. Fails when the
    close takes the row's label as it is at the second write: a reader the removal leaves
    out would read the first record's closed version."""
    from server.memory.app import records as h

    kept = KeptCH(
        tmp_path,
        ddl("memory_records"),
        ddl("memory_record_versions"),
        view("memory_record_versions_mv"),
        ddl("memory_record_fields"),
        # The versions of the writers' rows the history judges a record by: none here.
        ddl("memory_versions"),
    )
    reader = [LabelScope(targets=("team",))]
    sent: list[jobs.Job] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    async def send_held(job: jobs.Job, **made: Any) -> None:
        sent.append(job)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(h, "_schema_by_name", _vendor_schema)
    monkeypatch.setattr(h, "_schema_fields", _vendor_fields)
    monkeypatch.setattr(h, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(record_publish, "send_held", send_held)
    conn = _WriteConn(written, own=_label_with(_REMOVAL))
    _transaction(monkeypatch, conn)
    first = await h.write_record(_write_input(fields={"name": "Acme"}))
    # The row loses the removal: the head is read with the row's label as it is now.
    conn.own = _label_with()
    conn.head = _inserted_head(written) | _label_with()
    second = await h.write_record(_write_input(fields={"name": "Acme", "rating": "5"}))
    assert second.superseded_record_id == first.record_id
    for table, rows in [p async for p in pg_records.publish_rows(sent, 100)]:
        await kept.insert(table, rows)
    monkeypatch.setattr(h, "get_client", lambda: kept)
    # Each version judged by its own label alone: no head hides the records here.
    monkeypatch.setattr(pg_records, "hidden_heads", _no_hidden_heads)
    monkeypatch.setattr(pg_records, "high_writers", _no_high_writers)
    ids = [first.record_id, second.record_id]

    holder = await _history(ids)
    assert sorted((r.record_id, r.status) for r in holder) == sorted(
        [(first.record_id, "active"), (first.record_id, "superseded")]
        + [(second.record_id, "active")]
    )
    reader[0] = LabelScope(targets=("team",), unheld={"team": (_REMOVAL,)})
    left_out = await _history(ids)
    assert [(r.record_id, r.status) for r in left_out] == [(second.record_id, "active")]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_record_query_serves_no_record_to_a_reader_its_writers_row_leaves_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """memory.record.query with no time field, under Postgres: its scan of
    `memory_records` judges each row by its own label columns, and the heads it then reads
    from Postgres by id take no label check. The record is written with
    `retire_unless_live` and names no removals, as a requirement, hypothesis or experiment
    op writes one while its row's publication is pending, under a writer's memory row that
    carries one. A reader who does not hold it first waits at the namespace's delivery
    barrier, which this test admits, since the scan also judges the records by their
    writers' memory rows in ClickHouse. Fails when the record lands in ClickHouse without
    the removal: that reader would be served the record."""
    from server.memory.api.models_records import MemoryRecordQueryInput
    from server.memory.app import records as h
    from server.memory.app.search import pg_validation

    kept = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        ddl("memory_records"),
        ddl("memory_record_fields"),
    )
    reader = [LabelScope(targets=("team",))]
    sent: list[jobs.Job] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    async def send_held(job: jobs.Job, **made: Any) -> None:
        sent.append(job)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(h, "_schema_by_name", _vendor_schema)
    monkeypatch.setattr(h, "_schema_fields", _vendor_fields)
    monkeypatch.setattr(h, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(record_publish, "send_held", send_held)
    _transaction(monkeypatch, _WriteConn(written, own=_label_with(_REMOVAL)))
    out = await h.write_record(_write_input(fields={"name": "Acme"}), retire_unless_live=True)
    for table, rows in [p async for p in pg_records.publish_rows(sent, 100)]:
        await kept.insert(table, rows)
    ((record,), _, _) = pg_records.decode_payload(_jsonb(sent[0].payload))
    head = {
        "rid": out.record_id,
        "mid": None,
        **{c: record[c] for c in ("schema_name", "memory_key", "record_json", "source_class")},
        **{c: record[c] for c in ("valid_at", "valid_to", "updated_at")},
        "version": str(record["version"]),
    }

    async def heads_by_ids(
        org: str, namespace: str, ids: list[str]
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
        return [head for rid in ids if rid == out.record_id], {}

    async def admitted(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(pg_records, "heads_by_ids", heads_by_ids)
    monkeypatch.setattr(pg_validation, "admit_review_rows", admitted)
    monkeypatch.setattr(h, "get_client", lambda: kept)
    query = MemoryRecordQueryInput(org="acme", namespace="team", schema_name="vendor")
    served = await h.handle_memory_record_query(query)
    assert [r.record_id for r in served.rows] == [out.record_id]
    reader[0] = LabelScope(targets=("team",), unheld={"team": (_REMOVAL,)})
    assert (await h.handle_memory_record_query(query)).rows == []


async def test_a_kind_rows_write_retires_a_record_its_writer_no_longer_holds(
    record_write: dict[str, Any],
) -> None:
    from server.memory.app import records as h

    record_write["retired"] = True
    out = await h.write_record(_write_input(user_id="u1", session_id="s1"), retire_unless_live=True)
    kw = record_write["write"]
    assert kw["writer"] == ("agent-1", "u1", "s1") and kw["retire_unless_live"] is True
    assert out._retired


async def test_a_failed_send_answers_the_op_pending_and_a_kind_op_its_record(
    monkeypatch: pytest.MonkeyPatch, record_write: dict[str, Any]
) -> None:
    """memory.record.write answers PUBLICATION_PENDING; a decision or kind op gets the
    written record back, so its edges, supersedes and status still follow the write."""
    from server.core import pg_lease
    from server.memory.app import records as h

    async def pending(job: Any, **made: Any) -> None:
        raise pg_lease.PublicationPending(**made)

    monkeypatch.setattr(record_publish, "send_held", pending)
    with pytest.raises(pg_lease.PublicationPending):
        await h.handle_memory_record_write(_write_input())
    out = await h.write_record(_write_input(), raise_pending=False)
    assert out.record_id == record_write["written"].record["record_id"]
    assert out.superseded_record_id == PRIOR


async def test_a_write_with_no_key_commits_its_rows_alone(
    monkeypatch: pytest.MonkeyPatch, record_write: dict[str, Any]
) -> None:
    from server.memory.app import records as h

    async def unkeyed(*a: Any, **k: Any) -> list[dict[str, Any]]:
        field = {"field_type": "string", "required": False, "enum_values": []}
        return [{**field, "field_name": "rating", "identity": False}]

    monkeypatch.setattr(h, "_schema_fields", unkeyed)
    out = await h.handle_memory_record_write(_write_input(fields={"rating": "5"}))
    assert out.key_source == "anonymous" and "write" not in record_write
    assert record_write["written"].record["memory_key"] == ""
    assert record_write["sent"] == [("anonymous job", {"record_id": out.record_id})]


@pytest.mark.parametrize("over", [{"memory_key": "k\x00"}, {"agent": "a\ud800"}])
async def test_a_key_or_identity_postgres_cannot_store_is_refused_before_any_statement(
    record_write: dict[str, Any], over: dict[str, Any]
) -> None:
    from server.core.errors import ValidationError
    from server.memory.app import records as h

    with pytest.raises(ValidationError):
        await h.handle_memory_record_write(_write_input(**over))
    assert "write" not in record_write and record_write["sent"] == []
