"""A memory key has one current version across a namespace and its derived shadow: a keyed
write compares against the version its caller is served, stores its row, and tombstones
the version under the other name; a version the caller is not served answers as no version.
The rows live in the in-process loom.memory (`tests.unit.memory_store`), read back after
each call, under a label scope that serves or hides the shadow's label set."""

from __future__ import annotations

from collections.abc import Awaitable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, NamedTuple

import pytest
from fastapi import HTTPException

from server.core import governance_journal, label_scope, naming, request_work
from server.core.per_item_scope import Rows
from server.memory import store as mr
from server.memory.api.models_crud import (
    MemoryDeleteInput,
    MemoryGetByIdInput,
    MemorySetInput,
    MemoryUnpinInput,
    MemoryUpdateByIdInput,
)
from server.memory.app import handlers as mem
from server.memory.app import labels, write
from server.memory.app import update as update_mod
from server.memory.domain.labels import SUPERSEDED_TRACE, LabelSet
from tests.unit.memory_store import MemoryStore, wire_memory_store

ORG, NS, SHADOW, KEY = "acme", "c", "c~derived", "k"
WHO = {"agent": "a", "user_id": "-", "session_id": "-"}
LABELLED = LabelSet(("r1#0",), (), "bot", "agent")


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)

    async def stored(*_a: Any, **_kw: Any) -> None:
        return None

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()  # the shadow's label sets carry no item

    monkeypatch.setattr(write.labels, "record_write", stored)
    monkeypatch.setattr(write.labels, "items_of_set", no_items)
    return store


def _scope(monkeypatch: pytest.MonkeyPatch, *, served: bool) -> None:
    """The request reads the target, and the shadow's label set when `served`; the shadows
    it lets in are noted on the running read, as the server's loader notes them."""
    shadows = {SHADOW: (LABELLED.label_set_id,)} if served else {}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", loader)


def _body(
    value: Any, *, key: str = KEY, label: LabelSet | None = None, **fields: Any
) -> MemorySetInput:
    body = MemorySetInput(
        org=ORG, namespace=NS, memory_key=key, value=value, classify=False, **WHO, **fields
    )
    body._label = label
    return body


def _procedure(*steps: str, label: LabelSet | None = None) -> MemorySetInput:
    value = {"situation": "a deploy fails", "steps": list(steps)}
    return _body(value, label=label, memory_type="procedural")


