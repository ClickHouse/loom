"""A write that rewrites a stored labelled row treats it as memory.set treats a row it
stores in the target's derived shadow. memory.move names the target and carries the
source's label columns, its item set and run included, so the new key lands in the
shadow, never unlabelled or under the shadow's own shadow; over a version at the new key
whose label carries items, the row stays kept for its person, labelled, or withheld for
its writer, as its source was, whoever moves it, or the move is refused, and a move counts
no per-item outcome; and the move reads the old key's edges under the target that holds
them, removing them only when no other row of the old key rests on them, a row its caller
cannot read included, under either authority. The pin of
memory.user_corrections.accept names the target and stores a new version of the shadow
row itself; and a revision of a shadow row by memory.update_by_id retires no row of its
key by same-key supersession and flags none by the restate probe, as memory.set's row
stored there does neither: the plain filter of the shadow's name would read every row
stored there, whatever its label set.

The rows live in the in-process loom.memory (`tests.unit.memory_store`), read back after
each call, under a label scope that serves every label set of the shadow named here but
`HIDDEN`'s."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import aliases, namespace_labels, reach
from server.auth import context as auth_context
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.core import diagnostics, label_scope, pg, request_work
from server.core.datetimes import as_aware_utc
from server.core.errors import (
    LabelTooWideError,
    LoomServerError,
    PerItemLabelOverLimitError,
    ValidationError,
)
from server.core.label_scope import ItemRef, TargetGrants
from server.core.per_item_scope import Rows
from server.identity.app import readers
from server.identity.app import request_scope as request_scope_mod
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory import store as mr
from server.memory.api.models_crud import (
    MemoryDeleteInput,
    MemoryGetInput,
    MemoryGetOutput,
    MemorySetInput,
    MemoryUpdateByIdInput,
)
from server.memory.api.models_move import CarriedEdge, MemoryMoveInput
from server.memory.api.models_temporal import MemoryHistoryInput
from server.memory.app import (
    conflicts,
    curation,
    handlers,
    labels,
    ops,
    restates,
    run_reads,
    set_commit,
    upstream,
    user_corrections_ops,
    webhooks,
    write,
)
from server.memory.app import move as mv
from server.memory.app import update as update_mod
from server.memory.app.key_supersession import same_key_victims
from server.memory.domain.conflicts import ConflictResult
from server.memory.domain.delete_marks import move_trace, moved_from
from server.memory.domain.labels import SUPERSEDED_TRACE, ItemEntry, ItemEvidence, LabelSet
from server.memory.domain.run_reads import RunReads
from server.memory.domain.upstream import Edge, SameClaims, Version, changes, rows_at
from server.memory.store import lifecycle, operator_edges, pg_memory, upstream_reads
from server.memory.store import reads as memory_reads
from server.memory.store import webhooks as webhook_store
from server.memory.store.rows import identity_key, version_time
from server.observability import audit, metrics, run_context
from server.operations.base import Role
from server.settings import settings
from tests.unit.memory_store import MemoryStore, read_both_names, wire_memory_store

ORG, NS, SHADOW = "acme", "c", "c~derived"
OLD, NEW, UP = "deploy/old", "deploy/new", "assumption/freeze"
# A person, by the login handle a row kept for them is stored under.
X = "x"
DECLASSIFIED = ("hr#3:declassified",)
LABELLED = LabelSet(("r1#0",), DECLASSIFIED, "bot", "agent")
HIDDEN = LabelSet(("r2#0",), (), "bot", "agent")
# Labels of removals alone and of a run alone: a row of either is stored in the target.
REMOVED = LabelSet((), DECLASSIFIED, "bot", "agent")
RUN = "run-7"
RUN_ONLY = LabelSet((), (), "bot", "agent", derived_from_run=RUN)
# A label of three namespaces, and one of a fourth.
WIDE = LabelSet(("r1#0", "r2#0", "r3#0"), (), "bot", "agent")
FOURTH = LabelSet(("r4#0",), (), "bot", "agent")
# x's kept label, and the label of a bot's row withheld for its writer identity.
KEPT = LabelSet(("r1#0", label_scope.kept_entry(X)), (), "person", "person")
WITHHELD = LabelSet(("r1#0", label_scope.kept_entry("bot:sa:helper")), (), "bot", "agent")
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
# A label of items alone, which names no namespace: a row of it is stored in the shadow.
ITEMS_ONLY = _with_items(LabelSet((), (), "bot", "agent"), ITEM)
# The label sets the shadow holds, by id, and those the request reads as its own kept
# sets: every one named here but `HIDDEN`'s.
SETS = {
    s.label_set_id: s
    for s in (
        LABELLED,
        WIDE,
        FOURTH,
        KEPT,
        ITEMS,
        ITEMS_B,
        ITEMS_ONLY,
        *(
            _with_items(label, *items)
            for label in (LABELLED, KEPT, WITHHELD)
            for items in ((ITEM,), (ITEM_B,), (ITEM, ITEM_B))
        ),
    )
}
KEPT_SETS = frozenset(i for i, s in SETS.items() if labels.is_kept(s))
# The label columns a row stores, and those that say who reads it.
LABEL_COLUMNS = ("input_namespaces", "label_set_id", "reach_removed", "derived_from_run")
READ_COLUMNS = LABEL_COLUMNS[:3]
# The label fields of a write's audit receipt (`labels.audit_fields`).
RECEIPT_LABEL_FIELDS = (
    "writer_rule",
    "writer_kind",
    "label_checked",
    "declaration",
    "derived_from_run",
)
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
# The bot whose writer identity `WITHHELD` keeps its rows for (`bot:sa:helper`).
BOT = AuthInfo(
    subject="sa:helper",
    org=ORG,
    namespaces=(NS,),
    roles=(Role.WRITER,),
    is_service_account=True,
    token_id="jti-b",
    bot_flags=BotFlags(),
)


@dataclasses.dataclass
class Recorded:
    """What writes stored of their labels and counted: each label set stored with its
    row (`labels._record_entries`), each item set (`labels._insert_items`), and each
    per-item outcome counted (`loom.write.derived_from_mirror`)."""

    labels: list[LabelSet] = dataclasses.field(default_factory=list)
    item_sets: list[tuple[int, tuple[ItemRef, ...]]] = dataclasses.field(default_factory=list)
    counted: list[tuple[str, str]] = dataclasses.field(default_factory=list)


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> Recorded:
    out = Recorded()

    async def entries(org: str, target: str, label: LabelSet, **_: Any) -> None:
        out.labels.append(label)

    async def item_set(org: str, set_id: int, items: Any) -> None:
        out.item_sets.append((set_id, tuple(items)))

    def count(outcome: str, writer_kind: str) -> None:
        out.counted.append((outcome, writer_kind))

    monkeypatch.setattr(labels, "_record_entries", entries)
    monkeypatch.setattr(labels, "_insert_items", item_set)
    monkeypatch.setattr(metrics, "count_write_derived_from_mirror", count)
    return out


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, recorded: Recorded) -> MemoryStore:
    """loom.memory in process, under a scope that serves the label sets of `SETS`, not
    `HIDDEN`'s, with every item's list admitting the caller and the target's readers not
    all named."""
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)

    async def items_of_set(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        held = SETS.get(label_set)
        return (held.item_set_id, held.items) if held is not None else (0, ())

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {SHADOW: tuple(SETS)}
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(targets=targets, shadows=shadows, kept={SHADOW: KEPT_SETS})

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

    monkeypatch.setattr(labels, "items_of_set", items_of_set)
    monkeypatch.setattr(label_scope, "_loader", loader)
    read_both_names(monkeypatch, store)
    monkeypatch.setattr(labels, "per_item_ready", ready)
    monkeypatch.setattr(labels, "item_set_for", item_set)
    monkeypatch.setattr(namespace_labels, "label_person_writes", no)
    monkeypatch.setattr(namespace_labels, "items_admitted", admitted)
    monkeypatch.setattr(aliases, "account_handle", unnamed)
    monkeypatch.setattr(readers, "people_reading", unnamed)
    return store


def _signed_in(monkeypatch: pytest.MonkeyPatch, auth: AuthInfo) -> None:
    """The request runs with auth on, as `auth`."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(auth_context, "current_auth", lambda: auth)


async def _set(
    value: str,
    *,
    key: str,
    label: LabelSet | None,
    agent: str = "a",
    user_id: str = "-",
    session_id: str = "-",
    trace: str = "",
    memory_type: str = "semantic",
    tags: Sequence[str] = (),
) -> str:
    """A write of `value` at `key` under `agent`, `user_id` and `session_id`, of
    `memory_type` with `tags`, stored with `label` and, when given, the server's `trace`
    (a move's marker); its memory id."""
    body = MemorySetInput(
        org=ORG,
        namespace=NS,
        memory_key=key,
        value=value,
        classify=False,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        memory_type=memory_type,
        tags=list(tags),
    )
    body._label = label
    if trace:
        body._trace = trace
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


def _version(r: dict[str, Any]) -> Version:
    """A stored version as the rule reads it: with the name it is stored under, what
    decides whether a read serves it, its claim's hash, the marker of the move that wrote
    it and the row a moved row's tombstone names."""
    return Version(
        namespace=r["namespace"],
        memory_key=r["memory_key"],
        memory_id=str(r["memory_id"]),
        agent=r["agent"],
        user_id=r["user_id"],
        session_id=r["session_id"],
        version=int(r["version"]),
        stamped_at=datetime(2031, 5, 2, tzinfo=UTC),
        content_sha256=str(r["content_sha256"]),
        status=r["status"],
        duplicate_of=str(r["duplicate_of"] or ""),
        tombstoned_at=as_aware_utc(r["tombstoned_at"]),
        expires_at=as_aware_utc(r["expires_at"]),
        valid_to=as_aware_utc(r["valid_to"]),
        on_expire=r["on_expire"],
        moved_from=moved_from(r["source_trace"]),
    )


def _ladder(
    store: MemoryStore, keep: Any = None, reads: list[tuple[Any, bool]] | None = None
) -> Any:
    """`upstream_reads.ladder_versions` over the history `store` holds, or those of its
    versions `keep` keeps: under the names the label it is passed reads, each identity's
    versions newest first, cut above the newest one the label hides, as the statement reads
    them. Each label it is passed goes on `reads`, with whether it was read as private
    work."""

    async def ladder_versions(
        org: str, namespace: str, keys: list[str], *, label: Any, **_: Any
    ) -> tuple[dict[str, list[Version]], set[Any]]:
        assert namespace == NS
        if reads is not None:
            reads.append((label, diagnostics.codes_only()))
        names = set(label_scope.read_names(label))
        rows = sorted(
            (
                r
                for r in store.versions
                if r["memory_key"] in keys and r["namespace"] in names and (keep is None or keep(r))
            ),
            key=lambda r: int(r["version"]),
            reverse=True,
        )
        versions: dict[str, list[Version]] = {k: [] for k in keys}
        cut: set[Any] = set()
        for r in rows:
            key_id = (r["agent"], r["user_id"], r["session_id"], r["memory_key"])
            if key_id in cut:
                continue
            if not label_scope.admits(r, label):
                cut.add(key_id)
                continue
            versions[r["memory_key"]].append(_version(r))
        return versions, cut

    return ladder_versions


@pytest.mark.parametrize(
    "label",
    [LABELLED, ITEMS, ITEMS_ONLY, dataclasses.replace(LABELLED, derived_from_run=RUN)],
    ids=["entries", "items", "items-only", "run"],
)
async def test_a_move_of_a_labelled_row_stores_the_new_key_with_its_label(
    store: MemoryStore, label: LabelSet
) -> None:
    """Fails when the new key lands unlabelled (its label set 0, which no scope admits, in
    the shadow, while the source is retired), without the item set its source's label set
    carries or the run it cites, or outside the shadow, or differs from its source in a
    column `MOVE_CHANGES` does not name."""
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
    assert dest[SHADOW]["derived_from_run"] == label.derived_from_run
    assert _changed(source, dest[SHADOW]) == MOVE_CHANGES
    redirect = _live(store, OLD)[SHADOW]
    assert (redirect["status"], redirect["duplicate_of"]) == ("duplicate", out.memory_id)


async def test_a_move_onto_a_labelled_row_revises_it_in_the_shadow(store: MemoryStore) -> None:
    """Fails when the move stores the new key under the shadow's own shadow and tombstones
    the row the writer held at the new key in its place, or when the revision differs from
    the moved row in a column a move does not change: it is the held row's next version,
    with the held row's first write time."""
    held = await _set("Deploys freeze on Thursday.", key=NEW, label=LABELLED)
    first = _live(store, NEW)[SHADOW]
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (source,) = _live(store, OLD).values()
    out = await mv.handle_memory_move(_move())
    assert _names(store) == {SHADOW}
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    assert (dest[SHADOW]["memory_id"], out.memory_id) == (held, held)
    assert dest[SHADOW]["created_at"] == first["created_at"]
    assert dest[SHADOW]["version"] > first["version"]
    assert _changed(source, dest[SHADOW]) == MOVE_CHANGES
    assert not [r for r in store.history(held) if r["tombstoned_at"] is not None]


async def test_a_move_of_an_unlabelled_row_stays_in_the_target(store: MemoryStore) -> None:
    """Fails when the label the move carries labels a row whose source holds none."""
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    await mv.handle_memory_move(_move())
    dest = _live(store, NEW)
    assert list(dest) == [NS]
    assert _changed(source, dest[NS]) == MOVE_CHANGES


@pytest.mark.parametrize(
    "label",
    [ITEMS_ONLY, LABELLED, RUN_ONLY, None],
    ids=["items-only", "entries", "run", "unlabelled"],
)
async def test_a_moves_receipt_names_no_writer_of_the_label_it_carries(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, label: LabelSet | None
) -> None:
    """Fails when the audit receipt of a move names a writer rule, kind, check or
    declaration for the label it carries, which no writer of the move computed: it is the
    source row's, as stored. A source whose label carries items and names no namespace
    would read as a person's write (`person`). The receipt names the run the source
    cites, and no label field for a source with no label column set."""
    await _set("Deploys freeze on Friday.", key=OLD, label=label)
    receipts: list[dict[str, Any]] = []

    async def emit(event_type: str, **kw: Any) -> str:
        receipts.append({"event_type": event_type, **kw})
        return "hash"

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(audit, "emit_strict", emit)
    out = await mv.handle_memory_move(_move())
    (subject,) = [
        r["subject"]
        for r in receipts
        if r["event_type"] == "memory.set" and r["subject"]["memory_key"] == NEW
    ]
    assert subject["memory_id"] == out.memory_id
    fields = {f: subject[f] for f in RECEIPT_LABEL_FIELDS if f in subject}
    carried = {
        "writer_rule": "",
        "writer_kind": "",
        "label_checked": False,
        "declaration": "",
        "derived_from_run": label.derived_from_run if label is not None else "",
    }
    assert fields == (carried if label is not None else {})


