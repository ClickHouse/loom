"""A link or a turn written again after a tombstone row of its key is live. The reads of
`loom.memory_belief_sources` and `loom.memory_evidence` that take the newest version of a
key by `argMax`, with no `FINAL`, take it over `tombstoned_at IS NOT NULL`: an aggregate
skips a NULL argument, so `argMax(tombstoned_at, created_at)` answers the newest tombstone
of the key, not the newest row's value, and a live row written after a tombstone reads as
deleted until a merge keeps the live row alone. Each read runs on clickhouse-local over
the two rows in two parts, with merges stopped, as a read sees them before a merge; a
tombstone written after the live row still hides it."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.app import evidence_reads
from server.memory.store import reads
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.sql_strings import literals
from tests.unit.test_labelled_source_turns import NS, _hit, _labels, _memory, _passages

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ROOT = Path(__file__).resolve().parents[2]
KEY = "home"
MEMORY = "00000000-0000-0000-0000-0000000000a1"
TURN = "00000000-0000-0000-0000-0000000000e1"
OLDER, NEWER = "2026-01-01 08:00:00", "2026-01-02 08:00:00"
# (created_at, tombstoned_at) of the key's two rows, in the order they are written:
# `relinked` writes the live row after the tombstone, `deleted` the tombstone after it.
ORDERS = {
    "relinked": ((OLDER, OLDER), (NEWER, None)),
    "deleted": ((OLDER, None), (NEWER, NEWER)),
}
LIVE = {"relinked": True, "deleted": False}


def _at(tombstoned_at: str | None) -> str:
    return f"'{tombstoned_at}'" if tombstoned_at else "NULL"


def _links(order: str) -> list[str]:
    """The table, merges stopped, and the link of `MEMORY` to `TURN` written twice in the
    order `order` names, each insert its own part."""
    return [
        ddl("memory_belief_sources"),
        "SYSTEM STOP MERGES loom.memory_belief_sources",
        *(
            "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
            " evidence_id, support_type, char_start, char_end, created_at, tombstoned_at)"
            f" VALUES ('o', '{NS}', '{KEY}', '{MEMORY}', '{TURN}', 'extracted_from', 0, 10,"
            f" '{created}', {_at(tomb)})"
            for created, tomb in ORDERS[order]
        ),
    ]


def _live_link() -> list[str]:
    return [
        ddl("memory_belief_sources"),
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        " evidence_id, support_type, char_start, char_end, created_at) VALUES"
        f" ('o', '{NS}', '{KEY}', '{MEMORY}', '{TURN}', 'extracted_from', 0, 10, '{OLDER}')",
    ]


def _turns(order: str) -> list[str]:
    """The table, merges stopped, and the evidence row `TURN` written twice in the order
    `order` names, each insert its own part, under one sort key."""
    return [
        ddl("memory_evidence"),
        "SYSTEM STOP MERGES loom.memory_evidence",
        *(
            "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, role,"
            " content, content_sha256, observed_at, created_at, tombstoned_at, source_class)"
            f" VALUES ('{TURN}', 'o', '{NS}', 'a', 'user', 'the turn', '', '{OLDER}',"
            f" '{created}', {_at(tomb)}, 'extracted')"
            for created, tomb in ORDERS[order]
        ),
    ]


def _live_turn() -> list[str]:
    return [
        ddl("memory_evidence"),
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, role, content,"
        " content_sha256, observed_at, created_at, source_class) VALUES"
        f" ('{TURN}', 'o', '{NS}', 'a', 'user', 'the turn', '', '{OLDER}', '{OLDER}',"
        " 'extracted')",
    ]


@needs_clickhouse
@pytest.mark.parametrize("order", ORDERS)
async def test_the_belief_support_count_counts_a_link_by_its_newest_row(order: str) -> None:
    """Search's support count (`reads.count_belief_support`). Fails under `relinked` while
    the count takes the newest tombstone of the link for its newest row."""
    found = await reads.count_belief_support(LocalCH(*_links(order)), "o", [(NS, KEY)])
    assert found == int(LIVE[order])


@needs_clickhouse
@pytest.mark.parametrize("order", ORDERS)
async def test_memory_evidence_lists_a_link_by_its_newest_row(order: str) -> None:
    """`memory.evidence`'s links of the memory read (`evidence_reads._belief_links`). Fails
    under `relinked` while the read takes the newest tombstone of the link for its newest
    row."""
    asked = MemoryEvidenceInput(org="o", namespace=NS, agent="a", memory_key=KEY)
    links = await evidence_reads._belief_links(LocalCH(*_links(order)), asked, MEMORY, NS)
    assert [link["eid"] for link in links] == ([TURN] if LIVE[order] else [])


@needs_clickhouse
@pytest.mark.parametrize("order", ORDERS)
async def test_memory_evidence_opens_a_turn_by_its_newest_row(order: str) -> None:
    """`memory.evidence`'s turns of the links (`reads.evidence_turn_rows`). Evidence ids are
    minted per insert and no writer tombstones a turn, so this holds the read to the rule
    the link reads keep. Fails under `relinked` while the read takes the newest tombstone
    of the turn for its newest row."""
    rows = await reads.evidence_turn_rows(
        LocalCH(*_turns(order)), "o", [NS], [TURN], WHOLE_NAMESPACE
    )
    assert [r["eid"] for r in rows] == ([TURN] if LIVE[order] else [])


@needs_clickhouse
@pytest.mark.parametrize("order", ORDERS)
async def test_a_source_passage_follows_a_link_by_its_newest_row(
    monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """Search's source passages (`payload._source_passages`), the links read. Fails under
    `relinked` while the read takes the newest tombstone of the link for its newest row."""
    _labels(monkeypatch, "reading")
    ch = LocalCH(ddl("memory"), _memory(NS, "alice", KEY, MEMORY), *_links(order), *_live_turn())
    passages = await _passages(monkeypatch, ch, _hit(KEY, "alice"))
    assert passages == ({f"{NS}/{KEY}": "the turn"} if LIVE[order] else {})


@needs_clickhouse
@pytest.mark.parametrize("order", ORDERS)
async def test_a_source_passage_opens_a_turn_by_its_newest_row(
    monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """Search's source passages, the turns read. Fails under `relinked` while the read
    takes the newest tombstone of the turn for its newest row."""
    _labels(monkeypatch, "reading")
    ch = LocalCH(ddl("memory"), _memory(NS, "alice", KEY, MEMORY), *_live_link(), *_turns(order))
    passages = await _passages(monkeypatch, ch, _hit(KEY, "alice"))
    assert passages == ({f"{NS}/{KEY}": "the turn"} if LIVE[order] else {})


# `argMax` or `argMaxIf` whose value is the bare nullable column.
_BARE = re.compile(r"\bargMax(?:If)?\(\s*tombstoned_at\s*,")


def test_no_statement_takes_the_newest_tombstone_for_the_newest_row() -> None:
    """No statement under server/ aggregates `tombstoned_at` itself with `argMax`: it takes
    `tombstoned_at IS NOT NULL` (or `argMax(tuple(tombstoned_at), ...).1`), whose value is
    never NULL. Fails on a statement that names the bare column."""
    found = [
        f"{path.relative_to(ROOT)}:{literal.line}"
        for path in sorted((ROOT / "server").rglob("*.py"))
        for literal in literals(ast.parse(path.read_text(encoding="utf-8")))
        if _BARE.search(literal.text)
    ]
    assert found == []


def test_the_lint_reads_both_aggregates() -> None:
    assert _BARE.search("argMax(tombstoned_at, created_at) AS t")
    assert _BARE.search("argMaxIf( tombstoned_at , version, x)")
    assert not _BARE.search("argMax(tombstoned_at IS NOT NULL, created_at)")
    assert not _BARE.search("argMax(tuple(tombstoned_at), version).1")
