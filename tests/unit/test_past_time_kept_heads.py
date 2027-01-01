"""A read of memory at a past time takes the head of a row key whose newest row is another
person's kept version from the history, on clickhouse-local against the production tables.

A labelled shared version of a key lies in the derived shadow under the key's identity and
is deleted. A person then keeps a version of the key under the same identity, which is the
row key's newest row and so its stored head in `loom.memory`. A reader of the shared set,
who does not read the kept set, has that row key's head taken from the history: its newest
version the request does not leave out (`label_scope.unkept_and`), judged under the whole
label condition. The reader then gets the answer a namespace that never held the kept
version gives, by the same statements: by key (`memory.get`) at every bound, before the
delete and after it, in a list (`memory.list`), in a search (`memory.search`), in the guards
of a history (`memory.history`) and in the changes and their counts (`memory.changes`), and
in a capped shadow whose sets are stored in ClickHouse. The holder of the kept version is
served it. Where the history does not hold the stored head's own version, the history is
behind it, and the row key gives no head: nothing the history may lack is served. A head
taken from the history beside the namespace's own head is judged under its own name, as any
name's head is. Under the Postgres authority a read by key checks the authority's heads
under the whole condition, and the changes read the stored heads under it too, so both
leave the key out. The upstream rule's ladder leaves the kept version out too, over the
shadow's line or in its middle, before it judges the identity's list under the shadow, and
so does the read of its kind states.

A defect these fail on: a heads statement that reads the stored head under the whole label
condition alone, so another person's kept version leaves the row key with no head and the
head check drops the key at every bound; one that takes the head from the history for a
head the request reads, or past a hidden version that is not kept; one that serves the
history's newest readable version while the history is behind the stored head; a change
read that takes the head from the history under the Postgres authority, where a read by
key does not; or a ladder that answers the identity's list under the shadow as missing, or
cuts it, on another person's kept version, or whose kind states count that version among
an identity's newest.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import past_time, upstream
from server.memory.app.past_time import ReadRule
from server.memory.store import past_time as store
from server.memory.store import upstream_reads
from server.memory.store.history import HistoryVersion
from server.memory.store.past_time import HeadFilters, ScopeQuery
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.test_past_time_kept_versions import (
    CAPPED_HOLDER,
    CAPPED_KEPT,
    CAPPED_LABELLED,
    CAPPED_READER,
    HOLDER,
    IDENTITY,
    KEPT,
    KEPT_ENTRIES,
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
    SHARED_ENTRIES,
    START,
    V1,
    V2,
    V3,
    V4,
    _at,
    _capped_store,
    _changes,
    _changes_query,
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


# The shared version in the shadow, live, and a person's kept version over it under the
# same row key, its stored head: a search serves no key deleted since the version it
# matched.
SHARED_LIVE = _row(SHADOW, V1, "A", label=LABELLED)
KEPT_ABOVE = _row(SHADOW, V2, "B", label=KEPT)


async def _searched(ch: _Local, label: LabelScope, sha: str, served_by: Any) -> tuple[Any, ...]:
    """What a search at a bound after both versions serves `label` of the key it ranked at
    the version of `sha`, and the statements it sent."""
    served_by(ch, label)
    read = await past_time.read_ranked(
        ORG,
        NS,
        _at(V4),
        [(KEY_ID, sha)],
        limit=5,
        stated_dates_only=False,
        rule=ReadRule(SERVED, None, expiry_applies=True),
        matches=lambda _row: True,
        horizon_s=None,
    )
    return read, ch.sent


async def test_a_search_serves_the_shared_version_under_a_kept_head(served_by: Any) -> None:
    """A search serves a reader of the shared set the shared version it ranked, as a
    namespace that never held the kept version serves it, by the same statements; the
    holder is served the kept version. Fails when the kept version's hidden head drops the
    ranked key."""
    kept = _store((SHARED_LIVE, KEPT_ABOVE), (KEPT_ABOVE,))
    read, sent = await _searched(kept, READER, "a" * 64, served_by)
    never = _store((SHARED_LIVE,), (SHARED_LIVE,))
    assert (read, sent) == await _searched(never, READER, "a" * 64, served_by)
    row = read.served[KEY_ID].row
    assert row is not None and row.version == V1
    held, _ = await _searched(
        _store((SHARED_LIVE, KEPT_ABOVE), (KEPT_ABOVE,)), HOLDER, "b" * 64, served_by
    )
    row = held.served[KEY_ID].row
    assert row is not None and row.version == V2


def _listed(version: int, *, deleted: bool = False) -> HistoryVersion:
    """A version of the shared line in the shadow as `memory.history` lists it."""
    at = datetime.fromtimestamp(version // 1_000_000_000, UTC).replace(tzinfo=None)
    return HistoryVersion.from_row(
        {
            "memory_id": MEMORY_ID,
            "namespace": SHADOW,
            "version": version,
            "value": "" if deleted else "A",
            "agent": "a",
            "source_class": "",
            "created_at": datetime(2026, 1, 1),
            "tombstoned_at": at if deleted else None,
        }
    )


async def test_a_history_lists_the_shared_line_under_a_kept_head(served_by: Any) -> None:
    """`memory.history` lists the shared line's versions for a reader of the shared set, as
    for a namespace that never held the kept version, by the same statements, and its
    current life began where that namespace's did. Fails when the kept version's hidden
    head hides the key."""
    listed = [_listed(V1), _listed(V2, deleted=True)]

    async def guard(ch: _Local, label: LabelScope) -> tuple[past_time.HistoryGuard, list[Any]]:
        served_by(ch, label)
        guarded = await past_time.history_guard(ORG, NS, KEY, listed, int(START.timestamp()))
        return guarded, ch.sent

    reader, sent = await guard(_kept(), READER)
    assert reader.hidden == frozenset() and not reader.hides(listed[0])
    assert (reader, sent) == await guard(_never(), READER)
    assert (await guard(_kept(), HOLDER))[0].hidden == frozenset()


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


@pytest.mark.parametrize("window", list(CHANGE_WINDOWS))
async def test_under_postgres_the_changes_and_a_read_by_key_both_leave_the_key_out(
    window: str, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority a read by key checks the authority's heads, read under
    the whole condition (`pg_memory.key_heads_by_name`; the stub answers the heads the
    reader may read, and the kept version is the only head; no erasure is running, which
    the authority's ledger would say): the shadow adds nothing, so the key answers as one
    that never existed at both ends of the window. `memory.changes` and its counts read
    the stored heads under the whole condition there too, so they list no change of the
    key, and a page, the counts and a read by key agree. Fails when the change statement
    takes the head from the history under the Postgres authority as on ClickHouse: it then
    lists a write or a delete of a key every read by key answers as never written."""
    (since, until), _ = CHANGE_WINDOWS[window]
    monkeypatch.setattr("server.core.pg.enabled", lambda: True)

    async def readable_heads(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    monkeypatch.setattr("server.memory.store.pg_memory.key_heads_by_name", readable_heads)
    monkeypatch.setattr(past_time, "_fence", no_erasure)
    ch = served_by(_kept(), READER)
    for bound in (since, until):
        read = await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(bound), admitted=True)
        assert read.answers[KEY].dropped
    page, counts, _ = await _changes(ch, _changes_query(since, until))
    assert (page.keys, counts) == ([], {})


