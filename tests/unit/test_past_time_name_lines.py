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
from server.memory.domain import refusals
from server.memory.domain.read_receipts import MEMORY
from server.memory.store import past_time as store
from server.memory.store import past_time_search
from server.memory.store.past_time import ChangeQuery, HeadFilters, ScopeQuery
from server.memory.store.reads import WILDCARD_KEY_ORDER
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
    " label_set_id, source_trace, status, invalid_at"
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
) -> str:
    """A version of `KEY` under `IDENTITY`, in `namespace` under the label set `label`,
    whose content hash is its value's first letter, repeated; `invalid_s` is the second its
    judged retirement took effect, None for none. A version `born` begins a life of the
    key, whose `created_at` is its own time; every other version's is the first."""
    deleted_at = f"toDateTime({version // 1_000_000_000}, 'UTC')" if deleted else "NULL"
    invalid_at = "NULL" if invalid_s is None else f"toDateTime({invalid_s}, 'UTC')"
    created = f"toDateTime({version // 1_000_000_000}, 'UTC')" if born else _WRITTEN
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{KEY}', '{MEMORY_ID}', '{memory_type}',"
        f" '{value}', '{value[0].lower() * 64}', {version}, {created}, {_WRITTEN}, {_WRITTEN},"
        f" {deleted_at}, {label}, '{trace}', '{status}', {invalid_at})"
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
    """Under the Postgres authority the heads are the authority's, read apart from the
    history's bounds (`pg_memory.served_key_heads`). With the authority holding the heads
    ClickHouse holds, the bounds, the head and the answer at a past time are those of a
    read on ClickHouse alone. Fails when the bounds the authority's read takes judge a
    key's names otherwise than the statement that reads ClickHouse's heads beside them."""
    ch = served_by(_store(history), label)
    ids = [KEY_ID]
    alone = await store.bounds_and_heads(ORG, NS, ids, V4 + 1, scope=WHOLE_NAMESPACE, ch=ch)
    expected = await _get(ch, label, served_by, V4)
    # The head the authority answers, deletes included: a served one first, then the newest.
    held = await ch.query_all(
        f"SELECT * FROM loom.memory FINAL ORDER BY {WILDCARD_KEY_ORDER} LIMIT 1"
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
    """A delete ended the key when the other name's line did not stand at its stamp, which
    is where a read with no time field then found no version. Fails when a delete is
    judged by where its line stands now: a delete before a labelled write would read as no
    delete, and a holder's delete of a kept version kept again would read as one."""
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
        scope=WHOLE_NAMESPACE,
        label=READER,
        since_s=0,
        margin_s=0,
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
    """A change is `restored` only past a delete stamped while the other name's line did
    not stand. Fails when a delete is judged by the lines at the two bounds: the tombstone
    of a move, or a holder's delete of a kept version kept again, would make a revision
    read as a restore."""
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


# The shared version written again and stored as a duplicate, then the holder's kept
# version stored as a duplicate too: they rank alike, so the kept one stands as the newer.
RETIRED_TWICE = (
    SHARED,
    _row(NS, V2, "A", status="duplicate"),
    _row(SHADOW, V3, "B", label=KEPT, status="duplicate"),
)


async def test_a_version_stored_unserved_is_superseded_by_one_of_the_other_name_that_ranks_alike(
    served_by: Any,
) -> None:
    """The shared duplicate stands at V2, and the holder's kept duplicate stands from V3 on:
    the shared one was superseded then. Fails when only a served version of the other name
    supersedes the version that stands, so `superseded_at` is None."""
    assert _served(await _get(_store(RETIRED_TWICE), HOLDER, served_by, V2)) == (
        V2,
        "changed",
        version_time(V3),
    )


# A reader of set 25 reads the shadow's versions in that set, and a later version of the
# shadow in a set it does not read hides the shadow's line from it: the shared version
# stands again from that version on.
HIDDEN_TURN = (
    SHARED,
    _row(SHADOW, V2, "B", label=OTHER),
    _row(SHADOW, V3, "C", label=OTHER),
    _row(SHADOW, V4, "D", label=LABELLED),
)


async def test_a_change_and_superseded_at_date_a_turn_at_a_hidden_version_alike(
    served_by: Any,
) -> None:
    """The reader of set 25 is served V3 at V3+1, superseded at V4, where the version it may
    not read ends the shadow's line for it, and the change feed from V2 dates the change
    back to the shared version at V4 too: a read at V4+1 shows that stamp already. Fails
    when the change is dated by the newest version the reader reads under the shadow, V3,
    which `superseded_at` contradicts."""
    assert _served(await _get(_store(HIDDEN_TURN), STRANGER, served_by, V3)) == (
        V3,
        "changed",
        version_time(V4),
    )
    ch = served_by(_store(HIDDEN_TURN), STRANGER)
    assert await _changed(ch, V2, V5) == [("revised", V2, V1, bound_time(V4))]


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
async def test_a_hidden_version_after_a_delete_of_its_line_dates_no_change(
    until: int, after: int, served_by: Any
) -> None:
    """The key the reader of set 25 read at V3 is deleted for it from the shadow's delete on,
    whatever `until` the change feed reads past it: the version it may not read swaps one
    delete for another and changes nothing the reader reads. Fails when a version the
    reader may not read dates the turn wherever it ends the line it lies under, so the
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
    from rather than its stamp, so the shadow's line still stands and the change is dated at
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
    V4 on, by the time it counts rather than its stamp: the kept line stands again there,
    so the change is dated at `since` and the delete ends the shared line alone."""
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
    version from V4 on: the shared delete then ends its own line alone and the set holds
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
        scope=WHOLE_NAMESPACE,
        label=HOLDER,
        since_s=0,
        margin_s=0,
    )
    assert await ch.query_all(as_of.sql, as_of.params) == []


