"""A read of memory at a past time takes the head of a row key whose newest row is another
person's kept version from the history, on clickhouse-local against the production tables.

A labelled shared version of a key lies in the derived shadow under the key's identity and
is deleted. A person then keeps a version of the key under the same identity, which is the
row key's newest row and so its stored head in `loom.memory`. A reader of the shared set,
who does not read the kept set, has that row key's head taken from the history: its newest
version the request does not leave out (`label_scope.unkept_and`), judged under the whole
label condition. The reader then gets the answer a namespace that never held the kept
version gives, by the same statements: by key (`memory.get`) at every bound, before the
delete and after it, in a list (`memory.list`) and the heads its history lacks, in the
guards of a history (`memory.history`) and in the changes and their counts
(`memory.changes`). The holder of the kept version is served it. Under the
Postgres authority the authority's heads are taken the same way, from ClickHouse's history.
Where the history does not hold the stored head's own version and nothing says what it
lacks, the history is behind it, and the row key gives no head, as before: nothing the
history may lack is served. Under the Postgres authority the revisions the history lacks
are read from their deliveries: a revision below the kept head that the history lacks,
owed or parked, is the row key's head as where the kept version was never written (a delete
drops the key, a write answers that the history is behind, and one the reader may not read
leaves no head), and a kept head whose own delivery is owed leaves the history's head
standing. A head taken from the history beside the namespace's own head is picked as any
two heads of a key are, a served one first. The upstream rule's ladder leaves the kept
version out too, before it judges the identity's list under the shadow; under the Postgres
authority a kept head is no head of it, the newer of the newest revision below it that the
history lacks and the history's newest version below it standing in its place, each head
checked under its own name, and a request that reads a set of the shadow reads the kept
heads before the ladder.

A defect these fail on: a heads statement that reads the stored head under the whole label
condition alone, so another person's kept version leaves the row key with no head and the
head check drops the key at every bound; one that takes the head from the history for a
head the request reads, or past a hidden version that is not kept; one that serves the
history's newest readable version while the history is behind the stored head or lacks a
newer revision, owed or parked; one that drops the key while the kept head's own delivery
is owed; one that drops the namespace's head beside such a revision, or serves one the
reader may not read; or a ladder that answers the identity's list under the shadow as
missing on another person's kept version, cuts an identity where a namespace that never
held it reports it as lagging, leaves an older version standing over one the history
lacks, puts a revision parked below a version the history holds in that version's place,
checks one head of an identity in place of the other, or reads its history before the kept
heads, so a revision delivered between the two reads is in neither.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, row_in_read_scope
from server.memory.app import past_time, upstream
from server.memory.app.past_time import ReadRule, head_verdict
from server.memory.domain.temporal_sql import served_statuses
from server.memory.store import past_time as store
from server.memory.store import upstream_reads
from server.memory.store.past_time import HeadFilters, ScopeQuery
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH
from tests.unit.test_past_time_kept_versions import (
    _COLUMNS,
    HOLDER,
    IDENTITY,
    KEPT,
    KEY,
    KEY_ID,
    LABELLED,
    MEMORY_ID,
    NS,
    ORG,
    OTHER,
    READER,
    SERVED,
    SHADOW,
    START,
    V1,
    V2,
    V3,
    V4,
    _at,
    _changes,
    _changes_query,
    _listed,
    _Local,
    _row,
    _store,
)
from tests.unit.test_past_time_kept_versions import served_by as served_by  # the fixture

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
]

# The shared line in the shadow, under a set every reader here reads: written, then deleted.
SHARED_LINE = (
    _row(SHADOW, V1, "A", label=LABELLED),
    _row(SHADOW, V2, "A", label=LABELLED, deleted=True),
)
# A person's kept version over the delete, under the same row key: its newest row.
KEPT_OVER = _row(SHADOW, V3, "B", label=KEPT)
BOUNDS = pytest.mark.parametrize("bound", [V1, V2, V3, V4], ids=["v1", "v2", "v3", "v4"])


def _kept() -> _Local:
    """The shared line and the kept version over it, which is the row key's head."""
    return _store((*SHARED_LINE, KEPT_OVER), (KEPT_OVER,))


def _never() -> _Local:
    """The shared line alone: its delete is the row key's head."""
    return _store(SHARED_LINE, (SHARED_LINE[-1],))


async def _read(ch: _Local, label: LabelScope, bound: int, served_by: Any) -> tuple[Any, list[Any]]:
    served_by(ch, label)
    read = await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(bound))
    return read, ch.sent


@BOUNDS
async def test_a_read_by_key_takes_the_head_from_the_history(bound: int, served_by: Any) -> None:
    """At every bound, before the delete, after it and after the kept version's write, a
    reader of the shared set gets the answer of a namespace that never held the kept version,
    by the same statements: the shared value at a bound before the delete, the delete after
    it. The holder reads the kept version once it was written. Fails when the kept version is
    the row key's hidden head: the key then answers as one that never existed at every
    bound."""
    read, sent = await _read(_kept(), READER, bound, served_by)
    absent, sent_absent = await _read(_never(), READER, bound, served_by)
    answer = read.answers[KEY]
    assert not answer.dropped
    if bound == V1:
        assert answer.serves_value and answer.row is not None and answer.row.version == V1
    else:
        assert answer.verdict == "no_recorded_assertion" and not answer.serves_value
    assert read == absent
    assert sent == sent_absent
    held = (await _read(_kept(), HOLDER, bound, served_by))[0].answers[KEY]
    if bound == V1:
        assert held.serves_value and held.row is not None and held.row.version == V1
    elif bound == V2:
        assert held.verdict == "no_recorded_assertion" and not held.dropped
    else:
        assert held.serves_value and held.row is not None and held.row.value == "B"


