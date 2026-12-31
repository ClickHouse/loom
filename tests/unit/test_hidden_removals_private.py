# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A write or delete over rows its caller is not served removes them on the request and
before its answer, as private work (`labels.remove_unserved`): the request sends and counts
what the same call over none of them does, and leaves nothing for after its answer, so its
answer, the statements it counts (which `Server-Timing`, its ledger row and its trace
report), its `degraded` notes, its audit rows and the log lines that carry its request id
are those of that call. Each case runs the same call twice, inside an HTTP request whose
work bag counts its statements and whose request id its log lines carry: over a key, block,
record or address whose other rows the caller is not served, and over one with none of
them. Every statement the fakes take is noted with whether the request counted it
(`request_work.current`, which private work hides)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import ch, governance_journal, request_work
from server.core.logging_config import request_id_var
from server.memory import store as mr
from server.memory.api.models_crud import MemoryDeleteInput
from server.memory.app import after_write, labels
from server.memory.app import handlers as mem
from server.memory.app.handlers import DELETED_LABEL_TRACE
from server.observability import degradations
from tests.unit.memory_store import MemoryStore
from tests.unit.test_copy_embeds_in_the_call import writes  # noqa: F401 — fixture reuse
from tests.unit.test_label_one_version import (
    KEY,
    LABELLED,
    NS,
    ORG,
    SHADOW,
    WHO,
    _beside,
    _body,
    _live,
    _procedure,
    _scope,
    store,  # noqa: F401 — fixture reuse
)


class _World:
    """One call: each statement the fakes took, with whether the request counted it, its
    answer, the request's `degraded` notes once it answered, whether it held its store
    figures back (`request_work.store_parts_withheld`), the steps it left for after its
    answer (`after_write.schedule`), and the warnings logged while it ran, with its
    request id (`logs`) or with none (`apart`)."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.answer: Any = None
        self.notes: list[str] = []
        self.withheld = False
        self.scheduled: list[str] = []
        self.logs: list[str] = []
        self.apart: list[str] = []

    def note(self, what: str) -> None:
        self.sent.append((what, request_work.current() is not None))

    def counted(self) -> list[str]:
        """The statements the request counted, in no order: concurrent ones may swap."""
        return sorted(what for what, counted in self.sent if counted)


class _Running:
    """The world the fakes note on."""

    def __init__(self) -> None:
        self.world = _World()

    def note(self, what: str) -> None:
        self.world.note(what)


class _Lines(logging.Handler):
    """The warnings logged, each with the request id its line carries (None for none)."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[tuple[str, str | None]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append((record.getMessage(), request_id_var.get()))


async def _call(
    running: _Running, call: Callable[[], Awaitable[Any]], caplog: pytest.LogCaptureFixture
) -> _World:
    """`call()` in a task of its own, inside an HTTP request whose bag counts its
    statements and whose request id its log lines carry, once every earlier task ended;
    then every task it left. Returns its world."""
    world = running.world = _World()
    await after_write.drain()
    lines = _Lines()
    schedule = after_write.schedule

    def noted_schedule(coro: Any, *, name: str, **kw: Any) -> Any:
        world.scheduled.append(name)
        return schedule(coro, name=name, **kw)

    async def in_request() -> None:
        token = request_id_var.set("req-1")
        try:
            with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
                degradations.begin()
                world.answer = await call()
                world.notes = list(degradations.current())
                world.withheld = request_work.store_parts_withheld()
        finally:
            request_id_var.reset(token)

    logging.getLogger().addHandler(lines)
    after_write.schedule = noted_schedule
    try:
        await asyncio.create_task(in_request())
    finally:
        after_write.schedule = schedule
        logging.getLogger().removeHandler(lines)
    world.logs = [m for m, rid in lines.lines if rid]
    world.apart = [m for m, rid in lines.lines if not rid]
    await after_write.drain()
    return world


def _same_request(hidden: _World, none: _World) -> None:
    """The two calls reached their callers alike, and left alike: nothing of the hidden
    rows waits for after the answer."""
    assert hidden.counted() == none.counted()
    assert hidden.notes == none.notes == []
    assert hidden.logs == none.logs == []
    assert hidden.scheduled == none.scheduled
    assert hidden.withheld is none.withheld


