"""A namespace snapshot holds the per-item rows its request's scope serves, and a restore
stores each row with exactly the label Loom can verify.

Defects these fail on: a snapshot that exports another writer's per-item row by default,
serves a row a collection's bulk limit refuses, or miscounts what it leaves out; a seal
that a JavaScript client's rounding of the version breaks, or that survives an edit; a
restore that trusts a payload's entries without a stored version or a seal, verifies a
version in a namespace its caller does not administer, writes a row only another person
reads, stores a decision's or another kind's row in the derived shadow, counts one it
leaves out by where a version its caller is not served lies, stores a sealed row's
items after the label that carries them, or keeps store figures that tell a stored version
its caller may not read from none, or where it lies.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, namespace_labels
from server.core import (
    audit_label,
    label_scope,
    naming,
    per_item_scope,
    pg,
    request_work,
    secrets_at_rest,
)
from server.core.errors import DerivationPendingError, OverloadedError
from server.core.event_source import STORE_PARTS_WITHHELD
from server.core.hashing import sha256_value
from server.core.label_scope import ItemRef, LabelScope
from server.core.per_item_scope import BULK_LIMIT, RECALL_LIMIT, Items, PerItemScope, Rows
from server.identity.api.models import _SnapshotItem, _SnapshotLabelledRow, _SnapshotMemoryRow
from server.identity.app import per_item_limits
from server.knowledge.app import item_check
from server.memory import store
from server.memory.app import labels, snapshot_rows
from server.memory.domain.labels import LabelSet
from server.memory.store.history import HistoryTarget
from server.observability.event_args import request_work_columns
from server.settings import settings
from server.transport.http import server_timing_header

ME, OTHER = "human:ana", "human:bo"
SHADOW = naming.shadow_of("team")
DOC = ItemRef("acl-" + "a" * 24, "https://docs.example.com/plan")
MINE_KEPT = label_scope.kept_entry("ana")
THEIRS_KEPT = label_scope.kept_entry("bo")
# The label sets of the shadow: namespace entries only, then one carrying DOC, then a
# person's kept entry.
PLAIN_SET, ITEM_SET, KEPT_SET = 1, 2, 3


def _found(key: str, *, actor: str = ME, set_id: int = 0, entries: tuple[str, ...] = ()) -> dict:
    return {
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
        "memory_key": key,
        "actor": actor,
        "namespace": SHADOW if set_id else "team",
        "label_set_id": set_id,
        "input_namespaces": list(entries),
        "reach_removed": [],
        "created_at": key,
    }


FOUND = [
    _found("plain"),
    _found("labelled", set_id=PLAIN_SET, entries=("ops#5",)),
    _found("mine", set_id=ITEM_SET, entries=("ops#5",)),
    _found("theirs", actor=OTHER, set_id=ITEM_SET, entries=("ops#5",)),
    _found("kept", set_id=KEPT_SET, entries=(MINE_KEPT,)),
]
# Live kept rows of the shadow, the caller's own and one kept for another person.
KEPT_IN_SHADOW = 2


class _CH:
    def __init__(self, found: list[dict] = FOUND) -> None:
        self.scopes: list[PerItemScope] = []
        self.found = found

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        self.scopes.append(per_item_scope.current())
        return [dict(r) for r in self.found]

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, int]:
        assert (params["shadow"], params["kept"]) == (SHADOW, label_scope.KEPT_SUFFIX)
        return {"n": KEPT_IN_SHADOW}


@pytest.fixture
def team(monkeypatch: pytest.MonkeyPatch) -> _CH:
    """The namespace `team` as the caller reads it: DOC's list admits the caller, and the
    collection that copies DOC sets a bulk limit of `people`."""

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(
            targets=("team",),
            shadows={SHADOW: (PLAIN_SET, ITEM_SET, KEPT_SET)},
            per_item={SHADOW: frozenset({ITEM_SET})},
        )

    async def carried(org: str, wanted: Any) -> dict:
        return {(s, i): (9, (DOC,)) if i == ITEM_SET else (0, ()) for s, i in wanted}

    async def collections(org: str, mirrors: Any) -> dict[str, str]:
        return {m: "docs" for m in mirrors}

    async def limits(org: str, names: Any) -> dict:
        return {n: {RECALL_LIMIT: "any", BULK_LIMIT: "people"} for n in names}

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(labels, "derivation_gated", AsyncMock(return_value=True))
    monkeypatch.setattr(labels, "items_of_sets", carried)
    monkeypatch.setattr(item_check, "collections_of", collections)
    monkeypatch.setattr(per_item_limits, "limits_for", limits)
    return _CH()


def _scope(items: Items, rows: Rows, clamp: frozenset[str] = frozenset()) -> PerItemScope:
    return PerItemScope(items, rows, clamp=clamp, own_actor=ME, counts=True)


@pytest.mark.parametrize(
    ("scope", "served", "left_out", "kept_left_out", "setting"),
    [
        # The bulk default: the caller's own per-item rows.
        (_scope(Items.NONE, Rows.OWN), ["mine", "kept"], 1, 1, None),
        # `include_per_item: false`: none. DOC counts once for the two rows that carry it,
        # and the kept row that carries no document by itself.
        (_scope(Items.NONE, Rows.NONE), [], 2, 2, None),
        # `true` with no limit: every one the caller's check admits.
        (_scope(Items.ADMITTED, Rows.ADMITTED), ["mine", "theirs", "kept"], 0, 1, None),
        # `true` for a caller the collection's bulk limit refuses: its own rows still.
        (
            _scope(Items.ADMITTED, Rows.ADMITTED, frozenset({BULK_LIMIT})),
            ["mine", "kept"],
            1,
            1,
            BULK_LIMIT,
        ),
    ],
)
async def test_a_snapshot_serves_the_per_item_rows_its_scope_says_and_counts_the_rest(
    team: _CH,
    scope: PerItemScope,
    served: list[str],
    left_out: int,
    kept_left_out: int,
    setting: str | None,
) -> None:
    with per_item_scope.bound(scope), request_work.collect_served() as noted:
        read = await snapshot_rows.read_namespace(team, org="o", namespace="team")
        applied = per_item_scope.applied_entry()
    assert [r["memory_key"] for r in read.rows] == ["plain", "labelled"]
    assert [r["memory_key"] for r, _ in read.labelled] == served
    assert all(
        items == ((DOC,) if r["label_set_id"] == ITEM_SET else ()) for r, items in read.labelled
    )
    assert read.kept_left_out == kept_left_out
    assert applied is not None
    assert (applied.left_out, applied.setting) == (left_out, setting)
    # The rows are read under the caller's own item check, which no collection limit clamps,
    # and which marks no call where the request serves no document.
    assert {(s.items, s.clamp, s.counts, s.checks_rows) for s in team.scopes} == {
        (Items.ADMITTED, frozenset(), False, scope.items is Items.NONE)
    }
    # The label set of each per-item row served, for the run's record of its reads.
    assert noted.admitted == ({SHADOW: {ITEM_SET, KEPT_SET}} if served else {})


BULK_CLAMPED = _scope(Items.ADMITTED, Rows.ADMITTED, frozenset({BULK_LIMIT}))


async def test_a_refused_document_counts_once_however_many_rows_and_reads_carry_it(
    team: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the snapshot counts the rows a limit leaves out by their ids while its
    audit tail's label scope counts the same document by its key: three other writers'
    rows carrying DOC, beside an audit row labelled with DOC's set, would count four where
    the caller's access admits one document."""
    found = [
        *FOUND,
        *(_found(f"theirs-{n}", actor=OTHER, set_id=ITEM_SET, entries=("ops#5",)) for n in (2, 3)),
    ]

    async def request_scope(org: str, targets: Any) -> LabelScope:
        """The request's own scope of `team` under the limit, noted as the loader notes it."""
        scope = LabelScope(
            targets=("team",),
            shadows={SHADOW: (PLAIN_SET, KEPT_SET)},
            own_only={SHADOW: frozenset({ITEM_SET})},
            own_actor=ME,
            left_out=frozenset({per_item_scope.left_out_key(DOC.mirror, DOC.source_uri)}),
            clamped=frozenset({BULK_LIMIT}),
        )
        namespace_labels._note_taken(scope)
        return scope

    label = {"namespace": SHADOW, "label_set_id": ITEM_SET, "input_namespaces": ["ops#5"]}
    with per_item_scope.bound(BULK_CLAMPED):
        read = await snapshot_rows.read_namespace(_CH(found), org="o", namespace="team")
        monkeypatch.setattr(label_scope, "scope", request_scope)
        await audit_label.served("o", [json.dumps({audit_label.FIELD: [label]})])
        applied = per_item_scope.applied_entry()
    assert [r["memory_key"] for r, _ in read.labelled] == ["mine", "kept"]
    assert applied is not None
    assert (applied.left_out, applied.setting) == (1, BULK_LIMIT)


