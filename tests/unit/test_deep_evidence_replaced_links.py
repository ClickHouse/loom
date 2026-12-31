"""The deep pass of `memory.ask` (`deep_evidence.fetch_raw_evidence`) opens a memory's
links as the link table holds them after a merge, before one too, when the rows of a key
and turn carry different seconds. `memory_belief_sources` keeps one row per key and turn
and holds no memory id in its key, so a later row of another memory of the same key and
turn replaces a memory's link: the pass judges each link by its latest row, a tombstone
winning a tie of one second, then keeps the links of the memories its hits name. Every
statement runs on clickhouse-local."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.deep_evidence import fetch_raw_evidence
from server.memory.domain.search_types import RecordParent
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NS = "ns"
ALICE = "00000000-0000-0000-0000-0000000000a1"
BOB = "00000000-0000-0000-0000-0000000000b1"
SHARED_TURN = "00000000-0000-0000-0000-0000000000e1"
ALICE_TURN = "00000000-0000-0000-0000-0000000000e2"
# A removal entry the caller does not hold.
REMOVED = "finance#0:default_label"


def _memory(user: str, memory_id: str, *, removed: str = "") -> str:
    """`user`'s row of `home`, carrying the removal entry `removed`, if any."""
    removals = f"['{removed}']" if removed else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, source_class, content_sha256, actor,"
        f" reach_removed) VALUES ('o', '{NS}', 'a', '{user}', '-', 'home', 'semantic', 'v', 1,"
        f" '{memory_id}', 'extracted', '{'b' * 64}', 'human:{user}@x.io', {removals})"
    )


def _link(memory_id: str, turn: str, created: str, *, tombstoned: bool = False) -> str:
    """A link of the memory `memory_id` of `home` to `turn`, written at `created`, or its
    tombstone."""
    tomb = f"'{created}'" if tombstoned else "NULL"
    return (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        " evidence_id, support_type, char_start, char_end, created_at, tombstoned_at) VALUES"
        f" ('o', '{NS}', 'home', '{memory_id}', '{turn}', 'extracted_from', 0, 10, '{created}',"
        f" {tomb})"
    )


def _turn(turn: str, content: str) -> str:
    return (
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, role, content,"
        " content_sha256, observed_at, source_class) VALUES"
        f" ('{turn}', 'o', '{NS}', 'a', 'user', '{content}', '', '2024-10-01 08:00:00',"
        " 'extracted')"
    )


# The tables, with merges stopped, so each insert stays in its own part.
TABLES = (
    ddl("memory"),
    ddl("memory_belief_sources"),
    ddl("memory_evidence"),
    "SYSTEM STOP MERGES loom.memory_belief_sources",
)


def _merge(merged: bool) -> tuple[str, ...]:
    """The statements that merge the link table's parts, when `merged` asks for them."""
    if not merged:
        return ()
    return (
        "SYSTEM START MERGES loom.memory_belief_sources",
        "OPTIMIZE TABLE loom.memory_belief_sources FINAL",
    )


def _world(merged: bool, *, bob_removed: str = "") -> LocalCH:
    """Alice's and bob's rows of `home`, each linked to the shared turn, bob's link written
    an hour after alice's, in its own part; alice's row also links a turn of its own. Bob's
    row carries the removal entry `bob_removed`, if any. No merge runs unless `merged` asks
    for one, which leaves bob's link to the shared turn alone."""
    return LocalCH(
        *TABLES,
        _memory("alice", ALICE),
        _memory("bob", BOB, removed=bob_removed),
        _link(ALICE, SHARED_TURN, "2024-10-01 08:00:00"),
        _link(ALICE, ALICE_TURN, "2024-10-01 08:00:00"),
        _link(BOB, SHARED_TURN, "2024-10-01 09:00:00"),
        _turn(SHARED_TURN, "the shared turn"),
        _turn(ALICE_TURN, "alice turn"),
        *_merge(merged),
    )


