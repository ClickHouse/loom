"""The source passages of `memory.search` with `bodies="source"` (`payload._source_passages`),
the links `memory.evidence` lists (`evidence_reads._belief_links`) and the evidence count of
`memory.backlinks` read a memory's links as the link table holds them after a merge, before
one too, when the rows of a key and turn carry different seconds. `memory_belief_sources`
keeps one row per key and turn and holds no memory id in its key, so a later row of another
memory of the same key and turn replaces a memory's link, and a later live row of a link
ends its tombstone: each read judges a link by its latest row, a tombstone winning a tie of
one second (`named_memories.latest_links_sql`), then keeps the links of the memories it
names. Every statement on the link table runs on clickhouse-local."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.api.models_temporal import MemoryBacklinksInput
from server.memory.app import curation, evidence_reads
from server.memory.app.search import payload
from server.memory.app.search.named_memories import memory_name
from server.memory.domain.search_types import RecordParent, RowKey
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NS = "ns"
SHADOW = "ns~derived"
ALICE = "00000000-0000-0000-0000-0000000000a1"
BOB = "00000000-0000-0000-0000-0000000000b1"
SHARED_TURN = "00000000-0000-0000-0000-0000000000e1"
ALICE_TURN = "00000000-0000-0000-0000-0000000000e2"
# A removal entry the caller does not hold.
REMOVED = "finance#0:default_label"


def _memory(
    user: str, memory_id: str, *, removed: str = "", namespace: str = NS, label: int = 0
) -> str:
    """`user`'s row of `home` stored under `namespace` and the label set `label`, carrying
    the removal entry `removed`, if any."""
    removals = f"['{removed}']" if removed else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, source_class, content_sha256, actor,"
        f" reach_removed, label_set_id) VALUES ('o', '{namespace}', 'a', '{user}', '-', 'home',"
        f" 'semantic', 'v', 1, '{memory_id}', 'extracted', '{'b' * 64}', 'human:{user}@x.io',"
        f" {removals}, {label})"
    )


def _link(
    memory_id: str,
    turn: str,
    created: str,
    *,
    tombstoned: bool = False,
    namespace: str = NS,
    span: tuple[int, int] = (0, 10),
) -> str:
    """A link of the memory `memory_id` of `home` to `turn`, stored under `namespace` and
    written at `created`, or its tombstone."""
    tomb = f"'{created}'" if tombstoned else "NULL"
    return (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        " evidence_id, support_type, char_start, char_end, created_at, tombstoned_at) VALUES"
        f" ('o', '{namespace}', 'home', '{memory_id}', '{turn}', 'extracted_from', {span[0]},"
        f" {span[1]}, '{created}', {tomb})"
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
TURNS = (_turn(SHARED_TURN, "the shared turn"), _turn(ALICE_TURN, "alice turn"))


def _merge(merged: bool) -> tuple[str, ...]:
    """The statements that merge the link table's parts, when `merged` asks for them."""
    if not merged:
        return ()
    return (
        "SYSTEM START MERGES loom.memory_belief_sources",
        "OPTIMIZE TABLE loom.memory_belief_sources FINAL",
    )


