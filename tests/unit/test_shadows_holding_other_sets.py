"""The batched checks of which derived shadows hold a memory row of a label set other than
their own: `reads.memory_shadows_holding_other_sets` on clickhouse-local, and the Postgres
statement of `pg_memory.shadows_with_other_sets_unpublished`, pinned, with its parameters
read back the way Postgres reads them. Each shadow is judged against its own sets alone, so
a row of another shadow's live set counts as another set."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.memory.store import pg_memory, reads
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG = "o"
A, B, C = "a~derived", "b~derived", "c~derived"
_MEMORY = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, status, "
    "version, label_set_id"
)


async def _memory(tmp_path: Path, rows: list[tuple[str, str, int]]) -> KeptCH:
    """loom.memory holding `rows`, each (shadow, key, label set)."""
    ch = KeptCH(tmp_path, ddl("memory"))
    values = ", ".join(
        f"('{ORG}', '{shadow}', 'a', '-', '-', '{key}', 'semantic', 'v', 'active', 1, {label_set})"
        for shadow, key, label_set in rows
    )
    await ch.execute(f"INSERT INTO loom.memory ({_MEMORY}) VALUES {values}")
    return ch


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("crossed", [False, True], ids=["own-sets", "other-shadows-set"])
async def test_a_row_of_another_shadows_live_set_is_another_set_in_clickhouse(
    tmp_path: Path, crossed: bool
) -> None:
    """Fails when the ClickHouse check judges a shadow's rows against the union of every
    shadow's sets: `a~derived` reads set 7 and `b~derived` set 8, and a row of set 8 in
    `a~derived` is of a set `a~derived` does not hold, though `b~derived` holds it. The
    union's answer, no shadow, is checked too, so the case tells the two apart."""
    rows = [(A, "k1", 7), (B, "k2", 8)] + ([(A, "k3", 8)] if crossed else [])
    ch = await _memory(tmp_path, rows)
    found = await reads.memory_shadows_holding_other_sets(ORG, {A: {7}, B: {8}}, ch=ch)
    assert found == ({A} if crossed else set())
    union = await reads.memory_shadows_holding_other_sets(ORG, {A: {7, 8}, B: {7, 8}}, ch=ch)
    assert union == set()


# The statement for the shadows b (sets 8), a (7 and 9) and c (none), judging loom.memory
# and loom.memory_chunks. The shadows and their sets are bound side by side, each shadow's
# sets as one array literal cast once a shadow, so each delivery row is tested against its
# own shadow's sets alone.
_PINNED = (
    "SELECT s.namespace FROM (SELECT t.namespace, t.sets::numeric[] AS sets "
    "FROM unnest($5::text[], $6::text[]) AS t(namespace, sets)) s "
    "WHERE EXISTS (SELECT 1 FROM (SELECT d.org, d.namespace, d.seq, d.committed_at, "
    "d.targets & $2 <> 0 AS counts, row_number() OVER (ORDER BY d.seq) AS nth "
    "FROM loom.memory_deliveries d WHERE d.org = $1 AND d.namespace = s.namespace "
    "AND NOT d.settled AND d.lease_until <> 'infinity' ORDER BY d.seq LIMIT $4) d "
    "LEFT JOIN loom.memory_journal j ON (j.org, j.namespace, j.seq, j.committed_at) = "
    "(d.org, d.namespace, d.seq, d.committed_at) WHERE d.nth > $3 OR (d.counts AND "
    "(j.seq IS NULL OR NOT coalesce((j.payload->'row'->>'label_set_id')::numeric "
    "= ANY(s.sets), false)))) "
    "OR EXISTS (SELECT 1 FROM (SELECT d.org, d.namespace, d.seq, d.committed_at, "
    "true AS counts, row_number() OVER () AS nth FROM loom.memory_deliveries d "
    "WHERE d.org = $1 AND d.namespace = s.namespace AND NOT d.settled "
    "AND d.lease_until = 'infinity' AND d.targets & $2 <> 0 "
    "AND d.last_error <> 'payload cleared, nothing to send'  LIMIT $4) d "
    "LEFT JOIN loom.memory_journal j ON (j.org, j.namespace, j.seq, j.committed_at) = "
    "(d.org, d.namespace, d.seq, d.committed_at) WHERE d.nth > $3 OR (d.counts AND "
    "(j.seq IS NULL OR NOT coalesce((j.payload->'row'->>'label_set_id')::numeric "
    "= ANY(s.sets), false)))) "
    "OR EXISTS (SELECT 1 FROM (SELECT u.org, u.namespace, u.seq, u.committed_at, "
    "u.tbl = ANY($7::text[]) AS counts, row_number() OVER (ORDER BY u.id) AS nth "
    "FROM loom.memory_unconfirmed u WHERE u.org = $1 AND u.namespace = s.namespace "
    "ORDER BY u.id LIMIT $4) d "
    "LEFT JOIN loom.memory_journal j ON (j.org, j.namespace, j.seq, j.committed_at) = "
    "(d.org, d.namespace, d.seq, d.committed_at) WHERE d.nth > $3 OR (d.counts AND "
    "(j.seq IS NULL OR NOT coalesce((j.payload->'row'->>'label_set_id')::numeric "
    "= ANY(s.sets), false))))"
)
_PAIRED = re.compile(r"unnest\(\$(\d+)::text\[\], \$(\d+)::text\[\]\) AS t\(namespace, sets\)")


