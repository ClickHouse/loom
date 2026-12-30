"""A write that rewrites a stored labelled row treats it as memory.set treats a row it
stores in the target's derived shadow. memory.move names the target and carries the
source's label, its item set included, so the new key lands in the shadow, never
unlabelled or under the shadow's own shadow; over a version at the new key whose label
carries items, the row stays kept for its person, or labelled, as its source was, whoever
moves it, or the move is refused; and the move reads the old key's edges under the target
that holds them, removing them only when no other row of the old key rests on them, a row
its caller cannot read included. The pin of memory.user_corrections.accept names the
target and stores a new version of the shadow row itself; and a revision of a shadow row
by memory.update_by_id retires no row of its key by same-key supersession and flags none
by the restate probe, as memory.set's row stored there does neither: the plain filter of
the shadow's name would read every row stored there, whatever its label set.

The rows live in the in-process loom.memory (`tests.unit.memory_store`), read back after
each call, under a label scope that serves every label set of the shadow named here but
`HIDDEN`'s."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import aliases, namespace_labels
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.core import diagnostics, label_scope, naming, request_work
from server.core.errors import ValidationError
from server.core.label_scope import ItemRef
from server.core.per_item_scope import Rows
from server.identity.app import readers
from server.memory import store as mr
from server.memory.api.models_crud import MemorySetInput, MemoryUpdateByIdInput
from server.memory.api.models_move import CarriedEdge, MemoryMoveInput
from server.memory.app import labels, ops, restates, upstream, user_corrections_ops, write
from server.memory.app import move as mv
from server.memory.app import update as update_mod
from server.memory.app.key_supersession import same_key_victims
from server.memory.app.upstream import KeysRead
from server.memory.domain.labels import LabelSet
from server.memory.domain.upstream import Version
from server.memory.store import operator_edges, upstream_reads
from server.operations.base import Role
from server.settings import settings
from tests.unit.memory_store import MemoryStore, wire_memory_store

ORG, NS, SHADOW = "acme", "c", "c~derived"
OLD, NEW, UP = "deploy/old", "deploy/new", "assumption/freeze"
# A person, by the login handle a row kept for them is stored under.
X = "x"
DECLASSIFIED = ("hr#3:declassified",)
LABELLED = LabelSet(("r1#0",), DECLASSIFIED, "bot", "agent")
HIDDEN = LabelSet(("r2#0",), (), "bot", "agent")
# A label of removals alone: a row of it is stored in the target itself.
REMOVED = LabelSet((), DECLASSIFIED, "bot", "agent")
# x's kept label, and a bot's label withheld for its writer identity.
KEPT = LabelSet(("r1#0", label_scope.kept_entry(X)), (), "person", "person")
WITHHELD = LabelSet(("r1#0", label_scope.kept_entry("bot:helper")), (), "bot", "agent")
# Mirrored documents: a row whose label carries one is served only to the readers the
# document's access list admits.
ITEM, ITEM_B = ItemRef("acl-a", "doc://handbook"), ItemRef("acl-a", "doc://runbook")


def _with_items(label: LabelSet, *items: ItemRef) -> LabelSet:
    """`label` carrying `items`, under the id their set is stored as."""
    return dataclasses.replace(
        label, items=tuple(sorted(items)), item_set_id=label_scope.item_set_id(items)
    )


ITEMS = _with_items(LabelSet(("r1#0",), (), "bot", "agent"), ITEM)
ITEMS_B = _with_items(ITEMS, ITEM_B)
# The label sets the shadow holds, by id, and those the request reads as its own kept
# sets: every one named here but `HIDDEN`'s.
SETS = {
    s.label_set_id: s
    for s in (
        LABELLED,
        ITEMS,
        ITEMS_B,
        _with_items(LABELLED, ITEM),
        _with_items(LABELLED, ITEM, ITEM_B),
        _with_items(KEPT, ITEM),
        _with_items(KEPT, ITEM_B),
        _with_items(KEPT, ITEM, ITEM_B),
        _with_items(WITHHELD, ITEM),
    )
}
KEPT_SETS = frozenset(i for i, s in SETS.items() if labels.is_kept(s))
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
# A person who signed in, whose request reads as them.
MOVER = AuthInfo(
    subject="m@example.com",
    org=ORG,
    namespaces=(NS,),
    roles=(Role.WRITER,),
    is_service_account=False,
    token_id="jti-m",
    session_id="sid-m",
)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    """loom.memory in process, under a scope that serves the label sets of `SETS`, not
    `HIDDEN`'s, with every item's list admitting the caller and the target's readers not
    all named."""
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)

    async def stored(*_a: Any, **_kw: Any) -> None:
        return None

    async def items_of_set(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        held = SETS.get(label_set)
        return (held.item_set_id, held.items) if held is not None else (0, ())

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {SHADOW: tuple(SETS)}
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(targets=targets, shadows=shadows, kept={SHADOW: KEPT_SETS})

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

    async def ready() -> bool:
        return True

    async def no(*_a: Any, **_kw: Any) -> bool:
        return False

    async def admitted(org: str, items: Any, *, read: bool = True) -> frozenset[ItemRef]:
        return frozenset(items)

    async def item_set(org: str, items: Any) -> int:
        return label_scope.item_set_id(items)

    async def unnamed(*_a: Any, **_kw: Any) -> None:
        return None

    read = store.get_by_key
    monkeypatch.setattr(labels, "record_write", stored)
    monkeypatch.setattr(labels, "items_of_set", items_of_set)
    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(mr, "get_by_key", get_by_key)
    monkeypatch.setattr(labels, "per_item_ready", ready)
    monkeypatch.setattr(labels, "item_set_for", item_set)
    monkeypatch.setattr(namespace_labels, "label_person_writes", no)
    monkeypatch.setattr(namespace_labels, "items_admitted", admitted)
    monkeypatch.setattr(aliases, "account_handle", unnamed)
    monkeypatch.setattr(readers, "people_reading", unnamed)
    return store


@pytest.fixture
def recorded(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> list[LabelSet]:
    """The labels a write stores, in order (`labels.record_write`)."""
    out: list[LabelSet] = []

    async def record(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        out.append(label)

    monkeypatch.setattr(labels, "record_write", record)
    return out


async def _set(
    value: str, *, key: str, label: LabelSet | None, agent: str = "a", user_id: str = "-"
) -> str:
    """A write of `value` at `key` under `agent` and `user_id`, stored with `label`; its
    memory id."""
    body = MemorySetInput(
        org=ORG,
        namespace=NS,
        memory_key=key,
        value=value,
        classify=False,
        agent=agent,
        user_id=user_id,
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


def _versions(store: MemoryStore, keys: list[str], keep: Any) -> dict[str, list[Version]]:
    """The versions of `keys` among the merged rows `keep` keeps, as the rule reads them."""
    versions: dict[str, list[Version]] = {k: [] for k in keys}
    for r in store.final().values():
        if r["memory_key"] in keys and keep(r):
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
    return versions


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


async def test_a_move_of_a_row_of_removals_alone_keeps_them_in_the_target(
    store: MemoryStore,
) -> None:
    """Fails when the move drops the removals of a row that names no namespace (its new
    key would be served to readers a removal left out), stores it in the shadow, or
    differs from its source in a column `MOVE_CHANGES` does not name."""
    await _set("Deploys freeze on Friday.", key=OLD, label=REMOVED)
    (source,) = _live(store, OLD).values()
    assert (source["namespace"], source["reach_removed"]) == (NS, list(DECLASSIFIED))
    await mv.handle_memory_move(_move())
    dest = _live(store, NEW)
    assert list(dest) == [NS]
    assert (dest[NS]["reach_removed"], dest[NS]["label_set_id"]) == (list(DECLASSIFIED), 0)
    assert _changed(source, dest[NS]) == MOVE_CHANGES


async def test_a_kept_rows_move_onto_a_version_with_items_stays_kept_for_its_person(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: list[LabelSet]
) -> None:
    """Fails when x's kept row, moved onto x's kept version at the new key whose label
    carries another item, is settled again for the caller: with no person read it would be
    stored labelled, its kept entry dropped, and served to every reader of its namespaces.
    The row keeps x's kept entry and user, and its label carries both versions' items."""
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    held = await _set(
        "Deploys freeze on Thursday.", key=NEW, label=_with_items(KEPT, ITEM_B), user_id=X
    )
    await _set("Deploys freeze on Friday.", key=OLD, label=_with_items(KEPT, ITEM), user_id=X)
    (source,) = _live(store, OLD).values()
    recorded.clear()
    out = await mv.handle_memory_move(_move(user_id=X))
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    stored = _with_items(KEPT, ITEM, ITEM_B)
    assert (out.memory_id, dest[SHADOW]["memory_id"]) == (held, held)
    assert dest[SHADOW]["user_id"] == X
    assert dest[SHADOW]["input_namespaces"] == list(KEPT.entries)
    assert dest[SHADOW]["label_set_id"] == stored.label_set_id
    ((entries, items, item_set),) = [(r.entries, r.items, r.item_set_id) for r in recorded]
    assert (entries, items, item_set) == (KEPT.entries, stored.items, stored.item_set_id)
    assert _changed(source, dest[SHADOW]) == MOVE_CHANGES | {"label_set_id"}


@pytest.mark.parametrize(
    ("source", "stored"),
    [
        (_with_items(LABELLED, ITEM), _with_items(LABELLED, ITEM, ITEM_B)),
        (REMOVED, dataclasses.replace(ITEMS_B, reach_removed=DECLASSIFIED)),
    ],
    ids=["labelled", "removals"],
)
async def test_a_labelled_rows_move_onto_a_version_with_items_stays_labelled(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    recorded: list[LabelSet],
    source: LabelSet,
    stored: LabelSet,
) -> None:
    """Fails when a labelled row, or one of removals alone, moved onto the writer's
    labelled version at the new key whose label carries an item, is settled again for the
    person who moves it: whose target's readers are not all admitted by the item's list, it
    would be kept for that person and filed under their user, kept from every reader the
    row served. The row stays labelled under its user, its label carrying both versions'
    items and its removals."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(auth_context, "current_auth", lambda: MOVER)
    held = await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS_B)
    await _set("Deploys freeze on Friday.", key=OLD, label=source)
    (row,) = _live(store, OLD).values()
    recorded.clear()
    out = await mv.handle_memory_move(_move())
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    assert (out.memory_id, dest[SHADOW]["memory_id"]) == (held, held)
    assert dest[SHADOW]["user_id"] == "-"
    assert dest[SHADOW]["input_namespaces"] == list(stored.entries)
    assert dest[SHADOW]["reach_removed"] == list(DECLASSIFIED)
    assert dest[SHADOW]["label_set_id"] == stored.label_set_id
    ((entries, items, item_set),) = [(r.entries, r.items, r.item_set_id) for r in recorded]
    assert (entries, items, item_set) == (stored.entries, stored.items, stored.item_set_id)
    assert not labels.is_kept(recorded[0])