async def test_a_head_the_history_lacks_gives_no_head(served_by: Any) -> None:
    """The history holds the shared version alone: neither the delete nor the kept version
    over it reached it. The kept head stands above every version the history holds, so the
    history is behind the row key, and the row key gives no head: the reader is served
    nothing. Fails when the history's newest readable version is taken as the head whatever
    the history lacks, which serves a value a delete the history lacks may have removed."""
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
    """The heads leg reads the namespace's live head under its name and takes the shadow
    row key's head, the shared delete, from the history under the shadow's, as a namespace
    that never held the kept version reads them, and the read by key answers as it does
    there, by the same statements. The holder's shadow head is the kept version. Fails when
    the taken head is missing, lands under another name, or is not the history's newest
    version the request does not leave out."""

    async def heads(ch: _Local, label: LabelScope) -> dict[Any, dict[str, int]]:
        served_by(ch, label)
        _, found, _ = await store.bounds_and_heads(
            ORG, NS, [KEY_ID], V4 + 1, scope=WHOLE_NAMESPACE, ch=ch
        )
        return {k: {name: h.version for name, h in named.items()} for k, named in found.items()}

    expected = {KEY_ID: {NS: V1, SHADOW: V3}}
    assert await heads(_beside(), READER) == expected == await heads(_beside_never(), READER)
    assert await heads(_beside(), HOLDER) == {KEY_ID: {NS: V1, SHADOW: V4}}
    read, sent = await _read(_beside(), READER, V4, served_by)
    absent, sent_absent = await _read(_beside_never(), READER, V4, served_by)
    assert not read.answers[KEY].dropped
    assert (read, sent) == (absent, sent_absent)


# The shared line under a capped shadow's labelled set, and a person's kept version over it
# under a kept set past the cap, where the shadow's sets are stored in ClickHouse.
CAPPED_LINE = (
    _row(SHADOW, V1, "A", label=CAPPED_LABELLED, entries=SHARED_ENTRIES),
    _row(SHADOW, V2, "A", label=CAPPED_LABELLED, entries=SHARED_ENTRIES, deleted=True),
)
CAPPED_KEPT_OVER = _row(SHADOW, V3, "B", label=CAPPED_KEPT, entries=KEPT_ENTRIES)


