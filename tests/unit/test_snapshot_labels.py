"""A namespace snapshot holds the labelled rows its caller reads, and a restore stores each
with its label: in the target's derived shadow, its label set and removal entries first.

A defect this fails on: a restore that writes a shadow row into the target unlabelled
(served to every reader of the target), stores a removal its summary lacks (hidden from no
reader), writes an incarnation, or a snapshot under the Postgres authority that leaves the
shadow out.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.core import label_scope, naming, per_item_scope, set_ids
from server.core.errors import OverloadedError
from server.identity.api.models import _SnapshotMemoryRow
from server.memory.app import snapshot_rows
from server.memory.domain.labels import LabelSet

ENTRY = "ops#5"
REMOVAL = "hr#2:everyone"


def _payload_row(key: str, **label: Any) -> _SnapshotMemoryRow:
    return _SnapshotMemoryRow(
        memory_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
        agent="a",
        user_id="-",
        session_id="-",
        run_id="-",
        memory_key=key,
        memory_type="semantic",
        value='"v"',
        confidence=1.0,
        source_trace="",
        pinned=False,
        **label,
    )


def _sent(*memories: _SnapshotMemoryRow) -> list[snapshot_rows.RestoredRow]:
    return [snapshot_rows.RestoredRow.as_sent(m) for m in memories]


def _labels(*memories: _SnapshotMemoryRow) -> list[LabelSet]:
    return [snapshot_rows.row_label(m) for m in memories]


def _rows(*memories: _SnapshotMemoryRow) -> list[dict[str, Any]]:
    return snapshot_rows.restore_rows(
        _sent(*memories),
        org="o",
        target_namespace="dest",
        rebind_agent=None,
        version_base=1,
        actor="x",
    )


def test_a_restored_labelled_row_lands_in_the_shadow_under_the_set_of_its_entries() -> None:
    plain, labelled, removed = _rows(
        _payload_row("plain"),
        _payload_row("labelled", input_namespaces=[ENTRY], reach_removed=[REMOVAL]),
        _payload_row("removed", reach_removed=[REMOVAL]),
    )
    assert (plain["namespace"], plain["label_set_id"], plain["input_namespaces"]) == ("dest", 0, [])
    assert labelled["namespace"] == naming.shadow_of("dest")
    assert labelled["input_namespaces"] == [ENTRY]
    assert labelled["label_set_id"] == set_ids.set_id((ENTRY,))
    assert labelled["reach_removed"] == [REMOVAL]
    assert (removed["namespace"], removed["reach_removed"]) == ("dest", [REMOVAL])
    # The cited run is the source deployment's: never restored.
    assert {r["derived_from_run"] for r in (plain, labelled, removed)} == {""}


def test_a_payload_names_entries_and_removals_in_their_stored_forms() -> None:
    from pydantic import ValidationError

    for bad in ({"input_namespaces": ["ops"]}, {"reach_removed": ["hr#2:anyone"]}):
        with pytest.raises(ValidationError):
            _payload_row("k", **bad)
    # An incarnation past what Postgres stores as a bigint is refused here, not by the
    # store's insert after the restore began.
    for past in (2**63, 2**64 - 1, 10**20 - 1):
        for bad in (
            {"input_namespaces": [f"ops#{past}"]},
            {"reach_removed": [f"hr#{past}:everyone"]},
        ):
            with pytest.raises(ValidationError):
                _payload_row("k", **bad)
    row = _payload_row("k", input_namespaces=["user:alice@example.com", ENTRY])
    assert row.input_namespaces == ["user:alice@example.com", ENTRY]


def test_a_payload_takes_the_widest_label_a_row_can_store() -> None:
    """A derived row's label is the union of its sources': a snapshot of the widest one
    restores, so no row stored is refused by its own snapshot."""
    from server.core.naming import NAMESPACE_MAX_LEN
    from server.memory.api.models_labels import LABELS_MAX
    from server.memory.domain.run_reads import READS_MAX

    long_ns = "n" * (NAMESPACE_MAX_LEN - 5)
    entries = [f"{long_ns}{i:05d}#{2**63 - 1}" for i in range(LABELS_MAX * 2)]
    person = f"user:{'p' * 320}/sa:{'b' * 400}"
    removals = [f"{long_ns}{i:05d}#{2**63 - 1}:everyone" for i in range(READS_MAX + 1)]
    row = _payload_row("wide", input_namespaces=[person, *entries], reach_removed=removals)
    assert len(row.input_namespaces) == LABELS_MAX * 2 + 1
    assert len(row.reach_removed) == READS_MAX + 1
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _payload_row("k", input_namespaces=[f"{long_ns}123456#1"])


async def test_a_restore_stores_each_label_once_before_its_rows_and_no_incarnation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import namespace_labels
    from server.memory.app import labels

    recorded: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []

    async def record(
        org: str, target: str, label: Any, *, actor: str, as_stored: bool = False
    ) -> None:
        assert as_stored  # the entries its rows carry, an earlier incarnation's too
        recorded.append((target, label.entries, label.reach_removed))

    async def ready() -> bool:
        return True

    async def bumped(*_: Any, **__: Any) -> None:
        raise AssertionError("a restore writes no incarnation")

    monkeypatch.setattr(labels, "record_write", record)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    monkeypatch.setattr(namespace_labels, "bump_incarnation", bumped)
    restored = _labels(
        _payload_row("plain"),
        _payload_row("a", input_namespaces=[ENTRY]),
        _payload_row("b", input_namespaces=[ENTRY]),
        _payload_row("c", reach_removed=[REMOVAL]),
    )
    await snapshot_rows.record_labels("o", "dest", restored, actor="x")
    assert recorded == [("dest", (), (REMOVAL,)), ("dest", (ENTRY,), ())]


async def test_a_labelled_restore_waits_for_every_build_to_store_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import namespace_labels
    from server.memory.app import labels

    async def record(*_: Any, **__: Any) -> None:
        raise AssertionError("nothing is stored before the refusal")

    async def ready() -> bool:
        return True

    async def behind() -> bool:
        return False

    monkeypatch.setattr(labels, "record_write", record)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", behind)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    with pytest.raises(OverloadedError) as refused:
        await snapshot_rows.record_labels(
            "o", "dest", _labels(_payload_row("a", input_namespaces=[ENTRY])), actor="x"
        )
    detail = refused.value.to_detail()
    assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    # A restore of plain rows stores nothing and waits for nothing.
    await snapshot_rows.record_labels("o", "dest", _labels(_payload_row("p")), actor="x")


@pytest.mark.parametrize(
    ("shadow_sets", "read_names", "keys"),
    [
        ((1,), ["team", "team~derived"], ["1", "2"]),
        # A shadow holding no set the caller reads is not paged.
        ((), ["team"], ["1"]),
    ],
)
async def test_a_postgres_snapshot_reads_the_namespace_and_the_shadow_it_may(
    monkeypatch: pytest.MonkeyPatch,
    shadow_sets: tuple[int, ...],
    read_names: list[str],
    keys: list[str],
) -> None:
    """Every row read carries its label: once every build restores labels, a labelled row
    refuses nothing, and before, it refuses the snapshot as an older build's does."""
    from server.core import label_scope, pg
    from server.core.errors import PreconditionFailedError
    from server.core.label_scope import LabelScope
    from server.memory.app import labels
    from server.memory.store import pg_memory

    def head(namespace: str, key: str) -> dict[str, Any]:
        return {
            "org": "o",
            "namespace": namespace,
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "created_at": key,
            "label_set_id": 0,
            "input_namespaces": [],
            "reach_removed": [REMOVAL],
        }

    heads = {"team": [head("team", "1")], naming.shadow_of("team"): [head("team~derived", "2")]}
    read: list[str] = []
    gate = {"at": True}

    ceilings: list[bool] = []

    async def served_heads_page(
        org: str, namespace: str, label: LabelScope, *, after: Any = None
    ) -> tuple[list[Any], Any]:
        """One page of the name's heads, all of which its condition admits, and the key it
        ends at; the page after it is empty. The page renders the condition under the
        per-item ceiling then in force."""
        ceilings.append(label_scope.lets_in_per_item())
        read.append(namespace)
        found = [] if after is not None else [dict(h) for h in heads[namespace]]
        return found, (found[-1]["memory_key"] if found else None)

    async def scope(org: str, targets: Any) -> LabelScope:
        ceilings.append(label_scope.lets_in_per_item())
        return LabelScope(targets=("team",), shadows={"team~derived": shadow_sets})

    async def derivation_gated() -> bool:
        return gate["at"]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "served_heads_page", served_heads_page)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(labels, "derivation_gated", derivation_gated)
    with per_item_scope.bound(per_item_scope.UNBOUND):
        rows = (await snapshot_rows.read_namespace(None, org="o", namespace="team")).rows
    assert [r["memory_key"] for r in rows] == keys
    assert sorted(set(read)) == read_names
    assert all(r["reach_removed"] == [REMOVAL] for r in rows)
    # With no per-item scope bound (no request), no row whose label carries items is read and
    # no item is checked: the scope and every row are read under the `none` ceiling.
    assert ceilings and not any(ceilings)
    assert label_scope.lets_in_per_item()
    gate["at"] = False
    with (
        per_item_scope.bound(per_item_scope.UNBOUND),
        pytest.raises(PreconditionFailedError) as refused,
    ):
        await snapshot_rows.read_namespace(None, org="o", namespace="team")
    assert refused.value.extra["reason"] == "labels_not_in_release"


