"""memory.set over a key whose only live version is under the other name and hidden from its
caller: a version in the namespace's derived shadow of a label set the caller does not read.
The write stores its row in the namespace and answers as a write at a new key does, with the
same statements counted for the request, the same steps in its trace and the same audit
rows, whichever store holds the memory. The version is tombstoned after the answer, as the
process's work (`labels.supersede_hidden`): the request does not wait for it, and a tombstone
that fails is an operator's warning and nothing of the request's. The worlds are those of
`test_set_over_hidden_head.py`, run inside an HTTP request as the transport runs a call."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import label_scope, naming, request_work
from server.memory.app import write as write_mod
from server.memory.domain.conflicts import ConflictResult
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.store import MemoryRow
from server.memory.store.rows import build_memory_version_row, identity_key
from server.observability import write_trace
from server.settings import settings
from tests.unit.test_memory_set_after_answer import _new, _steps_ran, _under_postgres
from tests.unit.test_memory_set_verdict import _existing_row, _wire
from tests.unit.test_set_over_hidden_head import _key_holds, _logged, _World, _write

_SHADOW = naming.shadow_of("personal")
# A label set of the shadow the caller does not read.
_SET = 7
_LEFT = "a version under the other name was left"


def _other_name_version() -> MemoryRow:
    """The key's live version, under the namespace's derived shadow, hidden from the caller
    by its label set."""
    return _existing_row().model_copy(
        update={
            "memory_key": "release_day",
            "namespace": _SHADOW,
            "label_set_id": _SET,
            "input_namespaces": ["secret"],
        }
    )


def _caller_lacks_the_set(monkeypatch: pytest.MonkeyPatch, *, loaded: bool = True) -> None:
    """The caller reads no label set of the shadow. Unless `loaded`, the scope did not load
    the version's set (a capped shadow), so the split reads it by its id."""

    async def loader(_org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets,
            shadows={_SHADOW: frozenset()},
            loaded={_SHADOW: frozenset({_SET} if loaded else ())},
        )

    monkeypatch.setattr(label_scope, "_loader", loader)


def _hold(ch: Any, head: MemoryRow) -> None:
    """The ClickHouse fake holds `head` as its key's row, so a tombstone drawn over it lands."""
    row = build_memory_version_row(head)
    ch.heads[identity_key(row)] = row


async def _in_request(world: _World, calls: Any) -> None:
    with request_work.http_owner({}):
        await _write(world, calls)


async def _both_worlds(
    monkeypatch: pytest.MonkeyPatch,
    ch: Any,
    calls: Any,
    *,
    loaded: bool = True,
    before: Any = None,
) -> tuple[_World, _World]:
    """The same write over the hidden version under the other name, and at a new key, each
    in a request of its own, after a first write at a new key that fills the process's
    caches. Each step the request's write trace records is noted with the statements the
    request counted, as what reaches the request."""
    _caller_lacks_the_set(monkeypatch, loaded=loaded)
    held: list[MemoryRow] = []
    _key_holds(monkeypatch, held)
    running: list[_World] = []
    _logged(monkeypatch, ch, running)
    step_ended = write_trace._step_ended

    def traced(bag: Any, row: dict[str, Any]) -> None:
        running[0].sent.append(("step", row["step"], True))
        step_ended(bag, row)

    monkeypatch.setattr(write_trace, "_step_ended", traced)
    worlds = []
    for head in (None, _other_name_version(), None):
        held[:] = [head] if head is not None else []
        ch.heads.clear()
        if head is not None:
            _hold(ch, head)
        running[:] = [_World()]
        if before is not None:
            before(running[0])
        await asyncio.create_task(_in_request(running[0], calls))
        worlds.append(running[0])
    return worlds[1], worlds[2]


