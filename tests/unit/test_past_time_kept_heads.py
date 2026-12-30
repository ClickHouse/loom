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
Where the history does not hold the stored head's own version the history is behind it, and
the row key gives no head, as before: nothing the history may lack is served.

A defect these fail on: a heads statement that reads the stored head under the whole label
condition alone, so another person's kept version leaves the row key with no head and the
head check drops the key at every bound; one that takes the head from the history for a
head the request reads, or past a hidden version that is not kept; or one that serves the
history's newest readable version while the history is behind the stored head.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import past_time
from server.memory.app.past_time import ReadRule, head_verdict
from server.memory.domain.temporal_sql import served_statuses
from server.memory.store import past_time as store
from server.memory.store.past_time import HeadFilters, ScopeQuery
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH
from tests.unit.test_past_time_kept_versions import (
    HOLDER,
    IDENTITY,
    KEPT,
    KEY,
    KEY_ID,
    LABELLED,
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


# -- Postgres authority -----------------------------------------------------------------
# The authority's heads are played by the rows of `loom.memory` on clickhouse-local, read
# as the authority's two head reads read them.


def _wildcard_order(row: dict[str, Any]) -> tuple[bool, int, Any]:
    """`reads.WILDCARD_KEY_ORDER` over a fetched row."""
    served = row["tombstoned_at"] is None and row["status"] in served_statuses()
    return served, int(row["version"]), row["created_at"]


def _authority(ch: _Local, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Installs the authority's head reads over `ch`'s `loom.memory`, and returns the list
    each of them names itself on when it runs."""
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

    async def label_heads_by_identity_keys(
        keys: Sequence[Any], *, include_tombstoned: bool = False
    ) -> dict[Any, dict[str, Any]]:
        calls.append("label_heads_by_identity_keys")
        rows = {
            (
                r["org"],
                r["namespace"],
                r["agent"],
                r["user_id"],
                r["session_id"],
                r["memory_key"],
            ): r
            for r in await heads()
        }
        return {key: rows[key] for key in keys if key in rows}

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr("server.memory.store.pg_memory.served_key_heads", served_key_heads)
    monkeypatch.setattr(
        "server.memory.store.pg_memory.label_heads_by_identity_keys", label_heads_by_identity_keys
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


async def test_an_authority_head_the_history_lacks_gives_no_head(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, an authority head that is another person's kept version
    above every version ClickHouse's history holds gives no head: the history is behind it.
    Fails when the history's newest readable version stands in for it."""
    ch = _store(SHARED_LINE[:1], (KEPT_OVER,))
    _authority(ch, monkeypatch)
    served_by(ch, READER)
    _, found, _ = await store.bounds_and_heads(ORG, NS, [KEY_ID], V4, scope=WHOLE_NAMESPACE)
    assert found == {}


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
