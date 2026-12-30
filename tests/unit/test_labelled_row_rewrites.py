"""A write that rewrites a stored labelled row treats it as memory.set treats a row it
stores in the target's derived shadow. memory.move names the target and carries the
source's label, its item set included, so the new key lands in the shadow, never
unlabelled or under the shadow's own shadow, and it reads the old key's edges under the
target that holds them; the pin of memory.user_corrections.accept names the target and
stores a new version of the shadow row itself; and a revision of a shadow row by
memory.update_by_id retires no row of its key by same-key supersession, as memory.set's
row stored there retires none: the plain filter of the shadow's name would read every row
stored there, whatever its label set.

The rows live in the in-process loom.memory (`tests.unit.memory_store`), read back after
each call, under a label scope that serves the shadow's label sets `LABELLED` and `ITEMS`
and not `HIDDEN`."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope, naming, request_work
from server.core.label_scope import ItemRef
from server.memory import store as mr
from server.memory.api.models_crud import MemorySetInput, MemoryUpdateByIdInput
from server.memory.api.models_move import CarriedEdge, MemoryMoveInput
from server.memory.app import labels, ops, upstream, user_corrections_ops, write
from server.memory.app import move as mv
from server.memory.app import update as update_mod
from server.memory.app.key_supersession import same_key_victims
from server.memory.app.upstream import KeysRead
from server.memory.domain.labels import NOT_ATTRIBUTED, LabelSet, RevisedRow
from server.memory.domain.upstream import Version
from server.memory.store import operator_edges
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.memory_store import MemoryStore, wire_memory_store

ORG, NS, SHADOW = "acme", "c", "c~derived"
OLD, NEW, UP = "deploy/old", "deploy/new", "assumption/freeze"
LABELLED = LabelSet(("r1#0",), ("hr#3:declassified",), "bot", "agent")
HIDDEN = LabelSet(("r2#0",), (), "bot", "agent")
# A label whose set also carries a mirrored document: a row of it is served only to the
# readers the document's access list admits.
ITEM = ItemRef("acl-a", "doc://handbook")
ITEMS = LabelSet(("r1#0",), (), "bot", "agent", items=(ITEM,), item_set_id=7)
# The label columns a row stores.
LABEL_COLUMNS = ("input_namespaces", "label_set_id", "reach_removed", "derived_from_run")
# What a move's destination changes of the source row: a new row at another key, whose
# write and reinforcement times are the move's.
MOVE_CHANGES = {
    "memory_id",
    "memory_key",
    "version",
    "created_at",
    "updated_at",
    "last_reinforced_at",
}
# What a pin changes of the row it pins (`test_pin_keeps_source.PIN_MOVES`).
PIN_CHANGES = {
    "version",
    "updated_at",
    "pinned",
    "pinned_by",
    "reinforcement_count",
    "last_reinforced_at",
    "mentioned_at",
}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    """loom.memory in process, under a scope that serves `LABELLED` and `ITEMS`, not
    `HIDDEN`."""
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)

    async def stored(*_a: Any, **_kw: Any) -> None:
        return None

    async def items_of_set(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        # Only `ITEMS`'s label set carries an item set.
        return (7, (ITEM,)) if label_set == ITEMS.label_set_id else (0, ())

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {SHADOW: (LABELLED.label_set_id, ITEMS.label_set_id)}
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    async def get_by_key(identity: mr.Identity, memory_key: str, **kw: Any) -> Any:
        # The key read over the target and the shadow rows the request may read.
        held = await label_scope.scope(identity.org, [naming.target_of(identity.namespace)])
        found = [
            row
            for name in naming.key_names(identity.namespace)
            if (
                row := await read(identity.model_copy(update={"namespace": name}), memory_key, **kw)
            )
            and label_scope.admits(row, held)
        ]
        return max(found, key=lambda r: (r.tombstoned_at is None, r.version), default=None)

    read = store.get_by_key
    monkeypatch.setattr(labels, "record_write", stored)
    monkeypatch.setattr(labels, "items_of_set", items_of_set)
    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(mr, "get_by_key", get_by_key)
    return store


async def _set(value: str, *, key: str, label: LabelSet | None, agent: str = "a") -> str:
    """A write of `value` at `key` under `agent`, stored with `label`; its memory id."""
    body = MemorySetInput(
        org=ORG,
        namespace=NS,
        memory_key=key,
        value=value,
        classify=False,
        agent=agent,
        user_id="-",
        session_id="-",
    )
    body._label = label
    return (await write.handle_memory_set(body)).memory_id


def _live(store: MemoryStore, key: str) -> dict[str, dict[str, Any]]:
    """The key's live heads of agent `a`, by the namespace each is stored in."""
    return {
        r["namespace"]: r
        for r in store.final().values()
        if r["memory_key"] == key and r["agent"] == "a" and r["tombstoned_at"] is None
    }