@pytest.mark.parametrize("bound", [V1, V4], ids=["v1", "v4"])
async def test_a_list_lists_the_key_from_the_history_head(bound: int, served_by: Any) -> None:
    """A list for a reader of the shared set lists the key at a bound before the delete and
    none after it, with no head the history lacks, as a namespace that never held the kept
    version does, by the same statements. The holder's list holds the kept version once it
    was written. Fails when the kept version leaves the row key with no head, so the list
    drops the key it named from the history."""
    query = ScopeQuery(ORG, NS, "*", "*", "*", head=HeadFilters(served=SERVED))

    async def page(ch: _Local, label: LabelScope) -> tuple[past_time.PastPage, list[Any]]:
        served_by(ch, label)
        read = await past_time.read_scope(
            query,
            _at(bound),
            after=None,
            limit=10,
            stated_dates_only=False,
            rule=ReadRule(SERVED, SERVED, expiry_applies=False),
            lists=lambda answer: answer.found,
        )
        return read, ch.sent

    listed, sent = await page(_kept(), READER)
    absent, sent_absent = await page(_never(), READER)
    assert listed.listed == ((KEY_ID,) if bound == V1 else ())
    assert listed.behind == ()
    assert (listed, sent) == (absent, sent_absent)
    held, _ = await page(_kept(), HOLDER)
    row = held.answers[KEY_ID].row
    assert held.listed == (KEY_ID,) and row is not None
    assert row.version == (V1 if bound == V1 else V3)


async def test_a_history_lists_the_shared_line_under_a_kept_head(served_by: Any) -> None:
    """`memory.history` lists the shared line's versions for a reader of the shared set, as
    for a namespace that never held the kept version, and its current life began where that
    namespace's did. Fails when the kept version's hidden head hides the key."""
    listed = [_listed(V1), _listed(V2, deleted=True)]

    async def guard(ch: _Local, label: LabelScope) -> past_time.HistoryGuard:
        served_by(ch, label)
        return await past_time.history_guard(ORG, NS, KEY, listed, int(START.timestamp()))

    reader = await guard(_kept(), READER)
    assert reader.hidden == frozenset() and not reader.hides(listed[0])
    assert reader == await guard(_never(), READER)
    assert (await guard(_kept(), HOLDER)).hidden == frozenset()


# Change windows over the shared line and the kind the reader is told of the key.
CHANGE_WINDOWS = {
    "written": ((V1 - 3_600_000_000_000, V1), "added"),
    "deleted": ((V1, V2), "deleted"),
}


@pytest.mark.parametrize("window", list(CHANGE_WINDOWS))
async def test_a_change_read_lists_the_key_under_a_kept_head(window: str, served_by: Any) -> None:
    """`memory.changes` and its counts list the key's write and its delete for a reader of
    the shared set, as a namespace that never held the kept version lists them, by the same
    statements. Fails when the change statement's heads read the kept version under the
    whole label condition alone: the key has no head there, and the join drops it."""
    (since, until), kind = CHANGE_WINDOWS[window]
    query = _changes_query(since, until)
    page, counts, sent = await _changes(served_by(_kept(), READER), query)
    absent = await _changes(served_by(_never(), READER), query)
    assert [(k.key, k.kind) for k in page.keys] == [(KEY_ID, kind)]
    assert counts == {kind: 1}
    assert (page, counts, sent) == absent
    held, held_counts, _ = await _changes(served_by(_kept(), HOLDER), query)
    assert [(k.key, k.kind) for k in held.keys] == [(KEY_ID, kind)] and held_counts == {kind: 1}


async def test_a_head_the_history_lacks_gives_no_head(served_by: Any) -> None:
    """The history holds the shared version alone: neither the delete nor the kept version
    over it reached it. The kept head stands above every version the history holds, so the
    history is behind the row key, and the row key gives no head: the reader is served
    nothing, as before. Fails when the history's newest readable version is taken as the
    head whatever the history lacks, which serves a value a delete the history lacks may
    have removed."""
    ch = _store(SHARED_LINE[:1], (KEPT_OVER,))
    answer = (await _read(ch, READER, V4, served_by))[0].answers[KEY]
    assert answer.dropped and not answer.serves_value
    _, heads, _ = await store.bounds_and_heads(ORG, NS, [KEY_ID], V4, scope=WHOLE_NAMESPACE, ch=ch)
    assert heads == {}


async def test_a_hidden_version_that_is_not_kept_still_drops_the_key(served_by: Any) -> None:
    """Below the kept head lies a version of a set the reader does not read that is not
    kept: the newest version the request does not leave out is hidden, so the row key's
    head is, and the key is dropped as with any hidden head. Fails when the head is taken
    past the hidden version, or from a version the request leaves out."""
    hidden_line = (
        *SHARED_LINE,
        _row(SHADOW, V3, "C", label=OTHER, deleted=True),
        _row(SHADOW, V4, "B", label=KEPT),
    )
    ch = _store(hidden_line, (hidden_line[-1],))
    answer = (await _read(ch, READER, V1, served_by))[0].answers[KEY]
    assert answer.dropped and not answer.serves_value


