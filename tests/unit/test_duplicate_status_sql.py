"""The served-duplicate reads on clickhouse-local over the real `loom.memory`: the status
of each pooled row, and the canonical behind each hidden duplicate, its key's newest
version as a `FINAL` read finds it."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain.search_types import RowKey, record_row_key
from server.memory.store import dedup
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, bytes_read, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_ROWS = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, version, status, duplicate_of, value) VALUES "
    "('o', 'n', 'a', '-', 's1', 'k1', generateUUIDv4(), 1, 'duplicate', 'c-old', 'v'), "
    "('o', 'n', 'a', '-', 's2', 'k1', generateUUIDv4(), 2, 'duplicate', 'c-new', 'v'), "
    "('o', 'n', 'a', '-', 's1', 'k2', generateUUIDv4(), 1, 'active', '', 'v'), "
    "('o', 'n', 'a', '-', 's2', 'k2', generateUUIDv4(), 1, 'duplicate', 'c-2', 'v'), "
    "('o', 'n', 'b', '-', 's1', 'k1', generateUUIDv4(), 1, 'active', '', 'v')"
)


async def test_a_row_read_answers_for_that_row_alone() -> None:
    rows = [RowKey("n", "a", "-", "s2", "k2"), RowKey("n", "", "", "", "k1")]
    found = await dedup.status_by_rows(
        "o", rows, scope=WHOLE_NAMESPACE, ch=LocalCH(ddl("memory"), _ROWS)
    )
    # a key named without its row's identity matches no stored row
    assert [(record_row_key(s), s.status) for s in found] == [(rows[0], "duplicate")]


_ID = "00000000-0000-0000-0000-00000000000a"
_OTHER = "00000000-0000-0000-0000-00000000000b"
_ENTRY = "r#0:default_label"
# `loom.memory` with merges stopped, so each version stays in the part it was written to.
_PARTS = (ddl("memory"), "SYSTEM STOP MERGES loom.memory")


def _version(
    agent: str,
    memory_id: str,
    version: int,
    value: str,
    *,
    status: str = "active",
    tombstoned: bool = False,
    namespace: str = "n",
    label_set_id: int = 0,
    reach_removed: tuple[str, ...] = (),
) -> str:
    """One version of key `k` under `agent`, in a part of its own."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, version, status, tombstoned_at, value, memory_type, label_set_id, "
        f"reach_removed) VALUES ('o', '{namespace}', '{agent}', '-', '-', 'k', '{memory_id}', "
        f"{version}, '{status}', {'now()' if tombstoned else 'NULL'}, '{value}', 'semantic', "
        f"{label_set_id}, {list(reach_removed)})"
    )


async def _served(*versions: str, ids: tuple[str, ...] = (_ID,)) -> list[tuple[str, str, int]]:
    rows = await dedup.canonical_rows_by_ids(
        "o", ["n"], list(ids), scope=WHOLE_NAMESPACE, ch=LocalCH(*_PARTS, *versions)
    )
    return [(r.agent, r.value, r.version) for r in rows]


def _install(scope: LabelScope) -> None:
    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    label_scope.install(loader)


async def test_the_newest_version_of_the_canonical_is_served() -> None:
    versions = (_version("a", _ID, 1, "old"), _version("a", _ID, 2, "new"))
    assert await _served(*versions) == [("a", "new", 2)]


@pytest.mark.parametrize(
    "gone", [{"status": "superseded"}, {"tombstoned": True}], ids=["superseded", "deleted"]
)
async def test_a_canonical_whose_newest_version_is_not_active_is_not_served(
    gone: dict[str, Any],
) -> None:
    versions = (_version("a", _ID, 1, "old"), _version("a", _ID, 2, "gone", **gone))
    assert await _served(*versions) == []


async def test_an_id_held_under_two_keys_is_served_from_the_key_whose_head_is_live() -> None:
    """A restore that rebinds the agent writes the id under a second key. The id's newest
    version is the first key's deletion, and the second key's head still serves it."""
    versions = (
        _version("a", _ID, 1, "first"),
        _version("b", _ID, 2, "restored"),
        _version("a", _ID, 3, "first", tombstoned=True),
    )
    assert await _served(*versions) == [("b", "restored", 2)]


async def test_an_id_whose_key_another_id_now_heads_is_not_served() -> None:
    """Two first writes of one key race and each mints an id: the newer one heads the key,
    so the older one reads as gone though its row stays until the parts merge."""
    versions = (_version("a", _ID, 1, "lost"), _version("a", _OTHER, 2, "won"))
    assert await _served(*versions) == []


async def test_a_canonical_in_a_readable_shadow_is_served_and_one_of_another_set_is_not() -> None:
    """The keys are looked up under every name the request reads, the namespace's shadow
    among them, and a shadow row of a label set the request may not read is not served."""
    shadow = naming.shadow_of("n")
    _install(LabelScope(targets=("n",), shadows={shadow: (7,)}))
    versions = (
        _version("a", _ID, 1, "readable", namespace=shadow, label_set_id=7),
        _version("b", _OTHER, 1, "unreadable", namespace=shadow, label_set_id=8),
    )
    assert await _served(*versions, ids=(_ID, _OTHER)) == [("a", "readable", 1)]


async def test_a_canonical_whose_head_carries_a_removal_the_request_lacks_is_not_served() -> None:
    """The removal is tested after the merge: the version before it is not served instead."""
    _install(LabelScope(targets=("n",), unheld={"n": (_ENTRY,)}))
    versions = (
        _version("a", _ID, 1, "open"),
        _version("a", _ID, 2, "removed", reach_removed=(_ENTRY,)),
    )
    assert await _served(*versions) == []


async def test_the_key_set_and_the_read_take_one_snapshot_with_the_condition_cache_off() -> None:
    """The set's rows change while the parts do not: a second snapshot could leave a key out
    of the set, and a cached granule mask its head out of the read."""
    ch = RecordedCH(*_PARTS, _version("a", _ID, 1, "canonical"))

    await dedup.canonical_rows_by_ids("o", ["n"], [_ID], scope=WHOLE_NAMESPACE, ch=ch)

    sql, _, _ = ch.answers[-1]
    assert "enable_shared_storage_snapshot_in_query = 1" in sql
    assert "use_query_condition_cache = 0" in sql


async def test_the_read_takes_the_value_of_the_canonical_and_not_of_its_neighbours() -> None:
    """The canonical's key sorts between 2,048 others of its namespace, written before it:
    the read tests the sort key before it reads a value, so it reads none of theirs, where
    a read by the id alone reads those of the granule its key falls in."""
    others = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, version, status, value, memory_type) "
        "SELECT 'o', 'n', 'a', '-', '-', if(number < 1024, 'j', 'l') || toString(number), "
        "toUUID('00000000-0000-0000-0001-' || leftPad(toString(number), 12, '0')), 1, "
        "'active', repeat('v', 1000), 'semantic' FROM numbers(2048)"
    )
    ch = RecordedCH(*_PARTS, others, _version("a", _ID, 1, "canonical"))

    rows = await dedup.canonical_rows_by_ids("o", ["n"], [_ID], scope=WHOLE_NAMESPACE, ch=ch)

    assert [r.value for r in rows] == ["canonical"]
    sql, params, _ = ch.answers[-1]
    # a granule of their values is 128,000 bytes
    assert bytes_read(ch.setup, sql, params) < 16_000