async def test_a_check_that_fails_in_a_snapshot_names_no_count(
    team: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an item check that raised under the snapshot's own scope leaves the
    request's count exact: the rows it hid are counted nowhere."""

    async def check(org: str, items: Any) -> Any:
        raise RuntimeError("directory unreachable")

    async def scope(org: str, targets: Any) -> LabelScope:
        await namespace_labels.items_admitted(org, [DOC])
        return LabelScope(targets=("team",), shadows={SHADOW: (PLAIN_SET, KEPT_SET)})

    monkeypatch.setattr(label_scope, "_item_check", check)
    monkeypatch.setattr(label_scope, "scope", scope)
    with per_item_scope.bound(BULK_CLAMPED):
        await snapshot_rows.read_namespace(team, org="o", namespace="team")
        applied = per_item_scope.applied_entry()
    assert applied is not None and applied.left_out is None


async def test_a_read_with_no_scope_bound_reads_no_per_item_row(team: _CH) -> None:
    """A worker's or a test's read: the `none` ceiling, with nothing counted or apart. A
    kept row, whose label carries no item, is left out too."""
    with per_item_scope.bound(per_item_scope.UNBOUND):
        read = await snapshot_rows.read_namespace(team, org="o", namespace="team")
    assert read.labelled == [] and read.kept_left_out == 0
    assert "kept" not in [r["memory_key"] for r in read.rows]
    assert [s.rows for s in team.scopes] == [Rows.NONE]


@pytest.mark.parametrize("reads_shadow", [True, False])
async def test_under_postgres_the_kept_rows_are_counted_in_one_statement_beside_the_pages(
    team: _CH, monkeypatch: pytest.MonkeyPatch, reads_shadow: bool
) -> None:
    """Fails when a snapshot under the Postgres authority counts the shadow's kept rows from
    the heads its pages serve, which leave out every kept row its caller cannot read, or
    pages the shadow twice to count them. One count answers whether or not the scope reads
    a set of the shadow; a scope that reads none pages none of its heads."""
    heads = {
        "team": [dict(FOUND[0])],
        SHADOW: [
            dict(FOUND[4]),
            _found("theirs-kept", actor=OTHER, set_id=KEPT_SET + 1, entries=(THEIRS_KEPT,)),
        ],
    }
    asked: list[tuple[str, Any]] = []

    async def page(
        org: str, namespace: str, label: LabelScope, *, after: Any = None
    ) -> tuple[list[dict], Any]:
        """One page of the name's heads, those the condition admits (`label_scope.admits`),
        and the key it ends at; the page after it is empty."""
        asked.append((namespace, after))
        found = [] if after is not None else heads.get(namespace, [])
        served = [dict(h) for h in found if label_scope.admits(h, label, table="loom.memory")]
        return served, (found[-1]["memory_key"] if found else None)

    async def scope(org: str, targets: Any) -> LabelScope:
        shadows = {SHADOW: (KEPT_SET,)} if reads_shadow else {}
        return LabelScope(targets=("team",), shadows=shadows)

    counted = AsyncMock(return_value=len(heads[SHADOW]))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(snapshot_rows.pg_memory, "served_heads_page", page)
    monkeypatch.setattr(snapshot_rows.pg_memory, "kept_head_count", counted)
    with per_item_scope.bound(_scope(Items.NONE, Rows.OWN)):
        read = await snapshot_rows.read_namespace(team, org="o", namespace="team")
    paged = ["team", "team", *([SHADOW, SHADOW] if reads_shadow else [])]
    assert [name for name, _ in asked] == paged
    counted.assert_awaited_once_with("o", SHADOW)
    assert [r["memory_key"] for r in read.rows] == ["plain"]
    # The caller's own kept row is served, and the other person's is counted.
    assert [r["memory_key"] for r, _ in read.labelled] == (["kept"] if reads_shadow else [])
    assert read.kept_left_out == (1 if reads_shadow else 2)


async def test_the_journal_answers_the_versions_it_holds_and_clickhouse_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the restore's match reads ClickHouse for a span the Postgres journal holds
    a version of, misses a version only ClickHouse holds, binds the journal's spans in
    another shape than the three arrays the statement unnests, reads either store without
    the ids that narrow its read, or sends a span no store can hold (versions past a bigint
    or not above 0), uncut."""
    from server.memory.store import history

    journal_id = "11111111-1111-4111-8111-111111111111"
    delivered_id = "22222222-2222-4222-8222-222222222222"
    sent: list[tuple[str, tuple[Any, ...]]] = []

    def target(memory_id: str, version: int) -> dict[str, Any]:
        return {
            "org": "o",
            "memory_id": memory_id,
            "namespace": SHADOW,
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": "k",
            "version": version,
            "content_sha256": "",
            "input_namespaces": ["ops#5"],
            "label_set_id": ITEM_SET,
            "reach_removed": [],
        }

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return [target(journal_id, 7)]

    class _Delivered:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            assert params["spans"] == [(delivered_id, 8, 10)], params
            assert params["ids"] == [delivered_id], params
            return [target(delivered_id, 9)]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    spans = [
        (journal_id, 6, 8),
        (delivered_id, 8, 10),
        (journal_id, history.VERSION_MAX + 1, history.VERSION_MAX + 9),
        (delivered_id, -3, 0),
    ]
    found = await history.find_history_targets("o", spans, ch=_Delivered())
    assert sorted((t.memory_id, t.version) for t in found) == [(journal_id, 7), (delivered_id, 9)]
    assert {t.label_set_id for t in found} == {ITEM_SET}
    ((sql, args),) = sent
    assert "unnest($2::uuid[], $3::bigint[], $4::bigint[])" in sql
    assert "memory_id = ANY($2::uuid[])" in sql  # the index on (org, memory_id)
    # The spans the store can hold, in the three arrays the statement unnests.
    assert args == ("o", [uuid.UUID(journal_id), uuid.UUID(delivered_id)], [6, 8], [8, 10])


# ------------------------------------------------------------------------ the seal


def _payload(
    key: str,
    *,
    entries: tuple[str, ...] = (),
    items: tuple[ItemRef, ...] = (),
    value: str = '"v"',
    version: int = 1_767_225_600_123_456_789,
    memory_type: str = "semantic",
    tags: tuple[str, ...] = (),
) -> _SnapshotLabelledRow:
    return _SnapshotLabelledRow(
        memory_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
        agent="a",
        user_id="-",
        session_id="-",
        run_id="-",
        memory_key=key,
        memory_type=memory_type,
        tags=list(tags),
        value=value,
        confidence=1.0,
        source_trace="",
        pinned=False,
        version=version,
        version_text=str(version),
        content_sha256=sha256_value(value),
        input_namespaces=list(entries),
        items=[_SnapshotItem(mirror=i.mirror, source_uri=i.source_uri) for i in items],
    )


@pytest.fixture
def sealing_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "sealing_secret", "unit-test-root")
    monkeypatch.setattr(settings, "sealing_secret_previous", "")


def _verifies(org: str, namespace: str, row: _SnapshotMemoryRow) -> bool:
    text = snapshot_rows.seal_text(org, namespace, row)
    return secrets_at_rest.mac_ok(snapshot_rows.SEAL_PURPOSE, text, row.seal)


def test_a_seal_survives_a_client_that_rounds_the_version_and_drops_defaults(
    sealing_root: None,
) -> None:
    row = _payload("mine", entries=("ops#5",), items=(DOC,))
    snapshot_rows.seal_rows("o", "team", [row])
    assert len(row.seal) == 64
    sent = json.loads(row.model_dump_json(exclude_defaults=True))
    sent["version"] = float(sent["version"])  # what JSON.parse gives a JavaScript client
    back = _SnapshotLabelledRow.model_validate(sent)
    assert back.version != row.version and _verifies("o", "team", back)
    assert snapshot_rows._version_span(back) == (row.version,) * 3
    # Any edit of the row, or another org or source namespace, breaks it.
    assert not _verifies("o", "other", back)
    assert not _verifies("acme", "team", back)
    for edit in (
        {"input_namespaces": ["ops#5", "hr#1"]},
        {"items": []},
        {"value": '"w"'},
        {"applies_when": ["edited"]},
        {"readers": ["ana"]},
        {"version_text": "1"},
    ):
        assert not _verifies("o", "team", back.model_copy(update=edit)), edit


def test_a_deployment_with_no_sealing_root_seals_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "sealing_secret", "")
    monkeypatch.setattr(settings, "sealing_kms_key", "")
    row = _payload("mine")
    snapshot_rows.seal_rows("o", "team", [row])
    assert row.seal == ""


# ------------------------------------------------------------------- the restore plan


class _World:
    """What a restore's plan reads: the stored versions, the caller's admin reach and label
    scope of `team`, the item sets of the shadows, and the caller's per-item reads, which
    label every row they settle with `items`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.stored: dict[tuple[str, int], HistoryTarget] = {}
        self.admin: bool | None = True
        self.items: tuple[ItemRef, ...] = ()
        self.settled: list[tuple[str, ...]] = []
        # The label the caller's reads give a write of content into the target.
        self.read = LabelSet((), (), "person", "person")
        # The sets of the shadow the caller reads, and the removals of `team` it does not hold.
        self.readable: tuple[int, ...] = (PLAIN_SET, ITEM_SET, KEPT_SET)
        self.unheld: tuple[str, ...] = ()

        async def scope(org: str, targets: Any) -> LabelScope:
            # A version of the shadow is judged under the scope of its target.
            assert list(targets) == ["team"]
            every = frozenset({PLAIN_SET, ITEM_SET, KEPT_SET})
            return LabelScope(
                targets=("team",),
                unheld={"team": self.unheld},
                shadows={SHADOW: self.readable},
                loaded={SHADOW: every},
                kept={SHADOW: frozenset({KEPT_SET})},
            )

        async def find(org: str, spans: Any, *, ch: Any) -> list[HistoryTarget]:
            return [
                t
                for (memory_id, version), t in self.stored.items()
                for m, first, last in spans
                if m == memory_id and first <= version <= last
            ]

        async def reach(org: str, namespace: str, role: Any = None) -> bool | None:
            return self.admin

        async def carried(org: str, wanted: Any) -> dict:
            return {p: (9, (DOC,)) for p in wanted}

        async def reads(ctx: Any) -> tuple[LabelSet, str]:
            return self.read, "reads"

        async def settle(ctx: Any, label: Any, found: Any) -> Any:
            assert found == "reads"
            self.settled.append(label.entries)
            return replace(label, items=self.items, item_set_id=9 if self.items else 0)

        async def person(ctx: Any, label: Any, requested: str) -> str:
            return "ana" if MINE_KEPT in label.entries else ""

        monkeypatch.setattr(store, "find_history_targets", find)
        monkeypatch.setattr(authz, "row_reach", reach)
        monkeypatch.setattr(label_scope, "scope", scope)
        monkeypatch.setattr(labels, "items_of_sets", carried)
        monkeypatch.setattr(labels, "item_set_for", AsyncMock(return_value=9))
        monkeypatch.setattr(labels, "restore_reads", reads)
        monkeypatch.setattr(labels, "_attributed", settle)
        monkeypatch.setattr(
            labels, "held_by_writer", lambda ctx, e: label_scope.person_of(e) == "ana"
        )
        monkeypatch.setattr(labels, "person_user", person)

    def store_version(
        self, row: _SnapshotMemoryRow, namespace: str, *, version: int = 0, **label: Any
    ) -> None:
        """A stored version of `row`'s memory and text: the one its `version_text` names,
        or `version`."""
        version = version or int(row.version_text)
        self.stored[(row.memory_id, version)] = HistoryTarget(
            namespace=namespace,
            agent="a",
            user_id="-",
            session_id="-",
            memory_key=row.memory_key,
            version=version,
            org="o",
            memory_id=row.memory_id,
            content_sha256=sha256_value(row.value),
            **label,
        )

    async def plan(self, *rows: _SnapshotMemoryRow) -> tuple[list, snapshot_rows.RestoreCounts]:
        """The plan, and its counts once each planned row is written."""
        planned, counts = await snapshot_rows.restore_plan(
            rows,
            org="o",
            target="dest",
            payload_org="o",
            source_namespace="team",
            snapshot_id="s1",
            ch=None,
        )
        for r in planned:
            counts.count(r)
        return planned, counts


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


async def test_a_row_matching_a_stored_version_takes_that_versions_label(world: _World) -> None:
    """The payload's entries are not read: a version of a namespace the caller
    administers is reinstated with its entries, removals and items as stored."""
    row = _payload("mine")  # its entries stripped from the file
    world.store_version(
        row,
        SHADOW,
        input_namespaces=("ops#5",),
        label_set_id=ITEM_SET,
        reach_removed=("hr#2:everyone",),
    )
    ((planned,), counts) = await world.plan(row)
    label = planned.label
    assert (label.entries, label.reach_removed) == (("ops#5",), ("hr#2:everyone",))
    assert (label.items, label.item_set_id, planned.new_items) == ((DOC,), 9, False)
    assert counts.nonzero() == {} and world.settled == []


@pytest.mark.parametrize(("offset", "matched"), [(0, True), (-300, True), (4096, False)])
async def test_a_version_a_client_rounded_through_a_double_matches_the_nearest_stored_one(
    world: _World, offset: int, matched: bool
) -> None:
    """An earlier release's file saved from the dashboard: no `version_text`, and each
    `version` as JSON.parse rounded it to a double and JSON.stringify printed it, in the
    double's shortest digits. Fails when such a row matches no stored version and is
    written as the caller's content, or matches a version of its memory further off than
    that rounding."""
    row = _payload("mine")
    world.store_version(
        row, SHADOW, version=row.version + offset, input_namespaces=("ops#5",), label_set_id=1
    )
    printed = int(Decimal(repr(float(row.version))))
    sent = row.model_copy(update={"version": printed, "version_text": ""})
    assert sent.version != row.version
    ((planned,), counts) = await world.plan(sent)
    if matched:
        assert planned.label.entries == ("ops#5",) and counts.nonzero() == {}
    else:
        assert planned.label.entries == () and counts.nonzero() == {"written_as_content": 1}


async def test_an_unverified_row_takes_the_label_its_callers_reads_give_a_write(
    world: _World,
) -> None:
    """Fails when a row Loom cannot verify is labelled by the caller's per-item reads alone:
    the namespaces the caller's run read label it as they label a write of its text into
    the target, beside the row's own namespace entries."""
    world.read = LabelSet(("hr#1",), (), "bot", "service_account")
    ((planned,), counts) = await world.plan(_payload("hand-made", entries=("ops#5",)))
    assert planned.label.entries == ("hr#1", "ops#5") == world.settled[0]
    assert counts.nonzero() == {"written_as_content": 1}


@pytest.mark.parametrize("edit", ["not_admin", "other_text", "other_cues"])
async def test_a_version_the_caller_may_not_vouch_for_verifies_nothing(
    world: _World, edit: str
) -> None:
    row = _payload("mine", entries=("ops#5",))
    world.store_version(row, SHADOW, input_namespaces=("hr#1",), label_set_id=ITEM_SET)
    if edit == "not_admin":
        world.admin = False
    elif edit == "other_cues":
        row = row.model_copy(update={"applies_when": ["edited"]})
    else:
        row = row.model_copy(update={"value": '"edited"'})
    ((planned,), counts) = await world.plan(row)
    # Written as the caller's content: the payload's namespace entries, settled.
    assert planned.label.entries == ("ops#5",) and world.settled == [("ops#5",)]
    assert counts.nonzero() == {"written_as_content": 1}


async def test_an_unread_grant_refuses_the_restore(world: _World) -> None:
    row = _payload("mine")
    world.store_version(row, SHADOW, input_namespaces=("ops#5",), label_set_id=ITEM_SET)
    world.admin = None
    with pytest.raises(DerivationPendingError):
        await world.plan(row)


@pytest.mark.parametrize("with_cues", [False, True])
async def test_a_sealed_row_takes_its_own_label_and_items(
    world: _World, sealing_root: None, with_cues: bool
) -> None:
    row = _payload("mine", entries=("ops#5",), items=(DOC,))
    if with_cues:
        row = row.model_copy(update={"applies_when": ["replica lag"]})
        world.store_version(row, SHADOW, input_namespaces=("ops#5",), label_set_id=ITEM_SET)
    snapshot_rows.seal_rows("o", "team", [row])
    ((planned,), counts) = await world.plan(row)
    assert (planned.label.entries, planned.label.items) == (("ops#5",), (DOC,))
    assert (planned.label.item_set_id, planned.new_items) == (9, True)
    assert counts.nonzero() == {} and world.settled == []
    # An edited sealed row is the caller's content: its items are dropped.
    edited = row.model_copy(update={"input_namespaces": ["ops#5", "hr#1"]})
    ((planned,), counts) = await world.plan(edited)
    assert (planned.label.items, planned.new_items) == ((), False)
    assert counts.nonzero() == {"written_as_content": 1}
    # So is one whose seal was edited into text no seal is, not even ASCII.
    forged = row.model_copy(update={"seal": "é" * 64})
    ((planned,), counts) = await world.plan(forged)
    assert counts.nonzero() == {"written_as_content": 1}


async def test_an_unverified_row_is_the_callers_content_kept_or_labelled_and_tagged(
    world: _World,
) -> None:
    plain = _payload("plain")
    mine = _payload("kept", entries=(MINE_KEPT,), items=(DOC,))
    theirs = _payload("theirs", entries=(THEIRS_KEPT,))
    planned, counts = await world.plan(plain, mine, theirs)
    assert [r.memory.memory_key for r in planned] == ["plain", "kept"]
    first, kept = planned
    assert (first.label.entries, first.tags, first.user_id) == ((), None, None)
    # The caller's kept entry stays, stored under the caller, and the row is tagged.
    assert MINE_KEPT in kept.label.entries and kept.user_id == "ana"
    assert kept.label.items == () and kept.tags == (snapshot_rows.restored_tag("s1"),)
    assert counts.nonzero() == {
        "written_as_content": 2,
        "kept": 1,
        "skipped_foreign_person": 1,
    }
    # What the caller read labels a row as a write's content.
    world.items = (DOC,)
    ((labelled,), counts) = await world.plan(plain)
    assert labelled.label.items == (DOC,) and labelled.tags == ("restored:s1",)
    assert counts.nonzero() == {"written_as_content": 1, "labelled": 1}


@pytest.mark.parametrize("entry", ["user:bo", "user:bo/helper", "user:Bo#0"])
async def test_an_unverified_row_another_person_reads_is_not_written(
    world: _World, entry: str
) -> None:
    """Fails when a row Loom cannot verify whose plain person entry names someone other than
    its caller is written: the entry would file it under that person, for them alone."""
    planned, counts = await world.plan(_payload("theirs", entries=("ops#5", entry)))
    assert planned == [] and world.settled == []
    assert counts.nonzero() == {"skipped_foreign_person": 1}
    # The caller's own person entry stays on the row.
    ((mine,), counts) = await world.plan(_payload("mine", entries=("ops#5", "user:ana/helper")))
    assert mine.label.entries == ("ops#5", "user:ana/helper")
    assert counts.nonzero() == {"written_as_content": 1}


@pytest.mark.parametrize(
    ("memory_type", "tags"),
    [
        ("decision", ()),
        ("requirement", ()),
        ("hypothesis", ()),
        ("experiment", ()),
        ("semantic", ("decision",)),
    ],
)
async def test_a_kinds_row_its_label_stores_apart_is_skipped_and_the_rest_restore(
    world: _World, sealing_root: None, memory_type: str, tags: tuple[str, ...]
) -> None:
    """Fails when a restore stores a decision's or another kind's row in the target's
    derived shadow, where no typed record pairs with it: a row reinstated with a stored
    version's entries, a sealed row with its own, and one the caller's reads label are
    each left out and counted `skipped_kind_row_apart`. The same kind's row its label
    stores in the target, and a labelled row of another type, restore."""
    kind = {"memory_type": memory_type, "tags": tags}
    matched = _payload("matched", **kind)
    world.store_version(matched, SHADOW, input_namespaces=("ops#5",), label_set_id=PLAIN_SET)
    sealed = _payload("sealed", entries=("ops#5",), **kind)
    other = _payload("other", entries=("ops#5",))
    snapshot_rows.seal_rows("o", "team", [sealed, other])
    unlabelled = _payload("unlabelled", **kind)
    world.store_version(unlabelled, "team")
    world.read = LabelSet(("hr#1",), (), "bot", "service_account")
    read = _payload("read", **kind)
    planned, counts = await world.plan(matched, sealed, unlabelled, other, read)
    assert [(r.memory.memory_key, r.label.stored_apart) for r in planned] == [
        ("unlabelled", False),
        ("other", True),
    ]
    assert counts.nonzero() == {"skipped_kind_row_apart": 3}
    rows = snapshot_rows.restore_rows(
        planned,
        org="o",
        target_namespace="dest",
        rebind_agent=None,
        version_base=1,
        actor=ME,
    )
    assert [r["namespace"] for r in rows] == ["dest", naming.shadow_of("dest")]


def _forged_on(world: _World, where: str) -> _SnapshotLabelledRow:
    """A payload row retyped a decision on the memory id, version and text of a stored
    version: one of the shadow (`apart`), or one of `team` that carries a removal entry
    and no other (`removal`), which is stored in the namespace."""
    row = _payload("forged", memory_type="decision")
    if where == "apart":
        world.store_version(row, SHADOW, input_namespaces=("hr#1",), label_set_id=PLAIN_SET)
    else:
        world.store_version(row, "team", reach_removed=("hr#2:everyone",))
    return row


@pytest.mark.parametrize("where", ["apart", "removal"])
async def test_a_kinds_row_on_a_version_the_caller_is_not_served_counts_alike_wherever_it_lies(
    world: _World, where: str
) -> None:
    """Fails when the count of the kinds' rows a restore left out depends on where a
    stored version the caller is not served lies: a forged decision row matched to such a
    version is left out and counted `skipped_kind_row_apart` whether the version is stored
    in the derived shadow or in the namespace, hidden by a removal entry alone, and
    nothing of it is written."""
    world.readable, world.unheld = (), ("hr#2:everyone",)
    planned, counts = await world.plan(_forged_on(world, where))
    assert planned == [] and world.settled == []
    assert counts.nonzero() == {"skipped_kind_row_apart": 1}
    rows = snapshot_rows.restore_rows(
        planned, org="o", target_namespace="dest", rebind_agent=None, version_base=1, actor=ME
    )
    assert rows == []


@pytest.mark.parametrize(("where", "restored"), [("apart", False), ("removal", True)])
async def test_a_kinds_row_on_a_version_the_caller_is_served_is_judged_by_where_it_lies(
    world: _World, where: str, restored: bool
) -> None:
    """Fails when a decision row matched to a stored version the caller is served is not
    judged by that version's label: left out and counted when the label stores it in the
    shadow, restored into the target when the caller holds the removal entry that is its
    label's only part."""
    planned, counts = await world.plan(_forged_on(world, where))
    assert [r.memory.memory_key for r in planned] == (["forged"] if restored else [])
    assert counts.nonzero() == ({} if restored else {"skipped_kind_row_apart": 1})
    rows = snapshot_rows.restore_rows(
        planned, org="o", target_namespace="dest", rebind_agent=None, version_base=1, actor=ME
    )
    assert [r["namespace"] for r in rows] == (["dest"] if restored else [])


def _counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each read of the plan folds statements into the request, as its client folds them:
    the stored versions' read, one row more for each version it finds; a reach check's
    grant read; a label scope's load; and the read of a shadow's item sets, sent only for
    a set asked."""

    def fold(rows: int = 1) -> None:
        request_work.note_ch_summary(
            {"read_rows": rows, "read_bytes": 4096 * rows, "elapsed_ns": 1_000_000}
        )

    find, reach = store.find_history_targets, authz.row_reach
    scope, carried = label_scope.scope, labels.items_of_sets

    async def counted_find(org: str, spans: Any, *, ch: Any) -> list[HistoryTarget]:
        found = await find(org, spans, ch=ch)
        fold(1 + len(found))
        return found

    async def counted_reach(org: str, namespace: str, role: Any = None) -> bool | None:
        fold()
        return await reach(org, namespace, role)

    async def counted_scope(org: str, targets: Any) -> LabelScope:
        fold()
        return await scope(org, targets)

    async def counted_carried(org: str, wanted: Any) -> dict:
        if wanted:
            fold()
        return await carried(org, wanted)

    monkeypatch.setattr(store, "find_history_targets", counted_find)
    monkeypatch.setattr(authz, "row_reach", counted_reach)
    monkeypatch.setattr(label_scope, "scope", counted_scope)
    monkeypatch.setattr(labels, "items_of_sets", counted_carried)


async def _figures(world: _World, row: _SnapshotLabelledRow) -> tuple[dict, str, dict]:
    """A restore plan of `row` run in a request: the counts it answers, its `Server-Timing`
    and its ledger row's figures."""
    with request_work.http_owner({}):
        work = request_work.begin()
        _, counts = await world.plan(row)
        timing = server_timing_header(1, narrowed=False)
    return counts.nonzero(), timing, request_work_columns(work)


@pytest.mark.parametrize("memory_type", ["semantic", "decision"])
async def test_where_a_version_the_caller_is_not_served_lies_leaves_the_figures_alike(
    world: _World, monkeypatch: pytest.MonkeyPatch, memory_type: str
) -> None:
    """Fails when the store figures of a restore tell where a matched version its caller is
    not served lies: in the derived shadow of a namespace it administers, whose item sets
    the plan reads, or in the namespace behind a removal entry, whose label carries none.
    The answer is the same, and so are `Server-Timing` and the ledger row's figures."""
    _counted(monkeypatch)
    world.readable, world.unheld = (), ("hr#2:everyone",)
    seen = []
    for where in ("apart", "removal"):
        world.stored.clear()
        row = _forged_on(world, where).model_copy(update={"memory_type": memory_type})
        seen.append(await _figures(world, row))
    (counts, timing, ledger), other = seen
    assert other == (counts, timing, ledger)
    assert timing == "app;dur=1" and ledger == {STORE_PARTS_WITHHELD: "true"}


@pytest.mark.parametrize("where", ["elsewhere", naming.shadow_of("elsewhere")])
async def test_a_version_in_a_namespace_the_caller_does_not_administer_leaves_the_figures_alike(
    world: _World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when the store figures of a restore tell a payload row that matches a stored
    version in a namespace its caller does not administer, or that namespace's shadow,
    from one that matches none: the row is written as the caller's content either way, and
    `Server-Timing` and the ledger row's figures are the same."""

    async def reach(org: str, namespace: str, role: Any = None) -> bool | None:
        return namespace == "team"

    monkeypatch.setattr(authz, "row_reach", reach)
    _counted(monkeypatch)
    row = _payload("mine")
    alone = await _figures(world, row)
    world.store_version(row, where, input_namespaces=("hr#1",), label_set_id=PLAIN_SET)
    assert await _figures(world, row) == alone
    counts, timing, ledger = alone
    assert counts == {"written_as_content": 1}
    assert timing == "app;dur=1" and ledger == {STORE_PARTS_WITHHELD: "true"}


async def test_a_plan_with_no_memory_keeps_the_figures(world: _World) -> None:
    """Fails when a restore whose file holds no memory to match, as one of types and grants
    alone, holds its store figures back: it reads no stored version, and a statement the
    request sends besides still shows in `Server-Timing`."""
    with request_work.http_owner({}):
        work = request_work.begin()
        assert await snapshot_rows.restore_plan(
            [],
            org="o",
            target="dest",
            payload_org="o",
            source_namespace="team",
            snapshot_id="s1",
            ch=None,
        ) == ([], snapshot_rows.RestoreCounts())
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 4096, "elapsed_ns": 1_000_000})
        timing = server_timing_header(1, narrowed=False)
    assert not work.store_parts_withheld
    assert timing == 'app;dur=1, ch;dur=1.0;desc="1 statement, 4 kB"'


