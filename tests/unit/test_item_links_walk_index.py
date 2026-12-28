"""A links read at a past time keeps its primary-key read: each arm of `end_rows` with the
`as_of` terms reads its key's granules by `(org, end_key)`, and past a position only the
granules from that position on, as many as a read of the present does. Checked with the
plan of each statement in clickhouse-local over the production table, three keys of eight
granules each.

A defect these fail on: a time term that reaches the primary-key condition as an
expression it cannot prune by, or an arm that loses its `end_key` term, which reads every
granule of the org.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app.item_links_read import EVERY_EXTRACTOR, LinkScope, authority_terms
from server.knowledge.domain.item_links import LinkPosition
from server.knowledge.store import item_links as store
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.item_link_rows import ORG

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

GRANULE = 1024  # the table's index_granularity
KEY_ROWS = 8 * GRANULE
KEYS = (1, 2, 3)
AT = datetime(2026, 12, 2, tzinfo=UTC)
_SECTION = re.compile(r"ReadFromMergeTree \(loom\.item_link_ends\)(.*?)Ranges:", re.S)


class _Statements:
    """A client that keeps each statement `end_rows` sends, and answers no row."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return []


async def _ends(tmp_path: Path) -> Any:
    """`KEY_ROWS` rows at each of `KEYS`, in one part."""
    ch = item_link_rows.kept(tmp_path)
    epoch = "toDateTime64(0, 3, 'UTC')"
    await ch.execute(
        "INSERT INTO loom.item_link_ends (org, end_key, relation, direction, namespace,"
        " owner_uri, asserter, other_key, end_address, other_address, basis, authority,"
        " attributes, valid_from, valid_to, asserted_revision, asserted_at, removed,"
        " removed_at, actor, source_class, version)"
        f" SELECT '{ORG}', intDiv(number, {KEY_ROWS}) + 1, 'references', 'out', 'pub',"
        f" concat('o', toString(number)), 'stated:text', number % {KEY_ROWS}, 'a', 'b',"
        f" 'stated', 'strong', map(), {epoch}, {epoch}, 1,"
        f" toDateTime64('2026-12-01 12:00:00', 3, 'UTC'), 0, {epoch}, 'human:ana', 'derived',"
        f" 1 FROM numbers({len(KEYS) * KEY_ROWS})"
    )
    return ch


async def _arms(ch: Any, keys: list[int], **kw: Any) -> list[tuple[list[str], int, int]]:
    """Each arm's primary-key columns and granules (kept, of the part) in the plan of the
    statement `end_rows` sends for `keys`."""
    sent = _Statements()
    scope = LinkScope(ORG, ("pub",), 0, None, (), None, EVERY_EXTRACTOR)  # type: ignore[arg-type]
    await store.end_rows(
        ORG,
        keys,
        ["pub"],
        pairs=[],
        direction="both",
        terms=authority_terms(scope, "all"),
        per_end=201,
        ch=sent,
        **{"after": {}, **kw},
    )
    ((sql, params),) = sent.sent
    plan = "\n".join(r["explain"] for r in await ch.query_all("EXPLAIN indexes = 1 " + sql, params))
    arms = []
    for section in _SECTION.findall(plan):
        primary = section.split("PrimaryKey", 1)[1]
        listed = primary.split("Keys:", 1)[1].split("Condition:", 1)[0]
        columns = [name for line in listed.splitlines() if (name := line.strip("│└├─ "))]
        kept, total = re.search(r"Granules: (\d+)/(\d+)", primary).groups()  # type: ignore[union-attr]
        arms.append((columns, int(kept), int(total)))
    return arms


async def test_an_as_of_arm_reads_its_key_s_granules_alone(tmp_path: Path) -> None:
    ch = await _ends(tmp_path)

    then = await _arms(ch, list(KEYS), at=AT, valid_at=AT)
    now = await _arms(ch, list(KEYS))

    assert len(then) == len(KEYS)
    for columns, kept, total in then:
        assert columns[:2] == ["org", "end_key"], columns
        assert total == len(KEYS) * KEY_ROWS // GRANULE
        assert kept <= KEY_ROWS // GRANULE + 1
    assert [kept for _, kept, _ in then] == [kept for _, kept, _ in now]


async def test_an_as_of_arm_past_a_position_reads_from_there(tmp_path: Path) -> None:
    ch = await _ends(tmp_path)
    near_end = LinkPosition(2, 0, "references", 1, KEY_ROWS - 100)

    ((columns, kept, _),) = await _arms(ch, [2], after={2: near_end}, at=AT)

    assert {"org", "end_key", "relation", "direction", "other_key"} <= set(columns)
    assert kept <= 2