@pytest.mark.parametrize("label", [REMOVED, RUN_ONLY], ids=["removals", "run"])
async def test_a_move_of_a_target_rows_label_columns_keeps_them_in_the_target(
    store: MemoryStore, label: LabelSet
) -> None:
    """Fails when the move drops the removals of a row that names no namespace (its new
    key would be served to readers a removal left out) or the run it cites, stores it in
    the shadow, or differs from its source in a column `MOVE_CHANGES` does not name."""
    await _set("Deploys freeze on Friday.", key=OLD, label=label)
    (source,) = _live(store, OLD).values()
    assert source["namespace"] == NS
    assert (source["reach_removed"], source["derived_from_run"]) == (
        list(label.reach_removed),
        label.derived_from_run,
    )
    await mv.handle_memory_move(_move())
    dest = _live(store, NEW)
    assert list(dest) == [NS]
    assert {c: dest[NS][c] for c in LABEL_COLUMNS} == {c: source[c] for c in LABEL_COLUMNS}
    assert _changed(source, dest[NS]) == MOVE_CHANGES


async def test_a_kept_rows_move_onto_a_version_with_items_stays_kept_for_its_person(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when x's kept row, moved onto x's kept version at the new key whose label
    carries another item, is settled again for the caller: with no person read it would be
    stored labelled, its kept entry dropped, and served to every reader of its namespaces;
    or when the move counts a per-item outcome no read of its own settled. The row keeps
    x's kept entry and user, and its label carries both versions' items, whose set is
    stored."""
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    held = await _set(
        "Deploys freeze on Thursday.", key=NEW, label=_with_items(KEPT, ITEM_B), user_id=X
    )
    await _set("Deploys freeze on Friday.", key=OLD, label=_with_items(KEPT, ITEM), user_id=X)
    (source,) = _live(store, OLD).values()
    recorded.labels.clear()
    out = await mv.handle_memory_move(_move(user_id=X))
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    stored = _with_items(KEPT, ITEM, ITEM_B)
    assert (out.memory_id, dest[SHADOW]["memory_id"]) == (held, held)
    assert dest[SHADOW]["user_id"] == X
    assert dest[SHADOW]["input_namespaces"] == list(KEPT.entries)
    assert dest[SHADOW]["label_set_id"] == stored.label_set_id
    ((entries, items, item_set),) = [(r.entries, r.items, r.item_set_id) for r in recorded.labels]
    assert (entries, items, item_set) == (KEPT.entries, stored.items, stored.item_set_id)
    assert recorded.item_sets[-1] == (stored.item_set_id, stored.items)
    assert recorded.counted == []
    assert _changed(source, dest[SHADOW]) == MOVE_CHANGES | {"label_set_id"}


@pytest.mark.parametrize(
    ("source", "stored", "changes"),
    [
        (
            _with_items(LABELLED, ITEM),
            _with_items(LABELLED, ITEM, ITEM_B),
            {"label_set_id"},
        ),
        (
            REMOVED,
            dataclasses.replace(ITEMS_B, reach_removed=DECLASSIFIED),
            {"namespace", "input_namespaces", "label_set_id"},
        ),
    ],
    ids=["labelled", "removals"],
)
async def test_a_labelled_rows_move_onto_a_version_with_items_stays_labelled(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
    source: LabelSet,
    stored: LabelSet,
    changes: set[str],
) -> None:
    """Fails when a labelled row, or one of removals alone, moved onto the writer's
    labelled version at the new key whose label carries an item, is settled again for the
    person who moves it: whose target's readers are not all admitted by the item's list, it
    would be kept for that person and filed under their user, kept from every reader the
    row served; or when the move counts a per-item outcome. The row stays labelled under
    its user, its label carrying both versions' items and its removals, and differs from
    the moved row only in the held row's identity and times and in that label."""
    _signed_in(monkeypatch, MOVER)
    held = await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS_B)
    first = _live(store, NEW)[SHADOW]
    await _set("Deploys freeze on Friday.", key=OLD, label=source)
    (row,) = _live(store, OLD).values()
    recorded.labels.clear()
    out = await mv.handle_memory_move(_move())
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    assert (out.memory_id, dest[SHADOW]["memory_id"]) == (held, held)
    assert dest[SHADOW]["created_at"] == first["created_at"]
    assert dest[SHADOW]["user_id"] == "-"
    assert dest[SHADOW]["input_namespaces"] == list(stored.entries)
    assert dest[SHADOW]["reach_removed"] == list(DECLASSIFIED)
    assert dest[SHADOW]["label_set_id"] == stored.label_set_id
    ((entries, items, item_set),) = [(r.entries, r.items, r.item_set_id) for r in recorded.labels]
    assert (entries, items, item_set) == (stored.entries, stored.items, stored.item_set_id)
    assert not labels.is_kept(recorded.labels[0])
    assert recorded.counted == []
    assert _changed(row, dest[SHADOW]) == MOVE_CHANGES | changes