# The holder's kept version over a shared duplicate, a judged retirement of it that counts
# from V4, and a second retirement, built by hand, stamped above the first in a set the
# holder does not read, which counts from V3: from V3 on the kept name's newest version is
# one the holder may not read, and the shared duplicate stands.
RETIRED_OVERTAKEN = (
    _row(NS, V1, "A", status="duplicate"),
    KEPT_LIVE,
    _row(SHADOW, V2 + 1, "B", label=KEPT, status="superseded", invalid_s=V4 // 1_000_000_000),
    _row(SHADOW, V2 + 2, "B", label=OTHER, status="superseded", invalid_s=V3 // 1_000_000_000),
)


async def test_a_retirement_that_a_newer_retirement_overtook_moves_nothing(
    served_by: Any,
) -> None:
    """The kept version read at V2+30min+1 is superseded at V3, and the change feed from
    that bound dates the change back to the shared duplicate at V3 too. Fails when the
    replay does not compare the two retirements and places the older as the kept name's
    version from V4 on, by the time it counts rather than its stamp: the kept line stands
    again there, and the change is dated at `since`."""
    at = V2 + HALF_HOUR
    assert _served(await _get(_store(RETIRED_OVERTAKEN), HOLDER, served_by, at)) == (
        V2,
        "changed",
        version_time(V3),
    )
    ch = served_by(_store(RETIRED_OVERTAKEN), HOLDER)
    assert await _changed(ch, at, V5) == [("retired", V2, V1, bound_time(V3))]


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


async def test_a_list_flags_a_key_whose_line_depends_on_unmerged_rows(served_by: Any) -> None:
    """Two rows of the kept version share a version, one live and one deleted, as the
    mirror holds them before a merge. Which name stands then depends on which row the
    list's reduction, which reads without `FINAL`, takes, so the key is flagged for the
    statements that read with it. Fails when only the head inside the line taken is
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
    )
    assert [bool(int(r["head_differs"])) for r in await ch.query_all(sql, params)] == [True]


@pytest.mark.parametrize("value", "BCDEFGH")
async def test_a_search_keeps_a_key_whose_line_depends_on_unmerged_rows(
    value: str, served_by: Any
) -> None:
    """Two rows of the kept version share a version, one active and one stored as a
    duplicate, beside a shared version of a type the search leaves out. Where the search's
    set, which reads without `FINAL`, takes the duplicate row, the shared version stands
    and fails the test, while the active row the mirror may keep passes it; so the key
    stays in the set for the legs that read with `FINAL`, whichever row is taken. Which is
    taken turns on the rows' state hash, so the values cover both. Fails, for a value whose
    duplicate row is taken, when only the head inside the line taken is compared, which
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
        scope=WHOLE_NAMESPACE,
        label=HOLDER,
        since_s=0,
        margin_s=0,
    )
    assert [store._key_id(r) for r in await ch.query_all(as_of.sql, as_of.params)] == [KEY_ID]


async def test_a_reader_of_no_shadow_sends_the_bounds_statement_of_one_name(
    served_by: Any,
) -> None:
    """A read by key whose request reads no set of the shadow judges one name, so its bounds
    statement reads no line: the statement it sent before names were judged apart. Fails
    when every read by key pays for the aggregates of two names."""
    ch = _store(MOVED)
    await _get(ch, PLAIN, served_by, V4)
    assert not [sql for sql in ch.sent if "ln_ns" in sql]
    held = _store(MOVED)
    await _get(held, READER, served_by, V4)
    assert [sql for sql in held.sent if "ln_ns" in sql]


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


async def test_a_full_name_with_no_version_at_the_bound_cuts_the_key(served_by: Any) -> None:
    """The holder's kept versions fill a key's page of versions, each a judged retirement
    that took effect after the bound, above the shared version. The page counts none of
    them, so which name stands depends on the kept versions below the page: the answer is
    cut. Fails when the shared version is served as if the kept name held no version."""
    step = 1_000_000_000
    newest = V2 + (store.VERSIONS_PER_KEY - 1) * step
    later = newest // 1_000_000_000 + 3600
    kept = tuple(
        _row(SHADOW, V2 + i * step, "B", label=KEPT, invalid_s=later)
        for i in range(store.VERSIONS_PER_KEY)
    )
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


async def test_a_run_revision_is_superseded_as_a_read_by_key_of_its_version(
    served_by: Any,
) -> None:
    """The holder's kept version beside a shared duplicate stored above it: the holder's
    revision of the kept version is current and superseded by none, as `memory.get` of
    that version answers. Fails when the revision is dated by the next version the key
    holds under either name, the duplicate, which never stood over the kept version."""
    by_key = _served(await _get_version(_store(SHARED_RETIRED), HOLDER, served_by, V2))
    assert by_key == (V2, "current", None)
    revisions = await _revisions(_store(SHARED_RETIRED), HOLDER, served_by, (V2, "B"))
    assert revisions == [(V2, "current", None)]


# The shared version, and a version of the shadow in a set the reader of set 25 does not
# read.
HIDDEN_ABOVE = (SHARED, _row(SHADOW, V2, "D", label=LABELLED))


async def test_a_run_revision_is_not_dated_by_a_version_its_reader_may_not_read(
    served_by: Any,
) -> None:
    """The reader of set 25 reads the shared version, current and superseded by none, by
    key and in a run's revision. Fails when the revision is dated by the shadow's version
    above it, which the reader may not read."""
    by_key = _served(await _get_version(_store(HIDDEN_ABOVE), STRANGER, served_by, V1))
    assert by_key == (V1, "current", None)
    revisions = await _revisions(_store(HIDDEN_ABOVE), STRANGER, served_by, (V1, "A"))
    assert revisions == [(V1, "current", None)]


# A version of the shadow in set 25, the shared version written again and stored as a
# duplicate above it, then a version of the shadow in set 23: to the reader of set 25 the
# shadow's line ends there, and the duplicate stands from then on.
HIDDEN_STANDS = (
    _row(SHADOW, V1, "B", label=OTHER),
    _row(NS, V2, "A", status="duplicate"),
    _row(SHADOW, V3, "D", label=LABELLED),
)


@pytest.mark.parametrize(
    ("history", "label", "version", "value"),
    [(RETIRED_KEPT_GONE, HOLDER, V3, "A"), (HIDDEN_STANDS, STRANGER, V2, "A")],
    ids=["after the other name's delete", "after a version the reader may not read"],
)
async def test_a_version_that_stands_from_a_later_row_is_superseded_by_none(
    history: tuple[str, ...],
    label: LabelScope,
    version: int,
    value: str,
    served_by: Any,
) -> None:
    """A duplicate stored below the version of the other name that stands, which begins to
    stand when that name's line ends above it and stands still: by key and in a run's
    revision it is current and superseded by none. Fails when the revision is dated by the
    first change above it, the row from which it stands."""
    by_key = _served(await _get_version(_store(history), label, served_by, version))
    assert by_key == (version, "current", None)
    revisions = await _revisions(_store(history), label, served_by, (version, value))
    assert revisions == [(version, "current", None)]


@pytest.mark.parametrize(
    ("history", "since", "superseded"),
    [
        ((*SHARED_RETIRED, _row(NS, V5, "C")), "changed", version_time(V5)),
        (SHARED_RETIRED, "changed", None),
        (
            (
                *SHARED_RETIRED,
                _row(NS, V4, "C", status="duplicate"),
                _row(SHADOW, V5, "E", label=OTHER),
            ),
            "changed",
            version_time(V5),
        ),
        (
            (
                *SHARED_RETIRED,
                _row(NS, V4, "A", deleted=True),
                _row(SHADOW, V5, "B", label=KEPT, deleted=True),
            ),
            "deleted",
            version_time(V5),
        ),
    ],
    ids=[
        "a version above it stands later",
        "none above it stands",
        "a version the reader may not read moves the lines",
        "both names deleted",
    ],
)
async def test_a_version_that_never_stands_is_superseded_when_one_above_it_stands(
    history: tuple[str, ...], since: str, superseded: datetime | None, served_by: Any
) -> None:
    """The shared duplicate stored above the holder's kept version never stands over it:
    by key and in a run's revision it has changed, and it is superseded when a version
    above it first stands, a shared write at V5, or by none while none does. A version
    of the shadow the holder may not read, at V5 above a second shared duplicate, leaves
    that duplicate standing and so dates it too, as it dates the kept version. With the
    shared line deleted and then the kept one, the key is deleted since, and the kept
    delete, the version that then decides, dates it. Fails when it is dated by a change
    of the version the lines decide that does not move to a version above it, or when it
    is taken to stand."""
    by_key = _served(await _get_version(_store(history), HOLDER, served_by, V3))
    assert by_key == (V3, since, superseded)
    revisions = await _revisions(_store(history), HOLDER, served_by, (V3, "A"))
    assert revisions == [(V3, since, _aware(superseded))]


async def test_a_version_that_stands_again_keeps_the_time_it_was_first_superseded(
    served_by: Any,
) -> None:
    """The shared version, the holder's kept version above it and the holder's delete of
    the kept version: the shared version stands again, so by key and in a run's revision
    it is current, superseded when the kept version took its place. Fails when it is
    dated by the place it began to stand again, or by none as it stands."""
    by_key = _served(await _get_version(_store(KEPT_GONE), HOLDER, served_by, V1))
    assert by_key == (V1, "current", version_time(V2))
    revisions = await _revisions(_store(KEPT_GONE), HOLDER, served_by, (V1, "A"))
    assert revisions == [(V1, "current", _aware(version_time(V2)))]


async def test_a_version_read_below_its_bounds_is_dated_by_the_places_above_them(
    served_by: Any,
) -> None:
    """Named versions whose bounds are read at a bound between the shared duplicate and the
    holder's delete of their kept version, above both versions named: the duplicate
    stands from the delete on and is superseded by none, and the kept version is
    superseded by the delete. Fails when the places above the bound are judged as if the
    version that decides at the bound were the one named."""
    served_by(_store(RETIRED_KEPT_GONE), HOLDER)
    read = await past_time.read_versions(
        ORG, NS, [(KEY_ID, V2), (KEY_ID, V3)], started_s=0, guards=[(KEY_ID, V3 + HALF_HOUR)]
    )
    dated = {v: (read.answers[(KEY_ID, v)].superseded_at) for v in (V2, V3)}
    assert dated == {V2: version_time(V4), V3: None}


async def test_a_run_item_is_judged_against_the_version_a_read_with_no_time_field_serves(
    served_by: Any,
) -> None:
    """The holder's kept version and the shared duplicate a run was served, after the
    holder deleted the kept version: a read with no time field leaves out the delete and
    serves the duplicate. The kept revision has changed, superseded when the duplicate
    began to stand, the duplicate's is current, and the item holds the duplicate now.
    Fails when the head the head check reads, the delete, judges them: every revision
    says `deleted` and the item holds nothing now."""
    content = await _reliance(_store(RETIRED_KEPT_GONE), HOLDER, served_by, (V2, "B"), (V3, "A"))
    revisions = [
        (int(r.served.version), r.served.since, r.served.superseded_at)
        for r in content.revisions[(MEMORY, KEY)]
        if r.served is not None
    ]
    assert sorted(revisions) == [
        (V2, "changed", _aware(version_time(V4))),
        (V3, "current", None),
    ]
    now = content.now[(MEMORY, KEY)]
    assert (now.found, now.version) == (True, str(V3))


@pytest.mark.parametrize(
    ("history", "seen", "today"),
    [
        (SHARED_RETIRED, (V3, "A"), V2),
        ((SHARED, _row(SHADOW, V2, "B", label=KEPT, status="duplicate")), (V2, "B"), V1),
    ],
    ids=["a shared duplicate above the kept version", "a kept duplicate above the shared one"],
)
async def test_a_run_item_holds_the_served_head_before_a_newer_one(
    history: tuple[str, ...], seen: tuple[int, str], today: int, served_by: Any
) -> None:
    """Two live heads, a served one and a duplicate stored above it under the other name:
    a read with no time field serves the served one before the newer duplicate
    (`reads.WILDCARD_KEY_ORDER`), so the item of a run served the duplicate holds the
    served version now. Fails when today's row is any head of the key's names rather than
    the first in that order (`_HEAD_BY_KEY`): the shadow's head, read last, then wins."""
    content = await _reliance(_store(history), HOLDER, served_by, seen)
    now = content.now[(MEMORY, KEY)]
    assert (now.found, now.version) == (True, str(today))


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
    ],
    ids=["two names", "a duplicate between", "one name"],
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
    above that version."""
    lower = seen[0][0]
    by_key = _served(await _get_version(_store(history), label, served_by, lower))
    assert by_key[2] == superseded
    revisions = await _revisions(_store(history), label, served_by, *seen)
    assert [at for version, _, at in revisions if version == lower] == [_aware(superseded)]


async def test_a_run_revision_below_a_full_list_is_superseded_from_bounds_read_at_it(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two versions a name to a page, a run served the key at V1 and at V4, and a
    page of the versions up to V4 leaves out V2: the revision of V1 is superseded at V2,
    as a read by key of V1 says. Fails when it is dated from the versions up to V4, at
    V3."""
    monkeypatch.setattr(store, "VERSIONS_PER_KEY", 2)
    history = (SHARED, _row(NS, V2, "B"), _row(NS, V3, "C"), _row(NS, V4, "D"))
    by_key = _served(await _get_version(_store(history), PLAIN, served_by, V1))
    assert by_key[2] == version_time(V2)
    revisions = await _revisions(_store(history), PLAIN, served_by, (V1, "A"), (V4, "D"))
    assert [at for version, _, at in revisions if version == V1] == [_aware(version_time(V2))]


