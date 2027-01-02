"""Under the Postgres authority, a read of memory at a past time leaves out a version the
authority lost, as `memory.history` does, on clickhouse-local against the production
tables, with the authority's heads and its journal played by stubs.

A commit a failover lost is a version ClickHouse's history holds of a row key above the
newest version the journal may lack, which the journal does not hold (`pg_memory.Held`).
A read by key at a past time (`memory.get` with `as_of`), a list (`memory.list`) and the
changes of a window (`memory.changes`) answer as a history that never held the version
answers, with one read of the journal for the request over the keys it reads: the version
is no key's version at a bound, its newest, its delete, the version after another, its
`high` label or a change's version. Where ClickHouse's head is the lost version, which the
change statement judges by, the key has no change entry until its next write reaches
ClickHouse, rather than one the lost version made. A list names its keys from the history
before the journal is read, so a lost delete that is a key's newest version at the bound
leaves the key unlisted.

A defect these fail on: a read that takes a version the journal lacks above its row key's
`through` as the version at a bound, the newest version the head check compares the
authority head with, the version that supersedes another or a change's version, so that
the lost value, its delete or its `high` label is served or counted; or one that reads the
journal once for each statement.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_temporal import MemoryChangesInput
from server.memory.app import changes, past_time
from server.memory.store import past_time as store
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.test_past_time_kept_heads_pg import _key_of, _stored
from tests.unit.test_past_time_kept_versions import (
    IDENTITY,
    KEY,
    KEY_ID,
    NS,
    ORG,
    SERVED,
    START,
    V1,
    V2,
    V3,
    V4,
    _at,
    _changes_query,
    _row,
    _store,
)
from tests.unit.test_past_time_kept_versions import served_by as served_by  # the fixture

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
]

# The request reads the namespace alone, so no kept set adds reads of its own.
LABEL = LabelScope(targets=(NS,))
# The row key of `KEY_ID` under the namespace, as the journal names it.
ROW_KEY = (NS, *KEY_ID)
# A second before the first version.
V0 = V1 - 1_000_000_000

# Each case: the history with the lost version (V2), ClickHouse's heads there, the history
# that never held it and its heads, the authority's heads, and what the journal holds of
# the row key (`through` and its versions above that).
CASES: dict[str, tuple[Any, ...]] = {
    "a lost write over the head": (
        (_row(NS, V1, "A"), _row(NS, V2, "B")),
        (_row(NS, V2, "B"),),
        (_row(NS, V1, "A"),),
        (_row(NS, V1, "A"),),
        (_row(NS, V1, "A"),),
        (V1, ()),
    ),
    "a lost delete over the head": (
        (_row(NS, V1, "A"), _row(NS, V2, "A", deleted=True)),
        (_row(NS, V2, "A", deleted=True),),
        (_row(NS, V1, "A"),),
        (_row(NS, V1, "A"),),
        (_row(NS, V1, "A"),),
        (V1, ()),
    ),
    "a lost write below the head": (
        (_row(NS, V1, "A"), _row(NS, V2, "B"), _row(NS, V3, "C")),
        (_row(NS, V3, "C"),),
        (_row(NS, V1, "A"), _row(NS, V3, "C")),
        (_row(NS, V3, "C"),),
        (_row(NS, V3, "C"),),
        (V1, (V3,)),
    ),
    "a lost high write below the head": (
        (_row(NS, V1, "A"), _row(NS, V2, "B", high=True), _row(NS, V3, "C")),
        (_row(NS, V3, "C"),),
        (_row(NS, V1, "A"), _row(NS, V3, "C")),
        (_row(NS, V3, "C"),),
        (_row(NS, V3, "C"),),
        (V1, (V3,)),
    ),
}


def _authority(
    heads: Sequence[str],
    journal: tuple[int, Sequence[int]],
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Installs the authority's head reads over `heads` and its journal's read, which holds
    `journal` of `ROW_KEY` and nothing of any other row key, as one with no head and no
    journal row, for the past-time store alone, and returns the list each read names itself
    on when it runs."""
    calls: list[str] = []
    authority = _store((), tuple(heads))

    async def key_heads_by_name(
        org: str, ids: Sequence[Any], *, label: LabelScope, scope: Any
    ) -> dict[Any, dict[str, Any]]:
        calls.append("key_heads_by_name")
        return {
            (r["namespace"], _key_of(r)): r
            for r in await _stored(authority)
            if _key_of(r) in ids
            and row_in_read_scope(scope, r["user_id"], r["session_id"])
            and label_scope.admits(r, label, table="loom.memory")
        }

    async def head_versions_at_keys(
        org: str, namespace: str, keys: Sequence[str], *, scope: Any, label: LabelScope
    ) -> list[dict[str, Any]]:
        calls.append("head_versions_at_keys")
        return [r for r in await _stored(authority) if r["memory_key"] in keys]

    async def held_revisions(org: str, keys: Sequence[Any]) -> Mapping[Any, Any]:
        from server.memory.store.pg_memory import Held

        calls.append("held_revisions")
        through, versions = journal
        return {
            key: Held(through, frozenset(versions))
            if tuple(key) == ROW_KEY
            else Held(0, frozenset())
            for key in keys
        }

    monkeypatch.setattr(store, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr("server.memory.store.pg_memory.key_heads_by_name", key_heads_by_name)
    monkeypatch.setattr(
        "server.memory.store.pg_memory.head_versions_at_keys", head_versions_at_keys
    )
    monkeypatch.setattr("server.memory.store.pg_memory.held_revisions", held_revisions)
    return calls


def _worlds(case: str) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """The store, authority heads and journal of `case` with the lost version, and the same
    where it was never written."""
    lost, lost_heads, never, never_heads, authority, journal = CASES[case]
    return (lost, lost_heads, authority, journal), (never, never_heads, authority, journal)


async def _by_key(world: tuple[Any, ...], bound: int, served_by: Any, mp: Any) -> tuple[Any, ...]:
    """What a read by key of `KEY` at `bound` answers over `world`, and the authority's
    reads it made."""
    history, heads, authority, journal = world
    calls = _authority(authority, journal, mp)
    served_by(_store(history, heads), LABEL)
    read = await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(bound), admitted=True)
    return read.answers[KEY], calls


