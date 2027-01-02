"""A read of memory at a past time judges a key's versions under the namespace and under its
derived shadow apart (`app.past_time.judge_names`), and a delete under one name ends the key
only where the other name then held no version the request may read that is no delete, as
a read with no time field then found none; on clickhouse-local against the production
tables.

Two writes leave a delete under one name while the key stands under the other. A person who
deletes their own kept version (in the shadow) is served the shared version (in the
namespace) again, and a keyed write that moves a key to the other name tombstones the
version it leaves there (`labels.supersede_other_name`, trace `superseded:label`) at a
version above the row it wrote. At a past time after either, a read by key (`memory.get`),
a list (`memory.list`), a search (`memory.search`) and the change feed (`memory.changes`)
read that delete as one of its own name's versions: `since` is `deleted` only past a delete
that ended the key, a search keeps the key, and a change is `restored` only after such a
delete. A judged retirement takes effect at its `invalid_at`
(`domain.past_time.counts_from`), and each read, and what a run was served
(`run.reliance`), dates what it changes from then; one that a newer version of its name
overtook before then is never its name's version. A reader who reads no version under the
other name reads the delete as the key's, as a read with no time field does
(docs/architecture/labels.md, a read at a past record time).

A defect these fail on: a delete under one name read as the key's, a search set that groups
a key's versions across both names or ranks a name whose head the reader may not read, or a
judged retirement placed at its stamp or where it was overtaken.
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
from server.memory.domain import refusals
from server.memory.domain.read_receipts import MEMORY
from server.memory.store import past_time as store
from server.memory.store import past_time_search
from server.memory.store.past_time import ChangeQuery, HeadFilters, ScopeQuery
from server.memory.store.rows import read_memory_value, version_time
from server.tasks.app import run_as_served
from server.tasks.domain.reliance import Served, reliance
from server.tasks.store import runs as runs_store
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
# A reader of another set of the shadow, who reads neither the kept nor the labelled set.
OTHER = 25
STRANGER = replace(HOLDER, shadows={SHADOW: (OTHER,)})
START = datetime(2026, 1, 1, tzinfo=UTC)
V1, V2, V3, V4, V5 = (
    int((START + timedelta(hours=h)).timestamp()) * 1_000_000_000 for h in range(5)
)
NOW = START + timedelta(days=1)
HALF_HOUR = 1_800_000_000_000
SERVED = ("active", "conflicted")
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, updated_at, last_reinforced_at, tombstoned_at,"
    " label_set_id, source_trace, status, invalid_at, tags"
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
    status: str = "active",
    memory_type: str = "semantic",
    invalid_s: int | None = None,
    born: bool = False,
    tags: tuple[str, ...] = (),
) -> str:
    """A version of `KEY` under `IDENTITY`, in `namespace` under the label set `label`,
    whose content hash is its value's first letter, repeated; `invalid_s` is the second its
    judged retirement took effect, None for none. A version `born` begins a life of the
    key, whose `created_at` is its own time; every other version's is the first."""
    deleted_at = f"toDateTime({version // 1_000_000_000}, 'UTC')" if deleted else "NULL"
    invalid_at = "NULL" if invalid_s is None else f"toDateTime({invalid_s}, 'UTC')"
    created = f"toDateTime({version // 1_000_000_000}, 'UTC')" if born else _WRITTEN
    tagged = ", ".join(f"'{t}'" for t in tags)
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{KEY}', '{MEMORY_ID}', '{memory_type}',"
        f" '{value}', '{value[0].lower() * 64}', {version}, {created}, {_WRITTEN}, {_WRITTEN},"
        f" {deleted_at}, {label}, '{trace}', '{status}', {invalid_at}, [{tagged}])"
    )


