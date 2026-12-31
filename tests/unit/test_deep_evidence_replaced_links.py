"""The deep pass of `memory.ask` (`deep_evidence.fetch_raw_evidence`) opens a memory's
links as the link table holds them after a merge, before one too. `memory_belief_sources`
keeps one row per key and turn and holds no memory id in its key, so a later row of
another memory of the same key and turn replaces a memory's link: the pass judges each link
by its latest row, then keeps the links of the memories its hits name. Every statement runs
on clickhouse-local."""

from __future__ import annotations

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.deep_evidence import fetch_raw_evidence
from server.memory.domain.search_types import RecordParent
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NS = "ns"
ALICE = "00000000-0000-0000-0000-0000000000a1"
BOB = "00000000-0000-0000-0000-0000000000b1"
SHARED_TURN = "00000000-0000-0000-0000-0000000000e1"
ALICE_TURN = "00000000-0000-0000-0000-0000000000e2"


def _memory(user: str, memory_id: str) -> str:
    """`user`'s row of `home`."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, source_class, content_sha256, actor)"
        f" VALUES ('o', '{NS}', 'a', '{user}', '-', 'home', 'semantic', 'v', 1, '{memory_id}',"
        f" 'extracted', '{'b' * 64}', 'human:{user}@x.io')"
    )


def _link(memory_id: str, turn: str, created: str) -> str:
    """A link of the memory `memory_id` of `home` to `turn`, written at `created`."""
    return (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        " evidence_id, support_type, char_start, char_end, created_at) VALUES"
        f" ('o', '{NS}', 'home', '{memory_id}', '{turn}', 'extracted_from', 0, 10, '{created}')"
    )


def _turn(turn: str, content: str) -> str:
    return (
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, role, content,"
        " content_sha256, observed_at, source_class) VALUES"
        f" ('{turn}', 'o', '{NS}', 'a', 'user', '{content}', '', '2024-10-01 08:00:00',"
        " 'extracted')"
    )


def _world(merged: bool) -> LocalCH:
    """Alice's and bob's rows of `home`, each linked to the shared turn, bob's link written
    an hour after alice's, in its own part; alice's row also links a turn of its own. No
    merge runs unless `merged` asks for one, which leaves bob's link to the shared turn
    alone."""
    merge = (
        (
            "SYSTEM START MERGES loom.memory_belief_sources",
            "OPTIMIZE TABLE loom.memory_belief_sources FINAL",
        )
        if merged
        else ()
    )
    return LocalCH(
        ddl("memory"),
        ddl("memory_belief_sources"),
        ddl("memory_evidence"),
        "SYSTEM STOP MERGES loom.memory_belief_sources",
        _memory("alice", ALICE),
        _memory("bob", BOB),
        _link(ALICE, SHARED_TURN, "2024-10-01 08:00:00"),
        _link(ALICE, ALICE_TURN, "2024-10-01 08:00:00"),
        _link(BOB, SHARED_TURN, "2024-10-01 09:00:00"),
        _turn(SHARED_TURN, "the shared turn"),
        _turn(ALICE_TURN, "alice turn"),
        *merge,
    )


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


async def _deep(ch: LocalCH, hit: _MemorySearchHit, *, held_out: bool) -> list[str]:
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

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", loader)
    ch = _world(merged)
    for hit in (_row("alice"), _record(ALICE)):
        assert await _deep(ch, hit, held_out=held_out) == ["alice turn"]
    for hit in (_row("bob"), _record(BOB)):
        assert await _deep(ch, hit, held_out=held_out) == ["the shared turn"]