def _retired(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """What is retired with a tombstoned version, as (what, namespace): its vectors, its
    procedure's run ledger and the summaries that cite its key."""
    retired: list[tuple[str, str]] = []

    def recorder(what: str, answer: Any = None) -> Any:
        async def record(org: str, namespace: str, *_a: Any, **_kw: Any) -> Any:
            retired.append((what, namespace))
            return answer

        return record

    monkeypatch.setattr(mr, "tombstone_embeddings_for_key", recorder("vectors"))
    monkeypatch.setattr(mr, "delete_procedure_runs_by_key", recorder("procedure_runs"))
    monkeypatch.setattr(mr, "downgrade_consolidated_dependents", recorder("summaries", (0, 0)))
    return retired


def _live(store: MemoryStore, key: str = KEY) -> dict[str, dict[str, Any]]:
    """The key's live head under each name."""
    return {
        r["namespace"]: r
        for r in store.final().values()
        if r["memory_key"] == key and r["tombstoned_at"] is None
    }


def _reply(out: Any, *drop: str) -> dict[str, Any]:
    return out.model_dump(exclude={"version", "memory_id", "memory_key", *drop})


async def test_a_labelled_set_over_the_target_version_tombstones_it(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a labelled write leaves the target's version live beside the row it
    stores in the shadow, or tombstones it announced as a delete."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("plain"))
    target = _live(store)[NS]
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    live = _live(store)
    assert list(live) == [SHADOW]
    assert live[SHADOW]["label_set_id"] == LABELLED.label_set_id
    (tomb,) = [r for r in store.history(str(target["memory_id"])) if r["tombstoned_at"]]
    assert (tomb["namespace"], tomb["source_trace"]) == (NS, SUPERSEDED_TRACE)


async def test_a_labelled_revision_keeps_what_follows_the_key(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the version a labelled revision supersedes under the other name is
    retired as a delete: its procedure's run ledger cleared, or the summaries that cite
    the key downgraded, though the key lives on in the shadow. Its vectors go."""
    _scope(monkeypatch, served=True)
    retired = _retired(monkeypatch)
    await mem.handle_memory_set(_procedure("check the logs", "page the owner"))
    await mem.handle_memory_set(_procedure("check the logs", "check the metrics", label=LABELLED))
    assert {ns: r["memory_type"] for ns, r in _live(store).items()} == {SHADOW: "procedural"}
    assert retired == [("vectors", NS)]


async def test_a_delete_retires_what_follows_the_key(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control of the case above: a delete of the key, served under the shadow, takes
    the run ledger, kept under the key's target, and the summaries with it (the store reads
    those under both names); the vectors are the shadow row's own."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_procedure("check the logs", "page the owner"))
    await mem.handle_memory_set(_procedure("check the logs", "check the metrics", label=LABELLED))
    retired = _retired(monkeypatch)
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert out.tombstoned is True and _live(store) == {}
    assert sorted(retired) == [
        ("procedure_runs", NS),
        ("summaries", SHADOW),
        ("vectors", SHADOW),
    ]


X = "x@example.com"
# x's kept label: an item and x's kept entry.
KEPT = LabelSet(("r1#0", label_scope.kept_entry(X)), (), "person", "person")


def _kept_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request reads as x, and reads x's kept label set, which the shadow holds."""
    kept = KEPT.label_set_id
    shadows = {SHADOW: (kept,)}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(
            targets=targets, shadows=shadows, kept={SHADOW: frozenset({kept})}
        )

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))


@pytest.mark.parametrize("beside", [True, False])
async def test_a_kept_delete_beside_the_shared_version_keeps_what_follows_the_key(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, beside: bool
) -> None:
    """Fails when x's delete of their kept procedure, beside the shared version every other
    reader reads, clears the key's run ledger or judges the summaries that cite the key:
    the shared version they rest on is unchanged. Only the kept version's vectors go. With
    no other version left, the ledger and the summaries go with it, as for any delete."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_procedure("check the logs", "page the owner"))
    shared = _live(store)[NS]
    kept = {
        **shared,
        "namespace": SHADOW,
        "version": int(shared["version"]) + 1,
        "label_set_id": KEPT.label_set_id,
        "input_namespaces": list(KEPT.entries),
    }
    store.insert("loom.memory", [kept])
    if not beside:
        gone = datetime(2030, 1, 1, tzinfo=UTC)
        store.insert("loom.memory", [{**shared, "version": kept["version"], "tombstoned_at": gone}])
    _kept_scope(monkeypatch)
    retired = _retired(monkeypatch)

    async def live_keys(org: str, namespace: str, keys: list[str], **_kw: Any) -> set[str]:
        return {k for k in keys if _live(store, k)}

    async def served_keys(
        org: str, namespace: str, keys: list[str], label: Any, **_kw: Any
    ) -> set[str]:
        live = {k: _live(store, k).values() for k in keys}
        return {k for k, rows in live.items() if any(label_scope.admits(r, label) for r in rows)}

    monkeypatch.setattr(mr, "live_source_keys", live_keys)
    monkeypatch.setattr(mr, "served_source_keys", served_keys)
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert out.tombstoned is True
    if beside:
        assert {ns: r["version"] for ns, r in _live(store).items()} == {NS: shared["version"]}
        assert retired == [("vectors", SHADOW)]
        assert (out.dependents_tombstoned, out.dependents_downgraded) == (0, 0)
    else:
        assert _live(store) == {}
        assert sorted(retired) == [
            ("procedure_runs", NS),
            ("summaries", SHADOW),
            ("vectors", SHADOW),
        ]


def _row(namespace: str, memory_type: str = "semantic", **cols: Any) -> mr.MemoryRow:
    fields: dict[str, Any] = {
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "org": ORG,
        "namespace": namespace,
        "memory_key": KEY,
        "memory_type": memory_type,
        "value": "text",
        "confidence": 1.0,
        "version": 7,
        "pinned": False,
        "created_at": datetime(2030, 1, 1, tzinfo=UTC),
        "expires_at": None,
        **WHO,
    }
    return mr.MemoryRow(**(fields | cols))


async def test_a_delete_beside_a_hidden_version_leaves_it_and_judges_the_summaries_once(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delete of the version its caller is served removes the key's version
    under the other name that the caller is not served, judges the summaries that cite the
    key more than once, or counts those the caller cannot read: its reply's counts would
    then depend on rows it cannot read."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    hidden = _live(store)[SHADOW]
    served = {
        **hidden,
        "memory_id": "22222222-2222-2222-2222-222222222222",
        "namespace": NS,
        "version": int(hidden["version"]) + 1,
        "label_set_id": 0,
        "reach_removed": [],
        "input_namespaces": [],
    }
    store.insert("loom.memory", [served])
    _scope(monkeypatch, served=False)
    _retired(monkeypatch)
    judged: list[tuple[str, list[str], Any]] = []

    async def downgrade(org: str, namespace: str, key: str, **kw: Any) -> tuple[int, int]:
        judged.append((namespace, sorted(_live(store)), kw["served"]))
        return 2, 3

    monkeypatch.setattr(mr, "downgrade_consolidated_dependents", downgrade)
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert (out.tombstoned, out.dependents_tombstoned, out.dependents_downgraded) == (True, 2, 3)
    [(namespace, live, scope)] = judged
    assert (namespace, live) == (NS, [SHADOW])
    assert list(_live(store)) == [SHADOW]
    # The summaries are counted by what the caller reads, as the key's versions are read:
    # the target's rows, and not the shadow's label set it is not served.
    assert label_scope.admits(served, scope, table="loom.memory")
    assert not label_scope.admits(hidden, scope, table="loom.memory")


async def test_under_postgres_a_delete_beside_a_hidden_version_commits_the_served_one_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, under the Postgres authority, a delete of the version its caller is
    served commits, revises or publishes anything for the key's version under the other
    name that the caller is not served, or otherwise than the same delete with no such
    version: one commit of the served version's tombstone, its `memory.revision` row and
    its publication, in both worlds. The hidden version stays live, and so does the key's
    run ledger."""
    from server.memory.store import pg_memory

    seen = {}
    for world in ("hidden", "none"):
        with monkeypatch.context() as m:
            seen[world] = await _deleted_under_postgres(m, hidden=world == "hidden")
    hidden_world, none_world = seen["hidden"], seen["none"]
    assert hidden_world["answer"] == none_world["answer"]
    assert hidden_world["commits"] == none_world["commits"]
    assert (hidden_world["noted"], hidden_world["touched"]) == (
        none_world["noted"],
        none_world["touched"],
    )
    served_id = _served_beside({"version": 0})["memory_id"]
    assert hidden_world["commits"] == [
        (
            [(NS, served_id, True)],
            [("memory.revision", NS, (KEY, served_id, True))],
            [pg_memory.MEMORY_ROW | pg_memory.AUDIT_ROW],
        )
    ]
    assert hidden_world["published"] == none_world["published"] == [1]
    assert (hidden_world["live"], none_world["live"]) == ([SHADOW], [])
    assert hidden_world["retired"] == [("summaries", NS), ("vectors", NS)]
    assert none_world["retired"] == [("procedure_runs", NS), ("summaries", NS), ("vectors", NS)]


async def _deleted_under_postgres(m: pytest.MonkeyPatch, *, hidden: bool) -> dict[str, Any]:
    """memory.delete under the Postgres authority of a procedure's version under the
    namespace itself that every reader is served, beside a labelled version under the
    shadow that the caller is not served when `hidden`. The commit is recorded in place of
    Postgres (`pg_memory.commit_versions`) and lands in the in-process table, and so is
    its publication. What the call answered, committed, published, left live and
    retired."""
    from server.core import pg
    from server.memory.store import pg_memory, pg_publish, review_gate

    store = MemoryStore()
    wire_memory_store(m, store)
    m.setattr(write.labels, "record_write", _nothing)
    m.setattr(write.labels, "items_of_set", _no_items)
    _scope(m, served=True)
    await mem.handle_memory_set(_procedure("check the logs", label=LABELLED))
    # Both versions are a procedure's, whose run ledger is the key's.
    labelled = _live(store)[SHADOW]
    beside = {**labelled, "memory_type": "procedural", "version": labelled["version"] + 1}
    store.versions.clear()
    store.embeddings.clear()
    store.insert("loom.memory", [beside] if hidden else [])
    store.insert("loom.memory", [_served_beside(beside)])
    before = {k: dict(r) for k, r in _live(store).items()}

    async def unserved(org: str, targets: tuple[str, ...] | None) -> Any:
        # The shadow's label set is known and not read: no set is read by its id.
        known = {SHADOW: frozenset({LABELLED.label_set_id})}
        return label_scope.LabelScope(targets=targets, loaded=known)

    commits: list[tuple[list[dict[str, Any]], list[dict[str, Any]], list[int]]] = []
    published: list[list[tuple[str, str, int]]] = []

    async def commit_versions(
        rows: Any, audits: Any, *, targets: Any, **_kw: Any
    ) -> pg_memory.Committed:
        commits.append((list(rows), list(audits), list(targets)))
        store.insert("loom.memory", [dict(r) for r in rows])
        seqs = [(str(r["org"]), str(r["namespace"]), i) for i, r in enumerate(rows)]
        return pg_memory.Committed(list(rows), list(audits), seqs, list(targets))

    async def publish(committed: pg_memory.Committed, **_kw: Any) -> None:
        published.append(list(committed.seqs))

    async def no_rules(*_a: Any, **_kw: Any) -> Any:
        return review_gate.CommitRules(review=None, protection=None)  # type: ignore[arg-type]

    m.setattr(label_scope, "_loader", unserved)
    retired = _retired(m)
    m.setattr(pg, "enabled", lambda: True)
    m.setattr(pg_memory, "commit_versions", commit_versions)
    m.setattr(pg_publish, "publish", publish)
    m.setattr(pg_publish, "_writer", lambda: "human:test")
    m.setattr(review_gate, "orgs_asked", lambda rows: [])
    m.setattr(review_gate, "rules_for", no_rules)
    out, told = await _told(MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO))
    if hidden:
        assert _live(store)[SHADOW] == before[SHADOW]
    return {
        **told,
        "answer": out.model_dump(exclude={"version"}),
        "commits": [
            (
                [
                    (r["namespace"], str(r["memory_id"]), r["tombstoned_at"] is not None)
                    for r in rows
                ],
                [(a["event_type"], a["namespace"], _revision(a)) for a in audits],
                targets,
            )
            for rows, audits, targets in commits
        ],
        "published": [len(seqs) for seqs in published],
        "live": sorted(_live(store)),
        "retired": sorted(retired),
    }


