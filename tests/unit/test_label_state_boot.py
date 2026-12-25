"""The one-time steps `heads_copied:label_sets` and `heads_copied:label_removals`
(server/memory/app/label_state_boot.py): a deployment moved from the ClickHouse authority
keeps the label sets and removal entries its labelled writes stored there. Each step walks
its table, which is not partitioned, copies every row as it is into Postgres, a removed set
and a cleared entry too, leaves out the rows an unfinished erasure reaches and a key
Postgres cannot store, and keeps the ClickHouse rows."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server import boot
from server.core import boot_copies, mode_steps
from server.core.set_ids import u64
from server.erasure.domain.scopes import unfinished
from server.memory.app import label_state_boot
from server.memory.store import label_sets_pg
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

AT = datetime(2026, 1, 2, 3, 4, 5)
BIG = 2**63 + 5  # an id a signed bigint holds only as its negative twin


def _set(namespace: str = "c~derived", *entries: str, **fields: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": namespace,
        "label_set_id": BIG,
        "input_namespaces": list(entries or ("r1#0",)),
        "first_at": AT,
        "actor": "bot",
        "removed": 0,
        "item_set_id": 0,
        "item_count": 0,
        **fields,
    }


def _removal(namespace: str = "c", **fields: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": namespace,
        "removed_namespace": "code-a",
        "incarnation": 0,
        "rule": "org_readable",
        "est_rows": 7,
        "counted_at": AT,
        "cleared": 0,
        "actor": "bot",
        **fields,
    }


class Conn:
    """A connection that records each copy statement's arguments."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        assert sql.endswith("ON CONFLICT DO NOTHING")
        self.sent.append((sql, args))
        return f"INSERT 0 {len(args[0])}"


def _page(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    rows: list[dict[str, Any]],
    ledger: list[dict[str, Any]],
) -> tuple[tuple[Any, ...] | None, dict[str, Any]]:
    """One page of the step `name` over `rows`: the arguments of the insert it ran (None
    when it inserted nothing), and the walk's call."""
    calls: list[dict[str, Any]] = []

    async def walk(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], str | None]:
        calls.append({"args": args, **kwargs})
        return rows, json.dumps(["last"])

    monkeypatch.setattr(boot_copies, "walk", walk)
    step = boot.MODE_STEPS[name](object(), unfinished(ledger))
    conn = Conn()

    async def run() -> int:
        page = await step.page('["after"]')
        assert page.insert is not None and page.last == json.dumps(["last"])
        return await page.insert(conn)

    inserted = asyncio.run(run())
    (call,) = calls
    if not conn.sent:
        assert inserted == 0
        return None, call
    ((_, args),) = conn.sent
    assert inserted == len(args[0])
    return args, call


def test_the_sets_copy_walks_every_set_and_keeps_the_unsigned_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = {"item_set_id": BIG, "item_count": 2}
    rows = [_set(), _set("d~derived", "r1#0", "r2#0", label_set_id=3, removed=1, **items)]
    args, call = _page(monkeypatch, label_state_boot.SETS, rows, [])
    _, table, key, columns, after = call["args"]
    assert (table, after) == ("loom.label_sets", '["after"]')
    assert key == label_sets_pg.SET_KEY and columns == label_sets_pg.SET_COLUMNS
    # Not partitioned, and a removed set is copied too: the walk reads every row.
    assert "partition" not in call and "live" not in call
    assert args is not None
    orgs, namespaces, ids, entries, first, actors, removed, item_sets, item_counts = args
    assert namespaces == ["c~derived", "d~derived"]
    assert [u64(i) for i in ids] == [BIG, 3] and ids[0] < 0
    # Each set's entries as the text of one JSON array (`label_sets_pg._COPY_SETS`).
    assert [json.loads(e) for e in entries] == [["r1#0"], ["r1#0", "r2#0"]]
    assert first == [AT.replace(tzinfo=UTC)] * 2 and removed == [False, True]
    # A set keeps the item set it carries: copied without it, its rows would read by
    # namespace alone.
    assert [u64(i) for i in item_sets] == [0, BIG] and item_counts == [0, 2]


def test_the_removals_copy_keeps_a_cleared_entry_and_its_estimate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_removal(), _removal("d", cleared=1, est_rows=40)]
    args, call = _page(monkeypatch, label_state_boot.REMOVALS, rows, [])
    _, table, key, columns, _after = call["args"]
    assert table == "loom.label_removals"
    assert key == label_sets_pg.REMOVAL_KEY and columns == label_sets_pg.REMOVAL_COLUMNS
    assert args is not None
    assert list(zip(*args, strict=True)) == [
        ("acme", "c", "code-a", 0, "org_readable", 7, AT.replace(tzinfo=UTC), False, "bot"),
        ("acme", "d", "code-a", 0, "org_readable", 40, AT.replace(tzinfo=UTC), True, "bot"),
    ]