class _Local(LocalCH):
    """A `LocalCH` that answers a time as the naive datetime the server's client answers."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.__dict__.setdefault("sent", []).append(sql)
        rows = await super().query_all(sql, params, **kw)
        return [{k: _timed(v) for k, v in r.items()} for r in rows]

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


def _timed(value: Any) -> Any:
    if isinstance(value, str) and _TIME.match(value):
        return datetime.fromisoformat(value)
    return value


def _store(history: tuple[str, ...], *more: str) -> _Local:
    """`history` in `loom.memory_versions`, and in `loom.memory`, which `FINAL` reduces to
    the newest row under each name, with the tables the guards read empty but for the
    statements `more` runs."""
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
        *more,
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
# The shared version written again and stored as a duplicate above the holder's kept
# version, then the holder's delete of the kept version: a read with no time field leaves
# out the delete and serves the duplicate (`reads.get_by_key`).
RETIRED_KEPT_GONE = (
    SHARED,
    KEPT_LIVE,
    _row(NS, V3, "A", status="duplicate"),
    _row(SHADOW, V4, "B", label=KEPT, deleted=True),
)

# The shared version stored as a duplicate under the holder's kept version, a judged
# retirement of the kept version that counts from V4, and the holder's delete of the kept
# version at V3, which drew its stamp before the judgment and landed after the resolver
# read the kept version: the delete is the shadow's newest version from V3 on, and the
# retirement, stamped below it, never is.
RACED = (
    _row(NS, V1, "A", status="duplicate"),
    KEPT_LIVE,
    _row(SHADOW, V2 + 1, "B", label=KEPT, status="superseded", invalid_s=V4 // 1_000_000_000),
    _row(SHADOW, V3, "B", label=KEPT, deleted=True),
)
# The same, with the shared duplicate deleted after the retirement counts.
RACED_GONE = (*RACED, _row(NS, V4 + HALF_HOUR, "A", deleted=True))
# The holder's kept version and its delete, the shared version then written as a
# duplicate, a judged retirement of the kept version that drew its stamp after both and
# counts from V5, and the holder's delete at V4 of the retired version a read with no time
# field then served it: the retirement never is the shadow's version.
RACED_LATE = (
    KEPT_LIVE,
    _row(SHADOW, V3, "B", label=KEPT, deleted=True),
    _row(NS, V3 + HALF_HOUR, "A", status="duplicate"),
    _row(
        SHADOW,
        V3 + HALF_HOUR + 1,
        "B",
        label=KEPT,
        status="superseded",
        invalid_s=V5 // 1_000_000_000,
    ),
    _row(SHADOW, V4, "B", label=KEPT, deleted=True),
)
# As in `RACED_LATE`, with the shared version written as active, and in place of the
# retirement a write of the kept version that carries a retirement time of V5 forward, so
# it counts from then (`domain.past_time.counts_from`): a version of a served status, which
# the holder's delete at V4 overtook.
RACED_LATE_SERVED = (
    KEPT_LIVE,
    _row(SHADOW, V3, "B", label=KEPT, deleted=True),
    _row(NS, V3 + HALF_HOUR, "A"),
    _row(SHADOW, V3 + HALF_HOUR + 1, "B", label=KEPT, invalid_s=V5 // 1_000_000_000),
    _row(SHADOW, V4, "B", label=KEPT, deleted=True),
)


async def _get(ch: _Local, label: LabelScope, served_by: Any, at: int) -> Any:
    served_by(ch, label)
    return (await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(at))).answers[KEY]


async def _get_version(ch: _Local, label: LabelScope, served_by: Any, version: int) -> Any:
    """What `memory.get` with `version` answers."""
    served_by(ch, label)
    exact = Instants(clock="record", record_ns=version, version=version)
    return (await past_time.read_keys(ORG, NS, IDENTITY, [KEY], exact)).answers[KEY]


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
        # A retirement of the other name that counts after the bound, where a delete stamped
        # above it counted first: by the bound, above it, and the retirement above it too,
        # over a version read of an unserved status, which the first place above the bound
        # of a version found supersedes, and of a served status, which the first of a
        # version served there does.
        (RACED, HOLDER, V3 + HALF_HOUR, (V1, "current", None)),
        (RACED_LATE, HOLDER, V3 + HALF_HOUR + 1, (V3 + HALF_HOUR, "current", None)),
        (RACED_LATE, HOLDER, V3 + HALF_HOUR - 1, (V3 + HALF_HOUR, "current", None)),
        (RACED_LATE_SERVED, HOLDER, V3 + HALF_HOUR - 1, (V3 + HALF_HOUR, "current", None)),
    ],
    ids=[
        "own_kept_deleted",
        "own_kept_before_its_delete",
        "shared_deleted_kept_lives",
        "moved",
        "moved_before_tombstone",
        "before_the_move",
        "overtaken_by_the_bound",
        "overtaken_above_the_bound",
        "retirement_and_overtaken_above_the_bound",
        "served_retirement_and_overtaken_above_the_bound",
    ],
)
async def test_a_read_by_key_serves_the_version_that_stands_under_the_other_name(
    history: tuple[str, ...], label: LabelScope, at: int, expected: tuple[Any, ...], served_by: Any
) -> None:
    """A read by key at a past time serves the version that stands under one name above a
    delete under the other, with `since` and `superseded_at` of its own name: what a read
    with no time field serves. Fails when the newer delete decides the key, so it answers
    as deleted, or a delete that left the key standing reads as one since, or when a judged
    retirement of the other name that a newer version of its name overtook before it
    counted supersedes the version where it counts."""
    assert _served(await _get(_store(history), label, served_by, at)) == expected


async def test_a_delete_under_both_names_deletes_the_key(served_by: Any) -> None:
    """The moved key deleted under the shadow, where it stood, is deleted at a past time
    after that delete. Fails when a delete under one name gives the key to the other's
    older version."""
    deleted = (*MOVED, _row(SHADOW, V4, "B", label=LABELLED, deleted=True))
    answer = await _get(_store(deleted), READER, served_by, V5)
    assert not answer.found and answer.decision.last_delete is not None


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
        world=None,
        scope=WHOLE_NAMESPACE,
        label=label,
        since_s=0,
        margin_s=0,
        today=past_time_search.HeadsToday(0, None),
    )
    rows = await ch.query_all(as_of.sql, as_of.params)
    assert [(*store._key_id(r), r["head_version"], r["head_sha"]) for r in rows] == [
        (*KEY_ID, version, sha * 64)
    ]


# The reader's labelled version in the shadow over the shared version, then the shadow's
# version written again in a set the reader does not read.
REWRITTEN_UNREAD = (
    SHARED,
    _row(SHADOW, V2, "B", label=LABELLED),
    _row(SHADOW, V4, "C", label=OTHER),
)


async def test_a_search_ranks_no_version_of_a_name_whose_head_the_reader_may_not_read(
    served_by: Any,
) -> None:
    """The reader may not read the shadow's head today, so a read by key at V3 leaves the
    shadow out, as a read with no time field does, and serves the shared version; the set a
    search ranks holds the shared version too. Fails when the set picks the shadow's
    version at the bound, whose content the read of the ranked keys does not serve, so the
    key is lost to the search."""
    assert _served(await _get(_store(REWRITTEN_UNREAD), READER, served_by, V3)) == (
        V1,
        "current",
        None,
    )
    ch = served_by(_store(REWRITTEN_UNREAD), READER)
    as_of = past_time_search.as_of_set(
        past_time_search.SearchSet(
            query=ScopeQuery(ORG, NS, "*", "*", "*"), served=SERVED, excluded_types=()
        ),
        V3 + 1,
        world=None,
        scope=WHOLE_NAMESPACE,
        label=READER,
        since_s=0,
        margin_s=0,
        today=past_time_search.HeadsToday(0, None),
    )
    rows = await ch.query_all(as_of.sql, as_of.params)
    assert [(*store._key_id(r), r["head_version"], r["head_sha"]) for r in rows] == [
        (*KEY_ID, V1, "a" * 64)
    ]


async def _listed(ch: _Local, label: LabelScope, served_by: Any, at: int) -> past_time.PastPage:
    """The page `memory.list` at `at` answers, of the keys it serves."""
    served_by(ch, label)
    return await past_time.read_scope(
        ScopeQuery(ORG, NS, "*", "*", "*", head=HeadFilters(served=SERVED)),
        _at(at),
        after=None,
        limit=10,
        stated_dates_only=False,
        served=SERVED,
        lists=lambda answer: answer.found,
    )


async def test_a_list_at_a_past_time_dates_a_key_as_a_read_by_key(served_by: Any) -> None:
    """A list at V4 lists the shared version the holder is served again after deleting its
    kept version, `current` since and superseded by none, as a read by key at V4 answers.
    Fails when the list dates the shared version superseded by the kept version, which
    counted before the bound and whose delete left the shared version standing again."""
    page = await _listed(_store(KEPT_GONE), HOLDER, served_by, V4)
    assert page.listed == (KEY_ID,)
    assert _served(page.answers[KEY_ID]) == (V1, "current", None)


async def test_a_list_at_a_past_time_cuts_a_key_as_a_read_by_key(served_by: Any) -> None:
    """A list at the bound of `test_a_full_name_with_no_version_at_the_bound_cuts_the_key`
    lists no version of the key and counts it as cut. Fails when the list serves the
    shared version as if the kept name held no version."""
    newest, kept = _full_kept_page()
    page = await _listed(_store((SHARED, *kept)), HOLDER, served_by, newest)
    assert page.listed == ()
    assert "cut" in page.answers[KEY_ID].gaps, page.answers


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
    [
        (KEPT_GONE, HOLDER),
        (SHARED_GONE, HOLDER),
        (MOVED, READER),
        (RETIRED_KEPT_GONE, HOLDER),
    ],
    ids=["own_kept_deleted", "shared_deleted_kept_lives", "moved", "retired_kept_deleted"],
)
async def test_under_the_postgres_authority_a_key_answers_as_on_clickhouse(
    history: tuple[str, ...], label: LabelScope, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the heads are the authority's, each name's apart
    (`pg_memory.key_heads_by_name`), and the bounds, with each name's turns, are read from
    the history as on ClickHouse alone. With the authority holding the heads ClickHouse
    holds, the bounds, the heads and the answer at a past time are those of a read on
    ClickHouse alone. Fails when the bounds statement the authority's read sends judges
    which delete ended the key otherwise than the one that reads ClickHouse's heads."""
    ch = served_by(_store(history), label)
    ids = [KEY_ID]
    alone = await store.bounds_and_heads(ORG, NS, ids, V4 + 1, scope=WHOLE_NAMESPACE, ch=ch)
    expected = await _get(ch, label, served_by, V4)
    held = await ch.query_all("SELECT * FROM loom.memory FINAL")

    async def authority(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        assert (org, list(keys)) == (ORG, ids)
        return {(str(r["namespace"]), KEY_ID): r for r in held}

    async def kept_heads(
        org: str, shadow: str, keys: Any, kept_sets: Any, **_: Any
    ) -> list[dict[str, Any]]:
        # The shadow's heads under a kept set the reader does not read, none owing a revision.
        return [
            {**r, "undelivered": []}
            for r in held
            if r["namespace"] == shadow and int(r["label_set_id"] or 0) in kept_sets
        ]

    async def versions(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        # Every head at the keys, read last: none written since the kept heads were read.
        return [r for r in held if r["memory_key"] in keys]

    async def held_everything(org: str, keys: Any) -> dict[Any, Any]:
        # The journal lost no version: each row key lacks one only through a drop.
        return {key: store.pg_memory.Held(2**64 - 1, frozenset()) for key in keys}

    monkeypatch.setattr(store, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(store.pg_memory, "key_heads_by_name", authority)
    monkeypatch.setattr(store.pg_memory, "heads_with_undelivered", kept_heads)
    monkeypatch.setattr(store.pg_memory, "head_versions_at_keys", versions)
    monkeypatch.setattr(store.pg_memory, "held_revisions", held_everything)
    bounds, heads, _ = await store.bounds_and_heads(
        ORG, NS, ids, V4 + 1, scope=WHOLE_NAMESPACE, ch=ch
    )
    assert (bounds, heads) == alone[:2]
    assert any(b.turns for b in bounds[KEY_ID].values())
    # The read waits for the projection apart (`_admit`), as a request that has waited.
    read = await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(V4), admitted=True)
    assert read.answers[KEY] == expected


# A delete of the shared version while the shadow holds nothing, then a labelled write of
# the key: the delete ended the key, and the labelled write began it again.
DELETED_THEN_LABELLED = (
    SHARED,
    _row(NS, V2, "A", deleted=True),
    _row(SHADOW, V3, "B", label=LABELLED),
)
# A move, then a revision of the moved version: the tombstone left the key standing.
MOVED_REVISED = (*MOVED, _row(SHADOW, V4, "C", label=LABELLED))
# The holder deletes their kept version, then keeps it again, with the same text or a new
# one: the key stood under the shared version between.
KEPT_AGAIN = (*KEPT_GONE, _row(SHADOW, V4, "B", label=KEPT))
KEPT_ANEW = (*KEPT_GONE, _row(SHADOW, V4, "C", label=KEPT))


@pytest.mark.parametrize(
    ("history", "label", "at", "expected"),
    [
        (DELETED_THEN_LABELLED, READER, V1, (V1, "deleted", version_time(V2))),
        (KEPT_AGAIN, HOLDER, V2, (V2, "current", version_time(V3))),
        (KEPT_ANEW, HOLDER, V2, (V2, "changed", version_time(V3))),
    ],
    ids=["deleted_then_labelled", "kept_again", "kept_anew"],
)
async def test_since_reads_a_delete_by_whether_the_other_name_stood_when_it_was_stamped(
    history: tuple[str, ...], label: LabelScope, at: int, expected: tuple[Any, ...], served_by: Any
) -> None:
    """A delete ended the key when the other name held no version the request may read at
    its stamp, where a read with no time field then found no version. Fails when a delete
    is judged by the other name's version now: a delete before a labelled write would read
    as no delete, and a holder's delete of a kept version kept again would read as one."""
    assert _served(await _get(_store(history), label, served_by, at)) == expected


# The moved key written again in the namespace after its tombstone, a new life of the
# key, then the moved version deleted: the delete left the key to the new life's version.
LIVED_AGAIN = (
    *MOVED,
    _row(NS, V4, "C", born=True),
    _row(SHADOW, V5, "B", label=LABELLED, deleted=True),
)
# The moved version deleted while the namespace held only the tombstone of the move.
MOVED_GONE = (*MOVED, _row(SHADOW, V4, "B", label=LABELLED, deleted=True))


@pytest.mark.parametrize(
    ("history", "at", "expected"),
    [
        (LIVED_AGAIN, V3, (V2, "changed", version_time(V4))),
        (MOVED_GONE, V3, (V2, "deleted", version_time(V4))),
        (DELETED_THEN_LABELLED, V1, (V1, "deleted", version_time(V2))),
    ],
    ids=["lived_again", "moved_gone", "deleted_then_labelled"],
)
async def test_a_search_leaves_out_a_key_as_a_read_by_key_reads_it_deleted_since(
    history: tuple[str, ...], at: int, expected: tuple[Any, ...], served_by: Any
) -> None:
    """The set a search at a past time ranks holds the key at the version a read by key
    serves, and leaves it out where that read says the version was deleted since, by a
    delete above the bound that ended the key. Fails when the set judges a delete above
    the bound by another name's versions than a read by key does: those of the lives begun
    by the bound alone, so a delete stamped beside a later life ends the key, or each
    name's versions above the bound alone, so a delete beside a tombstone at the bound, or
    beside no version, leaves it."""
    assert _served(await _get(_store(history), READER, served_by, at)) == expected
    ch = served_by(_store(history), READER)
    as_of = past_time_search.as_of_set(
        past_time_search.SearchSet(
            query=ScopeQuery(ORG, NS, "*", "*", "*"), served=SERVED, excluded_types=()
        ),
        at + 1,
        world=None,
        scope=WHOLE_NAMESPACE,
        label=READER,
        since_s=0,
        margin_s=0,
        today=past_time_search.HeadsToday(0, None),
    )
    rows = await ch.query_all(as_of.sql, as_of.params)
    sha = {V1: "a", V2: "b"}[expected[0]] * 64
    listed = [(*KEY_ID, expected[0], sha)] if expected[1] != "deleted" else []
    assert [(*store._key_id(r), r["head_version"], r["head_sha"]) for r in rows] == listed


@pytest.mark.parametrize(
    ("history", "label", "since", "expected"),
    [
        (MOVED_REVISED, READER, V1, [("revised", V1, V4, bound_time(V4))]),
        (KEPT_AGAIN, HOLDER, V2, [("revised", V2, V4, bound_time(V4))]),
        (KEPT_ANEW, HOLDER, V1, [("revised", V1, V4, bound_time(V4))]),
        (DELETED_THEN_LABELLED, READER, V1, [("restored", V1, V3, bound_time(V3))]),
    ],
    ids=["moved_revised", "kept_again", "kept_anew", "deleted_then_labelled"],
)
async def test_the_change_feed_restores_a_key_only_after_a_delete_that_ended_it(
    history: tuple[str, ...],
    label: LabelScope,
    since: int,
    expected: list[tuple[Any, ...]],
    served_by: Any,
) -> None:
    """A change is `restored` only past a delete stamped while the other name held no
    version the request may read. Fails when a delete is judged by the versions at the two
    bounds: the tombstone of a move, or a holder's delete of a kept version kept again,
    would make a revision read as a restore."""
    ch = served_by(_store(history), label)
    assert await _changed(ch, since, V5) == expected


def _refusal(value: str) -> str:
    """The identity refusal a delete of `value` under `IDENTITY` in `NS` records."""
    rows = ", ".join(
        f"('{ORG}', '{NS}', 'a', '-', '-', 'identity', '{NS}', 'sa:writer', 'derived',"
        f" '{kind}', {units}, '{digest}')"
        for kind, units, digest in refusals.fingerprint(read_memory_value(value))
    )
    return (
        "INSERT INTO loom.memory_refusals (org, namespace, agent, user_id, session_id,"
        f" scope_kind, scope_value, actor, source_class, kind, units, digest) VALUES {rows}"
    )


@pytest.mark.parametrize(
    ("history", "label"),
    [(SHARED_GONE, HOLDER), (DELETED_THEN_LABELLED, READER)],
    ids=["shared_deleted_kept_lives", "deleted_then_labelled"],
)
async def test_a_version_its_own_names_delete_retains_is_probed_for_erasures_alone(
    history: tuple[str, ...], label: LabelScope, served_by: Any
) -> None:
    """The shared version, deleted by a delete that refused its text, is served at a past
    time before that delete: retained history of its own name's delete is withheld only by
    an erasure's refusal, whatever the other name held. Fails when the probe is chosen by
    whether a delete of the key lies above the version, so a delete that left the key
    standing under the other name probes the version it removed with its own refusal."""
    answer = await _get(_store(history, _refusal("A")), label, served_by, V1)
    assert answer.serves_value and answer.row is not None and answer.row.version == V1, answer


# A write of the shared version stored as the duplicate of another key, which no read
# serves, above the holder's live kept version.
SHARED_RETIRED = (SHARED, KEPT_LIVE, _row(NS, V3, "A", status="duplicate"))


async def test_a_name_whose_version_is_not_served_leaves_the_key_to_the_other(
    served_by: Any,
) -> None:
    """A read with no time field serves a version that is live and served before any other
    (`reads.WILDCARD_KEY_ORDER`), so the holder is served the kept version under a shared
    one stored as a duplicate; a read at a past time serves it too, and the change feed
    compares it. Fails when a name stands while its newest version is not a delete, so the
    unserved shared version decides."""
    assert _served(await _get(_store(SHARED_RETIRED), HOLDER, served_by, V4)) == (
        V2,
        "current",
        None,
    )
    ch = served_by(_store(SHARED_RETIRED), HOLDER)
    assert await _changed(ch, V1, V4) == [("revised", V1, V2, bound_time(V2))]


async def test_a_delete_leaves_the_key_to_a_readable_version_of_the_other_name_unserved(
    served_by: Any,
) -> None:
    """The holder deletes their kept version above a shared version stored as a duplicate,
    which a read with no time field then serves (with `duplicate_of`): at a past time after
    the delete the holder is served the duplicate, the kept version read before it reads
    as changed, not deleted, and the change feed lists the key retired at the delete,
    which made the duplicate stand, though it was written before it. Fails when a delete
    ranks with a readable version stored unserved, so the newer delete decides the key,
    when a delete ends the key beside a readable version of the other name that is not
    served, or when the change is dated by the duplicate's own version, before `since`
    for a window that begins between the two."""
    assert _served(await _get(_store(RETIRED_KEPT_GONE), HOLDER, served_by, V4)) == (
        V3,
        "current",
        None,
    )
    assert _served(await _get(_store(RETIRED_KEPT_GONE), HOLDER, served_by, V2)) == (
        V2,
        "changed",
        version_time(V4),
    )
    for since in (V2, V3):
        ch = served_by(_store(RETIRED_KEPT_GONE), HOLDER)
        assert await _changed(ch, since, V5) == [("retired", V2, V3, bound_time(V4))]


# The reader of set 25 reads the shadow's version over the shared delete, then the shadow's
# delete of it, which ends the key for the reader, then a version of a set it does not
# read, which leaves the shared delete standing in place of the shadow's, then a version it
# reads again.
HIDDEN_AFTER_DELETE = (
    SHARED,
    _row(NS, V2, "A", deleted=True),
    _row(SHADOW, V3, "C", label=OTHER),
    _row(SHADOW, V3 + HALF_HOUR, "C", label=OTHER, deleted=True),
    _row(SHADOW, V4, "D", label=LABELLED),
    _row(SHADOW, V5, "E", label=OTHER),
)


@pytest.mark.parametrize(
    ("until", "after"),
    [(V3 + HALF_HOUR + HALF_HOUR // 2, V3 + HALF_HOUR), (V4, V2), (V4 + HALF_HOUR, V2)],
    ids=["before_the_hidden_version", "at_the_hidden_version", "after_the_hidden_version"],
)
async def test_a_hidden_version_after_a_delete_of_its_name_dates_no_change(
    until: int, after: int, served_by: Any
) -> None:
    """The key the reader of set 25 read at V3 is deleted for it from the shadow's delete on,
    whatever `until` the change feed reads past it: the version it may not read swaps one
    delete for another and changes nothing the reader reads. Fails when a version the
    reader may not read dates the turn wherever it ends the version below it, so the
    change is dated at V4 once `until` passes it."""
    ch = served_by(_store(HIDDEN_AFTER_DELETE), STRANGER)
    assert await _changed(ch, V3, until) == [("deleted", V3, after, bound_time(V3 + HALF_HOUR))]


# The holder's kept version, then a judged retirement of it stamped before V3 that takes
# effect at V4: the shared version stands again from V4 on.
RETIRED_LATER = (
    SHARED,
    KEPT_LIVE,
    _row(
        SHADOW,
        V2 + HALF_HOUR,
        "B",
        label=KEPT,
        status="superseded",
        invalid_s=V4 // 1_000_000_000,
    ),
)


async def test_a_judged_retirement_dates_a_turn_from_when_it_counts(served_by: Any) -> None:
    """The retirement counts from its `invalid_at`, inside the window from V3: the change back
    to the shared version is dated at V4, and the kept version read at V3+1 is superseded
    then. Fails when the replay places the retirement at its stamp, before the window, so
    the change is dated at `since`, or when the next version above the bound is chosen by
    stamp, so the retirement supersedes nothing."""
    assert _served(await _get(_store(RETIRED_LATER), HOLDER, served_by, V3)) == (
        V2,
        "changed",
        version_time(V4),
    )
    ch = served_by(_store(RETIRED_LATER), HOLDER)
    assert await _changed(ch, V3, V5) == [("revised", V2, V1, bound_time(V4))]


# The same retirement under a shared version written at V3, which ranks with the kept
# version and stands as the newer from V3, before the retirement counts.
RETIRED_UNDER_NEWER = (*RETIRED_LATER, _row(NS, V3, "C"))


async def test_a_version_superseded_before_its_retirement_counts_is_superseded_then(
    served_by: Any,
) -> None:
    """The kept version read after its retirement's stamp and before it counts is
    superseded at V3, where the shared version stands as the newer, and the change feed
    from that bound dates the change at V3 too. Fails when `superseded_at` takes the time
    the retirement counts from whenever the versions read hold it, V4, which the change
    feed contradicts."""
    at = V2 + HALF_HOUR
    assert _served(await _get(_store(RETIRED_UNDER_NEWER), HOLDER, served_by, at)) == (
        V2,
        "changed",
        version_time(V3),
    )
    ch = served_by(_store(RETIRED_UNDER_NEWER), HOLDER)
    assert await _changed(ch, at, V5) == [("revised", V2, V3, bound_time(V3))]


# A namespace's version and a judged retirement of it stamped before V2 that takes effect
# at V3, read by a reader of the namespace alone.
RETIRED_ALONE = (
    SHARED,
    _row(NS, V1 + HALF_HOUR, "A", status="superseded", invalid_s=V3 // 1_000_000_000),
)


async def test_a_judged_retirement_under_one_name_supersedes_from_when_it_counts(
    served_by: Any,
) -> None:
    """A reader of no shadow is served the version at V2+1, superseded at V3, where its
    retirement counts, and the change feed from V2 dates the retirement at V3 too. Fails
    when `superseded_at` is the retirement's stamp, a version above the one it retired."""
    assert _served(await _get(_store(RETIRED_ALONE), PLAIN, served_by, V2)) == (
        V1,
        "changed",
        version_time(V3),
    )
    ch = served_by(_store(RETIRED_ALONE), PLAIN)
    assert await _changed(ch, V2, V4) == [("retired", V1, V1 + HALF_HOUR, bound_time(V3))]


@pytest.mark.parametrize("label", [PLAIN, HOLDER], ids=["one name", "two names"])
@pytest.mark.parametrize("read", ["version", "record time"])
async def test_a_judged_retirement_supersedes_a_version_read_at_it_from_when_it_counts(
    label: LabelScope, read: str, served_by: Any
) -> None:
    """The version read by its own version, or at a record time in its microsecond, is
    superseded at V3, where its retirement counts, under one name as under two. Fails
    when the bounds statement of one name takes the first version stamped above the bound
    by its stamp: the versions read stop at the version, so `superseded_at` is the
    retirement's stamp, the microsecond after it."""
    ch = _store(RETIRED_ALONE)
    if read == "version":
        answer = await _get_version(ch, label, served_by, V1)
    else:
        answer = await _get(ch, label, served_by, V1)
    assert _served(answer) == (V1, "changed", version_time(V3))


# The same retirement beside a shared version stored as a duplicate at V3: from V4 the two
# names' versions rank alike, and the duplicate stands as the newer by its stamp.
RETIRED_TIE = (*RETIRED_LATER, _row(NS, V3, "A", status="duplicate"))


async def test_a_judged_retirement_that_ranks_with_the_other_name_yields_to_the_newer_stamp(
    served_by: Any,
) -> None:
    """The kept version stands at V3+1 over the duplicate and is superseded at V4, where its
    retirement ranks with the duplicate stamped at V3, which is newer; the change from V3
    is dated at V4 too. Fails when the replay compares the retirement by the time it counts
    from rather than its stamp, so the shadow's version is still picked and the change is dated at
    `since`."""
    assert _served(await _get(_store(RETIRED_TIE), HOLDER, served_by, V3)) == (
        V2,
        "changed",
        version_time(V4),
    )
    assert _served(await _get(_store(RETIRED_TIE), HOLDER, served_by, V5)) == (
        V3,
        "current",
        None,
    )
    ch = served_by(_store(RETIRED_TIE), HOLDER)
    assert await _changed(ch, V3, V5) == [("retired", V2, V3, bound_time(V4))]


# The holder's kept version stored as a duplicate, judged and retired later, at V4, and a
# shared version stored as a duplicate at V2 between: the retirement is stamped one above
# the version it retires (`lifecycle.supersede_duplicates`), below the shared one, which
# ranks with it and stays the newer.
RETIRED_BELOW = (
    _row(SHADOW, V1 + HALF_HOUR, "B", label=KEPT, status="duplicate"),
    _row(
        SHADOW,
        V1 + HALF_HOUR + 1,
        "B",
        label=KEPT,
        status="superseded",
        invalid_s=V4 // 1_000_000_000,
    ),
    _row(NS, V2, "A", status="duplicate"),
)


async def test_a_retirement_stamped_below_a_version_that_ranks_with_it_supersedes_nothing(
    served_by: Any,
) -> None:
    """The shared duplicate stands at V3+1 and still stands after the kept version's
    retirement counts, at V4: it is current and superseded by none. Fails when a version
    of the other name that ranks with the head is taken as newer whenever it counts after
    the bound, so `superseded_at` is V4 while `since` says current."""
    assert _served(await _get(_store(RETIRED_BELOW), HOLDER, served_by, V3)) == (
        V2,
        "current",
        None,
    )


@pytest.mark.parametrize(
    ("history", "since", "entry"),
    [
        (RACED, "changed", ("retired", V2, V1, bound_time(V3))),
        (RACED_GONE, "deleted", ("deleted", V2, V4 + HALF_HOUR, bound_time(V4 + HALF_HOUR))),
    ],
    ids=["turn", "delete"],
)
async def test_a_retirement_that_a_newer_version_of_its_name_overtook_moves_nothing(
    history: tuple[str, ...], since: str, entry: tuple[Any, ...], served_by: Any
) -> None:
    """The kept version read at V2+30min+1 is superseded at V3, where its delete leaves the
    shared duplicate standing; the change feed from that bound dates the change at V3 too,
    and the shared duplicate's delete ends the key, as the kept name's newest version is
    a delete. Fails when the replays place the retirement as the kept name's version from
    V4 on, by the time it counts rather than its stamp: the kept version is picked again
    there, so the change is dated at `since` and the delete ends the shared name's alone."""
    at = V2 + HALF_HOUR
    assert _served(await _get(_store(history), HOLDER, served_by, at)) == (
        V2,
        since,
        version_time(V3),
    )
    ch = served_by(_store(history), HOLDER)
    assert await _changed(ch, at, V5) == [entry]


# The holder's kept version over the shared version, the retirement and the delete that
# overtook it as in `RACED`, and a delete of the shared version after the retirement counts.
RACED_SHARED = (
    SHARED,
    KEPT_LIVE,
    _row(SHADOW, V2 + 1, "B", label=KEPT, status="superseded", invalid_s=V4 // 1_000_000_000),
    _row(SHADOW, V3, "B", label=KEPT, deleted=True),
    _row(NS, V4 + HALF_HOUR, "A", deleted=True),
)


async def test_a_search_reads_a_retirement_overtaken_by_the_bound_as_a_read_by_key_does(
    served_by: Any,
) -> None:
    """At V3+30min+1 the kept name's newest version is its delete, which counts at the
    bound, and the retirement stamped below it, which counts after the bound, never stands:
    the shared delete at V4+30min ends the key, so a read by key says the shared version
    was deleted since and the search's set leaves the key out. Fails when the set's
    replay, which gathers only the rows that count after the bound, does not compare the
    retirement with the kept name's version at the bound and places it as that name's
    version from V4 on: the shared delete then ends its own name's alone and the set holds
    the key."""
    at = V3 + HALF_HOUR
    assert _served(await _get(_store(RACED_SHARED), HOLDER, served_by, at)) == (
        V1,
        "deleted",
        version_time(V4 + HALF_HOUR),
    )
    ch = served_by(_store(RACED_SHARED), HOLDER)
    as_of = past_time_search.as_of_set(
        past_time_search.SearchSet(
            query=ScopeQuery(ORG, NS, "*", "*", "*"), served=SERVED, excluded_types=()
        ),
        at + 1,
        world=None,
        scope=WHOLE_NAMESPACE,
        label=HOLDER,
        since_s=0,
        margin_s=0,
        today=past_time_search.HeadsToday(0, None),
    )
    assert await ch.query_all(as_of.sql, as_of.params) == []


# The same two retirements, both in the holder's kept set, as a second judgment of the
# kept version writes them: the second, stamped above the first, counts first, at V3.
KEPT_RETIRED_TWICE = (
    _row(NS, V1, "A", status="duplicate"),
    KEPT_LIVE,
    _row(SHADOW, V2 + 1, "B", label=KEPT, status="superseded", invalid_s=V4 // 1_000_000_000),
    _row(SHADOW, V2 + 2, "B", label=KEPT, status="superseded", invalid_s=V3 // 1_000_000_000),
)


async def test_a_retirement_overtaken_by_a_newer_one_of_its_set_supersedes_nothing(
    served_by: Any,
) -> None:
    """At V3+30min+1 the holder reads the second retirement, current and superseded by
    none: the first, stamped below it, never becomes the kept name's version. Fails when
    the replay does not compare the two retirements and places the first as that name's
    version from V4 on, so `superseded_at` is V4 while `since` says current."""
    answer = await _get(_store(KEPT_RETIRED_TWICE), HOLDER, served_by, V3 + HALF_HOUR)
    assert _served(answer) == (V2 + 2, "current", None)


async def test_a_name_whose_full_page_holds_the_newest_versions_leaves_the_other_read(
    served_by: Any,
) -> None:
    """The holder's kept versions fill a key's page of versions above the shared one, the
    newest of them a delete. Each name's newest versions are read, so the shared version
    stands and is served. Fails when the page is a key's newest versions under both names:
    the other name's are cut, and the kept delete decides the key."""
    step = 1_000_000_000
    kept = tuple(
        _row(SHADOW, V2 + i * step, "B", label=KEPT, deleted=i == store.VERSIONS_PER_KEY - 1)
        for i in range(store.VERSIONS_PER_KEY)
    )
    newest = V2 + store.VERSIONS_PER_KEY * step
    answer = await _get(_store((SHARED, *kept)), HOLDER, served_by, newest)
    assert _served(answer) == (V1, "current", None)
    assert "cut" not in answer.gaps


async def _unmerged(served_by: Any, shared: str) -> _Local:
    """`shared` and two rows of the kept version at one version, one live and one deleted,
    as the mirror holds them before a merge, where the deleted row is the one an order on
    the state (`store.past_time._state`) takes first."""
    for value in "BCDEFGHIJKLMNOPQRSTUVWXYZ":
        # Inserted apart, so the two rows lie in two parts that no merge has reduced.
        deleted = _row(SHADOW, V2, value, label=KEPT, deleted=True)
        apart = f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {deleted}"
        ch: _Local = served_by(_store((shared, _row(SHADOW, V2, value, label=KEPT)), apart), HOLDER)
        rows = await ch.query_all(
            "SELECT tombstoned_at IS NULL AS live, cityHash64(toString(status),"
            " isNull(tombstoned_at), ifNull(toUnixTimestamp(tombstoned_at), 0),"
            " content_sha256) AS state FROM loom.memory_versions"
            f" WHERE namespace = '{SHADOW}' ORDER BY live"
        )
        if int(rows[0]["state"]) > int(rows[1]["state"]):
            return ch
    raise AssertionError("no value orders the deleted row first")


async def test_a_list_flags_a_key_whose_pick_depends_on_unmerged_rows(served_by: Any) -> None:
    """Two rows of the kept version share a version, one live and one deleted, as the
    mirror holds them before a merge. Which name stands then depends on which row the
    list's reduction, which reads without `FINAL`, takes, so the key is flagged for the
    statements that read with it. Fails when only the head inside the name taken is
    compared, which a deleted row taken first leaves to the shared version, unflagged."""
    ch = await _unmerged(served_by, SHARED)
    sql, params = store.scope_reduction(
        ScopeQuery(ORG, NS, "*", "*", "*"),
        V3,
        scope=WHOLE_NAMESPACE,
        label=HOLDER,
        after=None,
        limit=10,
        since_s=0,
        margin_s=0,
        world=None,
    )
    assert [bool(int(r["head_differs"])) for r in await ch.query_all(sql, params)] == [True]


@pytest.mark.parametrize("value", "BCDEFGH")
async def test_a_search_keeps_a_key_whose_pick_depends_on_unmerged_rows(
    value: str, served_by: Any
) -> None:
    """Two rows of the kept version share a version, one active and one stored as a
    duplicate, beside a shared version of a type the search leaves out. Where the search's
    set, which reads without `FINAL`, takes the duplicate row, the shared version stands
    and fails the test, while the active row the mirror may keep passes it; so the key
    stays in the set for the legs that read with `FINAL`, whichever row is taken. Which is
    taken turns on the rows' state hash, so the values cover both. Fails, for a value whose
    duplicate row is taken, when only the head inside the name taken is compared, which
    leaves the key out."""
    duplicate = _row(SHADOW, V2, value, label=KEPT, status="duplicate")
    apart = f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {duplicate}"
    shared = _row(NS, V1, "A", memory_type="episodic")
    ch = served_by(_store((shared, _row(SHADOW, V2, value, label=KEPT)), apart), HOLDER)
    as_of = past_time_search.as_of_set(
        past_time_search.SearchSet(
            query=ScopeQuery(ORG, NS, "*", "*", "*"), served=SERVED, excluded_types=("episodic",)
        ),
        V3,
        world=None,
        scope=WHOLE_NAMESPACE,
        label=HOLDER,
        since_s=0,
        margin_s=0,
        today=past_time_search.HeadsToday(0, None),
    )
    assert [store._key_id(r) for r in await ch.query_all(as_of.sql, as_of.params)] == [KEY_ID]


async def test_a_reader_of_no_shadow_sends_no_turns(served_by: Any) -> None:
    """A read by key, a search and a change read whose request reads no set of the shadow
    judge one name, whose every delete ends the key, so their statements gather no turns:
    the statements they sent before names were judged apart. Fails when every read pays
    for the turns of two names."""
    search = past_time_search.SearchSet(
        query=ScopeQuery(ORG, NS, "*", "*", "*"), served=SERVED, excluded_types=()
    )
    for label, sent in ((PLAIN, False), (READER, True)):
        ch = _store(MOVED)
        await _get(ch, label, served_by, V4)
        await _changed(ch, V1, V4)
        as_of = past_time_search.as_of_set(
            search,
            V4,
            world=None,
            scope=WHOLE_NAMESPACE,
            label=label,
            since_s=0,
            margin_s=0,
            today=past_time_search.HeadsToday(0, None),
        )
        statements = [*ch.sent, as_of.sql]
        assert [any("turns_every" in sql for sql in statements)] == [sent]


# The moved key written back to the namespace: the tombstone of the move ended the key for a
# reader who does not read the moved version, and the write back restores it.
MOVED_BACK = (*MOVED, _row(NS, V4, "C"))


def _view(answer: Any) -> tuple[Any, ...]:
    """What an answer says of the key: its verdict, the version served, `since`,
    `superseded_at`, the delete that decided it, and whether the key answers as one that
    never existed."""
    row, deleted = answer.row, answer.decision.last_delete
    return (
        answer.verdict,
        None if row is None else row.version,
        answer.since,
        answer.superseded_at,
        None if deleted is None else deleted.version,
        answer.dropped,
    )


@pytest.mark.parametrize(
    ("history", "at", "expected"),
    [
        (MOVED, V1, (V1, "deleted", version_time(V3))),
        (MOVED, V2, (V1, "deleted", version_time(V3))),
        (MOVED, V4, None),
        (MOVED_BACK, V2, (V1, "deleted", version_time(V3))),
        (MOVED_BACK, V5, (V4, "current", None)),
    ],
    ids=["moved_before", "moved_between", "moved", "moved_back_between", "moved_back"],
)
async def test_a_reader_of_another_set_reads_the_key_as_a_reader_of_no_shadow(
    history: tuple[str, ...], at: int, expected: tuple[Any, ...] | None, served_by: Any
) -> None:
    """A reader of the shadow who does not read the moved version's set reads the key as a
    reader of no shadow does: a version the request may not read neither stands nor keeps
    the tombstone of the move from ending the key. Fails when which name stands, or
    whether a delete ended the key, is judged with versions the request may not read: the
    answer then turns on the hidden version, `changed` where `deleted` is due, or no key at
    all where the delete is due."""
    stranger = await _get(_store(history), STRANGER, served_by, at)
    plain = await _get(_store(history), PLAIN, served_by, at)
    assert _view(stranger) == _view(plain)
    if expected is None:
        assert not stranger.found and stranger.decision.last_delete is not None
    else:
        assert _served(stranger) == expected


@pytest.mark.parametrize(
    ("history", "since", "expected"),
    [
        (MOVED, V1, [("deleted", V1, V3, bound_time(V3))]),
        (MOVED_BACK, V1, [("restored", V1, V4, bound_time(V4))]),
        (MOVED_BACK, V3, [("restored", V3, V4, bound_time(V4))]),
    ],
    ids=["moved", "moved_back", "moved_back_after_tombstone"],
)
async def test_a_reader_of_another_set_reads_the_change_feed_of_a_reader_of_no_shadow(
    history: tuple[str, ...], since: int, expected: list[tuple[Any, ...]], served_by: Any
) -> None:
    """The change feed of a reader of the shadow who does not read the moved version's set
    holds the entries and counts a reader of no shadow reads, the tombstone of the move as
    the key's delete and the write back as its restore. Fails when the versions the
    request may not read decide which name stands at a bound or whether a delete ended the
    key: the delete drops out, and the restore reads as a revision."""
    stranger = await _changed(served_by(_store(history), STRANGER), since, V5)
    assert stranger == await _changed(served_by(_store(history), PLAIN), since, V5)
    assert stranger == expected


# The holder's kept version under a revision of the shared one, which a dedup pass then
# stores again as a duplicate, which no read serves: the kept version stands again from
# that version on, with no delete.
REEMITTED = (
    SHARED,
    KEPT_LIVE,
    _row(NS, V3, "C"),
    _row(NS, V4, "C", status="duplicate"),
)


async def test_a_change_back_to_the_other_name_is_dated_by_the_version_that_ended_the_newer(
    served_by: Any,
) -> None:
    """The holder was served the shared revision at `since` and the kept version at
    `until`, from the duplicate stored over the revision on: the change took effect then,
    after `since`. Fails when the change is dated by a delete of the revision's name, of
    which there is none: it is then dated by the kept version, before `since`."""
    ch = served_by(_store(REEMITTED), HOLDER)
    assert await _changed(ch, V3, V5) == [("revised", V3, V2, bound_time(V4))]


def _full_kept_page() -> tuple[int, tuple[str, ...]]:
    """The holder's kept versions that fill a key's page of versions, each a judged
    retirement that takes effect an hour after the newest of them, with that newest."""
    step = 1_000_000_000
    newest = V2 + (store.VERSIONS_PER_KEY - 1) * step
    later = newest // 1_000_000_000 + 3600
    kept = tuple(
        _row(SHADOW, V2 + i * step, "B", label=KEPT, invalid_s=later)
        for i in range(store.VERSIONS_PER_KEY)
    )
    return newest, kept


async def test_a_full_name_with_no_version_at_the_bound_cuts_the_key(served_by: Any) -> None:
    """The holder's kept versions fill a key's page of versions, each a judged retirement
    that took effect after the bound, above the shared version. The page counts none of
    them, so which name stands depends on the kept versions below the page: the answer is
    cut. Fails when the shared version is served as if the kept name held no version."""
    newest, kept = _full_kept_page()
    answer = await _get(_store((SHARED, *kept)), HOLDER, served_by, newest)
    assert not answer.serves_value and "cut" in answer.gaps, answer


# -- what a run was served -------------------------------------------------------------


async def _reliance(
    ch: _Local, label: LabelScope, served_by: Any, *seen: tuple[int, str]
) -> run_as_served.Content:
    """What `run.reliance` answers of a run served `KEY` at each (version, value) of
    `seen`."""
    served_by(ch, label)
    receipts = [(value[0].lower() * 64, version, False) for version, value in seen]
    items = reliance([Served(NS, MEMORY, KEY, receipts, START)], [], NS)
    return await run_as_served.read_content(
        ORG, NS, items, runs_store.run_label("r1", (START, NOW)), None, started_s=0
    )


async def _revisions(
    ch: _Local, label: LabelScope, served_by: Any, *seen: tuple[int, str]
) -> list[tuple[int, str | None, datetime | None]]:
    """Each revision's version, `since` and `superseded_at` in what `run.reliance`
    answers of a run served `KEY` at each (version, value) of `seen`."""
    content = await _reliance(ch, label, served_by, *seen)
    out = []
    for revision in content.revisions[(MEMORY, KEY)]:
        assert revision.served is not None, revision
        out.append(
            (int(revision.served.version), revision.served.since, revision.served.superseded_at)
        )
    return out


def _aware(at: datetime | None) -> datetime | None:
    return None if at is None else at.replace(tzinfo=UTC)


@pytest.mark.parametrize(
    ("history", "label", "seen", "superseded"),
    [
        # The holder's kept version, its delete at V3, and a shared revision at V5.
        (
            (*KEPT_GONE, _row(NS, V5, "C")),
            HOLDER,
            ((V2, "B"), (V5, "C")),
            version_time(V3),
        ),
        # The holder's kept version beside a shared duplicate at V3, which never stands
        # over it, and a shared revision at V5, which stands as the newer.
        (
            (*SHARED_RETIRED, _row(NS, V5, "C")),
            HOLDER,
            ((V2, "B"), (V5, "C")),
            version_time(V5),
        ),
        # A judged retirement under one name, and a revision at V4.
        ((*RETIRED_ALONE, _row(NS, V4, "C")), PLAIN, ((V1, "A"), (V4, "C")), version_time(V3)),
        # A retirement of the other name that a delete overtook, and a revision at V5+30min.
        (
            (*RACED_LATE, _row(NS, V5 + HALF_HOUR, "C")),
            HOLDER,
            ((V3 + HALF_HOUR, "A"), (V5 + HALF_HOUR, "C")),
            version_time(V5 + HALF_HOUR),
        ),
        # A retirement of the other name the reader reads, counting from V4, above which a
        # version the reader may not read counts first, then a revision at V5 and the other
        # name's head the reader reads.
        (
            (
                SHARED,
                _row(SHADOW, V2, "B", label=LABELLED, invalid_s=V4 // 1_000_000_000),
                _row(SHADOW, V3, "X", label=OTHER),
                _row(NS, V5, "C"),
                _row(SHADOW, V5 + HALF_HOUR, "D", label=LABELLED),
            ),
            READER,
            ((V1, "A"), (V5, "C")),
            version_time(V4),
        ),
    ],
    ids=[
        "two names",
        "a duplicate between",
        "one name",
        "an overtaken retirement between",
        "a hidden version above a retirement between",
    ],
)
async def test_a_run_revision_below_another_is_superseded_by_the_versions_between(
    history: tuple[str, ...],
    label: LabelScope,
    seen: tuple[tuple[int, str], ...],
    superseded: datetime,
    served_by: Any,
) -> None:
    """A run served the key at two versions, so its versions are read up to the higher
    one: the lower one's revision is superseded when a read by key of that version says.
    Fails when the bounds read at the higher version alone date it, which find no change
    above that version, when a judged retirement between dates it by its stamp rather
    than from when it took effect, when a retirement of the other name that a newer
    version of its name overtook before it took effect dates it then, or when a version
    of that name the reader may not read overtakes one it reads."""
    lower = seen[0][0]
    by_key = _served(await _get_version(_store(history), label, served_by, lower))
    assert by_key[2] == superseded
    revisions = await _revisions(_store(history), label, served_by, *seen)
    assert [at for version, _, at in revisions if version == lower] == [_aware(superseded)]


# The shadow's version in set 23 and its newer one at V4, both of which a run read, and the
# same history with versions of the shadow between them in set 25, which the reader of set
# 23 may not read, as many as a page holds.
READ_AROUND = (_row(SHADOW, V1, "A", label=LABELLED), _row(SHADOW, V4, "D", label=LABELLED))
HIDDEN_BETWEEN = (
    *READ_AROUND,
    *(_row(SHADOW, V2 + i * HALF_HOUR, "X", label=OTHER) for i in range(3)),
)


async def test_a_run_reads_its_revisions_with_statements_no_hidden_version_decides(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With three versions a name to a page, a run served the key at V1 and at V4 in the
    shadow, and the shadow holds three versions between them in a set the reader may not
    read. The revision of V1 is superseded as `memory.get` of V1 says, and the run is read
    with the statements of a history without the hidden versions. Fails when the versions
    the reader may not read fill the page of V4's versions under the shadow, so that the
    key is read a second time, at V1, only where such versions exist."""
    monkeypatch.setattr(store, "VERSIONS_PER_KEY", 3)
    by_key = _served(await _get_version(_store(HIDDEN_BETWEEN), READER, served_by, V1))

    async def run(history: tuple[str, ...]) -> tuple[list[Any], list[str]]:
        ch = _store(history)
        revisions = await _revisions(ch, READER, served_by, (V1, "A"), (V4, "D"))
        return revisions, ch.sent

    revisions, sent = await run(HIDDEN_BETWEEN)
    assert [at for version, _, at in revisions if version == V1] == [_aware(by_key[2])]
    assert sent == (await run(READ_AROUND))[1]


async def test_two_versions_named_of_one_key_are_each_read_at_itself(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two versions a name to a page, two versions of one key named whole, V3 and V1:
    V3's list is its own page, V3 with its text and V2 with none, and V1's list is V1 with
    its text, though V1 lies below V3's page. Fails when the key is paged once at the
    highest version named, which leaves V1's list empty, or when a version named keeps
    its text in another version's list."""
    monkeypatch.setattr(store, "VERSIONS_PER_KEY", 2)
    served_by(_store((SHARED, _row(NS, V2, "B"), _row(NS, V3, "C"))), PLAIN)
    named = [(KEY_ID, V3), (KEY_ID, V1)]
    listed = await store.versions_naming(ORG, NS, named, whole=named, scope=WHOLE_NAMESPACE)
    assert {target: [(r.version, r.value) for r in rows] for target, rows in listed.items()} == {
        (KEY_ID, V3): [(V3, "C"), (V2, None)],
        (KEY_ID, V1): [(V1, "A")],
    }


# An unfinished erasure of another user: its fence drops every key that holds a version a
# consolidation wrote among the versions a read judges it by.
_ERASURE = (
    "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, status, version)"
    f" VALUES ('00000000-0000-4000-8000-00000000000e', '{ORG}', 'user_id', 'q',"
    " 'in_progress', 1)"
)
# The namespace's V1 and V4, a page that is not full, and in the shadow, in a set the
# reader of set 23 may not read, a version a consolidation wrote just below V1 and three
# versions above it, which fill the shadow's page at V4.
CONSOLIDATED_BELOW = (
    SHARED,
    _row(NS, V4, "D"),
    _row(SHADOW, V1 - 1, "X", label=OTHER, tags=("consolidated",)),
    *(_row(SHADOW, V2 + i * HALF_HOUR, "Y", label=OTHER) for i in range(3)),
)


async def test_a_lower_version_named_is_fenced_over_its_own_page_under_a_hidden_name(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With three versions a name to a page and a user's erasure unfinished, a read names
    V1 and V4 of a key whose shadow holds, in a set the reader may not read, a version a
    consolidation wrote just below V1 and three versions above it. V1 is dropped, as
    `memory.get` of V1 drops it, and V4 is served. Fails when V1 is judged over the
    shadow's page at V4, which leaves the consolidated version out: the reader may not
    read the shadow's head, so no read of the key at V1 follows, and V1 is served."""
    monkeypatch.setattr(store, "VERSIONS_PER_KEY", 3)
    by_key = await _get_version(_store(CONSOLIDATED_BELOW, _ERASURE), READER, served_by, V1)
    assert by_key.dropped and not by_key.serves_value
    served_by(_store(CONSOLIDATED_BELOW, _ERASURE), READER)
    named = [(KEY_ID, V1), (KEY_ID, V4)]
    read = await past_time.read_versions(
        ORG, NS, named, started_s=int(START.timestamp()), admitted=True
    )
    low, high = read.answers[(KEY_ID, V1)], read.answers[(KEY_ID, V4)]
    assert low.dropped and not low.serves_value
    assert high.serves_value and high.row is not None and high.row.version == V4


# `CONSOLIDATED_BELOW` with a version the reader of set 23 reads in the shadow below the
# consolidated one, so a read at V4 returns the shadow's versions down to it.
CONSOLIDATED_ABOVE_READABLE = (*CONSOLIDATED_BELOW, _row(SHADOW, V1 - 2, "R", label=LABELLED))


async def test_a_hidden_version_below_a_names_page_drops_no_key_above_a_readable_one(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With three versions a name to a page and a user's erasure unfinished, a key's shadow
    holds, in a set the reader may not read, three versions above V1 and a version a
    consolidation wrote just below it, and below that a version the reader reads. A read
    at V4 returns the consolidated version, and V4 is served, by key and named, as where
    the reader's version is not there; V1 is dropped. Fails when the fence judges every
    hidden version a read returns: the consolidated one, below the shadow's three newest
    at V4, then drops V4."""
    monkeypatch.setattr(store, "VERSIONS_PER_KEY", 3)
    history = _store(CONSOLIDATED_ABOVE_READABLE, _ERASURE)
    by_key = await _get_version(history, READER, served_by, V4)
    assert by_key.serves_value and by_key.row is not None and by_key.row.version == V4
    served_by(_store(CONSOLIDATED_ABOVE_READABLE, _ERASURE), READER)
    named = [(KEY_ID, V1), (KEY_ID, V4)]
    read = await past_time.read_versions(
        ORG, NS, named, started_s=int(START.timestamp()), admitted=True
    )
    low, high = read.answers[(KEY_ID, V1)], read.answers[(KEY_ID, V4)]
    assert low.dropped and not low.serves_value
    assert high.serves_value and high.row is not None and high.row.version == V4


async def test_a_readable_consolidated_version_below_a_names_page_drops_the_key(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With three versions a name to a page and a user's erasure unfinished, a key's shadow
    holds three versions above V1 in a set the reader may not read, and below them a
    version a consolidation wrote that the reader reads. A read at V4 returns it, and the
    fence drops the key, as the heads of a list drop it for a consolidated version at any
    depth. Fails when the fence judges only each name's three newest versions."""
    monkeypatch.setattr(store, "VERSIONS_PER_KEY", 3)
    history = (
        SHARED,
        _row(NS, V4, "D"),
        _row(SHADOW, V1 - 1, "X", label=LABELLED, tags=("consolidated",)),
        *(_row(SHADOW, V2 + i * HALF_HOUR, "Y", label=OTHER) for i in range(3)),
    )
    by_key = await _get_version(_store(history, _ERASURE), READER, served_by, V4)
    assert by_key.dropped and not by_key.serves_value
