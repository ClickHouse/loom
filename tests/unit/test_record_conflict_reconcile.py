"""The reconcile worker's step over `loom.memory_record_conflicts`: a conflict row older
than the grace that names a record neither `loom.memory_records` nor
`loom.memory_record_versions` holds at the row's key is deleted, by the statement the
decision purge deletes its records' conflict rows with, and every other conflict row
stays, as do the rows of an org that takes no work or that an absorb begun here brings.
The cases that seed rows run the worker's pass as real SQL on clickhouse-local."""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import absorbs_here, org_registry
from server.core import ch as core_ch
from server.core.ch_params import FIELD_BYTES, format_bind_value
from server.memory.store import decision_purge as purge
from server.memory.store import record_conflicts
from server.memory.workers import orphan_vector_reconcile as worker
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.ch_fake import RecordingCH

needs_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

ORG, HELD_ORG, NS = "o", "held", "team"
KEY = "decision:aaaaaaaaaaaaaaaa~0123456789abcdef"
OTHER_KEY = "decision:bbbbbbbbbbbbbbbb~0123456789abcdef"
THIRD_KEY = "decision:cccccccccccccccc~0123456789abcdef"
PERSON: purge.Identity = ("planner", "u1", "-")
CONFLICTS = "loom.memory_record_conflicts"
# The worker's clock, its grace, and a conflict row's time on either side of the grace.
NOW = datetime(2026, 6, 1, 12, 0, 0)
GRACE = 600
AGED = NOW - timedelta(seconds=GRACE + 1)
YOUNG = NOW - timedelta(seconds=GRACE - 1)
# An absorb begun here, by the key of its record.
ABSORB = f"{absorbs_here.ABSORB_PREFIX}source-deployment:absorbed"
# The tables the pass reads: the record tables with the view that fills the history, the
# conflict rows, the absorbs begun here, and the memory and embedding tables of its vector
# steps, left empty.
_SETUP = (
    *clickhouse_local.EMBEDDINGS,
    *(
        clickhouse_local.ddl(table)
        for table in (
            "memory",
            "memory_records",
            "memory_record_versions",
            "memory_record_conflicts",
            "move_partitions",
            "deployment_moves",
        )
    ),
    clickhouse_local.view("memory_record_versions_mv"),
)
# The other tables the decision purge's `delete_rows` sends a statement to for a key that
# holds a record id and no memory id.
_PURGE_SETUP = (
    *(
        clickhouse_local.ddl(table)
        for table in (
            "memory_record_fields",
            "memory_doc_stats",
            "memory_reinforcement",
            "memory_folds",
        )
    ),
    clickhouse_local.ddl_less_vector_codec("memory_chunks"),
)