def _org_labelled(monkeypatch: pytest.MonkeyPatch, labelled: bool) -> None:
    """Whether the org may hold a row not every reader of its namespace reads
    (`namespace_labels.may_hold_labelled_rows`), which alone decides the hold of the store
    figures."""

    async def may_hold(org: str) -> bool:
        return labelled

    monkeypatch.setattr(namespace_labels, "may_hold_labelled_rows", may_hold)


# ------------------------------------------------------------------------ memory.delete


def _noted_store(monkeypatch: pytest.MonkeyPatch, store: MemoryStore, running: _Running) -> None:
    """Every statement of the in-process store and of what a delete retires with a
    version, noted on the running world. The summaries that cite a key are judged by
    whether a version of it stays live: (1, 0) when none stays, else (0, 1)."""
    client = ch.get_client()
    insert, query_all, query_one = client.insert, client.query_all, client.query_one

    async def noted_insert(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        running.note(f"insert {table}")
        await insert(table, rows, **kw)

    async def noted_all(sql: str, *a: Any, **kw: Any) -> Any:
        running.note("query " + " ".join(sql.split())[:50])
        return await query_all(sql, *a, **kw)

    async def noted_one(sql: str, *a: Any, **kw: Any) -> Any:
        running.note("query " + " ".join(sql.split())[:50])
        return await query_one(sql, *a, **kw)

    async def record(changes: Any, **_kw: Any) -> list[str]:
        batch = [changes] if isinstance(changes, governance_journal.Change) else list(changes)
        running.note("governance record")
        return [c.record_id for c in batch]

    def noter(what: str) -> Any:
        async def noted(*_a: Any, **_kw: Any) -> None:
            running.note(what)

        return noted

    async def summaries(org: str, namespace: str, key: str, **_kw: Any) -> tuple[int, int]:
        running.note("summaries")
        return (0, 1) if _live(store, key) else (1, 0)

    monkeypatch.setattr(client, "insert", noted_insert)
    monkeypatch.setattr(client, "query_all", noted_all)
    monkeypatch.setattr(client, "query_one", noted_one)
    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr(mr, "tombstone_embeddings_for_key", noter("vectors"))
    monkeypatch.setattr(mr, "delete_procedure_runs_by_key", noter("procedure_runs"))
    monkeypatch.setattr(mr, "downgrade_consolidated_dependents", summaries)


def _delete(key: str) -> Callable[[], Awaitable[Any]]:
    async def call() -> Any:
        out = await mem.handle_memory_delete(
            MemoryDeleteInput(org=ORG, namespace=NS, memory_key=key, **WHO)
        )
        return out.model_dump(exclude={"version"})

    return call


def _tombstoned(store: MemoryStore, namespace: str, key: str = KEY) -> list[dict[str, Any]]:
    """The tombstones the store holds of the key under `namespace`."""
    return [
        r
        for r in store.final().values()
        if (r["namespace"], r["memory_key"]) == (namespace, key) and r["tombstoned_at"]
    ]


async def test_a_delete_of_a_key_whose_versions_are_all_hidden_counts_as_one_of_a_missing_key(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the delete of a key whose only version the caller is not served sends
    that version's tombstone, its governance record, what retires with it or the judging
    of the summaries that cite the key as statements the request counts (its
    `Server-Timing`, ledger row and trace would show work a delete of a missing key does
    not do), when it leaves them for after its answer, or when its answer, notes or logs
    differ from that delete's. The version is removed, under its record, before the
    answer."""
    caplog.set_level(logging.WARNING)
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)
    running = _Running()
    _noted_store(monkeypatch, store, running)
    await _call(running, _delete("warm"), caplog)
    hidden = await _call(running, _delete(KEY), caplog)
    none = await _call(running, _delete("never"), caplog)
    assert hidden.answer == none.answer and hidden.answer["tombstoned"] is False
    _same_request(hidden, none)
    assert _live(store) == {}
    [tombstone] = _tombstoned(store, SHADOW)
    assert tombstone["source_trace"] == DELETED_LABEL_TRACE
    assert ("governance record", False) in hidden.sent


async def test_a_delete_served_a_version_beside_a_hidden_one_counts_as_one_beside_none(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a delete served a version, beside a version of its key under the other
    name that the caller is not served, sends that version's tombstone or what retires
    with it as statements the request counts, or when its answer differs from the delete
    of a key that holds the served version alone: the summaries that cite the key are
    judged, and counted in the answer, once the hidden version is gone too, as with no
    hidden version. The hidden version is tombstoned before the answer."""
    caplog.set_level(logging.WARNING)
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _beside(store)
    await mem.handle_memory_set(_body("built from nothing", key="alone"))
    _scope(monkeypatch, served=False)
    running = _Running()
    _noted_store(monkeypatch, store, running)
    await _call(running, _delete("warm"), caplog)
    hidden = await _call(running, _delete(KEY), caplog)
    none = await _call(running, _delete("alone"), caplog)
    assert hidden.answer == none.answer
    assert (hidden.answer["tombstoned"], hidden.answer["dependents_tombstoned"]) == (True, 1)
    _same_request(hidden, none)
    assert _live(store) == {} and _live(store, "alone") == {}
    [tombstone] = _tombstoned(store, SHADOW)
    assert tombstone["source_trace"] == DELETED_LABEL_TRACE


def _noted_removals(monkeypatch: pytest.MonkeyPatch, running: _Running) -> list[list[str]]:
    """Each governance removal of a delete noted on the running world as it opens and as
    it closes; returns the ids each one's record names, in order."""
    removal = mem._removal
    named: list[list[str]] = []

    @asynccontextmanager
    async def noted(path: str, row: Any, body: dict[str, Any]) -> AsyncIterator[Any]:
        named.append(list(body["ids"]))
        running.note("removal opens")
        async with removal(path, row, body) as rids:
            yield rids
        running.note("removal closes")

    monkeypatch.setattr(mem, "_removal", noted)
    return named


async def test_a_hidden_version_with_the_served_ones_id_goes_inside_its_removal(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a delete served a version, beside a version of its key under the other
    name that carries the same id and that the caller is not served, tombstones that
    version outside the governance removal of the served one, whose record names that
    id and whose writes are quorum writes, or in a removal of its own, or as a statement
    the request counts, or answers otherwise than the delete of the served version
    alone."""
    caplog.set_level(logging.WARNING)
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    same_id = _live(store)[SHADOW]["memory_id"]
    _beside(store, memory_id=same_id)
    await mem.handle_memory_set(_body("built from nothing", key="alone"))
    _scope(monkeypatch, served=False)
    running = _Running()
    _noted_store(monkeypatch, store, running)
    named = _noted_removals(monkeypatch, running)
    hidden = await _call(running, _delete(KEY), caplog)
    assert named == [[same_id]]
    none = await _call(running, _delete("alone"), caplog)
    assert hidden.answer == none.answer and hidden.answer["tombstoned"] is True
    _same_request(hidden, none)
    assert _live(store) == {}
    opens = hidden.sent.index(("removal opens", True))
    closes = hidden.sent.index(("removal closes", True))
    tombstones = [i for i, sent in enumerate(hidden.sent) if sent == ("insert loom.memory", False)]
    assert tombstones and all(opens < i < closes for i in tombstones)


async def test_a_run_recorded_once_a_delete_of_a_hidden_only_key_answered_stays(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the delete of a procedure's key whose only version the caller is not
    served leaves that version's removal, with the run ledger cascade that goes with it
    (`delete_procedure_runs_by_key`, a delete of every run of the key under its name,
    bound to no version), for after its answer: the caller, told the key holds nothing,
    sets the key again and records a run, which the cascade would then delete. The
    cascade runs before the answer, so the run stays."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_procedure("roll back", "redeploy", label=LABELLED))
    assert _live(store)[SHADOW]["memory_type"] == "procedural"
    _scope(monkeypatch, served=False)
    await after_write.drain()
    runs: list[str] = []
    recorded = asyncio.Event()

    async def delete_runs(org: str, namespace: str, key: str, **_kw: Any) -> None:
        # A cascade that runs after the answer meets the run recorded since; one before it
        # waits for no run and finds none.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.5):
                await recorded.wait()
        runs.clear()

    monkeypatch.setattr(mr, "delete_procedure_runs_by_key", delete_runs)

    async def in_request() -> Any:
        with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
            return await mem.handle_memory_delete(
                MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
            )

    out = await asyncio.create_task(in_request())
    assert out.tombstoned is False
    await mem.handle_memory_set(_procedure("roll back", "redeploy again"))
    runs.append("recorded after the answer")
    recorded.set()
    await after_write.drain()
    assert runs == ["recorded after the answer"]
    assert [(n, r["memory_type"]) for n, r in _live(store).items()] == [(NS, "procedural")]


async def test_a_failed_removal_of_a_hidden_version_is_logged_from_no_request(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a delete whose removal of a version the caller is not served fails
    answers, counts, notes or logs under its request id otherwise than the delete of a
    missing key, or when the failure is not logged for the operator: the warning carries
    no request id."""
    caplog.set_level(logging.WARNING)
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)
    running = _Running()
    _noted_store(monkeypatch, store, running)

    async def refused(rows: Any, **_kw: Any) -> list[Any]:
        running.note("tombstone refused")
        raise RuntimeError("the store refused the tombstone")

    monkeypatch.setattr(mem, "tombstone_unannounced", refused)
    hidden = await _call(running, _delete(KEY), caplog)
    none = await _call(running, _delete("never"), caplog)
    assert hidden.answer == none.answer and hidden.answer["tombstoned"] is False
    _same_request(hidden, none)
    assert list(_live(store)) == [SHADOW] and ("tombstone refused", False) in hidden.sent
    assert hidden.apart == ["memory.delete: 1 row(s) the request is not served stay: RuntimeError"]


async def test_a_failed_summary_read_after_a_hidden_versions_removal_is_logged_as_unjudged(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a delete of a key whose only version the caller is not served, whose read
    of the summaries that cite the key fails once the version's tombstone landed, logs that
    a row stays, logs nothing, or answers, counts, notes or logs under its request id
    otherwise than the delete of a missing key: the version went, and the summaries went
    unjudged, which the operator is told from no request."""
    caplog.set_level(logging.WARNING)
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)
    running = _Running()
    _noted_store(monkeypatch, store, running)

    async def unread(*_a: Any, **_kw: Any) -> tuple[int, int]:
        running.note("summaries unread")
        raise RuntimeError("the summaries are unread")

    monkeypatch.setattr(mr, "downgrade_consolidated_dependents", unread)
    hidden = await _call(running, _delete(KEY), caplog)
    none = await _call(running, _delete("never"), caplog)
    assert hidden.answer == none.answer and hidden.answer["tombstoned"] is False
    _same_request(hidden, none)
    assert _live(store) == {} and ("summaries unread", False) in hidden.sent
    assert hidden.apart == [
        "memory.delete: summaries of versions the caller is not served unjudged: RuntimeError"
    ]


async def test_a_failed_retire_of_a_hidden_versions_vectors_is_logged_from_no_request(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a delete of a key whose only version the caller is not served, whose
    retire of that version's vectors fails once its tombstone landed, drops the warning,
    so the operator is told nothing while search may still serve the deleted text, or logs
    it under the request's id, or answers, counts or notes otherwise than the delete of a
    missing key: the warning is the operator's, logged from no request."""
    caplog.set_level(logging.WARNING)
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)
    running = _Running()
    _noted_store(monkeypatch, store, running)

    async def unretired(*_a: Any, **_kw: Any) -> None:
        running.note("vectors refused")
        raise RuntimeError("the vectors are unwritten")

    monkeypatch.setattr(mr, "tombstone_embeddings_for_key", unretired)
    hidden = await _call(running, _delete(KEY), caplog)
    none = await _call(running, _delete("never"), caplog)
    assert hidden.answer == none.answer and hidden.answer["tombstoned"] is False
    _same_request(hidden, none)
    assert _live(store) == {} and ("vectors refused", False) in hidden.sent
    assert hidden.apart == ["memory_embeddings tombstone write failed (non-fatal): RuntimeError"]


# -------------------------------------------------------------------- the store figures


def _set(key: str) -> Callable[[], Awaitable[Any]]:
    async def call() -> Any:
        out = await mem.handle_memory_set(_body("written now", key=key))
        return out.model_dump(include={"tombstoned", "conflict_verdict"})

    return call


def _bulk_set(key: str) -> Callable[[], Awaitable[Any]]:
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.app import bulk_labels

    async def call() -> Any:
        body = MemoryBulkSetInput(
            org=ORG, namespace=NS, **WHO, entries=[{"memory_key": key, "value": "written now"}]
        )
        out = await bulk_labels.handle_memory_bulk_set_op(body)
        return [r.conflict_verdict for r in out.written]

    return call


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled org", "org with no labels"])
@pytest.mark.parametrize("op", ["memory.set", "memory.delete", "memory.bulk_set"])
async def test_the_store_figures_are_held_by_the_org_alone(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    op: str,
    labelled: bool,
) -> None:
    """Fails when a write or delete that reads a key's rows under both names whatever its
    caller reads keeps the request's store figures (the rows and bytes `Server-Timing` and
    the ledger row carry) in an org that may hold a labelled row, so they would tell a
    hidden version from none, or holds them back in an org with no labels, or decides the
    hold by what the read found: the call over a hidden version and the one over none hold
    them alike, by the org alone."""
    from server.memory.app import bulk_set

    monkeypatch.setattr(bulk_set, "get_client", ch.get_client)  # the in-process store's
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)
    _org_labelled(monkeypatch, labelled)
    call = {"memory.set": _set, "memory.delete": _delete, "memory.bulk_set": _bulk_set}[op]
    running = _Running()
    hidden = await _call(running, call(KEY), caplog)
    none = await _call(running, call("never"), caplog)
    assert hidden.answer == none.answer
    assert (hidden.withheld, none.withheld) == (labelled, labelled)


# ------------------------------------------------------------------------- the copy ops


def _noted_tombstones(monkeypatch: pytest.MonkeyPatch, running: _Running) -> list[Any]:
    """The versions tombstoned under the other name, each tombstone noted on the running
    world; returns them."""
    gone: list[Any] = []

    async def unannounced(rows: Any, **_kw: Any) -> list[Any]:
        for row in rows:
            running.note(f"tombstone {row.namespace}")
            gone.append(row)
        return list(rows)

    monkeypatch.setattr(mem, "tombstone_unannounced", unannounced)
    return gone


def _copy_call(name: str) -> Callable[[], Awaitable[Any]]:
    from server.memory.api.models_lifecycle import MemoryCopyToInput, MemoryCrossPromoteInput
    from server.memory.app import copy_ops

    async def copy_to() -> Any:
        out = await copy_ops.handle_memory_copy_to(
            MemoryCopyToInput(
                from_org="o", from_namespace="A", memory_key="deploy/freeze", to_namespace="b"
            )
        )
        return out.model_dump(exclude={"target_memory_id"})

    async def cross_promote() -> Any:
        out = await copy_ops.handle_memory_cross_promote(
            MemoryCrossPromoteInput(
                from_org="o",
                from_namespace="A",
                from_memory_id="11111111-1111-1111-1111-111111111111",
                to_namespace="b",
            )
        )
        return out.model_dump(exclude={"target_memory_id"})

    return {"copy_to": copy_to, "cross_promote": cross_promote}[name]


@pytest.mark.parametrize("op", ["copy_to", "cross_promote"])
async def test_a_copy_over_a_hidden_version_under_the_other_name_counts_as_one_over_none(
    writes: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, op: str
) -> None:
    """Fails when a copy into `b`, whose key holds a version under `b`'s derived shadow
    that the caller is not served, tombstones that version as a statement the request
    counts, or leaves it for after the answer, or answers, notes, audits or logs otherwise
    than a copy at a key with none. The version is tombstoned before the answer."""
    from server.memory.app import labels
    from server.memory.domain.labels import Pair
    from tests.unit.test_copy_embeds_in_the_call import _row

    caplog.set_level(logging.WARNING)
    hidden_version = _row("b~derived", agent="-", label_set_id=7, input_namespaces=["r1#0"])
    versions: list[Any] = []

    async def key_pair(identity: Any, key: str, **_kw: Any) -> Pair[Any]:
        return Pair(served=None, hidden=tuple(versions), live=tuple(versions))

    monkeypatch.setattr(labels, "key_pair", key_pair)
    running = _Running()
    gone = _noted_tombstones(monkeypatch, running)
    await _call(running, _copy_call(op), caplog)
    versions[:] = [hidden_version]
    audited = len(writes.audited)
    hidden = await _call(running, _copy_call(op), caplog)
    hidden_audit = writes.audited[audited:]
    versions[:] = []
    audited = len(writes.audited)
    none = await _call(running, _copy_call(op), caplog)
    assert hidden.answer == none.answer
    assert hidden_audit == writes.audited[audited:]
    _same_request(hidden, none)
    assert gone == [hidden_version] and hidden.sent == [("tombstone b~derived", False)]


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled org", "org with no labels"])
async def test_a_copy_rule_proposal_over_its_hidden_copy_counts_as_one_over_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, labelled: bool
) -> None:
    """Fails when a copy rule's proposal, written beside the source's earlier copy that
    holds the key under the destination's other name and that the owner's run is not
    served, tombstones that copy as a statement the request counts, or leaves it for after
    the answer, or answers otherwise than a proposal at a key with no copy, under the
    copy's id in place of a new one; or when the read of the copy's rows under both names
    keeps the store figures in an org that may hold a labelled row, or holds them in one
    with none. The copy is tombstoned before the answer."""
    _org_labelled(monkeypatch, labelled)
    from datetime import UTC, datetime

    from server.core import label_scope
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import copy_ops
    from server.memory.domain.labels import LabelSet
    from tests.unit.principals import acting_as, principal
    from tests.unit.test_copy_embeds_in_the_call import _row

    caplog.set_level(logging.WARNING)
    owner = principal("writer", subject="alice", namespaces=("A", "u"), service_account=False)
    src = _row("A")
    ids: list[str] = []
    earlier = _row(
        "u~derived",
        agent="-",
        memory_id="33333333-3333-3333-3333-333333333333",
        status="proposed",
        content_sha256="0" * 64,
        cross_promoted_from_memory_id=src.memory_id,
        cross_promoted_from_namespace="A",
        label_set_id=7,
        input_namespaces=["r1#0"],
    )
    held: dict[Any, Any] = {}
    running = _Running()

    async def by_key(identity: Any, key: str, **_kw: Any) -> Any:
        return src

    async def heads(keys: list[Any], **_kw: Any) -> dict[Any, Any]:
        running.note("query heads")
        return {k: held[k[1]] for k in keys if k[1] in held}

    async def insert(rows: list[Any], read: list[Any], **_kw: Any) -> int:
        running.note("insert loom.memory")
        return 0

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    async def unlabelled(*_a: Any, **_kw: Any) -> LabelSet:
        return LabelSet((), (), "person", "person")

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets)  # no set of the shadow is read

    monkeypatch.setattr(mr, "get_by_key", by_key)
    monkeypatch.setattr(mr, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(mr, "insert_versions_over_heads", insert)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", nothing)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", nothing)
    monkeypatch.setattr("server.observability.audit.emit", nothing)
    monkeypatch.setattr("server.memory.app.labels.label_for_copy", unlabelled)
    monkeypatch.setattr(label_scope, "_loader", loader)
    gone = _noted_tombstones(monkeypatch, running)

    async def propose() -> Any:
        with acting_as(owner):
            done = await copy_ops.copy_one(
                src,
                namespace="u",
                origin="copy_rule:runbooks@3",
                selects=lambda _src: True,
                scope=WHOLE_NAMESPACE,
                actor="human:alice",
                audit_actor="alice",
                trigger="manual",
                now=datetime(2026, 9, 13, tzinfo=UTC),
                ch=None,
            )
        ids.append(done.outcome.target_memory_id)
        return (done.outcome.status, done.outcome.reason, done.decided_by, done.everyone)

    await _call(running, propose, caplog)
    held["u~derived"] = earlier
    hidden = await _call(running, propose, caplog)
    held.clear()
    none = await _call(running, propose, caplog)
    assert hidden.answer == none.answer and hidden.answer[0] == "applied"
    # Each proposal takes a new id, never the hidden copy's.
    assert len(set(ids)) == 3 and str(earlier.memory_id) not in ids
    _same_request(hidden, none)
    assert hidden.withheld is labelled
    assert gone == [earlier] and ("tombstone u~derived", False) in hidden.sent