def _array_literal(text: str) -> list[int]:
    """A Postgres array literal of integers, `{}` or `{1,2}`, as `::numeric[]` reads it."""
    assert text.startswith("{") and text.endswith("}"), text
    return [int(item) for item in text[1:-1].split(",") if item]


def _postgres(
    monkeypatch: pytest.MonkeyPatch, owed: dict[str, list[int]]
) -> list[tuple[str, tuple[Any, ...]]]:
    """A Postgres whose shadows owe deliveries of the label sets `owed` names, each with
    its journal row: it answers the shadows bound beside their sets, as the statement pairs
    them, that owe a row of a set outside their own. Returns the statements sent."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        match = _PAIRED.search(sql)
        assert match, sql
        shadows, sets = (args[int(n) - 1] for n in match.groups())
        own = {
            shadow: set(_array_literal(text)) for shadow, text in zip(shadows, sets, strict=True)
        }
        return [
            {"namespace": shadow}
            for shadow, held in own.items()
            if any(label_set not in held for label_set in owed.get(shadow, []))
        ]

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg, "unstorable", lambda *_a: False)
    return sent


async def test_the_postgres_statement_binds_each_shadow_beside_its_own_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the statement's text changes, or when its parameters stop binding the
    shadows, sorted, beside one array literal each of that shadow's sets, a shadow with no
    set as `{}`: Postgres casts each literal once a shadow and tests a delivery row against
    its own shadow's sets alone."""
    sent = _postgres(monkeypatch, {})
    tables = {"loom.memory", "loom.memory_chunks"}
    by_shadow = {B: {8}, A: {9, 7}, C: set[int]()}
    assert await pg_memory.shadows_with_other_sets_unpublished(ORG, by_shadow, tables) == set()
    [(sql, args)] = sent
    assert sql == _PINNED
    assert args == (
        ORG,
        pg_memory.MEMORY_ROW,
        pg_memory.UNPUBLISHED_MAX,
        pg_memory.UNPUBLISHED_MAX + 1,
        [A, B, C],
        ["{7,9}", "{8}", "{}"],
        ["memory", "memory_chunks"],
    )


@pytest.mark.parametrize("crossed", [False, True], ids=["own-sets", "other-shadows-set"])
async def test_a_delivery_of_another_shadows_live_set_is_another_set_in_postgres(
    monkeypatch: pytest.MonkeyPatch, crossed: bool
) -> None:
    """Fails when the Postgres check stops pairing each shadow with its own sets: `a~derived`
    reads set 7 and `b~derived` set 8, and `a~derived` owing a delivery of set 8 owes a row
    of a set it does not hold, which a test against the union of the shadows' sets would
    miss."""
    owed = {A: [7, 8] if crossed else [7], B: [8]}
    _postgres(monkeypatch, owed)
    found = await pg_memory.shadows_with_other_sets_unpublished(
        ORG, {A: {7}, B: {8}}, {"loom.memory"}
    )
    assert found == ({A} if crossed else set())