class _CountingCH(clickhouse_local.KeptCH):
    """KeptCH that keeps each `DELETE` it is sent."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.deletes: list[str] = []

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        if sql.startswith("DELETE FROM"):
            self.deletes.append(sql)
        return await super().execute(sql, params, **kw)


def _record(
    key: str,
    record_id: str,
    writer: purge.Identity = purge.EXTRACTOR,
    *,
    org: str = ORG,
) -> dict[str, Any]:
    agent, user_id, session_id = writer
    return {
        "org": org,
        "namespace": NS,
        "schema_name": "decision",
        "memory_key": key,
        "record_id": record_id,
        "identity_agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "record_json": '{"outcome": "We retry three times."}',
        "version": 1,
    }


def _conflict(
    version: int,
    key: str,
    prior: str,
    incoming: str,
    at: datetime = AGED,
    org: str = ORG,
) -> dict[str, Any]:
    """A conflict row as the write of a kind's record stores one: both records' values
    of a field and their ids, detected at `at`. Each row names a field of its own, so no
    two share a sort key and none replaces another."""
    return {
        "org": org,
        "namespace": NS,
        "schema_name": "decision",
        "memory_key": key,
        "field_name": f"outcome_{version}",
        "prior_value": '"We retry three times."',
        "incoming_value": '"We retry twice."',
        "prior_record_id": prior,
        "incoming_record_id": incoming,
        "detected_at": at,
        "version": version,
    }


async def _seed_conflicts(
    ch: clickhouse_local.KeptCH, sides: Mapping[str, tuple[Any, ...]]
) -> None:
    """One conflict row for each of `sides` (its key, its prior record, its incoming
    record, then its time and org where they differ), at the version of its position."""
    await ch.insert(CONFLICTS, [_conflict(i, *side) for i, side in enumerate(sides.values())])


async def _conflicts_left(ch: clickhouse_local.KeptCH, sides: Mapping[str, Any]) -> list[str]:
    """The names in `sides` of the conflict rows the table holds."""
    left = await ch.query_all(f"SELECT version FROM {CONFLICTS} ORDER BY version")
    return [list(sides)[int(r["version"])] for r in left]


def _ids(n: int) -> list[str]:
    return [str(uuid.uuid4()) for _ in range(n)]


@pytest.fixture
def pass_of(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Runs one pass of the worker on a client at `NOW`, under the grace, with the keys it
    may take and the orgs that take no work (None: this process may pick nothing)."""

    async def run(
        ch: Any, *, limit: int = 500, refused: Collection[str] | None = (), at: datetime = NOW
    ) -> worker.OrphanReconcileResult:
        async def work_refused() -> list[str] | None:
            return None if refused is None else sorted(refused)

        monkeypatch.setattr(org_registry, "work_refused", work_refused)
        monkeypatch.setattr(worker, "naive_utc_now", lambda: at)
        monkeypatch.setattr(settings, "orphan_vector_reconcile_grace_seconds", GRACE)
        monkeypatch.setattr(settings, "orphan_vector_reconcile_max_keys_per_pass", limit)
        return await worker.run_pass(ch=ch)

    return run


def _counts(res: worker.OrphanReconcileResult) -> tuple[int, int, int]:
    """What a pass counted of conflict rows: the keys it found, the records they name that
    no record table holds, and the keys it deleted those rows of."""
    return res.conflict_keys_seen, res.conflict_records_seen, res.conflict_keys_cleared


@needs_clickhouse
async def test_a_pass_deletes_the_conflict_rows_naming_a_record_no_table_holds_and_no_other(
    tmp_path: Path, pass_of: Any
) -> None:
    """Conflict rows at a key that holds two records and the history of a third, some
    naming a record neither record table holds. The pass deletes each row that names such
    a record, as the prior or the incoming one, and keeps the row between two held
    records, the row whose record only the history holds, the row younger than the grace
    and the row of an org that takes no work. The young row goes at the pass after its
    grace and the other org's row once the org takes work, so each stayed for that reason
    alone. Fails when a row naming a record no table holds is left, when a row both of
    whose records are held is taken, when the history does not count as holding a record,
    and when the grace or the orgs that take no work are not applied."""
    held, gone = _ids(2), _ids(2)
    history, other, young, theirs, their_gone = _ids(5)
    ch = clickhouse_local.KeptCH(tmp_path, *_SETUP)
    await ch.insert(
        "loom.memory_records",
        [
            *(_record(KEY, i) for i in held),
            _record(OTHER_KEY, other),
            _record(OTHER_KEY, theirs, org=HELD_ORG),
        ],
    )
    await ch.insert("loom.memory_record_versions", [_record(KEY, history)])
    sides: dict[str, tuple[Any, ...]] = {
        "both records gone": (KEY, gone[0], gone[1]),
        "the prior record gone": (KEY, gone[0], held[0]),
        "the incoming record gone": (KEY, held[1], gone[1]),
        "both records held": (KEY, held[0], held[1]),
        "a record only the history holds": (KEY, history, held[0]),
        "younger than the grace": (OTHER_KEY, young, other, YOUNG),
        "of an org that takes no work": (OTHER_KEY, theirs, their_gone, AGED, HELD_ORG),
    }
    await _seed_conflicts(ch, sides)
    res = await pass_of(ch, refused=[HELD_ORG])
    assert res.errors == []
    assert await _conflicts_left(ch, sides) == list(sides)[3:]
    assert _counts(res) == (1, 2, 1)
    res = await pass_of(ch, refused=[HELD_ORG], at=NOW + timedelta(seconds=2))
    assert await _conflicts_left(ch, sides) == [*list(sides)[3:5], list(sides)[6]]
    assert _counts(res) == (1, 1, 1)
    res = await pass_of(ch, at=NOW + timedelta(seconds=2))
    assert await _conflicts_left(ch, sides) == list(sides)[3:5]
    assert (res.errors, _counts(res)) == ([], (1, 1, 1))


