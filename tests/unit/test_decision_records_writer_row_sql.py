"""The active decision records a request reads (`records.active_decision_records`), and the
versions it reads by id (`records.decision_record_versions`), judged by their writer's memory
row at the key: on clickhouse-local against `loom.memory_records` and `loom.memory` as
schema.sql has them, and under Postgres with the history read on clickhouse-local.

The record each key is judged by (`records.judged_record_labels`), which a report's stored
figures leave out when it carries a label, carries its writer's row's label the same way.

A decision record carries the removals its writer's row had when the record was written. The
row can take one after that without the record being written again: a `memory.set` under the
writer's identity stores the union of its own label and the revised version's, and writes no
record. The decision reads (decision trust, the worklist's people fields, the conflict list's
decision people, an answer's decision versions) then must not serve the active record to a
reader that the row's removal leaves out, as the Postgres reads judge a head by that row
(`pg_records._hidden`): the row's newest version, of any type and deleted or not. A record
whose writer has no row at the key (`memory.record.write` alone) is judged by its own label,
and so is a superseded version, as a closed version is. A record is judged by its own label
besides: a declassification rewrites the row alone.

The reads that feed on those serve no hidden record in their place: the view of a decision
the knowledge reads serve (`decision_targets.reader_view`) reads no text from the key's
history while the key holds an active record, and the records leg of `memory.search`
(`side_legs._search_memory_records`) judges a record by its writer's row as the decision
reads do."""

from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import decision_targets
from server.memory.app.decision_targets import ReaderView
from server.memory.app.retrieval.side_legs import _search_memory_records
from server.memory.domain.search_types import SearchQuery
from server.memory.store import pg_records, records
from server.memory.store.records import JudgedRecord
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "policies"
ENTRY = "finance#1:everyone"
ALICE, BOB, CAROL = ("bot", "alice", "-"), ("bot", "bob", "-"), ("bot", "carol", "-")
DAN, ERIN, FRANK = ("bot", "dan", "-"), ("bot", "erin", "-"), ("bot", "frank", "-")
RECORD_COLUMNS = (
    "org, namespace, schema_name, memory_key, record_id, identity_agent, user_id, session_id, "
    "status, version, record_json, reach_removed, tombstoned_at"
)
SCENARIO = "deploy window"
TEXT = f'{{"scenario": "{SCENARIO}", "outcome": "ship on Friday"}}'
ROW_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version, "
    "tombstoned_at, reach_removed"
)


class _Row(NamedTuple):
    key: str
    writer: tuple[str, str, str]
    version: int
    removed: tuple[str, ...] = ()
    memory_type: str = "decision"
    deleted: bool = False


def _rid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _deleted(deleted: bool) -> str:
    return "toDateTime('2000-01-01 00:00:00')" if deleted else "NULL"


# Each key's one active record, written with no removal but Frank's.
RECORDS = {
    "k1": (1, ALICE),
    "k2": (2, BOB),
    "k3": (3, CAROL),
    "k4": (4, DAN),
    "k5": (5, ERIN),
    "k6": (7, FRANK),
}
# Alice's version at k1 that her active record superseded, written with no removal.
SUPERSEDED = 6
ROWS = [
    # The writer's row took the removal after its record was written.
    _Row("k1", ALICE, 1),
    _Row("k1", ALICE, 2, (ENTRY,)),
    # No removal on either.
    _Row("k2", BOB, 1),
    # The row took the removal after its record was written and lost it since: its newest
    # version is judged.
    _Row("k3", CAROL, 1, (ENTRY,)),
    _Row("k3", CAROL, 2),
    # No row at the key: the record is judged by its own label.
    # A rewrite under another type that took the removal, then a delete of it.
    _Row("k5", ERIN, 1),
    _Row("k5", ERIN, 2, (ENTRY,), memory_type="fact", deleted=True),
    # The record was written with the removal, and the row lost it since (a
    # declassification rewrites the row alone): the record's own label still hides it.
    _Row("k6", FRANK, 1, (ENTRY,)),
    _Row("k6", FRANK, 2),
]
KEYS = sorted(RECORDS)
EVERY_ID = sorted(_rid(n) for n in (*(n for n, _ in RECORDS.values()), SUPERSEDED))