async def test_a_withheld_rows_move_onto_a_version_with_items_is_refused(
    store: MemoryStore,
) -> None:
    """Fails when a row withheld for its writer identity, moved onto a version at the new
    key whose label carries an item, is stored labelled for every reader of its namespaces
    (no outcome withholds it again for that identity), rather than refused with nothing
    stored."""
    await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS_B)
    await _set("Deploys freeze on Friday.", key=OLD, label=_with_items(WITHHELD, ITEM))
    before = list(store.versions)
    with pytest.raises(ValidationError) as refused:
        await mv.handle_memory_move(_move())
    assert refused.value.message == labels.CARRIED_OUTCOME_TEXT
    assert store.versions == before


@pytest.mark.parametrize("hidden_at_old", [False, True], ids=["alone", "hidden-row"])
async def test_a_labelled_rows_move_carries_the_edges_its_target_holds(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, hidden_at_old: bool
) -> None:
    """Fails when the move reads the old key's edges under the shadow, which holds none,
    so the new key rests on nothing; counts among the rows sharing the edges one at the
    new key under a label set the caller does not read; or removes the old key's edges
    while a row there the caller cannot read rests on them, or answers that they were
    kept for it."""
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    await _set("Freezes start at noon.", key=NEW, label=LABELLED, agent="b")
    await _set("Freezes skip hotfixes.", key=NEW, label=HIDDEN, agent="c")
    if hidden_at_old:
        await _set("Freezes skip weekends.", key=OLD, label=HIDDEN, agent="d")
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
        return KeysRead(_versions(store, keys, lambda r: label_scope.admits(r, held)), set(), {})

    async def ladder_versions(
        org: str, namespace: str, keys: list[str], *, label: Any, **_: Any
    ) -> tuple[dict[str, list[Version]], set[Any]]:
        # The plain filter of both names, read as private work, keeps every row of them.
        assert (namespace, label) == (NS, label_scope.every_row(NS, SHADOW))
        assert diagnostics.codes_only()
        return _versions(store, keys, lambda r: r["namespace"] in label.targets), set()

    async def link(*rows: dict[str, Any]) -> None:
        links.extend(rows)

    monkeypatch.setattr(operator_edges, "watched_edge_rows", edge_rows)
    monkeypatch.setattr(upstream, "read_keys", read_keys)
    monkeypatch.setattr(upstream_reads, "ladder_versions", ladder_versions)
    monkeypatch.setattr(ops, "link_edge", link)
    out = await mv.handle_memory_move(_move())
    assert out.edges_carried == [CarriedEdge(from_key=NEW, to_key=UP, relation="depends_on")]
    assert (out.rows_sharing_edges, out.old_edges_kept) == (1, False)
    copy, *removals = links
    assert (copy["namespace"], copy["from_key"], copy["tombstoned_at"]) == (NS, NEW, None)
    if hidden_at_old:
        assert removals == []
        return
    ((namespace, from_key, removed),) = [
        (r["namespace"], r["from_key"], r["tombstoned_at"]) for r in removals
    ]
    assert (namespace, from_key) == (NS, OLD)
    assert removed is not None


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