# The ids of a requirement's version in the shadow and of its version under the namespace
# itself.
LABELLED_ID = "44444444-4444-4444-4444-444444444444"
TARGET_ID = "55555555-5555-5555-5555-555555555555"


async def test_under_postgres_a_kind_record_stays_with_the_target_version_a_delete_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, under the Postgres authority, a delete of a requirement's version in the
    shadow that its caller is served, beside the key's version under the namespace itself
    that carries a removal the caller does not hold, commits or owes anything for that
    version, or when the retirement its publication owes judges the key's record by
    another row than its writer's under the target: the record, which only a row of the
    namespace itself is written beside, is that version's, and stays while it is live.
    Without that version the same delete retires the record. The retirement
    (`pg_records.retire`) is faked as its statement judges a head (`_HEAD_WRITER_LIVE`)."""
    seen = {}
    for world in ("hidden", "none"):
        with monkeypatch.context() as m:
            seen[world] = await _kind_record_under_postgres(m, hidden=world == "hidden")
    hidden_world, none_world = seen["hidden"], seen["none"]
    assert hidden_world["answer"] == none_world["answer"]
    assert hidden_world["commits"] == none_world["commits"]
    assert (hidden_world["noted"], hidden_world["touched"]) == (
        none_world["noted"],
        none_world["touched"],
    )
    # The served version, in the shadow, is labelled: its label is noted in both worlds.
    assert hidden_world["touched"] and hidden_world["noted"]
    assert hidden_world["commits"] == [([(SHADOW, LABELLED_ID, True)], [True])]
    assert hidden_world["retired"] == none_world["retired"] == [(NS, "requirement", [KEY])]
    assert (hidden_world["record_kept"], none_world["record_kept"]) == (True, False)


async def _kind_record_under_postgres(m: pytest.MonkeyPatch, *, hidden: bool) -> dict[str, Any]:
    """memory.delete under the Postgres authority of a requirement's version in the shadow
    that the caller is served, beside, when `hidden`, the key's version under the namespace
    itself carrying a removal the caller does not hold, whose writer's record the key
    holds. The commit and its publication are recorded in place of Postgres, and the
    record retirement the commit owes runs (`pg_publish.retire_kind_records`) over a
    retirement that keeps the record while its writer has a live row of the kind under the
    name it is asked about. What the call answered and committed, the retirements asked
    for, and whether the record stays."""
    from server.core import pg
    from server.memory.store import pg_memory, pg_publish, pg_records, review_gate

    store = MemoryStore()
    wire_memory_store(m, store)
    m.setattr(write.labels, "record_write", _nothing)
    m.setattr(write.labels, "items_of_set", _no_items)
    _scope(m, served=True)
    await mem.handle_memory_set(_procedure("check the logs", label=LABELLED))
    stored = _live(store)[SHADOW]
    served = {**stored, "memory_type": "requirement", "memory_id": LABELLED_ID}
    target = {
        **served,
        "memory_id": TARGET_ID,
        "namespace": NS,
        "version": int(served["version"]) - 1,
        "label_set_id": 0,
        "input_namespaces": [],
        "reach_removed": ["r9#0"],
    }
    store.versions.clear()
    store.embeddings.clear()
    store.insert("loom.memory", [served, *([target] if hidden else [])])
    before = {k: dict(r) for k, r in _live(store).items()}

    async def unheld(org: str, targets: tuple[str, ...] | None) -> Any:
        # The shadow's label set is read; the removal the target version carries is not.
        return label_scope.LabelScope(
            targets=targets,
            unheld={NS: ("r9#0",)},
            shadows={SHADOW: (LABELLED.label_set_id,)},
            loaded={SHADOW: frozenset({LABELLED.label_set_id})},
        )

    owing: list[Any] = []
    commits: list[tuple[list[tuple[str, str, bool]], list[bool]]] = []

    async def commit_versions(
        rows: Any, audits: Any, *, targets: Any, **_kw: Any
    ) -> pg_memory.Committed:
        rows = list(rows)
        commits.append(
            (
                [
                    (r["namespace"], str(r["memory_id"]), r["tombstoned_at"] is not None)
                    for r in rows
                ],
                [pg_memory.deleted_kind_record(r) for r in rows],
            )
        )
        store.insert("loom.memory", [dict(r) for r in rows])
        seqs = [(str(r["org"]), str(r["namespace"]), i) for i, r in enumerate(rows)]
        owing.extend(
            pg_publish.OwedRecord(r, seq, 9)
            for r, seq in zip(rows, seqs, strict=True)
            if pg_memory.deleted_kind_record(r)
        )
        return pg_memory.Committed(rows, list(audits), seqs, [targets] * len(rows))

    async def no_rules(*_a: Any, **_kw: Any) -> Any:
        return review_gate.CommitRules(review=None, protection=None)  # type: ignore[arg-type]

    retired: list[tuple[str, str, list[str]]] = []
    record = {"agent": target["agent"], "user_id": "-", "session_id": "-", "kept": True}

    async def retire(
        org: str, namespace: str, *, kind: str, schema_name: str, keys: list[str], then: Any
    ) -> None:
        # The record's writer has a live row of the kind at its key under `namespace`.
        retired.append((namespace, schema_name, keys))
        record["kept"] = any(
            r["namespace"] == namespace
            and r["memory_key"] in keys
            and r["memory_type"] == kind
            and r["tombstoned_at"] is None
            and (r["agent"], r["user_id"], r["session_id"])
            == (record["agent"], record["user_id"], record["session_id"])
            for r in store.final().values()
        )
        await then("conn")

    async def cleared(*_a: Any, **_kw: Any) -> None:
        return None

    m.setattr(label_scope, "_loader", unheld)
    _retired(m)
    m.setattr(pg, "enabled", lambda: True)
    m.setattr(pg_memory, "commit_versions", commit_versions)
    m.setattr(pg_memory, "complete_in", cleared)
    m.setattr(pg_publish, "publish", _nothing)
    m.setattr(pg_publish, "_writer", lambda: "human:test")
    m.setattr(pg_records, "retire", retire)
    m.setattr(review_gate, "orgs_asked", lambda rows: [])
    m.setattr(review_gate, "rules_for", no_rules)
    out, told = await _told(MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO))
    assert await pg_publish.retire_kind_records(owing, send=_nothing) is None
    if hidden:
        assert _live(store) == {NS: before[NS]}
    return {
        **told,
        "answer": out.model_dump(exclude={"version"}),
        "commits": commits,
        "retired": retired,
        "record_kept": record["kept"],
    }


async def _told(body: MemoryDeleteInput) -> tuple[Any, dict[str, Any]]:
    """memory.delete of `body` in a request of its own: its answer, and the labels the
    request noted for its audit rows and whether it touched a labelled row."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        out = await mem.handle_memory_delete(body)
        touched = request_work.touched_labelled()
    noted = sorted(repr((k, v)) for k, v in work.row_labels.items())
    return out, {"noted": noted, "touched": touched}