@needs_clickhouse
async def test_a_conflict_row_naming_a_record_the_purge_deleted_goes_at_the_next_pass(
    tmp_path: Path, pass_of: Any
) -> None:
    """The decision purge's `delete_rows` deletes a key's record and the conflict rows
    naming it. A conflict row at the key that names the deleted record, which neither
    record table holds, goes at the worker's pass, which keeps the row between the other
    writer's two records and those records. Fails when the row naming the deleted record
    is left, or when the pass takes a row whose records the tables hold."""
    mine, *theirs = _ids(3)
    ch = clickhouse_local.KeptCH(tmp_path, *_SETUP, *_PURGE_SETUP)
    await ch.insert(
        "loom.memory_records",
        [_record(KEY, mine), *(_record(KEY, i, PERSON) for i in theirs)],
    )
    sides = {
        "the purged record and the first held one": (KEY, mine, theirs[0]),
        "two records of another writer": (KEY, theirs[0], theirs[1]),
        "the purged record and the second held one": (KEY, mine, theirs[1]),
    }
    await ch.insert(CONFLICTS, [_conflict(i, *side) for i, side in enumerate(sides.values())][:2])
    read = await purge.record_ids(ORG, NS, [KEY], ch=ch)
    assert read == {KEY: {mine}}
    await purge.delete_rows(ORG, NS, [KEY], {}, sorted(read[KEY]), ch=ch)
    assert await _conflicts_left(ch, sides) == ["two records of another writer"]
    await ch.insert(CONFLICTS, [_conflict(2, *sides["the purged record and the second held one"])])
    assert await purge.record_ids(ORG, NS, [KEY], ch=ch) == {}
    res = await pass_of(ch)
    assert res.errors == []
    assert await _conflicts_left(ch, sides) == ["two records of another writer"]
    left = await ch.query_all("SELECT DISTINCT toString(record_id) AS id FROM loom.memory_records")
    assert {str(r["id"]) for r in left} == set(theirs)


@needs_clickhouse
async def test_a_pass_takes_the_keys_its_limit_allows_and_a_pass_with_none_left_deletes_nothing(
    tmp_path: Path, pass_of: Any
) -> None:
    """Three keys each hold a conflict row naming a record no table holds, and the pass
    may take two keys. The first pass deletes the rows of the first two keys in key order,
    the second those of the third, and the third pass finds none and sends no delete.
    Fails when a pass takes more keys than its limit, when a key past the limit is never
    reached, or when a pass with no such row left sends a delete."""
    kept = _ids(1)
    ch = _CountingCH(tmp_path, *_SETUP)
    await ch.insert("loom.memory_records", [_record(KEY, kept[0])])
    sides = {
        "first key": (KEY, _ids(1)[0], kept[0]),
        "second key": (OTHER_KEY, *_ids(2)),
        "third key": (THIRD_KEY, *_ids(2)),
    }
    await _seed_conflicts(ch, sides)
    res = await pass_of(ch, limit=2)
    assert await _conflicts_left(ch, sides) == ["third key"]
    assert (res.errors, _counts(res)) == ([], (2, 3, 2))
    res = await pass_of(ch, limit=2)
    assert await _conflicts_left(ch, sides) == []
    assert (res.errors, _counts(res)) == ([], (1, 2, 1))
    sent = len(ch.deletes)
    res = await pass_of(ch, limit=2)
    assert (res.errors, _counts(res), len(ch.deletes)) == ([], (0, 0, 0), sent)