@pytest.mark.parametrize(
    ("memory_type", "tags", "restored"),
    [
        ("decision", (), False),
        ("experiment", (), False),
        ("semantic", ("decision",), False),
        ("semantic", (), True),
    ],
)
async def test_a_kept_kinds_row_is_left_out_and_a_kept_row_of_no_kind_restores_tagged(
    world: _World, memory_type: str, tags: tuple[str, ...], restored: bool
) -> None:
    """Fails when a kind's or a decision's row Loom cannot verify, kept for its caller and
    so stored in the shadow, is written rather than left out and counted, or when a kept
    row of no kind is not written in the shadow with the restore's tag."""
    kept = _payload("kept", entries=(MINE_KEPT,), memory_type=memory_type, tags=tags)
    planned, counts = await world.plan(kept)
    if not restored:
        assert planned == [] and counts.nonzero() == {"skipped_kind_row_apart": 1}
        return
    (row,) = planned
    assert row.label.stored_apart and row.tags == (snapshot_rows.restored_tag("s1"),)
    assert counts.nonzero() == {"written_as_content": 1, "kept": 1}


async def test_a_sealed_rows_item_set_is_stored_before_its_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []

    async def ready() -> bool:
        return True

    async def item_set(org: str, items: Any) -> int:
        order.append(f"items {list(items)}")
        return 9

    async def label_set(
        org: str, target: str, label: Any, *, actor: str, as_stored: bool = False
    ) -> None:
        # A restore stores the labels its rows carry as they are.
        assert as_stored
        order.append(f"label {label.item_set_id}")

    monkeypatch.setattr(namespace_labels, "label_writes_ready", ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    monkeypatch.setattr(labels, "per_item_ready", ready)
    monkeypatch.setattr(labels, "record_item_set", item_set)
    monkeypatch.setattr(labels, "record_write", label_set)
    row = _payload("mine", entries=("ops#5",))
    label = replace(snapshot_rows.row_label(row), items=(DOC,), item_set_id=9)
    # Two rows of the one label: its item set and its label set are each stored once.
    await snapshot_rows.record_labels("o", "dest", [label, label], new_items={9}, actor="x")
    assert order == [f"items {[DOC]}", "label 9"]
    # A label whose items the org holds already stores its label set alone.
    order.clear()
    await snapshot_rows.record_labels("o", "dest", [label], actor="x")
    assert order == ["label 9"]
    # Until every build reads per-item rows, nothing is stored.
    order.clear()
    monkeypatch.setattr(labels, "per_item_ready", AsyncMock(return_value=False))
    with pytest.raises(OverloadedError):
        await snapshot_rows.record_labels("o", "dest", [label], new_items={9}, actor="x")
    assert order == []