def _labels(monkeypatch: pytest.MonkeyPatch, *, unheld: tuple[str, ...] = ()) -> None:
    """The caller reads the namespace and holds none of the removal entries `unheld`."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={NS: unheld} if unheld else {})

    monkeypatch.setattr(label_scope, "_loader", loader)


def _row(user: str) -> _MemorySearchHit:
    """A hit on `user`'s row of `home`."""
    hit = _MemorySearchHit(
        memory_key="home",
        memory_type="semantic",
        content_excerpt="x",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
    )
    hit._row_identity = ("a", user, "-")
    return hit


def _record(memory_id: str) -> _MemorySearchHit:
    """A typed record hit of `note` that cites the memory `memory_id`."""
    hit = _MemorySearchHit(
        memory_key="note",
        memory_type="semantic",
        content_excerpt="x",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
        source="record",
    )
    hit._record_parent = RecordParent(memory_id, "a", "-", "-")
    return hit


async def _deep(ch: LocalCH, hit: _MemorySearchHit, *, held_out: bool = True) -> list[str]:
    """The words of the turns the deep pass opens for `hit`. The pass opens none when a
    statement fails, so it also holds that it noted no degradation."""
    with degradations.scoped():
        turns = await fetch_raw_evidence(
            search_input=MemorySearchInput(org="o", namespace=NS, query="q"),
            hits=[hit],
            max_chars_per_memory=1000,
            max_chars_total=5000,
            held_out=held_out,
            ch=ch,
        )
        assert degradations.current() == []
    return sorted(t.content for t in turns)


@pytest.mark.parametrize("held_out", [True, False])
@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_another_memory_of_its_key_wrote_later_opens_only_for_that_memory(
    monkeypatch: pytest.MonkeyPatch, merged: bool, held_out: bool
) -> None:
    """Bob's later link to the shared turn replaces alice's under the table's key, so the
    shared turn opens for bob's row and for a record that cites it, and alice's row, or a
    record that cites it, opens only her own turn, before a merge as after it. Fails before
    a merge when the memory filter runs before the latest row per key and turn is picked,
    which opens alice's replaced link."""
    _labels(monkeypatch)
    ch = _world(merged)
    for hit in (_row("alice"), _record(ALICE)):
        assert await _deep(ch, hit, held_out=held_out) == ["alice turn"]
    for hit in (_row("bob"), _record(BOB)):
        assert await _deep(ch, hit, held_out=held_out) == ["the shared turn"]


@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_replaced_by_a_row_the_caller_is_not_served_stays_closed(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """Bob's row carries a removal the caller does not hold, so no search serves it to the
    caller, and a record that cites it opens nothing. His later link still replaces alice's
    under the table's key, as a merge holds it: alice's row opens only her own turn, before
    a merge as after it. Fails before a merge when the memory filter runs first."""
    _labels(monkeypatch, unheld=(REMOVED,))
    ch = _world(merged, bob_removed=REMOVED)
    assert await _deep(ch, _row("alice")) == ["alice turn"]
    assert await _deep(ch, _record(BOB)) == []


class _OneThread(LocalCH):
    """A `LocalCH` that reads on one thread and sorts what it read rather than reading in
    the key's order: on this statement, a plan that meets a table's parts in the order they
    were written."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return run(
            self.setup, sql, params, settings={"max_threads": 1, "optimize_read_in_order": 0}
        )


@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_and_its_tombstone_stamped_in_one_second_open_nothing(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """A link of alice's row and its tombstone carry the same whole-second `created_at`, in
    two parts, the tombstone written last: a merge keeps the tombstone, and alice's row
    opens only her other turn before it too, read in the order the parts were written.
    Fails when a tie between a link's rows goes to the row the read meets first, which
    opens the live row until a merge."""
    _labels(monkeypatch)
    ch = _OneThread(
        *TABLES,
        _memory("alice", ALICE),
        _link(ALICE, ALICE_TURN, "2024-10-01 08:00:00"),
        _link(ALICE, SHARED_TURN, "2024-10-01 08:00:00"),
        _link(ALICE, SHARED_TURN, "2024-10-01 08:00:00", tombstoned=True),
        _turn(SHARED_TURN, "the shared turn"),
        _turn(ALICE_TURN, "alice turn"),
        *_merge(merged),
    )
    assert await _deep(ch, _row("alice")) == ["alice turn"]
