"""A read of memory at a past time judges a key's versions under the namespace and under its
derived shadow as two lines, and a delete ends only its own line, as a read with no time
field serves the live head of either name; on clickhouse-local against the production
tables.

Two writes leave a delete under one name while the key stands under the other. A person who
deletes their own kept version (in the shadow) is served the shared version (in the
namespace) again, and a keyed write that moves a key to the other name tombstones the
version it leaves there (`labels.supersede_other_name`, trace `superseded:label`) at a
version above the row it wrote (`version_over`). At a past time after either, the key
answers with the version that stands, by key (`memory.get`), in a list (`memory.list`), in a
search (`memory.search`) and in the change feed (`memory.changes`), with `since` and
`superseded_at` as that version's line has them. A reader who reads no version under the
other name reads the delete as the key's, as a read with no time field does
(docs/architecture/labels.md, a read at a past record time).

A defect these fail on: a version, bounds, reduction or change statement, or the rule's
input, that takes the newest version under either name as the key's, so that a delete
under one name hides the version that stands under the other.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.core.past_time import Instants, bound_time
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import changes, past_time
from server.memory.app.labels import SUPERSEDED_TRACE
from server.memory.app.past_time import ReadRule
from server.memory.store import past_time as store
from server.memory.store import past_time_search
from server.memory.store.past_time import ChangeQuery, HeadFilters, ScopeQuery
from server.memory.store.rows import version_time
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
]

ORG, NS, KEY = "acme", "team", "plan"
SHADOW = naming.shadow_of(NS)
IDENTITY = ("a", "-", "-")
KEY_ID = (*IDENTITY, KEY)
MEMORY_ID = "00000000-0000-0000-0000-00000000000a"
# A person's kept set in the shadow, and a labelled set of the shadow.
KEPT, LABELLED = 21, 23
# The kept set's person reads both; a reader reads the labelled set and not the kept one;
# a plain reader reads no set of the shadow, so its statements name the namespace alone.
HOLDER = LabelScope(
    targets=(NS,), shadows={SHADOW: (KEPT, LABELLED)}, kept={SHADOW: frozenset({KEPT})}
)
READER = replace(HOLDER, shadows={SHADOW: (LABELLED,)})
PLAIN = LabelScope(targets=(NS,))
START = datetime(2026, 1, 1, tzinfo=UTC)
V1, V2, V3, V4, V5 = (
    int((START + timedelta(hours=h)).timestamp()) * 1_000_000_000 for h in range(5)
)
NOW = START + timedelta(days=1)
SERVED = ("active", "conflicted")
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, updated_at, last_reinforced_at, tombstoned_at,"
    " label_set_id, source_trace"
)
_WRITTEN = "'2026-01-01 00:00:00'"
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(\.\d+)?$")


def _row(
    namespace: str,
    version: int,
    value: str,
    *,
    label: int = 0,
    deleted: bool = False,
    trace: str = "",
) -> str:
    """A version of `KEY` under `IDENTITY`, in `namespace` under the label set `label`."""
    deleted_at = f"toDateTime({version // 1_000_000_000}, 'UTC')" if deleted else "NULL"
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{KEY}', '{MEMORY_ID}', 'semantic',"
        f" '{value}', '{value.lower() * 64}', {version}, {_WRITTEN}, {_WRITTEN}, {_WRITTEN},"
        f" {deleted_at}, {label}, '{trace}')"
    )


class _Local(LocalCH):
    """A `LocalCH` that answers a time as the naive datetime the server's client answers."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        return [{k: _timed(v) for k, v in r.items()} for r in rows]

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


def _timed(value: Any) -> Any:
    if isinstance(value, str) and _TIME.match(value):
        return datetime.fromisoformat(value)
    return value


