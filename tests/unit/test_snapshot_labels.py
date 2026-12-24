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

from server.core import naming, set_ids
from server.core.errors import OverloadedError
from server.identity.api.models import _SnapshotMemoryRow
from server.memory.app import snapshot_rows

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


def _rows(*memories: _SnapshotMemoryRow) -> list[dict[str, Any]]:
    return snapshot_rows.restore_rows(
        memories, org="o", target_namespace="dest", rebind_agent=None, version_base=1, actor="x"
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
    row = _payload_row("k", input_namespaces=["user:alice@example.com", ENTRY])
    assert row.input_namespaces == ["user:alice@example.com", ENTRY]


async def test_a_restore_stores_each_label_once_before_its_rows_and_no_incarnation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import namespace_labels
    from server.memory.app import labels

    recorded: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []

    async def record(org: str, target: str, label: Any, *, actor: str) -> None:
        recorded.append((target, label.entries, label.reach_removed))

    async def ready() -> bool:
        return True

    async def bumped(*_: Any, **__: Any) -> None:
        raise AssertionError("a restore writes no incarnation")

    monkeypatch.setattr(labels, "record_write", record)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    monkeypatch.setattr(namespace_labels, "bump_incarnation", bumped)
    rows = _rows(
        _payload_row("plain"),
        _payload_row("a", input_namespaces=[ENTRY]),
        _payload_row("b", input_namespaces=[ENTRY]),
        _payload_row("c", reach_removed=[REMOVAL]),
    )
    await snapshot_rows.record_labels("o", "dest", rows, actor="x")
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
            "o", "dest", _rows(_payload_row("a", input_namespaces=[ENTRY])), actor="x"
        )
    detail = refused.value.to_detail()
    assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    # A restore of plain rows stores nothing and waits for nothing.
    await snapshot_rows.record_labels("o", "dest", _rows(_payload_row("p")), actor="x")


async def test_a_postgres_snapshot_reads_the_namespace_and_its_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import label_scope, pg
    from server.core.label_scope import LabelScope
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
            "reach_removed": [],
        }

    heads = {"team": [head("team", "1")], naming.shadow_of("team"): [head("team~derived", "2")]}
    read: list[str] = []

    async def live_heads_in(org: str, namespace: str, *, after: Any = None) -> list[Any]:
        read.append(namespace)
        return [] if after is not None else heads[namespace]

    ceilings: list[bool] = []

    async def scope(org: str, targets: Any) -> LabelScope:
        ceilings.append(label_scope.lets_in_per_item())
        return LabelScope(targets=("team",))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_heads_in", live_heads_in)
    monkeypatch.setattr(label_scope, "scope", scope)

    def admits(h: Any, s: Any) -> bool:
        ceilings.append(label_scope.lets_in_per_item())
        return True

    monkeypatch.setattr(label_scope, "admits", admits)
    rows = await snapshot_rows.read_namespace(None, org="o", namespace="team")
    assert [r["memory_key"] for r in rows] == ["1", "2"]
    assert sorted(set(read)) == ["team", "team~derived"]
    # A row whose label carries items is not exported, and no item is checked for one: the
    # scope and every row are read under the `none` ceiling, as the payload carries no items.
    assert ceilings and not any(ceilings)
    assert label_scope.lets_in_per_item()