class _OneThread(LocalCH):
    """A `LocalCH` that reads on one thread and sorts what it read rather than reading in
    the key's order: on these statements, a plan that meets a table's parts in the order
    they were written."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return run(
            self.setup, sql, params, settings={"max_threads": 1, "optimize_read_in_order": 0}
        )


def _replaced(merged: bool, *, bob_removed: str = "") -> LocalCH:
    """Alice's and bob's rows of `home`, each linked to the shared turn, bob's link written
    an hour after alice's, in its own part; alice's row also links a turn of its own, in the
    same second as the shared one, which a passage reads after it, since both sort by the
    link's second and then the turn's id. Bob's row carries the removal entry `bob_removed`,
    if any. No merge runs unless `merged` asks for one, which leaves bob's link to the
    shared turn alone."""
    return LocalCH(
        *TABLES,
        _memory("alice", ALICE),
        _memory("bob", BOB, removed=bob_removed),
        _link(ALICE, SHARED_TURN, "2024-10-01 08:00:00"),
        _link(ALICE, ALICE_TURN, "2024-10-01 08:00:00"),
        _link(BOB, SHARED_TURN, "2024-10-01 09:00:00"),
        *TURNS,
        *_merge(merged),
    )


def _relinked(merged: bool) -> LocalCH:
    """Alice's row links the shared turn, the link is tombstoned, and a later capture links
    the turn to her row again, with another span, each in its own part, all before her link
    to her own turn: the latest row of the shared turn's link is live."""
    return LocalCH(
        *TABLES,
        _memory("alice", ALICE),
        _link(ALICE, SHARED_TURN, "2024-10-01 06:00:00"),
        _link(ALICE, SHARED_TURN, "2024-10-01 06:30:00", tombstoned=True),
        _link(ALICE, SHARED_TURN, "2024-10-01 07:00:00", span=(2, 5)),
        _link(ALICE, ALICE_TURN, "2024-10-01 08:00:00"),
        *TURNS,
        *_merge(merged),
    )


def _linked_again(merged: bool) -> LocalCH:
    """Alice's row links the shared turn, then her own turn half an hour later, then the
    shared turn again half an hour after that, with another span and no tombstone, each in
    its own part: the latest row of the shared turn's link is the newest of her links."""
    return LocalCH(
        *TABLES,
        _memory("alice", ALICE),
        _link(ALICE, SHARED_TURN, "2024-10-01 06:00:00"),
        _link(ALICE, ALICE_TURN, "2024-10-01 06:30:00"),
        _link(ALICE, SHARED_TURN, "2024-10-01 07:00:00", span=(2, 5)),
        *TURNS,
        *_merge(merged),
    )


def _tied(merged: bool) -> LocalCH:
    """A link of alice's row and its tombstone carry the same whole-second `created_at`, in
    two parts, the tombstone written last, which a merge keeps; her link to her own turn is
    written an hour later. Read on one thread in the order the parts were written."""
    return _OneThread(
        *TABLES,
        _memory("alice", ALICE),
        _link(ALICE, SHARED_TURN, "2024-10-01 08:00:00"),
        _link(ALICE, SHARED_TURN, "2024-10-01 08:00:00", tombstoned=True),
        _link(ALICE, ALICE_TURN, "2024-10-01 09:00:00"),
        *TURNS,
        *_merge(merged),
    )


def _relinked_in_one_second(merged: bool) -> LocalCH:
    """Alice's row links the shared turn, the link is tombstoned, and a later capture links
    the turn to her row again, all three in the same whole second and each in its own part,
    the live row written last, which a merge keeps; her link to her own turn is written an
    hour later."""
    return LocalCH(
        *TABLES,
        _memory("alice", ALICE),
        _link(ALICE, SHARED_TURN, "2024-10-01 08:00:00"),
        _link(ALICE, SHARED_TURN, "2024-10-01 08:00:00", tombstoned=True),
        _link(ALICE, SHARED_TURN, "2024-10-01 08:00:00", span=(2, 5)),
        _link(ALICE, ALICE_TURN, "2024-10-01 09:00:00"),
        *TURNS,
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


async def _passage(
    monkeypatch: pytest.MonkeyPatch, ch: LocalCH, hit: _MemorySearchHit
) -> tuple[str, tuple[int, int]] | None:
    """The text and span of the passage `hit` is served, or None for none."""
    monkeypatch.setattr(payload, "get_client", lambda: ch)
    asked = MemorySearchInput(org="o", namespace=NS, query="q", bodies="source")
    found = (await payload._source_passages([hit], asked)).get(memory_name(hit, NS))
    return (found.text, found.span) if found else None


async def _evidence(ch: LocalCH, memory_id: str) -> list[tuple[str, int, int]]:
    """The turns `memory.evidence` lists for the memory `memory_id` of `home`, alice's or
    bob's row, each with its span, in the order it pages them."""
    asked = MemoryEvidenceInput(org="o", namespace=NS, agent="a", user_id="-", memory_key="home")
    row = RowKey(NS, "a", {ALICE: "alice", BOB: "bob"}[memory_id], "-", "home")
    links = await evidence_reads._belief_links(ch, asked, memory_id, row, WHOLE_NAMESPACE)
    return [(str(r["eid"]), int(r["char_start"]), int(r["char_end"])) for r in links]


class _LinksOnly:
    """A client that runs each statement on the link table on `ch` and answers every other
    read of `memory.backlinks` with no rows."""

    def __init__(self, ch: LocalCH) -> None:
        self.ch = ch

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        if "loom.memory_belief_sources" in sql:
            return await self.ch.query_all(sql, params)
        return []


async def _backlinks(monkeypatch: pytest.MonkeyPatch, ch: LocalCH) -> int:
    """The live links of `home` that `memory.backlinks` counts, its key served."""

    async def served(org: str, namespace: str, keys: Any) -> set[str]:
        return set()

    monkeypatch.setattr(curation, "unserved_ends", served)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _LinksOnly(ch))
    asked = MemoryBacklinksInput(org="o", namespace=NS, agent="a", memory_key="home")
    return (await curation.handle_memory_backlinks(asked)).evidence_count