@pytest.mark.parametrize("case", list(CASES))
@pytest.mark.parametrize("bound", [V1, V2, V3], ids=["at V1", "at V2", "at V3"])
async def test_a_read_by_key_answers_as_where_the_lost_version_was_never_written(
    case: str, bound: int, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read by key at a past time answers as a history that never held the version the
    authority lost: at and after that version the version below it, or the one above, with
    the times and the `high` label that history gives, by one read of the journal. Fails
    when the lost version is the version at the bound, the history's newest the head check
    compares the authority head with, the version that supersedes the one below it, or the
    version that labels the key `high`."""
    lost_world, never_world = _worlds(case)
    lost, calls = await _by_key(lost_world, bound, served_by, monkeypatch)
    never, _ = await _by_key(never_world, bound, served_by, monkeypatch)
    assert lost == never
    assert calls.count("held_revisions") == 1


async def test_a_lost_write_over_the_head_is_not_served(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """V1 "A" and V2 "B" were delivered, and a failover lost V2: the authority head is V1.
    A read by key at V2 serves "A" at V1, superseded by nothing. Fails when it serves "B",
    the version `memory.history` leaves out as lost."""
    lost_world, _ = _worlds("a lost write over the head")
    answer, _ = await _by_key(lost_world, V2, served_by, monkeypatch)
    assert answer.serves_value and answer.row is not None
    assert (answer.row.value, answer.row.version, answer.superseded_at) == ("A", V1, None)


async def _listed(world: tuple[Any, ...], bound: int, served_by: Any, mp: Any) -> tuple[Any, ...]:
    """What a list of the namespace at `bound` answers over `world`, and the authority's
    reads it made."""
    history, heads, authority, journal = world
    calls = _authority(authority, journal, mp)
    served_by(_store(history, heads), LABEL)
    read = await past_time.read_scope(
        store.ScopeQuery(ORG, NS, "*", "*", "*", head=store.HeadFilters(served=SERVED)),
        _at(bound),
        after=None,
        limit=10,
        stated_dates_only=False,
        served=SERVED,
        lists=lambda answer: answer.found,
    )
    return read, calls


# The cases whose lost version is a write: the statement that names a list's keys reads
# the namespace before the keys are known, so a lost delete that is a key's newest version
# at the bound leaves the key unnamed (`store.scope_reduction`).
LISTED = [case for case in CASES if "delete" not in case]


@pytest.mark.parametrize("case", LISTED)
@pytest.mark.parametrize("bound", [V2, V3], ids=["at V2", "at V3"])
async def test_a_list_lists_the_key_as_where_the_lost_version_was_never_written(
    case: str, bound: int, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A list at a past time lists the key it names as a history that never held the
    version the authority lost lists it, by one read of the journal. Fails when the lost
    version is the version the list serves, the newest version the head check compares
    the authority head with, or the version that labels the key `high`."""
    lost_world, never_world = _worlds(case)
    lost, calls = await _listed(lost_world, bound, served_by, monkeypatch)
    never, _ = await _listed(never_world, bound, served_by, monkeypatch)
    assert lost.listed == (KEY_ID,)
    assert lost == never
    assert calls.count("held_revisions") == 1


async def _changed(world: tuple[Any, ...], window: tuple[int, int], served_by: Any, mp: Any) -> Any:
    """The entries `memory.changes` lists over `world` for `window`, each key with its
    kind, its two versions, its versions in the window and whether its text changed, and
    the authority's reads it made."""
    history, heads, authority, journal = world
    calls = _authority(authority, journal, mp)
    served_by(_store(history, heads), LABEL)
    since, until = window
    query = _changes_query(since, until)
    asked = MemoryChangesInput(
        org=ORG,
        namespace=NS,
        since=datetime.fromtimestamp(since // 1_000_000_000, UTC),
        until=datetime.fromtimestamp(until // 1_000_000_000, UTC),
    )
    now = datetime.fromtimestamp(query.now_s, UTC)
    read = await changes._read(asked, query, None, int(START.timestamp()), None, now)
    entries = [
        (k.key, k.kind, k.version_before, k.version_after, k.versions_in_window, k.text_changed)
        for k in read.served
    ]
    return entries, calls


# Each case with a lost version, the windows in which ClickHouse's head is not the lost
# version, and the entries there.
CHANGE_CASES = [
    ("a lost write over the head", (V1, V2), []),
    ("a lost write over the head", (V1, V4), []),
    ("a lost delete over the head", (V1, V2), []),
    ("a lost write below the head", (V1, V2), []),
    ("a lost write below the head", (V2, V3), [(KEY_ID, "revised", V1, V3, 1, True)]),
    ("a lost write below the head", (V1, V3), [(KEY_ID, "revised", V1, V3, 1, True)]),
    ("a lost write below the head", (V0, V3), [(KEY_ID, "added", None, V3, 2, True)]),
    ("a lost high write below the head", (V0, V3), [(KEY_ID, "added", None, V3, 2, True)]),
]


@pytest.mark.parametrize(("case", "window", "expected"), CHANGE_CASES)
async def test_a_change_read_lists_the_key_as_where_the_lost_version_was_never_written(
    case: str,
    window: tuple[int, int],
    expected: list[Any],
    served_by: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`memory.changes` lists the key's change as a history that never held the version
    the authority lost lists it, by one read of the journal: no change the lost version
    made, the version below it as the version before, and the lost version not counted in
    the window. Fails when the lost version is a bound's version, the one that ends the key
    or one of the window's versions."""
    lost_world, never_world = _worlds(case)
    lost, calls = await _changed(lost_world, window, served_by, monkeypatch)
    never, _ = await _changed(never_world, window, served_by, monkeypatch)
    assert lost == never == expected
    assert calls.count("held_revisions") == 1


async def test_a_key_whose_clickhouse_head_is_the_lost_version_has_no_change_entry(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The change statement judges a key by ClickHouse's head, which is the lost version
    until the key's next write reaches ClickHouse: above every version the journal holds,
    it reads as a history behind its head, so the key has no entry where a history that
    never held the lost version lists it. Fails when the entry names the lost version, as
    the version after or the one the window added."""
    lost_world, never_world = _worlds("a lost write over the head")
    lost, _ = await _changed(lost_world, (V0, V3), served_by, monkeypatch)
    never, _ = await _changed(never_world, (V0, V3), served_by, monkeypatch)
    assert never == [(KEY_ID, "added", None, V1, 1, True)]
    assert lost == []