async def _nothing(*_a: Any, **_kw: Any) -> None:
    return None


async def _no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
    return 0, ()


def _served_beside(hidden: dict[str, Any]) -> dict[str, Any]:
    """A version of the key under the namespace itself, newer than `hidden`, that every
    reader is served."""
    return {
        **hidden,
        "memory_type": "procedural",
        "memory_id": "22222222-2222-2222-2222-222222222222",
        "namespace": NS,
        "version": int(hidden["version"]) + 1,
        "label_set_id": 0,
        "reach_removed": [],
        "input_namespaces": [],
    }


def _revision(audit: dict[str, Any]) -> tuple[str, str, bool]:
    """What a `memory.revision` row names: the key, the memory id and whether the
    revision is a tombstone."""
    import json

    subject = json.loads(audit["subject"])
    return subject["memory_key"], subject["memory_id"], subject["tombstoned"]


async def test_a_kind_record_goes_under_the_target_with_a_row_deleted_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kind row stored in the shadow, by a previous build's record op or by memory.move,
    which keeps its source's label, has its key's records under the target, where every
    record op writes them. Fails when they are retired under the shadow's name, which
    holds none: the records would keep serving the deleted text under the target."""
    from server.core import pg

    asked: list[str] = []

    async def kind_records(org: str, namespace: str, keys: list[str], **_kw: Any) -> None:
        asked.append(namespace)

    async def nothing(*_a: Any, **_kw: Any) -> Any:
        return (0, 0)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(mem, "get_client", lambda: None)
    monkeypatch.setattr(mem, "_retire_searched", nothing)
    monkeypatch.setattr(mr, "tombstone_kind_records", kind_records)
    monkeypatch.setattr(mr, "downgrade_consolidated_dependents", nothing)
    await mem._retire_derived(_row(SHADOW, "requirement"), version=8, op="memory.delete")
    assert asked == [NS]


async def test_a_wide_delete_removes_the_other_name_version_of_the_served_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the versions a delete removes with the served one come from the wide
    read, which holds one head a name, maybe another identity's: the served identity's
    version under the other name stays live, and another identity's goes."""
    from server.memory.domain.labels import Pair

    served = _row(SHADOW, agent="b", label_set_id=LABELLED.label_set_id)
    theirs = _row(NS, agent="c", memory_id="22222222-2222-2222-2222-222222222222")
    ours = _row(NS, agent="b", memory_id="33333333-3333-3333-3333-333333333333")
    asked: list[str] = []
    gone: list[Any] = []

    async def key_pair(identity: Any, key: str, **_kw: Any) -> Pair[Any]:
        asked.append(identity.agent)
        if identity.agent == "a":
            return Pair(served=None, hidden=(), live=())
        if identity.agent == "*":
            return Pair(served=served, hidden=(), live=(served, theirs))
        return Pair(served=served, hidden=(), live=(served, ours))

    async def unannounced(rows: Any, **_kw: Any) -> list[Any]:
        gone.extend(rows)
        return list(rows)

    async def nothing(*_a: Any, **_kw: Any) -> Any:
        return (0, 0)

    @asynccontextmanager
    async def removal(*_a: Any, **_kw: Any) -> Any:
        yield

    async def announce(*_a: Any, **_kw: Any) -> bool:
        return False

    monkeypatch.setattr(mem.labels, "key_pair", key_pair)
    monkeypatch.setattr(mem, "tombstone_unannounced", unannounced)
    monkeypatch.setattr(mem, "_write_tombstone_row", nothing)
    monkeypatch.setattr(mem, "_retire_followers", nothing)
    monkeypatch.setattr(mem, "_retire_summaries", nothing)
    monkeypatch.setattr(mem, "_removal", removal)
    monkeypatch.setattr(mem.webhooks, "announce", announce)
    monkeypatch.setattr(mem, "assert_own_row", lambda *_a, **_kw: None)
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert out.tombstoned is True
    assert asked == ["a", "*", "b"]
    assert gone == [ours]


async def test_a_plain_set_over_a_served_shadow_version_keeps_its_label(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an unlabelled revision of a labelled value lands in the target, where a
    reader the label excludes would read text built from the labelled one."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    out = await mem.handle_memory_set(_body("revised"))
    live = _live(store)
    assert list(live) == [SHADOW]
    assert live[SHADOW]["value"] == '"revised"'
    assert live[SHADOW]["input_namespaces"] == list(LABELLED.entries)
    assert out._label is not None and out._label.entries == LABELLED.entries


async def test_a_set_over_a_hidden_version_answers_as_over_no_version(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write compares against, inherits from or names a version the caller
    is not served: its reply differs from a first write of another key, or the hidden
    version stays live beside the row it stored."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)
    over_hidden = await mem.handle_memory_set(_body("mine"))
    first = await mem.handle_memory_set(_body("mine", key="fresh"))
    assert _reply(over_hidden) == _reply(first)
    live = _live(store)
    assert list(live) == [NS]
    assert live[NS]["label_set_id"] == 0 and live[NS]["input_namespaces"] == []


def _beside(store: MemoryStore, **cols: Any) -> dict[str, Any]:
    """A newer unlabelled version of the shadow head under the target, as a previous build's
    write leaves it beside a labelled one."""
    shadow = _live(store)[SHADOW]
    row = {
        **shadow,
        "memory_id": "22222222-2222-2222-2222-222222222222",
        "namespace": NS,
        "version": int(shadow["version"]) + 1,
        "label_set_id": 0,
        "input_namespaces": [],
        **cols,
    }
    store.insert("loom.memory", [row])
    return row


@pytest.mark.parametrize("under_the_other_name", [False, True])
async def test_a_proposal_over_a_fact_its_caller_is_served_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, under_the_other_name: bool
) -> None:
    """Fails when a proposal lands over an accepted fact the caller is served in the
    shadow, where the namespace-wide fact read does not look: as the served version, or
    as an older version under the other name than a served proposal, which the write
    would tombstone. Either way the fact would be retired for an untested value. Over the
    served shadow version the proposal would store that version's label, apart from every
    reviewer of the target, and is refused `review_required` before the fact guard."""
    from server.core.errors import AuthInsufficientError

    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("accepted", label=LABELLED))
    if under_the_other_name:
        _beside(store, status="proposed", requires_review=1, value='"on trial"')
        with pytest.raises(HTTPException) as refused:
            await mem.handle_memory_set(_body("untested", proposed=True))
        assert refused.value.status_code == 409
        assert refused.value.detail["code"] == "KEY_HOLDS_FACT"
    else:
        with pytest.raises(AuthInsufficientError) as held:
            await mem.handle_memory_set(_body("untested", proposed=True))
        assert held.value.extra["reason"] == "review_required"
    assert _live(store)[SHADOW]["value"] == '"accepted"'