async def test_a_withheld_rows_move_by_its_writer_past_the_item_limit_stays_withheld(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when the bot that holds a row withheld for its writer identity cannot move it
    onto its own withheld version at the new key, whose items with the row's are past
    `write_label_max_items`: withheld again for the same identity, it reaches no other
    reader. The row keeps the bot's kept entry, its user and both versions' items, and
    the move counts no outcome."""
    _signed_in(monkeypatch, BOT)
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    held = await _set("Deploys freeze on Thursday.", key=NEW, label=_with_items(WITHHELD, ITEM_B))
    await _set("Deploys freeze on Friday.", key=OLD, label=_with_items(WITHHELD, ITEM))
    (source,) = _live(store, OLD).values()
    recorded.labels.clear()
    out = await mv.handle_memory_move(_move())
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    stored = _with_items(WITHHELD, ITEM, ITEM_B)
    assert (out.memory_id, dest[SHADOW]["memory_id"]) == (held, held)
    assert dest[SHADOW]["user_id"] == "-"
    assert dest[SHADOW]["input_namespaces"] == list(WITHHELD.entries)
    assert dest[SHADOW]["label_set_id"] == stored.label_set_id
    ((entries, items),) = [(r.entries, r.items) for r in recorded.labels]
    assert (entries, items) == (WITHHELD.entries, stored.items)
    assert recorded.counted == []
    assert _changed(source, dest[SHADOW]) == MOVE_CHANGES | {"label_set_id"}


async def test_a_withheld_rows_move_onto_a_version_with_items_is_refused(
    store: MemoryStore, recorded: Recorded
) -> None:
    """Fails when a row withheld for its writer identity, moved by another caller onto a
    version at the new key whose label carries an item, is stored labelled for every
    reader of its namespaces (no outcome withholds it again for that identity), rather
    than refused with nothing stored and no outcome counted."""
    await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS_B)
    await _set("Deploys freeze on Friday.", key=OLD, label=_with_items(WITHHELD, ITEM))
    before = list(store.versions)
    with pytest.raises(ValidationError) as refused:
        await mv.handle_memory_move(_move())
    assert refused.value.message == labels.CARRIED_OUTCOME_TEXT
    assert store.versions == before
    assert recorded.counted == []


async def test_a_kept_rows_move_past_the_kept_limit_is_refused_uncounted(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when x's kept row, moved onto x's kept version at the new key whose items
    with the row's are past `kept_label_max_items`, is stored, or its refusal is counted
    as a per-item outcome no read of the move settled."""
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    monkeypatch.setattr(settings, "kept_label_max_items", 1)
    await _set("Deploys freeze on Thursday.", key=NEW, label=_with_items(KEPT, ITEM_B), user_id=X)
    await _set("Deploys freeze on Friday.", key=OLD, label=_with_items(KEPT, ITEM), user_id=X)
    before = list(store.versions)
    with pytest.raises(PerItemLabelOverLimitError):
        await mv.handle_memory_move(_move(user_id=X))
    assert store.versions == before
    assert recorded.counted == []


# A `depends_on` edge out of the old key, as memory.link stores it.
EDGE_OUT = {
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


def _edge_reads(
    monkeypatch: pytest.MonkeyPatch,
    store: MemoryStore,
    reads: list[tuple[Any, bool]] | None = None,
) -> list[dict[str, Any]]:
    """The edge reads of a move with `EDGE_OUT` stored under the target: the old key's
    edges, and the history of both keys (`_ladder`, each label on `reads`) under each name
    apart, by the request's label scope and by the plain filter; the edge rows the move
    writes, in order."""
    links: list[dict[str, Any]] = []

    async def edge_rows(org: str, namespace: str, key: str, **_: Any) -> list[dict[str, Any]]:
        # memory.link stores an edge under the namespace its request names, a target.
        return [dict(EDGE_OUT)] if (namespace, key) == (NS, OLD) else []

    async def link(*rows: dict[str, Any]) -> None:
        links.extend(rows)

    monkeypatch.setattr(operator_edges, "watched_edge_rows", edge_rows)
    monkeypatch.setattr(upstream_reads, "ladder_versions", _ladder(store, reads=reads))
    monkeypatch.setattr(ops, "link_edge", link)
    return links


def _hiding_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request reads every label set of the shadow named here but `HIDDEN`'s and
    `KEPT`'s, as a reader other than x, whose version `KEPT` keeps, does."""
    sets = {SHADOW: tuple(i for i in SETS if i != KEPT.label_set_id)}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        request_work.note_admitted(sets, {})
        return label_scope.LabelScope(targets=targets, shadows=sets)

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(labels, "_reader", lambda: ("", Rows.ADMITTED))


@pytest.mark.parametrize("hidden_at_old", [False, True], ids=["alone", "hidden-row"])
@pytest.mark.parametrize("label", [LABELLED, None], ids=["labelled", "unlabelled"])
async def test_a_labelled_rows_move_carries_the_edges_its_target_holds(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    label: LabelSet | None,
    hidden_at_old: bool,
) -> None:
    """Fails when the move of a labelled row reads the old key's edges under the shadow,
    which holds none, so the new key rests on nothing; counts among the rows sharing the
    edges one at the new key under a label set the caller does not read; or removes the
    old key's edges while a row there the caller cannot read rests on them, a labelled or
    an unlabelled row's move alike, or answers that they were kept for it. The rows are
    read under each name apart, by the request's label scope, and by the plain filter as
    private work."""
    await _set("Deploys freeze on Friday.", key=OLD, label=label)
    await _set("Freezes start at noon.", key=NEW, label=LABELLED, agent="b")
    await _set("Freezes skip hotfixes.", key=NEW, label=HIDDEN, agent="c")
    if hidden_at_old:
        await _set("Freezes skip weekends.", key=OLD, label=HIDDEN, agent="d")
    reads: list[tuple[Any, bool]] = []
    links = _edge_reads(monkeypatch, store, reads)
    out = await mv.handle_memory_move(_move())
    assert out.edges_carried == [CarriedEdge(from_key=NEW, to_key=UP, relation="depends_on")]
    assert (out.rows_sharing_edges, out.old_edges_kept) == (1, False)
    names = [(label_scope.read_names(r), private) for r, private in reads]
    assert names == [([NS], False), ([SHADOW], False), ([NS], True), ([SHADOW], True)]
    assert [r for r, private in reads if private] == [
        label_scope.every_row(NS),
        label_scope.every_row(SHADOW),
    ]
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


@pytest.mark.parametrize("ended", [False, True], ids=["other-live", "other-ended"])
@pytest.mark.parametrize("reads_kept", [True, False], ids=["kept-read", "kept-hidden"])
async def test_a_move_of_one_of_its_writers_two_rows_keeps_the_edges_the_other_rests_on(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, reads_kept: bool, ended: bool
) -> None:
    """Fails when the move of one of a writer identity's two live rows at the old key, x's
    kept version and the shared one beside it, removes the old key's edges while the other
    still rests on them: the two hold one identity and one memory id, so the history's
    identities do not tell them apart. x, who reads both, moves the kept version and is
    answered that the edges were kept; a caller who does not read the kept version moves
    the shared one and is answered as for no other row. Fails too when the other one,
    ended (`valid_to` past), keeps the edges: no read serves it, as `alive` judges every
    other row of the key, so the edges are removed."""
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    shared = await _set("Deploys freeze on Friday.", key=OLD, label=None, user_id=X)
    kept = await _set("Deploys freeze on Friday at noon.", key=OLD, label=KEPT, user_id=X)
    rows = {ns: str(r["memory_id"]) for ns, r in _live(store, OLD).items()}
    assert rows == {NS: shared, SHADOW: kept}
    moved, left = (SHADOW, NS) if reads_kept else (NS, SHADOW)
    if ended:
        _live(store, OLD)[left]["valid_to"] = datetime.now(UTC) - timedelta(hours=1)
    if not reads_kept:
        _hiding_kept(monkeypatch)
    links = _edge_reads(monkeypatch, store)
    out = await mv.handle_memory_move(_move(user_id=X))
    assert out.old_edges_kept is (reads_kept and not ended)
    written = [(r["namespace"], r["from_key"], r["tombstoned_at"] is None) for r in links]
    assert written == [(NS, NEW, True), *([(NS, OLD, False)] if ended else [])]
    statuses = {ns: r["status"] for ns, r in _live(store, OLD).items()}
    assert statuses == {moved: "duplicate", left: "active"}


def _bound(monkeypatch: pytest.MonkeyPatch, scope: str, user_id: str, session_id: str) -> None:
    """The request's read scope from here on: `scope` ('own_user' or 'own_session') of
    `user_id` and `session_id`, as a token bounded to them resolves it."""
    filters = ReadFilters(
        scope=scope, user_id=user_id, session_id=session_id if scope == "own_session" else None
    )
    monkeypatch.setattr(request_scope_mod, "request_read_filters", lambda auth: filters)


@pytest.mark.parametrize("bound", ["namespace", "own_user", "own_session"])
async def test_a_moves_answer_counts_no_row_outside_its_callers_read_scope(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    """Fails when the move of a caller whose read scope is one user, or one session,
    answers that the old key keeps its edges for another writer's live row outside that
    scope: `old_edges_kept: true` would tell it that such a row exists. The edges stay for
    that row all the same. A caller that reads the whole namespace is answered that they
    were kept."""
    await _set("Deploys freeze on Friday.", key=OLD, label=None, user_id="u", session_id="s1")
    user, session = ("u", "s2") if bound == "own_session" else ("v", "s1")
    await _set("Freezes skip weekends.", key=OLD, label=None, user_id=user, session_id=session)
    if bound != "namespace":
        _bound(monkeypatch, bound, "u", "s1")
    links = _edge_reads(monkeypatch, store)
    out = await mv.handle_memory_move(_move(user_id="u", session_id="s1"))
    assert out.old_edges_kept is (bound == "namespace")
    written = [(r["namespace"], r["from_key"], r["tombstoned_at"] is None) for r in links]
    assert written == [(NS, NEW, True)]


@pytest.mark.parametrize("bound", ["namespace", "own_user"])
@pytest.mark.parametrize("kept", ["hidden", "ended"])
async def test_another_writers_shared_row_keeps_the_edges_beside_its_newer_kept_version(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, kept: str, bound: str
) -> None:
    """Fails when x's live shared row at the old key is judged by x's newer kept version
    beside it: the two hold one identity and one memory id, so read across both names the
    newer stands for both. A kept version the caller cannot read cuts x's shared row from
    the rows the answer counts (`old_edges_kept: false`), and an ended one reads x as
    holding no live row, so the move removes the edges x's shared row rests on. The edges
    stay, and the answer counts x's shared row when the caller's read scope holds it."""
    await _set("Deploys freeze on Friday.", key=OLD, label=None, user_id="u")
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    await _set("Freezes skip weekends.", key=OLD, label=None, user_id=X)
    await _set("Freezes skip weekends and holidays.", key=OLD, label=KEPT, user_id=X)
    monkeypatch.setattr(labels, "_reader", lambda: ("", Rows.ADMITTED))
    xs = {r["namespace"]: r for r in store.final().values() if r["user_id"] == X}
    assert {ns: r["tombstoned_at"] for ns, r in xs.items()} == {NS: None, SHADOW: None}
    assert xs[SHADOW]["version"] > xs[NS]["version"]
    if kept == "ended":
        xs[SHADOW]["valid_to"] = datetime.now(UTC) - timedelta(hours=1)
    else:
        _hiding_kept(monkeypatch)
    if bound == "own_user":
        _bound(monkeypatch, bound, "u", "-")
    links = _edge_reads(monkeypatch, store)
    out = await mv.handle_memory_move(_move(user_id="u"))
    assert out.old_edges_kept is (bound == "namespace")
    written = [(r["namespace"], r["from_key"], r["tombstoned_at"] is None) for r in links]
    assert written == [(NS, NEW, True)]


@pytest.mark.parametrize("kept", ["hidden", "read"])
async def test_rows_sharing_the_edges_counts_another_writer_once(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, kept: str
) -> None:
    """Fails when the rows at the new key that share the carried edges count x, a writer
    identity holding a shared row and a newer kept version there, other than once, as a
    listing of the key counts a writer: a kept version the caller cannot read cut x's
    shared row from the count, and both read counted x twice."""
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    await _set("Freezes skip weekends.", key=NEW, label=None, user_id=X)
    await _set("Freezes skip weekends and holidays.", key=NEW, label=KEPT, user_id=X)
    xs = {r["namespace"]: r for r in store.final().values() if r["user_id"] == X}
    assert {ns: r["tombstoned_at"] for ns, r in xs.items()} == {NS: None, SHADOW: None}
    assert xs[SHADOW]["version"] > xs[NS]["version"]
    if kept == "hidden":
        _hiding_kept(monkeypatch)
    _edge_reads(monkeypatch, store)
    out = await mv.handle_memory_move(_move())
    assert (out.rows_sharing_edges, out.old_edges_kept) == (1, False)


@pytest.mark.parametrize("hidden_at_old", [False, True], ids=["alone", "hidden-row"])
async def test_a_move_reads_no_shadow_its_request_reads_no_set_of(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, hidden_at_old: bool
) -> None:
    """Fails when the move of a row in a namespace whose shadow holds no set the request
    reads still reads the rows its caller reads under the shadow: a statement of no name
    (`namespace IN []`), and under the Postgres authority a head read of none. The plain
    filter still reads both names, as private work: a row there the caller cannot read
    rests on the edges too, and keeps them with the answer that they were not kept."""
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    if hidden_at_old:
        await _set("Freezes skip weekends.", key=OLD, label=HIDDEN, agent="d")

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", loader)
    heads: list[Any] = []

    async def pg_head_versions(*_a: Any, label: Any, **_kw: Any) -> tuple[dict[Any, Any], set[Any]]:
        heads.append(label)
        return {}, set()

    reads: list[tuple[Any, bool]] = []
    links = _edge_reads(monkeypatch, store, reads)
    monkeypatch.setattr(upstream_reads, "pg_head_versions", pg_head_versions)
    out = await mv.handle_memory_move(_move())
    assert (out.rows_sharing_edges, out.old_edges_kept) == (0, False)
    names = [(label_scope.read_names(r), private) for r, private in reads]
    assert names == [([NS], False), ([NS], True), ([SHADOW], True)]
    assert [label_scope.read_names(r) for r in heads] == [[NS], [NS], [SHADOW]]
    written = [(r["namespace"], r["from_key"], r["tombstoned_at"] is None) for r in links]
    assert written == [(NS, NEW, True), *([] if hidden_at_old else [(NS, OLD, False)])]


async def _revised_into_shadow(
    store: MemoryStore, trace: str = ""
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """A row a labelled revision moved to the shadow: its memory id, its deleted version
    under the target (`SUPERSEDED_TRACE`) and its live one under the shadow. Its
    first version, under the target, carries `trace` when given (a move's marker)."""
    await _set("Deploys freeze on Friday.", key=OLD, label=None, trace=trace)
    source_id = await _set("Deploys freeze on Friday at noon.", key=OLD, label=LABELLED)
    heads = {r["namespace"]: r for r in store.final().values() if r["memory_key"] == OLD}
    deleted, moved = heads[NS], heads[SHADOW]
    assert str(deleted["memory_id"]) == str(moved["memory_id"]) == source_id
    assert deleted["tombstoned_at"] is not None
    assert deleted["source_trace"] == SUPERSEDED_TRACE
    assert moved["tombstoned_at"] is None
    return source_id, deleted, moved


async def test_a_moved_across_rows_deleted_target_version_keeps_no_edge(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the move of a row that a labelled revision moved to the shadow keeps the
    old key's edges, and answers that they were kept, for the row's version under the
    target that the revision deleted while a read of the target still takes it for live,
    from a replica whose history lacks the deletion. That version is the moved row's own,
    not another row at the key, so the edges go with the row's last live version."""
    _, deleted, _ = await _revised_into_shadow(store)
    links = _edge_reads(monkeypatch, store)
    monkeypatch.setattr(
        upstream_reads, "ladder_versions", _ladder(store, keep=lambda r: r is not deleted)
    )
    out = await mv.handle_memory_move(_move())
    assert out.old_edges_kept is False
    written = [(r["namespace"], r["from_key"], r["tombstoned_at"] is None) for r in links]
    assert written == [(NS, NEW, True), (NS, OLD, False)]


async def test_under_postgres_a_moved_across_rows_deleted_target_version_keeps_no_edge(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, pg_heads: PgHeads
) -> None:
    """Fails when, under the Postgres authority, the move of a row that a labelled revision
    moved to the shadow keeps the old key's edges, and answers that they were kept, for
    the row's version under the target that the revision deleted: the authority's head
    there, the deletion, reads live until the history holds it. The authority's own read
    of the identity's heads under both names (`pg_memory.live_heads_of_key`) tells the
    deletion apart, once a move."""
    source_id, deleted, moved = await _revised_into_shadow(store)
    _edge_reads(monkeypatch, store)
    monkeypatch.setattr(
        upstream_reads, "ladder_versions", _ladder(store, keep=lambda r: r["namespace"] != NS)
    )
    pg_heads.heads.extend([_head(store, source_id, NS), _head(store, source_id, SHADOW)])
    pairs: list[tuple[Any, bool]] = []

    async def live_heads_of_key(
        key: Any, *, scope: Any, include_tombstoned: bool = False, own_actor: str = ""
    ) -> list[dict[str, Any]]:
        pairs.append((key, include_tombstoned))
        return [{**r, "value_text": r["value"]} for r in (deleted, moved)]

    monkeypatch.setattr(mr, "live_heads_of_key", memory_reads.live_heads_of_key)
    monkeypatch.setattr(pg_memory, "live_heads_of_key", live_heads_of_key)
    _postgres(monkeypatch)
    source = store._hydrate(moved)
    edges = await mv._edge_move(source, NEW, None)
    assert edges.old_edges_kept is False
    assert [(r["from_key"], r["tombstoned_at"] is None) for r in edges.removals] == [(OLD, False)]
    assert pairs == [((ORG, NS, "a", "-", "-", OLD), True)]


async def test_an_experiments_evidence_move_decides_its_rows_other_name_once(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the move of an experiment whose only edges out of the old key are
    evidence edges decides twice whether its row's version under the other name is its
    own (`move._moved_across`): for the edges, where the deleted target version still
    reads live from a replica whose history lacks the deletion, and again for the marker,
    which an earlier move left on the row's first version under the target."""
    source_id, deleted, moved = await _revised_into_shadow(
        store, trace=move_trace("", "m-0", "deploy/older")
    )

    async def edge_rows(org: str, namespace: str, key: str, **_: Any) -> list[dict[str, Any]]:
        evidence = {**EDGE_OUT, "relation": "supports"}
        return [evidence] if (namespace, key) == (NS, OLD) else []

    async def no_edges_into(*_a: Any, **_kw: Any) -> list[Edge]:
        return []

    decided: list[str] = []
    moved_across = mv._moved_across

    async def deciding(source: mr.MemoryRow, ch: Any) -> bool:
        decided.append(source.memory_id)
        return await moved_across(source, ch)

    monkeypatch.setattr(operator_edges, "watched_edge_rows", edge_rows)
    monkeypatch.setattr(operator_edges, "edges_into", no_edges_into)
    monkeypatch.setattr(
        upstream_reads, "ladder_versions", _ladder(store, keep=lambda r: r is not deleted)
    )
    monkeypatch.setattr(mv, "_moved_across", deciding)
    source = store._hydrate(moved).model_copy(update={"memory_type": "experiment"})
    edges = await mv._edge_move(source, NEW, None)
    assert (edges.marked, edges.old_edges_kept) == (True, False)
    removed = [(r["relation"], r["from_key"], r["tombstoned_at"] is None) for r in edges.removals]
    assert removed == [("supports", OLD, False)]
    assert decided == [source_id]


def _chain_reads(monkeypatch: pytest.MonkeyPatch, store: MemoryStore, into: list[Edge]) -> None:
    """The reads of a move with no edge out of the old key: `into` stored under the target
    as the edges into it, and every version of the history whose name the read's label
    holds, for whatever names it is passed."""

    async def none_out(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return []

    async def edges_into(org: str, namespace: str, keys: Any, **_: Any) -> list[Edge]:
        # memory.link stores an edge under the namespace its request names, a target.
        return into if (namespace, list(keys)) == (NS, [OLD]) else []

    monkeypatch.setattr(operator_edges, "watched_edge_rows", none_out)
    monkeypatch.setattr(operator_edges, "edges_into", edges_into)
    monkeypatch.setattr(upstream_reads, "ladder_versions", _ladder(store))


@pytest.mark.parametrize("held_by", ["edge-into", "marked-version"])
async def test_a_labelled_rows_move_keeps_the_chain_its_target_holds(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, held_by: str
) -> None:
    """Fails when the move of a labelled row with no edge out of its key reads what rests
    on the old key under the shadow alone: an edge into the old key is stored under the
    target, and an earlier move's marker may sit on a version of the row stored there
    before a labelled revision moved it to the shadow. The destination would carry no
    lineage marker, and the chain through the old key would break."""
    marked = held_by == "marked-version"
    trace = move_trace("", "m-0", "deploy/older") if marked else ""
    first = await _set("Deploys freeze on Friday.", key=OLD, label=None, trace=trace)
    source_id = await _set("Deploys freeze on Friday at noon.", key=OLD, label=LABELLED)
    assert source_id == first
    (source,) = _live(store, OLD).values()
    assert (source["namespace"], moved_from(source["source_trace"])) == (SHADOW, None)
    held = {r["namespace"] for r in store.history(first) if moved_from(r["source_trace"])}
    assert held == ({NS} if marked else set())
    into = Edge(
        from_key="deploy/child",
        to_key=OLD,
        relation="depends_on",
        written_at=datetime(2031, 5, 1, tzinfo=UTC),
        author="human:eli",
    )
    _chain_reads(monkeypatch, store, [] if marked else [into])
    out = await mv.handle_memory_move(_move())
    dest = _live(store, NEW)[SHADOW]
    assert str(dest["memory_id"]) == out.memory_id
    assert moved_from(dest["source_trace"]) == (source_id, OLD)


@pytest.mark.parametrize("marked", ["kept", "shared"])
async def test_a_moves_marker_reads_no_lineage_of_its_writers_other_version(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, marked: str
) -> None:
    """Fails when the move of x's shared row, by a caller who cannot read x's kept version
    beside it, with no edge into or out of the old key, marks the destination for a move
    marker on the kept version: the two hold one memory id, and the kept version's
    lineage is its own, a marker no version the caller reads explains. A marker on the
    shared row's own earlier version still marks it."""
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    earlier = move_trace("", "m-0", "deploy/older")
    shared_trace = earlier if marked == "shared" else ""
    shared = await _set(
        "Deploys freeze on Friday.", key=OLD, label=None, user_id=X, trace=shared_trace
    )
    await _set("Deploys freeze on Friday, all day.", key=OLD, label=None, user_id=X)
    kept_trace = earlier if marked == "kept" else ""
    kept = await _set(
        "Deploys freeze on Friday at noon.", key=OLD, label=KEPT, user_id=X, trace=kept_trace
    )
    assert kept == shared
    rows = {ns: moved_from(r["source_trace"]) for ns, r in _live(store, OLD).items()}
    assert rows == {NS: None, SHADOW: ("m-0", "deploy/older") if marked == "kept" else None}
    _hiding_kept(monkeypatch)
    _chain_reads(monkeypatch, store, [])
    out = await mv.handle_memory_move(_move(user_id=X))
    dest = _live(store, NEW)[NS]
    assert str(dest["memory_id"]) == out.memory_id
    assert moved_from(dest["source_trace"]) == ((shared, OLD) if marked == "shared" else None)


@pytest.mark.parametrize("held", [None, FOURTH], ids=["empty-key", "wider-union"])
async def test_a_rename_keeps_its_rows_width_under_a_lower_limit(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, held: LabelSet | None
) -> None:
    """Fails when a row stored while `write_label_max_namespaces` allowed its three
    namespaces, moved to an empty key once the limit is two, is refused `label_too_wide`:
    a rename adds no namespace. A move onto a version whose label adds a fourth still
    widens the row past the limit and past both labels, and is refused with nothing
    stored."""
    if held is not None:
        await _set("Freezes start at noon.", key=NEW, label=held)
    await _set("Deploys freeze on Friday.", key=OLD, label=WIDE)
    (source,) = _live(store, OLD).values()
    monkeypatch.setattr(settings, "write_label_max_namespaces", 2)
    if held is not None:
        before = list(store.versions)
        with pytest.raises(LabelTooWideError):
            await mv.handle_memory_move(_move())
        assert store.versions == before
        return
    await mv.handle_memory_move(_move())
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    assert {c: dest[SHADOW][c] for c in LABEL_COLUMNS} == {c: source[c] for c in LABEL_COLUMNS}
    assert _changed(source, dest[SHADOW]) == MOVE_CHANGES


# The entry a row's label set names its namespace `s` by, which a run that read the row
# records (`run_reads.label_entries`), and the text a move writes in place of its row's.
READ_S = "s#0"
REWRITTEN = "Freezes start Friday at noon."
# What a move that rewrites the value changes of its source row beside what any move does.
REWRITE_CHANGES = MOVE_CHANGES | {"value", "content_sha256"}


def _run_read(monkeypatch: pytest.MonkeyPatch, *entries: str) -> list[str]:
    """The writer's runs read rows whose labels name `entries`, as their records hold
    them, and nothing more: no item, and no grant or default label that removes an entry.
    Each record key a write's label reads goes on the list returned."""
    asked: list[str] = []

    async def reads(org: str, key: str, **_: Any) -> RunReads:
        asked.append(key)
        held = frozenset(entries)
        return RunReads(key, None, held, frozenset({""}), (key,), bool(held), False, False)

    async def grants(org: str, target: str, names: Any) -> TargetGrants:
        return TargetGrants(target=target)

    async def ready() -> bool:
        return True

    monkeypatch.setattr(run_reads, "label_reads", reads)
    monkeypatch.setattr(run_reads, "marked_reads", reads)
    monkeypatch.setattr(run_reads, "items_recorded", lambda: True)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(namespace_labels, "target_grants", grants)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    return asked


def _outcomes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each write outcome memory.set counts as it raises (`write.outcome_counted`)."""
    out: list[str] = []
    monkeypatch.setattr(write, "count_write", out.append)
    return out


# A person a bot reads and writes for, by the login handle their audience names.
P1 = "p1"


def _for_person() -> Any:
    """The bot's request reads for `P1` alone, as a single-person audience binds it."""
    return reach.bound(reach.Reach(ORG, audience=reach.Audience("user", P1)), metered=False)


@pytest.mark.parametrize("label", [LABELLED, None], ids=["labelled", "unlabelled"])
async def test_a_moves_value_takes_the_label_of_what_its_run_read(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
    label: LabelSet | None,
) -> None:
    """Fails when a move that rewrites the value stores the mover's text under its source's
    label alone: the bot's run read a row whose label set names `s`, so the text may hold
    what only readers of `s` read, and every reader of the source's label would be served
    it. The new key stores the source's label with the bot's joined, as memory.set stores
    a revision of the source, in the shadow, and differs from the source only in the
    value, that label and what any move changes."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=label)
    (source,) = _live(store, OLD).values()
    recorded.labels.clear()
    out = await mv.handle_memory_move(_move(value=REWRITTEN))
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    entries = sorted({*source["input_namespaces"], READ_S})
    assert {c: dest[SHADOW][c] for c in LABEL_COLUMNS} == {
        "input_namespaces": entries,
        "label_set_id": label_scope.label_identity(entries, 0),
        "reach_removed": source["reach_removed"],
        "derived_from_run": "",
    }
    assert (dest[SHADOW]["memory_id"], dest[SHADOW]["value"]) == (
        out.memory_id,
        json.dumps(REWRITTEN),
    )
    (stored,) = recorded.labels
    assert (stored.entries, stored.writer_rule) == (tuple(entries), "bot")
    relabelled = {"input_namespaces", "label_set_id"} | ({"namespace"} if label is None else set())
    assert _changed(source, dest[SHADOW]) == REWRITE_CHANGES | relabelled


def _reads(monkeypatch: pytest.MonkeyPatch, *sets: int, lapsed: tuple[str, ...] = ()) -> None:
    """The request reads the target and, of the shadow, the rows of `sets` alone, and does
    not hold the namespaces of the `lapsed` removal entries, whose rules no longer hold."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {SHADOW: sets} if sets else {}
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(
            targets=targets,
            shadows=shadows,
            kept={SHADOW: KEPT_SETS},
            unheld={NS: lapsed} if lapsed else {},
        )

    monkeypatch.setattr(label_scope, "_loader", loader)


async def _get_old(*, follow: bool) -> MemoryGetOutput:
    return await handlers.handle_memory_get_op(
        MemoryGetInput(org=ORG, namespace=NS, agent="a", memory_key=OLD, follow=follow)
    )


def _redirected_apart(
    store: MemoryStore, source: dict[str, Any], dest: dict[str, Any], dest_id: str
) -> None:
    """The old key redirects to `dest` from where `dest` is stored, under its label, the
    source's version under the target tombstoned as memory.set tombstones a key's version
    under the other name, and no version of it under the target names `dest`."""
    (redirect,) = _live(store, OLD).values()
    assert (redirect["namespace"], redirect["status"], redirect["duplicate_of"]) == (
        dest["namespace"],
        "duplicate",
        dest_id,
    )
    assert {c: redirect[c] for c in READ_COLUMNS} == {c: dest[c] for c in READ_COLUMNS}
    assert (redirect["memory_id"], redirect["derived_from_run"]) == (
        source["memory_id"],
        source["derived_from_run"],
    )
    if source["namespace"] == dest["namespace"]:
        return
    (*_, retired) = [
        r for r in store.history(source["memory_id"]) if r["namespace"] == source["namespace"]
    ]
    assert retired["tombstoned_at"] is not None
    assert (retired["source_trace"], retired["duplicate_of"]) == (SUPERSEDED_TRACE, "")
    assert retired["version"] < redirect["version"]
    held = [r for r in store.versions if r["namespace"] == source["namespace"]]
    assert dest_id not in json.dumps(held, default=str)


@pytest.mark.parametrize("label", [LABELLED, None], ids=["labelled", "unlabelled"])
async def test_a_moves_value_leaves_the_old_key_missing_to_who_reads_its_row_alone(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
    label: LabelSet | None,
) -> None:
    """Fails when a reader of the moved row who does not read the label its new text took
    is served the old key's redirect, with `follow` or without, its history or a webhook
    of the target names the new row, or that row's readers do not follow the redirect to
    it: memory.set of the text over the old key leaves the row's other readers the key
    missing, with no id, so the redirect is stored under the new row's label, where that
    row is, the row's version under the target tombstoned."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=label)
    (source,) = _live(store, OLD).values()
    recorded.labels.clear()
    hook = SimpleNamespace(webhook_id="wh", accepts=lambda event, change: True)
    sent: list[dict[str, Any]] = []

    async def hooks() -> dict[tuple[str, str], tuple[Any, ...]]:
        return {(ORG, NS): (hook,)}

    async def outbox(rows: list[dict[str, Any]]) -> None:
        sent.extend(rows)

    monkeypatch.setattr(webhooks, "_fresh_hooks", hooks)
    monkeypatch.setattr(webhook_store, "insert_outbox", outbox)
    out = await mv.handle_memory_move(_move(value=REWRITTEN))
    (stored,) = recorded.labels
    row_sets = (source["label_set_id"],) if label is not None else ()
    _reads(monkeypatch, *row_sets)
    for follow in (False, True):
        alone = await _get_old(follow=follow)
        assert (alone.found, alone.memory_id, alone.duplicate_of) == (False, "", "")
    history = await curation.handle_memory_history(
        MemoryHistoryInput(org=ORG, namespace=NS, agent="a", memory_key=OLD)
    )
    assert out.memory_id not in history.model_dump_json()
    _reads(monkeypatch, *row_sets, stored.label_set_id)
    held = await _get_old(follow=False)
    assert (held.found, held.status, held.duplicate_of) == (True, "duplicate", out.memory_id)
    followed = await _get_old(follow=True)
    assert (followed.found, followed.memory_id, followed.resolved_from) == (
        True,
        out.memory_id,
        OLD,
    )
    assert out.redirected
    assert [r["memory_key"] for r in sent if r["memory_key"] == OLD] == []
    (dest,) = _live(store, NEW).values()
    _redirected_apart(store, source, dest, out.memory_id)


async def test_a_moves_value_redirects_over_a_deleted_version_of_its_key_in_the_shadow(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the redirect of a move whose new text took a narrower label is refused
    503 `ADMISSION_CONTENDED` by the write check, which finds a deleted version of the old
    key in the shadow under the row's identity where the redirect read none, or lands
    below it: the key's labelled version was deleted before the row was written under the
    target, and the redirect is written over the deleted version."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Freezes skip weekends.", key=OLD, label=LABELLED)
    gone = MemoryDeleteInput(org=ORG, namespace=NS, agent="a", memory_key=OLD)
    assert (await handlers.handle_memory_delete_op(gone)).tombstoned
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    (deleted,) = [r for k, r in store.final().items() if r["memory_key"] == OLD and k[1] == SHADOW]
    assert deleted["tombstoned_at"] is not None
    out = await mv.handle_memory_move(_move(value=REWRITTEN))
    (dest,) = _live(store, NEW).values()
    _redirected_apart(store, source, dest, out.memory_id)
    assert _live(store, OLD)[SHADOW]["version"] > deleted["version"]


def _kept_beside(store: MemoryStore, source: dict[str, Any]) -> dict[str, Any]:
    """x's kept version of the source's key under its identity in the shadow, older than the
    source, as memory.set stores a kept version beside the shared one."""
    kept = {
        **source,
        "namespace": SHADOW,
        "memory_id": "6f1c2a8e-0d4b-4b7e-9a51-3c2d1e0f9a7b",
        "value": json.dumps("Freezes skip x's hotfixes."),
        "input_namespaces": list(KEPT.entries),
        "label_set_id": KEPT.label_set_id,
        "version": source["version"] - 1,
    }
    store.versions.append(kept)
    return kept


async def test_a_moves_value_over_a_kept_version_beside_its_row_is_refused_as_memory_set_is(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move whose new text takes a narrower label than its shared row is
    stored while x's kept version of the old key is in the shadow under the row's
    identity, where the redirect would be stored: memory.set of that label at the old key
    is refused 422 `row_key_held` for a request that does not read the kept version, so
    the move is refused the same before its destination is written, nothing stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    kept = _kept_beside(store, source)
    # The bot reads the shared row alone.
    _reads(monkeypatch)
    before = list(store.versions)
    with pytest.raises(ValidationError) as moved:
        await mv.handle_memory_move(_move(value=REWRITTEN))
    assert store.versions == before
    body = MemorySetInput(org=ORG, namespace=NS, agent="a", memory_key=OLD, value=REWRITTEN)
    with pytest.raises(ValidationError) as written:
        await write.handle_memory_set_op(body)
    assert moved.value.to_detail()["reason"] == "row_key_held"
    assert moved.value.to_detail() == written.value.to_detail()
    assert _live(store, OLD) == {NS: source, SHADOW: kept}


def _target_webhooks(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The outbox rows of a webhook of the target that accepts every event, in order."""
    hook = SimpleNamespace(webhook_id="wh", accepts=lambda event, change: True)
    sent: list[dict[str, Any]] = []

    async def hooks() -> dict[tuple[str, str], tuple[Any, ...]]:
        return {(ORG, NS): (hook,)}

    async def outbox(rows: list[dict[str, Any]]) -> None:
        sent.extend(rows)

    monkeypatch.setattr(webhooks, "_fresh_hooks", hooks)
    monkeypatch.setattr(webhook_store, "insert_outbox", outbox)
    return sent


def _lock_no_delete(store: MemoryStore, row: dict[str, Any]) -> dict[str, Any]:
    """A version of `row` that a `no_delete` lock holds."""
    locked = {**row, "version": row["version"] + 1, "lock_mode": "no_delete", "locked_by": "u"}
    store.versions.append(locked)
    return locked


async def test_a_move_without_a_value_onto_a_narrower_version_redirects_from_the_shadow(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move that keeps its row's text, stored over a version of the new key
    whose label carries an item, leaves the old key's redirect under the target, where
    every reader of the row would be sent the id of a row the item's list hides from them:
    the redirect is stored with the new row's label, where it is, the row's version under
    the target tombstoned."""
    await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    out = await mv.handle_memory_move(_move())
    (dest,) = _live(store, NEW).values()
    assert {c: dest[c] for c in READ_COLUMNS} == {
        "input_namespaces": list(ITEMS.entries),
        "label_set_id": ITEMS.label_set_id,
        "reach_removed": [],
    }
    assert out.redirected
    _redirected_apart(store, source, dest, out.memory_id)


async def test_a_move_onto_a_narrower_version_beside_a_kept_version_leaves_no_redirect(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the redirect of a move whose label the new key's version narrowed is
    written over x's kept version of the old key in the shadow, or the shared row stays
    served with a redirect only that label's readers can follow: the kept version stays
    as it is, the shared row is deleted as a move without a redirect deletes it, its
    tombstone naming the new row, the target's webhooks told `memory.tombstoned`, its
    vectors retired and its key's summaries judged (`handlers._retire_derived`), and the
    old key holds no redirect, as the answer says."""
    await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    kept = _kept_beside(store, source)
    _reads(monkeypatch, ITEMS.label_set_id)
    sent = _target_webhooks(monkeypatch)
    vectors: list[tuple[str, ...]] = []
    judged: list[str] = []

    async def retire_vectors(*key: str, version: int, **_: Any) -> int:
        vectors.append((*key, str(version)))
        return 0

    async def judge(existing: Any, **_: Any) -> tuple[int, int]:
        judged.append(str(existing.memory_id))
        return 0, 0

    monkeypatch.setattr(mr, "tombstone_embeddings_for_key", retire_vectors)
    monkeypatch.setattr(handlers, "_retire_summaries", judge)
    out = await mv.handle_memory_move(_move())
    assert out.redirected is False
    assert _live(store, OLD) == {SHADOW: kept}
    retired = store.history(source["memory_id"])[-1]
    assert (retired["namespace"], retired["tombstoned_at"] is not None) == (NS, True)
    assert (retired["status"], retired["duplicate_of"]) == ("active", out.memory_id)
    assert retired["source_trace"] == ""
    at_old = [(r["event_type"], r["memory_version"]) for r in sent if r["memory_key"] == OLD]
    assert at_old == [("memory.tombstoned", retired["version"])]
    identity = tuple(source[c] for c in ("org", "namespace", "agent", "user_id", "session_id"))
    assert vectors == [(*identity, OLD, str(retired["version"]))]
    assert judged == [str(source["memory_id"])]


async def test_a_no_delete_rows_move_onto_a_narrower_version_beside_a_kept_one_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row locked `no_delete`, moved with a redirect onto a key whose version
    can narrow its label while x's kept version of its key is in the shadow, is stored, or
    deleted with no redirect after the new key's write: such a move may delete the row,
    so it is refused 423 `LOCKED` as a move without a redirect is, with nothing stored."""
    await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    locked = _lock_no_delete(store, source)
    kept = _kept_beside(store, source)
    _reads(monkeypatch, ITEMS.label_set_id)
    counted = _outcomes(monkeypatch)
    at_new = _live(store, NEW)
    before = list(store.versions)
    with pytest.raises(HTTPException) as refused:
        await mv.handle_memory_move(_move())
    assert refused.value.status_code == 423
    assert store.versions == before
    assert _live(store, OLD) == {NS: locked, SHADOW: kept}
    assert _live(store, NEW) == at_new != {}
    # Uncounted, as the move's refusal by a lock on the row's value is.
    read_only = {**locked, "version": locked["version"] + 1, "lock_mode": "read_only"}
    store.versions.append(read_only)
    with pytest.raises(HTTPException) as refused:
        await mv.handle_memory_move(_move(value=REWRITTEN))
    assert (refused.value.status_code, counted) == (423, [])


async def test_a_hidden_version_at_the_new_key_leaves_a_no_delete_rows_move_its_redirect(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row locked `no_delete`, moved beside x's kept version of its key, is
    refused 423 for a version of the new key the caller does not read: memory.set joins
    only the version it serves into the new row's label, so a hidden one cannot narrow
    it, and the move redirects the old key under the row's name, as it answers."""
    await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    _lock_no_delete(store, source)
    kept = _kept_beside(store, source)
    # The caller reads the target alone: neither the new key's version nor x's.
    _reads(monkeypatch)
    out = await mv.handle_memory_move(_move())
    assert out.redirected is True
    dest = _live(store, NEW)[NS]
    assert {c: dest[c] for c in LABEL_COLUMNS} == {c: source[c] for c in LABEL_COLUMNS}
    live = _live(store, OLD)
    assert live[SHADOW] == kept
    assert (live[NS]["status"], live[NS]["duplicate_of"]) == ("duplicate", out.memory_id)


async def test_a_moves_value_over_a_kept_version_its_caller_reads_is_refused_as_memory_set_is(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move whose new text takes a narrower label than its shared row is
    stored while x's kept version of the old key, which the request reads but is not
    served, is in the shadow under the row's identity, where the redirect would be
    stored: memory.set of that label at the old key is refused 422 `kept_beside_shared`,
    so the move is refused the same before its destination is written, nothing stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    kept = _kept_beside(store, source)
    _reads(monkeypatch, KEPT.label_set_id)
    before = list(store.versions)
    with pytest.raises(ValidationError) as moved:
        await mv.handle_memory_move(_move(value=REWRITTEN))
    assert store.versions == before
    body = MemorySetInput(org=ORG, namespace=NS, agent="a", memory_key=OLD, value=REWRITTEN)
    with pytest.raises(ValidationError) as written:
        await write.handle_memory_set_op(body)
    assert moved.value.to_detail()["reason"] == "kept_beside_shared"
    assert moved.value.to_detail() == written.value.to_detail()
    assert _live(store, OLD) == {NS: source, SHADOW: kept}


async def test_a_kept_version_written_during_a_no_delete_rows_move_refuses_its_deletion(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when x's kept version of the old key, written in the shadow while the new
    row, narrowed by the new key's version, is written, lets the move delete a row locked
    `no_delete` with no redirect: the check before the write found no kept version, so
    the redirect's write checks the row's lock again and is refused 423 `LOCKED`, the row
    and the kept version left as they are."""
    await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    locked = _lock_no_delete(store, source)
    _reads(monkeypatch, ITEMS.label_set_id)
    stored = write.handle_memory_set
    kept: list[dict[str, Any]] = []

    async def kept_meanwhile(inp: MemorySetInput, **kw: Any) -> Any:
        out = await stored(inp, **kw)
        kept.append(_kept_beside(store, source))
        return out

    monkeypatch.setattr(write, "handle_memory_set", kept_meanwhile)
    with pytest.raises(HTTPException) as refused:
        await mv.handle_memory_move(_move())
    assert refused.value.status_code == 423
    assert _live(store, OLD) == {NS: locked, SHADOW: kept[0]}


async def test_a_move_beside_a_kept_version_leaves_what_rests_on_its_row_on_the_new_row(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the row a move deletes with no redirect, beside x's kept version of its
    key, reads to a row resting on the old key as retired: its tombstone names the new
    row, which the move marked, so the upstream rule follows the row to its new key, as
    after a move without a redirect, and the unchanged text raises no note. The tombstone
    carries no `SUPERSEDED_TRACE`: the key does not live on in the version beside it."""
    await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    _kept_beside(store, source)
    _reads(monkeypatch, ITEMS.label_set_id)
    into = Edge(
        from_key="deploy/child",
        to_key=OLD,
        relation="depends_on",
        written_at=datetime(2031, 5, 1, tzinfo=UTC),
        author="human:eli",
    )
    _chain_reads(monkeypatch, store, [into])
    since = datetime.now(UTC)
    out = await mv.handle_memory_move(_move())
    assert out.redirected is False
    # The rows the edge rests on, and their changes, as the rule reads them for the
    # dependent: the new row, whose text has not changed.
    label = await label_scope.scope(ORG, [NS])
    versions, _ = await _ladder(store)(ORG, NS, [OLD, NEW], label=label)
    # Each version stamped at its write, so the edge's reference time falls between them.
    stamped = {
        key: [dataclasses.replace(v, stamped_at=as_aware_utc(version_time(v.version))) for v in vs]
        for key, vs in versions.items()
    }
    now = datetime.now(UTC)
    states, _ = upstream._states(stamped, now)
    rows = rows_at(OLD, states)
    found = changes(into, since, rows, SameClaims(), now)
    assert ([c.kind for c in found], list(rows)) == ([], [out.memory_id])
    retired = store.history(source["memory_id"])[-1]
    assert (retired["namespace"], retired["tombstoned_at"] is not None) == (NS, True)
    assert (retired["duplicate_of"], retired["source_trace"]) == (out.memory_id, "")


async def test_a_move_redirected_from_the_shadow_leaves_what_rests_on_its_row_on_the_new_row(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row resting on the old key reads it as retired, or reads a change,
    after the move redirects the key from the shadow (`move._redirect_apart`): the row's
    version under the target is tombstoned below the redirect, and the rule, reading each
    name's line apart, follows the redirect to the new row, which the move marked, and the
    unchanged text raises no note."""
    await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    _reads(monkeypatch, ITEMS.label_set_id)
    into = Edge(
        from_key="deploy/child",
        to_key=OLD,
        relation="depends_on",
        written_at=datetime(2031, 5, 1, tzinfo=UTC),
        author="human:eli",
    )
    _chain_reads(monkeypatch, store, [into])
    since = datetime.now(UTC)
    out = await mv.handle_memory_move(_move())
    assert out.redirected
    (dest,) = _live(store, NEW).values()
    _redirected_apart(store, source, dest, out.memory_id)
    label = await label_scope.scope(ORG, [NS])
    versions, _ = await _ladder(store)(ORG, NS, [OLD, NEW], label=label)
    stamped = {
        key: [dataclasses.replace(v, stamped_at=as_aware_utc(version_time(v.version))) for v in vs]
        for key, vs in versions.items()
    }
    now = datetime.now(UTC)
    states, _ = upstream._states(stamped, now)
    rows = rows_at(OLD, states)
    found = changes(into, since, rows, SameClaims(), now)
    assert ([c.kind for c in found], list(rows)) == ([], [out.memory_id])


# The label of a move's value after its run read `s` alone, from a row with no label.
READ_ALONE = LabelSet((READ_S,), (), "bot", "agent")


@pytest.mark.parametrize("peer_label", [None, READ_ALONE], ids=["unlabelled", "labelled"])
async def test_a_moves_value_merged_into_a_row_redirects_under_that_rows_label(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
    peer_label: LabelSet | None,
) -> None:
    """Fails when a move whose value merges into a row the store holds redirects the old
    key under a label no row was stored with, which no reader can follow, or under one
    that sends a reader of the moved row alone the id of a row they cannot read: the
    redirect takes the label of the row it names, where that row is read by fewer than
    the moved row, and the moved row's own otherwise, since every reader of the moved row
    reads an unlabelled row."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    peer = await _set("Freezes start Friday at noon.", key="deploy/peer", label=peer_label)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    (merged,) = _live(store, "deploy/peer").values()
    stored_sets = {s.label_set_id for s in recorded.labels}

    async def merge(**_kw: Any) -> ConflictResult:
        return ConflictResult(
            verdict="merge", peers=[], existing_memory_id=peer, merge_scope="unscoped"
        )

    monkeypatch.setattr(conflicts, "check_on_commit", merge)
    _reads(monkeypatch, READ_ALONE.label_set_id)
    out = await mv.handle_memory_move(_move(value=REWRITTEN))
    assert (out.memory_id, _live(store, NEW)) == (peer, {})
    (redirect,) = _live(store, OLD).values()
    assert (redirect["status"], redirect["duplicate_of"]) == ("duplicate", peer)
    if peer_label is None:
        assert redirect["namespace"] == NS
        assert {c: redirect[c] for c in LABEL_COLUMNS} == {c: source[c] for c in LABEL_COLUMNS}
    else:
        _redirected_apart(store, source, merged, peer)
        assert redirect["label_set_id"] in stored_sets
    # A reader of the moved row alone follows it to an unlabelled row and learns no
    # id of a labelled one; the merged row's readers follow it.
    _reads(monkeypatch)
    alone = await _get_old(follow=True)
    assert (alone.found, alone.memory_id) == ((True, peer) if peer_label is None else (False, ""))
    _reads(monkeypatch, READ_ALONE.label_set_id)
    held = await _get_old(follow=True)
    assert (held.found, held.memory_id, held.resolved_from) == (True, peer, OLD)


# A namespace granted to the public that a mover's run read: a write's label removes its
# entry, which every reader of the target reaches while the grant holds.
READ_PUBLIC = "d#0"
PUBLIC_REMOVED = f"{READ_PUBLIC}:public"
# The label of a row written from a read of that namespace alone: stored in the target.
REMOVED_PUBLIC = LabelSet((), (PUBLIC_REMOVED,), "bot", "agent")


def _granted_public(monkeypatch: pytest.MonkeyPatch) -> None:
    """The namespace of `READ_PUBLIC` is granted to the public, so a write's label records
    its entry as removed (`labels._target_facts`)."""

    async def grants(org: str, target: str, names: Any) -> TargetGrants:
        return TargetGrants(target=target, granted_public=frozenset({"d"}))

    monkeypatch.setattr(namespace_labels, "target_grants", grants)


async def test_a_moves_value_from_a_public_read_redirects_with_its_rows_removal(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the old key's redirect is served to a reader the new row hides: the bot's
    run read a namespace granted to the public, so the new row carries its removal entry
    under the source's label set, and once the grant lapses a reader who does not hold
    that namespace no longer reads the row but would read the redirect naming it. The
    redirect carries the removal, as memory.set of the text over the old key would."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_PUBLIC)
    _granted_public(monkeypatch)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    out = await mv.handle_memory_move(_move(value=REWRITTEN))
    (dest,) = _live(store, NEW).values()
    assert (dest["namespace"], dest["label_set_id"], dest["reach_removed"]) == (
        NS,
        source["label_set_id"],
        [PUBLIC_REMOVED],
    )
    (redirect,) = _live(store, OLD).values()
    assert (redirect["namespace"], redirect["status"], redirect["duplicate_of"]) == (
        NS,
        "duplicate",
        out.memory_id,
    )
    _reads(monkeypatch)
    held = await _get_old(follow=True)
    assert (held.found, held.memory_id, held.resolved_from) == (True, out.memory_id, OLD)
    _reads(monkeypatch, lapsed=(PUBLIC_REMOVED,))
    for follow in (False, True):
        hidden = await _get_old(follow=follow)
        assert (hidden.found, hidden.memory_id, hidden.duplicate_of) == (False, "", "")
    assert {c: redirect[c] for c in READ_COLUMNS} == {c: dest[c] for c in READ_COLUMNS}


async def test_a_moves_value_merged_into_a_narrower_row_keeps_its_rows_removals(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the redirect of a row that carries a removal entry, merged into a row
    labelled `s` that carries none, takes the merged row's removals alone: the redirect
    states the moved row's text, which a reader who does not hold the removed namespace
    stops reading once its grant lapses, so it keeps the moved row's removals beside the
    merged row's label."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    peer = await _set("Freezes start Friday at noon.", key="deploy/peer", label=READ_ALONE)
    await _set("Deploys freeze on Friday.", key=OLD, label=REMOVED_PUBLIC)
    (source,) = _live(store, OLD).values()
    (merged,) = _live(store, "deploy/peer").values()
    assert (source["namespace"], source["reach_removed"]) == (NS, [PUBLIC_REMOVED])

    async def merge(**_kw: Any) -> ConflictResult:
        return ConflictResult(
            verdict="merge", peers=[], existing_memory_id=peer, merge_scope="unscoped"
        )

    monkeypatch.setattr(conflicts, "check_on_commit", merge)
    _reads(monkeypatch, READ_ALONE.label_set_id)
    out = await mv.handle_memory_move(_move(value=REWRITTEN))
    assert (out.memory_id, _live(store, NEW)) == (peer, {})
    held = await _get_old(follow=False)
    assert (held.found, held.status, held.duplicate_of) == (True, "duplicate", peer)
    _reads(monkeypatch, READ_ALONE.label_set_id, lapsed=(PUBLIC_REMOVED,))
    hidden = await _get_old(follow=False)
    assert (hidden.found, hidden.memory_id, hidden.duplicate_of) == (False, "", "")
    (redirect,) = _live(store, OLD).values()
    assert (redirect["namespace"], redirect["duplicate_of"]) == (SHADOW, peer)
    assert {c: redirect[c] for c in READ_COLUMNS} == {
        "input_namespaces": merged["input_namespaces"],
        "label_set_id": merged["label_set_id"],
        "reach_removed": [PUBLIC_REMOVED],
    }


async def test_a_redirect_in_the_shadow_relabels_its_vectors_with_the_row_it_names(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when the redirect of a labelled row, stored in the shadow with the narrower
    label of the new row it names, keeps its vectors under the row's own label set: a
    search with `include_duplicates` would then serve it to readers of that label who do
    not read the new row. Its vectors are restamped `duplicate` with the label set and
    removals the redirect stores."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (source,) = _live(store, OLD).values()
    vector = {
        **{c: source[c] for c in ("org", "namespace", "agent", "user_id", "session_id")},
        "memory_key": OLD,
        "label_set_id": source["label_set_id"],
        "reach_removed": source["reach_removed"],
    }
    restamped: list[tuple[list[dict[str, Any]], str]] = []

    async def mirror(org: str, namespace: str, keys: list[str], **_: Any) -> list[Any]:
        return [dict(vector)] if (namespace, keys) == (SHADOW, [OLD]) else []

    async def restamp(rows: list[dict[str, Any]], *, status: str, **_: Any) -> int:
        restamped.append((rows, status))
        return len(rows)

    monkeypatch.setattr(mr, "embedding_mirror_for_keys", mirror)
    monkeypatch.setattr(mr, "restamp_embedding_rows", restamp)
    await mv.handle_memory_move(_move(value=REWRITTEN))
    (redirect,) = _live(store, OLD).values()
    ((rows, status),) = restamped
    assert (status, redirect["namespace"]) == ("duplicate", SHADOW)
    assert rows == [
        {
            **vector,
            "label_set_id": redirect["label_set_id"],
            "reach_removed": redirect["reach_removed"],
        }
    ]
    assert redirect["label_set_id"] != source["label_set_id"]


async def test_a_redirect_whose_vectors_cannot_be_relabelled_retires_them(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the vectors of a labelled row's redirect, stored in the shadow with the
    narrower label of the new row it names, stay under the row's own label set once their
    restamp failed: a search with `include_duplicates` would serve the redirect to readers
    of that label who do not read the new row. The identity's vectors are retired at the
    redirect's version instead."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (source,) = _live(store, OLD).values()
    identity = ("org", "namespace", "agent", "user_id", "session_id")
    vectors = [
        {
            **{c: source[c] for c in identity},
            "memory_key": OLD,
            "label_set_id": source["label_set_id"],
            "reach_removed": source["reach_removed"],
            "status": "active",
            "tombstoned_at": None,
        }
    ]
    retired: list[tuple[str, str, int]] = []

    async def mirror(org: str, namespace: str, keys: list[str], **_: Any) -> list[Any]:
        return [
            dict(v) for v in vectors if (v["namespace"], [v["memory_key"]]) == (namespace, keys)
        ]

    async def restamp(*_a: Any, **_kw: Any) -> int:
        raise RuntimeError("memory_embeddings insert failed")

    async def tombstone(*key: str, ts: datetime, version: int, **_: Any) -> int:
        retired.append((key[1], key[5], version))
        hit = [v for v in vectors if tuple(v[c] for c in (*identity, "memory_key")) == key]
        for v in hit:
            v.update(tombstoned_at=ts, version=version)
        return len(hit)

    monkeypatch.setattr(mr, "embedding_mirror_for_keys", mirror)
    monkeypatch.setattr(mr, "restamp_embedding_rows", restamp)
    monkeypatch.setattr(mr, "tombstone_embeddings_for_key", tombstone)
    out = await mv.handle_memory_move(_move(value=REWRITTEN))
    (redirect,) = _live(store, OLD).values()
    assert out.redirected is True
    assert redirect["label_set_id"] != source["label_set_id"]
    assert retired == [(SHADOW, OLD, redirect["version"])]
    # A reader of the row's label alone reaches no live vector of the old key.
    _reads(monkeypatch, LABELLED.label_set_id)
    scope = await label_scope.scope(ORG, [NS])
    assert [v for v in vectors if v["tombstoned_at"] is None and label_scope.admits(v, scope)] == []


async def test_a_redirect_whose_vectors_cannot_be_retired_fails_the_move_its_chunks_retired(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move whose narrowed redirect's vectors could neither be restamped nor
    retired answers as done, leaves the row's verbatim chunks searchable, or leaves the
    old key's edges in place beside their copies at the new key, which no retry of the
    redirected row moves: the move fails with the vectors' error once its chunks are
    tombstoned and its edges moved, and what it wrote stands, the new row and the
    redirect."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (source,) = _live(store, OLD).values()
    chunks: list[str] = []

    async def mirror(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    async def unwritten(*_a: Any, **_kw: Any) -> int:
        raise RuntimeError("memory_embeddings insert failed")

    async def tombstone_chunks(row: Any, **_: Any) -> None:
        chunks.append(str(row.memory_id))

    monkeypatch.setattr(mr, "embedding_mirror_for_keys", mirror)
    monkeypatch.setattr(mr, "restamp_embedding_rows", unwritten)
    monkeypatch.setattr(mr, "tombstone_embeddings_for_key", unwritten)
    monkeypatch.setattr(mv._set_chunks, "tombstone_row_chunks_fail_open", tombstone_chunks)
    links = _edge_reads(monkeypatch, store)
    with pytest.raises(RuntimeError, match="memory_embeddings insert failed"):
        await mv.handle_memory_move(_move(value=REWRITTEN))
    assert chunks == [str(source["memory_id"])]
    (dest,) = _live(store, NEW).values()
    (redirect,) = _live(store, OLD).values()
    assert (redirect["status"], redirect["duplicate_of"]) == ("duplicate", dest["memory_id"])
    # The old key's edge is removed as after any redirect, its copy at the new key.
    moved = [(r["from_key"], r["tombstoned_at"] is None) for r in links]
    assert moved == [(NEW, True), (OLD, False)]


async def test_under_postgres_the_redirect_is_committed_over_a_deleted_version_in_the_shadow(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, under the Postgres authority, the redirect of a row under the target
    into the shadow, over a deleted version of its key there, is not committed in one
    commit with the row's tombstone, or its commit's check refuses the deleted version
    the redirect was written over or admits a version written there since."""
    await _set("Freezes skip weekends.", key=OLD, label=LABELLED)
    gone = MemoryDeleteInput(org=ORG, namespace=NS, agent="a", memory_key=OLD)
    assert (await handlers.handle_memory_delete_op(gone)).tombstoned
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    identity = mr.Identity(org=ORG, namespace=NS, agent="a", user_id="-", session_id="-")
    source = await mr.get_by_key(identity, OLD, scope=WHOLE_NAMESPACE)
    assert source is not None
    (deleted,) = [r for k, r in store.final().items() if r["memory_key"] == OLD and k[1] == SHADOW]
    dest = {
        "namespace": SHADOW,
        "input_namespaces": [READ_S],
        "label_set_id": READ_ALONE.label_set_id,
        "reach_removed": [],
    }
    committed: list[tuple[list[dict[str, Any]], Any]] = []

    async def commit(rows: list[dict[str, Any]], *, admission: Any, **_: Any) -> Any:
        committed.append((rows, admission))
        return SimpleNamespace()

    async def published(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(lifecycle.pg_publish, "commit", commit)
    monkeypatch.setattr(lifecycle.pg_publish, "publish", published)
    _postgres(monkeypatch)
    assert await mv._redirect_source(source, "dest-id", None, dest=dest)
    ((rows, admission),) = committed
    tombstone, redirect = rows
    assert (tombstone["namespace"], tombstone["source_trace"]) == (NS, SUPERSEDED_TRACE)
    assert tombstone["tombstoned_at"] is not None
    assert (redirect["namespace"], redirect["duplicate_of"]) == (SHADOW, "dest-id")
    assert {c: redirect[c] for c in READ_COLUMNS} == {c: dest[c] for c in READ_COLUMNS}
    assert redirect["version"] > max(tombstone["version"], deleted["version"])
    source_key, redirect_key = identity_key(tombstone), identity_key(redirect)
    assert set(admission.head_keys) == {source_key, redirect_key}
    # Over the heads it read, the deleted version among them: the commit lands.
    admission.recheck(source_key, _live(store, OLD)[NS])
    admission.recheck(redirect_key, deleted)
    pg_memory._refuse_deleted_copies(admission, {redirect_key: deleted})
    with pytest.raises(pg_memory.HeadMoved):
        admission.recheck(redirect_key, {**deleted, "version": deleted["version"] + 2})


async def test_a_bots_move_with_a_value_after_no_recorded_read_keeps_its_rows_label(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when a bot's move that rewrites the value after its runs recorded no read is
    refused `derivation_required`, whose remedy names declarations a move does not take,
    or is stored with any label but its row's: a move stands on an implicit `labels: []`,
    as an ingest write does, so its text takes the label of the row it rewrites, its
    receipt says so, and `loom.write.label_declared_empty` counts it under memory.move."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (source,) = _live(store, OLD).values()
    recorded.labels.clear()
    declared: list[tuple[str, str]] = []
    monkeypatch.setattr(metrics, "count_write_label_declared_empty", lambda *a: declared.append(a))
    await mv.handle_memory_move(_move(value=REWRITTEN))
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    assert {c: dest[SHADOW][c] for c in LABEL_COLUMNS} == {c: source[c] for c in LABEL_COLUMNS}
    (stored,) = recorded.labels
    assert (stored.writer_rule, stored.declaration) == ("bot", "implicit")
    assert _changed(source, dest[SHADOW]) == REWRITE_CHANGES
    # Counted under the op that wrote it, a series memory.set never adds to.
    assert declared == [("memory.move", "implicit")]


async def test_a_move_without_a_value_keeps_its_rows_label_whatever_its_run_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move that keeps its row's text reads the mover's runs or joins what
    they read to the label: the text is the source's, read by the source's readers alone."""
    _signed_in(monkeypatch, BOT)
    asked = _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (source,) = _live(store, OLD).values()
    await mv.handle_memory_move(_move())
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    assert {c: dest[SHADOW][c] for c in LABEL_COLUMNS} == {c: source[c] for c in LABEL_COLUMNS}
    assert _changed(source, dest[SHADOW]) == MOVE_CHANGES
    assert asked == []


async def test_a_moves_value_that_widens_its_row_past_the_limit_is_refused_as_memory_set(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move whose run read `s` stores its value over a row of three
    namespaces under a limit of three, rather than refusing it 422 `label_too_wide` with
    nothing stored, as memory.set of the same text over the source's key refuses it, or
    when the refusal is not counted as that write's is."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=WIDE)
    monkeypatch.setattr(settings, "write_label_max_namespaces", 3)
    before = list(store.versions)
    counted = _outcomes(monkeypatch)
    with pytest.raises(LabelTooWideError) as moved:
        await mv.handle_memory_move(_move(value=REWRITTEN))
    assert store.versions == before
    assert counted == ["rejected"]
    body = MemorySetInput(org=ORG, namespace=NS, agent="a", memory_key=OLD, value=REWRITTEN)
    with pytest.raises(LabelTooWideError) as written:
        await write.handle_memory_set_op(body)
    assert moved.value.to_detail() == written.value.to_detail()
    assert moved.value.to_detail()["namespaces"] == ["r1", "r2", "r3", "s"]
    assert counted == ["rejected", "rejected"]


@pytest.mark.parametrize("pending", ["reads", "rollout"])
async def test_a_moves_value_waits_as_memory_set_while_its_label_cannot_be_computed(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, pending: str
) -> None:
    """Fails when a move that rewrites the value is stored, or refused otherwise than
    memory.set of the same text over its row's key, while the record of its runs' reads
    cannot be read (503 `derivation_pending`) or a live replica does not yet store the
    label set its reads name (503 `rollout_incomplete`), or when the refusal is not
    counted as that write's is."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    if pending == "reads":

        async def unreadable(*_a: Any, **_kw: Any) -> RunReads:
            raise run_reads.RunReadsUnavailable("down")

        monkeypatch.setattr(run_reads, "label_reads", unreadable)
        monkeypatch.setattr(run_reads, "marked_reads", unreadable)
    else:

        async def not_ready() -> bool:
            return False

        monkeypatch.setattr(namespace_labels, "label_writes_ready", not_ready)
    before = list(store.versions)
    counted = _outcomes(monkeypatch)
    with pytest.raises(LoomServerError) as moved:
        await mv.handle_memory_move(_move(value=REWRITTEN))
    assert store.versions == before
    body = MemorySetInput(org=ORG, namespace=NS, agent="a", memory_key=OLD, value=REWRITTEN)
    with pytest.raises(LoomServerError) as written:
        await write.handle_memory_set_op(body)
    reason = {"reads": "derivation_pending", "rollout": "rollout_incomplete"}[pending]
    assert (moved.value.status_code, moved.value.to_detail()["reason"]) == (503, reason)
    assert moved.value.to_detail() == written.value.to_detail()
    assert counted == ["error", "error"]


async def test_a_move_without_a_value_whose_rows_items_cannot_be_read_is_counted_once(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move that keeps its row's text, whose row's label set's items cannot
    be read, is stored without them, or is refused uncounted or counted twice: 503
    `derivation_pending` with nothing stored, counted `error` once, as memory.set counts a
    refusal of its label."""
    await _set("Deploys freeze on Friday.", key=OLD, label=ITEMS)

    async def unreadable(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(labels, "items_of_set", unreadable)
    before = list(store.versions)
    counted = _outcomes(monkeypatch)
    with pytest.raises(LoomServerError) as refused:
        await mv.handle_memory_move(_move())
    assert (refused.value.status_code, refused.value.to_detail()["reason"]) == (
        503,
        "derivation_pending",
    )
    assert store.versions == before
    assert counted == ["error"]


async def test_a_moves_value_that_adds_no_namespace_keeps_its_rows_width(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move whose run read only a namespace its row names is refused
    `label_too_wide` for a row stored while the limit allowed its three namespaces, now
    two: a revision that adds no namespace keeps its row's width, at the new key too."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, WIDE.entries[0])
    await _set("Deploys freeze on Friday.", key=OLD, label=WIDE)
    (source,) = _live(store, OLD).values()
    monkeypatch.setattr(settings, "write_label_max_namespaces", 2)
    await mv.handle_memory_move(_move(value=REWRITTEN))
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    assert {c: dest[SHADOW][c] for c in LABEL_COLUMNS} == {c: source[c] for c in LABEL_COLUMNS}
    assert _changed(source, dest[SHADOW]) == REWRITE_CHANGES


async def test_a_persons_move_with_a_value_kept_for_them_is_refused_and_keeps_its_row(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when a person's move that rewrites a labelled row whose label carries an
    item, into a target whose readers the item's list does not all admit, keeps the text
    for that person and retires the shared row for it. memory.set of that text over the
    row stores the kept version beside the shared row, which every other reader still
    reads; the move would redirect the old key to a row only that person reads, so every
    other reader would lose the fact at both keys. The move is refused 422 with nothing
    stored, counted `rejected` once and in `loom.write.derived_from_mirror` not at all, and
    the row stays live at its key."""
    _signed_in(monkeypatch, MOVER)
    _run_read(monkeypatch)

    async def handle(org: str, subject: str, **_: Any) -> str:
        return subject.lower()

    monkeypatch.setattr(aliases, "canonical_subject", handle)
    await _set("Deploys freeze on Friday.", key=OLD, label=_with_items(LABELLED, ITEM))
    (source,) = _live(store, OLD).values()
    before = list(store.versions)
    recorded.labels.clear()
    counted = _outcomes(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        await mv.handle_memory_move(_move(value=REWRITTEN))
    assert refused.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": labels.RENAMED_READERS_TEXT,
        "reason": "renamed_readers",
    }
    assert store.versions == before
    assert (recorded.labels, recorded.counted, counted) == ([], [], ["rejected"])
    assert _live(store, OLD) == {SHADOW: source}


async def test_a_bots_move_with_a_value_for_one_person_is_refused_and_keeps_its_row(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when a bot reading for one person moves a shared row with a value, and the
    person entry its label carries files the text under that person, in place of the
    shared row the move retires: memory.set stores that row under the person beside the
    shared one, so the move is refused 422 with nothing stored, the row live at its key."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (source,) = _live(store, OLD).values()
    before = list(store.versions)
    recorded.labels.clear()
    counted = _outcomes(monkeypatch)
    with _for_person():
        label = await labels.label_for_write(
            labels.WriteContext.current(ORG, NS, "memory.set"),
            labels.Declared.implicit_empty(),
        )
        with pytest.raises(ValidationError) as refused:
            await mv.handle_memory_move(_move(value=REWRITTEN))
    assert label.person == P1
    assert refused.value.to_detail()["reason"] == labels.RENAMED_READERS
    assert store.versions == before
    assert (recorded.labels, counted) == ([], ["rejected"])
    assert _live(store, OLD) == {SHADOW: source}


async def _value_label(move: MemoryMoveInput) -> LabelSet:
    """The label `move`'s value is settled with over its row (`write.rewritten_label`)."""
    source = await mv._load_source(move)
    return await write.rewritten_label(mv._destination_input(move, source), source)


async def test_a_bots_move_with_a_value_withheld_for_its_writer_is_refused_and_keeps_its_row(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when a bot's move that rewrites a shared row whose label carries more items
    than `write_label_max_items` stores its text, withheld for the bot's writer identity,
    in place of that row: memory.set stores the withheld version beside the shared row,
    which every other reader still reads, while the move retires the row for it. Refused
    422 `renamed_readers` with nothing stored, counted `rejected`; the row stays live."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    await _set("Deploys freeze on Friday.", key=OLD, label=_with_items(LABELLED, ITEM, ITEM_B))
    (source,) = _live(store, OLD).values()
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    move = _move(value=REWRITTEN)
    settled = await _value_label(move)
    kept = [e for e in settled.entries if label_scope.is_kept_entry(e)]
    assert (kept, settled.items) == ([label_scope.kept_entry("bot:sa:helper")], (ITEM, ITEM_B))
    before = list(store.versions)
    recorded.labels.clear()
    counted = _outcomes(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        await mv.handle_memory_move(move)
    assert refused.value.to_detail()["reason"] == labels.RENAMED_READERS
    assert store.versions == before
    assert (recorded.labels, counted) == ([], ["rejected"])
    assert _live(store, OLD) == {SHADOW: source}


async def test_a_bots_move_with_a_value_shared_where_its_row_is_kept_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when a bot's move that rewrites x's kept row, whose label carries an item,
    stores its text in place of x's row: a write with no person is labelled for every
    reader the item's list admits, not kept again, so memory.set of it over x's row
    stores the shared version beside x's, while the move retires x's row for it. Refused
    422 `renamed_readers` with nothing stored, counted `rejected`; x's row stays live."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    await _set("Deploys freeze on Friday.", key=OLD, label=_with_items(KEPT, ITEM), user_id=X)
    (source,) = _live(store, OLD).values()
    move = _move(value=REWRITTEN, user_id=X)
    settled = await _value_label(move)
    kept = [e for e in settled.entries if label_scope.is_kept_entry(e)]
    assert (kept, settled.items) == ([], (ITEM,))
    before = list(store.versions)
    recorded.labels.clear()
    counted = _outcomes(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        await mv.handle_memory_move(move)
    assert refused.value.to_detail()["reason"] == labels.RENAMED_READERS
    assert store.versions == before
    assert (recorded.labels, counted) == ([], ["rejected"])
    assert _live(store, OLD) == {SHADOW: source}


async def test_a_bots_move_with_a_value_for_one_person_of_their_own_row_lands_under_them(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when a bot reading for one person is refused the move of that person's own
    row with a value: the person entry its label carries files the row under the user
    it is already stored under, and keeps it for no one, so the row is read as the one it
    renames by everyone who reads it, and memory.set of the text over its key stores it in
    place of that row. It lands in the shadow under the person, the old key redirected."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    await _set("Deploys freeze on Friday.", key=OLD, label=None, user_id=P1)
    (source,) = _live(store, OLD).values()
    recorded.labels.clear()
    with _for_person():
        out = await mv.handle_memory_move(_move(value=REWRITTEN, user_id=P1))
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    (stored,) = recorded.labels
    (entry,) = stored.entries
    assert (stored.person, label_scope.is_kept_entry(entry)) == (P1, False)
    assert {c: dest[SHADOW][c] for c in LABEL_COLUMNS} == {
        "input_namespaces": [entry],
        "label_set_id": stored.label_set_id,
        "reach_removed": [],
        "derived_from_run": "",
    }
    assert (dest[SHADOW]["memory_id"], dest[SHADOW]["user_id"]) == (out.memory_id, P1)
    relabelled = {"namespace", "input_namespaces", "label_set_id"}
    assert _changed(source, dest[SHADOW]) == REWRITE_CHANGES | relabelled
    # The redirect lives where the row it names does, read by that row's readers alone.
    _redirected_apart(store, source, dest[SHADOW], out.memory_id)


async def test_a_bots_move_with_a_value_for_one_person_of_another_users_row_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bot reading for one person moves another user's row with a value
    and the move is stored, or refused otherwise than memory.set of the same text over
    that row's key: its label's person entry names a person other than the user the row
    is stored under, 422 `person_entry_user`, with nothing stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED, user_id="u2")
    before = list(store.versions)
    body = MemorySetInput(
        org=ORG, namespace=NS, agent="a", user_id="u2", memory_key=OLD, value=REWRITTEN
    )
    with _for_person():
        with pytest.raises(ValidationError) as moved:
            await mv.handle_memory_move(_move(value=REWRITTEN, user_id="u2"))
        assert store.versions == before
        with pytest.raises(ValidationError) as written:
            await write.handle_memory_set_op(body)
    assert moved.value.to_detail()["reason"] == "person_entry_user"
    assert moved.value.to_detail() == written.value.to_detail()


@pytest.mark.parametrize("read", [(READ_S,), ()], ids=["read", "no-read"])
async def test_a_moves_value_receipt_names_the_movers_writer_and_declaration(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, read: tuple[str, ...]
) -> None:
    """Fails when the audit receipt of a move that rewrites the value names no writer of
    its label, or another declaration than the one its label rests on: the text is the
    bot's, labelled from what its runs read, or on an implicit `labels: []` when they
    recorded none."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, *read)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    receipts: list[dict[str, Any]] = []

    async def emit(event_type: str, **kw: Any) -> str:
        receipts.append({"event_type": event_type, **kw})
        return "hash"

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(audit, "emit_strict", emit)
    out = await mv.handle_memory_move(_move(value=REWRITTEN))
    (subject,) = [
        r["subject"]
        for r in receipts
        if r["event_type"] == "memory.set" and r["subject"]["memory_key"] == NEW
    ]
    assert subject["memory_id"] == out.memory_id
    assert {f: subject[f] for f in RECEIPT_LABEL_FIELDS} == {
        "writer_rule": "bot",
        "writer_kind": "service_account",
        "label_checked": True,
        "declaration": "" if read else "implicit",
        "derived_from_run": "",
    }


@pytest.mark.parametrize("read", ["namespace", "item", "none"])
async def test_a_kind_rows_move_with_a_value_stays_in_its_namespace_or_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, read: str
) -> None:
    """Fails when a decision of the namespace itself, moved with a value its bot drew from
    what its runs read, is stored in the derived shadow, apart from the record a decision
    keeps beside its row in the namespace: refused 422 `label_too_wide`, cause `record`,
    naming the label's namespaces, or for text drawn from a restricted document alone
    naming none; nothing is stored, and the refusal is counted `rejected` once. With
    nothing read, the decision moves within its namespace."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, *((READ_S,) if read == "namespace" else ()))
    if read == "item":
        # The bot's run read the restricted document `ITEM`, which attributes its text.
        entry = ItemEntry(ITEM, "", "", "", datetime(2031, 5, 2), "tok:jti-b::")

        async def drawn(ctx: labels.WriteContext, *_: Any) -> ItemEvidence:
            return ItemEvidence(entries=(entry,), recorded=True)

        monkeypatch.setattr(labels, "item_evidence", drawn)
    await _set("Deploys freeze on Friday.", key=OLD, label=None, memory_type="decision")
    (source,) = _live(store, OLD).values()
    before = list(store.versions)
    if read == "none":
        await mv.handle_memory_move(_move(value=REWRITTEN))
        dest = _live(store, NEW)
        assert list(dest) == [NS]
        assert dest[NS]["memory_type"] == "decision"
        assert _changed(source, dest[NS]) == REWRITE_CHANGES
        return
    counted = _outcomes(monkeypatch)
    with pytest.raises(LabelTooWideError) as refused:
        await mv.handle_memory_move(_move(value=REWRITTEN))
    assert store.versions == before
    assert counted == ["rejected"]
    names = ("s",) if read == "namespace" else ()
    text = write.KIND_ROW_LABEL_TEXT if names else write.KIND_ROW_ITEMS_TEXT
    expected = labels.not_carried(text, names, cause="record").to_detail()
    assert refused.value.to_detail() == expected
    # Refused before its item set is stored: no outcome of it is counted.
    assert recorded.counted == []


# Kind rows: a decision, another kind's type, and a row of no kind's type tagged a decision.
KINDS = [("decision", ()), ("requirement", ()), ("semantic", ("decision",))]


@pytest.mark.parametrize("value", [None, REWRITTEN], ids=["no-value", "value"])
@pytest.mark.parametrize("served", [LABELLED, ITEMS_ONLY], ids=["labelled", "items-only"])
@pytest.mark.parametrize(("kind", "tags"), KINDS, ids=["decision", "requirement", "tagged"])
async def test_a_decision_moved_over_a_labelled_version_is_refused_as_a_kind_row_apart(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    served: LabelSet,
    value: str | None,
    kind: str,
    tags: tuple[str, ...],
) -> None:
    """Fails when a decision of the namespace, a requirement, or a row tagged a decision,
    moved with or without a value onto a key whose version the caller is served is
    labelled, or apart only by restricted items, lands in the derived shadow apart from
    its record: memory.set joins that version's label into the new row's and refuses the
    final label, 422 `label_too_wide`, cause `record`, naming its namespaces, none for
    items alone; nothing is stored, and the refusal is counted `rejected` once."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    await _set("Freezes start at noon.", key=NEW, label=served)
    await _set("Deploys freeze on Friday.", key=OLD, label=None, memory_type=kind, tags=tags)
    counted = _outcomes(monkeypatch)
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await mv.handle_memory_move(_move(value=value))
    assert store.versions == before
    assert counted == ["rejected"]
    text = write.KIND_ROW_LABEL_TEXT if served.names else write.KIND_ROW_ITEMS_TEXT
    expected = labels.not_carried(text, served.names, cause="record").to_detail()
    assert refused.value.to_detail() == expected


@pytest.mark.parametrize("value", [None, REWRITTEN], ids=["no-value", "value"])
@pytest.mark.parametrize("label", [LABELLED, ITEMS_ONLY], ids=["labelled", "items-only"])
async def test_a_kind_row_already_in_the_shadow_is_refused_when_moved(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, label: LabelSet, value: str | None
) -> None:
    """Fails when a decision an older build stored in the derived shadow, labelled or
    apart only by restricted items, is moved, with or without a value, and stays there,
    apart from the record a decision keeps in its namespace: its label, carried or joined,
    is stored apart, so the move is refused 422 `label_too_wide`, cause `record`, naming
    its namespaces, none for items alone, nothing stored, counted `rejected` once."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    await _set("Deploys freeze on Friday.", key=OLD, label=label)
    (source,) = _live(store, OLD).values()
    source["memory_type"] = "decision"
    counted = _outcomes(monkeypatch)
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await mv.handle_memory_move(_move(value=value))
    assert store.versions == before
    assert counted == ["rejected"]
    text = write.KIND_ROW_LABEL_TEXT if label.names else write.KIND_ROW_ITEMS_TEXT
    expected = labels.not_carried(text, label.names, cause="record").to_detail()
    assert refused.value.to_detail() == expected
    assert _live(store, OLD) == {SHADOW: source}


@pytest.mark.parametrize("keep_redirect", [True, False], ids=["redirect", "no-redirect"])
async def test_a_retype_away_from_a_decision_is_refused_while_its_redirect_would_be_apart(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, keep_redirect: bool
) -> None:
    """Fails when a decision moved as a semantic row with a value after a read of `s`
    stores its redirect, a version of the decision with its type and tags, in the derived
    shadow beside the new row, apart from its record: the move is refused 422
    `label_too_wide`, cause `record`, nothing stored, counted `rejected` once. Without a
    redirect the decision is deleted as `keep_redirect: false` deletes it, its record
    retired at its tombstone's version, and the new row, no kind's, lands in the shadow."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=None, memory_type="decision")
    move = _move(value=REWRITTEN, memory_type="semantic", keep_redirect=keep_redirect)
    if not keep_redirect:
        records: list[tuple[Any, ...]] = []

        async def retire_records(
            org: str, namespace: str, keys: list[str], *, schema: str, version: int, **_: Any
        ) -> None:
            records.append((org, namespace, keys, schema, version))

        monkeypatch.setattr(mr, "tombstone_kind_records", retire_records)
        out = await mv.handle_memory_move(move)
        assert out.redirected is False
        dest = _live(store, NEW)
        assert list(dest) == [SHADOW]
        assert dest[SHADOW]["memory_type"] == "semantic"
        assert _live(store, OLD) == {}
        (gone,) = [r for r in store.final().values() if r["memory_key"] == OLD]
        assert gone["tombstoned_at"] is not None
        schema = handlers.KINDS["decision"].schema
        assert records == [(ORG, NS, [OLD], schema, gone["version"])]
        return
    counted = _outcomes(monkeypatch)
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await mv.handle_memory_move(move)
    assert store.versions == before
    assert counted == ["rejected"]
    expected = labels.not_carried(write.KIND_ROW_LABEL_TEXT, ("s",), cause="record")
    assert refused.value.to_detail() == expected.to_detail()


async def test_a_row_tagged_a_decision_moved_without_its_tag_keeping_its_redirect_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a semantic row tagged `decision`, moved with `tags` that drop the tag and
    a value after a read of `s`, stores its redirect, a version of the row with its tags,
    in the derived shadow beside the new row: the redirect is a decision's row stored
    apart, so the move is refused 422 `label_too_wide`, cause `record`, nothing stored,
    counted `rejected` once."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=None, tags=("decision",))
    counted = _outcomes(monkeypatch)
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await mv.handle_memory_move(_move(value=REWRITTEN, tags=[]))
    assert store.versions == before
    assert counted == ["rejected"]
    expected = labels.not_carried(write.KIND_ROW_LABEL_TEXT, ("s",), cause="record")
    assert refused.value.to_detail() == expected.to_detail()


async def test_a_retype_to_a_decision_is_refused_where_its_label_is_stored_apart(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a semantic row moved as a decision with a value after a read of `s`
    lands in the derived shadow, a decision apart from its record: refused 422
    `label_too_wide`, cause `record`, nothing stored, counted `rejected` once."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    counted = _outcomes(monkeypatch)
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await mv.handle_memory_move(_move(value=REWRITTEN, memory_type="decision"))
    assert store.versions == before
    assert counted == ["rejected"]
    expected = labels.not_carried(write.KIND_ROW_LABEL_TEXT, ("s",), cause="record")
    assert refused.value.to_detail() == expected.to_detail()


@pytest.mark.parametrize("narrowed_by", ["value", "new-key"])
async def test_a_kind_rows_move_beside_a_kept_version_is_refused_as_a_kind_row_apart(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, narrowed_by: str
) -> None:
    """Fails when a decision's move, whose label a value read after `s` or the new key's
    version narrows, is refused for x's kept version of the old key, which the caller
    does not read (422 `row_key_held`, or 423 for a `no_delete` row): the move would store
    a decision apart, refused 422 `label_too_wide`, cause `record`, whatever the old key
    holds, nothing stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, *((READ_S,) if narrowed_by == "value" else ()))
    if narrowed_by == "new-key":
        await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS)
    await _set("Deploys freeze on Friday.", key=OLD, label=None, memory_type="decision")
    (source,) = _live(store, OLD).values()
    if narrowed_by == "new-key":
        source = _lock_no_delete(store, source)
    kept = _kept_beside(store, source)
    _reads(monkeypatch, *((ITEMS.label_set_id,) if narrowed_by == "new-key" else ()))
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await mv.handle_memory_move(_move(value=REWRITTEN if narrowed_by == "value" else None))
    assert store.versions == before
    detail = refused.value.to_detail()
    names = ["s"] if narrowed_by == "value" else list(ITEMS.names)
    assert (detail["cause"], detail["limit"], detail["namespaces"]) == ("record", 0, names)
    assert _live(store, OLD) == {NS: source, SHADOW: kept}


# What a held move's refusal says to do: write from a call that reads none of the label
# when only what the call read stores the row apart, and move the row to another key when
# the moved row's own label does, which the move keeps whatever the call reads.
HELD_REMEDY = (
    "Nothing was written. Write the key from a call that reads none of the label and is "
    "served no labelled version of the key."
)
HELD_MOVE_REMEDY = (
    "Nothing was written. The moved row is stored under a label of its own, which a move "
    "keeps whatever the call reads, so move the row to another key."
)
ELSEWHERE = "deploy/elsewhere"
# What a restatement changes of the row it reinforces.
RESTATED_CHANGES = {
    "version",
    "updated_at",
    "reinforcement_count",
    "last_reinforced_at",
    "mentioned_at",
}


@pytest.mark.parametrize("apart_by", ["read", "source"])
async def test_a_moves_value_restating_a_held_decision_apart_is_refused_as_a_kind_row(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, apart_by: str
) -> None:
    """A person stands behind a decision of the namespace at the new key. A move of a
    semantic row whose value restates it keeps the held head's type (`write._as_held`),
    after the write was judged by its own: it is judged again (`write._judge_kind_again`)
    and refused 422 `label_too_wide`, cause `record`, with nothing stored. Where only what
    the call read (`s`) stores it apart, the refusal says to write from a call that reads
    none of the label, and such a move restates the decision at the new key and leaves a
    redirect at the old one. Where the source's own label (`r1`) does, which the move
    keeps from a call that reads nothing, it says to move the row to another key, and the
    move there stores the row in the shadow under its label. Fails when the decision is
    stored in the shadow, apart from its record in the namespace, or when the text gives a
    remedy that is refused again."""
    from server.memory.store import protection_gate

    value = "we chose the queue"
    _signed_in(monkeypatch, BOT)
    await _set(value, key=NEW, label=None, memory_type="decision")
    source_label = LABELLED if apart_by == "source" else None
    await _set("Deploys freeze on Friday.", key=OLD, label=source_label)
    live = {key: _live(store, key) for key in (OLD, NEW)}
    ((name, source),) = live[OLD].items()
    (held,) = live[NEW].values()
    _run_read(monkeypatch, *((READ_S,) if apart_by == "read" else ()))
    monkeypatch.setattr(protection_gate, "holds", lambda head: head.memory_key == NEW)
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await mv.handle_memory_move(_move(value=value))
    detail = refused.value.to_detail()
    names = ["s"] if apart_by == "read" else ["r1"]
    assert (detail["cause"], detail["limit"], detail["namespaces"]) == ("record", 0, names)
    remedy = HELD_REMEDY if apart_by == "read" else HELD_MOVE_REMEDY
    assert detail["message"].endswith(remedy)
    assert store.versions == before
    assert {key: _live(store, key) for key in (OLD, NEW)} == live
    # The way out the text gives.
    if apart_by == "read":
        _run_read(monkeypatch)
        out = await mv.handle_memory_move(_move(value=value))
        (dest,) = _live(store, NEW).values()
        assert (dest["namespace"], dest["memory_id"]) == (NS, out.memory_id)
        assert dest["version"] > held["version"]
        assert dest["reinforcement_count"] == 2
        assert _changed(held, dest) == RESTATED_CHANGES
    else:
        out = await mv.handle_memory_move(
            MemoryMoveInput(
                org=ORG, namespace=NS, agent="a", from_key=OLD, to_key=ELSEWHERE, value=value
            )
        )
        (dest,) = _live(store, ELSEWHERE).values()
        assert (dest["namespace"], dest["memory_id"]) == (SHADOW, out.memory_id)
        assert _changed(source, dest) == REWRITE_CHANGES
        assert _live(store, NEW) == live[NEW]
    redirect = _live(store, OLD)[name]
    assert (redirect["status"], redirect["duplicate_of"]) == ("duplicate", out.memory_id)


async def test_under_postgres_a_moves_value_for_one_person_is_refused_before_its_commit(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, pg_heads: PgHeads, recorded: Recorded
) -> None:
    """Fails when, under the Postgres authority, a bot's move that files its value under
    the one person it reads for reaches the authority's commit, or stores a label set or
    item set: the move is refused 422 as it is under ClickHouse, before anything is
    written, and the row stays live at its key."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    source_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    pg_heads.heads.append(_head(store, source_id))
    (source,) = _live(store, OLD).values()
    before = list(store.versions)
    recorded.labels.clear()
    committed: list[Any] = []

    async def commit(w: Any, rows: Any, *_a: Any, **_kw: Any) -> Any:
        committed.append(rows)
        raise AssertionError("committed")

    monkeypatch.setattr(set_commit, "commit_set_rows", commit)
    _postgres(monkeypatch)
    with _for_person(), pytest.raises(ValidationError) as refused:
        await mv.handle_memory_move(_move(value=REWRITTEN))
    assert refused.value.to_detail()["reason"] == labels.RENAMED_READERS
    assert (committed, recorded.labels, recorded.item_sets) == ([], [], [])
    assert store.versions == before
    assert _live(store, OLD) == {SHADOW: source}


async def test_a_moves_marker_reads_no_lineage_of_a_deleted_other_version(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the move of x's shared row marks the destination for a move marker on
    x's kept version beside it, which x deleted: that version was deleted as itself, not by
    the write that stored the shared row (`SUPERSEDED_TRACE`), so its versions are
    its own lineage, whatever memory id the two hold."""
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    shared = await _set("Deploys freeze on Friday.", key=OLD, label=None, user_id=X)
    earlier = move_trace("", "m-0", "deploy/older")
    kept = await _set(
        "Deploys freeze on Friday at noon.", key=OLD, label=KEPT, user_id=X, trace=earlier
    )
    assert kept == shared
    forget = MemoryDeleteInput(org=ORG, namespace=NS, agent="a", user_id=X, memory_key=OLD)
    assert (await handlers.handle_memory_delete(forget)).tombstoned
    heads = {r["namespace"]: r for r in store.final().values() if r["memory_key"] == OLD}
    assert heads[SHADOW]["tombstoned_at"] is not None
    assert heads[SHADOW]["source_trace"] != SUPERSEDED_TRACE
    assert heads[NS]["tombstoned_at"] is None
    _chain_reads(monkeypatch, store, [])
    out = await mv.handle_memory_move(_move(user_id=X))
    dest = _live(store, NEW)[NS]
    assert str(dest["memory_id"]) == out.memory_id
    assert moved_from(dest["source_trace"]) is None


@pytest.mark.parametrize("order", ["target-first", "shadow-first"])
async def test_under_postgres_each_names_head_of_one_identity_keeps_the_edges(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, pg_heads: PgHeads, order: str
) -> None:
    """Fails when, under the Postgres authority, the heads of the old key are read by
    identity across both names: x's kept version and the shared one beside it hold one
    identity, so one head stands for both. x's shared head, committed and not in the
    history yet, rests on the edges while x's kept version, in the history, has ended."""
    source_id = await _set("Deploys freeze on Friday.", key=OLD, label=None, user_id="u")
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    shared = await _set("Freezes skip weekends.", key=OLD, label=None, user_id=X)
    await _set("Freezes skip weekends and holidays.", key=OLD, label=KEPT, user_id=X)
    xs = {r["namespace"]: r for r in store.final().values() if r["user_id"] == X}
    xs[SHADOW]["valid_to"] = datetime.now(UTC) - timedelta(hours=1)
    heads = [_head(store, shared, NS), _head(store, shared, SHADOW)]
    pg_heads.heads.extend(heads if order == "target-first" else heads[::-1])
    source = await store.get_by_id(source_id, org=ORG, namespace=NS)
    assert source is not None
    # The history lacks x's shared version: its write has not been published yet.
    lagging = (X, NS)
    history = _ladder(store, keep=lambda r: (r["user_id"], r["namespace"]) != lagging)
    monkeypatch.setattr(upstream_reads, "ladder_versions", history)
    _postgres(monkeypatch)
    assert await mv._old_key_held(source, NS, datetime.now(UTC), mv._OwnRows(source, None))


def _head(store: MemoryStore, memory_id: str, namespace: str = "") -> dict[str, Any]:
    """The Postgres head of a row, under `namespace` when given (a kept version and the
    shared one beside it can hold one memory id), as `pg_memory.head_versions_at_keys`
    reads it."""
    r = next(
        r
        for r in store.final().values()
        if str(r["memory_id"]) == memory_id and namespace in ("", r["namespace"])
    )
    columns = ("namespace", "agent", "user_id", "session_id", "memory_key", "version")
    return {
        **{c: r[c] for c in (*columns, *LABEL_COLUMNS)},
        "memory_id": memory_id,
    }


@dataclasses.dataclass
class PgHeads:
    """The heads `pg_memory.head_versions_at_keys` reads under the Postgres authority, by
    the names of the label it is passed, and each label it was passed."""

    heads: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    labels: list[label_scope.LabelScope] = dataclasses.field(default_factory=list)


@pytest.fixture
def pg_heads(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> PgHeads:
    out = PgHeads()

    async def head_versions_at_keys(
        org: str, namespace: str, memory_keys: Any, *, scope: Any, label: label_scope.LabelScope
    ) -> list[dict[str, Any]]:
        out.labels.append(label)
        names = set(label_scope.read_names(label))
        return [h for h in out.heads if h["memory_key"] in memory_keys and h["namespace"] in names]

    monkeypatch.setattr(pg_memory, "head_versions_at_keys", head_versions_at_keys)
    return out


def _postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reads that follow run under the Postgres authority; the rows were written."""
    monkeypatch.setattr(pg, "enabled", lambda: True)


def _key_id(head: dict[str, Any]) -> tuple[str, str, str, str]:
    return (head["agent"], head["user_id"], head["session_id"], head["memory_key"])


async def test_postgres_heads_read_by_the_plain_filter_hide_none(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, pg_heads: PgHeads
) -> None:
    """Fails when `pg_head_versions` judges the heads by the request's label scope though
    a write passes the plain filter of both names: a head under a label set the caller
    does not read would read as hidden, so a move would remove the edges it rests on. With
    no label passed, the request's scope still hides it."""
    seen = _head(store, await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED))
    hidden = _head(store, await _set("Freezes skip weekends.", key=OLD, label=HIDDEN, agent="d"))
    pg_heads.heads.extend([seen, hidden])
    _postgres(monkeypatch)
    every = label_scope.every_row(NS, SHADOW)
    heads, hid = await upstream_reads.pg_head_versions(
        ORG, NS, [OLD], scope=WHOLE_NAMESPACE, label=every
    )
    # The heads are kept by name and identity, so a lag of either name's head shows.
    assert (heads, hid) == (
        {
            (seen["namespace"], _key_id(seen)): (seen["memory_id"], seen["version"]),
            (hidden["namespace"], _key_id(hidden)): (hidden["memory_id"], hidden["version"]),
        },
        set(),
    )
    heads, hid = await upstream_reads.pg_head_versions(ORG, NS, [OLD], scope=WHOLE_NAMESPACE)
    assert (heads, hid) == (
        {(seen["namespace"], _key_id(seen)): (seen["memory_id"], seen["version"])},
        {(hidden["namespace"], _key_id(hidden))},
    )
    assert pg_heads.labels[0] == every


@pytest.mark.parametrize("hidden_at_old", [False, True], ids=["alone", "hidden-head"])
async def test_under_postgres_a_hidden_head_the_history_lacks_keeps_the_old_keys_edges(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, pg_heads: PgHeads, hidden_at_old: bool
) -> None:
    """Fails when, under the Postgres authority, the old key's edges are judged free while
    another writer's head there, under a label set the caller does not read, has not
    reached the history yet: it is live, and rests on them. The source's own head keeps
    nothing."""
    source_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    pg_heads.heads.append(_head(store, source_id))
    if hidden_at_old:
        hidden = await _set("Freezes skip weekends.", key=OLD, label=HIDDEN, agent="d")
        pg_heads.heads.append(_head(store, hidden))
    source = await store.get_by_id(source_id, org=ORG, namespace=NS)
    assert source is not None

    async def no_history(*_a: Any, **_kw: Any) -> tuple[dict[str, list[Version]], set[Any]]:
        return {OLD: []}, set()

    monkeypatch.setattr(upstream_reads, "ladder_versions", no_history)
    _postgres(monkeypatch)
    held = await mv._old_key_held(source, NS, datetime.now(UTC), mv._OwnRows(source, None))
    assert held is hidden_at_old
    assert pg_heads.labels == [label_scope.every_row(NS), label_scope.every_row(SHADOW)]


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