def _names(store: MemoryStore) -> set[str]:
    """Every namespace a row was stored in."""
    return {r["namespace"] for r in store.versions}


def _changed(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    return {c for c in after if after[c] != before[c]}


def _move(**fields: Any) -> MemoryMoveInput:
    return MemoryMoveInput(org=ORG, namespace=NS, agent="a", from_key=OLD, to_key=NEW, **fields)


@pytest.mark.parametrize("label", [LABELLED, ITEMS], ids=["entries", "items"])
async def test_a_move_of_a_labelled_row_stores_the_new_key_with_its_label(
    store: MemoryStore, label: LabelSet
) -> None:
    """Fails when the new key lands unlabelled (its label set 0, which no scope admits, in
    the shadow, while the source is retired), without the item set its source's label set
    carries or outside the shadow, or differs from its source in a column `MOVE_CHANGES`
    does not name."""
    await _set("Deploys freeze on Friday.", key=OLD, label=label)
    (source,) = _live(store, OLD).values()
    assert source["namespace"] == SHADOW
    out = await mv.handle_memory_move(_move())
    assert _names(store) == {SHADOW}
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    assert dest[SHADOW]["memory_id"] == out.memory_id
    assert {c: dest[SHADOW][c] for c in LABEL_COLUMNS} == {c: source[c] for c in LABEL_COLUMNS}
    assert dest[SHADOW]["label_set_id"] == label.label_set_id
    assert _changed(source, dest[SHADOW]) == MOVE_CHANGES
    redirect = _live(store, OLD)[SHADOW]
    assert (redirect["status"], redirect["duplicate_of"]) == ("duplicate", out.memory_id)


async def test_a_move_onto_a_labelled_row_revises_it_in_the_shadow(store: MemoryStore) -> None:
    """Fails when the move stores the new key under the shadow's own shadow and tombstones
    the row the writer held at the new key in its place."""
    held = await _set("Deploys freeze on Thursday.", key=NEW, label=LABELLED)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    out = await mv.handle_memory_move(_move())
    assert _names(store) == {SHADOW}
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    assert (dest[SHADOW]["memory_id"], out.memory_id) == (held, held)
    assert dest[SHADOW]["value"] == '"Deploys freeze on Friday."'
    assert dest[SHADOW]["label_set_id"] == LABELLED.label_set_id
    assert not [r for r in store.history(held) if r["tombstoned_at"] is not None]


async def test_a_move_of_an_unlabelled_row_stays_in_the_target(store: MemoryStore) -> None:
    """Fails when the label the move carries labels a row whose source holds none."""
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    await mv.handle_memory_move(_move())
    dest = _live(store, NEW)
    assert list(dest) == [NS]
    assert _changed(source, dest[NS]) == MOVE_CHANGES


async def test_a_labelled_rows_move_carries_the_edges_its_target_holds(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the move reads the old key's edges under the shadow, which holds none,
    so the new key rests on nothing; or counts among the rows sharing the edges one at the
    new key under a label set the caller does not read."""
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    await _set("Freezes start at noon.", key=NEW, label=LABELLED, agent="b")
    await _set("Freezes skip hotfixes.", key=NEW, label=HIDDEN, agent="c")
    links: list[dict[str, Any]] = []
    edge = {
        "from_key": OLD,
        "to_key": UP,
        "relation": "depends_on",
        "label": "",
        "explanation": "",
        "evidence": [],
        "confidence": 1.0,
        "weight": 1.0,
        "author": "human:eli",
        "run_id": "-",
        "created_at": datetime(2031, 5, 1),
        "tombstoned_at": None,
        "declared_at": datetime(2031, 5, 1),
    }

    async def edge_rows(org: str, namespace: str, key: str, **_: Any) -> list[dict[str, Any]]:
        # memory.link stores an edge under the namespace its request names, a target.
        return [dict(edge)] if (namespace, key) == (NS, OLD) else []

    async def read_keys(org: str, namespace: str, keys: list[str], **_: Any) -> KeysRead:
        # The statement keeps the rows the request's label scope of `namespace` admits.
        held = await label_scope.scope(org, [namespace])
        versions: dict[str, list[Version]] = {k: [] for k in keys}
        for r in store.final().values():
            if r["memory_key"] in keys and label_scope.admits(r, held):
                versions[r["memory_key"]].append(
                    Version(
                        memory_key=r["memory_key"],
                        memory_id=str(r["memory_id"]),
                        agent=r["agent"],
                        user_id=r["user_id"],
                        session_id=r["session_id"],
                        version=int(r["version"]),
                        stamped_at=datetime(2031, 5, 2, tzinfo=UTC),
                    )
                )
        return KeysRead(versions, set(), {})

    async def link(*rows: dict[str, Any]) -> None:
        links.extend(rows)

    monkeypatch.setattr(operator_edges, "watched_edge_rows", edge_rows)
    monkeypatch.setattr(upstream, "read_keys", read_keys)
    monkeypatch.setattr(ops, "link_edge", link)
    out = await mv.handle_memory_move(_move())
    assert out.edges_carried == [CarriedEdge(from_key=NEW, to_key=UP, relation="depends_on")]
    assert out.rows_sharing_edges == 1
    copy, removal = links
    assert (copy["namespace"], copy["from_key"], copy["tombstoned_at"]) == (NS, NEW, None)
    assert (removal["namespace"], removal["from_key"]) == (NS, OLD)
    assert removal["tombstoned_at"] is not None


async def test_an_accepted_corrections_pin_of_a_shadow_row_pins_it_there(
    store: MemoryStore,
) -> None:
    """Fails when the pin of a labelled row is stored under the shadow's own shadow and the
    row it pins is tombstoned, or when the pinned version changes more than a pin does."""
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    before = _live(store, OLD)[SHADOW]
    row = await store.get_by_id(memory_id, org=ORG, namespace=NS)
    assert row is not None and row.namespace == SHADOW
    out = await user_corrections_ops._pin(row)
    assert out.memory_id == memory_id
    assert _names(store) == {SHADOW}
    after = _live(store, OLD)
    assert list(after) == [SHADOW]
    assert after[SHADOW]["pinned"] == 1
    assert _changed(before, after[SHADOW]) == PIN_CHANGES
    assert not [r for r in store.history(memory_id) if r["tombstoned_at"] is not None]


async def test_a_revision_of_a_shadow_row_retires_no_row_of_its_key_as_memory_set(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.update_by_id of a labelled row judges its key's peers: under the
    shadow's name, which reads every row stored there, another writer's row under a label
    set the caller does not read would retire; under the target, a row whose readers may
    not read the new text would. memory.set judges none for a row it stores in the shadow,
    and a revision of a row of the target still judges the target's."""
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    hidden = await _set("Freezes skip hotfixes.", key=OLD, label=HIDDEN, agent="c")
    plain = await _set("Deploys freeze on Thursday.", key=OLD, label=None, agent="d")
    peer = await _set("Deploys freeze on Monday.", key=OLD, label=None, agent="e")
    judged: list[tuple[str, list[str]]] = []

    async def supersede(*, org: str, namespace: str, new_rows: Any, **_: Any) -> int:
        # The peers the statement reads: the live rows of the key stored in `namespace`.
        live = [
            {**r, "memory_id": str(r["memory_id"])}
            for r in store.final().values()
            if r["namespace"] == namespace
            and r["memory_key"] == OLD
            and r["tombstoned_at"] is None
            and r["status"] in ("active", "duplicate", "conflicted")
        ]
        judged.append((namespace, [v["memory_id"] for v in same_key_victims(new_rows, live)]))
        return 0

    monkeypatch.setattr("server.memory.app.key_supersession.supersede_same_key_rows", supersede)
    await _set("Deploys freeze on Friday at noon.", key=OLD, label=LABELLED)
    revised = await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org=ORG, memory_id=memory_id, value="Deploys freeze at noon.")
    )
    assert revised.updated is True
    assert judged == []
    await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org=ORG, memory_id=plain, value="Deploys freeze on Tuesday.")
    )
    assert judged == [(NS, [peer])]
    assert hidden not in judged[0][1]