@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_another_memory_of_its_key_wrote_later_serves_only_that_memory(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """Bob's later link to the shared turn replaces alice's under the table's key, so the
    shared turn is the passage of bob's row and of a record that cites it, and alice's row,
    or a record that cites it, is served her own turn; `memory.evidence` lists the shared
    turn for bob's memory alone, before a merge as after it. Fails before a merge when the
    memory filter runs before the latest row per key and turn is picked, which keeps
    alice's replaced link: her oldest one, so her passage is the shared turn."""
    _labels(monkeypatch)
    ch = _replaced(merged)
    for hit in (_row("alice"), _record(ALICE)):
        assert await _passage(monkeypatch, ch, hit) == ("alice turn", (0, 10))
    for hit in (_row("bob"), _record(BOB)):
        assert await _passage(monkeypatch, ch, hit) == ("the shared turn", (0, 10))
    assert await _evidence(ch, ALICE) == [(ALICE_TURN, 0, 10)]
    assert await _evidence(ch, BOB) == [(SHARED_TURN, 0, 10)]


@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_replaced_by_a_row_the_caller_is_not_served_stays_closed(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """Bob's row carries a removal the caller does not hold, so no search serves it to the
    caller, and a record that cites it is served no passage. His later link still replaces
    alice's under the table's key, as a merge holds it: alice's row is served her own turn,
    before a merge as after it. Fails before a merge when the memory filter runs first."""
    _labels(monkeypatch, unheld=(REMOVED,))
    ch = _replaced(merged, bob_removed=REMOVED)
    assert await _passage(monkeypatch, ch, _row("alice")) == ("alice turn", (0, 10))
    assert await _passage(monkeypatch, ch, _record(BOB)) is None


@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_written_again_after_its_tombstone_is_live(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """The latest row of alice's link to the shared turn, a second later than its
    tombstone, is live, so it is her oldest link and her passage, with the span that row
    carries, `memory.evidence` lists it first, and `memory.backlinks` counts it beside her
    other link, before a merge as after it. Fails before a merge when the link's tombstone
    is read with `argMax(tombstoned_at, created_at)`, which skips the live row's NULL and
    returns the earlier tombstone, or when a span is read from the link's oldest row."""
    _labels(monkeypatch)
    ch = _relinked(merged)
    assert await _passage(monkeypatch, ch, _row("alice")) == ("the shared turn", (2, 5))
    assert await _evidence(ch, ALICE) == [(SHARED_TURN, 2, 5), (ALICE_TURN, 0, 10)]
    assert await _backlinks(monkeypatch, ch) == 2


@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_written_again_is_dated_and_ordered_by_its_latest_row(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """A link of alice's written again after her link to another turn is dated by its latest
    row, as a merge leaves it: `memory.evidence` lists her own turn first and the shared turn
    after it, with the later span, and her passage is her own turn, before a merge as after
    it. Fails before a merge when a link is dated by its oldest row, which lists the shared
    turn first and makes it her passage."""
    _labels(monkeypatch)
    ch = _linked_again(merged)
    assert await _evidence(ch, ALICE) == [(ALICE_TURN, 0, 10), (SHARED_TURN, 2, 5)]
    assert await _passage(monkeypatch, ch, _row("alice")) == ("alice turn", (0, 10))


@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_written_again_in_its_tombstones_second_reads_closed_until_a_merge(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """Alice's link to the shared turn is written, tombstoned and written again in one
    second. A tombstone wins a tie of one second, so before a merge the link is closed: her
    passage is her own turn, `memory.evidence` lists that turn alone and `memory.backlinks`
    counts one link. A merge keeps the row written last, the live one, and then the link is
    open, with that row's span: one of the two orders of a link's rows where a read and a
    merge disagree."""
    _labels(monkeypatch)
    ch = _relinked_in_one_second(merged)
    if merged:
        assert await _passage(monkeypatch, ch, _row("alice")) == ("the shared turn", (2, 5))
        assert await _evidence(ch, ALICE) == [(SHARED_TURN, 2, 5), (ALICE_TURN, 0, 10)]
        assert await _backlinks(monkeypatch, ch) == 2
    else:
        assert await _passage(monkeypatch, ch, _row("alice")) == ("alice turn", (0, 10))
        assert await _evidence(ch, ALICE) == [(ALICE_TURN, 0, 10)]
        assert await _backlinks(monkeypatch, ch) == 1


@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_and_its_tombstone_stamped_in_one_second_serve_nothing(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """A merge keeps the tombstone of alice's link to the shared turn, written last in the
    same second as the link: her passage is her own turn, `memory.evidence` lists that turn
    alone and `memory.backlinks` counts that link alone, before a merge too, read in the
    order the parts were written. Fails when a tie between a link's rows goes to the row the
    read meets first, which keeps the live row until a merge."""
    _labels(monkeypatch)
    ch = _tied(merged)
    assert await _passage(monkeypatch, ch, _row("alice")) == ("alice turn", (0, 10))
    assert await _evidence(ch, ALICE) == [(ALICE_TURN, 0, 10)]
    assert await _backlinks(monkeypatch, ch) == 1


async def test_memory_evidence_lists_a_turn_linked_under_two_names_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A memory id is one logical row across a target and its shadow, so a memory revised
    under a label can link one turn under both names: `memory.evidence` lists the turn
    once, with the span of its latest live link, and a tombstone under one name does not
    end the link under the other, as each name's link is judged by its own rows. Alice's
    row is stored in the shadow under a label set the caller reads."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: (7,)})

    monkeypatch.setattr(label_scope, "_loader", loader)
    ch = LocalCH(
        *TABLES,
        _memory("alice", ALICE, namespace=SHADOW, label=7),
        _link(ALICE, SHARED_TURN, "2024-10-01 08:00:00"),
        _link(ALICE, SHARED_TURN, "2024-10-01 09:00:00", namespace=SHADOW, span=(1, 4)),
        _link(ALICE, ALICE_TURN, "2024-10-01 08:00:00"),
        _link(ALICE, ALICE_TURN, "2024-10-01 08:00:00", namespace=SHADOW),
        _link(ALICE, ALICE_TURN, "2024-10-01 09:00:00", namespace=SHADOW, tombstoned=True),
    )
    asked = MemoryEvidenceInput(org="o", namespace=NS, agent="a", user_id="-", memory_key="home")
    row = RowKey(SHADOW, "a", "alice", "-", "home")
    links = await evidence_reads._belief_links(ch, asked, ALICE, row, WHOLE_NAMESPACE)
    assert sorted((str(r["eid"]), int(r["char_start"]), int(r["char_end"])) for r in links) == [
        (SHARED_TURN, 1, 4),
        (ALICE_TURN, 0, 10),
    ]