@needs_clickhouse
async def test_a_record_held_elsewhere_is_not_held_at_the_rows_key(
    tmp_path: Path, pass_of: Any
) -> None:
    """Three records are held only away from the conflict rows that name them: at another
    key, in another namespace and under another schema. Neither table holds them at the
    rows' org, namespace, schema and key, so the pass deletes the three rows, and keeps
    the row between two records held at the key. Fails when a record held at another key,
    namespace or schema counts as held at the row's."""
    held = _ids(2)
    other_key, other_ns, other_schema = _ids(3)
    ch = clickhouse_local.KeptCH(tmp_path, *_SETUP)
    await ch.insert(
        "loom.memory_records",
        [
            *(_record(KEY, i) for i in held),
            _record(OTHER_KEY, other_key),
            {**_record(KEY, other_ns), "namespace": "other"},
            {**_record(KEY, other_schema), "schema_name": "requirement"},
        ],
    )
    sides = {
        "a record held at another key": (KEY, other_key, held[0]),
        "a record held in another namespace": (KEY, other_ns, held[0]),
        "a record held under another schema": (KEY, held[1], other_schema),
        "both records held at the key": (KEY, held[0], held[1]),
    }
    await _seed_conflicts(ch, sides)
    res = await pass_of(ch)
    assert (res.errors, _counts(res)) == ([], (1, 3, 1))
    assert await _conflicts_left(ch, sides) == ["both records held at the key"]


@needs_clickhouse
async def test_a_younger_row_goes_with_an_older_row_naming_the_same_record(
    tmp_path: Path, pass_of: Any
) -> None:
    """Two conflict rows at a key name one record no table holds, one older than the
    grace and one younger, and a third, younger row names another such record. The pass
    deletes both rows naming the first record, as its delete is by key and record id, and
    leaves the third until its own grace has passed. Fails when the younger row naming a
    record an older row names is left, or when a record only a younger row names is
    taken."""
    held = _ids(2)
    gone, young = _ids(2)
    ch = clickhouse_local.KeptCH(tmp_path, *_SETUP)
    await ch.insert("loom.memory_records", [_record(KEY, i) for i in held])
    sides = {
        "older than the grace": (KEY, gone, held[0]),
        "younger, naming the same record": (KEY, held[1], gone, YOUNG),
        "younger, naming another record": (KEY, young, held[0], YOUNG),
    }
    await _seed_conflicts(ch, sides)
    res = await pass_of(ch)
    assert (res.errors, _counts(res)) == ([], (1, 1, 1))
    assert await _conflicts_left(ch, sides) == ["younger, naming another record"]
    res = await pass_of(ch, at=NOW + timedelta(seconds=2))
    assert (res.errors, _counts(res)) == ([], (1, 1, 1))
    assert await _conflicts_left(ch, sides) == []


@needs_clickhouse
async def test_a_key_naming_more_records_than_a_row_of_the_read_carries_is_cleared_over_passes(
    tmp_path: Path, pass_of: Any
) -> None:
    """One key holds conflict rows each between a held record and a record of its own that
    no table holds, 100 more such records than one row of the read carries (`IDS_A_KEY`).
    The first pass deletes the rows naming the records its read carried, the second the
    other 100, and the third finds none. Fails when the records past the first row's are
    never read, or when a pass deletes a row naming a record its read did not carry."""
    carried, more = record_conflicts.IDS_A_KEY, 100
    (held,) = _ids(1)
    ch = clickhouse_local.KeptCH(tmp_path, *_SETUP)
    await ch.insert("loom.memory_records", [_record(KEY, held)])
    await ch.execute(
        f"INSERT INTO {CONFLICTS} (org, namespace, schema_name, memory_key, field_name,"
        " prior_record_id, incoming_record_id, detected_at, version)"
        " SELECT {org:String}, {ns:String}, 'decision', {key:String},"
        " concat('outcome_', toString(number)), {held:UUID}, generateUUIDv4(),"
        " {at:DateTime}, number FROM numbers({n:UInt32})",
        {"org": ORG, "ns": NS, "key": KEY, "held": held, "at": AGED, "n": carried + more},
    )

    async def left() -> int:
        return int((await ch.query_one(f"SELECT count() AS n FROM {CONFLICTS}"))["n"])

    res = await pass_of(ch)
    assert (res.errors, _counts(res), await left()) == ([], (1, carried, 1), more)
    res = await pass_of(ch)
    assert (res.errors, _counts(res), await left()) == ([], (1, more, 1), 0)
    res = await pass_of(ch)
    assert (res.errors, _counts(res)) == ([], (0, 0, 0))


