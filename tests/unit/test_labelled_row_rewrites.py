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

A revision that sends content (memory.update, memory.update_by_id, memory.amend's
correction) and a move that overrides the value, tags or entities store the writer's
label joined with the row's, refused where memory.set refuses it or where it would change
who reads the row. A revision of a row of the target whose label only the shadow carries
is memory.set's write of the text by memory.update and memory.update_by_id, with the
statements, rows, receipt and keyed resend of memory.set's and the revision's answer and
field meanings, and is refused by memory.amend. A move's dry run answers the refusal its
move would give, with nothing stored or counted, and a version at the new key the caller
does not read answers as none.

The rows live in the in-process loom.memory (`tests.unit.memory_store`), read back after
each call, under a label scope that serves every label set of the shadow named here but
`HIDDEN`'s."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import aliases, namespace_labels, reach
from server.auth import context as auth_context
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.core import diagnostics, idempotency, label_scope, naming, pg, request_work
from server.core.datetimes import as_aware_utc
from server.core.errors import (
    DerivationPendingError,
    LabelTooWideError,
    LoomServerError,
    MemoryMovedError,
    NotFoundError,
    PerItemLabelOverLimitError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.core.label_scope import ItemRef, TargetGrants
from server.core.per_item_scope import Rows
from server.identity.app import readers
from server.identity.app import request_scope as request_scope_mod
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory import store as mr
from server.memory.api.models_change_requests import ChangeRequestDecideInput
from server.memory.api.models_crud import (
    MemoryAmendInput,
    MemoryApplyEverywhereInput,
    MemoryDeleteInput,
    MemoryGetInput,
    MemoryGetOutput,
    MemorySetInput,
    MemoryUpdateByIdInput,
    MemoryUpdateInput,
)
from server.memory.api.models_move import CarriedEdge, MemoryMoveInput
from server.memory.api.models_temporal import MemoryHistoryInput
from server.memory.app import (
    after_write,
    change_requests,
    conflicts,
    curation,
    decision_extract,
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
from server.memory.app import amend as amend_mod
from server.memory.app import apply_everywhere as apply_mod
from server.memory.app import move as mv
from server.memory.app import update as update_mod
from server.memory.app.key_supersession import same_key_victims
from server.memory.domain import change_requests as change_domain
from server.memory.domain.conflicts import ConflictResult
from server.memory.domain.delete_marks import move_trace, moved_from
from server.memory.domain.entity_sentinels import NONE_SENTINEL
from server.memory.domain.labels import (
    SUPERSEDED_TRACE,
    ItemEntry,
    ItemEvidence,
    LabelSet,
    principal_of,
)
from server.memory.domain.run_reads import BeginRow, RunReads
from server.memory.domain.upstream import Edge, SameClaims, Version, changes, rows_at
from server.memory.store import change_requests as change_store
from server.memory.store import (
    graph_projections,
    history,
    key_write_lock,
    lifecycle,
    operator_edges,
    pg_memory,
    upstream_reads,
)
from server.memory.store import reads as memory_reads
from server.memory.store import webhooks as webhook_store
from server.memory.store.history import HistoryVersion
from server.memory.store.pg_memory import ContendedBeforeCommitError
from server.memory.store.rows import identity_key, version_time
from server.observability import audit, invocation, metrics, run_context
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates
from tests.unit.claims_fake import memory_claims
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.memory_store import MemoryStore, read_both_names, wire_memory_store

ORG, NS, SHADOW = "acme", "c", "c~derived"
OLD, NEW, UP = "deploy/old", "deploy/new", "assumption/freeze"
# A person, by the login handle a row kept for them is stored under.
X = "x"
# A removal entry at the incarnation the store answers for `hr` (none read: 0), so the
# write's fence finds it current (`labels._fenced`).
DECLASSIFIED = ("hr#0:declassified",)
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

    async def keyed(input: Any, _ch: Any) -> list[dict[str, Any]]:
        # A key's live rows under the target and the shadow rows the request may read, as
        # memory.update and memory.amend list them under the label condition.
        held = await label_scope.scope(input.org, [input.namespace])
        rows = [
            r
            for name in naming.key_names(input.namespace)
            for r in await store.live_rows_for_key(
                input.model_copy(update={"namespace": name}), _ch
            )
            if label_scope.admits(r, held)
        ]
        return sorted(rows, key=lambda r: -int(r["version"]))

    monkeypatch.setattr(labels, "items_of_set", items_of_set)
    monkeypatch.setattr(label_scope, "_loader", loader)
    read_both_names(monkeypatch, store)
    monkeypatch.setattr(labels, "per_item_ready", ready)
    monkeypatch.setattr(labels, "item_set_for", item_set)
    monkeypatch.setattr(namespace_labels, "label_person_writes", no)
    monkeypatch.setattr(namespace_labels, "items_admitted", admitted)
    monkeypatch.setattr(aliases, "account_handle", unnamed)
    monkeypatch.setattr(readers, "people_reading", unnamed)
    monkeypatch.setattr(update_mod, "live_rows_for_key", keyed)
    monkeypatch.setattr(amend_mod, "live_rows_for_key", keyed)
    monkeypatch.setattr(amend_mod, "get_client", update_mod.get_client)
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
    ) -> upstream_reads.Ladder:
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
        return upstream_reads.Ladder(versions, cut, {})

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

    async def pg_head_versions(*_a: Any, label: Any, **_kw: Any) -> upstream_reads.PgHeads:
        heads.append(label)
        return upstream_reads.PgHeads({}, set(), {})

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


def _run_read(
    monkeypatch: pytest.MonkeyPatch,
    *entries: str,
    items: tuple[ItemRef, ...] = (),
    reader: str = "",
) -> list[str]:
    """The writer's runs read rows whose labels name `entries`, and the mirrored documents
    `items` as `reader` (a person, '' for a bot), as their records hold them, and nothing
    more: no grant or default label that removes an entry. Each record key a write's label
    reads goes on the list returned."""
    asked: list[str] = []

    async def reads(org: str, key: str, **_: Any) -> RunReads:
        asked.append(key)
        held = frozenset(entries)
        read = tuple(ItemEntry(i, reader, "", "", datetime.now(UTC), key) for i in items)
        recorded = bool(held or read)
        return RunReads(key, None, held, frozenset({""}), (key,), recorded, False, False, read)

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


def _person_reads_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """`P1` reads `NS`, so a bot reading for them reaches its rows by id
    (`authz.audience_withholds`)."""

    async def audience_namespaces(_org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({NS}) if audience == reach.Audience("user", P1) else frozenset()

    monkeypatch.setattr(reach, "audience_namespaces", audience_namespaces)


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


async def test_a_moves_dry_run_over_a_kept_version_beside_its_row_is_refused_as_its_move_is(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the dry run of a move whose redirect would land beside x's kept version
    of the old key previews a move the move itself refuses: it answers the move's 422
    `row_key_held`, with nothing stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    _kept_beside(store, source)
    _reads(monkeypatch)
    before = list(store.versions)
    with pytest.raises(ValidationError) as previewed:
        await mv.handle_memory_move(_move(value=REWRITTEN, dry_run=True))
    assert store.versions == before
    with pytest.raises(ValidationError) as moved:
        await mv.handle_memory_move(_move(value=REWRITTEN))
    assert previewed.value.to_detail() == moved.value.to_detail()


async def test_a_revision_by_id_over_a_kept_version_beside_its_row_is_refused_as_memory_set_is(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.set's write of a revision by id of a shared row drawn from another
    namespace is stored while x's kept version of the key is in the shadow under the row's
    identity, where the version would land: memory.set of that text at the key is refused
    422 `row_key_held` for a request that does not read the kept version, and so is the
    revision, with nothing stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    kept = _kept_beside(store, source)
    _reads(monkeypatch)
    before = list(store.versions)
    with pytest.raises(ValidationError) as revised:
        await _revise("memory.update_by_id", memory_id, value=REWRITTEN)
    assert store.versions == before
    body = MemorySetInput(org=ORG, namespace=NS, agent="a", memory_key=OLD, value=REWRITTEN)
    with pytest.raises(ValidationError) as written:
        await write.handle_memory_set_op(body)
    assert revised.value.to_detail()["reason"] == "row_key_held"
    assert revised.value.to_detail() == written.value.to_detail()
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


async def test_a_no_delete_rows_dry_run_onto_a_narrower_version_beside_a_kept_one_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the dry run of the move above previews a move its move refuses: the
    redirect check its dry run runs finds that the move may delete the row, so the dry run
    answers the move's 423 `LOCKED`, with nothing stored."""
    await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS)
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (source,) = _live(store, OLD).values()
    _lock_no_delete(store, source)
    _kept_beside(store, source)
    _reads(monkeypatch, ITEMS.label_set_id)
    before = list(store.versions)
    with pytest.raises(HTTPException) as previewed:
        await mv.handle_memory_move(_move(dry_run=True))
    assert previewed.value.status_code == 423
    assert store.versions == before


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
    versions, _, _ = await _ladder(store)(ORG, NS, [OLD, NEW], label=label)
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
    versions, _, _ = await _ladder(store)(ORG, NS, [OLD, NEW], label=label)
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


@pytest.mark.parametrize("dry_run", [False, True], ids=["move", "dry-run"])
@pytest.mark.parametrize("read", ["namespace", "item", "none"])
async def test_a_kind_rows_move_with_a_value_stays_in_its_namespace_or_is_refused(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
    read: str,
    dry_run: bool,
) -> None:
    """Fails when a decision of the namespace itself, moved with a value its bot drew from
    what its runs read, is stored in the derived shadow, apart from the record a decision
    keeps beside its row in the namespace: refused 422 `label_too_wide`, cause `record`,
    naming the label's namespaces, or for text drawn from a restricted document alone
    naming none; nothing is stored, and the refusal is counted `rejected` once. With
    nothing read, the decision moves within its namespace. A dry run answers the same
    refusal and counts none of it."""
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
    if read == "none" and dry_run:
        assert (await mv.handle_memory_move(_move(value=REWRITTEN, dry_run=True))).dry_run
        assert store.versions == before
        return
    if read == "none":
        await mv.handle_memory_move(_move(value=REWRITTEN))
        dest = _live(store, NEW)
        assert list(dest) == [NS]
        assert dest[NS]["memory_type"] == "decision"
        assert _changed(source, dest[NS]) == REWRITE_CHANGES
        return
    counted = _outcomes(monkeypatch)
    with pytest.raises(LabelTooWideError) as refused:
        await mv.handle_memory_move(_move(value=REWRITTEN, dry_run=dry_run))
    assert store.versions == before
    assert counted == ([] if dry_run else ["rejected"])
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
async def test_a_decision_moved_over_the_callers_own_row_of_items_read_on_its_own_rows_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    """The review queue renders no own-row term over the decision rows
    (`review_queue.queue_keys`), since no decision is stored under a set the reader reads
    on its own rows alone. The caller wrote a row in the derived shadow under a set of
    items it reads on its own rows alone (`LabelScope.own_only`), and moves an unlabelled
    decision onto that row's key, with or without a value: memory.set joins the version
    it is served, its own, into the decision's label, which its items store apart, and
    the move marks the decision a kind's row (`move._renamed`), so the write refuses it
    422 `label_too_wide`, cause `record`, naming no namespace, nothing stored, counted
    `rejected` once. Fails when the decision lands in the shadow under that set."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    await _set("Freezes start at noon.", key=NEW, label=ITEMS_ONLY)
    (mine,) = _live(store, NEW).values()
    await _set("Deploys freeze on Friday.", key=OLD, label=None, memory_type="decision")
    own = {SHADOW: frozenset({ITEMS_ONLY.label_set_id})}
    assert (mine["namespace"], mine["label_set_id"]) == (SHADOW, ITEMS_ONLY.label_set_id)

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        request_work.note_admitted({}, {})
        return label_scope.LabelScope(
            targets=targets, own_only=own, own_actor=mine["actor"], loaded=own
        )

    monkeypatch.setattr(label_scope, "_loader", loader)
    counted = _outcomes(monkeypatch)
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await mv.handle_memory_move(_move(value=value))
    assert store.versions == before
    assert counted == ["rejected"]
    expected = labels.not_carried(write.KIND_ROW_ITEMS_TEXT, (), cause="record").to_detail()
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


async def test_a_move_stored_apart_over_a_decision_at_the_new_key_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision of the namespace holds the new key. A move of a semantic row with a value
    written after a read of `s` would store its row in the shadow and supersede the
    decision (`labels.retires_kind_row`), so it is refused 422 `label_too_wide`, cause
    `record`, naming `s`, with nothing stored. Fails when the row lands in the shadow under
    `s` and the decision is tombstoned, apart from its record in the namespace."""
    await _set("we chose the queue", key=NEW, label=None, memory_type="decision")
    await _set("Deploys freeze on Friday.", key=OLD, label=None)
    live = {key: _live(store, key) for key in (OLD, NEW)}
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await mv.handle_memory_move(_move(value=REWRITTEN))
    detail = refused.value.to_detail()
    assert (detail["cause"], detail["limit"], detail["namespaces"]) == ("record", 0, ["s"])
    assert store.versions == before
    assert {key: _live(store, key) for key in (OLD, NEW)} == live


# What a move's refusal over a kind's row of the namespace says to do: write from a call
# that reads none of the label when only what the call read stores the row apart, and
# move the row to another key when the moved row's own label does, which the move keeps
# whatever the call reads.
KEY_REMEDY = (
    "Nothing was written. Write the key from a call that reads none of it and is served no "
    "labelled version of the key, or save the content with memory.set under a type of no "
    "kind and without the `decision` tag, at a key that holds no such row."
)
MOVE_OVER_REMEDY = (
    "Nothing was written. The row you move is stored apart under its own label, which a "
    "move keeps whatever the call reads, so move it to another key, one that holds no such "
    "row."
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
    semantic row whose value restates it would store its row in the shadow and supersede
    the decision (`labels.retires_kind_row`): refused 422 `label_too_wide`, cause
    `record`, with nothing stored, before the guards that keep the held head's type. Where
    only what the call read (`s`) stores it apart, the refusal says to write from a call
    that reads none of the label, and such a move restates the decision at the new key and
    leaves a redirect at the old one. Where the source's own label (`r1`) does, which the
    move keeps from a call that reads nothing, it says to move the row to another key that
    holds no such row (`write._KIND_ROW_MOVE_OVER`), and the move there stores the row in
    the shadow under its label. Fails when the decision is stored in the shadow, apart
    from its record in the namespace, or when the text gives a remedy that is refused
    again."""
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
    remedy = KEY_REMEDY if apart_by == "read" else MOVE_OVER_REMEDY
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


@pytest.mark.parametrize("held", [True, False], ids=["read", "hidden"])
async def test_a_fact_stored_apart_over_a_kind_row_is_judged_only_where_its_caller_reads_it(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """A decision of the namespace carries the removal of a namespace granted to the
    public. A caller who holds that removal reads the decision, so a fact written over its
    key under a label stored apart is refused 422 `label_too_wide`, cause `record`, with
    nothing stored. A caller who does not hold it is not served the decision: the decision
    is not judged, so the answer says nothing of it, and the fact is stored in the shadow
    and supersedes it, as a write supersedes any version under the other name. Fails when
    the hidden decision refuses the write, or the read one does not."""
    await _set("we chose the queue", key=OLD, label=REMOVED_PUBLIC, memory_type="decision")
    (decision,) = _live(store, OLD).values()
    assert (decision["namespace"], decision["reach_removed"]) == (NS, [PUBLIC_REMOVED])
    _reads(monkeypatch, lapsed=() if held else (PUBLIC_REMOVED,))
    before = list(store.versions)
    if held:
        with pytest.raises(LabelTooWideError) as refused:
            await _set("we chose the log", key=OLD, label=LABELLED)
        detail = refused.value.to_detail()
        assert (detail["cause"], detail["limit"], detail["namespaces"]) == ("record", 0, ["r1"])
        assert store.versions == before
        return
    await _set("we chose the log", key=OLD, label=LABELLED)
    # The hidden version under the other name goes after the answer.
    await after_write.drain()
    live = _live(store, OLD)
    assert {ns: r["memory_type"] for ns, r in live.items()} == {SHADOW: "semantic"}
    (tomb,) = [r for r in store.history(str(decision["memory_id"])) if r["tombstoned_at"]]
    assert (tomb["namespace"], tomb["source_trace"]) == (NS, SUPERSEDED_TRACE)


async def test_a_kept_write_beside_a_kind_row_is_not_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """x's kept version of a key whose shared version is a decision of the namespace is
    stored beside it in the shadow and supersedes nothing (`Pair.others`), so the decision
    stays live beside its record and the write is not refused. Fails when the kept write
    is refused as a write over a kind row, or the decision is tombstoned."""
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    await _set("we chose the queue", key=OLD, label=None, user_id=X, memory_type="decision")
    await _set("x keeps the log", key=OLD, label=KEPT, user_id=X)
    live = _live(store, OLD)
    assert {ns: (r["memory_type"], r["user_id"]) for ns, r in live.items()} == {
        NS: ("decision", X),
        SHADOW: ("semantic", X),
    }
    assert live[SHADOW]["label_set_id"] == KEPT.label_set_id


# What the refusal of a kept restatement of a held kind row of the namespace says to do.
HELD_REMEDY = (
    "Nothing was written. Write the key from a call that reads none of the label and is "
    "served no labelled version of the key."
)


async def test_a_kept_restatement_of_a_held_kind_row_is_told_to_write_from_a_call_that_reads_none(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person stands behind a decision of the namespace. x's kept write of its own text
    supersedes no shared version, so the key's check passes it (`Pair.others`), but it
    keeps the held head's type (`write._as_held`) and is judged again
    (`write._judge_kind_again`): refused 422 `label_too_wide`, cause `record`, with
    nothing stored, in the text that says to write from a call that reads none of the
    label (`write._KIND_ROW_HELD`). Such a call reinforces the decision in the namespace.
    Fails when the kept restatement is stored in the shadow under the kind's type, or the
    text gives a remedy that is refused again."""
    from server.memory.store import protection_gate

    value = "we chose the queue"
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    await _set(value, key=OLD, label=None, user_id=X, memory_type="decision")
    (held,) = _live(store, OLD).values()
    monkeypatch.setattr(protection_gate, "holds", lambda head: head.memory_key == OLD)
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as refused:
        await _set(value, key=OLD, label=KEPT, user_id=X)
    detail = refused.value.to_detail()
    assert (detail["cause"], detail["limit"]) == ("record", 0)
    assert detail["namespaces"] == ["r1", label_scope.kept_entry(X)]
    assert detail["message"].endswith(HELD_REMEDY)
    assert store.versions == before
    # The way out the text gives: a call that reads none of the label.
    await _set(value, key=OLD, label=LabelSet((), (), "person", "person"), user_id=X)
    (head,) = _live(store, OLD).values()
    assert (head["namespace"], head["memory_id"]) == (NS, held["memory_id"])
    assert head["memory_type"] == "decision"
    assert head["reinforcement_count"] == 2
    assert _changed(held, head) == RESTATED_CHANGES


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
    the names of the label it is passed, and each label it was passed; the kept heads
    `pg_memory.kept_heads_at_keys` reads are those of the shadow under the kept sets it is
    passed."""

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

    async def kept_heads_at_keys(
        org: str, shadow: str, memory_keys: Any, kept_sets: Any, *, scope: Any
    ) -> list[dict[str, Any]]:
        # The shadow's heads under a kept set the reader does not read, none owing a revision.
        return [
            {**h, "undelivered": []}
            for h in out.heads
            if h["memory_key"] in memory_keys
            and h["namespace"] == shadow
            and int(h.get("label_set_id") or 0) in kept_sets
        ]

    monkeypatch.setattr(pg_memory, "head_versions_at_keys", head_versions_at_keys)
    monkeypatch.setattr(pg_memory, "kept_heads_at_keys", kept_heads_at_keys)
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
    heads, hid, _ = await upstream_reads.pg_head_versions(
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
    heads, hid, _ = await upstream_reads.pg_head_versions(ORG, NS, [OLD], scope=WHOLE_NAMESPACE)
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

    async def no_history(*_a: Any, **_kw: Any) -> upstream_reads.Ladder:
        return upstream_reads.Ladder({OLD: []}, set(), {})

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


# --- A revision's label: memory.update, memory.update_by_id and memory.amend -------------

# The ops that revise a row in place by id and by key, and those with memory.amend, whose
# correction of a past span is written in place too.
REVISIONS = ["memory.update_by_id", "memory.update"]
IN_PLACE = [*REVISIONS, "memory.amend"]
# What a revision of the value changes of its row beside its label: the text and the
# version that holds it.
REVISION_CHANGES = {"value", "content_sha256", "version", "updated_at"}
# A person who signed in as x, whose request reads as x.
PERSON_X = dataclasses.replace(MOVER, subject=X, token_id="jti-x", session_id="sid-x")


async def _revise(op: str, memory_id: str, *, user_id: str = "", **fields: Any) -> Any:
    """`op`'s revision of agent `a`'s row at `OLD`, `memory_id`, with `fields`; a keyed op
    names the row's `user_id` when given. memory.amend corrects a past span of the row."""
    if op == "memory.update_by_id":
        body = MemoryUpdateByIdInput(org=ORG, memory_id=memory_id, **fields)
        return await update_mod.handle_memory_update_by_id(body)
    keys = {"org": ORG, "namespace": NS, "memory_key": OLD, "agent": "a", "user_id": user_id}
    if op == "memory.amend":
        now = datetime.now(UTC)
        span = {"valid_from": now - timedelta(days=3), "valid_to": now - timedelta(days=1)}
        return await amend_mod.handle_memory_amend(MemoryAmendInput(**keys, **span, **fields))
    return await update_mod.handle_memory_update(MemoryUpdateInput(**keys, **fields))


def _receipt(audits: list[dict[str, Any]], op: str) -> dict[str, Any]:
    """The label fields of the one audit receipt `op` wrote."""
    (subject,) = [r["subject"] for r in audits if r["event_type"] == op]
    return {f: subject[f] for f in RECEIPT_LABEL_FIELDS if f in subject}


def _receipts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every audit receipt written from here on."""
    out: list[dict[str, Any]] = []

    async def emit(event_type: str, **kw: Any) -> str:
        out.append({"event_type": event_type, **kw})
        return "hash"

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(audit, "emit_strict", emit)
    return out


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_takes_the_label_of_what_its_run_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, op: str
) -> None:
    """Fails when a revision stores the writer's text under its row's label alone: the
    bot's run read a row whose label set names `s`, so the text may hold what only readers
    of `s` read, and every reader of the row's label would be served it. The revision
    stores the row's label with the bot's joined, as memory.set stores a revision of the
    row, in place under the row's name and memory id, stores that label's set first, and
    its receipt names the writer the label was computed for."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (before,) = _live(store, OLD).values()
    recorded.labels.clear()
    receipts = _receipts(monkeypatch)
    out = await _revise(op, memory_id, value=REWRITTEN)
    assert out.updated is True
    after = _live(store, OLD)
    assert list(after) == [SHADOW]
    entries = sorted({*LABELLED.entries, READ_S})
    assert {c: after[SHADOW][c] for c in LABEL_COLUMNS} == {
        "input_namespaces": entries,
        "label_set_id": label_scope.label_identity(entries, 0),
        "reach_removed": before["reach_removed"],
        "derived_from_run": "",
    }
    assert (after[SHADOW]["memory_id"], after[SHADOW]["value"]) == (
        memory_id,
        json.dumps(REWRITTEN),
    )
    assert _changed(before, after[SHADOW]) == REVISION_CHANGES | {
        "input_namespaces",
        "label_set_id",
    }
    (stored,) = recorded.labels
    assert (stored.entries, stored.writer_rule) == (tuple(entries), "bot")
    assert _receipt(receipts, op) == {
        "writer_rule": "bot",
        "writer_kind": "service_account",
        "label_checked": True,
        "declaration": "",
        "derived_from_run": "",
    }


# The columns two writes of the same row at different times differ in: the version and
# its write and reinforcement times, and a deleted version's deletion time.
WRITE_TIMES = {"version", "updated_at", "last_reinforced_at", "tombstoned_at", "created_at"}


@dataclasses.dataclass
class _Written:
    """What a write stored: each insert's table and rows in order, without `WRITE_TIMES`,
    the statements it sent, and its audit receipts, without the op each names (`ops`)."""

    inserts: list[tuple[str, list[dict[str, Any]]]]
    statements: list[str]
    receipts: list[dict[str, Any]]
    ops: list[str]


async def _written(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore, write_once: Any
) -> tuple[Any, _Written]:
    """`write_once()`'s answer and what it stored, over `store` as it is now, which is put
    back after it."""
    rows = (list(store.versions), list(store.embeddings), list(store.other_inserts))
    inserts: list[tuple[str, list[dict[str, Any]]]] = []
    insert = store.insert

    def recorded_insert(table: str, batch: list[dict[str, Any]]) -> None:
        kept = [{c: v for c, v in r.items() if c not in WRITE_TIMES} for r in batch]
        inserts.append((table, kept))
        insert(table, batch)

    client = update_mod.get_client()
    sent = len(client.queries)
    receipts = _receipts(monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(store, "insert", recorded_insert)
        out = await write_once()
    store.versions[:], store.embeddings[:], store.other_inserts[:] = rows
    unnamed = [{k: v for k, v in r.items() if k != "event_type"} for r in receipts]
    # The namespace's graph write mark is raised by a task of its own, beside the write.
    statements = [q for q in client.queries[sent:] if graph_projections.TABLE not in q]
    return out, _Written(inserts, statements, unnamed, [r["event_type"] for r in receipts])


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_of_a_target_row_drawn_from_another_namespace_writes_as_memory_set(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, op: str
) -> None:
    """Fails when a revision of a row stored in its target itself, whose writer's run read
    a row whose label set names `s`, stores the text there, served to every reader of the
    target, `s` or not, or is refused: only a row of the derived shadow carries a label
    that names a namespace, so the revision is memory.set's write of the text. It sends
    the statements and stores the rows and receipt memory.set of the same text by the same
    writer, held to the version it read, does (the receipt under `op`): the key's write
    lock taken, the version in the shadow under the row's memory id and the target's
    version deleted, and answers as memory.set answers, in the revision's shape."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (head,) = _live(store, OLD).values()
    recorded.labels.clear()
    body = MemorySetInput(
        org=ORG,
        namespace=NS,
        agent="a",
        memory_key=OLD,
        value=REWRITTEN,
        if_match_sha256=head["content_sha256"],
    )

    async def set_once() -> Any:
        return await write.handle_memory_set_op(body.model_copy(deep=True))

    async def revise_once() -> Any:
        return await _revise(op, memory_id, value=REWRITTEN)

    for warm in (set_once, revise_once):  # what the process caches is read once
        await _written(monkeypatch, store, warm)
    recorded.labels.clear()
    set_out, by_set = await _written(monkeypatch, store, set_once)
    out, revised = await _written(monkeypatch, store, revise_once)
    assert (revised.ops, by_set.ops) == ([op], ["memory.set"])
    assert dataclasses.replace(revised, ops=[]) == dataclasses.replace(by_set, ops=[])
    (shadow_row,), (retired,) = (rows for table, rows in revised.inserts if table == "loom.memory")
    assert (shadow_row["namespace"], shadow_row["memory_id"]) == (SHADOW, memory_id)
    assert (retired["namespace"], retired["source_trace"]) == (NS, labels.SUPERSEDED_TRACE)
    answer = out.model_dump()
    expected = {
        "updated": not set_out.noop,
        "content_sha256": set_out.content_sha256,
        "conflict_verdict": set_out.conflict_verdict,
        "conflict_peers": len(set_out.peers),
        "duplicate_of": set_out.duplicate_of,
        "idempotent_replay": "",
    }
    assert {f: answer[f] for f in expected} == expected
    assert [(c.label_set_id, c.entries) for c in recorded.labels] == [
        (label_scope.label_identity([READ_S], 0), (READ_S,))
    ] * 2


@pytest.mark.parametrize("expiry", ["kept", "none", "revived", "sensitive"])
@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_memory_set_writes_keeps_a_revisions_cap_expiry_and_concepts(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str, expiry: str
) -> None:
    """Fails when memory.set's write of a revision of a target row drawn from another
    namespace gives the revision's fields memory.set's meaning: the version stores no
    cap when the revision sends none, keeps the row's code concepts, and keeps the row's
    expiry (`kept`), none included, where memory.set would start the type's retention
    (`none`) or a sensitive row's retention window (`sensitive`), and `revive` clears an
    expired row's (`revived`)."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)

    async def retention(*_a: Any, **_kw: Any) -> Any:
        return SimpleNamespace(retention_days=30)

    monkeypatch.setattr("server.memory.app.conflicts.type_config_for", retention)
    monkeypatch.setattr(settings, "memory_sensitive_retention_days", 30)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    ends = {"kept": now + timedelta(days=2), "revived": now - timedelta(days=1)}
    (head,) = _live(store, OLD).values()
    head.update(char_limit=500, concepts=["freeze_window"], expires_at=ends.get(expiry))
    if expiry == "sensitive":
        head.update(sensitivity="medium")
    out = await _revise(op, memory_id, value=REWRITTEN, revive=expiry == "revived")
    assert out.updated is True
    row = _live(store, OLD)[SHADOW]
    kept = None if expiry == "revived" else ends.get(expiry)
    assert (row["memory_id"], row["char_limit"], row["concepts"]) == (
        memory_id,
        None,
        ["freeze_window"],
    )
    assert (row["expires_at"], row["on_expire"]) == (kept, head["on_expire"])
    assert row["sensitivity"] == head["sensitivity"]


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_memory_set_writes_that_restates_another_row_is_its_duplicate(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when memory.set's write of a revision of a target row drawn from another
    namespace, whose text another row of the namespace holds, merges into that row and
    stores nothing: the caller addressed its row, so the version is stored as that row's
    duplicate, as a revision in place is (`update.status_columns`), and the answer says
    so."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    other = await _set(REWRITTEN, key=UP, label=None)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)

    async def restated(**_: Any) -> ConflictResult:
        return ConflictResult(verdict="merge", peers=[], existing_memory_id=other)

    monkeypatch.setattr("server.memory.app.conflicts.check_on_commit", restated)
    out = await _revise(op, memory_id, value=REWRITTEN)
    row = _live(store, OLD)[SHADOW]
    assert (row["memory_id"], row["status"], row["duplicate_of"]) == (
        memory_id,
        "duplicate",
        other,
    )
    assert (out.updated, out.new_version, out.conflict_verdict, out.duplicate_of) == (
        True,
        row["version"],
        "duplicate",
        other,
    )


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_memory_set_writes_of_a_protected_row_restating_another_stays_served(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when an agent's tags-only revision of a row a person verified, drawn from
    another namespace, whose text another row of the namespace holds, is stored as that
    row's duplicate: only a person retires a row a person stands behind, so the version
    lands `clear` and served, as the same revision in place does
    (`protection.undemoted`)."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    other = await _set("Deploys freeze on Friday.", key=UP, label=None)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (head,) = _live(store, OLD).values()
    head.update(verified_by="human:alice", verified_sha256=head["content_sha256"])

    async def restated(**_: Any) -> ConflictResult:
        return ConflictResult(verdict="merge", peers=[], existing_memory_id=other)

    monkeypatch.setattr("server.memory.app.conflicts.check_on_commit", restated)
    out = await _revise(op, memory_id, tags=["deploys"])
    row = _live(store, OLD)[SHADOW]
    assert (row["memory_id"], row["status"], row["duplicate_of"]) == (memory_id, "active", "")
    assert (out.updated, out.conflict_verdict, out.duplicate_of) == (True, "clear", "")


def _reads_label_of(monkeypatch: pytest.MonkeyPatch, *entries: str) -> None:
    """The request's label scope serves the label set of `entries` beside `SETS`'."""
    held = (*SETS, label_scope.label_identity(sorted(entries), 0))

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        request_work.note_admitted({SHADOW: held}, {})
        return label_scope.LabelScope(
            targets=targets, shadows={SHADOW: held}, kept={SHADOW: KEPT_SETS}
        )

    monkeypatch.setattr(label_scope, "_loader", loader)


def _keyed_versions(monkeypatch: pytest.MonkeyPatch, store: MemoryStore) -> None:
    """The request sends an idempotency key whose answer was lost, and the version history
    answers the revision a key recorded as `history.revision_by_client_op` reads it."""
    monkeypatch.setattr(idempotency, "_row_key", ContextVar("row_key", default=("k", "body")))

    async def by_client_op(head: Any, key: str, *, since: int, **_: Any) -> Any:
        found = sorted(
            (
                r
                for r in store.history(str(head.memory_id))
                if (r["namespace"], r["memory_key"]) == (head.namespace, head.memory_key)
                and int(r["version"]) >= since
                and r["client_op_id"].startswith(f"{key}.")
            ),
            key=lambda r: int(r["version"]),
        )
        if not found:
            return None
        first = found[0]
        return int(first["version"]), first["content_sha256"], first["client_op_id"][len(key) + 1 :]

    monkeypatch.setattr(mr, "revision_by_client_op", by_client_op)


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_keyed_resend_of_a_revision_memory_set_wrote_answers_that_version(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, op: str
) -> None:
    """Fails when a keyed revision of a target row that memory.set stored in the shadow
    records no key on its version: a resend whose answer was lost finds no revision its
    key recorded under the head it now reads, and stores the text again. memory.set's
    version carries the key as the revision's own would (`client_op_id`), so the resend
    answers it (`idempotent_replay: committed`), with nothing stored or counted."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    _reads_label_of(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    _keyed_versions(monkeypatch, store)
    first = await _revise(op, memory_id, value=REWRITTEN)
    row = _live(store, OLD)[SHADOW]
    assert (row["client_op_id"], first.new_version) == ("k.body", row["version"])
    before = list(store.versions)
    recorded.labels.clear()
    resent = await _revise(op, memory_id, value=REWRITTEN)
    assert (resent.updated, resent.new_version, resent.content_sha256) == (
        True,
        first.new_version,
        first.content_sha256,
    )
    assert resent.idempotent_replay == "committed"
    assert (store.versions, recorded.labels) == (before, [])


def _between_reads(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore, row: dict[str, Any]
) -> None:
    """`row` is stored after a revision read its row and before the memory.set its label
    hands it to reads the key, as a write of another request landing between the two."""
    handed = update_mod.handle_memory_set

    async def raced(body: MemorySetInput, **kw: Any) -> Any:
        store.versions.append(row)
        return await handed(body, **kw)

    monkeypatch.setattr(update_mod, "handle_memory_set", raced)


def _refused_contended(error: pytest.ExceptionInfo[LoomServerError]) -> None:
    """The 503 of a write that stored nothing because the version it read moved."""
    assert isinstance(error.value, ContendedBeforeCommitError)
    assert error.value.status_code == 503


@pytest.mark.parametrize(
    "sent", [{"tags": ["team:web"]}, {"value": REWRITTEN}], ids=["tags", "value"]
)
@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_memory_set_writes_is_refused_over_a_head_that_moved_after_its_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str, sent: dict[str, Any]
) -> None:
    """Fails when memory.set's write of a revision of a target row drawn from another
    namespace is stored over a version another request wrote after the revision read the
    row: the version carries every field the revision did not send from the row it read,
    so the other write would be retired unseen with both answered 200. memory.set is held
    to the version the revision read (`MemorySetInput._revises`): 503, nothing stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (head,) = _live(store, OLD).values()
    moved = {**head, "version": int(head["version"]) + 1, "tags": ["team:ops"]}
    _between_reads(monkeypatch, store, moved)
    before = list(store.versions)
    with pytest.raises(LoomServerError) as refused:
        await _revise(op, memory_id, **sent)
    _refused_contended(refused)
    assert store.versions == [*before, moved]
    assert _live(store, OLD) == {NS: moved}


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_memory_set_writes_is_refused_over_a_head_deleted_after_its_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when memory.set's write of a revision of a target row drawn from another
    namespace, whose row another request deleted after the revision read it, stores a new
    memory under a new id while the revision answers the deleted row's: memory.set is held
    to the version the revision read, so it is refused 503 with nothing stored, and the
    revision sent again finds no row."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (head,) = _live(store, OLD).values()
    deleted = {
        **head,
        "version": int(head["version"]) + 1,
        "tombstoned_at": datetime.now(UTC).replace(tzinfo=None),
    }
    _between_reads(monkeypatch, store, deleted)
    before = list(store.versions)
    with pytest.raises(LoomServerError) as refused:
        await _revise(op, memory_id, value=REWRITTEN)
    _refused_contended(refused)
    assert store.versions == [*before, deleted]
    again = await _revise(op, memory_id, value=REWRITTEN)
    assert again.updated is False
    assert (_live(store, OLD), store.versions) == ({}, [*before, deleted])


CHANGES_AFTER_READ = ["delete", "value", "tags"]


def _changed_after_read(head: dict[str, Any], change: str) -> dict[str, Any]:
    """Another request's version of `head`: its delete, a new value or new tags."""
    later = {**head, "version": int(head["version"]) + 1}
    if change == "delete":
        return {**later, "tombstoned_at": datetime.now(UTC).replace(tzinfo=None)}
    if change == "value":
        value = "Deploys freeze on Thursday."
        return {**later, "value": json.dumps(value), "content_sha256": served_content_sha256(value)}
    return {**later, "tags": ["team:ops"]}


def _before_insert(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore, row: dict[str, Any]
) -> None:
    """`row` is stored on ClickHouse after memory.set read the key and before its version
    goes in: a write or a delete of another request, which takes no key lock, landing
    between the two."""
    insert = set_commit.insert_memory_versions
    pending = [row]

    async def raced(rows: Any, **kw: Any) -> Any:
        store.versions.extend(pending)
        pending.clear()
        return await insert(rows, **kw)

    monkeypatch.setattr(set_commit, "insert_memory_versions", raced)


def _under_postgres(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore, *before: dict[str, Any]
) -> list[list[dict[str, Any]]]:
    """memory.set lands under the Postgres authority, and so does a tombstone it leaves
    under the other name (`handlers._write_tombstone_row`): each commit holds each key it
    names to its current head (`Admission.recheck`). `before` is stored after memory.set
    read the key and before its commit: a write or a delete of another request, which
    under Postgres takes no lock another replica's write waits on. Returns the rows of each
    commit that the request's idempotency key records (`idempotent`)."""
    landings = {
        (set_commit, name): getattr(set_commit, name)
        for name in ("_insert_row_and_vector", "_land_plain_row")
    }
    landings[(handlers, "_write_tombstone_row")] = handlers._write_tombstone_row
    pending = list(before)
    keyed: list[list[dict[str, Any]]] = []

    def under_postgres(land: Any) -> Any:
        async def landed(*a: Any, **kw: Any) -> Any:
            with monkeypatch.context() as authority:
                authority.setattr(pg, "enabled", lambda: True)
                return await land(*a, **kw)

        return landed

    async def commit(
        rows: list[dict[str, Any]], *, admission: Any, idempotent: bool = False, **_: Any
    ) -> Any:
        store.versions.extend(pending)
        pending.clear()
        heads = {identity_key(r): r for r in store.final().values()}
        for key in dict.fromkeys((identity_key(rows[0]), *admission.head_keys)):
            admission.recheck(key, heads.get(key))
        store.versions.extend(rows)
        if idempotent:
            keyed.append(rows)
        return rows

    async def published(*_a: Any, **_kw: Any) -> None:
        return None

    for (module, name), land in landings.items():
        monkeypatch.setattr(module, name, under_postgres(land))
    monkeypatch.setattr(set_commit.pg_publish, "commit", commit)
    monkeypatch.setattr(set_commit.pg_publish, "publish", published)
    return keyed


def _before_commit(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore, row: dict[str, Any]
) -> None:
    """memory.set lands under the Postgres authority (`_under_postgres`), and `row` is
    stored after memory.set read the key and before its commit."""
    _under_postgres(monkeypatch, store, row)


@pytest.mark.parametrize("change", CHANGES_AFTER_READ)
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("memory_type", ["semantic", "profile"])
@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_memory_set_writes_is_refused_over_a_head_changed_before_its_commit(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    memory_type: str,
    authority: str,
    change: str,
) -> None:
    """Fails when memory.set's write of a revision of a target row drawn from another
    namespace is stored over a version another request wrote or deleted after memory.set
    read the key and before its insert or commit: a delete, an unconditional revision and a
    plain memory.set take no key lock, and under Postgres the lock is per process. Its
    version would sit in the shadow beside the other write's, both live, or answer for a
    deleted row. The commit holds the write to the version it read under each name, as a
    conditional write's does: 503, nothing stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set(
        "Deploys freeze on Friday.", key=OLD, label=None, memory_type=memory_type
    )
    (head,) = _live(store, OLD).values()
    moved = _changed_after_read(head, change)
    (_before_insert if authority == "clickhouse" else _before_commit)(monkeypatch, store, moved)
    before = list(store.versions)
    with pytest.raises(LoomServerError) as refused:
        await _revise(op, memory_id, value=REWRITTEN)
    _refused_contended(refused)
    assert store.versions == [*before, moved]
    assert _live(store, OLD) == ({} if change == "delete" else {NS: moved})


def _passes(monkeypatch: pytest.MonkeyPatch) -> list[MemorySetInput]:
    """Each pass of memory.set's phases from here on (`write._memory_set_once`)."""
    passes: list[MemorySetInput] = []
    once = write._memory_set_once

    async def counted(input: MemorySetInput, **kw: Any) -> Any:
        passes.append(input)
        return await once(input, **kw)

    monkeypatch.setattr(write, "_memory_set_once", counted)
    return passes


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_memory_set_writes_lands_over_a_shadow_delete_before_its_commit(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str, authority: str
) -> None:
    """Fails when memory.set's write of a revision of a target row drawn from another
    namespace is refused, or sent back until its rounds run out, after another request
    deleted a version of the key in the derived shadow between memory.set's read and its
    insert or commit: the target row is as the revision read it, so the write, held to the
    heads it read under both names, starts over once from its read and lands above the
    delete."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (head,) = _live(store, OLD).values()
    deleted = {
        **head,
        "namespace": SHADOW,
        "version": int(head["version"]) + 1,
        "tombstoned_at": datetime.now(UTC).replace(tzinfo=None),
    }
    (_before_insert if authority == "clickhouse" else _before_commit)(monkeypatch, store, deleted)
    passes = _passes(monkeypatch)
    out = await _revise(op, memory_id, value=REWRITTEN)
    assert out.updated is True
    assert len(passes) == 2
    (row,) = _live(store, OLD).values()
    assert (row["namespace"], row["memory_id"]) == (SHADOW, memory_id)
    assert (json.loads(row["value"]), int(row["version"]) > int(deleted["version"])) == (
        REWRITTEN,
        True,
    )


def _before_lift(monkeypatch: pytest.MonkeyPatch, store: MemoryStore, row: dict[str, Any]) -> None:
    """`row` is stored on ClickHouse just above memory.set's version once it is drawn and
    before the write fence reads what committed above it (`write_fence.lift_before_insert`):
    a delete of another request, which takes no key lock, landing while the write is in
    flight. The fence reads the key's versions above the write from the store's history,
    newest first, as `versions_above` does."""
    pending = [row]

    async def versions_above(org: str, namespace: str, rows: Any, **_: Any) -> Any:
        lowest = min(int(r["version"]) for r in rows)
        store.versions.extend({**r, "version": lowest + 1} for r in pending)
        pending.clear()
        keys = {(r["agent"], r["user_id"], r["session_id"], r["memory_key"]) for r in rows}
        above: dict[tuple[str, str, str, str], list[tuple[int, bool, int, str, bool]]] = {}
        for v in sorted(store.versions, key=lambda r: -int(r["version"])):
            key = (v["agent"], v["user_id"], v["session_id"], v["memory_key"])
            if v["namespace"] == namespace and key in keys and int(v["version"]) > lowest:
                deleted = v["tombstoned_at"] is not None
                sha = "" if deleted else v["content_sha256"]
                above.setdefault(key, []).append((int(v["version"]), deleted, 0, sha, False))
        return above

    monkeypatch.setattr(mr, "versions_above", versions_above)


@pytest.mark.parametrize("conditional", [True, False], ids=["if-match", "unconditional"])
@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_memory_set_writes_lands_over_a_shadow_delete_before_its_lift(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str, conditional: bool
) -> None:
    """Fails when, on ClickHouse, memory.set's write of a revision of a target row drawn
    from another namespace that sends `if_match_sha256` is refused 409 PRECONDITION_FAILED
    after another request deleted a version of the key in the derived shadow between the
    write's version draw and its fence's lift: the precondition checked the row of the
    target, which that delete leaves, so the write lands as one sent without it does, held
    to the heads it read under both names, starting over once and landing above the
    delete."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (head,) = _live(store, OLD).values()
    deleted = {
        **head,
        "namespace": SHADOW,
        "tombstoned_at": datetime.now(UTC).replace(tzinfo=None),
    }
    _before_lift(monkeypatch, store, deleted)
    passes = _passes(monkeypatch)
    sent = {"if_match_sha256": head["content_sha256"]} if conditional else {}
    out = await _revise(op, memory_id, value=REWRITTEN, **sent)
    assert out.updated is True
    assert len(passes) == 2
    (row,) = _live(store, OLD).values()
    (tombstone,) = [r for r in store.history(memory_id) if r["namespace"] == SHADOW][:1]
    assert (row["namespace"], row["memory_id"], json.loads(row["value"])) == (
        SHADOW,
        memory_id,
        REWRITTEN,
    )
    assert (tombstone["tombstoned_at"] is not None, row["version"] > tombstone["version"]) == (
        True,
        True,
    )


def _lost_answer(op: str, keyed: list[list[dict[str, Any]]]) -> tuple[dict[str, Any], Any]:
    """The `loom.idempotency` row of a keyed `op` whose stored answer was lost once its
    commits (`keyed`) marked the key committed, with each revision they committed in order,
    and the memory journal that holds those revisions, as `idempotency._committed_hit`
    reads them."""
    committed = [r for rows in keyed for r in rows]
    journal = [
        {
            "namespace": r["namespace"],
            "seq": seq,
            "memory_key": r["memory_key"],
            "memory_id": str(r["memory_id"]),
            "version": int(r["version"]),
            "content_sha256": r["content_sha256"],
            "has_row": True,
            "label_set_id": r["label_set_id"],
            "reach_removed": r["reach_removed"],
        }
        for seq, r in enumerate(committed, 1)
    ]

    async def fetch(_sql: str, orgs: Any, namespaces: Any, seqs: Any) -> list[dict[str, Any]]:
        refs = set(zip(orgs, namespaces, seqs, strict=True))
        return [j for j in journal if (ORG, j["namespace"], j["seq"]) in refs]

    row = {"operation": op, "revisions": [[ORG, j["namespace"], j["seq"]] for j in journal]}
    return row, SimpleNamespace(fetch=fetch)


@pytest.mark.parametrize("op", REVISIONS)
async def test_under_postgres_a_keyed_resend_of_a_revision_memory_set_wrote_answers_it(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when, under the Postgres authority, a keyed revision of a target row drawn from
    another namespace, which memory.set stored in the shadow, is not answered from what it
    committed once its stored answer was lost. The key records memory.set's version alone,
    not the tombstone of the target row the hand-off writes after it, so the answer names
    the version and hash the first send answered. memory.update_by_id's answer names the
    namespace its handler admits the caller on, the target (`id_namespace`): naming the
    shadow, which no caller holds a role on, the gate would not serve it, and the resend
    would run again as a call with no key."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    keyed = _under_postgres(monkeypatch, store)
    first = await _revise(op, memory_id, value=REWRITTEN)
    shadow = _live(store, OLD)[SHADOW]
    assert [[(r["namespace"], r["version"]) for r in rows] for rows in keyed] == [
        [(SHADOW, shadow["version"])]
    ]
    assert [r["namespace"] for r in store.history(memory_id) if r["tombstoned_at"]] == [NS]
    row, journal = _lost_answer(op, keyed)
    hit = await idempotency._committed_hit(journal, row)
    answer = {"updated": True, "new_version": first.new_version}
    answer |= {"content_sha256": first.content_sha256, "idempotent_replay": "committed"}
    if op == "memory.update":
        answer |= {"memory_id": memory_id, "memory_key": OLD}
    assert (hit.body, hit.committed, hit.touched_labelled) == (answer, True, True)
    target = gates.Target(org=ORG, namespace=None, named_namespace=None, register_namespace=None)
    operation = OPERATIONS_BY_NAME[op]
    assert await gates._stored_answer_admitted(operation, BOT, target, hit, transport="http")
    assert hit.row_namespace == ("" if op == "memory.update" else NS)


def _pinned(head: dict[str, Any]) -> dict[str, Any]:
    """A memory.pin's version of `head`: the same text, pinned."""
    return {**head, "version": int(head["version"]) + 1, "pinned": 1, "pinned_by": "agent"}


async def test_a_revision_by_id_memory_set_writes_is_refused_over_a_pin_after_its_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.set's write of a revision by id of a target row drawn from another
    namespace is stored over a pin that landed after the revision read the row: the
    version would carry the row as read, unpinned, and retire the pinned one. 503, nothing
    stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (head,) = _live(store, OLD).values()
    pinned = _pinned(head)
    _between_reads(monkeypatch, store, pinned)
    before = list(store.versions)
    with pytest.raises(LoomServerError) as refused:
        await _revise("memory.update_by_id", memory_id, value=REWRITTEN)
    _refused_contended(refused)
    assert (store.versions, _live(store, OLD)) == ([*before, pinned], {NS: pinned})


@pytest.mark.parametrize("source_class", ["extracted", "observed"])
@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_memory_set_writes_keeps_its_rows_source_class(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str, source_class: str
) -> None:
    """Fails when memory.set's write of a revision of a target row drawn from another
    namespace stores the class memory.set decides for a write of its own in place of the
    row's: a revision in place keeps its row's class, so an extracted or observed row is
    not promoted to the reviser's assertion."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (head,) = _live(store, OLD).values()
    head.update(source_class=source_class)
    out = await _revise(op, memory_id, value=REWRITTEN)
    assert out.updated is True
    assert _live(store, OLD)[SHADOW]["source_class"] == source_class


@pytest.mark.parametrize("value", ["Deploys freeze on Friday.", REWRITTEN], ids=["kept", "changed"])
@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_memory_set_writes_that_declares_no_entities_stores_that_mark(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str, value: str
) -> None:
    """Fails when memory.set's write of a revision of a target row drawn from another
    namespace that sends `entities: []` stores the row's entities, or none for the entity
    worker to tag again: the revision declared that its text names none, so the version
    carries the worker's "names none" mark, as a revision in place stores it
    (`set_entities.stored_entities`)."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (head,) = _live(store, OLD).values()
    head.update(entities=["Friday"])
    out = await _revise(op, memory_id, value=value, entities=[])
    assert out.updated is True
    assert _live(store, OLD)[SHADOW]["entities"] == [NONE_SENTINEL]


# What a revision changes on its row beyond what it sends: where it is stored and under
# which label, its version and write times, and who wrote it in which run.
REVISED_COLUMNS = {
    "namespace",
    *LABEL_COLUMNS,
    "version",
    "updated_at",
    "last_accessed_at",
    "actor",
    "run_id",
    "client_op_id",
}


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_memory_set_writes_of_tags_alone_changes_its_tags_alone(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when memory.set's write of a revision of a target row drawn from another
    namespace that sends only `tags` changes more of the row than a revision in place
    does: the version keeps the row's reinforcement count and times, grade, evidence,
    files, entities and every other column, compared whole against the row before it,
    with the tags sent and the shadow's label."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (head,) = _live(store, OLD).values()
    said = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=9)
    head.update(
        reinforcement_count=4,
        last_reinforced_at=said,
        mentioned_at=said,
        grounding="cited",
        evidence='[{"uri": "doc://freeze"}]',
        source_resource_id="doc://freeze",
        files=["deploy/freeze.md"],
        entities=["Friday"],
    )
    before = dict(head)
    out = await _revise(op, memory_id, tags=["team:web"])
    assert out.updated is True
    row = _live(store, OLD)[SHADOW]
    changed = {c for c in set(row) | set(before) if row.get(c) != before.get(c)}
    assert changed - REVISED_COLUMNS == {"tags"}
    assert row["tags"] == ["team:web"]


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_conditional_revision_memory_set_writes_is_refused_over_tags_changed_after_its_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when memory.set's write of a conditional revision of a target row drawn from
    another namespace is stored over a version whose tags another request changed after
    the revision read the row: the hash its `if_match_sha256` names still matches, and the
    version would carry the tags of the row the revision read. memory.set is held to that
    version: 503, nothing stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    (head,) = _live(store, OLD).values()
    retagged = {**head, "version": int(head["version"]) + 1, "tags": ["team:ops"]}
    _between_reads(monkeypatch, store, retagged)
    before = list(store.versions)
    with pytest.raises(LoomServerError) as refused:
        await _revise(op, memory_id, value=REWRITTEN, if_match_sha256=head["content_sha256"])
    _refused_contended(refused)
    assert store.versions == [*before, retagged]


@pytest.mark.parametrize(
    "fields",
    [{"tags": ["freeze"]}, {"entities": ["Friday"]}, {"concepts": ["freeze_window"]}],
    ids=["tags", "entities", "concepts"],
)
async def test_a_revision_of_tags_or_entities_takes_the_label_of_what_its_run_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    """Fails when a revision that sends no value but tags, entities or concepts stores them
    under the row's label alone: the writer chose them, as memory.set's writer chooses
    those of a write it labels whole, and they can hold what its run read."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (before,) = _live(store, OLD).values()
    out = await _revise("memory.update_by_id", memory_id, **fields)
    assert out.updated is True
    after = _live(store, OLD)[SHADOW]
    entries = sorted({*LABELLED.entries, READ_S})
    assert (after["input_namespaces"], after["label_set_id"]) == (
        entries,
        label_scope.label_identity(entries, 0),
    )
    assert _changed(before, after) == {*fields, "version", "updated_at"} | {
        "input_namespaces",
        "label_set_id",
    }


async def test_a_revision_that_sends_no_content_keeps_its_rows_label_whatever_its_run_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a revision that sends none of the row's content (a cap, a revival) reads
    the writer's runs or joins what they read to the label: the text and its fields are
    the row's, read by the row's readers alone."""
    _signed_in(monkeypatch, BOT)
    asked = _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (before,) = _live(store, OLD).values()
    out = await _revise("memory.update_by_id", memory_id, char_limit=500)
    assert out.updated is True
    after = _live(store, OLD)[SHADOW]
    assert _changed(before, after) == {"version", "updated_at", "char_limit"}
    assert asked == []


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_bots_revision_after_no_recorded_read_keeps_its_rows_label(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, op: str
) -> None:
    """Fails when a bot's revision after its runs recorded no read is refused
    `derivation_required`, whose remedy names declarations a revision does not take, or is
    stored with any label but its row's: a revision stands on an implicit `labels: []`,
    as an ingest write does, and its receipt says so."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (before,) = _live(store, OLD).values()
    receipts = _receipts(monkeypatch)
    await _revise(op, memory_id, value=REWRITTEN)
    after = _live(store, OLD)[SHADOW]
    assert {c: after[c] for c in LABEL_COLUMNS} == {c: before[c] for c in LABEL_COLUMNS}
    fields = _receipt(receipts, op)
    assert (fields["writer_rule"], fields["declaration"]) == ("bot", "implicit")


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_that_widens_its_row_past_the_limit_is_refused_as_memory_set(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a revision whose run read `s` stores its text over a row of three
    namespaces under a limit of three, rather than refusing it 422 `label_too_wide` with
    nothing stored, as memory.set of the same text over the row's key refuses it."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=WIDE)
    monkeypatch.setattr(settings, "write_label_max_namespaces", 3)
    before = list(store.versions)
    with pytest.raises(LabelTooWideError) as revised:
        await _revise(op, memory_id, value=REWRITTEN)
    assert store.versions == before
    body = MemorySetInput(org=ORG, namespace=NS, agent="a", memory_key=OLD, value=REWRITTEN)
    with pytest.raises(LabelTooWideError) as written:
        await write.handle_memory_set_op(body)
    assert revised.value.to_detail() == written.value.to_detail()


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_keyed_resend_answers_its_revision_whatever_its_run_has_read_since(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, op: str
) -> None:
    """Fails when a resend of a keyed revision computes the writer's label before it looks
    up the revision its key recorded: the run has since read three namespaces, past the
    limit of two, so the resend is refused 422 `label_too_wide` in place of the answer its
    first send got. The key's revision answers it (`idempotent_replay: committed`), with
    nothing stored, no run read and nothing counted."""
    _signed_in(monkeypatch, BOT)
    asked = _run_read(monkeypatch, *WIDE.entries)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    monkeypatch.setattr(settings, "write_label_max_namespaces", 2)
    bound = ContextVar("resent_row_key", default=("scoped-key", "body-hash"))
    monkeypatch.setattr(idempotency, "_row_key", bound)

    async def recorded_revision(*_a: Any, **_kw: Any) -> tuple[int, str, str]:
        return (7, "a" * 64, "body-hash")

    monkeypatch.setattr(mr, "revision_by_client_op", recorded_revision)
    before = list(store.versions)
    asked.clear()
    recorded.labels.clear()
    out = await _revise(op, memory_id, value=REWRITTEN)
    assert (out.updated, out.new_version, out.idempotent_replay) == (True, 7, "committed")
    assert (store.versions, asked, recorded.labels, recorded.counted) == (before, [], [], [])


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_conditional_revision_joins_the_label_of_the_head_it_reads_under_the_lock(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a revision sent with `if_match_sha256` joins the writer's label with the
    head it read before the key's lock, which a relabel moved on before the lock was held:
    the head it writes over names `r2` too, and its text still hashes as sent. The version
    carries that head's label with the writer's joined."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (head,) = _live(store, OLD).values()
    relabelled = sorted({*LABELLED.entries, "r2#0"})
    moved = {
        **head,
        "version": head["version"] + 1,
        "input_namespaces": relabelled,
        "label_set_id": label_scope.label_identity(relabelled, 0),
    }
    hold = key_write_lock.key_write_locks.hold

    @asynccontextmanager
    async def relabelled_first(*a: Any, **kw: Any) -> AsyncIterator[None]:
        if moved not in store.versions:
            store.insert("loom.memory", [moved])
        async with hold(*a, **kw):
            yield

    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", relabelled_first)
    out = await _revise(op, memory_id, value=REWRITTEN, if_match_sha256=head["content_sha256"])
    assert out.updated is True
    after = _live(store, OLD)[SHADOW]
    joined = sorted({*relabelled, READ_S})
    assert (after["input_namespaces"], after["label_set_id"]) == (
        joined,
        label_scope.label_identity(joined, 0),
    )
    assert _changed(moved, after) == REVISION_CHANGES | {"input_namespaces", "label_set_id"}


async def test_an_in_process_revision_by_id_reads_no_run_and_keeps_its_rows_label(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when memory.update_by_id called in process with the namespace its caller read
    the row in reads the request's runs or joins what they read to the row's label: such a
    caller's revision takes no label from the request's reads, as memory.set's in-process
    callers compute none."""
    _signed_in(monkeypatch, BOT)
    asked = _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (before,) = _live(store, OLD).values()
    asked.clear()
    recorded.labels.clear()
    body = MemoryUpdateByIdInput(org=ORG, memory_id=memory_id, value=REWRITTEN)
    out = await update_mod.handle_memory_update_by_id(body, in_namespace=NS)
    assert out.updated is True
    assert _changed(before, _live(store, OLD)[SHADOW]) == REVISION_CHANGES
    assert (asked, recorded.labels) == ([], [])


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_revision_whose_run_cannot_be_read_is_refused_pending(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a revision whose writer's run record cannot be read stores its text
    under the row's label, though the run may have read rows the row's readers may not:
    the label state is unverifiable, so it is refused 503 `derivation_pending`, as
    memory.set is, with nothing stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)

    async def unread(*_a: Any, **_kw: Any) -> RunReads:
        raise run_reads.RunReadsUnavailable("the run's record could not be read")

    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    monkeypatch.setattr(run_reads, "label_reads", unread)
    monkeypatch.setattr(run_reads, "marked_reads", unread)
    before = list(store.versions)
    with pytest.raises(DerivationPendingError):
        await _revise(op, memory_id, value=REWRITTEN)
    assert store.versions == before


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_persons_revision_of_a_target_row_drawn_from_an_item_is_labelled_as_memory_set(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, op: str
) -> None:
    """Fails when a person's revision of a row stored in its target, whose run read a
    mirrored document, stores the text there, served to every reader of the target
    whatever the document's access list, or is refused: per-item reads attribute it, and
    only a row of the derived shadow carries their items, so the revision is memory.set's
    write of the text, labelled for the readers the document admits, as the row is shared
    and kept for no one: the version in the shadow with the item's set, the target's
    version deleted, the item set stored and the outcome counted once."""
    _signed_in(monkeypatch, MOVER)
    _run_read(monkeypatch, items=(ITEM,), reader=MOVER.subject)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    recorded.labels.clear()
    recorded.counted.clear()
    out = await _revise(op, memory_id, value=REWRITTEN)
    assert out.updated is True
    heads = _key_heads(store)
    assert heads[NS]["source_trace"] == labels.SUPERSEDED_TRACE
    row = heads[SHADOW]
    (stored,) = recorded.labels
    assert (stored.items, labels.is_kept(stored)) == ((ITEM,), False)
    assert (row["memory_id"], row["label_set_id"], row["tombstoned_at"]) == (
        memory_id,
        stored.label_set_id,
        None,
    )
    assert recorded.item_sets == [(stored.item_set_id, (ITEM,))]
    assert recorded.counted == [("labelled", "person")]


async def test_a_persons_revision_drawn_from_an_item_keeps_its_kept_row_kept_in_place(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when x's revision of x's kept row, after reading another mirrored document,
    stores the text under the row's items alone, served to readers the new document's
    list does not admit. The revision stays x's kept row, in place, with both items."""
    _signed_in(monkeypatch, PERSON_X)
    _run_read(monkeypatch, items=(ITEM_B,), reader=X)
    monkeypatch.setattr(labels, "_reader", lambda: (X, Rows.ADMITTED))
    memory_id = await _set(
        "Deploys freeze on Friday.", key=OLD, label=_with_items(KEPT, ITEM), user_id=X
    )
    (before,) = [r for r in store.final().values() if r["memory_id"] == memory_id]
    recorded.labels.clear()
    out = await _revise("memory.update_by_id", memory_id, value=REWRITTEN)
    assert out.updated is True
    (after,) = [
        r
        for r in store.final().values()
        if r["memory_id"] == memory_id and r["tombstoned_at"] is None
    ]
    kept = _with_items(KEPT, ITEM, ITEM_B)
    assert (after["namespace"], after["user_id"]) == (SHADOW, X)
    assert (after["input_namespaces"], after["label_set_id"]) == (
        list(kept.entries),
        kept.label_set_id,
    )
    assert after["reach_removed"] == before["reach_removed"]
    (stored,) = recorded.labels
    assert stored.resolved is not None
    assert (stored.items, stored.resolved.outcome) == (kept.items, "kept")


async def test_an_amends_correction_takes_the_label_of_what_its_run_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when an amend's correction, the writer's text for a past span, is stored
    under its head's label alone after the writer's run read a row whose label set names
    `s`: a read of the span would serve it to readers of the head who do not read `s`.
    The correction carries the head's label with the bot's joined, in place, and the
    copy of the head above it keeps the head's label, since its text is the head's."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (head,) = _live(store, OLD).values()
    recorded.labels.clear()
    now = datetime.now(UTC)
    out = await amend_mod.handle_memory_amend(
        MemoryAmendInput(
            org=ORG,
            namespace=NS,
            memory_key=OLD,
            agent="a",
            value=REWRITTEN,
            valid_from=now - timedelta(days=3),
            valid_to=now - timedelta(days=1),
        )
    )
    assert out.amended is True
    by_version = {r["version"]: r for r in store.history(memory_id)}
    correction, copy = by_version[out.correction_version], by_version[out.head_version]
    entries = sorted({*LABELLED.entries, READ_S})
    assert (correction["namespace"], correction["value"]) == (SHADOW, json.dumps(REWRITTEN))
    assert correction["input_namespaces"] == entries
    assert correction["label_set_id"] == label_scope.label_identity(entries, 0)
    assert (copy["input_namespaces"], copy["label_set_id"]) == (
        list(LABELLED.entries),
        LABELLED.label_set_id,
    )
    span = (as_aware_utc(correction["valid_at"]), as_aware_utc(correction["valid_to"]))
    assert abs(span[0] - (now - timedelta(days=3))) < timedelta(seconds=1)
    assert abs(span[1] - (now - timedelta(days=1))) < timedelta(seconds=1)
    # The correction differs from the head in its text, span, label and the amend's mark;
    # the copy above it in its version alone.
    assert _changed(head, correction) == REVISION_CHANGES | {
        "valid_at",
        "valid_to",
        "source_trace",
        "input_namespaces",
        "label_set_id",
    }
    assert _changed(head, copy) == {"version"}
    (stored,) = recorded.labels
    assert stored.entries == tuple(entries)


@pytest.mark.parametrize("read", ["namespace", "item"])
async def test_an_amend_of_a_target_row_whose_label_stores_it_apart_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, read: str
) -> None:
    """Fails when an amend of a row stored in its target, whose writer's run read a row
    whose label set names `s` or a mirrored document, stores its correction there, where
    every reader of the target reads the span, or under the derived shadow, where the
    head's text, which the correction leaves, is not: a corrected past span means nothing
    apart from its head. Refused 422 `amend_stored_apart`, which points at memory.update,
    with nothing stored and a refusal drawn from an item counted as one."""
    if read == "namespace":
        _signed_in(monkeypatch, BOT)
        _run_read(monkeypatch, READ_S)
    else:
        _signed_in(monkeypatch, MOVER)
        _run_read(monkeypatch, items=(ITEM,), reader=MOVER.subject)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None)
    before = list(store.versions)
    recorded.labels.clear()
    with pytest.raises(ValidationError) as refused:
        await _revise("memory.amend", memory_id, value=REWRITTEN)
    detail = refused.value.to_detail()
    assert (detail["reason"], detail["message"]) == (
        amend_mod.STORED_APART,
        amend_mod.STORED_APART_TEXT,
    )
    assert (store.versions, recorded.labels) == (before, [])
    kind = "service_account" if read == "namespace" else "person"
    assert recorded.counted == ([] if read == "namespace" else [("refused", kind)])


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "store-failed"])
async def test_under_postgres_a_revision_commits_the_label_of_what_its_run_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, stored: bool
) -> None:
    """Fails when, under the Postgres authority, a revision commits the writer's text
    under its row's label alone after its run read `s`, or commits it before the joined
    label's set is stored: the landing, the one step whose path the authority changes,
    stores the set and then commits the row of the shadow with the joined label; a set
    that could not be stored refuses the revision 503 `derivation_pending` with nothing
    committed."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    steps: list[Any] = []

    async def entries(org: str, target: str, label: LabelSet, **_: Any) -> None:
        steps.append(("label", target, label.entries))
        if not stored:
            raise DerivationPendingError("the label state could not be stored")

    async def commit(existing: Any, row: dict[str, Any], *_a: Any, **_kw: Any) -> Any:
        steps.append(("commit", row["namespace"], row["input_namespaces"], row["label_set_id"]))
        return None

    async def published(*_a: Any, **_kw: Any) -> None:
        return None

    land = update_mod._land_revision

    async def landed_under_postgres(*a: Any, **kw: Any) -> Any:
        with monkeypatch.context() as authority:
            authority.setattr(pg, "enabled", lambda: True)
            return await land(*a, **kw)

    monkeypatch.setattr(labels, "_record_entries", entries)
    monkeypatch.setattr(update_mod, "_commit_revision", commit)
    monkeypatch.setattr(update_mod, "_publish_revision", published)
    monkeypatch.setattr(update_mod, "_land_revision", landed_under_postgres)
    joined = sorted({*LABELLED.entries, READ_S})
    label_step = ("label", NS, tuple(joined))
    if not stored:
        with pytest.raises(DerivationPendingError):
            await _revise("memory.update_by_id", memory_id, value=REWRITTEN)
        assert steps == [label_step]
        return
    out = await _revise("memory.update_by_id", memory_id, value=REWRITTEN)
    assert out.updated is True
    commit_step = ("commit", SHADOW, joined, label_scope.label_identity(joined, 0))
    assert steps == [label_step, commit_step]


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "store-failed"])
async def test_under_postgres_an_amend_stores_its_label_before_its_rows(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    """Fails when, under the Postgres authority, an amend commits its correction before
    the joined label's set is stored, or under the head's label alone: the label set goes
    in first, then the correction and the head's copy over the head in one commit; a set
    that could not be stored refuses the amend 503 `derivation_pending` with nothing
    committed."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    steps: list[Any] = []

    async def entries(org: str, target: str, label: LabelSet, **_: Any) -> None:
        steps.append(("label", target, label.entries, pg.enabled()))
        if not stored:
            raise DerivationPendingError("the label state could not be stored")

    async def committed(rows: list[dict[str, Any]], *_a: Any, **_kw: Any) -> int:
        labelled = [(r["namespace"], r["input_namespaces"], r["label_set_id"]) for r in rows]
        steps.append(("commit", labelled, pg.enabled()))
        return 0

    record = labels.record_write

    async def recorded_under_postgres(*a: Any, **kw: Any) -> None:
        # The authority changes the amend's path from its label's store on: the store and
        # the commit run under Postgres.
        monkeypatch.setattr(pg, "enabled", lambda: True)
        await record(*a, **kw)

    monkeypatch.setattr(labels, "_record_entries", entries)
    monkeypatch.setattr(labels, "record_write", recorded_under_postgres)
    monkeypatch.setattr(mr, "insert_versions_over_heads", committed)
    joined = sorted({*LABELLED.entries, READ_S})
    label_step = ("label", NS, tuple(joined), True)
    if not stored:
        with pytest.raises(DerivationPendingError):
            await _revise("memory.amend", memory_id, value=REWRITTEN)
        assert steps == [label_step]
        return
    out = await _revise("memory.amend", memory_id, value=REWRITTEN)
    assert out.amended is True
    correction = (SHADOW, joined, label_scope.label_identity(joined, 0))
    copy = (SHADOW, list(LABELLED.entries), LABELLED.label_set_id)
    assert steps == [label_step, ("commit", [correction, copy], True)]


@pytest.mark.parametrize("change", ["person", "withheld"])
@pytest.mark.parametrize("op", IN_PLACE)
async def test_a_revision_that_would_change_who_reads_its_row_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, op: str, change: str
) -> None:
    """Fails when a revision stores its row under a label that changes who is served it,
    though a revision leaves its row's readers as they were: a shared row that a bot
    reading for one person revises would be filed under that person, as memory.set files
    such text (`person`), and a shared row with an item that a bot revises past
    `write_label_max_items` would be withheld for the bot (`withheld`), in place of the
    version every other reader reads. Both are refused 422 `renamed_readers`, as a move
    that would change its row's readers is, with nothing stored, no label set among it,
    and no outcome counted."""
    _signed_in(monkeypatch, BOT)
    if change == "person":
        _run_read(monkeypatch)
        _person_reads_namespace(monkeypatch)
        memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    else:
        _run_read(monkeypatch, items=(ITEM_B,))
        memory_id = await _set(
            "Deploys freeze on Friday.", key=OLD, label=_with_items(LABELLED, ITEM)
        )
        monkeypatch.setattr(settings, "write_label_max_items", 1)
    before = list(store.versions)
    recorded.labels.clear()
    with _for_person() if change == "person" else nullcontext():
        with pytest.raises(ValidationError) as refused:
            await _revise(op, memory_id, value=REWRITTEN)
    detail = refused.value.to_detail()
    assert (detail["message"], detail["reason"]) == (
        write.REVISION_OUTCOME_TEXT,
        labels.RENAMED_READERS,
    )
    assert (store.versions, recorded.labels, recorded.counted) == (before, [], [])


@pytest.mark.parametrize("op", IN_PLACE)
async def test_a_bots_revision_for_one_person_of_their_own_row_is_stored_in_place(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, op: str
) -> None:
    """Fails when a bot reading for one person is refused a revision of that person's own
    row: the person entry its label carries files the text under the user the row is
    already stored under and keeps it for no one, so the row is read by the readers it
    had. It is stored in place, under the person, with the entry joined."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    _person_reads_namespace(monkeypatch)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED, user_id=P1)
    (before,) = _live(store, OLD).values()
    recorded.labels.clear()
    with _for_person():
        await _revise(op, memory_id, user_id=P1, value=REWRITTEN)
    (stored,) = recorded.labels
    person = [e for e in stored.entries if label_scope.is_person_entry(e)]
    assert stored.person == P1 and not any(label_scope.is_kept_entry(e) for e in person)
    assert sorted(stored.entries) == sorted({*LABELLED.entries, *person})
    after = _live(store, OLD)
    assert list(after) == [SHADOW]
    revised = REVISION_CHANGES | {"input_namespaces", "label_set_id"}
    if op == "memory.amend":
        # The correction of a past span is a version beside the head, which keeps its text.
        (correction,) = [r for r in store.history(memory_id) if r["value"] == json.dumps(REWRITTEN)]
        assert _changed(before, correction) == revised | {"valid_at", "valid_to", "source_trace"}
        row = correction
    else:
        assert _changed(before, after[SHADOW]) == revised
        row = after[SHADOW]
    assert (row["memory_id"], row["user_id"], row["label_set_id"]) == (
        memory_id,
        P1,
        stored.label_set_id,
    )
    assert row["input_namespaces"] == sorted(stored.entries)


def _key_heads(store: MemoryStore, key: str = OLD) -> dict[str, dict[str, Any]]:
    """The key's heads of agent `a`, deleted ones included, by the namespace each is in."""
    return {
        r["namespace"]: r
        for r in store.final().values()
        if (r["memory_key"], r["agent"]) == (key, "a")
    }


@pytest.mark.parametrize("op", REVISIONS)
async def test_a_bots_revision_for_one_person_of_their_own_target_row_is_memory_sets_write(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, op: str
) -> None:
    """Fails when a bot reading for one person is refused a revision of that person's own
    row stored in its target: the person entry its label carries keeps the row's readers,
    and only a row of the derived shadow carries an entry. The revision is memory.set's
    write of the text, as `op`: the version lands in the shadow under the row's memory id
    with the entry joined, the target's version is deleted as memory.set supersedes it
    (`labels.SUPERSEDED_TRACE`), and the answer is the revision's, naming the version and
    hash stored."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    _person_reads_namespace(monkeypatch)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None, user_id=P1)
    (before,) = _live(store, OLD).values()
    recorded.labels.clear()
    with _for_person():
        out = await _revise(op, memory_id, user_id=P1, value=REWRITTEN)
    (stored,) = recorded.labels
    assert stored.person == P1 and stored.stored_apart
    heads = _key_heads(store)
    retired, row = heads[NS], heads[SHADOW]
    assert (retired["tombstoned_at"] is not None, retired["source_trace"]) == (
        True,
        labels.SUPERSEDED_TRACE,
    )
    assert row["tombstoned_at"] is None
    assert (row["memory_id"], row["user_id"], row["value"]) == (
        memory_id,
        P1,
        json.dumps(REWRITTEN),
    )
    assert (row["input_namespaces"], row["label_set_id"]) == (
        sorted(stored.entries),
        stored.label_set_id,
    )
    answer = out.model_dump()
    expected = {
        "updated": True,
        "new_version": row["version"],
        "content_sha256": row["content_sha256"],
        "conflict_verdict": "clear",
        "conflict_peers": 0,
        "duplicate_of": "",
        "idempotent_replay": "",
    }
    assert {f: answer[f] for f in expected} == expected
    if op == "memory.update":
        assert (answer["memory_id"], answer["memory_key"]) == (memory_id, OLD)
    assert before["content_sha256"] != row["content_sha256"]


@pytest.mark.parametrize("op", IN_PLACE)
async def test_a_bots_revision_for_one_person_of_another_users_row_is_refused(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a bot reading for one person revises another user's row and is stored,
    or refused otherwise than memory.set of the same text under that user is: its label's
    person entry names a person other than the user the row is stored under, 422
    `person_entry_user`, with nothing stored. The message is a revision's, which points at
    memory.set: memory.update_by_id and memory.amend take no user_id to name the person's."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    _person_reads_namespace(monkeypatch)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED, user_id="u2")
    before = list(store.versions)
    # The revision stands on an implicit `labels: []`, which memory.set takes declared.
    body = MemorySetInput(
        org=ORG, namespace=NS, agent="a", user_id="u2", memory_key=OLD, value=REWRITTEN, labels=[]
    )
    with _for_person():
        with pytest.raises(ValidationError) as refused:
            await _revise(op, memory_id, user_id="u2", value=REWRITTEN)
        assert store.versions == before
        with pytest.raises(ValidationError) as written:
            await write.handle_memory_set_op(body)
    revised, set_detail = refused.value.to_detail(), written.value.to_detail()
    assert revised["message"] == write.REVISION_PERSON_ENTRY_USER_TEXT
    assert {**revised, "message": set_detail["message"]} == set_detail
    assert set_detail["reason"] == "person_entry_user"


# A kind row a revision is refused a label stored apart over: of a kind's type, tagged a
# decision, given that tag by the revision, or tagged a decision and sent tags without it,
# which drop it (memory.amend sends no tags).
REVISED_KINDS = [
    *(pytest.param(op, "requirement", (), None, id=f"{op}-requirement") for op in IN_PLACE),
    *(pytest.param(op, "semantic", ("decision",), None, id=f"{op}-tagged") for op in IN_PLACE),
    *(pytest.param(op, "semantic", (), ["decision"], id=f"{op}-tag-added") for op in REVISIONS),
    *(
        pytest.param(op, "semantic", ("decision",), ["deploys"], id=f"{op}-tag-dropped")
        for op in REVISIONS
    ),
]


@pytest.mark.parametrize("read", ["namespace", "item", "both"])
@pytest.mark.parametrize(("op", "kind", "tags", "sent_tags"), REVISED_KINDS)
async def test_a_revision_of_a_kind_row_is_refused_a_label_that_stores_it_apart(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
    op: str,
    read: str,
    kind: str,
    tags: tuple[str, ...],
    sent_tags: list[str] | None,
) -> None:
    """Fails when a revision of a kind row of the namespace itself, one whose record is
    kept only beside a row of that namespace (a requirement, a row tagged a decision, a row
    the revision tags a decision, or a row tagged a decision whose revision sends tags
    without it), is refused as any revision of a target row is, or handed to memory.set and
    stored, or refused with another code, under a label that names a namespace its readers
    do not all read, that a mirrored document's read attributes, or both: it is refused in
    a kind row's words, 422 `label_too_wide` with cause `record` and limit 0, with nothing
    stored. The message names the namespace where the label names one; for items alone it
    names none and says the revision draws on restricted documents. A label resting on
    per-item reads is counted as a refused write drawn from a mirror."""
    if read == "namespace":
        _signed_in(monkeypatch, BOT)
        _run_read(monkeypatch, READ_S)
    elif read == "item":
        _signed_in(monkeypatch, MOVER)
        _run_read(monkeypatch, items=(ITEM,), reader=MOVER.subject)
    else:
        _signed_in(monkeypatch, BOT)
        _run_read(monkeypatch, READ_S, items=(ITEM,))
    memory_id = await _set(
        "Deploys freeze on Friday.", key=OLD, label=None, memory_type=kind, tags=tags
    )
    before = list(store.versions)
    recorded.labels.clear()
    sent = {} if sent_tags is None else {"tags": sent_tags}
    with pytest.raises(LoomServerError) as refused:
        await _revise(op, memory_id, value=REWRITTEN, **sent)
    detail = refused.value.to_detail()
    assert isinstance(refused.value, LabelTooWideError)
    named = [] if read == "item" else ["s"]
    assert (detail["cause"], detail["limit"], detail["namespaces"]) == ("record", 0, named)
    if read == "item":
        assert refused.value.message == write.REVISION_KIND_FROM_ITEMS_TEXT
    else:
        assert refused.value.message == write.REVISION_KIND_LABEL_TEXT.format(names="s")
    assert (store.versions, recorded.labels) == (before, [])
    kind = {"namespace": None, "item": "person", "both": "service_account"}[read]
    assert recorded.counted == ([] if kind is None else [("refused", kind)])


@pytest.mark.parametrize("op", IN_PLACE)
async def test_a_revisions_label_is_counted_under_its_own_op(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a revision's label is counted under memory.set, or not at all: a bot's
    revision after its runs recorded no read stands on an implicit `labels: []`, counted
    under the op that stored it."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    counted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        metrics, "count_write_label_declared_empty", lambda o, d: counted.append((o, d))
    )
    await _revise(op, memory_id, value=REWRITTEN)
    assert counted == [(op, "implicit")]


# --- memory.move: a tags or entities override, and a dry run ------------------------------


@pytest.mark.parametrize(
    "fields", [{"tags": ["freeze"]}, {"entities": ["Friday"]}], ids=["tags", "entities"]
)
async def test_a_moves_tags_or_entities_override_takes_the_label_of_what_its_run_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    """Fails when a move that keeps its row's text but overrides its tags or entities
    stores them under the source's label alone: the mover chose them, as memory.set's
    writer chooses those of a write it labels whole, and they can hold what its run
    read. The new key stores the source's label with the mover's joined, and differs
    from the source only in that label, the overridden field and what any move changes."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    (source,) = _live(store, OLD).values()
    await mv.handle_memory_move(_move(**fields))
    dest = _live(store, NEW)
    assert list(dest) == [SHADOW]
    entries = sorted({*LABELLED.entries, READ_S})
    assert (dest[SHADOW]["input_namespaces"], dest[SHADOW]["label_set_id"]) == (
        entries,
        label_scope.label_identity(entries, 0),
    )
    relabelled = {"input_namespaces", "label_set_id", *fields}
    assert _changed(source, dest[SHADOW]) == MOVE_CHANGES | relabelled


@pytest.mark.parametrize("dry_run", [False, True], ids=["move", "dry-run"])
async def test_a_persons_tags_override_kept_for_them_is_refused_as_a_value_is(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, dry_run: bool
) -> None:
    """Fails when a person's move that overrides a labelled row's tags, over an item whose
    list does not admit every reader of the target, keeps the row for that person and
    retires the shared row for it, or its dry run previews that: a tags override is
    labelled as a value is, so it is refused 422 as a value kept for its mover is, with
    nothing stored or counted, and the row stays live at its key."""
    _signed_in(monkeypatch, MOVER)
    _run_read(monkeypatch)

    async def handle(org: str, subject: str, **_: Any) -> str:
        return subject.lower()

    monkeypatch.setattr(aliases, "canonical_subject", handle)
    await _set("Deploys freeze on Friday.", key=OLD, label=_with_items(LABELLED, ITEM))
    (source,) = _live(store, OLD).values()
    before = list(store.versions)
    recorded.labels.clear()
    with pytest.raises(ValidationError) as refused:
        await mv.handle_memory_move(_move(tags=["freeze"], dry_run=dry_run))
    assert refused.value.message == labels.RENAMED_READERS_TEXT
    assert (store.versions, recorded.labels, recorded.counted) == (before, [], [])
    assert _live(store, OLD) == {SHADOW: source}


async def test_a_moves_dry_run_is_refused_as_its_move_would_be(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when the dry run of a move its label refuses previews the destination: the
    move whose run read `s` would write its value over a row of three namespaces under a
    limit of three, which the move refuses 422 `label_too_wide`. The dry run answers that
    refusal, stores nothing, no label set among it, and counts no refusal."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    await _set("Deploys freeze on Friday.", key=OLD, label=WIDE)
    monkeypatch.setattr(settings, "write_label_max_namespaces", 3)
    before = list(store.versions)
    recorded.labels.clear()
    with pytest.raises(LabelTooWideError) as previewed:
        await mv.handle_memory_move(_move(value=REWRITTEN, dry_run=True))
    assert (store.versions, recorded.labels, recorded.counted) == (before, [], [])
    with pytest.raises(LabelTooWideError) as moved:
        await mv.handle_memory_move(_move(value=REWRITTEN))
    assert previewed.value.to_detail() == moved.value.to_detail()


async def test_a_moves_dry_run_onto_a_version_with_items_is_refused_as_its_move_would_be(
    store: MemoryStore, recorded: Recorded
) -> None:
    """Fails when the dry run of a move the carried outcome refuses previews the
    destination: a row withheld for its writer identity, moved by another caller onto a
    version at the new key whose label carries an item, cannot stay withheld, so the move
    is refused; its dry run answers the same refusal with nothing stored or counted."""
    await _set("Deploys freeze on Thursday.", key=NEW, label=ITEMS_B)
    await _set("Deploys freeze on Friday.", key=OLD, label=_with_items(WITHHELD, ITEM))
    before = list(store.versions)
    recorded.labels.clear()
    with pytest.raises(ValidationError) as refused:
        await mv.handle_memory_move(_move(dry_run=True))
    assert refused.value.message == labels.CARRIED_OUTCOME_TEXT
    assert (store.versions, recorded.labels, recorded.counted) == (before, [], [])


async def test_a_moves_dry_run_answers_a_hidden_row_at_the_new_key_as_none(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the dry run of a move onto a new key that holds only a version the caller
    does not read answers otherwise, or sends other statements, than over a new key that
    holds none: the hidden version is never compared, so the answer and its cost would
    tell the caller that a row it may not read holds the key."""
    reads: list[str] = []
    heads = store.live_heads_of_key

    async def counted(*args: Any, **kw: Any) -> Any:
        reads.append("live_heads_of_key")
        return await heads(*args, **kw)

    monkeypatch.setattr(mr, "live_heads_of_key", counted)
    await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED)
    reads.clear()
    empty = await mv.handle_memory_move(_move(dry_run=True))
    over_none = list(reads)
    await _set("Freezes skip hotfixes.", key=NEW, label=HIDDEN)
    reads.clear()
    hidden = await mv.handle_memory_move(_move(dry_run=True))
    assert hidden == empty
    assert reads == over_none


# --- Revisions the server writes for a caller or for itself ------------------------------

# A row kept for one session, which memory.apply_everywhere makes apply everywhere.
SCOPED = ("freeze", "scope:session", "lineage:s1")
# Its tags once applied everywhere: the scope tag dropped, the provenance kept.
APPLIED = ("freeze", "lineage:s1")
# What an accept changes of its row beside its label, and what an apply everywhere changes.
ACCEPT_CHANGES = {"value", "content_sha256", "version", "updated_at"}
APPLY_CHANGES = {"tags", "version", "updated_at"}
# The decision miner's label for a document of a namespace whose default label every
# write into it drops (`labels.derive_label`), and one that names a namespace.
MINED = LabelSet((), DECLASSIFIED, "bot", "workload")
MINED_NAMED = LabelSet(("r1#0",), (), "bot", "workload")
# What the decision miner's tag write changes of its row beside its label.
TAG_CHANGES = {"tags", "version", "updated_at"}
ACCEPT = "memory.change_request_decide"
# A text another request writes after a revision read its row.
LATER = "Deploys freeze on Thursday."


async def _read_head(store: MemoryStore, memory_id: str) -> mr.MemoryRow:
    """The live head of `memory_id`, read as a handler reads the row it revises."""
    (name,) = {
        r["namespace"]
        for r in store.final().values()
        if r["memory_id"] == memory_id and r["tombstoned_at"] is None
    }
    head = await mr.get_by_id(memory_id, org=ORG, namespace=name, scope=WHOLE_NAMESPACE)
    assert head is not None
    return head


async def settling_heads(org: str, namespace: str, ids: Any, **_: Any) -> dict[str, Any]:
    """`reads.settling_heads_by_ids` answered by the in-process store: each id's live head
    under each name of the key, newest first, as a change request is filed and decided on."""
    found: dict[str, Any] = {}
    for memory_id in ids:
        names = naming.key_names(namespace)
        heads = [
            head
            for name in names
            if (head := await mr.get_by_id(memory_id, org=org, namespace=name)) is not None
        ]
        if heads:
            found[memory_id] = sorted(heads, key=lambda h: -int(h.version))
    return found


def _accepting(
    monkeypatch: pytest.MonkeyPatch, *entries: str, items: tuple[ItemRef, ...] = ()
) -> None:
    """A person deciding on a change request in their own call over HTTP, as only a
    person may (`change_requests._decides`), in a namespace that labels people's writes
    (`label_person_writes`). The request names a run the person began, whose reads, of
    rows whose labels name `entries` and of the mirrored documents `items`, the label
    reads (`_run_read`)."""
    auth = dataclasses.replace(MOVER, first_party=True)
    principal = principal_of(run_reads.claims_of(auth))
    assert principal is not None
    family = principal.family

    async def labels_people(*_a: Any, **_kw: Any) -> bool:
        return True

    async def begun(org: str, run_id: str, **_: Any) -> BeginRow:
        return BeginRow(family, datetime.now(UTC))

    _signed_in(monkeypatch, auth)
    _run_read(monkeypatch, *entries, items=items, reader=MOVER.subject)
    monkeypatch.setattr(invocation, "call_transport", lambda: "http")
    monkeypatch.setattr(namespace_labels, "label_person_writes", labels_people)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-m")
    monkeypatch.setattr(run_reads, "family_of_run", begun)
    monkeypatch.setattr(memory_reads, "settling_heads_by_ids", settling_heads)


async def _accepted(store: MemoryStore, memory_id: str) -> None:
    """An accept of a change of `memory_id` that asked for `REWRITTEN`, as the accepting
    person's revision."""
    head = await _read_head(store, memory_id)
    decided = SimpleNamespace(
        org=ORG, namespace=NS, memory_id=memory_id, if_version=int(head.version)
    )
    change = SimpleNamespace(action="text", memory_id=memory_id)
    asked = change_domain.Asked(json.dumps(REWRITTEN), "", change_domain.AskLabel())
    await change_requests._accept(decided, change, head, asked)  # type: ignore[arg-type]


async def _applied(memory_id: str, *, undo: bool = False) -> Any:
    """memory.apply_everywhere of `memory_id`, or its undo, by id."""
    return await apply_mod.handle_memory_apply_everywhere(
        MemoryApplyEverywhereInput(org=ORG, memory_id=memory_id, undo=undo)
    )


async def test_an_accepted_change_takes_the_label_of_what_its_run_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when an accepted change request stores the text under its row's label alone
    after the accepting person's run read a row whose label set names `s`: the person
    writes the version, as memory.update_by_id's writer does, so it stores the row's label
    with theirs joined, that label's set first, counted under the op and named on its
    receipt, as memory.update_by_id stores the same writer's revision."""
    _accepting(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED, tags=SCOPED)
    (before,) = _live(store, OLD).values()
    recorded.labels.clear()
    receipts = _receipts(monkeypatch)
    counted: list[tuple[str, str]] = []
    monkeypatch.setattr(labels, "count_stored", lambda o, label: counted.append((o, label)))
    await _accepted(store, memory_id)
    after = _live(store, OLD)
    assert list(after) == [SHADOW]
    entries = sorted({*LABELLED.entries, READ_S})
    assert {c: after[SHADOW][c] for c in LABEL_COLUMNS} == {
        "input_namespaces": entries,
        "label_set_id": label_scope.label_identity(entries, 0),
        "reach_removed": before["reach_removed"],
        "derived_from_run": "",
    }
    relabelled = {"input_namespaces", "label_set_id"}
    assert _changed(before, after[SHADOW]) == ACCEPT_CHANGES | relabelled
    (stored,) = recorded.labels
    assert (stored.entries, stored.writer_rule) == (tuple(entries), "person")
    assert [o for o, _ in counted] == [ACCEPT]
    assert _receipt(receipts, ACCEPT)["writer_rule"] == "person"


@pytest.mark.parametrize("read", ["namespace", "item"])
async def test_an_accepted_change_of_a_target_row_is_memory_sets_write(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded, read: str
) -> None:
    """Fails when an accepted change request of a row stored in its target itself, by a
    person whose run read a row whose label set names `s` or a mirrored document, stores
    the text there, served to every reader of the target, or is refused: only a row of the
    derived shadow carries that label, so the revision is memory.set's write, as
    memory.update_by_id's of the same writer is: the version in the shadow under the row's
    memory id with the person's label, the target's version deleted as memory.set
    supersedes it (`labels.SUPERSEDED_TRACE`)."""
    if read == "namespace":
        _accepting(monkeypatch, READ_S)
    else:
        _accepting(monkeypatch, items=(ITEM,))
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None, tags=SCOPED)
    recorded.labels.clear()
    await _accepted(store, memory_id)
    (stored,) = recorded.labels
    if read == "namespace":
        assert (stored.entries, stored.items) == ((READ_S,), ())
    else:
        assert (stored.entries, stored.items) == ((), (ITEM,))
    heads = _key_heads(store)
    retired, row = heads[NS], heads[SHADOW]
    assert (retired["tombstoned_at"] is not None, retired["source_trace"]) == (
        True,
        labels.SUPERSEDED_TRACE,
    )
    assert (row["memory_id"], row["label_set_id"], row["tombstoned_at"]) == (
        memory_id,
        stored.label_set_id,
        None,
    )
    assert (row["value"], row["tags"]) == (json.dumps(REWRITTEN), list(SCOPED))


def _rewritten(head: dict[str, Any]) -> dict[str, Any]:
    """Another request's revision of `head`'s text."""
    return {**head, "version": int(head["version"]) + 1, "value": json.dumps(LATER)}


def _retagged(head: dict[str, Any]) -> dict[str, Any]:
    """Another request's tags-only revision of `head`: the same text, so the same hash."""
    return {**head, "version": int(head["version"]) + 1, "tags": ["team:ops"]}


@pytest.mark.parametrize("landed", [_rewritten, _retagged, _pinned], ids=["text", "tags", "pin"])
async def test_an_accepted_change_that_memory_set_writes_holds_to_the_version_it_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, landed: Any
) -> None:
    """Fails when an accepted change request that memory.set writes into the shadow is
    stored over a version that landed after the person read the row: a new text, or a
    tags-only revision or a pin, which keep the text's hash. The accept is decided on the
    version it read (`MemorySetInput._revises`), so memory.set, which takes the key's lock
    afresh, refuses it, and the accept answers 409 `MEMORY_MOVED` with the memory as it is
    now, which is kept, and nothing written to the shadow."""
    _accepting(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None, tags=SCOPED)
    (head,) = _live(store, OLD).values()
    moved = landed(head)
    _between_reads(monkeypatch, store, moved)
    before = list(store.versions)
    with pytest.raises(MemoryMovedError) as refused:
        await _accepted(store, memory_id)
    current = refused.value.to_detail()["current"]
    assert current["version"] == int(moved["version"])
    assert (store.versions, _live(store, OLD)) == ([*before, moved], {NS: moved})


async def test_an_accepted_change_whose_run_cannot_be_read_is_refused_pending(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accepted change request whose person's run record cannot be read
    stores the text under its row's label, though the run may have read rows the row's
    readers may not: it is refused 503 `derivation_pending`, as memory.update_by_id is,
    with nothing stored."""
    _accepting(monkeypatch)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=LABELLED, tags=SCOPED)
    _runs_unread(monkeypatch)
    before = list(store.versions)
    with pytest.raises(DerivationPendingError):
        await _accepted(store, memory_id)
    assert store.versions == before


# The change a request asks of key `OLD`, by its fingerprint.
ASKED = "f" * 64


def _asked(monkeypatch: pytest.MonkeyPatch, memory_id: str) -> tuple[list[str], list[str]]:
    """A change of `memory_id` to `REWRITTEN` an agent asked for, which waits until a
    decision on it is stored. The states of the decisions stored and the audit events
    emitted."""
    decided: list[str] = []
    events: list[str] = []
    change = change_domain.Group(
        memory_id=memory_id, memory_key=OLD, fingerprint=ASKED, action="text",
        value_sha256="", base_version=1, base_sha256="", agent="a", user_id="-",
        session_id="-", asked_by="", asked_agent="bot", asked=1, agents=1,
        last_asked=datetime(2021, 5, 2), last_version=1,
        place=change_domain.Place(datetime(2021, 5, 2), memory_id, ASKED),
    )  # fmt: skip

    async def ready(_migration: int) -> None:
        return None

    async def waiting(*_a: Any, **_kw: Any) -> Any:
        return None if decided else change

    async def texts(*_a: Any, **_kw: Any) -> dict[Any, Any]:
        return {
            (memory_id, ASKED): change_domain.Asked(
                json.dumps(REWRITTEN), "", change_domain.AskLabel()
            )
        }

    async def put(rows: list[dict[str, Any]], **_: Any) -> None:
        decided.extend(r["state"] for r in rows)

    async def emit(event_type: str, **_: Any) -> str:
        events.append(event_type)
        return ""

    monkeypatch.setattr(change_requests, "require_fleet_cached", ready)
    monkeypatch.setattr(change_requests, "_open_change", waiting)
    monkeypatch.setattr(change_store, "texts", texts)
    monkeypatch.setattr(change_store, "put", put)
    monkeypatch.setattr(audit, "emit", emit)
    return decided, events


async def test_an_accept_of_a_decision_its_label_would_store_apart_leaves_the_change_waiting(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch, recorded: Recorded
) -> None:
    """Fails when an accepted change request of a decision stored in its target itself, by
    a person whose run read a row whose label set names `s`, is stored, there or apart, or
    settles the change: a decision's record is kept only beside a row of its namespace,
    so the accept is refused as the person's memory.update_by_id of the text is, 422
    `label_too_wide` with limit 0 and cause `record`, with no version, label set, decision
    or audit event stored, and the change still waits, as a reject of it after shows."""
    _accepting(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None, memory_type="decision")
    head = await _read_head(store, memory_id)
    decided, events = _asked(monkeypatch, memory_id)
    before = list(store.versions)
    recorded.labels.clear()
    decision = ChangeRequestDecideInput(
        org=ORG,
        namespace=NS,
        memory_id=memory_id,
        fingerprint=ASKED,
        decision="accept",
        if_version=int(head.version),
    )
    with pytest.raises(LabelTooWideError) as refused:
        await change_requests.decide(decision)
    detail = refused.value.to_detail()
    assert refused.value.status_code == 422
    assert (detail["reason"], detail["cause"], detail["limit"], detail["namespaces"]) == (
        "label_too_wide",
        "record",
        0,
        ["s"],
    )
    assert refused.value.message == write.REVISION_KIND_LABEL_TEXT.format(names="s")
    assert (store.versions, recorded.labels) == (before, [])
    assert (decided, events) == ([], [])
    # The change still waits: a reject of it is decided and recorded.
    claims = memory_claims(monkeypatch)
    said = await change_requests.decide(decision.model_copy(update={"decision": "reject"}))
    assert (said.decided, said.state) == (True, "rejected")
    assert (decided, events) == (["rejected"], ["memory.change_request"])
    assert store.versions == before and not claims.held


async def test_an_accept_memory_set_refuses_over_the_version_read_is_passed_on_waiting(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accepted change request that memory.set writes into the shadow, which
    memory.set refuses 503 while the memory is still the version the person read (a commit
    contended, not a change since), is answered `MEMORY_MOVED` or not found, though the
    memory did not move, or settles the change: the 503 is passed on, for a resend to read
    again, with nothing stored, and the change still waits, as a reject of it after shows."""
    _accepting(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None, tags=SCOPED)
    head = await _read_head(store, memory_id)
    decided, events = _asked(monkeypatch, memory_id)

    async def contended(body: MemorySetInput, **_: Any) -> Any:
        raise ContendedBeforeCommitError(f"{body.memory_key!r} changed while it was revised")

    monkeypatch.setattr(update_mod, "handle_memory_set", contended)
    before = list(store.versions)
    decision = ChangeRequestDecideInput(
        org=ORG,
        namespace=NS,
        memory_id=memory_id,
        fingerprint=ASKED,
        decision="accept",
        if_version=int(head.version),
    )
    with pytest.raises(LoomServerError) as refused:
        await change_requests.decide(decision)
    _refused_contended(refused)
    assert (store.versions, decided, events) == (before, [], [])
    claims = memory_claims(monkeypatch)
    said = await change_requests.decide(decision.model_copy(update={"decision": "reject"}))
    assert (said.decided, said.state) == (True, "rejected")
    assert (decided, events) == (["rejected"], ["memory.change_request"])
    assert store.versions == before and not claims.held


async def test_an_accept_whose_memory_was_deleted_since_the_read_answers_not_found(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accepted change request that memory.set writes into the shadow, whose
    memory another request deleted after the person read it, answers 503 or `MEMORY_MOVED`
    with no memory to show, or stores the text: memory.set refuses it 503 over the deleted
    version, which the accept answers as a memory no longer there, not found, with nothing
    stored."""
    _accepting(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None, tags=SCOPED)
    (head,) = _live(store, OLD).values()
    deleted = {
        **head,
        "version": int(head["version"]) + 1,
        "tombstoned_at": datetime.now(UTC).replace(tzinfo=None),
    }
    _between_reads(monkeypatch, store, deleted)
    before = list(store.versions)
    with pytest.raises(NotFoundError):
        await _accepted(store, memory_id)
    assert (store.versions, _live(store, OLD)) == ([*before, deleted], {})


def _runs_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """No run record of the request can be read."""

    async def unread(*_a: Any, **_kw: Any) -> RunReads:
        raise run_reads.RunReadsUnavailable("the run's record could not be read")

    monkeypatch.setattr(run_reads, "label_reads", unread)
    monkeypatch.setattr(run_reads, "marked_reads", unread)


@pytest.mark.parametrize("run", ["read-s", "unread"])
@pytest.mark.parametrize("label", [LABELLED, None], ids=["shadow", "target"])
async def test_apply_everywhere_keeps_its_rows_label_whatever_its_run_read(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
    label: LabelSet | None,
    run: str,
) -> None:
    """Fails when memory.apply_everywhere labels its version with what the applier's run
    read, or reads that run at all: it adds no text of its own, as memory.lock adds none,
    so the version keeps the row's label where the row is stored, after a run that read a
    row whose label set names `s` and when no run record can be read, and nothing is
    counted or recorded for a label."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=label, tags=SCOPED)
    (where,) = _live(store, OLD)
    before = _live(store, OLD)[where]
    if run == "unread":
        _runs_unread(monkeypatch)
    recorded.labels.clear()
    counted: list[str] = []
    monkeypatch.setattr(labels, "count_stored", lambda o, _label: counted.append(o))
    out = await _applied(memory_id)
    assert (out.applied, out.scope_after) == (True, "everywhere")
    after = _live(store, OLD)
    assert list(after) == [where]
    assert _changed(before, after[where]) == APPLY_CHANGES
    assert after[where]["tags"] == list(APPLIED)
    assert (recorded.labels, counted) == ([], [])


async def test_apply_everywhere_of_a_target_row_and_its_undo_stay_in_the_target(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.apply_everywhere of a row stored in its target itself, by a bot
    whose run read a row whose label set names `s`, moves the memory into the derived
    shadow, where the namespace's other readers lose it and the undo cannot give it back:
    the version and the undo's both stay in the target, under the row's label, and the
    undo writes the scope tags back."""
    _signed_in(monkeypatch, BOT)
    _run_read(monkeypatch, READ_S)

    async def list_history(
        identity: mr.Identity, memory_key: str, *, scope: Any, limit: int = 100, **_: Any
    ) -> list[HistoryVersion]:
        # The key's versions under the identity: here a target's own rows, which every
        # reader of the target reads.
        rows = [
            r
            for r in store.versions
            if r["memory_key"] == memory_key and r["namespace"] == identity.namespace
        ]
        newest = sorted(rows, key=lambda r: -int(r["version"]))[:limit]
        return [HistoryVersion.from_row(r) for r in newest]

    monkeypatch.setattr(mr, "list_history", list_history)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None, tags=SCOPED)
    (before,) = _live(store, OLD).values()
    assert (await _applied(memory_id)).applied is True
    applied = _live(store, OLD)
    assert list(applied) == [NS] and applied[NS]["tags"] == list(APPLIED)
    out = await _applied(memory_id, undo=True)
    assert (out.applied, out.reason, out.scope_after) == (True, "", "session")
    undone = _live(store, OLD)
    assert list(undone) == [NS] and undone[NS]["tags"] == list(SCOPED)
    labelled = {c: undone[NS][c] for c in LABEL_COLUMNS}
    assert labelled == {c: before[c] for c in LABEL_COLUMNS}


async def _tagged(store: MemoryStore, memory_id: str, label: LabelSet | None) -> str:
    """The decision miner's tag write of `memory_id`, flagged `source-changed`, from a
    document it derived `label` for."""
    head = await _read_head(store, memory_id)
    tags = [*head.tags, "source-changed"]
    return await decision_extract._set_tags(head, tags, label=label)


@pytest.mark.parametrize("asking", [None, BOT], ids=["no-request", "bot-request"])
async def test_the_miners_tag_write_stores_its_documents_removal_with_its_rows_label(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    recorded: Recorded,
    asking: AuthInfo | None,
) -> None:
    """Fails when the decision miner's tag write of a decision that lacks the removal of
    the document it mines keeps the decision's label alone, served to readers the
    document's label leaves out, though the flag is drawn from that document; or when it
    takes a label from the reads of a request it runs in. The write stores the removal
    joined with the row's label, in place, its label's set first, as the miner's own
    decision.record of the row stores it."""
    if asking is not None:
        _signed_in(monkeypatch, asking)
        _run_read(monkeypatch, READ_S)
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None, memory_type="decision")
    (before,) = _live(store, OLD).values()
    recorded.labels.clear()
    assert await _tagged(store, memory_id, MINED) == ""
    after = _live(store, OLD)
    assert list(after) == [NS]
    (stored,) = recorded.labels
    assert (stored.entries, stored.reach_removed) == ((), DECLASSIFIED)
    assert {c: after[NS][c] for c in LABEL_COLUMNS} == labels.label_columns(stored)
    assert _changed(before, after[NS]) == TAG_CHANGES | {"reach_removed"}


@pytest.mark.parametrize("mined", [None, MINED], ids=["drops-nothing", "carried"])
async def test_the_miners_tag_write_never_widens_its_rows_readers(
    store: MemoryStore, recorded: Recorded, mined: LabelSet | None
) -> None:
    """Fails when the decision miner's tag write of a decision whose label drops what its
    document drops stores another label than the row's, where the document's label drops
    nothing or drops what the row drops already: a write the server makes for no request
    leaves the row's readers as they are, unless its own label narrows them."""
    memory_id = await _set(
        "Deploys freeze on Friday.", key=OLD, label=MINED, memory_type="decision"
    )
    (before,) = _live(store, OLD).values()
    assert {c: before[c] for c in LABEL_COLUMNS} == labels.label_columns(MINED)
    recorded.labels.clear()
    assert await _tagged(store, memory_id, mined) == ""
    after = _live(store, OLD)
    assert list(after) == [NS]
    assert _changed(before, after[NS]) == TAG_CHANGES
    assert recorded.labels == []


async def test_the_miners_tag_write_its_row_cannot_carry_is_refused(
    store: MemoryStore, recorded: Recorded
) -> None:
    """Fails when the decision miner's tag write, from a document whose label names a
    namespace, stores the flag over a decision of the target itself, served to every
    reader of the target: a decision's record is kept only beside a row of its
    namespace, so the write is refused in a kind row's words, with nothing stored."""
    memory_id = await _set("Deploys freeze on Friday.", key=OLD, label=None, memory_type="decision")
    before = list(store.versions)
    recorded.labels.clear()
    with pytest.raises(LabelTooWideError) as refused:
        await _tagged(store, memory_id, MINED_NAMED)
    assert refused.value.to_detail()["cause"] == "record"
    assert (store.versions, recorded.labels) == (before, [])


needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _history_row(
    namespace: str, memory_id: str, version: int, tags: tuple[str, ...], label: Any
) -> str:
    """One version of key `OLD` of agent `a` under `namespace`, as loom.memory_versions holds
    it, with `label`'s columns (none for an unlabelled row)."""
    entries = list(label.entries) if label is not None else []
    set_id = label.label_set_id if label is not None else 0
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{OLD}', 'semantic', 'v{version}', {version},"
        f" '{memory_id}', {list(tags)}, '', {entries}, {set_id}, [], '{version:064d}')"
    )


@needs_clickhouse
async def test_a_shadows_history_lists_only_the_versions_its_targets_scope_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `list_history` of a key of the derived shadow judges its versions by the
    shadow's own name, whose scope holds none of its label sets and admits every version:
    a version under a set the request does not read is listed, and an undo of
    memory.apply_everywhere could write back its tags. The versions are judged by the
    target's scope, as a read of the target judges its shadow's rows: the shadow's
    versions the request reads, its own kept one included, are listed, and the target's
    own rows of the key are not. A read of the target lists its rows and the shadow's
    readable ones, as before."""
    asked: list[tuple[str, ...] | None] = []

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        # The loader reads no label set for a reserved name, such as a shadow's.
        asked.append(targets)
        if targets is not None and any(naming.is_reserved_name(t) for t in targets):
            return label_scope.LabelScope(targets=targets)
        shadows = {SHADOW: tuple(SETS)}
        return label_scope.LabelScope(targets=targets, shadows=shadows, kept={SHADOW: KEPT_SETS})

    monkeypatch.setattr(label_scope, "_loader", loader)
    shadow_id, target_id = (
        "00000000-0000-0000-0000-0000000000a1",
        "00000000-0000-0000-0000-0000000000b2",
    )
    versions = ", ".join(
        (
            _history_row(SHADOW, shadow_id, 1, SCOPED, HIDDEN),
            _history_row(SHADOW, shadow_id, 2, SCOPED, KEPT),
            _history_row(SHADOW, shadow_id, 3, APPLIED, LABELLED),
            _history_row(NS, target_id, 4, SCOPED, None),
        )
    )
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, value, version, memory_id, tags, source_class,"
        f" input_namespaces, label_set_id, reach_removed, content_sha256) VALUES {versions}",
    )
    identity = mr.Identity(org=ORG, namespace=SHADOW, agent="a")
    listed = await history.list_history(identity, OLD, scope=WHOLE_NAMESPACE, ch=ch)
    assert [(v.namespace, v.version) for v in listed] == [(SHADOW, 3), (SHADOW, 2)]
    assert asked == [(NS,)]
    of_target = identity.model_copy(update={"namespace": NS})
    listed = await history.list_history(of_target, OLD, scope=WHOLE_NAMESPACE, ch=ch)
    assert [(v.namespace, v.version) for v in listed] == [(NS, 4), (SHADOW, 3), (SHADOW, 2)]
