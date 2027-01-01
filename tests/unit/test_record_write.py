"""What a labelled write stores before its row (`server.memory.app.labels.record_write`):
its label set under the target's shadow unless the shadow holds it live, and each removal
entry in the target's summary, by waited inserts, each written once a process while the
summary holds it live, and nothing cached when one fails."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import ch, grant_cache, set_ids
from server.core.ch_writes import sequential_quorum_insert_settings
from server.core.errors import DerivationPendingError
from server.memory.app import labels
from server.memory.domain.labels import LabelSet
from server.memory.store import label_sets
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.schema_ddl import column_names

ORG = "acme"
WAITED = sequential_quorum_insert_settings()
NOW = datetime(2026, 3, 2, 9, 30)
# When the row a write stores again was first stored, or counted.
EARLIER = datetime(2026, 1, 5, 8, 0)


class _CH:
    """Records inserts with their settings and answers the removal entry read (`held`) and
    the label set read (`sets`, the `(shadow, label_set_id)` held live, each set stored
    included; `removed`, those held removed). The summary this process reads (`live`)
    holds every entry stored or held live, but those a count cleared (`cleared`); a
    summary read before them (`lagging`) holds none; one past the cap (`capped`) is None.
    An insert into a table of `fail` stores nothing; one into a table of `lost` is stored
    and its answer lost: both raise."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.held: list[dict[str, Any]] = []
        self.reads: list[dict[str, Any]] = []
        self.sets: set[tuple[str, int]] = set()
        self.removed: set[tuple[str, int]] = set()
        self.set_reads: list[dict[str, Any]] = []
        self.fail: set[str] = set()
        self.lost: set[str] = set()
        self.cleared: set[tuple[str, int, str]] = set()
        self.lagging = self.capped = False

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        if table in self.fail:
            raise RuntimeError("quorum lost")
        self.inserts.append((table, rows, dict(settings or {})))
        if table == "loom.label_sets":
            self.sets.update((r["namespace"], r["label_set_id"]) for r in rows)
        if table in self.lost:
            raise RuntimeError("timed out waiting for the quorum")

    def live(self) -> frozenset[tuple[str, int, str]] | None:
        if self.capped:
            return None
        if self.lagging:
            return frozenset()
        stored = [r for t, rows, _ in self.inserts if t == "loom.label_removals" for r in rows]
        held = [r for r in self.held if not r["cleared"]]
        keys = {(r["removed_namespace"], r["incarnation"], r["rule"]) for r in [*stored, *held]}
        return frozenset(keys - self.cleared)

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if "loom.label_sets" in sql:
            self.set_reads.append(params)
            key = (params["shadow"], params["label_set_id"])
            held = {"first_at": EARLIER, "actor": "sa:first"}
            if key in self.sets:
                return [{**held, "removed": 0}]
            return [{**held, "removed": 1}] if key in self.removed else []
        self.reads.append(params)
        return self.held

    def tables(self) -> list[str]:
        return sorted(t for t, _, _ in self.inserts)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    client = _CH()
    moved: list[tuple[str, str]] = []
    client.incarnations = {}  # type: ignore[attr-defined]

    async def changed(org: str, subjects: Any = None, *, kind: str = "") -> None:
        moved.append((org, kind))

    async def facts(org: str, names: Any) -> dict[str, namespace_labels.NamespaceLabelFacts]:
        held = client.incarnations  # type: ignore[attr-defined]
        return {n: namespace_labels.NamespaceLabelFacts(incarnation=held.get(n, 0)) for n in names}

    async def live_removals(org: str, target: str) -> Any:
        return client.live()

    monkeypatch.setattr(ch, "get_client", lambda: client)
    monkeypatch.setattr(label_sets, "naive_utc_now_ms", lambda: NOW)
    monkeypatch.setattr(grant_cache, "changed", changed)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "live_removals", live_removals)
    client.moved = moved  # type: ignore[attr-defined]
    labels._known_sets.clear()
    labels._known_removals.clear()
    yield client
    labels._known_sets.clear()
    labels._known_removals.clear()