@pytest.mark.parametrize("bound", [V1, V4], ids=["v1", "v4"])
async def test_a_capped_shadows_kept_set_past_its_cut_over_the_line_is_no_head(
    bound: int, served_by: Any
) -> None:
    """A capped shadow whose sets are stored in ClickHouse holds a person's kept version
    past the cut, stored over the shared line: the term reads the kept sets the reader does
    not hold from `loom.label_sets`, in the heads' subquery too, so the reader gets the
    answer of a namespace that never held the kept version, by the same statements, the
    shared value before the delete and the delete after it; the person reads the kept
    version. Fails when the heads read the kept version as the row key's hidden head: the
    key then answers as one that never existed."""
    kept = _capped_store((*CAPPED_LINE, CAPPED_KEPT_OVER), (CAPPED_KEPT_OVER,))
    read, sent = await _read(kept, CAPPED_READER, bound, served_by)
    never = _capped_store(CAPPED_LINE, (CAPPED_LINE[-1],))
    answer = read.answers[KEY]
    assert not answer.dropped and answer.serves_value == (bound == V1)
    assert (read, sent) == await _read(never, CAPPED_READER, bound, served_by)
    holder = _capped_store((*CAPPED_LINE, CAPPED_KEPT_OVER), (CAPPED_KEPT_OVER,))
    held = (await _read(holder, CAPPED_HOLDER, bound, served_by))[0].answers[KEY]
    assert held.row is not None and held.row.value == ("A" if bound == V1 else "B")


# -- the upstream ladder ----------------------------------------------------------------
# The shared version in the namespace and a person's kept version beside it in the shadow,
# under the same identity.
LADDER = (_row(NS, V1, "A"), _row(SHADOW, V2, "B", label=KEPT))
# The shadow's line with a person's kept version between its two shared versions.
MID_LINE = (
    _row(SHADOW, V1, "A", label=LABELLED),
    _row(SHADOW, V2, "B", label=KEPT),
    _row(SHADOW, V3, "C", label=LABELLED),
)
# The history with the kept version, the same without it, the versions a reader of the
# shared set lists, and those the holder lists: the kept version beside the shared version
# in the namespace, over the shared line in the shadow, as the newest version of the
# identity's list under the shadow, and in the middle of that line.
LADDER_SHAPES: dict[str, tuple[tuple[str, ...], tuple[str, ...], list[int], list[int]]] = {
    "beside the namespace's version": (LADDER, LADDER[:1], [V1], [V2, V1]),
    "over the shadow's line": ((*SHARED_LINE, KEPT_OVER), SHARED_LINE, [V2, V1], [V3, V2, V1]),
    "in the middle of the shadow's line": (
        MID_LINE,
        (MID_LINE[0], MID_LINE[2]),
        [V3, V1],
        [V3, V2, V1],
    ),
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
    kept version is judged among the identity's list under the shadow: as its newest
    version, hidden, it answers that list as missing, the shared line below it with it, and
    in the middle of the line it cuts the identity below it."""
    kept, never, listed, held_listed = LADDER_SHAPES[shape]
    read, sent = await _ladder(_store(kept, ()), READER, served_by)
    assert [v.version for v in read.versions[KEY]] == listed and read.cut == set()
    assert (read, sent) == await _ladder(_store(never, ()), READER, served_by)
    held, _ = await _ladder(_store(kept, ()), HOLDER, served_by)
    assert [v.version for v in held.versions[KEY]] == held_listed


# The shadow's line of refuted hypotheses, and a person's kept one over it.
KIND_LINE = tuple(
    _row(SHADOW, version, "H", label=LABELLED, kind="hypothesis", tags=("kind-status:refuted",))
    for version in (V1, V2)
)
KIND_KEPT = _row(SHADOW, V3, "K", label=KEPT, kind="hypothesis", tags=("kind-status:refuted",))


async def test_the_ladders_kind_states_leave_out_another_persons_kept_version(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the ladder one version long, a reader of the shared set lists the newest shared
    hypothesis under the shadow, with its state, as a namespace that never held the
    person's kept hypothesis over it lists it, by the same statements: the states read
    takes each identity's newest kind versions less the kept ones, as the ladder does, so
    it holds the state of every kind version the ladder lists. The holder lists the kept
    hypothesis with its state. Fails when the states read counts the kept version among
    its newest: the one state it reads is the kept version's, and the listed version
    carries none."""
    monkeypatch.setattr(upstream_reads, "LADDER_VERSIONS", 1)
    read, sent = await _ladder(_store((*KIND_LINE, KIND_KEPT), ()), READER, served_by)
    assert [(v.version, v.state) for v in read.versions[KEY]] == [(V2, "refuted")]
    assert (read, sent) == await _ladder(_store(KIND_LINE, ()), READER, served_by)
    held, _ = await _ladder(_store((*KIND_LINE, KIND_KEPT), ()), HOLDER, served_by)
    assert [(v.version, v.state) for v in held.versions[KEY]] == [(V3, "refuted")]
