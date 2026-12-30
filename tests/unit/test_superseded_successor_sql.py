"""The read that names a replaced fact's successor, on clickhouse-local over the real
`loom.memory`: the link between the two rows' newest versions, read without the
namespace's other rows."""

from __future__ import annotations

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain.search_types import RowKey
from server.memory.store import dedup
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, bytes_read, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_SHADOW = naming.shadow_of("n")
_ENTRY = "r#0:default_label"
# `loom.memory` with merges stopped, so each version stays in the part it was written to.
_PARTS = (ddl("memory"), "SYSTEM STOP MERGES loom.memory")


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _version(
    key: str,
    memory_id: int,
    version: int = 1,
    *,
    by: str = "",
    status: str = "",
    agent: str = "a",
    namespace: str = "n",
    tombstoned: bool = False,
    label_set_id: int = 0,
    reach_removed: tuple[str, ...] = (),
) -> str:
    """One version of `key`, in a part of its own; replaced when `by` names a successor."""
    status = status or ("superseded" if by else "active")
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, version, status, superseded_by, tombstoned_at, value, memory_type, "
        f"label_set_id, reach_removed) VALUES ('o', '{namespace}', '{agent}', '-', '-', "
        f"'{key}', '{_id(memory_id)}', {version}, '{status}', '{by}', "
        f"{'now()' if tombstoned else 'NULL'}, 'v', 'semantic', {label_set_id}, "
        f"{list(reach_removed)})"
    )


async def _named(*versions: str, pooled: tuple[RowKey, ...] = ()) -> list[tuple[str, str]]:
    """(the replaced fact's key, its successor's) for each row of `pooled`, by default `old`."""
    rows = await dedup.superseded_successors(
        "o",
        list(pooled or [RowKey("n", "a", "-", "-", "old")]),
        scope=WHOLE_NAMESPACE,
        ch=LocalCH(*_PARTS, *versions),
    )
    return sorted((r.memory_key, r.successor_key) for r in rows)


async def test_the_link_of_the_newest_version_names_the_successor() -> None:
    """`old` named `first` before it named `new`, and `new` has two versions."""
    versions = (
        _version("old", 1, 1, by=_id(2)),
        _version("old", 1, 2, by=_id(3)),
        _version("first", 2),
        _version("new", 3, 1),
        _version("new", 3, 2, by=_id(4)),  # replaced in turn, it still names itself
    )
    assert await _named(*versions) == [("old", "new")]


async def test_a_fact_whose_newest_version_is_not_replaced_is_left_out() -> None:
    restored = (_version("old", 1, 1, by=_id(2)), _version("old", 1, 2), _version("new", 2))
    duplicate = (
        _version("old", 1, 1, by=_id(2)),
        _version("old", 1, 2, status="duplicate"),
        _version("new", 2),
    )
    assert await _named(*restored) == await _named(*duplicate) == []


async def test_a_successor_that_is_gone_is_unnamed() -> None:
    """Its key's newest version is a tombstone, or holds another id."""
    old = _version("old", 1, by=_id(2))
    deleted = (old, _version("new", 2, 1), _version("new", 2, 2, tombstoned=True))
    rebound = (old, _version("new", 2, 1), _version("new", 5, 2))
    assert await _named(*deleted) == await _named(*rebound) == [("old", "")]


async def test_an_id_that_two_keys_hold_names_one_the_live_one_first() -> None:
    """A restore that rebinds the agent writes the id under a second key: the successor is
    named once, by its live row before a deleted one, though the deleted one is newer."""
    old = _version("old", 1, by=_id(2))
    both = (old, _version("new", 2), _version("new", 2, agent="b"))
    deleted = (
        old,
        _version("kept", 2),
        _version("gone", 2, 1, agent="b"),
        _version("gone", 2, 2, agent="b", tombstoned=True),
    )
    assert await _named(*both) == [("old", "new")]
    assert await _named(*deleted) == [("old", "kept")]


async def test_a_successor_the_labels_hide_is_unnamed() -> None:
    """A shadow row of a label set the request does not read, and a head that carries a
    removal it lacks, whose older version does not."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=("n",), shadows={_SHADOW: (7,)}, unheld={"n": (_ENTRY,)})

    label_scope.install(loader)
    versions = (
        _version("old", 1, by=_id(2)),
        _version("new", 2, 1),
        _version("new", 2, 2, reach_removed=(_ENTRY,)),
        _version("read", 3, by=_id(4), namespace=_SHADOW, label_set_id=7),
        _version("read_new", 4, namespace=_SHADOW, label_set_id=7),
        _version("hidden", 5, by=_id(6), namespace=_SHADOW, label_set_id=7),
        _version("hidden_new", 6, namespace=_SHADOW, label_set_id=8),
    )
    pooled = (
        RowKey("n", "a", "-", "-", "old"),
        RowKey(_SHADOW, "a", "-", "-", "read"),
        RowKey(_SHADOW, "a", "-", "-", "hidden"),
    )
    named = await _named(*versions, pooled=pooled)
    assert named == [("hidden", ""), ("old", ""), ("read", "read_new")]


async def test_a_successor_is_read_only_where_the_labels_admit_it_live_or_deleted() -> None:
    """Whether the request may read the successor's newest version, deleted or not, says
    whether a reply may name its id: one the labels hide, deleted or live, reads as one no
    row holds."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=("n",), unheld={"n": (_ENTRY,)})

    label_scope.install(loader)
    versions = (
        _version("gone", 1, by=_id(2)),
        _version("gone_new", 2, 1),
        _version("gone_new", 2, 2, tombstoned=True),
        _version("hidden", 3, by=_id(4)),
        _version("hidden_new", 4, reach_removed=(_ENTRY,)),
        _version("hidden_gone", 5, by=_id(6)),
        _version("hidden_gone_new", 6, 1, reach_removed=(_ENTRY,)),
        _version("hidden_gone_new", 6, 2, tombstoned=True, reach_removed=(_ENTRY,)),
        _version("unheld", 7, by=_id(8)),
    )
    pooled = [RowKey("n", "a", "-", "-", k) for k in ("gone", "hidden", "hidden_gone", "unheld")]
    rows = await dedup.superseded_successors(
        "o", pooled, scope=WHOLE_NAMESPACE, ch=LocalCH(*_PARTS, *versions)
    )
    assert {r.memory_key: (r.successor_key, r.successor_read) for r in rows} == {
        "gone": ("", True),
        "hidden": ("", False),
        "hidden_gone": ("", False),
        "unheld": ("", False),
    }


async def test_a_link_that_is_no_id_names_nothing() -> None:
    assert await _named(_version("old", 1, by="gone"), _version("new", 2)) == [("old", "")]


async def test_the_read_leaves_out_the_other_rows_of_the_namespace() -> None:
    """Of 20,000 facts beside the two, the read takes the granules the two keys sit in."""
    others = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, version, value, memory_type) "
        "SELECT 'o', 'n', 'a', '-', '-', if(number % 2 = 0, 'm', 'p') || toString(number), "
        "generateUUIDv4(), 1, 'v', 'semantic' FROM numbers(20000)"
    )
    ch = RecordedCH(*_PARTS, others, _version("old", 1, by=_id(2)), _version("new", 2))
    (row,) = await dedup.superseded_successors(
        "o", [RowKey("n", "a", "-", "-", "old")], scope=WHOLE_NAMESPACE, ch=ch
    )
    assert row.successor_key == "new"
    sql, params, _ = ch.answers[-1]
    # the ids, keys and versions of the whole namespace are over 600,000 bytes
    assert bytes_read(ch.setup, sql, params) < 100_000