async def test_a_proposal_over_a_hidden_fact_leaves_it_and_answers_as_over_none(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a proposal tombstones an accepted fact under the other name that its
    caller is not served, or is refused or answered differently because of it."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("accepted", label=LABELLED))
    _scope(monkeypatch, served=False)
    over_hidden = await mem.handle_memory_set(_body("untested", proposed=True))
    first = await mem.handle_memory_set(_body("untested", key="fresh", proposed=True))
    assert _reply(over_hidden, "next") == _reply(first, "next")
    live = _live(store)
    assert (live[SHADOW]["status"], live[SHADOW]["value"]) == ("active", '"accepted"')
    assert live[NS]["status"] == "proposed"


async def test_a_proposal_stored_as_a_duplicate_leaves_a_hidden_fact(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a proposal the conflict check judges a duplicate, stored with that status
    rather than `proposed`, tombstones an accepted fact under the other name that its
    caller is not served."""
    from server.memory.app import conflicts as cf
    from server.memory.domain.conflicts import ConflictResult

    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("accepted", label=LABELLED))
    _scope(monkeypatch, served=False)

    async def duplicate(**_kw: Any) -> ConflictResult:
        return ConflictResult(verdict="duplicate", peers=[], duplicate_of_id="m-canonical")

    monkeypatch.setattr(cf, "check_on_commit", duplicate)
    await mem.handle_memory_set(_body("untested", proposed=True))
    live = _live(store)
    assert live[NS]["status"] == "duplicate"
    assert (live[SHADOW]["status"], live[SHADOW]["value"]) == ("active", '"accepted"')


async def test_a_delete_of_a_hidden_only_key_answers_as_for_a_missing_key(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delete over a key whose only version the caller is not served answers
    otherwise than over a key with none, or removes that version, whose writer did not ask
    for it gone."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)
    hidden = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    missing = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key="never", **WHO)
    )
    assert hidden.model_dump(exclude={"version"}) == missing.model_dump(exclude={"version"})
    assert hidden.tombstoned is False
    assert list(_live(store)) == [SHADOW]


def _records(monkeypatch: pytest.MonkeyPatch) -> list[governance_journal.Change]:
    """The governance records the call writes, each before its removal's first write."""
    records: list[governance_journal.Change] = []

    async def record(changes: Any, **_kw: Any) -> list[str]:
        batch = [changes] if isinstance(changes, governance_journal.Change) else list(changes)
        records.extend(batch)
        return [c.record_id for c in batch]

    monkeypatch.setattr(governance_journal, "record", record)
    return records


async def test_a_delete_records_both_names_and_retires_the_key_once(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delete over a key live under both names (a previous build's write
    beside a labelled one) files a record under the shadow, leaves the other version's id
    out of its records or names both in one record, which would stay for a version whose
    tombstone was refused, or deletes the key's run ledger once for each version."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_procedure("check the logs", "page the owner", label=LABELLED))
    shadow = _live(store)[SHADOW]
    plain = _beside(store)
    records = _records(monkeypatch)
    retired = _retired(monkeypatch)
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert out.tombstoned is True and _live(store) == {}
    assert [change.namespace for change in records] == [NS, NS]
    assert [change.body for change in records] == [
        {"ids": [plain["memory_id"]]},
        {"ids": [str(shadow["memory_id"])]},
    ]
    assert sorted(retired) == [
        ("procedure_runs", NS),
        ("summaries", NS),
        ("vectors", NS),
        ("vectors", SHADOW),
    ]


async def test_a_delete_whose_other_name_tombstone_fails_still_judges_the_summaries(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failure to tombstone the version under the other name skips the
    summaries that cite the key, which a retry would judge again, or answers as if every
    version went: the version stays and reads serve it next, so its failure is raised for
    the caller to delete again."""
    from server.core.errors import BackendUnavailableError

    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _beside(store)
    retired = _retired(monkeypatch)

    async def failed(*_a: Any, **_kw: Any) -> list[Any]:
        raise BackendUnavailableError("the store is down")

    monkeypatch.setattr(mem, "tombstone_unannounced", failed)
    with pytest.raises(BackendUnavailableError):
        await mem.handle_memory_delete(
            MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
        )
    assert ("summaries", NS) in retired
    assert list(_live(store)) == [SHADOW]


async def test_a_delete_of_a_served_shadow_version_tombstones_it(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    out = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert (out.tombstoned, out.found) == (True, True)
    assert _live(store) == {}


@pytest.mark.parametrize("served", [True, False])
async def test_unpin_acts_on_the_served_version_alone(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, served: bool
) -> None:
    """Fails when unpin changes a version the caller is not served, or answers it."""
    _scope(monkeypatch, served=True)
    await mem.handle_memory_pin(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=served)
    out = await mem.handle_memory_unpin(
        MemoryUnpinInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    head = _live(store)[SHADOW]
    assert out.unpinned is served
    assert bool(head["pinned"]) is not served
    assert out.memory_id == (str(head["memory_id"]) if served else "")


async def test_under_postgres_a_set_is_held_to_the_head_it_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, under the Postgres authority, the head a write is committed above is
    read through the label condition: a live target head carrying a removal the caller
    does not hold then reads as none, the commit's recheck finds it and refuses every
    round, and a set over it never lands where a set over a fresh key would."""
    from server.core import pg
    from server.memory.app import conflicts
    from server.memory.store.pg_memory import HeadMoved, write_recheck

    hidden = mr.MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org=ORG,
        namespace=NS,
        memory_key=KEY,
        memory_type="semantic",
        value="theirs",
        confidence=1.0,
        version=7,
        pinned=False,
        created_at=datetime(2030, 1, 1, tzinfo=UTC),
        expires_at=None,
        reach_removed=["r2#0"],
        **WHO,
    )

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: ("r2#0",)})

    async def heads(*_a: Any, include_tombstoned: bool = False, **_kw: Any) -> list[Any]:
        assert include_tombstoned  # a deleted head comes in the same read
        return [hidden]

    async def scoped(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("the head is read once, with the pair, unscoped by label")

    async def no_holder(*_a: Any, **_kw: Any) -> None:
        return None  # no pinned row holds the key

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(mr, "live_heads_of_key", heads)
    monkeypatch.setattr(mr, "get_by_key", scoped)
    monkeypatch.setattr(conflicts, "start_write_config", lambda *_a: None)
    monkeypatch.setattr(write, "_key_holder", no_holder)
    _cfg, head, _holder, pair, label, _compared = await write._set_fetch_existing(
        _body("mine"), None
    )
    assert (pair.served, pair.hidden, label) == (None, (hidden,), None)
    assert head is hidden
    row = {"pinned": False, "version": hidden.version + 1, "content_sha256": "b" * 64}
    write_recheck(head, row)(vars(hidden))  # the commit finds the head it was held to
    with pytest.raises(HeadMoved):
        write_recheck(None, row)(vars(hidden))


async def _shown(call: Awaitable[Any]) -> Any:
    """A handler's reply as the transport presents it: each derived shadow the request
    was served from named as its target (`gates.handled`)."""
    with request_work.collect_served() as served:
        reply = await call
    return label_scope.present_answer(reply, served.admitted)


def _as_writer(actor: str) -> None:
    """The calls that follow in this test's task write as `actor`, the writer the
    own-writer clause admits (`label_scope.OWN_ACTOR_COLUMNS`)."""
    from server.memory.domain.provenance import pipeline_actor_var

    pipeline_actor_var.set(actor)  # the test's own task context, which no other test reads


@pytest.mark.parametrize("conditional", [False, True])
async def test_the_writer_of_a_row_it_no_longer_reads_revises_and_deletes_it(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, conditional: bool
) -> None:
    """Fails when the own-writer clause does not reach a revision or a delete: the writer
    whose reach no longer admits its labelled row could neither revise nor remove it; or
    when it reaches a read: the writer would still be served the row; or when the
    revision drops the label it replaced."""
    _as_writer("sa:x")
    _scope(monkeypatch, served=True)
    out = await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _scope(monkeypatch, served=False)
    by_id = await mem.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=out.memory_id))
    assert by_id.found is False
    revised = await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(
            org=ORG,
            memory_id=out.memory_id,
            value="revised from r1",
            if_match_sha256=out.content_sha256 if conditional else "",
        )
    )
    assert revised.updated is True
    (head,) = _live(store).values()
    assert (head["namespace"], head["value"]) == (SHADOW, '"revised from r1"')
    assert head["input_namespaces"] == list(LABELLED.entries)
    deleted = await mem.handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **WHO)
    )
    assert (deleted.tombstoned, deleted.found) == (True, True)
    assert _live(store) == {}


