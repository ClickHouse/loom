"""`memory.dedup_resolve` over a pair stored apart: a labelled row is stored in its
target's derived shadow, where `memory.dedup_list` and the worklist's duplicate kind list
it, and the resolve reads, judges and writes it there, under the caller's label scope.

The store is faked at the reads and writes the handler reaches: by id under the exact name
given, as `heads_by_ids_for_write` locates (`namespace = {ns}`, `namespace = $3`), or
through the request's label scope of the target, as `live_heads` reads both names. Each
records the statements it stands for, so a hidden row's cost shows."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope, RequestedRow
from server.memory.store.rows import IdHead, MemoryRow

ORG, NS = "clickhouse", "finance"
SHADOW = naming.shadow_of(NS)
READ, HIDDEN = 7, 9  # the shadow's label set the caller reads, and one it does not
REMOVED = "r9#0"  # a removal entry the caller does not hold
_NOT_FOUND = (404, "DEDUP_PAIR_NOT_FOUND")
CANON = "11111111-1111-1111-1111-111111111111"
DUP = "22222222-2222-2222-2222-222222222222"


def _row(mid: str, namespace: str = NS, **over: Any) -> MemoryRow:
    """A live row; one stored in the shadow under the set the caller reads unless `over`
    names another."""
    base: dict[str, Any] = {
        "memory_id": mid,
        "org": ORG,
        "namespace": namespace,
        "agent": "a" if mid == CANON else "b",
        "user_id": "u",
        "session_id": "s",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": "v",
        "content_sha256": "c" * 64,
        "confidence": 0.8,
        "version": 1,
        "pinned": False,
        "created_at": datetime(2026, 5, 18),
        "expires_at": None,
    }
    if naming.is_shadow(namespace):
        base |= {"label_set_id": READ, "input_namespaces": [NS, "legal"]}
    return MemoryRow(**(base | over))


def _dup(namespace: str = NS, **over: Any) -> MemoryRow:
    return _row(DUP, namespace, status="duplicate", duplicate_of=CANON, **over)


class _Table:
    """The heads of `loom.memory` by (namespace, memory id), read and written as the store
    does, and the statements each read stands for."""

    def __init__(self, rows: Sequence[MemoryRow]) -> None:
        self.rows = {(r.namespace, r.memory_id): r for r in rows}
        self.statements: list[tuple[Any, ...]] = []
        self.written: list[tuple[str, str, str, bool]] = []
        self.announced: list[dict[str, Any]] = []
        self.moves: dict[tuple[str, str], MemoryRow] = {}  # heads rewritten after the read

    def _named(self, scope: LabelScope) -> list[MemoryRow]:
        names = label_scope.read_names(scope, table="loom.memory")
        return [r for r in self.rows.values() if r.org == ORG and r.namespace in names]

    async def live_heads(
        self,
        org: str,
        ids: Sequence[str],
        namespaces: Sequence[str],
        *,
        label: LabelScope | None = None,
        **_: Any,
    ) -> list[IdHead]:
        """One statement over the names of `label`, the request's scope unless given; a
        head that scope leaves out is dropped after it."""
        scope = label if label is not None else await label_scope.scope(org, namespaces)
        self.statements.append(("live_heads", tuple(sorted(ids))))
        heads = [
            IdHead(
                r.namespace,
                r.memory_id,
                r.tombstoned_at,
                r.status,
                False,
                reach_removed=tuple(r.reach_removed),
                label_set_id=r.label_set_id,
                actor=r.actor,
                input_namespaces=tuple(r.input_namespaces),
                content_sha256=r.content_sha256 or "",
            )
            for r in self._named(scope)
            if r.memory_id in ids
        ]
        return [h for h in heads if label_scope.admits(h, scope, table="loom.memory")]

    async def heads_by_ids_for_write(
        self, org: str, namespace: str, memory_ids: Sequence[str], **_: Any
    ) -> dict[str, MemoryRow]:
        """The locate, then the heads' read when it located a key."""
        self.statements.append(("locate", namespace, tuple(memory_ids)))
        held = {m: r for m in memory_ids if (r := self.rows.get((namespace, m))) is not None}
        if held:
            self.statements.append(("heads", namespace, tuple(sorted(held))))
        return {m: r for m, r in held.items() if r.tombstoned_at is None}

    async def heads_for_write(self, *a: Any, **k: Any) -> dict[str, MemoryRow]:
        """A write's read of its heads: the rewrites made since the pair was read land
        first."""
        for key, row in self.moves.items():
            self.rows[key] = row
        self.moves = {}
        return await self.heads_by_ids_for_write(*a, **k)

    async def insert(self, rows: list[dict[str, Any]], read: Sequence[Any], **_: Any) -> int:
        for row in rows:
            key = (str(row["namespace"]), str(row["memory_id"]))
            gone = row["tombstoned_at"] is not None
            self.written.append((*key, str(row["status"]), gone))
            self.rows[key] = self.rows[key].model_copy(
                update={
                    "status": row["status"],
                    "duplicate_of": row["duplicate_of"],
                    "tombstoned_at": row["tombstoned_at"],
                    "version": row["version"],
                }
            )
        return len(rows)

    def install(self, monkeypatch: pytest.MonkeyPatch, scope: Any) -> None:
        from server.memory.app import webhooks
        from server.memory.store import dedup, lifecycle, reads

        async def mirror(*_a: Any, **_k: Any) -> None:
            return None

        async def announce(changes: Sequence[Any], **_: Any) -> bool:
            self.announced.extend(change for _, change in changes)
            return False

        monkeypatch.setattr(label_scope, "_loader", scope)
        monkeypatch.setattr(reads, "live_heads", self.live_heads)
        # The pair's read of the heads it found, by id (`served_heads_by_ids`).
        monkeypatch.setattr(reads, "_heads_by_ids", self.heads_by_ids_for_write)
        monkeypatch.setattr(lifecycle, "heads_by_ids_for_write", self.heads_for_write)
        monkeypatch.setattr(dedup, "heads_by_ids_for_write", self.heads_for_write)
        for module in (lifecycle, dedup):
            monkeypatch.setattr(module, "insert_versions_over_heads", self.insert)
            monkeypatch.setattr(module, "mirror_status_to_embeddings", mirror)
        monkeypatch.setattr(webhooks, "announce", announce)