def _label(entries: tuple[str, ...] = (), removed: tuple[str, ...] = ()) -> LabelSet:
    return LabelSet(entries, removed, "bot", "agent")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_new_removal_entry_is_read_and_stored_on_clickhouse(
    store: _CH, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry read and the insert run on clickhouse-local: the read binds each key as
    a tuple, the only form ClickHouse parses for a `Tuple` parameter, so the entry is
    stored whole and read back by its key alone, and an entry the read does not name is
    not read."""
    kept = KeptCH(tmp_path, ddl("label_removals"))
    monkeypatch.setattr(ch, "get_client", lambda: kept)
    await labels.record_write(ORG, "team", _label(removed=("handbook#0:everyone",)), actor="sa:x")
    stored = await kept.query_all("SELECT * EXCEPT version FROM loom.label_removals FINAL")
    assert stored == [
        {
            "org": ORG,
            "namespace": "team",
            "removed_namespace": "handbook",
            "incarnation": 0,
            "rule": "everyone",
            "est_rows": 0,
            "counted_at": NOW,
            "cleared": 0,
            "actor": "sa:x",
        }
    ]
    # An entry the read does not ask for, beside one that is not stored.
    await labels.record_write(ORG, "team", _label(removed=("archive#0:everyone",)), actor="sa:x")
    keys = [("handbook", 0, "everyone"), ("wiki", 0, "everyone")]
    held = await label_sets.removal_entries(ORG, "team", keys)
    assert held == {keys[0]: label_sets.HeldRemoval(0, NOW, False, "sa:x")}


async def test_a_set_and_a_removal_are_each_one_waited_insert(store: _CH) -> None:
    store.incarnations["r2"] = 3  # type: ignore[attr-defined]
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
        "first_at": NOW,
        "actor": "sa:x",
        "removed": 0,
        "item_set_id": 0,
        "item_count": 0,
    }
    (removal,) = next(rows for t, rows, _ in store.inserts if t == "loom.label_removals")
    assert removal == {
        "org": ORG,
        "namespace": "c",
        "removed_namespace": "e1",
        "incarnation": 0,
        "rule": "everyone",
        "est_rows": 0,
        "counted_at": NOW,
        "cleared": 0,
        "actor": "sa:x",
    }
    moved = [(ORG, "label_removals"), (ORG, "label_sets")]
    assert store.moved == moved  # type: ignore[attr-defined]


async def test_each_insert_carries_every_column_but_the_version(store: _CH) -> None:
    """A key written again replaces its row whole under FINAL: a column the insert left out
    would land its default over what the row held."""
    await labels.record_write(ORG, "c", _label(("r1#0",), ("e1#0:everyone",)), actor="sa:x")
    for table, (row,), _ in store.inserts:
        schema = set(column_names(table.removeprefix("loom."), materialized=False))
        assert set(row) == schema - {"version"}, (table, set(row) ^ schema)


async def test_a_removed_set_made_live_again_keeps_its_first_write(store: _CH) -> None:
    """As the Postgres authority keeps them: only `removed` changes."""
    label = _label(("r1#0",))
    store.removed = {("c~derived", label.label_set_id)}
    await labels.record_write(ORG, "c", label, actor="sa:x")
    ((table, (row,), _),) = store.inserts
    assert table == "loom.label_sets"
    assert (row["removed"], row["first_at"], row["actor"]) == (0, EARLIER, "sa:first")


async def test_a_known_set_or_entry_is_not_written_again(store: _CH) -> None:
    label = _label(("r1#0",), ("e1#0:everyone",))
    await labels.record_write(ORG, "c", label, actor="sa:x")
    seen = len(store.inserts), len(store.reads), len(store.set_reads)
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert (len(store.inserts), len(store.reads), len(store.set_reads)) == seen


async def test_a_set_the_shadow_holds_live_is_only_cached(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process, or this one before its cache lapsed, stored the set: the write
    stores nothing, moves no watermark and keeps this process's copy of the sets."""
    dropped: list[tuple[str, str]] = []
    monkeypatch.setattr(
        labels.namespace_labels, "drop_shadow_sets", lambda org, s: dropped.append((org, s))
    )
    label = _label(("r1#0",))
    store.sets = {("c~derived", label.label_set_id)}
    for _ in range(2):
        await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.inserts == [] and len(store.set_reads) == 1
    assert store.moved == [] and dropped == []  # type: ignore[attr-defined]


async def test_an_erased_target_has_its_set_and_entries_written_again(store: _CH) -> None:
    label = _label(("r1#0",), ("e1#0:everyone",))
    await labels.record_write(ORG, "c", label, actor="sa:x")
    before = len(store.inserts)
    # An erasure of c moves its incarnation before it deletes c's label state; the summary
    # this process holds still names the entry.
    store.incarnations["c"] = 1_700_000_000  # type: ignore[attr-defined]
    store.sets.clear()
    await labels.record_write(ORG, "c", label, actor="sa:x")
    again = sorted(t for t, _, _ in store.inserts[before:])
    assert again == ["loom.label_removals", "loom.label_sets"]


async def test_a_known_entry_the_summary_holds_cleared_is_read_and_written_again(
    store: _CH,
) -> None:
    label = _label((), ("e1#0:everyone",))
    await labels.record_write(ORG, "c", label, actor="sa:x")
    reads = len(store.reads)
    # A count cleared the entry and moved the watermark: this process's summary says so.
    store.cleared = {("e1", 0, "everyone")}
    store.held = [_held(cleared=1)]
    before = len(store.inserts)
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert len(store.reads) == reads + 1
    assert [t for t, _, _ in store.inserts[before:]] == ["loom.label_removals"]


async def test_the_writes_own_watermark_leaves_its_entry_known(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    label = _label((), ("e1#0:everyone",))
    await labels.record_write(ORG, "c", label, actor="sa:x")
    reads = len(store.reads)
    # The poll hears the write's own watermark: the summary holds the entry live.
    monkeypatch.setattr(grant_cache, "mark", lambda org, kind: 1)
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert len(store.reads) == reads


async def test_an_entry_held_live_that_this_summary_lacks_moves_its_watermark(
    store: _CH,
) -> None:
    """Another process stored the entry and failed before it moved the watermark: this
    one finds it live, stores nothing, and moves it."""
    store.held = [_held()]
    store.lagging = True
    await labels.record_write(ORG, "c", _label((), ("e1#0:everyone",)), actor="sa:x")
    assert store.inserts == [] and store.moved == [(ORG, "label_removals")]  # type: ignore[attr-defined]


async def test_past_the_cap_an_entry_is_read_every_write_and_moves_only_once_stored(
    store: _CH,
) -> None:
    store.capped = True
    store.held = [_held()]
    for _ in range(2):
        await labels.record_write(ORG, "c", _label((), ("e1#0:everyone",)), actor="sa:x")
    assert len(store.reads) == 2 and store.inserts == []
    assert store.moved == []  # type: ignore[attr-defined]


async def test_an_entry_stored_beside_a_set_that_failed_is_announced(store: _CH) -> None:
    store.fail = {"loom.label_sets"}
    label = _label(("r1#0",), ("e1#0:everyone",))
    with pytest.raises(DerivationPendingError):
        await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.tables() == ["loom.label_removals"]
    # The set's insert may have landed before it failed: it is announced too.
    moved = [(ORG, "label_removals"), (ORG, "label_sets")]
    assert store.moved == moved  # type: ignore[attr-defined]
    assert len(labels._known_sets) == 0 and len(labels._known_removals) == 0


async def test_a_set_stored_with_its_answer_lost_is_announced(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The insert landed and its answer was lost: the retry finds the set live and stores
    nothing, so the write that failed moves its watermark and drops this process's sets of
    the shadow, or no reader entitled to the row the retry stores would see it until the
    cache lapsed."""
    dropped: list[tuple[str, str]] = []
    monkeypatch.setattr(
        labels.namespace_labels, "drop_shadow_sets", lambda org, s: dropped.append((org, s))
    )
    store.lost = {"loom.label_sets"}
    label = _label(("r1#0",))
    with pytest.raises(DerivationPendingError):
        await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.moved == [(ORG, "label_sets")]  # type: ignore[attr-defined]
    assert dropped == [(ORG, "c~derived")] and len(labels._known_sets) == 0
    store.lost = set()
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.tables() == ["loom.label_sets"]  # found live: stored once


async def test_a_set_stored_beside_a_removal_that_failed_is_announced(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry finds the set live and stores nothing, so the write that stored it moves
    its watermark and drops this process's sets of the shadow, or no reader entitled to
    the row the retry stores would see it until the cache lapsed."""
    dropped: list[tuple[str, str]] = []
    monkeypatch.setattr(
        labels.namespace_labels, "drop_shadow_sets", lambda org, s: dropped.append((org, s))
    )
    store.fail = {"loom.label_removals"}
    label = _label(("r1#0",), ("e1#0:everyone",))
    with pytest.raises(DerivationPendingError):
        await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.tables() == ["loom.label_sets"]
    assert store.moved == [(ORG, "label_sets")]  # type: ignore[attr-defined]
    assert dropped == [(ORG, "c~derived")]
    assert len(labels._known_sets) == 0 and len(labels._known_removals) == 0
    store.fail = set()
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.tables() == ["loom.label_removals", "loom.label_sets"]
    assert store.moved == [(ORG, "label_sets"), (ORG, "label_removals")]  # type: ignore[attr-defined]


async def test_unreadable_label_state_is_derivation_pending(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(org: str, names: Any) -> Any:
        raise namespace_labels.LabelStateUnavailable()

    monkeypatch.setattr(namespace_labels, "facts", unreadable)
    with pytest.raises(DerivationPendingError):
        await labels.record_write(ORG, "c", _label(("r1#0",)), actor="sa:x")
    assert store.inserts == []


def _held(*, est_rows: int = 9, cleared: int = 0) -> dict[str, Any]:
    """The removal entry `e1#0:everyone` of `c` as the store holds it."""
    return {
        "removed_namespace": "e1",
        "incarnation": 0,
        "rule": "everyone",
        "est_rows": est_rows,
        "counted_at": EARLIER,
        "cleared": cleared,
        "actor": "sa:first",
    }


async def test_an_entry_the_summary_holds_live_is_only_cached(store: _CH) -> None:
    store.held = [_held()]
    await labels.record_write(ORG, "c", _label((), ("e1#0:everyone",)), actor="sa:x")
    assert store.inserts == [] and store.moved == []  # type: ignore[attr-defined]
    await labels.record_write(ORG, "c", _label((), ("e1#0:everyone",)), actor="sa:x")
    assert len(store.reads) == 1


async def test_a_cleared_entry_is_written_again_live_keeping_what_it_held(store: _CH) -> None:
    """Its estimate, when that was counted and who stored it, as the Postgres authority
    keeps them."""
    store.held = [_held(est_rows=7, cleared=1)]
    await labels.record_write(ORG, "c", _label((), ("e1#0:everyone",)), actor="sa:x")
    ((table, (row,), _),) = store.inserts
    assert table == "loom.label_removals"
    assert (row["est_rows"], row["counted_at"], row["actor"]) == (7, EARLIER, "sa:first")
    assert row["cleared"] == 0


async def test_a_failure_is_derivation_pending_and_caches_nothing(store: _CH) -> None:
    store.fail = {"loom.label_sets", "loom.label_removals"}
    label = _label(("r1#0",), ("e1#0:everyone",))
    with pytest.raises(DerivationPendingError) as e:
        await labels.record_write(ORG, "c", label, actor="sa:x")
    assert e.value.extra["reason"] == "derivation_pending"
    assert len(labels._known_sets) == 0 and len(labels._known_removals) == 0
    # The set's insert may have landed; a removal's retry announces it (`lacked`).
    assert store.moved == [(ORG, "label_sets")]  # type: ignore[attr-defined]
    store.fail = set()
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.tables() == ["loom.label_removals", "loom.label_sets"]


async def test_an_unreadable_summary_is_derivation_pending(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(org: str, target: str) -> Any:
        raise namespace_labels.LabelStateUnavailable()

    monkeypatch.setattr(namespace_labels, "live_removals", unreadable)
    with pytest.raises(DerivationPendingError):
        await labels.record_write(ORG, "c", _label((), ("e1#0:everyone",)), actor="sa:x")
    assert store.inserts == [] and store.reads == []


async def test_an_unlabelled_write_with_no_removal_stores_nothing(store: _CH) -> None:
    await labels.record_write(ORG, "c", _label(), actor="sa:x")
    assert store.inserts == [] and store.reads == []


async def test_a_new_set_drops_the_shadow_sets_here_and_moves_their_watermark(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped: list[tuple[str, str]] = []
    monkeypatch.setattr(
        labels.namespace_labels, "drop_shadow_sets", lambda org, s: dropped.append((org, s))
    )
    await labels.record_write(ORG, "c", _label(("r1#0",)), actor="sa:x")
    assert dropped == [(ORG, "c~derived")]
    assert store.moved == [(ORG, "label_sets")]  # type: ignore[attr-defined]


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The Postgres authority: each statement sent, and the rows each insert returns (one
    per set or entry it stored or made live again)."""
    pg = SimpleNamespace(sent=[], returned=[{"?column?": 1}])

    async def fetch(sql: str, *args: Any) -> list[Any]:
        pg.sent.append((sql, args))
        return list(pg.returned)

    monkeypatch.setattr(labels.pg, "enabled", lambda: True)
    monkeypatch.setattr(labels.label_sets_pg.pg, "fetch", fetch)
    monkeypatch.setattr(labels.label_sets_pg.pg, "refuse_unstorable", lambda row: None)
    return pg


async def test_postgres_stores_each_table_in_one_statement(store: _CH, postgres: Any) -> None:
    label = _label(("r1#0",), ("e1#0:everyone",))
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.inserts == [] and len(postgres.sent) == 2
    by_table = {
        ("label_sets" if "label_sets" in sql else "label_removals"): a for sql, a in postgres.sent
    }
    assert by_table["label_sets"][2] == set_ids.pg_int64(label.label_set_id)
    assert by_table["label_removals"][2:5] == (["e1"], [0], ["everyone"])
    moved = [(ORG, "label_removals"), (ORG, "label_sets")]
    assert store.moved == moved  # type: ignore[attr-defined]


async def test_postgres_moves_no_watermark_for_an_entry_the_summary_holds_live(
    store: _CH, postgres: Any
) -> None:
    postgres.returned = []  # the entry is held live: the insert changed nothing
    store.held = [_held()]
    await labels.record_write(ORG, "c", _label((), ("e1#0:everyone",)), actor="sa:x")
    assert len(postgres.sent) == 1 and store.moved == []  # type: ignore[attr-defined]


async def test_postgres_moves_no_watermark_for_a_set_the_shadow_holds_live(
    store: _CH, postgres: Any
) -> None:
    postgres.returned = []  # the set is held live: the insert changed nothing
    label = _label(("r1#0",))
    for _ in range(2):
        await labels.record_write(ORG, "c", label, actor="sa:x")
    ((sql, _),) = postgres.sent
    assert "RETURNING" in sql and store.moved == []  # type: ignore[attr-defined]


@pytest.mark.parametrize("value", [0, 1, 2**63 - 1, 2**63, 2**64 - 1])
def test_a_set_id_round_trips_through_a_signed_bigint(value: int) -> None:
    stored = set_ids.pg_int64(value)
    assert -(2**63) <= stored < 2**63
    assert set_ids.u64(stored) == value


# An erasure of `r1` or `e1` recorded after the write computed its label: its first step
# gives the name this incarnation, so no reader holds an entry of the earlier one.
ERASED_AT = 1_700_000_000 * 1_000_000_000


async def test_an_entry_an_erasure_replaced_since_the_label_refuses_and_stores_nothing(
    store: _CH,
) -> None:
    """The erasure's step read the rows its name reaches before this write: a row stored
    now with the earlier incarnation's entry would stay after the erasure, read by no one.
    The write is refused before any insert, moves no watermark and caches nothing."""
    store.incarnations["r1"] = ERASED_AT  # type: ignore[attr-defined]
    with pytest.raises(DerivationPendingError) as e:
        await labels.record_write(ORG, "c", _label(("r1#0",), ("e1#0:everyone",)), actor="sa:x")
    assert e.value.extra["reason"] == "derivation_pending"
    assert str(e.value) == labels.LABEL_ERASED_TEXT
    assert store.inserts == [] and store.reads == [] and store.set_reads == []
    assert store.moved == []  # type: ignore[attr-defined]
    assert len(labels._known_sets) == 0 and len(labels._known_removals) == 0


async def test_a_removal_of_an_incarnation_an_erasure_replaced_refuses(store: _CH) -> None:
    store.incarnations["e1"] = ERASED_AT  # type: ignore[attr-defined]
    with pytest.raises(DerivationPendingError):
        await labels.record_write(ORG, "c", _label((), ("e1#0:everyone",)), actor="sa:x")
    assert store.inserts == [] and store.reads == []


async def test_a_set_this_process_stored_before_the_erasure_still_refuses(store: _CH) -> None:
    """The cache of sets stored says nothing of the rows a later write stores with one."""
    label = _label(("r1#0",))
    await labels.record_write(ORG, "c", label, actor="sa:x")
    stored = len(store.inserts)
    store.incarnations["r1"] = ERASED_AT  # type: ignore[attr-defined]
    with pytest.raises(DerivationPendingError):
        await labels.record_write(ORG, "c", label, actor="sa:x")
    assert len(store.inserts) == stored


async def test_the_entries_at_their_current_incarnation_are_stored(store: _CH) -> None:
    """A label computed after the erasure names the new incarnation; a person entry names
    no namespace."""
    store.incarnations["r1"] = ERASED_AT  # type: ignore[attr-defined]
    label = _label((f"r1#{ERASED_AT}", "user:ann"))
    await labels.record_write(ORG, "c", label, actor="sa:x")
    assert store.tables() == ["loom.label_sets"]


async def test_a_carried_label_and_a_transactions_removals_refuse_alike(store: _CH) -> None:
    """A rename's carried label (`record_carried`), and the label of a Postgres
    working-memory write whose own transaction stores its set (`record_removals`), which
    stores no removal here."""
    store.incarnations["r1"] = ERASED_AT  # type: ignore[attr-defined]
    with pytest.raises(DerivationPendingError):
        await labels.record_carried(ORG, "c", _label(("r1#0",)), actor="sa:x")
    with pytest.raises(DerivationPendingError):
        await labels.record_removals(ORG, "c", _label(("r1#0",)), actor="sa:x")
    assert store.inserts == []


async def test_a_label_stored_rows_carry_is_stored_as_it_is(store: _CH) -> None:
    """A restore, an import, a declassification or a reconcile stores what rows already
    stored carry (`as_stored`): an entry of an earlier incarnation, which no reader holds,
    is stored as it is, so the summary hides a stored row that carries the removal."""
    store.incarnations.update(r1=ERASED_AT, e1=ERASED_AT)  # type: ignore[attr-defined]
    label = _label(("r1#0",), ("e1#0:everyone",))
    await labels.record_write(ORG, "c", label, actor="sa:x", as_stored=True)
    assert store.tables() == ["loom.label_removals", "loom.label_sets"]


async def test_postgres_refuses_before_any_statement(store: _CH, postgres: Any) -> None:
    store.incarnations["r1"] = ERASED_AT  # type: ignore[attr-defined]
    with pytest.raises(DerivationPendingError):
        await labels.record_write(ORG, "c", _label(("r1#0",), ("e1#0:everyone",)), actor="sa:x")
    assert postgres.sent == [] and store.moved == []  # type: ignore[attr-defined]