async def test_another_writer_meets_a_hidden_row_as_a_random_id(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.get_by_id or memory.update_by_id over a row the caller is not
    served answers otherwise than over an id that names no row, or revises it."""
    _as_writer("sa:x")
    _scope(monkeypatch, served=True)
    out = await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    _as_writer("sa:y")
    _scope(monkeypatch, served=False)
    random_id = "99999999-9999-9999-9999-999999999999"
    for memory_id in (out.memory_id, random_id):
        assert (
            await mem.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=memory_id))
        ).model_dump() == (
            await mem.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=random_id))
        ).model_dump()
    revised = [
        (
            await update_mod.handle_memory_update_by_id(
                MemoryUpdateByIdInput(org=ORG, memory_id=memory_id, value="mine")
            )
        ).model_dump()
        for memory_id in (out.memory_id, random_id)
    ]
    assert revised[0] == revised[1] and revised[0]["updated"] is False
    assert _live(store)[SHADOW]["value"] == '"built from r1"'


async def test_a_reply_over_a_shadow_row_names_the_target(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.set or memory.get_by_id names the derived shadow a served row is
    stored under, once the transport presents its reply (`gates.handled`): the handler
    must note the shadow it served, so the reply names the target alone."""
    _scope(monkeypatch, served=True)
    out = await _shown(mem.handle_memory_set(_body("built from r1", label=LABELLED)))
    by_id = await _shown(
        mem.handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=out.memory_id))
    )
    assert by_id.found and by_id.namespace == NS
    for reply in (out, by_id):
        assert naming.SHADOW_SUFFIX not in reply.model_dump_json()


async def test_under_postgres_a_set_holds_the_version_it_is_served_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the commit holds only the head under the name the write is stored in:
    a conditional write under the other name since passes its precondition on both sides,
    and if_match_sha256 no longer keeps the concurrent writer out."""
    from server.memory.app import set_commit
    from server.memory.store.pg_memory import HeadMoved
    from server.memory.store.rows import identity_key

    admissions: list[Any] = []

    async def commit(_rows: Any, *, admission: Any, **_kw: Any) -> None:
        admissions.append(admission)

    monkeypatch.setattr(set_commit.pg_publish, "commit", commit)
    served = _row(NS, content_sha256="a" * 64)
    row = {**vars(_row(SHADOW)), "version": 8, "content_sha256": "b" * 64}
    w = set_commit._SetWrite(
        input=_body("mine", label=LABELLED, if_match_sha256="a" * 64),
        version=8,
        retyped_from="",
        existing=served,
        expires_at=None,
        head=None,  # no row under the shadow yet
        memory_row=row,
    )
    await set_commit.commit_set_rows(w, [row], 0)
    (admission,) = admissions
    assert admission.head_keys == (identity_key(served),)
    admission.recheck(identity_key(served), vars(served))  # unchanged: the write lands
    with pytest.raises(HeadMoved):
        admission.recheck(identity_key(served), {**vars(served), "version": 9})
    admission.recheck(identity_key(row), None)  # its own name still holds no row


@pytest.mark.parametrize(("served", "counted"), [(True, 1), (False, 0)])
async def test_a_delete_version_counts_only_the_summaries_its_caller_reads(
    monkeypatch: pytest.MonkeyPatch, served: bool, counted: int
) -> None:
    """Fails when memory.delete_version counts the summaries that cite the key in the
    derived shadow its caller is not served: its reply's counts would say they exist."""
    _scope(monkeypatch, served=served)
    summary = {"namespace": SHADOW, "label_set_id": LABELLED.label_set_id, "reach_removed": []}

    async def downgrade(org: str, namespace: str, key: str, **kw: Any) -> tuple[int, int]:
        scope = kw["served"]
        kept = sum(
            1
            for s in [summary]
            if scope is None or label_scope.admits(s, scope, table="loom.memory")
        )
        return kept, kept

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(mr, "downgrade_consolidated_dependents", downgrade)
    for name in ("_history_in_clickhouse", "_key_moved_on", "_retire_followers", "_close_check"):
        monkeypatch.setattr(mem, name, nothing)
    monkeypatch.setattr(mem.webhooks, "announce", nothing)
    monkeypatch.setattr(mem, "get_client", lambda: None)
    out = await mem.finish_delete_check(_row(NS), {"checked": 7, "tombstone": 8})
    assert out.tombstoned is True
    assert (out.dependents_tombstoned, out.dependents_downgraded) == (counted, counted)


async def test_a_hypothesis_set_over_a_hidden_one_is_heard_as_a_new_row(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the hypothesis status logic judges a write against the version under
    the name the row lands in that its caller is not served: the row's tags are the
    caller's own, not set against the evidence, so its status must be recomputed."""
    from server.memory.store import lifecycle

    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("latency rises", label=LABELLED, memory_type="hypothesis"))
    _scope(monkeypatch, served=False)
    heard: list[tuple[str, list[str]]] = []

    async def hook(org: str, namespace: str, keys: list[str], **kw: Any) -> None:
        heard.append((namespace, list(kw["hypotheses"])))

    monkeypatch.setattr(lifecycle, "_experiment_hook", hook)
    await mem.handle_memory_set(_body("latency falls", label=LABELLED, memory_type="hypothesis"))
    assert (SHADOW, [KEY]) in heard