# A live version of the key in the namespace, beside the shared line in the shadow, written
# and deleted, and a person's kept version over that delete, the shadow row key's head.
NAMESPACE_LIVE = _row(NS, V1, "N")
SHADOW_LINE = (
    _row(SHADOW, V2, "S", label=LABELLED),
    _row(SHADOW, V3, "S", label=LABELLED, deleted=True),
)
KEPT_TOP = _row(SHADOW, V4, "B", label=KEPT)


def _beside() -> _Local:
    """The namespace's live head beside the shadow's kept head over the shared delete."""
    return _store((NAMESPACE_LIVE, *SHADOW_LINE, KEPT_TOP), (NAMESPACE_LIVE, KEPT_TOP))


def _beside_never() -> _Local:
    """The same without the kept version: the shadow's head is the shared delete."""
    return _store((NAMESPACE_LIVE, *SHADOW_LINE), (NAMESPACE_LIVE, SHADOW_LINE[-1]))


async def test_a_namespace_head_beside_a_head_from_the_history(served_by: Any) -> None:
    """The heads leg reads the namespace's live head and takes the shadow row key's head,
    the shared delete, from the history; of the two the read keeps the served one
    (`_HEAD_BY_KEY`), the namespace's, as a namespace that never held the kept version
    does, and the read by key answers as it does there, by the same statements. The
    holder's head is the kept version, the newer served one. Fails when the pick of one
    head a key takes the newer head over the served one, or the taken head is not one of
    the key's heads."""

    async def heads(ch: _Local, label: LabelScope) -> dict[Any, int]:
        served_by(ch, label)
        _, found, _ = await store.bounds_and_heads(
            ORG, NS, [KEY_ID], V4 + 1, scope=WHOLE_NAMESPACE, ch=ch
        )
        return {k: h.version for k, h in found.items()}

    assert await heads(_beside(), READER) == {KEY_ID: V1} == await heads(_beside_never(), READER)
    assert await heads(_beside(), HOLDER) == {KEY_ID: V4}
    read, sent = await _read(_beside(), READER, V4, served_by)
    absent, sent_absent = await _read(_beside_never(), READER, V4, served_by)
    answer = read.answers[KEY]
    assert answer.serves_value and answer.row is not None and answer.row.value == "N"
    assert (read, sent) == (absent, sent_absent)


# -- Postgres authority -----------------------------------------------------------------
# The authority's heads are played by the rows of `loom.memory` on clickhouse-local, read
# as the authority's two head reads read them.


def _wildcard_order(row: dict[str, Any]) -> tuple[bool, int, Any]:
    """`reads.WILDCARD_KEY_ORDER` over a fetched row."""
    served = row["tombstoned_at"] is None and row["status"] in served_statuses()
    return served, int(row["version"]), row["created_at"]