# ------------------------------------------------------------------------------ a share


async def test_a_share_over_a_hidden_version_under_the_other_name_counts_as_one_over_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the share of a kept row, whose key holds a shared version under the
    other name that the caller is not served, tombstones it as a statement the request
    counts, or leaves it for after the answer, or answers otherwise than a share at a key
    with no shared version. The version is tombstoned before the answer. Its protection is
    judged as `memory.set` judges a hidden version's, which reads a rule only for a version
    a person stands behind: this one has none, so the gate sends nothing."""
    from server.memory.app import labels, share
    from server.memory.domain import protection
    from server.memory.domain.labels import Pair
    from server.memory.store import protection_gate
    from tests.unit import test_kept_share as kept

    caplog.set_level(logging.WARNING)
    w = kept.World()
    running = _Running()
    gone = _noted_tombstones(monkeypatch, running)
    shared_versions: list[Any] = []

    async def revised_with_set(org: str, row: Any) -> Any:
        return w.revised, 70

    async def key_pair(identity: Any, key: str, **_kw: Any) -> Pair[Any]:
        return Pair(served=None, hidden=tuple(shared_versions), live=tuple(shared_versions))

    async def shared_outcome(org: str, home: str, items: Any, person: str) -> Any:
        from server.memory.domain.labels import Resolved

        return Resolved("labelled", tuple(items), person, "derived_from_mirror", outside=2)

    async def record_write(*_a: Any, **_kw: Any) -> None:
        running.note("label set")

    async def refuse_early(heads: Any, action: str) -> None:
        # The gate reads the namespace's rule only for a head a person stands behind.
        for head in heads:
            if protection.held_by(head):
                running.note(f"protection of {head.namespace}")

    async def serves(org: str, row: Any) -> bool:
        return True

    monkeypatch.setattr(labels, "revised_with_set", revised_with_set)
    monkeypatch.setattr(labels, "serves", serves)
    monkeypatch.setattr(labels, "request_person", lambda: w.person)
    monkeypatch.setattr(labels, "key_pair", key_pair)
    monkeypatch.setattr(labels, "shared_outcome", shared_outcome)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(protection_gate, "refuse_early", refuse_early)

    async def shared() -> Any:
        prepared = await share.prepare(kept._input(), kept._row())
        return await share.finished(prepared, "memory.update_by_id")

    await _call(running, shared, caplog)
    hidden_version = kept._row(kept.T, "r1#0")
    shared_versions[:] = [hidden_version]
    hidden = await _call(running, shared, caplog)
    shared_versions[:] = []
    none = await _call(running, shared, caplog)
    assert hidden.answer == none.answer
    _same_request(hidden, none)
    assert gone == [hidden_version] and hidden.sent == [
        ("label set", True),
        (f"tombstone {kept.T}", False),
    ]


# ---------------------------------------------------------------------- the private work


async def _in_request(call: Callable[[], Awaitable[Any]]) -> Any:
    """`call()` in a task of its own, inside an HTTP request of `memory.delete` whose query
    tag carries its request id, as the transport tags it."""

    async def run() -> Any:
        ch.set_query_tag("memory.delete req-1")
        request_id_var.set("req-1")
        with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
            degradations.begin()
            return await call()

    return await asyncio.create_task(run())


async def test_a_removals_statements_name_the_op_alone() -> None:
    """Fails when a statement of the removal of rows the request is not served counts for
    the request, or carries in `log_comment` the request's tag, whose request id joins it
    to the request's ledger row, or nothing: it names the op alone, so `system.query_log`
    groups it under the op."""
    seen: list[tuple[str, bool]] = []

    async def work() -> None:
        seen.append((ch.query_settings()["log_comment"], request_work.current() is None))

    await _in_request(lambda: labels.remove_unserved("memory.delete", 1, work))
    assert seen == [("memory.delete", True)]


async def test_a_removals_notes_reach_no_degraded() -> None:
    """Fails when a note the removal of rows the request is not served makes (a fallback of
    a read it ran) reaches the request's `degraded`, which only a call over such rows would
    list."""

    async def work() -> None:
        degradations.partial("memory.delete", "summaries_unjudged")

    async def call() -> list[str]:
        await labels.remove_unserved("memory.delete", 1, work)
        return degradations.current()

    assert await _in_request(call) == []


async def test_a_removals_memos_stay_its_own() -> None:
    """Fails when what the removal of rows the request is not served learns fills the
    request's memos: a later read of the request would then skip a statement it sends over
    no such rows."""

    async def work() -> None:
        request_work.memo("label_scope")["c"] = "read by the removal"

    async def call() -> dict[Any, Any]:
        await labels.remove_unserved("memory.delete", 1, work)
        return dict(request_work.memo("label_scope"))

    assert await _in_request(call) == {}


async def test_a_failed_judging_of_summaries_is_logged_as_unjudged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the private judging of the summaries that versions the caller is not
    served left fails and is logged as rows that stay, or with the request id: no row
    stayed, and the summaries went unjudged."""

    async def judge(_row: Any) -> None:
        raise RuntimeError("the summaries are unread")

    monkeypatch.setattr(mem, "_judge_unserved_summaries", judge)
    lines = _Lines()
    logging.getLogger().addHandler(lines)
    try:
        await _in_request(lambda: mem._judge_unserved_apart(object()))
    finally:
        logging.getLogger().removeHandler(lines)
    assert lines.lines == [
        (
            "memory.delete: summaries of versions the caller is not served unjudged: RuntimeError",
            None,
        )
    ]