def _store(history: tuple[str, ...]) -> _Local:
    """`history` in `loom.memory_versions`, and in `loom.memory`, which `FINAL` reduces to
    the newest row under each name, with the tables the guards read empty."""
    rows = ", ".join(history)
    return _Local(
        ddl("memory_versions"),
        ddl("memory"),
        ddl("namespaces"),
        ddl("org_retention"),
        ddl("erasure_requests"),
        ddl("memory_refusals"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {rows}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {rows}",
    )


@pytest.fixture
def served_by(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Installs a store and a label scope for the reads that follow."""

    def install(ch: _Local, label: LabelScope) -> _Local:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return replace(label, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        monkeypatch.setattr("server.memory.app.past_time.get_client", lambda: ch)
        monkeypatch.setattr(past_time, "time", SimpleNamespace(time=START.timestamp))
        return ch

    yield install


def _at(version: int) -> Instants:
    return Instants(clock="record", record_ns=version + 1)


# The shared version in the namespace, the holder's kept version above it in the shadow,
# and the holder's delete of the kept version: the holder is served the shared one again.
SHARED = _row(NS, V1, "A")
KEPT_LIVE = _row(SHADOW, V2, "B", label=KEPT)
KEPT_GONE = (SHARED, KEPT_LIVE, _row(SHADOW, V3, "B", label=KEPT, deleted=True))
# The shared version deleted above the holder's kept version, which stays the holder's.
SHARED_GONE = (SHARED, KEPT_LIVE, _row(NS, V3, "A", deleted=True))
# A labelled write moves the key to the shadow and tombstones the version it leaves in
# the namespace at a version above its own.
MOVED = (
    SHARED,
    _row(SHADOW, V2, "B", label=LABELLED),
    _row(NS, V3, "A", deleted=True, trace=SUPERSEDED_TRACE),
)


async def _get(ch: _Local, label: LabelScope, served_by: Any, at: int) -> Any:
    served_by(ch, label)
    return (await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(at))).answers[KEY]


def _served(answer: Any) -> tuple[Any, ...]:
    """The version an answer serves, with what it says of it since."""
    assert answer.serves_value and answer.row is not None, answer
    return answer.row.version, answer.since, answer.superseded_at


@pytest.mark.parametrize(
    ("history", "label", "at", "expected"),
    [
        (KEPT_GONE, HOLDER, V4, (V1, "current", None)),
        # The holder's kept version while it lived: the version served now differs.
        (KEPT_GONE, HOLDER, V2, (V2, "changed", version_time(V3))),
        (SHARED_GONE, HOLDER, V4, (V2, "current", None)),
        (MOVED, READER, V4, (V2, "current", None)),
        # Before the tombstone landed: the moved version is current, and superseded by none.
        (MOVED, READER, V2, (V2, "current", None)),
        (MOVED, READER, V1, (V1, "changed", version_time(V2))),
    ],
    ids=[
        "own_kept_deleted",
        "own_kept_before_its_delete",
        "shared_deleted_kept_lives",
        "moved",
        "moved_before_tombstone",
        "before_the_move",
    ],
)
async def test_a_read_by_key_serves_the_version_that_stands_under_the_other_name(
    history: tuple[str, ...], label: LabelScope, at: int, expected: tuple[Any, ...], served_by: Any
) -> None:
    """A read by key at a past time serves the version that stands under one name above a
    delete under the other, with `since` and `superseded_at` of its own line: what a read
    with no time field serves. Fails when the newer delete decides the key, so it answers
    as deleted, or a delete that left the key standing reads as one since."""
    assert _served(await _get(_store(history), label, served_by, at)) == expected


async def test_a_reader_who_reads_no_version_under_the_other_name_reads_the_delete(
    served_by: Any,
) -> None:
    """A reader who reads no set of the shadow reads the moved key's tombstone as its
    delete, as a read with no time field finds no version it reads, and is served the
    version before it with `since` saying so. Fails when the tombstone of a move is left
    out wherever it lies: the version it ended would be served again."""
    gone = await _get(_store(MOVED), PLAIN, served_by, V4)
    assert not gone.found and gone.decision.last_delete is not None
    assert _served(await _get(_store(MOVED), PLAIN, served_by, V1)) == (
        V1,
        "deleted",
        version_time(V3),
    )


async def test_a_delete_under_both_names_deletes_the_key(served_by: Any) -> None:
    """The moved key deleted under the shadow, where it stood, is deleted at a past time
    after that delete. Fails when a delete under one name gives the key to the other's
    older version."""
    deleted = (*MOVED, _row(SHADOW, V4, "B", label=LABELLED, deleted=True))
    answer = await _get(_store(deleted), READER, served_by, V5)
    assert not answer.found and answer.decision.last_delete is not None


@pytest.mark.parametrize(
    ("history", "label", "version"),
    [(KEPT_GONE, HOLDER, V1), (SHARED_GONE, HOLDER, V2), (MOVED, READER, V2)],
    ids=["own_kept_deleted", "shared_deleted_kept_lives", "moved"],
)
async def test_a_list_lists_the_key_at_the_version_that_stands(
    history: tuple[str, ...], label: LabelScope, version: int, served_by: Any
) -> None:
    """A list at a past time names the key, and serves it at the version that stands under
    one name above a delete under the other. Fails when the reduction takes the newer
    delete as the key's head and leaves the key out."""
    served_by(_store(history), label)
    page = await past_time.read_scope(
        ScopeQuery(ORG, NS, "*", "*", "*", head=HeadFilters(served=SERVED)),
        _at(V4),
        after=None,
        limit=10,
        stated_dates_only=False,
        rule=ReadRule(SERVED, SERVED, expiry_applies=False),
        lists=lambda answer: answer.found,
    )
    row = page.answers[KEY_ID].row if KEY_ID in page.answers else None
    assert page.listed == (KEY_ID,) and row is not None and row.version == version


@pytest.mark.parametrize(
    ("history", "label", "version", "sha"),
    [(KEPT_GONE, HOLDER, V1, "a"), (SHARED_GONE, HOLDER, V2, "b"), (MOVED, READER, V2, "b")],
    ids=["own_kept_deleted", "shared_deleted_kept_lives", "moved"],
)
async def test_a_search_ranks_the_version_that_stands(
    history: tuple[str, ...], label: LabelScope, version: int, sha: str, served_by: Any
) -> None:
    """The set a search at a past time ranks holds the key at the version that stands under
    one name above a delete under the other. Fails when the newer delete is the key's head,
    or a delete at or above that head, so the key is left out."""
    ch = served_by(_store(history), label)
    as_of = past_time_search.as_of_set(
        past_time_search.SearchSet(
            query=ScopeQuery(ORG, NS, "*", "*", "*"), served=SERVED, excluded_types=()
        ),
        V4 + 1,
        scope=WHOLE_NAMESPACE,
        label=label,
        since_s=0,
        margin_s=0,
    )
    rows = await ch.query_all(as_of.sql, as_of.params)
    assert [(*store._key_id(r), r["head_version"], r["head_sha"]) for r in rows] == [
        (*KEY_ID, version, sha * 64)
    ]


async def _changed(ch: _Local, since: int, until: int) -> list[tuple[Any, ...]]:
    query = ChangeQuery(ORG, NS, None, None, None, since + 1, until + 1, now_s=int(NOW.timestamp()))
    page = await store.changed_keys(
        query, scope=WHOLE_NAMESPACE, kinds=[], after=None, limit=10, ch=ch
    )
    counts = await store.change_counts(query, scope=WHOLE_NAMESPACE, ch=ch)
    assert page is not None
    entries = [changes._change(k) for k in page.keys]
    assert sum(counts.values()) == len(entries)
    return [(e.kind, e.version_before, e.version_after, e.changed_at) for e in entries]


@pytest.mark.parametrize(
    ("history", "label", "since", "expected"),
    [
        # The holder was served the kept version at `since` and the shared one at `until`,
        # from the kept version's delete on.
        (KEPT_GONE, HOLDER, V2, [("revised", V2, V1, bound_time(V3))]),
        (SHARED_GONE, HOLDER, V2, []),
        (MOVED, READER, V1, [("revised", V1, V2, bound_time(V2))]),
        # The tombstone is the one version in the window: nothing the reader reads changed.
        (MOVED, READER, V2, []),
    ],
    ids=["own_kept_deleted", "shared_deleted_kept_lives", "moved", "moved_tombstone_alone"],
)
async def test_the_change_feed_compares_the_versions_that_stand(
    history: tuple[str, ...],
    label: LabelScope,
    since: int,
    expected: list[tuple[Any, ...]],
    served_by: Any,
) -> None:
    """`memory.changes` compares, at each bound, the version that stands under one name
    above a delete under the other, and dates a change to the shared version by the delete
    that ended the newer kept one. Fails when the newer delete is the version a bound
    compares, so the key is listed as deleted, or a change is dated before `since`."""
    ch = served_by(_store(history), label)
    assert await _changed(ch, since, V4) == expected


async def test_the_change_feed_lists_a_delete_under_both_names(served_by: Any) -> None:
    """The moved key deleted where it stood is listed as deleted. Fails when the delete
    under one name gives the key to the other's older version."""
    deleted = (*MOVED, _row(SHADOW, V4, "B", label=LABELLED, deleted=True))
    ch = served_by(_store(deleted), READER)
    assert await _changed(ch, V2, V5) == [("deleted", V2, V4, bound_time(V4))]


@pytest.mark.parametrize(
    ("history", "label"),
    [(KEPT_GONE, HOLDER), (SHARED_GONE, HOLDER), (MOVED, READER)],
    ids=["own_kept_deleted", "shared_deleted_kept_lives", "moved"],
)
async def test_under_the_postgres_authority_a_key_answers_as_on_clickhouse(
    history: tuple[str, ...], label: LabelScope, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the heads are the authority's, read apart from the
    history's bounds (`pg_memory.served_key_heads`). With the authority holding the heads
    ClickHouse holds, the bounds, the head and the answer at a past time are those of a
    read on ClickHouse alone. Fails when the bounds the authority's read takes judge a
    key's names otherwise than the statement that reads ClickHouse's heads beside them."""
    ch = served_by(_store(history), label)
    ids = [KEY_ID]
    alone = await store.bounds_and_heads(ORG, NS, ids, V4 + 1, scope=WHOLE_NAMESPACE, ch=ch)
    expected = await _get(ch, label, served_by, V4)
    # The head a read by key serves: a live one first, then the newest.
    held = await ch.query_all(
        "SELECT * FROM loom.memory FINAL ORDER BY tombstoned_at IS NULL DESC, version DESC LIMIT 1"
    )

    async def authority(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        assert (org, list(keys)) == (ORG, ids)
        return {KEY_ID: held[0]}

    # The store reads the heads from the authority; the rest of the read is unchanged.
    monkeypatch.setattr(store, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(store.pg_memory, "served_key_heads", authority)
    bounds, heads, _ = await store.bounds_and_heads(
        ORG, NS, ids, V4 + 1, scope=WHOLE_NAMESPACE, ch=ch
    )
    assert (bounds, heads) == alone[:2]
    # The read waits for the projection apart (`_admit`), as a request that has waited.
    read = await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(V4), admitted=True)
    assert read.answers[KEY] == expected