def _revision(version: int, label: int, *, deleted: bool = False) -> dict[str, Any]:
    """A revision of the shadow row key whose memory row the history lacks, owed or parked,
    as `pg_memory.heads_with_undelivered` reads it from the journal: written at `_row`'s
    time, deleted at its version's second, its times a stored row's text."""
    deleted_at = datetime.fromtimestamp(version // 1_000_000_000, UTC).replace(tzinfo=None)
    return {
        "label_set_id": label,
        "input_namespaces": None,
        "reach_removed": None,
        "memory_id": MEMORY_ID,
        "version": version,
        "status": "active",
        "created_at": "2026-01-01T00:00:00",
        "tombstoned_at": deleted_at.isoformat() if deleted else None,
        "expires_at": None,
    }


def _authority(
    ch: _Local,
    monkeypatch: pytest.MonkeyPatch,
    undelivered: Sequence[dict[str, Any]] = (),
) -> list[str]:
    """Installs the authority's head reads over `ch`'s `loom.memory`, the shadow's row key
    of `KEY_ID` with the `undelivered` revisions, and returns the list each read names
    itself on when it runs."""
    calls: list[str] = []

    async def heads() -> list[dict[str, Any]]:
        return list(await LocalCH.query_all(ch, "SELECT * FROM loom.memory FINAL"))

    async def served_key_heads(
        org: str, ids: Sequence[Any], *, label: LabelScope, scope: Any, include_tombstoned: bool
    ) -> dict[Any, dict[str, Any]]:
        calls.append("served_key_heads")
        picked: dict[Any, dict[str, Any]] = {}
        for row in await heads():
            key = (row["agent"], row["user_id"], row["session_id"], row["memory_key"])
            if key not in ids or not label_scope.admits(row, label):
                continue
            if key not in picked or _wildcard_order(row) > _wildcard_order(picked[key]):
                picked[key] = row
        return picked

    async def heads_with_undelivered(
        org: str, namespace: str, ids: Sequence[Any], kept_sets: Sequence[int], *, scope: Any
    ) -> list[dict[str, Any]]:
        calls.append("heads_with_undelivered")
        out = []
        for r in await heads():
            key = (r["agent"], r["user_id"], r["session_id"], r["memory_key"])
            kept = int(r["label_set_id"] or 0) in kept_sets
            inside = row_in_read_scope(scope, r["user_id"], r["session_id"])
            if (r["org"], r["namespace"]) == (org, namespace) and key in ids and kept and inside:
                out.append(r | {"undelivered": list(undelivered) if key == KEY_ID else []})
        return out

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr("server.memory.store.pg_memory.served_key_heads", served_key_heads)
    monkeypatch.setattr(
        "server.memory.store.pg_memory.heads_with_undelivered", heads_with_undelivered
    )
    return calls


async def test_the_authority_heads_take_the_head_from_the_history(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, a reader of the shared set has the head of a row key
    whose authority head is another person's kept version taken from ClickHouse's history,
    as a namespace that never held the kept version gives it, by the same statements on
    each store, and the head check serves the key. The holder's head is the kept version.
    Fails when the authority's heads are read under the whole label condition alone, so the
    row key has no head and the head check drops the key."""

    async def heads(ch: _Local, label: LabelScope) -> tuple[Any, ...]:
        calls = _authority(ch, monkeypatch)
        served_by(ch, label)
        bounds, found, _ = await store.bounds_and_heads(
            ORG, NS, [KEY_ID], V4, scope=WHOLE_NAMESPACE
        )
        verdict = head_verdict(found.get(KEY_ID), bounds.get(KEY_ID), None, START)
        return found, verdict, calls, [sql for sql, _ in ch.sent]

    found, verdict, calls, sent = await heads(_kept(), READER)
    assert {k: h.version for k, h in found.items()} == {KEY_ID: V2}
    assert found[KEY_ID].tombstoned_at is not None and verdict == "serve"
    assert (found, verdict, calls, sent) == await heads(_never(), READER)
    held, _, _, _ = await heads(_kept(), HOLDER)
    assert {k: h.version for k, h in held.items()} == {KEY_ID: V3}


async def test_an_authority_head_the_history_lacks_with_no_delivery_owing_it_gives_no_head(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, an authority head that is another person's kept version
    above every version ClickHouse's history holds, with no delivery owing its memory row,
    gives no head: the history is behind it and what it lacks is not known. Fails when the
    history's newest readable version stands in for it."""
    ch = _store(SHARED_LINE[:1], (KEPT_OVER,))
    _authority(ch, monkeypatch)
    served_by(ch, READER)
    _, found, _ = await store.bounds_and_heads(ORG, NS, [KEY_ID], V4, scope=WHOLE_NAMESPACE)
    assert found == {}


# Under the Postgres authority another person's kept version is the row key's head while
# its own delivery is still owed: the history lacks it, and may lack a shared revision
# below it too. A namespace that never held the kept version holds the row key's newest
# other version as its head. Each case: the history and heads with the kept version, the
# same without it, the revisions the history lacks (the kept head's own among them), and
# the heads and verdict both give.
OWED_KEPT = _revision(V3, KEPT)
WINDOW: dict[str, tuple[Any, ...]] = {
    "a shared version below": (
        ((SHARED_LINE[0],), (KEPT_OVER,)),
        ((SHARED_LINE[0],), (SHARED_LINE[0],)),
        [OWED_KEPT],
        ({KEY_ID: (V1, False)}, "serve"),
    ),
    "a shared write below owed too": (
        ((SHARED_LINE[0],), (KEPT_OVER,)),
        ((SHARED_LINE[0],), (_row(SHADOW, V2, "C", label=LABELLED),)),
        [_revision(V2, LABELLED), OWED_KEPT],
        ({KEY_ID: (V2, False)}, "pending"),
    ),
    "a shared write owed over a version the reader may not read": (
        ((_row(SHADOW, V1, "A", label=OTHER),), (KEPT_OVER,)),
        ((_row(SHADOW, V1, "A", label=OTHER),), (_row(SHADOW, V2, "C", label=LABELLED),)),
        [_revision(V2, LABELLED), OWED_KEPT],
        ({KEY_ID: (V2, False)}, "pending"),
    ),
    "a shared write owed over no history": (
        ((), (KEPT_OVER,)),
        ((), (_row(SHADOW, V2, "C", label=LABELLED),)),
        [_revision(V2, LABELLED), OWED_KEPT],
        ({KEY_ID: (V2, False)}, "pending"),
    ),
    "no other version": (
        ((), (KEPT_OVER,)),
        ((), ()),
        [OWED_KEPT],
        ({}, "drop"),
    ),
}


@pytest.mark.parametrize("case", list(WINDOW))
async def test_a_kept_head_whose_own_delivery_is_owed_is_judged_as_where_it_was_never_written(
    case: str, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, a reader of the shared set whose row key's head is
    another person's kept version still owed to the history gets the head a namespace that
    never held the kept version gives, by the same calls and statements: the history's
    newest version the reader does not leave out, or a newer revision the history lacks,
    which stands whether the reader may read the history's version or not and where the
    history holds no other version. Fails when the key is dropped because the history lacks
    the kept head, when the history's version the reader may not read leaves the row key no
    head over a newer revision, or when a row key with no version in the history gives no
    head over one."""
    kept, never, lacking, expected = WINDOW[case]

    async def judged(ch: _Local) -> tuple[Any, ...]:
        calls = _authority(ch, monkeypatch, lacking)
        served_by(ch, READER)
        bounds, found, _ = await store.bounds_and_heads(
            ORG, NS, [KEY_ID], V4 + 1, scope=WHOLE_NAMESPACE
        )
        verdict = head_verdict(found.get(KEY_ID), bounds.get(KEY_ID), None, START)
        heads = {k: (h.version, h.tombstoned_at is not None) for k, h in found.items()}
        return heads, verdict, calls, [sql for sql, _ in ch.sent]

    answer = await judged(_store(*kept))
    assert answer[:2] == expected
    assert answer == await judged(_store(*never))


async def test_a_reader_of_no_set_of_the_shadow_reads_no_history_head(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader who reads no set of the shadow reads none of its rows: its heads statements
    are those of a scope that holds no kept set, with no history leg, on either authority.
    Fails when a reader of no set of the shadow reads the history for its heads."""
    unread = LabelScope(targets=(NS,), kept={SHADOW: frozenset({KEPT})})

    async def sent(label: LabelScope) -> list[str]:
        ch = served_by(_kept(), label)
        await store.bounds_and_heads(ORG, NS, [KEY_ID], V4, scope=WHOLE_NAMESPACE)
        return [sql for sql, _ in ch.sent]

    ch_sent = await sent(unread)
    assert ch_sent == await sent(LabelScope(targets=(NS,)))
    assert all("memory_versions FINAL" not in sql for sql in ch_sent)
    calls = _authority(_kept(), monkeypatch)
    served_by(_kept(), unread)
    await store.bounds_and_heads(ORG, NS, [KEY_ID], V4, scope=WHOLE_NAMESPACE)
    assert calls == ["served_key_heads"]


async def test_the_authority_serves_a_namespace_head_beside_a_head_from_the_history(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, the authority's head of the key is the namespace's live
    one and the history gives the shadow row key the shared delete; of the two the read
    keeps the served one (`_served_first`), as a namespace that never held the kept version,
    whose authority reads both heads, does, by the same calls and statements. The holder's
    head is the kept version. Fails when the newer of the two heads is taken over the
    served one."""

    async def heads(ch: _Local, label: LabelScope) -> tuple[Any, ...]:
        calls = _authority(ch, monkeypatch)
        served_by(ch, label)
        bounds, found, _ = await store.bounds_and_heads(
            ORG, NS, [KEY_ID], V4 + 1, scope=WHOLE_NAMESPACE
        )
        verdict = head_verdict(found.get(KEY_ID), bounds.get(KEY_ID), None, START)
        return {k: h.version for k, h in found.items()}, verdict, calls, [q for q, _ in ch.sent]

    found, verdict, calls, sent = await heads(_beside(), READER)
    assert found == {KEY_ID: V1} and verdict == "serve"
    assert (found, verdict, calls, sent) == await heads(_beside_never(), READER)
    assert (await heads(_beside(), HOLDER))[0] == {KEY_ID: V4}


# Under the Postgres authority a shared revision below the kept head is still owed, or
# parked: its memory row has not reached ClickHouse, while the kept version written over it
# has, so the history holds the versions around it and stands at the kept head. A
# namespace that never held the kept version holds that revision as its head, which its
# history lacks too. Each case: the history and heads with the kept version, the same
# without it, the revision the history lacks, and the heads and verdict both give.
UNDELIVERED: dict[str, tuple[Any, ...]] = {
    "an owed delete": (
        ((SHARED_LINE[0], KEPT_OVER), (KEPT_OVER,)),
        (SHARED_LINE[:1], (SHARED_LINE[-1],)),
        _revision(V2, LABELLED, deleted=True),
        ({KEY_ID: (V2, True)}, "drop"),
    ),
    "a parked write": (
        ((SHARED_LINE[0], KEPT_OVER), (KEPT_OVER,)),
        (SHARED_LINE[:1], (_row(SHADOW, V2, "C", label=LABELLED),)),
        _revision(V2, LABELLED),
        ({KEY_ID: (V2, False)}, "pending"),
    ),
    "a namespace head beside a delete": (
        ((NAMESPACE_LIVE, SHADOW_LINE[0], KEPT_TOP), (NAMESPACE_LIVE, KEPT_TOP)),
        ((NAMESPACE_LIVE, SHADOW_LINE[0]), (NAMESPACE_LIVE, SHADOW_LINE[-1])),
        _revision(V3, LABELLED, deleted=True),
        ({KEY_ID: (V1, False)}, "serve"),
    ),
    "a write the reader may not read": (
        ((SHARED_LINE[0], KEPT_OVER), (KEPT_OVER,)),
        (SHARED_LINE[:1], (_row(SHADOW, V2, "C", label=OTHER),)),
        _revision(V2, OTHER),
        ({}, "drop"),
    ),
}


@pytest.mark.parametrize("case", list(UNDELIVERED))
async def test_a_revision_the_history_lacks_below_an_authority_kept_head_is_the_head(
    case: str, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, a revision below the kept head that the history lacks
    and the reader does not leave out is newer than the head the history gives the row key,
    and stands for its line, as it does in a namespace that never held the kept version, by
    the same calls and statements: an owed delete drops the key, a parked write answers
    that the history is behind, beside the namespace's live head the served one is kept,
    and one under a set the reader does not read, which is not kept, leaves the row key no
    head. Fails when the history's newest version the request does not leave out stands in
    for it, which serves the shared value after its delete, when only parked revisions are
    read, when it drops the namespace's head beside it, or when one the reader may not read
    stands as the head."""
    kept, never, lacking, expected = UNDELIVERED[case]

    async def judged(ch: _Local) -> tuple[Any, ...]:
        calls = _authority(ch, monkeypatch, [lacking])
        served_by(ch, READER)
        bounds, found, _ = await store.bounds_and_heads(
            ORG, NS, [KEY_ID], V4 + 1, scope=WHOLE_NAMESPACE
        )
        verdict = head_verdict(found.get(KEY_ID), bounds.get(KEY_ID), None, START)
        heads = {k: (h.version, h.tombstoned_at is not None) for k, h in found.items()}
        return heads, verdict, calls, [sql for sql, _ in ch.sent]

    answer = await judged(_store(*kept))
    assert answer[:2] == expected
    assert answer == await judged(_store(*never))


async def test_a_revision_under_the_kept_set_changes_nothing(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revision the history lacks under a kept set the reader does not read, which a
    namespace that never held the kept version lacks too, leaves the head the history gives
    the row key. Fails when every revision of the row key the history lacks stands for its
    line."""
    ch = _kept()
    _authority(ch, monkeypatch, [_revision(V3 - 1, KEPT)])
    served_by(ch, READER)
    bounds, found, _ = await store.bounds_and_heads(ORG, NS, [KEY_ID], V4, scope=WHOLE_NAMESPACE)
    assert {k: h.version for k, h in found.items()} == {KEY_ID: V2}
    assert head_verdict(found.get(KEY_ID), bounds.get(KEY_ID), None, START) == "serve"


# -- the upstream ladder ----------------------------------------------------------------
# The shared version in the namespace and a person's kept version beside it in the shadow,
# under the same identity.
LADDER = (_row(NS, V1, "A"), _row(SHADOW, V2, "B", label=KEPT))
# The history with the kept version, the same without it, the versions a reader of the
# shared set lists, and the kept version's: the kept version beside the shared version in
# the namespace, and over the shared line in the shadow, as the newest version of the
# identity's list under the shadow.
LADDER_SHAPES: dict[str, tuple[tuple[str, ...], tuple[str, ...], list[int], int]] = {
    "beside the namespace's version": (LADDER, LADDER[:1], [V1], V2),
    "over the shadow's line": ((*SHARED_LINE, KEPT_OVER), SHARED_LINE, [V2, V1], V3),
}


async def _ladder(ch: _Local, label: LabelScope, served_by: Any) -> tuple[Any, list[Any]]:
    served_by(ch, label)
    return await upstream.read_ladder(ORG, NS, [KEY], [KEY], WHOLE_NAMESPACE), ch.sent


@pytest.mark.parametrize("shape", list(LADDER_SHAPES))
async def test_the_ladder_leaves_out_another_persons_kept_version(
    shape: str, served_by: Any
) -> None:
    """The upstream rule's ladder, for a reader of the shared set, leaves the kept version
    out and lists the shared versions, as for a namespace that never held the kept version,
    by the same statements. The holder's ladder lists the kept version too. Fails when the
    kept version is judged as the newest version of the identity's list under the shadow,
    where, hidden, it answers that list as missing, the shared line below it with it."""
    kept, never, listed, own = LADDER_SHAPES[shape]
    read, sent = await _ladder(_store(kept, ()), READER, served_by)
    assert [v.version for v in read.versions[KEY]] == listed and read.cut == set()
    assert (read, sent) == await _ladder(_store(never, ()), READER, served_by)
    held, _ = await _ladder(_store(kept, ()), HOLDER, served_by)
    assert [v.version for v in held.versions[KEY]] == [own, *listed]


# The orders a Postgres heads statement may return an identity's heads in, which nothing
# fixes: the namespace's first, or the shadow's.
ORDERS = pytest.mark.parametrize("order", ["ASC", "DESC"], ids=["namespace first", "shadow first"])


def _pg_heads(
    ch: _Local,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    undelivered: Sequence[dict[str, Any]] = (),
    delivered: Sequence[str] = (),
) -> list[str]:
    """Installs the Postgres heads the ladder reads over `ch`'s `loom.memory`, by their
    names in `order`, and the shadow's heads under a kept set with the `undelivered`
    revisions of their row key, and returns the list each read names itself on when it
    runs. The `delivered` versions reach `ch`'s history as the kept heads are read, and
    that read finds them delivered."""
    calls: list[str] = []

    async def heads(keys: Sequence[str]) -> list[dict[str, Any]]:
        sql = f"SELECT * FROM loom.memory FINAL ORDER BY namespace {order}"
        return [r for r in await LocalCH.query_all(ch, sql) if r["memory_key"] in keys]

    async def head_versions_at_keys(
        org: str, namespace: str, keys: Sequence[str], *, scope: Any, label: LabelScope
    ) -> list[dict[str, Any]]:
        calls.append("heads")
        return await heads(keys)

    async def kept_heads_at_keys(
        org: str, shadow: str, keys: Sequence[str], kept_sets: Sequence[int], *, scope: Any
    ) -> list[dict[str, Any]]:
        calls.append("kept heads")
        ch.setup.extend(
            f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {row}" for row in delivered
        )
        return [
            r | {"undelivered": list(undelivered)}
            for r in await heads(keys)
            if r["namespace"] == shadow and int(r["label_set_id"] or 0) in kept_sets
        ]

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr(
        "server.memory.store.pg_memory.head_versions_at_keys", head_versions_at_keys
    )
    monkeypatch.setattr("server.memory.store.pg_memory.kept_heads_at_keys", kept_heads_at_keys)
    return calls


async def _pg_ladder(
    ch: _Local,
    monkeypatch: pytest.MonkeyPatch,
    served_by: Any,
    order: str,
    undelivered: Sequence[dict[str, Any]] = (),
    delivered: Sequence[str] = (),
) -> tuple[Any, ...]:
    """The ladder a reader of the shared set reads over `ch` under the Postgres authority,
    the identities it reports as lagging, the statements it sent and the Postgres reads it
    ran."""
    calls = _pg_heads(ch, monkeypatch, order, undelivered, delivered)
    read, sent = await _ladder(ch, READER, served_by)
    return read, upstream.lagging_ids(read.versions, read.heads), sent, calls


@ORDERS
async def test_a_postgres_kept_head_is_no_head_of_the_ladder(
    order: str, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, the ladder's heads for a reader of the shared set leave
    out another person's kept head, whether the history holds it or its own delivery is
    still owed: the namespace's head stands, and the identity is neither cut nor lagging,
    as for a namespace that never held the kept version, by the same statements and
    Postgres reads. Fails when a kept head is judged as a hidden head, which leaves the
    identity's list under the shadow missing, or when one the history lacks cuts it."""
    never = await _pg_ladder(_store(LADDER[:1], LADDER[:1]), monkeypatch, served_by, order)
    read, lagging, _, calls = never
    assert read.heads == {(NS, KEY_ID): (MEMORY_ID, V1)} and read.cut == set()
    assert lagging == set() and calls == ["kept heads", "heads"]
    assert await _pg_ladder(_store(LADDER, LADDER), monkeypatch, served_by, order) == never
    owed = [_revision(V2, KEPT)]
    kept_owed = await _pg_ladder(_store(LADDER[:1], LADDER), monkeypatch, served_by, order, owed)
    assert kept_owed == never


# Below the kept head, a revision of the shadow's row key that the history lacks, owed or
# parked, and the versions and label sets of the shadow versions the history holds; the
# shadow's head where the kept version was never written is the newest of them. The
# lacking revision alone: the reader reads it, a delete, or may not read it. A parked
# revision below a newer one the history holds, which the reader reads or may not read. An
# owed revision above one it holds.
LADDER_LACKING = {
    "readable": (_revision(V1 + 1, LABELLED, deleted=True), ()),
    "hidden": (_revision(V1 + 1, OTHER), ()),
    "parked below delivered": (_revision(V1 + 1, LABELLED), ((V1 + 2, LABELLED),)),
    "parked below hidden delivered": (_revision(V1 + 1, LABELLED), ((V1 + 2, OTHER),)),
    "owed above delivered": (_revision(V1 + 2, LABELLED), ((V1 + 1, LABELLED),)),
}
# What the reader reads in each, beside the namespace's head: the identity's head under the
# shadow, None where it is hidden, which leaves the list under the shadow missing; the
# listed versions; and whether the identity is lagging.
LADDER_READS: dict[str, tuple[int | None, list[int], bool]] = {
    "readable": (V1 + 1, [V1], True),
    "hidden": (None, [V1], False),
    "parked below delivered": (V1 + 2, [V1 + 2, V1], False),
    "parked below hidden delivered": (None, [V1], False),
    "owed above delivered": (V1 + 2, [V1 + 1, V1], True),
}


@ORDERS
@pytest.mark.parametrize("case", list(LADDER_LACKING))
async def test_a_revision_the_history_lacks_below_a_postgres_kept_head_is_the_ladders_head(
    case: str, order: str, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, the newer of a revision below the kept head that the
    history lacks and the history's newest version below it, each one the reader does not
    leave out, is the identity's head under the shadow, as in a namespace that never held
    the kept version, by the same statements: one the reader reads is reported as lagging
    where the history lacks it, one it may not read leaves the list under the shadow
    missing and the namespace's list standing. One under the kept set changes nothing.
    Fails when the identity is cut where that namespace reports it as lagging, when its
    older shared version stands while a newer one the reader reads has not reached the
    history, or when a revision parked below a newer one the history holds stands in that
    one's place: the identity reads as lagging, or as readable, where that namespace's head
    is the newer one."""
    lacking, held = LADDER_LACKING[case]
    deleted = lacking["tombstoned_at"] is not None
    owed = _row(SHADOW, lacking["version"], "C", label=lacking["label_set_id"], deleted=deleted)
    delivered = {version: _row(SHADOW, version, "D", label=label) for version, label in held}
    head = owed if lacking["version"] > max(delivered, default=0) else delivered[max(delivered)]
    history = (LADDER[0], *delivered.values())
    kept = _store((*history, LADDER[1]), LADDER)
    read, lagging, sent, calls = await _pg_ladder(kept, monkeypatch, served_by, order, [lacking])
    never = _store(history, (LADDER[0], head))
    assert (read, lagging, sent, calls) == await _pg_ladder(
        never, monkeypatch, served_by, order, [lacking]
    )
    shadow_head, listed, behind = LADDER_READS[case]
    heads = {(NS, KEY_ID): (MEMORY_ID, V1)}
    if shadow_head is not None:
        heads[(SHADOW, KEY_ID)] = (MEMORY_ID, shadow_head)
    assert read.heads == heads and read.cut == set()
    assert [v.version for v in read.versions[KEY]] == listed
    assert lagging == ({KEY_ID} if behind else set())
    unread = [_revision(V1 + 1, KEPT)]
    read, lagging, _, _ = await _pg_ladder(
        _store(LADDER, LADDER), monkeypatch, served_by, order, unread
    )
    assert read.heads == {(NS, KEY_ID): (MEMORY_ID, V1)} and read.cut == set()
    assert [v.version for v in read.versions[KEY]] == [V1] and lagging == set()


@ORDERS
async def test_a_namespace_head_the_history_lacks_beside_a_kept_head_reads_as_lagging(
    order: str, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, the namespace's head is a revision the history lacks,
    and beside it the shadow's head is another person's kept version, in whose place the
    history's newest shared version under the shadow stands. Each head is checked under its
    own name, whichever row Postgres returns first, so the identity reads as lagging, as in
    a namespace that never held the kept version, by the same statements. Fails when the
    stand-in, which the history holds, takes the namespace's head's place, or when the
    order the heads come in decides which of them is checked."""
    namespace_head = _row(NS, V1 + 2, "N")
    shared = _row(SHADOW, V1 + 1, "S", label=LABELLED)
    history = (LADDER[0], shared)
    kept = _store((*history, LADDER[1]), (namespace_head, LADDER[1]))
    read, lagging, sent, calls = await _pg_ladder(kept, monkeypatch, served_by, order)
    never = _store(history, (namespace_head, shared))
    assert (read, lagging, sent, calls) == await _pg_ladder(never, monkeypatch, served_by, order)
    stood = {(NS, KEY_ID): (MEMORY_ID, V1 + 2), (SHADOW, KEY_ID): (MEMORY_ID, V1 + 1)}
    assert read.heads == stood and read.cut == set() and lagging == {KEY_ID}
    assert [v.version for v in read.versions[KEY]] == [V1 + 1, V1]


@pytest.mark.parametrize("found", ["none", "another"], ids=["no kept head", "another version"])
async def test_a_kept_head_written_between_the_reads_cuts_its_identity(found: str) -> None:
    """A kept head the heads read finds that the kept heads read before the ladder did not
    find, or found at another version, was written between the two reads, so what the
    history lacked of its row key is not known: its identity reads as cut, its heads under
    neither name changed. Fails when such a head is read as one with nothing standing in
    its place, which leaves the identity's shared versions judged against a history that
    may lack a newer one."""
    pg = upstream_reads.PgHeads({(NS, KEY_ID): (MEMORY_ID, V1)}, set(), {KEY_ID: ("k", V3)})
    seen = {} if found == "none" else {KEY_ID: upstream_reads.KeptHead(("k", V2), None)}
    ladder = upstream_reads.Ladder({KEY: []}, set(), {})
    beside = upstream_reads.heads_beside(NS, pg, seen, ladder)
    assert beside == ({(NS, KEY_ID): (MEMORY_ID, V1)}, set(), {KEY_ID})


@ORDERS
async def test_a_revision_delivered_as_the_kept_heads_are_read_is_in_the_ladder(
    order: str, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, a shared revision below the kept head is owed until the
    kept heads are read, which find it delivered. The ladder, read after them, lists it, and
    it stands in for the kept head: the identity reads as in a namespace whose history and
    head are that revision, by the same statements, listed and not lagging. Fails when the
    ladder is read before the kept heads, where the revision is in neither read and the
    older shared version stands for the identity."""
    shared = _row(SHADOW, V1 + 1, "S", label=LABELLED)
    revision = _row(SHADOW, V1 + 2, "R", label=LABELLED)
    kept = _store((LADDER[0], shared, LADDER[1]), LADDER)
    read, lagging, sent, calls = await _pg_ladder(
        kept, monkeypatch, served_by, order, delivered=[revision]
    )
    never = _store((LADDER[0], shared, revision), (LADDER[0], revision))
    assert (read, lagging, sent, calls) == await _pg_ladder(never, monkeypatch, served_by, order)
    assert [v.version for v in read.versions[KEY]] == [V1 + 2, V1 + 1, V1]
    stood = {(NS, KEY_ID): (MEMORY_ID, V1), (SHADOW, KEY_ID): (MEMORY_ID, V1 + 2)}
    assert read.heads == stood and read.cut == set() and lagging == set()


# The readers of the order case: one that reads a set of the shadow, one that reads none,
# and one that reads a set of it only on its own rows, which a read that names no writer
# does not read, so it is no reader of a set of the shadow there.
ORDER_READERS = {
    "shadow reader": READER,
    "plain reader": LabelScope(targets=(NS,)),
    "own-rows reader": LabelScope(
        targets=(NS,),
        own_only={SHADOW: frozenset({LABELLED})},
        own_actor="human:holder",
        kept={SHADOW: frozenset({KEPT})},
    ),
}


@pytest.mark.parametrize("reader", list(ORDER_READERS))
async def test_the_ladder_reads_the_kept_heads_first_for_a_reader_of_the_shadow(
    reader: str, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, a request that reads a set of the shadow reads the
    shadow's kept heads, with the revisions of their row keys the history lacks, before the
    ladder starts, so a revision delivered between the two reads is in the ladder, and
    reads the other heads beside the ladder. A request that reads no set of the shadow, or
    one only on its own rows, reads no kept heads, and each answers as the others. Fails
    when the kept heads are read beside the ladder, where a revision owed below a kept head
    when the ladder was read and delivered before the kept heads were read is in neither,
    when the other heads wait for the ladder, or when a reader of the shadow's rows on its
    own rows alone sends the kept heads statement, which can find nothing for it."""
    events: list[str] = []

    def step(name: str, answer: Any) -> Any:
        async def read(*_: Any, **__: Any) -> Any:
            events.append(name)
            await asyncio.sleep(0)
            events.append(f"{name} done")
            return answer

        return read

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr(upstream_reads, "pg_kept_heads", step("kept", {}))
    ladder = upstream_reads.Ladder({KEY: []}, set(), {})
    monkeypatch.setattr(upstream_reads, "ladder_versions", step("ladder", ladder))
    heads = upstream_reads.PgHeads({}, set(), {})
    monkeypatch.setattr(upstream_reads, "pg_head_versions", step("heads", heads))
    served_by(_store((), ()), ORDER_READERS[reader])
    read = await upstream.read_ladder(ORG, NS, [KEY], [KEY], WHOLE_NAMESPACE)
    shadow = reader == "shadow reader"
    assert events[:2] == (["kept", "kept done"] if shadow else ["ladder", "heads"])
    assert ("kept" in events) == shadow
    assert events.index("heads") < events.index("ladder done")
    assert read == upstream.KeysRead({KEY: []}, set(), {})