async def test_a_revision_of_a_shadow_row_retires_and_flags_no_row_as_memory_set(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.update_by_id of a labelled row judges its key's peers or probes
    for rows that restate the text it replaced: under the shadow's name, which reads every
    row stored there, another writer's row under a label set the caller does not read
    would retire or be flagged; under the target, a row whose readers may not read the new
    text would. memory.set runs neither for a row it stores in the shadow, and a revision
    of a row of the target still runs both over the target's rows."""
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    await _set("Freezes skip hotfixes.", key=OLD, label=HIDDEN, agent="c")
    plain = await _set("Deploys freeze on Thursday.", key=OLD, label=None, agent="d")
    peer = await _set("Deploys freeze on Monday.", key=OLD, label=None, agent="e")
    judged: list[tuple[str, list[str]]] = []
    probed: list[str] = []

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

    def probe(retired: Any, successor: Any, *_a: Any, **_kw: Any) -> None:
        probed.append(str(successor["namespace"]))

    monkeypatch.setattr("server.memory.app.key_supersession.supersede_same_key_rows", supersede)
    monkeypatch.setattr(restates, "revision_probe", probe)
    await _set("Deploys freeze on Friday at noon.", key=OLD, label=LABELLED)
    revised = await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org=ORG, memory_id=memory_id, value="Deploys freeze at noon.")
    )
    assert revised.updated is True
    assert (judged, probed) == ([], [])
    await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org=ORG, memory_id=plain, value="Deploys freeze on Tuesday.")
    )
    assert (judged, probed) == ([(NS, [peer])], [NS])