async def test_a_run_revision_below_a_full_list_of_two_names_is_dated_from_bounds_read_at_it(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two versions a name to a page, the holder's kept version, its delete and two
    shared revisions above them: a run served V2 and V5, and V2 is read with the bounds
    at it, superseded at V3, the delete, as a read by key of V2 says. Fails when only
    `next_above` of the bounds read at V2 is taken, or when the places above V5 alone
    date it."""
    monkeypatch.setattr(store, "VERSIONS_PER_KEY", 2)
    history = (*KEPT_GONE, _row(NS, V4, "C"), _row(NS, V5, "D"))
    by_key = _served(await _get_version(_store(history), HOLDER, served_by, V2))
    assert by_key[2] == version_time(V3)
    revisions = await _revisions(_store(history), HOLDER, served_by, (V2, "B"), (V5, "D"))
    assert [at for version, _, at in revisions if version == V2] == [_aware(version_time(V3))]


# The run's two revisions, both in the namespace, and the same history with versions of the
# shadow between them in set 25, which the reader of set 23 may not read.
UNHIDDEN = (SHARED, _row(NS, V4, "D"))
HIDDEN_BETWEEN = (*UNHIDDEN, _row(SHADOW, V2, "X", label=OTHER), _row(SHADOW, V3, "Y", label=OTHER))


async def test_a_run_reads_its_revisions_as_where_no_hidden_version_was_written(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With three versions a name to a page, a run served the key at V1 and at V4, and the
    shadow holds two versions between them in a set the reader may not read. The reader is
    answered what a history without them answers, with the same statements. Fails when the
    versions the reader may not read count toward a page the read takes as full, so the
    revisions are read a second time only where such versions exist."""
    monkeypatch.setattr(store, "VERSIONS_PER_KEY", 3)

    async def run(history: tuple[str, ...]) -> tuple[Any, list[str]]:
        ch = _store(history)
        content = await _reliance(ch, READER, served_by, (V1, "A"), (V4, "D"))
        return content, ch.sent

    content, sent = await run(HIDDEN_BETWEEN)
    revisions = [
        (int(r.served.version), r.served.since, r.served.superseded_at)
        for r in content.revisions[(MEMORY, KEY)]
        if r.served is not None
    ]
    assert sorted(revisions) == [(V1, "changed", _aware(version_time(V4))), (V4, "current", None)]
    assert (content, sent) == await run(UNHIDDEN)


# The shadow's version in set 23, then more versions in set 25 than a page holds, the
# first of which ends its line for the reader of set 23, then a version in the namespace.
READ_BELOW_HIDDEN = (
    _row(SHADOW, V1, "A", label=LABELLED),
    _row(NS, V4, "D"),
)
HIDDEN_PAGE = (
    *READ_BELOW_HIDDEN,
    *(_row(SHADOW, V2 + i * HALF_HOUR // 2, "X", label=OTHER) for i in range(4)),
)


async def test_a_run_revision_below_more_hidden_versions_than_a_page_is_dated_as_by_key(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With three versions a name to a page, a run served the key at V1 and at V4, and the
    shadow holds four versions above V1 in a set the reader may not read, the first of
    which ends V1's line. The revision of V1 is superseded there, at V2, as `memory.get`
    of V1 says, and the run is read with the statements of a history without the hidden
    versions. Fails when the versions above V1 are replayed from a page that left out the
    first of them, which dates the revision later, or when their number decides a second
    read of the key."""
    monkeypatch.setattr(store, "VERSIONS_PER_KEY", 3)
    by_key = _served(await _get_version(_store(HIDDEN_PAGE), READER, served_by, V1))
    assert by_key[2] == version_time(V2)

    async def run(history: tuple[str, ...]) -> tuple[list[Any], list[str]]:
        ch = _store(history)
        revisions = await _revisions(ch, READER, served_by, (V1, "A"), (V4, "D"))
        return revisions, ch.sent

    revisions, sent = await run(HIDDEN_PAGE)
    assert [at for version, _, at in revisions if version == V1] == [_aware(version_time(V2))]
    assert sent == (await run(READ_BELOW_HIDDEN))[1]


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
