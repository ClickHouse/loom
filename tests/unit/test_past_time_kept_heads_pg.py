"""Under the Postgres authority, a read of memory at a past time takes the head of a shadow
row key whose authority head is another person's kept version from ClickHouse's history, on
clickhouse-local against the production tables, with the authority's head reads played by
the rows of `loom.memory` there.

The histories are those of `test_past_time_kept_heads`: a labelled shared version of a key
in the derived shadow, then a person's kept version over it under the same identity, which
is the row key's head. A reader of the shared set, who does not read the kept set, gets the
head a namespace that never held the kept version gives, by the same calls and statements:
the history's newest version the reader does not leave out, checked against the authority
head's version, or a newer revision of the row key the history lacks, owed or parked. The
change read and its counts list what a read by key serves, and a list lists the key as that
namespace lists it. The upstream rule's ladder puts the same stand-in in place of the kept
head, and reads the kept heads before the ladder.

A defect these fail on: the authority's heads read under the whole label condition alone,
so the row key has no head and the key is dropped where the reader reads the shared line;
a change read that lists the key where a read by key drops it, or the reverse; statements
or authority reads that depend on whether the shadow holds a kept head; a history head
served over a revision the history lacks, a delete among them; or a ladder that leaves the
identity's shared line under the shadow missing, cuts it, or misses a revision delivered
between its reads.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, row_in_read_scope
from server.memory.api.models_temporal import MemoryChangesInput
from server.memory.app import changes, past_time, upstream
from server.memory.store import past_time as store
from server.memory.store import pg_memory, upstream_reads
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH
from tests.unit.test_past_time_kept_heads import (
    CHANGE_WINDOWS,
    KEPT_OVER,
    KEPT_TOP,
    LADDER,
    NAMESPACE_LIVE,
    SHADOW_LINE,
    SHARED_LINE,
    _beside,
    _beside_never,
    _kept,
    _ladder,
    _never,
)
from tests.unit.test_past_time_kept_versions import (
    _COLUMNS,
    HOLDER,
    IDENTITY,
    KEPT,
    KEPT_HISTORIES,
    KEPT_LIVE,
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
    _Local,
    _row,
    _store,
    _timed,
    _with_kept,
    _without_kept,
)
from tests.unit.test_past_time_kept_versions import served_by as served_by  # the fixture

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
]


def _revision(version: int, label: int, *, deleted: bool = False) -> dict[str, Any]:
    """A revision of the shadow row key whose memory row the history lacks, owed or parked,
    as `pg_memory.heads_with_undelivered` reads it from the journal: written at `_row`'s
    time, deleted at its version's second, its times a stored row's text."""
    deleted_at = datetime.fromtimestamp(version // 1_000_000_000, UTC).replace(tzinfo=None)
    return {
        "label_set_id": label,
        "input_namespaces": None,
        "reach_removed": None,
        "actor": "",
        "memory_id": MEMORY_ID,
        "version": version,
        "status": "active",
        "created_at": "2026-01-01T00:00:00",
        "tombstoned_at": deleted_at.isoformat() if deleted else None,
        "expires_at": None,
    }


async def _stored(ch: LocalCH | KeptCH, order: str = "ASC") -> list[dict[str, Any]]:
    """The rows of `ch`'s `loom.memory`, each name's newest, by namespace in `order`, read
    past the statements `ch` keeps, with their times as the server's client answers them."""
    sql = f"SELECT * FROM loom.memory FINAL ORDER BY namespace {order}"
    if isinstance(ch, KeptCH):
        return await KeptCH.query_all(ch, sql)
    return [{k: _timed(v) for k, v in r.items()} for r in await LocalCH.query_all(ch, sql)]