def _tombstoned(ch: Any) -> list[dict[str, Any]]:
    """The tombstones the store took of a version under the shadow."""
    return [
        row
        for table, rows in ch.inserts
        if table == "loom.memory"
        for row in rows
        if row["namespace"] == _SHADOW and row["tombstoned_at"] is not None
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("loaded", [True, False], ids=["loaded", "capped"])
async def test_a_write_over_a_hidden_version_under_the_other_name_counts_as_one_at_a_new_key(
    monkeypatch: pytest.MonkeyPatch, loaded: bool
) -> None:
    """Fails when the tombstone of the hidden version under the other name, its head read
    and its insert, or the read of a set the scope did not load, are statements the request
    counts or a step of its write trace (its `Server-Timing`, its ledger row and its trace
    would show work a write at a new key does not do), or when any field of the answer or
    any audit row differs. The version is still tombstoned: the key lives on in the row the
    write stored."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    hidden, new = await _both_worlds(monkeypatch, ch, calls, loaded=loaded)
    assert hidden.answer == new.answer and new.answer["conflict_verdict"] == "pending"
    assert hidden.counted() == new.counted()
    assert hidden.audit == new.audit
    [tombstone] = _tombstoned(ch)
    assert tombstone["source_trace"] == SUPERSEDED_TRACE
    assert ("insert", "loom.memory", False) in hidden.sent


@pytest.mark.asyncio
async def test_a_tombstone_that_fails_reaches_nothing_of_the_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a tombstone of the hidden version under the other name that fails changes
    the answer (its `degraded` included), the statements the request counts, its trace or
    its audit rows from a write at a new key's, or when the failure is not logged for the
    operator once the tombstone ends."""
    caplog.set_level(logging.WARNING)
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    insert = ch.insert

    async def refused(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        if table == "loom.memory" and rows[0]["namespace"] == _SHADOW:
            raise RuntimeError("the insert failed")
        await insert(table, rows, **kw)

    monkeypatch.setattr(ch, "insert", refused)
    hidden, new = await _both_worlds(monkeypatch, ch, calls)
    assert hidden.answer == new.answer and new.answer["degraded"] == []
    assert hidden.counted() == new.counted()
    assert hidden.audit == new.audit
    assert _tombstoned(ch) == []
    assert [r.getMessage() for r in caplog.records if _LEFT in r.getMessage()] == [
        f"memory.set: {_LEFT}: RuntimeError"
    ]


@pytest.mark.asyncio
async def test_under_postgres_a_write_over_a_hidden_version_under_the_other_name_counts_as_new(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the commit that tombstones the hidden version under the other name, or
    the statements that retire its vectors and chunks, count for the request or make a step
    of its trace, or when the answer or an audit row differs from a write at a new key's.
    The tombstone is still committed, over the version read."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    prepared_on = settings.storage_authority
    authority = _under_postgres(monkeypatch)
    committed: list[tuple[list[dict[str, Any]], list[Any]]] = []
    running: list[_World] = []

    async def commit_over(rows: list[dict[str, Any]], read: list[Any], **_: Any) -> int:
        """The tombstone's own commit, noted as a statement of the running world."""
        running[0].sent.append(("commit", "loom.memory", request_work.current() is not None))
        committed.append((rows, list(read)))
        return 0

    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", commit_over)

    def each(world: _World) -> None:
        # Each write is prepared as on ClickHouse, and is under Postgres from its dispatch.
        monkeypatch.setattr(settings, "storage_authority", prepared_on)
        authority.commits, authority.published, authority.order = [], [], []
        authority.heads.clear()
        running[:] = [world]

    hidden, new = await _both_worlds(monkeypatch, ch, calls, before=each)
    assert hidden.answer == new.answer and new.answer["conflict_verdict"] == "pending"
    assert hidden.counted() == new.counted()
    assert hidden.audit == new.audit
    [([tombstone], [read])] = committed
    assert (tombstone["namespace"], tombstone["source_trace"]) == (_SHADOW, SUPERSEDED_TRACE)
    assert tombstone["tombstoned_at"] is not None and read.namespace == _SHADOW
    assert [s for s in hidden.sent if s[0] == "commit"] == [("commit", "loom.memory", False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_the_answer_does_not_wait_for_the_tombstone(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Fails when the request waits for the tombstone of the hidden version under the other
    name, under Postgres its commit and its publication included: the write's answer, and
    with it the time its `Server-Timing`, its ledger row and its trace measure, would come
    only once the tombstone ended, which a write at a new key never waits for. The answer
    comes while the tombstone is held, and the tombstone then lands."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    _caller_lacks_the_set(monkeypatch)
    head = _other_name_version()
    _key_holds(monkeypatch, [head])
    _hold(ch, head)
    if authority == "postgres":
        _under_postgres(monkeypatch)
    release = asyncio.Event()
    tombstoned: list[dict[str, Any]] = []
    over_heads = memory_repo.insert_versions_over_heads

    async def held(rows: list[dict[str, Any]], read: list[Any], **kw: Any) -> int:
        if rows[0]["namespace"] != _SHADOW:
            return await over_heads(rows, read, **kw)
        await release.wait()
        tombstoned.extend(rows)
        return 0 if authority == "postgres" else await over_heads(rows, read, **kw)

    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", held)
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        out = await asyncio.wait_for(write_mod.handle_memory_set(_new()), timeout=5.0)
    assert out.conflict_verdict == "pending" and tombstoned == []
    release.set()
    await _steps_ran()
    [tombstone] = tombstoned
    assert (tombstone["namespace"], tombstone["source_trace"]) == (_SHADOW, SUPERSEDED_TRACE)