def _scope(**over: Any) -> Any:
    """The caller's label scope: the target, and of its shadow the set `READ`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets != (NS,):
            return LabelScope(targets=targets)  # a shadow's own name: its plain filter
        return LabelScope(targets=targets, org=org, **({"shadows": {SHADOW: (READ,)}} | over))

    return load


def _input(decision: str) -> Any:
    from server.memory.api.models_graph import MemoryDedupResolveInput

    return MemoryDedupResolveInput(
        org=ORG,
        namespace=NS,
        canonical_id=CANON,
        duplicate_id=DUP,
        decision=decision,
        confirm_canonical_key="k",
    )


async def _resolve(table: _Table, decision: str) -> Any:
    """The answer, or the refusal's status and code, and the labels the request noted for
    its audit rows."""
    from server.memory.app.dedup import handle_memory_dedup_resolve

    request_work.begin()
    try:
        out: Any = (await handle_memory_dedup_resolve(_input(decision))).model_dump()
    except HTTPException as e:
        out = (e.status_code, e.detail["code"])
    return out, request_work.row_labels()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["keep_canonical", "keep_duplicate", "keep_both"])
@pytest.mark.parametrize("canonical_in", [NS, SHADOW], ids=["canonical_in_target", "both_apart"])
async def test_a_pair_stored_apart_is_resolved_where_each_row_is_stored(
    monkeypatch: pytest.MonkeyPatch, decision: str, canonical_in: str
) -> None:
    """Fails when a duplicate the list names in the derived shadow answers as missing, or
    a canonical stored there stays live under `keep_duplicate`: the write located the
    rows by the target's name alone. Each row is written under the name it is stored in,
    and what it tombstoned is announced."""
    table = _Table([_row(CANON, canonical_in), _dup(SHADOW)])
    table.install(monkeypatch, _scope())
    out, _ = await _resolve(table, decision)
    assert isinstance(out, dict), out
    expected = {
        "keep_canonical": [(SHADOW, DUP, "tombstoned", True)],
        "keep_duplicate": [
            (SHADOW, DUP, "active", False),
            (canonical_in, CANON, "tombstoned", True),
        ],
        "keep_both": [(SHADOW, DUP, "active", False)],
    }[decision]
    assert table.written == expected
    assert out["duplicate_tombstoned"] is (decision == "keep_canonical")
    assert out["canonical_tombstoned"] is (decision == "keep_duplicate")
    # What it tombstoned goes to the events, which leave out a shadow's row.
    assert [c["namespace"] for c in table.announced] == [ns for ns, _, _, gone in expected if gone]


# Where a row the caller may not settle is stored, and what keeps it from the caller.
_HIDING: dict[str, tuple[str, dict[str, Any]]] = {
    "label_set": (SHADOW, {"label_set_id": HIDDEN}),
    "removal": (NS, {"reach_removed": [REMOVED]}),
    "requested": (SHADOW, {"label_set_id": HIDDEN}),
}


def _hidden_scope(how: str) -> Any:
    if how == "removal":
        return _scope(unheld={NS: (REMOVED,)})
    if how == "requested":
        # An open publication request lets the caller read the row; the list names none.
        asked = tuple(RequestedRow(mid, HIDDEN, "c" * 64, NS) for mid in (CANON, DUP))
        return _scope(requested={SHADOW: asked})
    return _scope()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["keep_canonical", "keep_duplicate", "keep_both"])
@pytest.mark.parametrize("how", list(_HIDING))
@pytest.mark.parametrize("hidden", [CANON, DUP], ids=["canonical_hidden", "duplicate_hidden"])
async def test_a_pair_whose_other_row_is_hidden_answers_as_one_without_it(
    monkeypatch: pytest.MonkeyPatch, decision: str, how: str, hidden: str
) -> None:
    """The row the list would not name (a label set the caller does not read, a removal it
    does not hold, a version only a publication request lets it read) answers as a
    missing one: the same refusal, the same statements, no write, no event and no label
    noted for the audit rows, as where that row is not stored at all. Fails when a read
    of the hidden row costs a statement the other world does not make, or when the pair
    is settled over it."""
    stored, columns = _HIDING[how]
    shown, other = (
        (_row(CANON), _dup(stored, **columns))
        if hidden == DUP
        else (_dup(SHADOW), _row(CANON, stored, **columns))
    )
    answers = []
    for rows in ([shown, other], [shown]):
        table = _Table(rows)
        table.install(monkeypatch, _hidden_scope(how))
        out, noted = await _resolve(table, decision)
        answers.append((out, noted, table.statements, table.written, table.announced))
    (out, *_), absent = answers
    assert out == _NOT_FOUND
    assert answers[0] == absent
    assert absent[3] == absent[4] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "moved", "answer"),
    [
        ("keep_canonical", DUP, 404),
        ("keep_both", DUP, 404),
        ("keep_duplicate", DUP, 404),
        ("keep_duplicate", CANON, 200),
    ],
)
async def test_a_row_rewritten_under_a_set_the_caller_does_not_read_is_left(
    monkeypatch: pytest.MonkeyPatch, decision: str, moved: str, answer: int
) -> None:
    """A head rewritten since the pair was read, under a label set the caller does not
    read, is judged as one gone since: nothing of it is cleared or tombstoned, even with
    the text and the duplicate mark the pair was read with, and its lock, taken since, is
    not reported. Fails when the write judges the head it lands over by its text and mark
    alone, or reports the lock (423) of a head the caller may not read."""
    table = _Table([_row(CANON, SHADOW), _dup(SHADOW)])
    table.install(monkeypatch, _scope())
    table.moves[(SHADOW, moved)] = table.rows[(SHADOW, moved)].model_copy(
        update={"label_set_id": HIDDEN, "version": 2, "lock_mode": "no_delete"}
    )
    out, _ = await _resolve(table, decision)
    if answer == 404:
        assert out == _NOT_FOUND and table.written == []
        return
    assert out["canonical_tombstoned"] is False
    assert table.written == [(SHADOW, DUP, "active", False)]
    assert table.rows[(SHADOW, CANON)].tombstoned_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["keep_canonical", "keep_duplicate", "keep_both"])
@pytest.mark.parametrize("shared", [DUP, CANON])
async def test_a_restore_during_the_full_read_cannot_redirect_a_duplicate_decision(
    monkeypatch: pytest.MonkeyPatch, decision: str, shared: str
) -> None:
    """A client without a preview can race a restore under another writer."""
    from server.memory.store import reads

    table = _Table([_row(CANON), _dup()])
    table.install(monkeypatch, _scope())
    original = table.rows[NS, shared]

    async def read_after_restore(*args: Any, **kwargs: Any) -> dict[str, MemoryRow]:
        # The newer writer wins the lookup by ID. The first writer still holds a live key.
        table.rows[NS, "first"] = original
        table.rows[NS, shared] = original.model_copy(update={"agent": "second", "version": 2})
        return await table.heads_by_ids_for_write(*args, **kwargs)

    monkeypatch.setattr(reads, "_heads_by_ids", read_after_restore)
    out, _ = await _resolve(table, decision)
    assert out == (409, "DEDUP_AMBIGUOUS_ID")
    assert not table.written and not table.announced


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["keep_canonical", "keep_duplicate", "keep_both"])
@pytest.mark.parametrize("shared", [DUP, CANON])
async def test_repeated_visible_id_leaves_both_names_alone(
    monkeypatch: pytest.MonkeyPatch, decision: str, shared: str
) -> None:
    """The same ID in a shadow and its target needs an identity the request lacks."""
    other = _dup(SHADOW) if shared == DUP else _row(CANON, SHADOW)
    table = _Table([_row(CANON), _dup(), other])
    table.install(monkeypatch, _scope())
    out, _ = await _resolve(table, decision)
    assert out == (409, "DEDUP_AMBIGUOUS_ID")
    assert not table.written and not table.announced


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["keep_canonical", "keep_duplicate", "keep_both"])
@pytest.mark.parametrize("how", ["label_set", "requested"])
async def test_a_hidden_duplicate_with_the_same_id_changes_no_answer_or_statement(
    monkeypatch: pytest.MonkeyPatch, decision: str, how: str
) -> None:
    """A copy held outside the list's scope cannot make a visible pair ambiguous."""
    from server.memory.store import lifecycle

    # Both runs must issue the same tombstone version for the webhook comparison.
    monkeypatch.setattr(lifecycle, "next_version", lambda: 42)
    extra = _dup(SHADOW, label_set_id=HIDDEN)
    answers = []
    for rows in ([_row(CANON), _dup(), extra], [_row(CANON), _dup()]):
        table = _Table(rows)
        table.install(monkeypatch, _hidden_scope(how))
        out, noted = await _resolve(table, decision)
        assert isinstance(out, dict)
        assert all(name == NS for name, *_ in table.written)
        answers.append((out, noted, table.statements, table.written, table.announced))
    assert answers[0] == answers[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["keep_both", "keep_duplicate"])