@pytest.mark.parametrize("gated", [True, False])
async def test_a_clickhouse_snapshot_carries_a_labelled_row_once_labels_restore(
    monkeypatch: pytest.MonkeyPatch, gated: bool
) -> None:
    """The statement reads the shadow the caller may read; a labelled row it finds is
    carried with its entries once every build restores labels, and refuses the snapshot
    before. A namespace of plain rows snapshots either way."""
    from server.core import label_scope, pg
    from server.core.errors import PreconditionFailedError
    from server.core.label_scope import LabelScope
    from server.memory.app import labels

    seen: list[dict[str, Any]] = []
    found = [{"memory_key": "1", "input_namespaces": [ENTRY], "reach_removed": []}]

    class CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            seen.append(params)
            return [dict(r) for r in found]

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=("team",), shadows={"team~derived": (1,)})

    async def derivation_gated() -> bool:
        return gated

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(labels, "derivation_gated", derivation_gated)
    with per_item_scope.bound(per_item_scope.UNBOUND):
        if gated:
            (row,) = (await snapshot_rows.read_namespace(CH(), org="o", namespace="team")).rows
            assert row["input_namespaces"] == [ENTRY]
        else:
            with pytest.raises(PreconditionFailedError) as refused:
                await snapshot_rows.read_namespace(CH(), org="o", namespace="team")
            assert refused.value.extra["reason"] == "labels_not_in_release"
        assert any("team~derived" in str(v) for p in seen for v in p.values())
        found[0] = {"memory_key": "2", "input_namespaces": [], "reach_removed": []}
        (row,) = (await snapshot_rows.read_namespace(CH(), org="o", namespace="team")).rows
    assert row["memory_key"] == "2"