@needs_clickhouse
async def test_the_orgs_take_turns_under_the_limit_of_a_pass(tmp_path: Path, pass_of: Any) -> None:
    """One org holds three keys whose conflict rows name records no table holds, an org
    that sorts after it holds one such key, and the pass may take two keys. The first pass
    takes the first key of each org, so the second org's key does not wait for the first
    org's three, and the second pass takes the first org's other two. Fails when a pass
    takes its keys in org order, every key of one org ahead of any key of the next."""
    ch = clickhouse_local.KeptCH(tmp_path, *_SETUP)
    sides = {
        "the first org's first key": (KEY, *_ids(2), AGED, "a"),
        "the first org's second key": (OTHER_KEY, *_ids(2), AGED, "a"),
        "the first org's third key": (THIRD_KEY, *_ids(2), AGED, "a"),
        "the second org's key": (KEY, *_ids(2)),
    }
    await _seed_conflicts(ch, sides)
    res = await pass_of(ch, limit=2)
    assert (res.errors, _counts(res)) == ([], (2, 4, 2))
    assert await _conflicts_left(ch, sides) == list(sides)[1:3]
    res = await pass_of(ch, limit=2)
    assert (res.errors, _counts(res)) == ([], (2, 4, 2))
    assert await _conflicts_left(ch, sides) == []


@needs_clickhouse
async def test_the_rows_of_an_org_an_absorb_brings_stay_until_the_absorb_lands(
    tmp_path: Path, pass_of: Any
) -> None:
    """An absorb begun here claims an org, whose conflict rows its copy attaches before
    the org's record rows, so a conflict row of the org names records no table holds. The
    pass leaves that row and deletes the like row of another org. Once the absorb's row as
    target reads `moved`, a pass deletes it. Fails when an org an absorb that has not
    landed brings is read, or when the org is still left out after the absorb landed."""
    ch = clickhouse_local.KeptCH(tmp_path, *_SETUP)
    table, partition = absorbs_here.ORGS_CLAIM
    claim = {
        "move_id": ABSORB,
        "table_name": table,
        "partition_id": partition,
        "source_parts": json.dumps(["absorbed"]),
        "copied_at": NOW,
    }
    await ch.insert("loom.move_partitions", [claim])
    sides = {
        "of an org an absorb brings": (KEY, *_ids(2), AGED, "absorbed"),
        "of another org": (KEY, *_ids(2)),
    }
    await _seed_conflicts(ch, sides)
    res = await pass_of(ch)
    assert (res.errors, _counts(res)) == ([], (1, 2, 1))
    assert await _conflicts_left(ch, sides) == ["of an org an absorb brings"]
    landed = {"move_id": ABSORB, "role": "target", "state": "moved", "updated_at": NOW}
    await ch.insert("loom.deployment_moves", [landed])
    res = await pass_of(ch)
    assert (res.errors, _counts(res)) == ([], (1, 2, 1))
    assert await _conflicts_left(ch, sides) == []