async def test_a_set_whose_union_widens_past_the_limit_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a keyed write stores the union of its own label and the served
    version's past the limit a computed label is refused at. A write that adds no
    namespace keeps the version's label."""
    from server.core.errors import LabelTooWideError
    from server.settings import settings

    _scope(monkeypatch, served=True)
    await mem.handle_memory_set(_body("built from r1", label=LABELLED))
    monkeypatch.setattr(settings, "write_label_max_namespaces", 1)
    wider = LabelSet(("r2#0",), (), "bot", "agent")
    with pytest.raises(LabelTooWideError) as refused:
        await mem.handle_memory_set(_body("built from r1 and r2", label=wider))
    assert refused.value.extra["namespaces"] == ["r1", "r2"]
    assert _live(store)[SHADOW]["value"] == '"built from r1"'
    await mem.handle_memory_set(_body("built from r1 again", label=LABELLED))
    assert _live(store)[SHADOW]["value"] == '"built from r1 again"'


def _kind_write_reads(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The reads and checks a record op makes before its row, answered as for a first
    record with no edges, and its record write, whose inputs come back in the list."""
    from server.memory.api.models_kinds import KindState
    from server.memory.app import kind_records, records, upstream_settle

    written: list[Any] = []

    async def nothing(*_a: Any, **_kw: Any) -> Any:
        return None

    async def no_heads(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {}

    async def checked(*_a: Any, **kw: Any) -> tuple[str, list[str]]:
        return "low", []

    async def no_edges(*_a: Any, **kw: Any) -> Any:
        return upstream_settle.DependsOnCheck()

    async def write_record(input: Any, **_kw: Any) -> Any:
        written.append(input)
        stated = {
            "record_id": "r",
            "superseded_record_id": "",
            "_fields": {},
            "_prior_fields": None,
        }
        return type("Record", (), stated)()

    monkeypatch.setattr(kind_records, "require_kinds_open", nothing)
    monkeypatch.setattr(kind_records, "held_writer_heads", no_heads)
    monkeypatch.setattr(kind_records, "ensure_kind_schema", nothing)
    monkeypatch.setattr(kind_records, "checked_text", checked)
    monkeypatch.setattr(upstream_settle, "check_edges", no_edges)
    monkeypatch.setattr(records, "write_record", write_record)
    monkeypatch.setattr(kind_records, "tombstone_kind_records", nothing)

    async def state(*_a: Any, **_kw: Any) -> KindState:
        return KindState(kind="requirement")

    monkeypatch.setattr(kind_records, "_written_state", state)
    return written


async def _in_shadow(value: Any, memory_type: str) -> None:
    """A row of `memory_type` stored in the shadow under `LABELLED` by an in-process write
    that sets no `_kind_row`, as a previous build, memory.move or a copy stored a kind's
    row there."""
    await mem.handle_memory_set(_body(value, label=LABELLED, memory_type=memory_type))


async def _labelled(*_a: Any) -> LabelSet:
    """The label a wire write computes: `LABELLED`."""
    return LABELLED


async def test_a_decision_row_over_a_served_shadow_version_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision's record is stored in the namespace, and a redaction pairs it with the
    namespace's versions of the key, so `decision.record`'s row write
    (`set_decision_row`), served the key's labelled version, is refused 422
    `label_too_wide`, cause `record`, before anything is stored. Fails when the row takes
    the served version's label and lands in the shadow, apart from its record."""
    from server.core.errors import LabelTooWideError
    from server.memory.app import decision, kind_records

    _scope(monkeypatch, served=True)
    await _in_shadow("we chose the queue", "decision")
    before = list(store.versions)

    async def checked(*_a: Any, **kw: Any) -> tuple[str, list[str]]:
        return "low", []

    monkeypatch.setattr(decision, "checked_text", checked)
    monkeypatch.setattr(kind_records, "checked_text", checked)
    with pytest.raises(LabelTooWideError) as refused:
        await decision.set_decision_row(
            org=ORG,
            namespace=NS,
            run_id="-",
            key=KEY,
            payload={
                "category": "storage",
                "scenario": "which store holds the sessions",
                "reasoning": "it fits the write rate",
                "outcome": "a key-value store",
                "alternatives": "one file per session",
            },
            tags=["decision"],
            valid_at=None,
            files=None,
            source_class=None,
            source_resource_id="",
            **WHO,
        )
    extra = refused.value.extra
    assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, ["r1"])
    assert store.versions == before