async def test_a_write_over_items_settles_over_the_items_of_the_label_it_carries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write that carries a stored label's items (a moved row's), over a
    version whose label carries items too, settles its outcome over the version's items
    alone: the label it stores would drop the carried items, and the text would reach
    readers they refuse."""
    carried, revised = ItemRef("acl-a", "doc://carried"), ItemRef("acl-a", "doc://revised")
    label = LabelSet(LABELLED.entries, (), "", "", checked=False, items=(carried,), item_set_id=7)
    asked: list[set[ItemRef]] = []

    async def revised_with_set(org: str, row: Any) -> tuple[RevisedRow, int]:
        return RevisedRow(items=(revised,), kept=False, person="", home=NS), 8

    async def resolve(ctx: Any, found: Any, person: str, requested: Any, revising: Any) -> Any:
        asked.append(set(found))
        return NOT_ATTRIBUTED

    monkeypatch.setattr(labels, "revised_with_set", revised_with_set)
    monkeypatch.setattr(labels, "_resolve", resolve)
    ctx = labels.WriteContext(
        org=ORG,
        target=NS,
        op=OPERATIONS_BY_NAME["memory.set"],
        auth=None,
        principal=None,
        audience="",
    )
    assert await labels.with_revised_items(ORG, label, object(), ctx=ctx) == label
    assert asked == [{carried, revised}]