@pytest.mark.parametrize(
    "change",
    [{"agent": "restored"}, {"user_id": "restored"}, {"session_id": "restored"}, {"version": 2}],
)
async def test_rebound_duplicate_cannot_have_its_flag_cleared(
    monkeypatch: pytest.MonkeyPatch, decision: str, change: dict[str, Any]
) -> None:
    """The final write read finds a different copy or version behind the same ID."""
    table = _Table([_row(CANON), _dup(SHADOW)])
    table.install(monkeypatch, _scope())
    table.moves[(SHADOW, DUP)] = _dup(SHADOW, **change)
    out, _ = await _resolve(table, decision)
    assert out == _NOT_FOUND
    assert not table.written and not table.announced


@pytest.mark.asyncio
async def test_a_shadow_pair_is_not_settled_while_the_label_sets_are_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the shadow's label sets unread the scope serves no shadow row: a pair stored
    there answers as missing and nothing of it is written."""
    table = _Table([_row(CANON, SHADOW), _dup(SHADOW)])
    table.install(monkeypatch, _scope(shadows={}, shadows_unread=True))
    out, _ = await _resolve(table, "keep_canonical")
    assert out == _NOT_FOUND
    assert table.written == table.announced == []


@pytest.mark.asyncio
async def test_a_kind_record_of_a_shadow_row_tombstoned_by_id_is_retired_under_its_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kind's records are its key's, written under the key's target whichever name the
    row is stored under, as a delete and the Postgres publication retire them. Fails when
    a by-id tombstone of a row stored in the shadow retires them under the shadow's name,
    which holds none."""
    from server.memory.store import lifecycle

    row = _row(str(uuid.uuid4()), SHADOW, memory_type="decision")
    retired: list[tuple[str, str, list[str]]] = []

    async def write(org: str, ids: list[str], update: Any, **_: Any) -> int:
        update(row)
        return 1

    async def tombstone_kind_records(org: str, namespace: str, keys: list[str], **_: Any) -> None:
        retired.append((org, namespace, keys))

    monkeypatch.setattr(lifecycle, "write_versions_by_ids", write)
    monkeypatch.setattr(lifecycle, "tombstone_kind_records", tombstone_kind_records)
    done = await lifecycle.tombstone_by_id(ORG, row.memory_id, namespace=SHADOW)
    assert [c["namespace"] for c in done] == [SHADOW]
    assert retired == [(ORG, NS, ["k"])]