async def test_a_requirement_recorded_over_a_served_shadow_version_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`requirement.record` served the key's labelled version is refused 422
    `label_too_wide`, cause `record`, and stores neither the row nor its record; so is a
    pin of that version. A redaction of the version right before the head then purges no
    record. Fails when the row lands in the shadow and its record in the target: a pin
    then copies the record op's version, and the redaction of that version purges the
    record (1) while the live requirement still serves its text."""
    import json as _json

    from server.core.errors import LabelTooWideError
    from server.memory.api.models_kinds import RequirementRecordInput
    from server.memory.app import curation, kind_records
    from server.memory.domain.redaction_lineage import RecordStamp, Version
    from server.memory.store.history import HistoryTarget

    _scope(monkeypatch, served=True)
    await _in_shadow("Pages load in three seconds.", "requirement")
    await _in_shadow("Pages load in two seconds.", "requirement")
    before = list(store.versions)
    written = _kind_write_reads(monkeypatch)
    sent = RequirementRecordInput(
        org=ORG, namespace=NS, agent="a", memory_key=KEY, name="latency", statement="Pages load."
    )
    with pytest.raises(LabelTooWideError) as refused:
        await kind_records.handle_requirement_record(sent)
    assert refused.value.extra["cause"] == "record"
    assert (store.versions, written) == (before, [])
    head = _live(store)[SHADOW]
    monkeypatch.setattr(write, "_write_label", _labelled)
    with pytest.raises(LabelTooWideError):
        await mem.handle_memory_pin_op(_body(_json.loads(head["value"]), memory_type="requirement"))
    assert store.versions == before

    shadow = sorted(
        (r for r in store.versions if r["namespace"] == SHADOW and r["memory_key"] == KEY),
        key=lambda r: int(r["version"]),
    )
    named = shadow[-2]
    stamped = [
        RecordStamp("r", int(named["version"]) + 1, _json.dumps(_fields_of(w)), "requirement")
        for w in written
    ]

    async def kind_records_of(*_a: Any, **_kw: Any) -> list[RecordStamp]:
        return stamped

    async def versions_of(key: Any, _ids: Any) -> list[Version]:
        return [
            Version(int(r["version"]), str(r["content_sha256"]))
            for r in store.versions
            if r["namespace"] == key[1] and r["memory_key"] == KEY
        ]

    purged: list[Any] = []

    async def purge(*args: Any) -> None:
        purged.append(args)

    async def bump(*_a: Any) -> None:
        return None

    monkeypatch.setattr(mr, "kind_records", kind_records_of)
    monkeypatch.setattr(mr, "key_versions", versions_of)
    monkeypatch.setattr(mr, "purge_kind_records", purge)
    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    target = HistoryTarget.from_row({**named, "org": ORG})
    live = _live(store)[SHADOW]
    heads: dict[str, Any] = {SHADOW: _Head(str(live["memory_id"]), int(live["version"]))}
    count = await curation._purge_kind_records(ORG, target, [int(named["version"])], heads)
    assert (count, purged) == (0, [])


class _Head(NamedTuple):
    """A live head as the record purge reads it."""

    memory_id: str
    version: int


async def test_a_decision_set_under_a_label_stored_apart_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """memory.set of a decision, or of a row tagged one, under a label that narrows its
    readers is refused 422 `label_too_wide`, cause `record`, with nothing stored, as a
    decision's record op is. The same label on a fact stores the row in the shadow. Fails
    when the decision row lands in the shadow."""
    from server.core.errors import LabelTooWideError

    _scope(monkeypatch, served=True)
    monkeypatch.setattr(write, "_write_label", _labelled)
    for sent in (
        _body("we chose the queue", memory_type="decision"),
        _body("we chose the queue", tags=["decision"]),
    ):
        with pytest.raises(LabelTooWideError) as refused:
            await write.handle_memory_set_op(sent)
        extra = refused.value.extra
        assert (extra["cause"], extra["namespaces"]) == ("record", ["r1"])
    assert store.versions == []
    await write.handle_memory_set_op(_body("the queue holds a day", memory_type="semantic"))
    assert list(_live(store)) == [SHADOW]


@pytest.mark.parametrize("op", ["set", "pin", "bulk_set"])
async def test_a_held_restatement_of_a_decision_under_a_label_stored_apart_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A person stands behind a decision stored in the namespace. An agent's restatement of
    it, sent as a fact (memory.set, memory.pin, or a memory.bulk_set entry written alone)
    under a label stored apart, keeps the held head's type (`_as_held`), after the write
    was judged by its own: it is judged again, and refused 422 `label_too_wide`, cause
    `record`, with nothing stored. Fails when the restatement is stored in the shadow as a
    decision, beside the person's version and apart from the namespace's record."""
    from server.core.errors import LabelTooWideError
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.app import bulk_labels
    from server.memory.store import protection_gate

    value = "we chose the queue"
    await mem.handle_memory_set(_body(value, memory_type="decision"))
    before = list(store.versions)
    _scope(monkeypatch, served=True)
    monkeypatch.setattr(write, "_write_label", _labelled)
    monkeypatch.setattr(protection_gate, "holds", lambda head: True)
    if op == "bulk_set":

        async def entry_label(*_a: Any, **_kw: Any) -> LabelSet:
            return LABELLED

        monkeypatch.setattr(labels, "entry_label", entry_label)
        sent = MemoryBulkSetInput(
            org=ORG, namespace=NS, entries=[{"memory_key": KEY, "value": value}], **WHO
        )
        out = await bulk_labels.handle_memory_bulk_set_op(sent)
        (result,) = out.written
        assert result.conflict_verdict == "write_refused"
        assert result.next.startswith("VALIDATION_FAILED")
    else:
        handler = write.handle_memory_set_op if op == "set" else mem.handle_memory_pin_op
        with pytest.raises(LabelTooWideError) as refused:
            await handler(_body(value))
        extra = refused.value.extra
        assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, ["r1"])
    assert store.versions == before
    assert list(_live(store)) == [NS]


@pytest.mark.parametrize(
    ("sent_type", "classified", "refused"),
    [("semantic", "decision", True), ("decision", "semantic", False)],
    ids=["classified_a_decision", "classified_a_fact"],
)
async def test_a_classified_write_is_judged_by_the_type_it_is_stored_under(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    sent_type: str,
    classified: str,
    refused: bool,
) -> None:
    """A namespace may register a kind's type for its classify hook, so memory.set with
    `classify` is refused a label stored apart when the hook types the row a decision,
    whatever type the caller sent, and a row the hook types a fact is stored in the
    shadow. Fails when the flag is judged by the type the caller sent."""
    from server.core.errors import LabelTooWideError
    from server.memory.app import classify, namespace_types

    async def configured(*_a: Any) -> tuple[str, str]:
        return "https://classify.example", ""

    async def registered(*_a: Any) -> list[dict[str, Any]]:
        return [{"memory_type": "decision"}, {"memory_type": "semantic"}]

    async def typed(**_kw: Any) -> str:
        return classified

    monkeypatch.setattr(classify, "get_namespace_classify_config", configured)
    monkeypatch.setattr(namespace_types, "list_type_configs", registered)
    monkeypatch.setattr(classify, "classify", typed)
    _scope(monkeypatch, served=True)
    monkeypatch.setattr(write, "_write_label", _labelled)
    sent = MemorySetInput(
        org=ORG,
        namespace=NS,
        memory_key=KEY,
        value="we chose the queue",
        memory_type=sent_type,
        classify=True,
        **WHO,
    )
    if refused:
        with pytest.raises(LabelTooWideError) as refusal:
            await write.handle_memory_set_op(sent)
        assert (refusal.value.extra["cause"], refusal.value.extra["namespaces"]) == (
            "record",
            ["r1"],
        )
        assert store.versions == []
        return
    await write.handle_memory_set_op(sent)
    (row,) = _live(store).values()
    assert (row["namespace"], row["memory_type"]) == (SHADOW, "semantic")


@pytest.mark.parametrize(
    ("memory_type", "tags"),
    [("decision", None), ("semantic", ["decision"])],
    ids=["decision", "tagged_now"],
)
async def test_a_revision_of_a_kind_row_in_the_shadow_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, memory_type: str, tags: Any
) -> None:
    """memory.update_by_id of a decision's row stored in the shadow, or of a shadow row it
    would tag a decision, is refused 422 `label_too_wide`, cause `record`, naming no
    namespace, with nothing stored: a previous build, memory.move or a copy stored such a
    row there. Fails when the revision stores a decision version in the shadow, apart from
    the namespace's record."""
    from server.core.errors import LabelTooWideError

    _scope(monkeypatch, served=True)
    await _in_shadow("we chose the queue", memory_type)
    before = list(store.versions)
    head = _live(store)[SHADOW]
    sent = MemoryUpdateByIdInput(
        org=ORG, memory_id=str(head["memory_id"]), value="we chose the log", tags=tags
    )
    with pytest.raises(LabelTooWideError) as refused:
        await update_mod.handle_memory_update_by_id(sent)
    extra = refused.value.extra
    assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, [])
    assert store.versions == before


def _fields_of(input: Any) -> dict[str, Any]:
    """The fields a record write stated, by name."""
    return {name: f.value for name, f in input.fields.items() if f.state == "value"}