def _head(namespace: str, **extra: Any) -> dict[str, Any]:
    return {"namespace": namespace, "content_sha256": "c" * 64, "value": '"v"', **extra}


@pytest.mark.parametrize(
    ("restored", "held"),
    [
        # The target holds the plain key, and the payload brings it labelled.
        ({"input_namespaces": [ENTRY]}, "dest"),
        # The shadow holds the labelled key, and the payload brings it plain.
        ({}, naming.shadow_of("dest")),
    ],
)
async def test_a_restored_key_retires_its_version_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch, restored: dict[str, Any], held: str
) -> None:
    """One current version per key across the target and its shadow: the restored row's
    key under the other name is tombstoned as superseded, whichever name the payload
    brings it under. A head a person pinned there stays, as the restore keeps it under its
    own name."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers

    asked: list[Any] = []
    retired: list[Any] = []
    pinned = {"value": False}

    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        asked.extend(keys)
        return {
            k: _head(k[1], pinned=pinned["value"], pinned_by="human:ana")
            for k in keys
            if k[1] == held
        }

    async def tombstone(rows: Any, *, trace: str, op: str, superseded: bool) -> list[Any]:
        assert (trace, op, superseded) == ("superseded:label", "namespace.restore", True)
        retired.extend(rows)
        return list(rows)

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(handlers, "tombstone_unannounced", tombstone)
    rows = _rows(_payload_row("k", **restored))
    assert await snapshot_rows.supersede_other_names(rows) == 1
    assert asked == [("o", held, "a", "-", "-", "k")]
    assert [r["namespace"] for r in retired] == [held]
    pinned["value"] = True
    assert await snapshot_rows.supersede_other_names(rows) == 0
    assert len(retired) == 1


async def test_a_kept_version_neither_retires_the_shared_one_nor_is_retired_by_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restored kept version sits beside the key's shared version under the other name,
    and a restored shared version leaves a kept version there live: a person's kept
    version is never one current version's loser."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers

    kept = [label_scope.kept_entry("x@example.com")]
    asked: list[Any] = []
    retired: list[Any] = []

    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        asked.extend(keys)
        return {k: _head(k[1], input_namespaces=kept) for k in keys}

    async def tombstone(rows: Any, **_: Any) -> list[Any]:
        retired.extend(rows)
        return list(rows)

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(handlers, "tombstone_unannounced", tombstone)
    assert (
        await snapshot_rows.supersede_other_names(_rows(_payload_row("k", input_namespaces=kept)))
        == 0
    )
    assert asked == []
    # A restored plain row asks for the shadow's head, which is kept and stays.
    assert await snapshot_rows.supersede_other_names(_rows(_payload_row("k"))) == 0
    assert asked == [("o", naming.shadow_of("dest"), "a", "-", "-", "k")] and retired == []


async def test_a_payload_with_a_key_under_both_names_keeps_its_newest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A snapshot taken between a keyed write and its supersede holds the key under both
    names: the newer restored row stands, and the other is retired."""
    import server.memory.store as memory_repo
    from server.memory.app import handlers

    asked: list[Any] = []

    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        asked.extend(keys)
        return {}

    async def tombstone(rows: Any, **_: Any) -> list[Any]:
        raise AssertionError("nothing to retire")

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(handlers, "tombstone_unannounced", tombstone)
    rows = _rows(_payload_row("k"), _payload_row("k", input_namespaces=[ENTRY]))
    assert await snapshot_rows.supersede_other_names(rows) == 0
    # The labelled row is the newer (`restore_rows` versions in payload order).
    assert asked == [("o", "dest", "a", "-", "-", "k")]