def _key_of(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return (row["agent"], row["user_id"], row["session_id"], row["memory_key"])


def _authority(
    ch: LocalCH | KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    undelivered: Sequence[dict[str, Any]] = (),
    written: Sequence[str] = (),
) -> list[str]:
    """Installs the authority's three head reads over `ch`'s `loom.memory`, the shadow's
    row key of `KEY_ID` with the `undelivered` revisions, and its journal's read, which
    lost no version (`held_everything`), for the past-time store alone, so the erasure
    fence and the other reads stay on clickhouse-local, and returns the list each head read
    names itself on when it runs. The heads `written` are stored once the kept heads are
    read, as writes committed between that read and the others."""
    calls: list[str] = []

    async def key_heads_by_name(
        org: str, ids: Sequence[Any], *, label: LabelScope, scope: Any
    ) -> dict[Any, dict[str, Any]]:
        calls.append("key_heads_by_name")
        return {
            (r["namespace"], _key_of(r)): r
            for r in await _stored(ch)
            if _key_of(r) in ids
            and row_in_read_scope(scope, r["user_id"], r["session_id"])
            and label_scope.admits(r, label, table="loom.memory")
        }

    async def heads_with_undelivered(
        org: str, namespace: str, ids: Sequence[Any], kept_sets: Sequence[int], *, scope: Any
    ) -> list[dict[str, Any]]:
        calls.append("heads_with_undelivered")
        found = [
            r | {"undelivered": list(undelivered) if _key_of(r) == KEY_ID else []}
            for r in await _stored(ch)
            if (r["org"], r["namespace"]) == (org, namespace)
            and _key_of(r) in ids
            and int(r["label_set_id"] or 0) in kept_sets
            and row_in_read_scope(scope, r["user_id"], r["session_id"])
        ]
        if written:
            assert isinstance(ch, LocalCH)
            ch.setup.extend(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {r}" for r in written)
        return found

    async def head_versions_at_keys(
        org: str, namespace: str, keys: Sequence[str], *, scope: Any, label: LabelScope
    ) -> list[dict[str, Any]]:
        calls.append("head_versions_at_keys")
        return [
            r
            for r in await _stored(ch)
            if r["org"] == org
            and r["namespace"] in (namespace, naming.shadow_of(namespace))
            and r["memory_key"] in keys
            and row_in_read_scope(scope, r["user_id"], r["session_id"])
        ]

    monkeypatch.setattr(store, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr("server.memory.store.pg_memory.key_heads_by_name", key_heads_by_name)
    monkeypatch.setattr(
        "server.memory.store.pg_memory.heads_with_undelivered", heads_with_undelivered
    )
    monkeypatch.setattr(
        "server.memory.store.pg_memory.head_versions_at_keys", head_versions_at_keys
    )
    monkeypatch.setattr("server.memory.store.pg_memory.held_revisions", held_everything)
    return calls


async def held_everything(org: str, keys: Iterable[Any]) -> dict[Any, pg_memory.Held]:
    """The authority's journal read where it lost no version: each row key may lack any
    version only through a drop (`test_past_time_lost_versions_pg` loses some)."""
    return {key: pg_memory.Held(2**64 - 1, frozenset()) for key in keys}


def _verdict(bounds: dict[Any, Any], heads: dict[Any, Any]) -> str:
    """The head check of the head a read by key serves of `KEY_ID`, under its own name."""
    picked = past_time.served_head(heads.get(KEY_ID, {}), START)
    if picked is None:
        return past_time.head_verdict(None, None, None, START)
    name, head = picked
    return past_time.head_verdict(head, bounds.get(KEY_ID, {}).get(name), None, START)


async def _judged(
    ch: _Local,
    label: LabelScope,
    served_by: Any,
    monkeypatch: pytest.MonkeyPatch,
    undelivered: Sequence[dict[str, Any]] = (),
    written: Sequence[str] = (),
) -> tuple[Any, ...]:
    """Each name's head of `KEY_ID` as its version and whether it is deleted, the verdict of
    the one a read by key serves, the authority's reads and the statements sent, with the
    heads `written` between the kept heads' read and the others."""
    calls = _authority(ch, monkeypatch, undelivered, written)
    served_by(ch, label)
    bounds, found, _ = await store.bounds_and_heads(
        ORG, NS, [KEY_ID], V4 + 1, scope=WHOLE_NAMESPACE
    )
    heads = {
        key: {name: (h.version, h.tombstoned_at is not None) for name, h in named.items()}
        for key, named in found.items()
    }
    return heads, _verdict(bounds, found), calls, [sql for sql, _ in ch.sent]


async def test_the_authority_heads_take_the_head_from_the_history(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader of the shared set has the head of a row key whose authority head is another
    person's kept version taken from ClickHouse's history, as a namespace that never held
    the kept version gives it, by the same calls and statements, and the head check serves
    the key. The holder's head is the kept version. Fails when the authority's heads are
    read under the whole label condition alone, so the row key has no head and the head
    check drops the key."""
    read = await _judged(_kept(), READER, served_by, monkeypatch)
    assert read[:2] == ({KEY_ID: {SHADOW: (V2, True)}}, "serve")
    assert read[2] == ["heads_with_undelivered", "key_heads_by_name", "head_versions_at_keys"]
    assert read == await _judged(_never(), READER, served_by, monkeypatch)
    held = await _judged(_kept(), HOLDER, served_by, monkeypatch)
    assert held[:2] == ({KEY_ID: {SHADOW: (V3, False)}}, "serve")


async def test_an_authority_head_the_history_lacks_with_no_delivery_owing_it_gives_no_head(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An authority head that is another person's kept version above every version
    ClickHouse's history holds, with no delivery owing its memory row, gives no head: the
    history is behind the authority head's version, and what it lacks is not known. Fails
    when the history's newest readable version stands in for it."""
    heads, verdict, _, _ = await _judged(
        _store(SHARED_LINE[:1], (KEPT_OVER,)), READER, served_by, monkeypatch
    )
    assert (heads, verdict) == ({}, "drop")


async def test_a_kept_head_written_over_between_the_reads_gives_no_head(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another person's kept version (V3) is the row key's authority head when the kept
    heads are read. Before the authority's heads are read, another kept version (V4) is
    stored over it, so the last read finds the row key's kept head at another version. The
    row key gives no head under the shadow, and the head check drops the key, as the ladder
    cuts such an identity: the read cannot tell this from a shared revision committed
    between the reads with a kept version over it, whose line the history lacks and the
    kept heads' read never saw, so it gives no head rather than the history's. A namespace
    that never held the kept versions would take the history's shared delete (V2) as the
    head here. Fails when the kept head the last read finds is not compared with the one
    the first read saw, so the shared delete is served."""
    over = _row(SHADOW, V4, "C", label=KEPT)
    heads, verdict, calls, _ = await _judged(
        _kept(), READER, served_by, monkeypatch, written=[over]
    )
    assert (heads, verdict) == ({}, "drop")
    assert calls == ["heads_with_undelivered", "key_heads_by_name", "head_versions_at_keys"]


# Another person's kept version is the row key's authority head while its own delivery is
# still owed: the history lacks it, and may lack a shared revision below it too. A namespace
# that never held the kept version holds the row key's newest other version as its head.
# Each case: the history and heads with the kept version, the same without it, the
# revisions the history lacks (the kept head's own among them), and the heads and verdict
# both give.
OWED_KEPT = _revision(V3, KEPT)
OWED: dict[str, tuple[Any, ...]] = {
    "a shared version below": (
        ((SHARED_LINE[0],), (KEPT_OVER,)),
        ((SHARED_LINE[0],), (SHARED_LINE[0],)),
        [OWED_KEPT],
        ({KEY_ID: {SHADOW: (V1, False)}}, "serve"),
    ),
    "a shared write below owed too": (
        ((SHARED_LINE[0],), (KEPT_OVER,)),
        ((SHARED_LINE[0],), (_row(SHADOW, V2, "C", label=LABELLED),)),
        [_revision(V2, LABELLED), OWED_KEPT],
        ({KEY_ID: {SHADOW: (V2, False)}}, "pending"),
    ),
    "a shared write owed over a version the reader may not read": (
        ((_row(SHADOW, V1, "A", label=OTHER),), (KEPT_OVER,)),
        ((_row(SHADOW, V1, "A", label=OTHER),), (_row(SHADOW, V2, "C", label=LABELLED),)),
        [_revision(V2, LABELLED), OWED_KEPT],
        ({KEY_ID: {SHADOW: (V2, False)}}, "pending"),
    ),
    "a shared write owed over no history": (
        ((), (KEPT_OVER,)),
        ((), (_row(SHADOW, V2, "C", label=LABELLED),)),
        [_revision(V2, LABELLED), OWED_KEPT],
        ({KEY_ID: {SHADOW: (V2, False)}}, "pending"),
    ),
    "no other version": (((), (KEPT_OVER,)), ((), ()), [OWED_KEPT], ({}, "drop")),
}


@pytest.mark.parametrize("case", list(OWED))
async def test_a_kept_head_whose_own_delivery_is_owed_is_judged_as_where_it_was_never_written(
    case: str, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader of the shared set whose row key's authority head is another person's kept
    version still owed to the history gets the head a namespace that never held the kept
    version gives, by the same calls and statements: the history's newest version the reader
    does not leave out, or a newer revision the history lacks, which stands whether the
    reader may read the history's version or not and where the history holds no other
    version. Fails when the key is dropped because the history lacks the kept head, when the
    history's version the reader may not read leaves the row key no head over a newer
    revision, or when a row key with no version in the history gives no head over one."""
    kept, never, lacking, expected = OWED[case]
    read = await _judged(_store(*kept), READER, served_by, monkeypatch, lacking)
    assert read[:2] == expected
    assert read == await _judged(_store(*never), READER, served_by, monkeypatch, lacking)


async def test_a_reader_of_no_set_of_the_shadow_reads_no_history_head(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader who reads no set of the shadow reads none of its rows: it sends the
    statements of a scope that holds no kept set, with no history leg, and reads no kept
    head from the authority. Fails when such a reader reads the history or the journal for
    its heads."""
    unread = LabelScope(targets=(NS,), kept={SHADOW: frozenset({KEPT})})
    read = await _judged(_kept(), unread, served_by, monkeypatch)
    assert read[2] == ["key_heads_by_name"]
    assert all("memory_versions FINAL" not in sql for sql in read[3])
    assert read == await _judged(_kept(), LabelScope(targets=(NS,)), served_by, monkeypatch)


async def test_the_authority_judges_a_namespace_head_beside_a_head_from_the_history(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The authority's head of the key under the namespace is live, and the history gives
    the shadow row key the shared delete; each is its name's head, and the read by key
    serves the live one, as in a namespace that never held the kept version, whose
    authority reads both heads, by the same calls and statements. The holder's shadow head
    is the kept version. Fails when the head taken from the history lands under another
    name or is not the history's newest version the reader does not leave out."""
    read = await _judged(_beside(), READER, served_by, monkeypatch)
    assert read[:2] == ({KEY_ID: {NS: (V1, False), SHADOW: (V3, True)}}, "serve")
    assert read == await _judged(_beside_never(), READER, served_by, monkeypatch)
    held = await _judged(_beside(), HOLDER, served_by, monkeypatch)
    assert held[0] == {KEY_ID: {NS: (V1, False), SHADOW: (V4, False)}}


# A shared revision below the kept head is still owed, or parked: its memory row has not
# reached ClickHouse, while the kept version written over it has, so the history holds the
# versions around it and stands at the kept head. A namespace that never held the kept
# version holds that revision as its head, which its history lacks too. Each case: the
# history and heads with the kept version, the same without it, the revision the history
# lacks, and the heads and verdict both give.
UNDELIVERED: dict[str, tuple[Any, ...]] = {
    "an owed delete": (
        ((SHARED_LINE[0], KEPT_OVER), (KEPT_OVER,)),
        (SHARED_LINE[:1], (SHARED_LINE[-1],)),
        _revision(V2, LABELLED, deleted=True),
        ({KEY_ID: {SHADOW: (V2, True)}}, "drop"),
    ),
    "a parked write": (
        ((SHARED_LINE[0], KEPT_OVER), (KEPT_OVER,)),
        (SHARED_LINE[:1], (_row(SHADOW, V2, "C", label=LABELLED),)),
        _revision(V2, LABELLED),
        ({KEY_ID: {SHADOW: (V2, False)}}, "pending"),
    ),
    "a namespace head beside a delete": (
        ((NAMESPACE_LIVE, SHADOW_LINE[0], KEPT_TOP), (NAMESPACE_LIVE, KEPT_TOP)),
        ((NAMESPACE_LIVE, SHADOW_LINE[0]), (NAMESPACE_LIVE, SHADOW_LINE[-1])),
        _revision(V3, LABELLED, deleted=True),
        ({KEY_ID: {NS: (V1, False), SHADOW: (V3, True)}}, "serve"),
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
    """A revision below the kept head that the history lacks and the reader does not leave
    out is newer than the head the history gives the row key, and stands for its line, as
    it does in a namespace that never held the kept version, by the same calls and
    statements: an owed delete drops the key, a parked write answers that the history is
    behind, beside the namespace's live head the live one is served, and one under a set
    the reader does not read, which is not kept, leaves the row key no head. Fails when the
    history's newest version the reader does not leave out stands in for it, which serves
    the shared value after its delete, when it drops the namespace's head beside it, or
    when one the reader may not read stands as the head."""
    kept, never, lacking, expected = UNDELIVERED[case]
    read = await _judged(_store(*kept), READER, served_by, monkeypatch, [lacking])
    assert read[:2] == expected
    assert read == await _judged(_store(*never), READER, served_by, monkeypatch, [lacking])


async def test_a_revision_under_the_kept_set_changes_nothing(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revision the history lacks under a kept set the reader does not read, which a
    namespace that never held the kept version lacks too, leaves the head the history gives
    the row key. Fails when every revision of the row key the history lacks stands for its
    line."""
    heads, verdict, _, _ = await _judged(
        _kept(), READER, served_by, monkeypatch, [_revision(V3 - 1, KEPT)]
    )
    assert (heads, verdict) == ({KEY_ID: {SHADOW: (V2, True)}}, "serve")


async def _change_read(
    ch: _Local, window: str, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, ...]:
    """What a reader of the shared set is told under the authority over `ch` for `window`:
    the page `memory.changes` lists, each key a read by key would serve (`changes._served`),
    the counts, and the answers of a read by key at the window's start and at its end."""
    (since, until), _ = CHANGE_WINDOWS[window]
    _authority(ch, monkeypatch)
    served_by(ch, READER)
    query = _changes_query(since, until)
    page, counts, _ = await _changes(ch, query)
    asked = MemoryChangesInput(
        org=ORG,
        namespace=NS,
        since=datetime.fromtimestamp(since // 1_000_000_000, UTC),
        until=datetime.fromtimestamp(until // 1_000_000_000, UTC),
    )
    now = datetime.fromtimestamp(query.now_s, UTC)
    served = await changes._served(asked, page, query, None, now)
    answers = [
        (await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(bound), admitted=True)).answers[
            KEY
        ]
        for bound in (since, until)
    ]
    return [(k.key, k.kind, k.version_after) for k in served], counts, answers


@pytest.mark.parametrize("window", list(CHANGE_WINDOWS))
async def test_a_change_read_and_a_read_by_key_agree_under_an_authority_kept_head(
    window: str, served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the authority, `memory.changes` lists the key's write and its delete under a
    kept head for a reader of the shared set, its counts count it, and a read by key at the
    window's end answers as the change says: the shared value after the write, the delete
    after the delete, and at its start the shared value before the delete. Each answers as
    in a namespace that never held the kept version. The change statement takes the head
    from ClickHouse's history, and the page's keys are judged against the authority's
    heads, whose kept head is taken from the history too, checked against the authority
    head's version. Fails when either reads the kept head under the whole label condition
    alone: the statement then names no key and counts none, or the page drops the key the
    counts hold, or a read by key drops the key the page lists."""
    (_, until), kind = CHANGE_WINDOWS[window]
    served, counts, answers = await _change_read(_kept(), window, served_by, monkeypatch)
    assert served == [(KEY_ID, kind, until)] and counts == {kind: 1}
    start, end = answers
    assert not start.dropped and not end.dropped
    if kind == "added":
        assert end.serves_value and end.row is not None and end.row.version == V1
    else:
        assert start.serves_value and start.row is not None and start.row.version == V1
        assert end.verdict == "no_recorded_assertion" and not end.serves_value
    assert (served, counts, answers) == await _change_read(_never(), window, served_by, monkeypatch)


@KEPT_HISTORIES
async def test_a_list_lists_the_key_as_if_the_authority_kept_head_were_absent(
    kept: tuple[str, ...], served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the authority, a list at a time after the kept version, for a reader who does
    not read the kept set, where that version or its delete is the shadow row key's
    authority head over no version the reader reads there, names the key from its shared
    version and lists it as a namespace that never held the kept version lists it, by the
    same statements and the same authority reads; the holder's list serves the kept version
    while it lives. Fails when the statements or the authority's reads depend on whether the
    shadow holds a kept head: the bounds statement takes the history's heads, or the
    shadow's head versions are read, only where a kept head is found."""
    query = store.ScopeQuery(ORG, NS, "*", "*", "*", head=store.HeadFilters(served=SERVED))

    async def page(ch: _Local, label: LabelScope) -> tuple[Any, ...]:
        calls = _authority(ch, monkeypatch)
        served_by(ch, label)
        read = await past_time.read_scope(
            query,
            _at(V4),
            after=None,
            limit=10,
            stated_dates_only=False,
            served=SERVED,
            lists=lambda answer: answer.found,
        )
        return read, [sql for sql, _ in ch.sent], calls

    with_kept, sent, calls = await page(_with_kept(kept), READER)
    absent, sent_absent, calls_absent = await page(_without_kept(), READER)
    assert with_kept.listed == (KEY_ID,)
    row = with_kept.answers[KEY_ID].row
    assert row is not None and row.version == V1
    assert with_kept == absent
    assert sent == sent_absent
    assert calls == calls_absent and "heads_with_undelivered" in calls
    if kept is KEPT_LIVE:
        held, _, _ = await page(_with_kept(kept), HOLDER)
        row = held.answers[KEY_ID].row
        assert held.listed == (KEY_ID,) and row is not None and row.version == V2


# -- the upstream ladder ----------------------------------------------------------------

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
        return [r for r in await _stored(ch, order) if r["memory_key"] in keys]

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
    """The ladder's heads for a reader of the shared set leave out another person's kept
    head, whether the history holds it or its own delivery is still owed: the namespace's
    head stands, and the identity is neither cut nor lagging, as for a namespace that never
    held the kept version, by the same statements and Postgres reads. Fails when a kept
    head is judged as a hidden head, which leaves the identity's list under the shadow
    missing, or when one the history lacks cuts it."""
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
    """The newer of a revision below the kept head that the history lacks and the history's
    newest version below it, each one the reader does not leave out, is the identity's head
    under the shadow, as in a namespace that never held the kept version, by the same
    statements: one the reader reads is reported as lagging where the history lacks it, one
    it may not read leaves the list under the shadow missing and the namespace's list
    standing. One under the kept set changes nothing. Fails when the identity is cut where
    that namespace reports it as lagging, when its older shared version stands while a
    newer one the reader reads has not reached the history, or when a revision parked below
    a newer one the history holds stands in that one's place."""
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
    """The namespace's head is a revision the history lacks, and beside it the shadow's head
    is another person's kept version, in whose place the history's newest shared version
    under the shadow stands. Each head is checked under its own name, whichever row Postgres
    returns first, so the identity reads as lagging, as in a namespace that never held the
    kept version, by the same statements. Fails when the stand-in, which the history holds,
    takes the namespace's head's place, or when the order the heads come in decides which
    of them is checked."""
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
    """A shared revision below the kept head is owed until the kept heads are read, which
    find it delivered. The ladder, read after them, lists it, and it stands in for the kept
    head: the identity reads as in a namespace whose history and head are that revision, by
    the same statements, listed and not lagging. Fails when the ladder is read before the
    kept heads, where the revision is in neither read and the older shared version stands
    for the identity."""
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
# and one that reads a set of it only on its own rows, which the history, whose rows name
# their writer, reads on those rows, so it reads a set of the shadow there too.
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
    """A request that reads a set of the shadow, on every row or on its own rows alone,
    reads the shadow's kept heads, with the revisions of their row keys the history lacks,
    before the ladder starts, so a revision delivered between the two reads is in the
    ladder, and reads the other heads beside the ladder. A request that reads no set of the
    shadow sends no kept heads statement, and each answers as the others. Fails when the
    kept heads are read beside the ladder, where a revision owed below a kept head when the
    ladder was read and delivered before the kept heads were read is in neither, when the
    other heads wait for the ladder, when a reader of no set of the shadow sends the kept
    heads statement, which can find nothing for it, or when a reader of its own rows of a
    set there does not, whose ladder leaves the kept version out as the shadow reader's
    does, so a kept head among its heads would cut the identity."""
    events: list[str] = []

    def step(name: str, answer: Any) -> Any:
        async def read(*_: Any, **__: Any) -> Any:
            events.append(name)
            await asyncio.sleep(0)
            events.append(f"{name} done")
            return answer

        return read

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr("server.memory.store.pg_memory.kept_heads_at_keys", step("kept", []))
    ladder = upstream_reads.Ladder({KEY: []}, set(), {})
    monkeypatch.setattr(upstream_reads, "ladder_versions", step("ladder", ladder))
    heads = upstream_reads.PgHeads({}, set(), {})
    monkeypatch.setattr(upstream_reads, "pg_head_versions", step("heads", heads))
    served_by(_store((), ()), ORDER_READERS[reader])
    read = await upstream.read_ladder(ORG, NS, [KEY], [KEY], WHOLE_NAMESPACE)
    shadow = reader != "plain reader"
    assert events[:2] == (["kept", "kept done"] if shadow else ["ladder", "heads"])
    assert ("kept" in events) == shadow
    assert events.index("heads") < events.index("ladder done")
    assert read == upstream.KeysRead({KEY: []}, set(), {})