@needs_clickhouse
async def test_the_read_of_the_record_tables_is_bound_to_the_records_the_conflict_rows_name(
    tmp_path: Path, pass_of: Any
) -> None:
    """Both record tables hold 200,000 records at keys with no conflict row, one key holds
    a conflict row naming a record no table holds and another a row between two held
    records. The pass's read finds the first key, and sent again over the rows the pass
    left it reads a small part of the record tables' rows: the ranges of their sort key
    that hold the records a conflict row names. Fails when the read scans either record
    table whole."""
    records = 200_000
    ch = clickhouse_local.KeptCH(tmp_path, *_SETUP)
    await ch.execute(
        "INSERT INTO loom.memory_records (org, namespace, schema_name, memory_key, record_id,"
        " version) SELECT {org:String}, {ns:String}, 'decision', concat('note:', toString(number)),"
        " generateUUIDv4(), 1 FROM numbers({n:UInt32})",
        {"org": ORG, "ns": NS, "n": records},
    )
    gone, held, *pair = _ids(4)
    await ch.insert(
        "loom.memory_records", [_record(KEY, held), *(_record(OTHER_KEY, i) for i in pair)]
    )
    await ch.insert(CONFLICTS, [_conflict(0, KEY, gone, held), _conflict(1, OTHER_KEY, *pair)])
    reads: list[tuple[str, dict[str, Any]]] = []
    real = ch.query_all

    async def query_all(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> list[Any]:
        if f"FROM {CONFLICTS}" in sql:
            reads.append((sql, dict(params or {})))
        return await real(sql, params, **kw)

    ch.query_all = query_all  # type: ignore[method-assign]
    res = await pass_of(ch)
    assert (res.errors, _counts(res)) == ([], (1, 1, 1))
    ((sql, params),) = reads
    assert ch.rows_read(sql, params) < records // 4


def _found(rows: list[dict[str, Any]]) -> RecordingCH:
    """A client whose read of the conflict rows answers `rows` and whose other reads
    answer none."""
    return RecordingCH(strict=False).on(f"FROM {CONFLICTS}", rows)


async def test_the_pass_sends_the_purges_statement_once_a_namespace_as_a_decision_read(
    pass_of: Any,
) -> None:
    """The read finds two keys of one namespace and one of another. The pass sends one
    delete a namespace, each the text the decision purge deletes its records' conflict rows
    with, bound to that namespace's keys and record ids, and reads the rows as a decision
    statement at sequential consistency, older than the grace and within its limit. Fails
    when the worker's statement differs from the purge's, when a statement reaches another
    namespace's keys, and when the read runs outside the decision scope or without
    sequential consistency on a table that is not replicated."""
    a, b, c = _ids(3)
    scopes: list[bool] = []

    def rows(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        scopes.append(core_ch.decision_reads_var.get())
        return [
            {"org": ORG, "namespace": NS, "memory_key": OTHER_KEY, "record_ids": [b]},
            {"org": ORG, "namespace": NS, "memory_key": KEY, "record_ids": [c, a]},
            {"org": ORG, "namespace": "other", "memory_key": KEY, "record_ids": [b]},
        ]

    ch = RecordingCH(strict=False).on(f"FROM {CONFLICTS}", rows)
    res = await pass_of(ch, limit=7)
    assert (res.errors, _counts(res)) == ([], (3, 4, 3))
    (read,) = ch.statements(f"FROM {CONFLICTS}", kind="query_all")
    assert (read.params["before"], read.params["limit"]) == (NOW - timedelta(seconds=GRACE), 7)
    assert (scopes, read.settings) == ([True], {"select_sequential_consistency": 1})
    recorded = RecordingCH()
    await purge.delete_rows(ORG, NS, [KEY], {}, [a], ch=recorded)
    (of_purge,) = recorded.statements(CONFLICTS, kind="execute")
    sent = ch.statements(CONFLICTS, kind="execute")
    assert [s.sql for s in sent] == [of_purge.sql] * 2
    assert [(s.params["ns"], s.params["keys"], s.params["record_ids"]) for s in sent] == [
        (NS, sorted([KEY, OTHER_KEY]), sorted([a, b, c])),
        ("other", [KEY], [b]),
    ]
    assert {s.params["org"] for s in sent} == {ORG}


async def test_the_keys_and_ids_of_one_namespace_are_bound_a_form_field_at_a_time(
    pass_of: Any,
) -> None:
    """500 long keys of one namespace, and a key naming 3,000 records, exceed one form
    field: the pass sends them in statements whose key list and id list each fit one
    field, every key in a statement that binds each of its ids. Fails when a statement
    binds a list longer than a field carries, or when a key's id is bound in no statement
    that names the key."""
    long_keys = {"project/" + "x" * 400 + f"/{i}": _ids(1) for i in range(500)}
    many = {KEY: _ids(3000)}
    found = {**long_keys, **many}
    ch = _found(
        [
            {"org": ORG, "namespace": NS, "memory_key": key, "record_ids": ids}
            for key, ids in found.items()
        ]
    )
    res = await pass_of(ch, limit=501)
    assert (res.errors, _counts(res)) == ([], (501, 3500, 501))
    sent = ch.statements(CONFLICTS, kind="execute")
    assert len(sent) > 2
    for name in ("keys", "record_ids"):
        assert all(len(format_bind_value(s.params[name]).encode()) <= FIELD_BYTES for s in sent)
    bound = {(key, rid) for s in sent for key in s.params["keys"] for rid in s.params["record_ids"]}
    assert {(key, rid) for key, ids in found.items() for rid in ids} <= bound


async def test_a_failed_delete_of_one_namespace_is_counted_and_the_next_one_is_sent(
    pass_of: Any,
) -> None:
    """The delete of the first namespace fails. The pass records one error that names the
    namespace and the error's kind, none of its text, counts no key of it as cleared, and
    sends the delete of the next namespace. Fails when one namespace's failure ends the
    step, or when the error's text reaches the pass's result."""
    ch = _found(
        [
            {"org": ORG, "namespace": NS, "memory_key": KEY, "record_ids": _ids(1)},
            {"org": ORG, "namespace": "other", "memory_key": KEY, "record_ids": _ids(1)},
        ]
    )
    execute = ch.execute

    async def failing(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        if (params or {}).get("ns") == NS:
            raise RuntimeError("DELETE of secret-statement-text failed")
        return await execute(sql, params, **kw)

    ch.execute = failing  # type: ignore[method-assign]
    res = await pass_of(ch)
    assert res.errors == [f"conflicts {NS}: RuntimeError"]
    assert _counts(res) == (2, 2, 1)
    assert [s.params["ns"] for s in ch.statements(CONFLICTS, kind="execute")] == ["other"]


@pytest.mark.parametrize(
    "read",
    ["move_partitions", "FROM system.tables", f"FROM {CONFLICTS}"],
    ids=["the absorbs begun here", "a record table's engine", "the conflict rows"],
)
async def test_a_failed_read_of_the_step_deletes_nothing_and_the_pass_goes_on(
    pass_of: Any, read: str
) -> None:
    """One read of the step fails: of the absorbs begun here, of a record table's engine
    or of the conflict rows. The pass deletes no conflict row, records one error that
    names the step and the error's kind, none of its text, and goes on to its scan for
    orphaned vectors. Fails when the step deletes after a read it could not make, when
    the error's text reaches the pass's result, or when the failure ends the pass."""

    def down(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError("read of secret-statement-text failed")

    found = {"org": ORG, "namespace": NS, "memory_key": KEY, "record_ids": _ids(1)}
    ch = RecordingCH(strict=False).on(read, down).on(f"FROM {CONFLICTS}", [found])
    res = await pass_of(ch)
    assert (res.errors, _counts(res)) == (["conflicts: RuntimeError"], (0, 0, 0))
    assert ch.statements(CONFLICTS, kind="execute") == []
    assert len(ch.statements("LEFT ANTI JOIN", kind="query_all")) == 1


async def test_replicated_record_tables_are_synced_before_the_read(pass_of: Any) -> None:
    """Both record tables are on ReplicatedMergeTree, where a sequential read waits for
    no plain insert. The pass has the replica fetch each table's parts (`SYSTEM SYNC
    REPLICA ... LIGHTWEIGHT`) before it reads the conflict rows, and sends the read no
    sequential consistency; when a sync fails it reads no conflict row and deletes none.
    Fails when the read runs on a replica that was not synced, or after a sync that
    failed."""
    found = {"org": ORG, "namespace": NS, "memory_key": KEY, "record_ids": _ids(1)}
    replicated = [{"engine": "ReplicatedReplacingMergeTree"}]
    ch = _found([found]).on("FROM system.tables", replicated)
    res = await pass_of(ch)
    assert (res.errors, _counts(res)) == ([], (1, 1, 1))
    (read,) = ch.statements(f"FROM {CONFLICTS}", kind="query_all")
    assert "select_sequential_consistency" not in read.settings
    order = [s.sql for s in ch.statements() if s.sql.startswith("SYSTEM SYNC") or s is read]
    assert order == [
        "SYSTEM SYNC REPLICA loom.memory_records LIGHTWEIGHT",
        "SYSTEM SYNC REPLICA loom.memory_record_versions LIGHTWEIGHT",
        read.sql,
    ]

    ch = _found([found]).on("FROM system.tables", replicated)
    execute = ch.execute

    async def failing(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        if sql.startswith("SYSTEM SYNC REPLICA"):
            raise RuntimeError("the replica is read-only")
        return await execute(sql, params, **kw)

    ch.execute = failing  # type: ignore[method-assign]
    res = await pass_of(ch)
    assert (res.errors, _counts(res)) == (["conflicts: RuntimeError"], (0, 0, 0))
    assert ch.statements(CONFLICTS) == []


async def test_a_failed_vector_scan_does_not_hold_the_conflict_rows_back(pass_of: Any) -> None:
    """The scan for orphaned vectors fails, which ends the pass's vector steps. The
    conflict rows are still read and deleted, and the pass records the scan's error alone.
    Fails when the conflict step runs only after a scan that succeeded."""

    def down(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError("scan timed out")

    ch = _found([{"org": ORG, "namespace": NS, "memory_key": KEY, "record_ids": _ids(1)}]).on(
        "LEFT ANTI JOIN", down
    )
    res = await pass_of(ch)
    assert len(res.errors) == 1 and res.errors[0].startswith("scan: ")
    assert _counts(res) == (1, 1, 1)
    assert len(ch.statements(CONFLICTS, kind="execute")) == 1


async def test_a_process_that_may_pick_nothing_reads_no_conflict_row(pass_of: Any) -> None:
    """While this process may pick no org's work (`org_registry.work_refused` answers
    None), the pass neither reads the conflict rows nor deletes one, and records no error.
    Fails when the step reads or deletes without the orgs that take no work."""
    ch = _found([{"org": ORG, "namespace": NS, "memory_key": KEY, "record_ids": _ids(1)}])
    res = await pass_of(ch, refused=None)
    assert (res.errors, _counts(res)) == ([], (0, 0, 0))
    assert ch.statements(CONFLICTS) == []


async def test_the_orgs_left_out_are_bound_in_the_read(pass_of: Any) -> None:
    """The read leaves out the orgs that take no work and the orgs an absorb begun here
    brings in its own text, bound as one parameter, so none of their rows counts against
    the pass's limit. Fails when the orgs are filtered only after the read, or when an
    absorb's orgs are not among them."""
    claim = {"move_id": ABSORB, "orgs": json.dumps(["absorbed", "held-a"]), "source": ""}
    ch = _found([]).on("move_partitions", [claim])
    await pass_of(ch, refused=["held-b", "held-a"])
    (read,) = ch.statements(f"FROM {CONFLICTS}", kind="query_all")
    assert read.params["refused"] == ["absorbed", "held-a", "held-b"]
    assert "org NOT IN {refused:Array(String)}" in read.sql


def test_the_pass_reports_its_conflict_counts() -> None:
    """The pass's outcome names the three conflict counts beside the vector ones."""
    result = worker.OrphanReconcileResult(
        conflict_keys_seen=3, conflict_records_seen=5, conflict_keys_cleared=2
    )
    outcome = worker._outcome(result)
    assert (
        outcome["conflict_keys_seen"],
        outcome["conflict_records_seen"],
        outcome["conflict_keys_cleared"],
    ) == (3, 5, 2)