def _record(
    key: str,
    n: int,
    writer: tuple[str, str, str],
    status: str = "active",
    removed: tuple[str, ...] = (),
    *,
    version: int = 0,
    deleted: bool = False,
) -> str:
    """Record `n`'s version `version` (else `n`)."""
    agent, user_id, session_id = writer
    return (
        f"('{ORG}', '{NS}', 'decision', '{key}', '{_rid(n)}', '{agent}', '{user_id}', "
        f"'{session_id}', '{status}', {version or n}, '{TEXT}', {list(removed)!r}, "
        f"{_deleted(deleted)})"
    )


def _row(r: _Row) -> str:
    agent, user_id, session_id = r.writer
    return (
        f"('{ORG}', '{NS}', '{agent}', '{user_id}', '{session_id}', '{r.key}', "
        f"'{r.memory_type}', 'v', {r.version}, {_deleted(r.deleted)}, {list(r.removed)!r})"
    )


def _setup(without: tuple[tuple[str, str, str], ...] = ()) -> tuple[str, ...]:
    """The records and rows, but those of the writers `without`."""
    versions = [
        *(
            (writer, _record(key, n, writer, removed=(ENTRY,) if writer == FRANK else ()))
            for key, (n, writer) in RECORDS.items()
        ),
        (ALICE, _record("k1", SUPERSEDED, ALICE, "superseded")),
    ]
    kept = [sql for writer, sql in versions if writer not in without]
    rows = [_row(r) for r in ROWS if r.writer not in without]
    return (
        ddl("memory_records"),
        ddl("memory"),
        ddl("memory_versions"),
        f"INSERT INTO loom.memory_records ({RECORD_COLUMNS}) VALUES {', '.join(kept)}",
        f"INSERT INTO loom.memory ({ROW_COLUMNS}) VALUES {', '.join(rows)}",
    )


SETUP = _setup()


def _reader(monkeypatch: pytest.MonkeyPatch, unheld: tuple[str, ...]) -> None:
    """The request reads as a reader whose label condition does not hold `unheld`."""

    async def scope_of(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=tuple(sorted(targets)), unheld={NS: unheld} if unheld else {})

    monkeypatch.setattr(label_scope, "scope", scope_of)


async def _served(monkeypatch: pytest.MonkeyPatch, unheld: tuple[str, ...]) -> list[str]:
    """The keys whose active record that reader is served."""
    _reader(monkeypatch, unheld)
    got = await records.active_decision_records(ORG, NS, KEYS, ch=LocalCH(*SETUP))  # type: ignore[arg-type]
    return sorted(r.memory_key for r in got)


async def _versions(monkeypatch: pytest.MonkeyPatch, unheld: tuple[str, ...]) -> list[str]:
    """The versions that reader is served of those it names by key and id."""
    _reader(monkeypatch, unheld)
    refs = [*((key, _rid(n)) for key, (n, _) in RECORDS.items()), ("k1", _rid(SUPERSEDED))]
    got = await records.decision_record_versions(ORG, NS, refs, ch=LocalCH(*SETUP))  # type: ignore[arg-type]
    return sorted(r.record_id for r in got)


@needs_clickhouse
async def test_a_record_is_hidden_with_the_writer_row_that_took_a_removal_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails while the read judges each record by its own label: the reader would be
    served Alice's record at k1 and Erin's at k5, whose rows it is not served. Frank's
    record at k6 keeps the removal its row lost."""
    assert await _served(monkeypatch, (ENTRY,)) == ["k2", "k3", "k4"]


@needs_clickhouse
async def test_an_active_version_read_by_id_is_hidden_with_its_writer_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alice's and Erin's active versions are left out, and Frank's by its own label; the
    version Alice's active record superseded is judged by its own label, as a closed
    version is."""
    assert await _versions(monkeypatch, (ENTRY,)) == [_rid(n) for n in (2, 3, 4, SUPERSEDED)]


