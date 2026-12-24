"""What a labelled write stores before its row (`server.memory.app.labels.record_write`):
its label set under the target's shadow and each removal entry in the target's summary,
by waited inserts, each written once a process, and nothing cached when one fails."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.core import ch, grant_cache, set_ids
from server.core.errors import DerivationPendingError
from server.memory.app import labels
from server.memory.domain.labels import LabelSet

ORG = "acme"
WAITED = {"insert_quorum": "auto", "insert_quorum_parallel": 0, "async_insert": 0}


class _CH:
    """Records inserts with their settings and answers the removal entry read."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.held: list[dict[str, Any]] = []
        self.reads: list[dict[str, Any]] = []
        self.fail = False

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        if self.fail:
            raise RuntimeError("quorum lost")
        self.inserts.append((table, rows, dict(settings or {})))

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.reads.append(params)
        return self.held

    def tables(self) -> list[str]:
        return sorted(t for t, _, _ in self.inserts)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    client = _CH()
    moved: list[tuple[str, str]] = []

    async def changed(org: str, subjects: Any = None, *, kind: str = "") -> None:
        moved.append((org, kind))

    monkeypatch.setattr(ch, "get_client", lambda: client)
    monkeypatch.setattr(grant_cache, "changed", changed)
    client.moved = moved  # type: ignore[attr-defined]
    labels._known_sets.clear()
    labels._known_removals.clear()
    yield client
    labels._known_sets.clear()
    labels._known_removals.clear()


def _label(entries: tuple[str, ...] = (), removed: tuple[str, ...] = ()) -> LabelSet:
    return LabelSet(entries, removed, "bot", "agent")


async def test_a_set_and_a_removal_are_each_one_waited_insert(store: _CH) -> None:
    label = _label(("r1#0", "r2#3"), ("e1#0:everyone",))
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.tables() == ["loom.label_removals", "loom.label_sets"]
    for _, rows, settings in store.inserts:
        assert settings == WAITED and len(rows) == 1
    (set_row,) = next(rows for t, rows, _ in store.inserts if t == "loom.label_sets")
    assert set_row == {
        "org": ORG,
        "namespace": "c~derived",
        "label_set_id": label.label_set_id,
        "input_namespaces": ["r1#0", "r2#3"],
        "actor": "sa:x",
        "removed": 0,
        "item_set_id": 0,
        "item_count": 0,
    }
    (removal,) = next(rows for t, rows, _ in store.inserts if t == "loom.label_removals")
    assert (removal["namespace"], removal["removed_namespace"], removal["incarnation"]) == (
        "c",
        "e1",
        0,
    )
    assert (removal["rule"], removal["est_rows"], removal["cleared"]) == ("everyone", 0, 0)
    assert store.moved == [(ORG, "label_removals")]  # type: ignore[attr-defined]


async def test_a_known_set_or_entry_is_not_written_again(store: _CH) -> None:
    label = _label(("r1#0",), ("e1#0:everyone",))
    await labels.record_write(ORG, "c", label, actor="sa:x")
    store.inserts.clear()
    reads = len(store.reads)
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.inserts == [] and len(store.reads) == reads


async def test_an_entry_the_summary_holds_live_is_only_cached(store: _CH) -> None:
    store.held = [
        {
            "removed_namespace": "e1",
            "incarnation": 0,
            "rule": "everyone",
            "est_rows": 9,
            "cleared": 0,
        }
    ]
    await labels.record_write(ORG, "c", _label((), ("e1#0:everyone",)), actor="sa:x")
    assert store.inserts == [] and store.moved == []  # type: ignore[attr-defined]
    await labels.record_write(ORG, "c", _label((), ("e1#0:everyone",)), actor="sa:x")
    assert len(store.reads) == 1


async def test_a_cleared_entry_is_written_again_live_keeping_its_estimate(store: _CH) -> None:
    store.held = [
        {
            "removed_namespace": "e1",
            "incarnation": 0,
            "rule": "everyone",
            "est_rows": 7,
            "cleared": 1,
        }
    ]
    await labels.record_write(ORG, "c", _label((), ("e1#0:everyone",)), actor="sa:x")
    ((table, (row,), _),) = store.inserts
    assert table == "loom.label_removals"
    assert (row["est_rows"], row["cleared"]) == (7, 0)


async def test_a_failure_is_derivation_pending_and_caches_nothing(store: _CH) -> None:
    store.fail = True
    label = _label(("r1#0",), ("e1#0:everyone",))
    with pytest.raises(DerivationPendingError) as e:
        await labels.record_write(ORG, "c", label, actor="sa:x")
    assert e.value.extra["reason"] == "derivation_pending"
    assert len(labels._known_sets) == 0 and len(labels._known_removals) == 0
    store.fail = False
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.tables() == ["loom.label_removals", "loom.label_sets"]


async def test_an_unlabelled_write_with_no_removal_stores_nothing(store: _CH) -> None:
    await labels.record_write(ORG, "c", _label(), actor="sa:x")
    assert store.inserts == [] and store.reads == []


async def test_a_new_set_drops_this_process_copy_of_the_shadow_sets(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped: list[tuple[str, str]] = []
    monkeypatch.setattr(
        labels.namespace_labels, "drop_shadow_sets", lambda org, s: dropped.append((org, s))
    )
    await labels.record_write(ORG, "c", _label(("r1#0",)), actor="sa:x")
    assert dropped == [(ORG, "c~derived")]


async def test_postgres_stores_each_table_in_one_statement(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(sql: str, *args: Any) -> None:
        sent.append((sql, args))

    monkeypatch.setattr(labels.pg, "enabled", lambda: True)
    monkeypatch.setattr(labels.label_sets_pg.pg, "execute", execute)
    monkeypatch.setattr(labels.label_sets_pg.pg, "refuse_unstorable", lambda row: None)
    label = _label(("r1#0",), ("e1#0:everyone",))
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.inserts == [] and len(sent) == 2
    by_table = {("label_sets" if "label_sets" in sql else "label_removals"): a for sql, a in sent}
    assert by_table["label_sets"][2] == set_ids.pg_int64(label.label_set_id)
    assert by_table["label_removals"][2:5] == (["e1"], [0], ["everyone"])
    assert store.moved == [(ORG, "label_removals")]  # type: ignore[attr-defined]


@pytest.mark.parametrize("value", [0, 1, 2**63 - 1, 2**63, 2**64 - 1])
def test_a_set_id_round_trips_through_a_signed_bigint(value: int) -> None:
    stored = set_ids.pg_int64(value)
    assert -(2**63) <= stored < 2**63
    assert set_ids.u64(stored) == value