def test_the_rows_an_unfinished_erasure_reaches_are_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace erasure of `c` reaches its shadow's sets and its own removal entries; a
    user erasure reaches the sets that hold the user's person entry. An erasure of an input
    namespace reaches neither: its rows carry the old incarnation, which no reader holds."""
    ledger = [
        {"org": "acme", "scope_type": "namespace", "scope_value": "c"},
        {"org": "acme", "scope_type": "user_id", "scope_value": "ana"},
        {"org": "acme", "scope_type": "namespace", "scope_value": "r1"},
    ]
    sets = [_set(), _set("d~derived", "r1#0", "user:ana"), _set("d~derived", label_set_id=4)]
    args, _ = _page(monkeypatch, label_state_boot.SETS, sets, ledger)
    assert args is not None and args[1:3] == (["d~derived"], [4])
    args, _ = _page(monkeypatch, label_state_boot.REMOVALS, [_removal(), _removal("d")], ledger)
    assert args is not None and args[1] == ["d"]


def test_a_key_postgres_cannot_store_is_left_out_and_an_actor_mended(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sets = [_set("c\x00~derived"), _set(actor="bot\x00"), _set("d~derived", "r\x001#0")]
    args, _ = _page(monkeypatch, label_state_boot.SETS, sets, [])
    assert args is not None and args[1] == ["c~derived"] and args[5] == ["bot\ufffd"]
    assert "2 row(s) whose key or entries Postgres cannot store left out" in caplog.text
    args, _ = _page(monkeypatch, label_state_boot.REMOVALS, [_removal(rule="r\x00")], [])
    assert args is None


def test_a_ledger_scope_that_cannot_be_read_stops_the_boot() -> None:
    ledger = [{"org": "acme", "scope_type": "namespace_list", "scope_value": "damaged"}]
    for name in (label_state_boot.SETS, label_state_boot.REMOVALS):
        with pytest.raises(RuntimeError, match="cannot be read"):
            boot.MODE_STEPS[name](object(), unfinished(ledger))


def test_the_steps_follow_the_working_memory_copy_and_keep_the_clickhouse_rows() -> None:
    steps = list(boot.MODE_STEPS)
    at = steps.index("heads_copied:working_memory")
    assert steps[at + 1 : at + 3] == [label_state_boot.SETS, label_state_boot.REMOVALS]
    for name in steps[at + 1 : at + 3]:
        step = boot.MODE_STEPS[name](object(), unfinished([]))
        assert isinstance(step, mode_steps.Step) and step.clear is None


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs clickhouse-local")
def test_the_walk_pages_the_stored_tables_by_their_numeric_keys() -> None:
    """On the production tables, a page past a cursor at an id above 2**63, or at an
    incarnation, reads on from the next key: the cursor binds each key as text, which
    ClickHouse compares with the number column as a number."""
    sets = LocalCH(
        ddl("label_sets"),
        "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces) VALUES "
        f"('acme', 'c~derived', {BIG}, ['r1#0']), ('acme', 'c~derived', {BIG + 1}, ['r2#0']), "
        "('acme', 'c~derived', 9, ['r3#0'])",
    )
    removals = LocalCH(
        ddl("label_removals"),
        "INSERT INTO loom.label_removals (org, namespace, removed_namespace, incarnation, rule) "
        "VALUES ('acme', 'c', 'code-a', 0, 'org_readable'), "
        "('acme', 'c', 'code-a', 1700000000000000000, 'org_readable')",
    )

    async def walk() -> tuple[list[Any], list[Any]]:
        first, after = await boot_copies.walk(
            sets, "loom.label_sets", label_sets_pg.SET_KEY, label_sets_pg.SET_COLUMNS, None
        )
        assert after is None and [int(r["label_set_id"]) for r in first] == [9, BIG, BIG + 1]
        cursor = json.dumps(["acme", "c~derived", BIG])
        later, _ = await boot_copies.walk(
            sets, "loom.label_sets", label_sets_pg.SET_KEY, label_sets_pg.SET_COLUMNS, cursor
        )
        cursor = json.dumps(["acme", "c", "code-a", 0, "org_readable"])
        entries, _ = await boot_copies.walk(
            removals,
            "loom.label_removals",
            label_sets_pg.REMOVAL_KEY,
            label_sets_pg.REMOVAL_COLUMNS,
            cursor,
        )
        return later, entries

    later, entries = asyncio.run(walk())
    assert [int(r["label_set_id"]) for r in later] == [BIG + 1]
    assert [int(r["incarnation"]) for r in entries] == [1700000000000000000]