@needs_clickhouse
async def test_a_record_read_with_its_writers_label_carries_the_row_it_is_judged_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `writer_labels` each record carries the label columns of its writer's newest
    version at the key that the label condition admits, of any type and deleted or not
    (Erin's deleted fact at k5 carries the removal), which the run's record takes of a
    record a reader is served, and none for a writer with no row there (Dan at k4). Under
    a reader that leaves the removal out, the row of each record served is the row the
    read judged it by (`writer_hidden`), and the records are those the read without it
    serves."""
    _reader(monkeypatch, ())
    local = LocalCH(*SETUP)
    got = await records.active_decision_records(ORG, NS, KEYS, writer_labels=True, ch=local)  # type: ignore[arg-type]
    assert {r.memory_key: r.writer_label for r in got} == {
        "k1": (0, (ENTRY,)),
        "k2": (0, ()),
        "k3": (0, ()),
        "k4": None,
        "k5": (0, (ENTRY,)),
        "k6": (0, ()),
    }
    _reader(monkeypatch, (ENTRY,))
    held = await records.active_decision_records(ORG, NS, KEYS, writer_labels=True, ch=local)  # type: ignore[arg-type]
    assert {r.memory_key: r.writer_label for r in held} == {
        "k2": (0, ()),
        "k3": (0, ()),
        "k4": None,
    }
    assert sorted(r.memory_key for r in held) == await _served(monkeypatch, (ENTRY,))


@needs_clickhouse
async def test_the_record_a_key_is_judged_by_carries_its_writer_rows_label_and_its_own() -> None:
    """`judged_record_labels`, read whatever the request reads, says a record carries a
    label by its writer's row and by its own, as the reads judge it, so a report's stored
    figures leave out Alice's and Erin's decisions as they leave out their rows, and
    Frank's, which the reads leave out by its own label though his row lost the removal;
    Dan's record, with no row, by its own label."""
    judged = await records.judged_record_labels(ORG, NS, KEYS, ch=LocalCH(*SETUP))  # type: ignore[arg-type]
    assert judged == {
        key: JudgedRecord(_rid(n), key in ("k1", "k5", "k6")) for key, (n, _) in RECORDS.items()
    }


async def _mentor_count(unheld: tuple[str, ...], setup: tuple[str, ...] = SETUP) -> int:
    """The insights mentor's count of the namespace's active records
    (`ProfileReads.active_records`) for a reader whose label condition does not hold
    `unheld`."""
    from server.insights.store.mentor import ProfileReads

    reads = ProfileReads(
        ORG,
        NS,
        "bot",
        86400,
        ops=dict.fromkeys(("sets", "gets", "searches", "packs", "reads"), ()),
        limits=dict.fromkeys(("ttl", "large", "huge", "advisory", "clip", "episodic_chars"), 1),
        scope=LabelScope(targets=(NS,), unheld={NS: unheld} if unheld else {}),
        ch=LocalCH(*setup),  # type: ignore[arg-type]
    )
    return await reads.active_records()


@needs_clickhouse
async def test_the_mentor_counts_no_record_whose_writer_row_the_reader_does_not_read() -> None:
    """Fails while the mentor's count judges a record by its own label alone: the reader
    would count Alice's record at k1 and Erin's at k5, whose rows it is not served, and the
    count would tell their rows from no rows. It answers as a world without those rows and
    their records answers; a reader that holds the removal counts every active record."""
    assert await _mentor_count((ENTRY,)) == 3
    assert await _mentor_count((ENTRY,), _setup(without=(ALICE, ERIN))) == 3
    assert await _mentor_count(()) == len(RECORDS)


@needs_clickhouse
async def test_a_reader_who_holds_the_removal_reads_every_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _served(monkeypatch, ()) == KEYS
    assert await _versions(monkeypatch, ()) == EVERY_ID


@needs_clickhouse
async def test_under_postgres_a_hidden_head_is_not_read_from_the_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres the head read leaves out Alice's head, whose row the request is not
    served (`pg_records._served`), and the history holds its version active too: the read
    of the versions no head holds leaves it out, on the first read and on a retry, which
    reads no head. Bob's version is his head; the superseded one is read from the
    history."""
    alice, bob, older = _rid(1), _rid(2), _rid(SUPERSEDED)
    history = LocalCH(
        ddl("memory_record_versions"),
        "INSERT INTO loom.memory_record_versions "
        "(org, namespace, schema_name, memory_key, record_id, identity_agent, user_id, "
        "session_id, status, version) VALUES "
        f"('{ORG}', '{NS}', 'decision', 'k1', '{alice}', 'bot', 'alice', '-', 'active', 1), "
        f"('{ORG}', '{NS}', 'decision', 'k1', '{older}', 'bot', 'alice', '-', 'active', 1), "
        f"('{ORG}', '{NS}', 'decision', 'k1', '{older}', 'bot', 'alice', '-', 'superseded', 2)",
    )
    asked: list[list[str]] = []

    async def heads_of_pairs(org: str, ns: str, schema: str, pairs: Any) -> list[Any]:
        head = {"rid": bob, "memory_key": "k2", "record_json": "{}", "valid_at": None}
        return [head | {"created_at": datetime(2026, 1, 1)} | _writer(BOB)]

    async def hidden_heads(org: str, ns: str, record_ids: Any) -> set[str]:
        asked.append(sorted(record_ids))
        return {alice} & set(record_ids)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_records, "heads_of_pairs", heads_of_pairs)
    monkeypatch.setattr(pg_records, "hidden_heads", hidden_heads)
    refs = [("k1", alice), ("k2", bob), ("k1", older)]
    found = await records.decision_record_versions(ORG, NS, refs, ch=history)  # type: ignore[arg-type]
    assert sorted(r.record_id for r in found) == sorted([bob, older])
    again = await records.decision_record_versions(ORG, NS, refs, ch=history, heads=False)  # type: ignore[arg-type]
    assert [r.record_id for r in again] == [older]
    assert asked == [sorted([alice, older]), sorted([alice, bob, older])]


def _writer(writer: tuple[str, str, str]) -> dict[str, str]:
    return dict(zip(("identity_agent", "user_id", "session_id"), writer, strict=True))


async def _hits(
    setup: tuple[str, ...], unheld: tuple[str, ...], user_id: str | None = None
) -> list[str]:
    """The records the records leg of `memory.search` serves a reader whose label
    condition does not hold `unheld`, of a query of the records' words, bounded to the
    user `user_id` when one is given."""
    q = SearchQuery(
        org=ORG,
        namespace=NS,
        scope="private",
        agent="bot",
        user_id=user_id,
        embedding_model="m",
        query_vec=[],
        top_k=10,
        query_text=SCENARIO,
        label=LabelScope(targets=(NS,), unheld={NS: unheld} if unheld else {}),
    )
    hits = await _search_memory_records(LocalCH(ddl("memory_record_fields"), *setup), q)
    return sorted(h.source_resource_id for h in hits)


@needs_clickhouse
async def test_the_search_records_leg_answers_as_it_would_without_the_hidden_rows() -> None:
    """Fails while the records leg judges a record by its own label alone: the reader
    would find Alice's and Erin's records by their words, whose rows it is not served.
    Two worlds that differ by the rows that reader is not served, with the records written
    as their copies, answer it the same; a reader that holds the removal finds every
    active record."""
    found = await _hits(SETUP, (ENTRY,))
    assert found == [_rid(n) for n in (2, 3, 4)]
    assert await _hits(_setup(without=(ALICE, ERIN)), (ENTRY,)) == found
    assert await _hits(SETUP, ()) == sorted(_rid(n) for n, _ in RECORDS.values())


@needs_clickhouse
async def test_the_search_records_leg_bounded_to_a_user_judges_that_users_records() -> None:
    """Bounded to one user, the leg's term over the writers' rows leaves its answer as it
    is: a search bounded to Alice finds none of her records, her active one hidden by her
    row, and one bounded to Bob finds his."""
    assert await _hits(SETUP, (ENTRY,), user_id="alice") == []
    assert await _hits(SETUP, (ENTRY,), user_id="bob") == [_rid(2)]


# A decision key, whose one active record is Alice's, written with no removal; her row at
# the key took the removal since, and Bob holds a row at it with no record of his own.
K = "decision:" + "a" * 16


def _decision_setup(
    versions: tuple[str, ...] = (_record(K, 1, ALICE),),
    rows: tuple[_Row, ...] = (_Row(K, ALICE, 1), _Row(K, ALICE, 2, (ENTRY,)), _Row(K, BOB, 1)),
) -> tuple[str, ...]:
    """`K`'s record versions, in both record tables, and its rows."""
    return (
        ddl("memory_records"),
        ddl("memory_record_versions"),
        ddl("memory"),
        ddl("memory_versions"),
        f"INSERT INTO loom.memory_records ({RECORD_COLUMNS}) VALUES {', '.join(versions)}",
        f"INSERT INTO loom.memory_record_versions ({RECORD_COLUMNS}) VALUES {', '.join(versions)}",
        f"INSERT INTO loom.memory ({ROW_COLUMNS}) VALUES {', '.join(map(_row, rows))}",
    )


async def _view(
    monkeypatch: pytest.MonkeyPatch,
    unheld: tuple[str, ...],
    setup: tuple[str, ...] = _decision_setup(),
) -> ReaderView:
    """The decision at `K` as a reader of the whole namespace that holds the grant, and
    whose label condition does not hold `unheld`, is served it."""
    _reader(monkeypatch, unheld)

    async def granted(org: str, namespace: str, role: Any) -> bool:
        return True

    local = LocalCH(*setup)
    monkeypatch.setattr(decision_targets, "row_in_scope", granted)
    monkeypatch.setattr(records, "_default_client", lambda: local)
    found = await decision_targets.reader_view(ORG, [(NS, K)], scope=WHOLE_NAMESPACE)
    return found[(NS, K)]


@needs_clickhouse
async def test_a_decision_hidden_with_its_writer_row_is_not_read_from_its_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails while the view of a decision reads the key's newest record from its history
    when the read of the active records left that record out: a reader served Bob's row
    and not Alice's would read Alice's scenario and outcome. It is served the decision as
    readable with no record text; a reader that holds the removal reads Alice's."""
    assert await _view(monkeypatch, (ENTRY,)) == ReaderView(True)
    assert (await _view(monkeypatch, ())).scenario == SCENARIO


@needs_clickhouse
async def test_under_postgres_a_decision_whose_head_is_hidden_is_not_read_from_its_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres the head read leaves out Alice's head, whose row the reader is not
    served (`pg_records._served`), and the history holds her record active: the view
    serves no text of it."""

    async def kind_heads(org: str, ns: str, schema: str, keys: Any, *, tag: str) -> list[Any]:
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_records, "kind_heads", kind_heads)
    assert await _view(monkeypatch, (ENTRY,)) == ReaderView(True)


@needs_clickhouse
async def test_a_decision_whose_records_are_all_closed_is_read_from_its_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision its writer deleted holds no active record: the delete writes its
    record's newest version tombstoned, so the history's newest record is not active, and
    the view serves that record's text under a narrowing scope."""
    closed = _decision_setup(
        (_record(K, 1, ALICE), _record(K, 1, ALICE, "tombstoned", version=2, deleted=True)),
        (_Row(K, ALICE, 1), _Row(K, ALICE, 2, deleted=True)),
    )
    view = await _view(monkeypatch, (ENTRY,), closed)
    assert (view.readable, view.scenario, view.stage) == (True, SCENARIO, "")
