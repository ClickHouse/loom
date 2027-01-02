"""A read of memory at a past time leaves out another person's kept version of a key, on
clickhouse-local against the production tables.

A key's shared version lies in the namespace and a person's kept version of it beside it in
the derived shadow, under the same identity and memory id. A reader who does not read the
kept version's label set gets, at a past time, the answer a namespace that never held the
kept version gives, by statements that do not depend on whether the key has one: by key
(`memory.get`), by named version, in a list and the heads its history lacks (`memory.list`),
in a search (`memory.search`), in the guards of a history (`memory.history`), in the changes
and their counts (`memory.changes`, `namespace.history_coverage`), in where retained history
starts, in the ladder a run's items are read as served by, in the holder a read with the `*`
agent takes, and under the fence of an unfinished user erasure, which drops a key for a
version a consolidation wrote. The holder of the kept version is still served it, under
either authority, a holder that reads its set on its own rows alone included, since
`loom.memory_versions` names each version's writer. A hidden version that is not kept still
decides as it did: the key is `high` when such a version is
(docs/architecture/labels.md, a read at a past record time). The kept sets are bound in
parameters that each fit one form field. A reader of a set of the shadow sends the term
whatever the shadow holds, so its statements are the same with and without another person's
kept set, and a reader of no set of the shadow, which reads none of its rows, sends none. A
kept set past a capped shadow's read is left out by each statement where the label sets are
stored in ClickHouse, as is one that is removed and, for a holder whose check has not
admitted its items, one whose label carries items; where the sets are stored in Postgres it
stays among the key's versions under the shadow.

A defect these fail on: a version, bounds, reduction, change, history, ladder, holder or
fence statement that reads a key's versions across the namespace and its shadow with another
person's kept version among them, so that version hides the key, deletes it, labels it
`high`, names the version a search ranks or a change compares, starts the history, takes a
rung, hides the holder's group or drops the key under a fence; one that leaves out a kept
version its holder reads, on its own rows alone too, or a hidden version that is not kept;
one that binds every kept set in one parameter; one that sends the term only for a shadow
that holds such a set; or one that binds the loaded kept sets alone for a capped shadow
whose sets ClickHouse stores, leaves out there only the sets that are not removed and whose
entries the reader lacks, or leaves out a set its holder reads on its own rows alone.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.core import label_scope, naming
from server.core.ch_params import FIELD_BYTES
from server.core.label_scope import AdmitContext, LabelScope
from server.core.past_time import Instants
from server.core.per_item_scope import Rows
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import past_time
from server.memory.app.past_time import ReadRule
from server.memory.domain.past_time import LadderVersion
from server.memory.store import past_time as store
from server.memory.store import past_time_search
from server.memory.store.history import HistoryVersion
from server.memory.store.past_time import HeadFilters, ScopeQuery
from server.tasks.app import run_as_served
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
# A person's kept set in the shadow, a set of the shadow that is not kept, and a labelled
# set every reader of these reads, so each reads the shadow.
KEPT, OTHER, LABELLED = 21, 22, 23
# The reader reads neither of the first two; the holder reads the kept one too.
READER = LabelScope(targets=(NS,), shadows={SHADOW: (LABELLED,)}, kept={SHADOW: frozenset({KEPT})})
HOLDER = replace(READER, shadows={SHADOW: (KEPT, LABELLED)})
START = datetime(2026, 1, 1, tzinfo=UTC)
V1, V2, V3, V4 = (int((START + timedelta(hours=h)).timestamp()) * 1_000_000_000 for h in range(4))
SERVED = ("active", "conflicted")
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, updated_at, last_reinforced_at, tombstoned_at,"
    " label_set_id, sensitivity, expires_at, tags, input_namespaces, actor"
)
# When every version was first written, and the times a row would otherwise take from the
# clock.
_WRITTEN = "'2026-01-01 00:00:00'"
# A time clickhouse-local answers as its text, read back as the naive datetime the
# server's client answers.
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(\.\d+)?$")


def _row(
    namespace: str,
    version: int,
    value: str,
    *,
    label: int = 0,
    deleted: bool = False,
    high: bool = False,
    key: str = KEY,
    expires: int | None = None,
    agent: str = "a",
    user: str = "-",
    tags: tuple[str, ...] = (),
    entries: tuple[str, ...] = (),
    actor: str = "",
    kind: str = "semantic",
) -> str:
    """A version of `key` under `IDENTITY`, or under `agent` and `user` with no session,
    in `namespace` under the label set `label` of `entries`, expiring at the version stamp
    `expires`, written by `actor`, of the memory type `kind`."""
    deleted_at = f"toDateTime({version // 1_000_000_000}, 'UTC')" if deleted else "NULL"
    expires_at = "NULL" if expires is None else f"toDateTime({expires // 1_000_000_000}, 'UTC')"
    tagged = ", ".join(f"'{t}'" for t in tags)
    named = ", ".join(f"'{e}'" for e in entries)
    return (
        f"('{ORG}', '{namespace}', '{agent}', '{user}', '-', '{key}', '{MEMORY_ID}', '{kind}',"
        f" '{value}', '{value.lower() * 64}', {version}, {_WRITTEN}, {_WRITTEN}, {_WRITTEN},"
        f" {deleted_at}, {label}, '{'high' if high else ''}', {expires_at}, [{tagged}], [{named}],"
        f" '{actor}')"
    )


class _Local(LocalCH):
    """A `LocalCH` that keeps each statement and its parameters, answers a time as a
    datetime, and refuses a parameter longer than one form field carries (`FIELD_BYTES`), as
    ClickHouse refuses one past its `http_max_field_value_size`. `sent` holds each
    statement on one line, to compare; `texts` holds it as sent, to run again, since a
    statement's `--` comments end at their line."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.texts: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        for name, value in (params or {}).items():
            size = len(format_bind_value(value).encode())
            assert size <= FIELD_BYTES, f"{name}: {size} bytes"
        self.sent.append((" ".join(sql.split()), dict(params or {})))
        self.texts.append(sql)
        rows = await super().query_all(sql, params, **kw)
        return [{k: _timed(v) for k, v in r.items()} for r in rows]

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


def _timed(value: Any) -> Any:
    if isinstance(value, str) and _TIME.match(value):
        return datetime.fromisoformat(value)
    return value


def _store(history: tuple[str, ...], heads: tuple[str, ...]) -> _Local:
    """`history` in `loom.memory_versions` and `heads` in `loom.memory`, which `FINAL`
    reduces to the newest row of each namespace, with the tables the guards read empty."""
    setup = [
        ddl("memory_versions"),
        ddl("memory"),
        ddl("namespaces"),
        ddl("org_retention"),
        ddl("erasure_requests"),
        ddl("memory_refusals"),
    ]
    if history:
        setup.append(f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {', '.join(history)}")
    if heads:
        setup.append(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(heads)}")
    return _Local(*setup)


@pytest.fixture
def served_by(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Installs a store and a label scope for the reads that follow, which start at one
    instant, so two reads bind the same erasure window."""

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


async def _history_start(record_ns: int, fenced_users: tuple[str, ...] = ()) -> tuple[int, bool]:
    """Where the history starts for the installed label scope, under the fence of
    `fenced_users`: its oldest version, and whether `record_ns` is before it."""
    label = await label_scope.scope(ORG, [NS])
    oldest = await store.oldest_version(
        ORG, NS, label=label, scope=WHOLE_NAMESPACE, fenced_users=fenced_users
    )
    before = await store.before_retained_history(
        ORG, NS, record_ns, label=label, scope=WHOLE_NAMESPACE, fenced_users=fenced_users
    )
    return oldest, before


# The shared version, and the kept version above it: live, and deleted since.
SHARED = _row(NS, V1, "A")
KEPT_LIVE = (_row(SHADOW, V2, "B", label=KEPT),)
KEPT_DELETED = (*KEPT_LIVE, _row(SHADOW, V3, "B", label=KEPT, deleted=True))
KEPT_HISTORIES = pytest.mark.parametrize(
    "kept", [KEPT_LIVE, KEPT_DELETED], ids=["kept_live", "kept_deleted"]
)


def _with_kept(kept: tuple[str, ...]) -> _Local:
    """The shared version and `kept`, each the head of its namespace."""
    return _store((SHARED, *kept), (SHARED, kept[-1]))


def _without_kept() -> _Local:
    return _store((SHARED,), (SHARED,))


@KEPT_HISTORIES
async def test_a_read_by_key_answers_as_if_the_kept_version_were_absent(
    kept: tuple[str, ...], served_by: Any
) -> None:
    """A reader who does not read the kept set is served the shared version, with the
    fields of a namespace that never held the kept version and the same statements; the holder
    is served the kept version while it lives. Fails when the kept version decides the
    key for the reader: the key answers as missing, or as deleted."""
    at = _at(V4)

    async def read(ch: _Local, label: LabelScope) -> tuple[Any, list[Any]]:
        served_by(ch, label)
        read = await past_time.read_keys(ORG, NS, IDENTITY, [KEY], at)
        return read, ch.sent

    with_kept, sent = await read(_with_kept(kept), READER)
    absent, sent_absent = await read(_without_kept(), READER)
    answer = with_kept.answers[KEY]
    assert answer.serves_value and answer.row is not None and answer.row.version == V1
    assert (answer.since, answer.superseded_at, answer.high) == ("current", None, False)
    assert with_kept == absent
    assert sent == sent_absent
    if kept is KEPT_LIVE:
        holder = (await read(_with_kept(kept), HOLDER))[0].answers[KEY]
        assert holder.serves_value and holder.row is not None and holder.row.version == V2


async def test_a_holder_reading_no_per_item_rows_is_served_the_shared_version(
    served_by: Any,
) -> None:
    """The kept set carries items the holder's check admits. Under a read of no per-item
    rows (`include_per_item: false`) the holder reads the shared version at a past time, as
    a read with no time field serves it, and as a namespace without the kept version
    answers; under the default mode (`admitted`) it reads the kept version. Fails when the
    statements leave out only the kept sets the scope holds no id of, rather than those
    the read's mode does not read."""
    holder = replace(HOLDER, per_item={SHADOW: frozenset({KEPT})})

    async def read(ch: _Local) -> Any:
        served_by(ch, holder)
        return (await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(V4))).answers[KEY]

    with label_scope.per_item_ceiling(Rows.NONE):
        none = await read(_with_kept(KEPT_LIVE))
        assert none.serves_value and none.row is not None and none.row.version == V1
        assert none == await read(_without_kept())
    admitted = await read(_with_kept(KEPT_LIVE))
    assert admitted.serves_value and admitted.row is not None and admitted.row.version == V2


# The holder's writer, and a kept set it reads on its own rows alone: the set carries items
# its check admits, read under `include_per_item: "own"`.
WRITER = "p"
OWN_HOLDER = replace(HOLDER, per_item={SHADOW: frozenset({KEPT})}, own_actor=WRITER)


def _with_own_kept(actor: str) -> _Local:
    """The shared version and the kept version above it, written by `actor`."""
    return _with_kept((_row(SHADOW, V2, "B", label=KEPT, actor=actor),))


async def test_a_holder_reading_the_kept_set_on_its_own_rows_alone_is_served_the_version_it_wrote(
    served_by: Any,
) -> None:
    """The holder reads the kept set on the rows it wrote alone. `loom.memory_versions`
    names each version's writer, so at a past time it is served the kept version it wrote,
    as a read with no time field serves it, and the shared version where another writer
    wrote the kept one, as a namespace without the kept version answers. Fails when the
    kept-set term renders for a table that names no writer, so it leaves out the set the
    holder reads on its own rows and serves it the shared version."""

    async def read(ch: _Local) -> Any:
        served_by(ch, OWN_HOLDER)
        return (await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(V4))).answers[KEY]

    with label_scope.per_item_ceiling(Rows.OWN):
        own = await read(_with_own_kept(WRITER))
        assert own.serves_value and own.row is not None and own.row.version == V2
        other = await read(_with_own_kept("q"))
        assert other.serves_value and other.row is not None and other.row.version == V1
        assert other == await read(_without_kept())


async def test_a_holder_reading_the_kept_set_on_its_own_rows_alone_is_served_it_under_postgres(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the heads are the authority's (`pg_memory.
    key_heads_by_name`; the stub answers the head under each name) and the bounds are still
    read from ClickHouse's history: both read the kept version the holder wrote, so each
    name's head check serves its head, as under ClickHouse. Fails when the bounds leave out
    the version the holder reads on its own rows, so the kept head is above the history's
    newest version and its name answers `pending`."""
    ch = served_by(_with_own_kept(WRITER), OWN_HOLDER)
    heads_of = {
        (name, KEY_ID): await LocalCH.query_one(
            ch, f"SELECT * FROM loom.memory FINAL WHERE namespace = '{name}'"
        )
        for name in (NS, SHADOW)
    }
    now = START + timedelta(hours=4)

    async def heads(*_: Any, **__: Any) -> dict[Any, Any]:
        return heads_of

    async def no_kept(*_: Any, **__: Any) -> list[Any]:
        # The holder reads the kept set on its own rows: no head is another person's.
        return []

    async def verdicts() -> dict[str, tuple[int, int, str]]:
        found, heads, _ = await store.bounds_and_heads(ORG, NS, [KEY_ID], V4, scope=WHOLE_NAMESPACE)
        bounds, head = found[KEY_ID], heads[KEY_ID]
        return {
            name: (
                bounds[name].newest,
                h.version,
                past_time.head_verdict(h, bounds[name], None, now),
            )
            for name, h in head.items()
        }

    served = {NS: (V1, V1, "serve"), SHADOW: (V2, V2, "serve")}
    with label_scope.per_item_ceiling(Rows.OWN):
        assert await verdicts() == served
        monkeypatch.setattr("server.core.pg.enabled", lambda: True)
        monkeypatch.setattr("server.memory.store.pg_memory.key_heads_by_name", heads)
        monkeypatch.setattr("server.memory.store.pg_memory.heads_with_undelivered", no_kept)
        monkeypatch.setattr("server.memory.store.pg_memory.head_versions_at_keys", no_kept)
        assert await verdicts() == served


@KEPT_HISTORIES
async def test_a_list_lists_the_key_as_if_the_kept_version_were_absent(
    kept: tuple[str, ...], served_by: Any
) -> None:
    """A list for a reader who does not read the kept set names the key from its shared
    version and lists it as a namespace that never held the kept version lists it, with
    the same statements; the holder's list serves the kept version while it lives. Fails
    when the reduction takes the kept version as the key's head (a delete of it drops the
    key) or the key's guards let it hide the key."""
    query = ScopeQuery(ORG, NS, "*", "*", "*", head=HeadFilters(served=SERVED))

    async def page(ch: _Local, label: LabelScope) -> tuple[past_time.PastPage, list[Any]]:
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
        return read, ch.sent

    with_kept, sent = await page(_with_kept(kept), READER)
    absent, sent_absent = await page(_without_kept(), READER)
    assert with_kept.listed == (KEY_ID,)
    row = with_kept.answers[KEY_ID].row
    assert row is not None and row.version == V1
    assert with_kept == absent
    assert sent == sent_absent
    if kept is KEPT_LIVE:
        held, _ = await page(_with_kept(kept), HOLDER)
        row = held.answers[KEY_ID].row
        assert held.listed == (KEY_ID,) and row is not None and row.version == V2


def _search_set() -> past_time_search.SearchSet:
    return past_time_search.SearchSet(
        query=ScopeQuery(ORG, NS, "*", "*", "*"), served=SERVED, excluded_types=()
    )


async def _as_of(ch: _Local, label: LabelScope) -> list[tuple[Any, ...]]:
    as_of = past_time_search.as_of_set(
        _search_set(),
        V4 + 1,
        world=None,
        scope=WHOLE_NAMESPACE,
        label=label,
        since_s=0,
        margin_s=0,
        today=past_time_search.HeadsToday(0, None),
    )
    rows = await ch.query_all(as_of.sql, as_of.params)
    return [
        (
            r["agent"],
            r["user_id"],
            r["session_id"],
            r["memory_key"],
            r["head_version"],
            *r["head_text"],
        )
        for r in rows
    ]


@pytest.mark.parametrize(
    "kept",
    [KEPT_LIVE, KEPT_DELETED, (_row(SHADOW, V2, "B", label=KEPT, high=True),)],
    ids=["kept_live", "kept_deleted", "kept_high"],
)
async def test_a_search_ranks_and_serves_the_shared_version(
    kept: tuple[str, ...], served_by: Any
) -> None:
    """The set a search ranks holds, for a reader who does not read the kept set, the key
    at its shared version, as a namespace that never held the kept version holds it, and
    the guards of the ranked read serve that version with the same statements; the holder's
    set holds the kept version while it lives. Fails when the kept version is the key's
    head in the set, or a delete or a `high` label of it leaves the key out."""
    with_kept = served_by(_with_kept(kept), READER)
    ranked = await _as_of(with_kept, READER)
    assert ranked == [(*KEY_ID, V1, "a" * 64, [])]
    assert ranked == await _as_of(_without_kept(), READER)

    async def served(ch: _Local) -> tuple[past_time.RankedRead, list[Any]]:
        served_by(ch, READER)
        ch.sent.clear()
        read = await past_time.read_ranked(
            ORG,
            NS,
            _at(V4),
            [(KEY_ID, "a" * 64, ())],
            limit=5,
            stated_dates_only=False,
            rule=ReadRule(SERVED, None, expiry_applies=True),
            matches=lambda _row: True,
            horizon_s=None,
        )
        return read, ch.sent

    read, sent = await served(with_kept)
    absent, sent_absent = await served(_without_kept())
    row = read.served[KEY_ID].row
    assert row is not None and row.version == V1
    assert read == absent and sent == sent_absent
    if kept is KEPT_LIVE:
        holder = served_by(_with_kept(kept), HOLDER)
        assert await _as_of(holder, HOLDER) == [(*KEY_ID, V2, "b" * 64, [])]


def _listed(version: int, *, deleted: bool = False) -> HistoryVersion:
    """A version of the shared line as `memory.history` lists it."""
    at = datetime.fromtimestamp(version // 1_000_000_000, UTC).replace(tzinfo=None)
    return HistoryVersion.from_row(
        {
            "memory_id": MEMORY_ID,
            "namespace": NS,
            "version": version,
            "value": "" if deleted else "A",
            "agent": "a",
            "source_class": "",
            "created_at": datetime(2026, 1, 1),
            "tombstoned_at": at if deleted else None,
        }
    )


async def test_a_history_lists_a_key_its_kept_version_deleted_since(served_by: Any) -> None:
    """The shared version is deleted, and the kept version beside it is deleted after it.
    `memory.history` lists the shared line's versions for a reader who does not read the
    kept set, as for a namespace that never held the kept version, and the holder's guard
    judges the key by its own head. Fails when the kept version's delete is taken as the
    history's newest delete: the shared head's delete then reads as an erasure's stamp, and
    the key is hidden."""
    shared = (SHARED, _row(NS, V3, "A", deleted=True))
    kept = (_row(SHADOW, V2, "B", label=KEPT), _row(SHADOW, V4, "B", label=KEPT, deleted=True))
    listed = [_listed(V1), _listed(V3, deleted=True)]

    async def guard(ch: _Local, label: LabelScope) -> past_time.HistoryGuard:
        served_by(ch, label)
        return await past_time.history_guard(ORG, NS, KEY, listed, int(START.timestamp()))

    reader = await guard(_store((*shared, *kept), (shared[-1], kept[-1])), READER)
    absent = await guard(_store(shared, (shared[-1],)), READER)
    assert reader.hidden == frozenset() and not reader.hides(listed[0])
    assert reader == absent
    holder = await guard(_store((*shared, *kept), (shared[-1], kept[-1])), HOLDER)
    assert holder.hidden == frozenset()


async def test_a_hidden_version_that_is_not_kept_still_labels_the_key_high(
    served_by: Any,
) -> None:
    """Under the shadow, below a version the reader reads there: a key whose version of a
    set the reader does not read is `high` answers `high` at a bound below that version,
    as a version of the key; another person's kept version that is `high` labels nothing
    for the reader, and labels the key for its holder. Fails when the bounds count the kept
    version's label for the reader, or no longer count a hidden version's."""
    hidden = (
        _row(NS, V1, "C", key="risk"),
        _row(SHADOW, V2, "D", label=OTHER, high=True, key="risk"),
        _row(SHADOW, V3, "E", label=LABELLED, key="risk"),
    )
    kept = (_row(SHADOW, V2, "B", label=KEPT, high=True), _row(SHADOW, V3, "E", label=LABELLED))
    history = (SHARED, *kept, *hidden)
    heads = (SHARED, *kept, *hidden)
    keys = [KEY_ID, (*IDENTITY, "risk")]

    async def high(label: LabelScope) -> dict[str, bool]:
        ch = served_by(_store(history, heads), label)
        bounds, _, _ = await store.bounds_and_heads(ORG, NS, keys, V4, scope=WHOLE_NAMESPACE, ch=ch)
        return {key[3]: any(b.high for b in bounds[key].values()) for key in keys}

    assert await high(READER) == {KEY: False, "risk": True}
    assert await high(HOLDER) == {KEY: True, "risk": True}
    served_by(_store(history, heads), READER)
    read = await past_time.read_keys(ORG, NS, IDENTITY, [KEY, "risk"], _at(V1))
    assert read.answers["risk"].found and read.answers["risk"].sensitivity == "high"
    assert read.answers[KEY].found and read.answers[KEY].sensitivity == ""


def _changes_query(since: int, until: int) -> store.ChangeQuery:
    """The changes of the namespace between the record bounds after `since` and `until`,
    judged an hour after the last version."""
    return store.ChangeQuery(
        ORG, NS, None, None, None, since + 1, until + 1, now_s=V4 // 1_000_000_000 + 3600
    )


async def _changes(ch: _Local, query: store.ChangeQuery) -> tuple[Any, dict[str, int], list[Any]]:
    page = await store.changed_keys(query, scope=WHOLE_NAMESPACE, kinds=(), after=None, limit=10)
    counts = await store.change_counts(query, scope=WHOLE_NAMESPACE)
    return page, counts, ch.sent


# The key under the shadow alone, where the reader reads every version but a person's kept
# one: a labelled version, the kept version above it, and the labelled head above that, so
# per-name heads leave the kept version among the versions the change aggregate compares.
BELOW_READABLE = (
    _row(SHADOW, V1, "A", label=LABELLED),
    _row(SHADOW, V2, "B", label=KEPT),
    _row(SHADOW, V3, "C", label=LABELLED),
)
# The same, with the kept version `high` and the head past its expiry before the judging
# time, which drops a `high` key.
BELOW_READABLE_HIGH = (
    _row(SHADOW, V1, "A", label=LABELLED),
    _row(SHADOW, V2, "B", label=KEPT, high=True),
    _row(SHADOW, V3, "C", label=LABELLED, expires=V4),
)
# Histories of the key with a kept version, its heads, the change window and the kind a
# reader who does not read the kept set is told.
CHANGE_CASES = {
    # The kept version is the newest at the later bound.
    "kept_newest": (
        (SHARED, _row(NS, V2, "C"), _row(SHADOW, V3, "B", label=KEPT)),
        (_row(NS, V2, "C"), _row(SHADOW, V3, "B", label=KEPT)),
        (V1, V4),
        "revised",
    ),
    # The kept version is the one that counts at the earlier bound.
    "kept_at_since": (
        (SHARED, _row(SHADOW, V2, "B", label=KEPT), _row(NS, V3, "C")),
        (_row(NS, V3, "C"), _row(SHADOW, V2, "B", label=KEPT)),
        (V2, V4),
        "revised",
    ),
    # The shared version is deleted, and the kept version after the later bound: the
    # history's newest delete is the kept one.
    "kept_delete_after": (
        (
            SHARED,
            _row(SHADOW, V2, "B", label=KEPT),
            _row(NS, V3, "A", deleted=True),
            _row(SHADOW, V4, "B", label=KEPT, deleted=True),
        ),
        (_row(NS, V3, "A", deleted=True), _row(SHADOW, V4, "B", label=KEPT, deleted=True)),
        (V2, V3),
        "deleted",
    ),
    # The shared head is past its expiry, and only the kept version is `high`.
    "kept_high": (
        (_row(NS, V1, "A", expires=V3), _row(SHADOW, V2, "B", label=KEPT, high=True)),
        (_row(NS, V1, "A", expires=V3), _row(SHADOW, V2, "B", label=KEPT, high=True)),
        (V1 - 3_600_000_000_000, V1),
        "added",
    ),
    # Below a readable head under the same name, the kept version is the one at the
    # earlier bound.
    "kept_below_readable_at_since": (BELOW_READABLE, BELOW_READABLE[-1:], (V2, V4), "revised"),
    # Below a readable head under the same name, the kept version is the one at the later
    # bound.
    "kept_below_readable_at_until": (
        BELOW_READABLE,
        BELOW_READABLE[-1:],
        (V1 - 3_600_000_000_000, V2),
        "added",
    ),
    # Below a readable head under the same name, only the kept version is `high`.
    "kept_high_below_readable": (
        BELOW_READABLE_HIGH,
        BELOW_READABLE_HIGH[-1:],
        (V1 - 3_600_000_000_000, V1),
        "added",
    ),
}


def _kept_row(row: str) -> bool:
    """Whether `row` is a version under the kept set (`_row`'s label, before its
    sensitivity)."""
    return f", {KEPT}, '" in row


@pytest.mark.parametrize("case", list(CHANGE_CASES))
async def test_a_change_read_lists_the_key_as_if_the_kept_version_were_absent(
    case: str, served_by: Any
) -> None:
    """`memory.changes` and the counts it and `namespace.history_coverage` give list the
    key, for a reader who does not read the kept set, as a namespace that never held the
    kept version lists it, with the same statements. Fails when the change statement
    reads the kept version: as the version at a bound (the key is on no page, or reads as
    added), as the history's newest delete (the head's delete reads as an erasure's stamp)
    or as a `high` version (the head's expiry drops the key), whether the kept version
    is its name's head or lies below a head the reader reads under the same name, where
    the change aggregate compares the versions under that name."""
    history, heads, (since, until), kind = CHANGE_CASES[case]
    query = _changes_query(since, until)
    shared = tuple(r for r in history if not _kept_row(r))
    shared_heads = tuple(r for r in heads if not _kept_row(r))
    page, counts, sent = await _changes(served_by(_store(history, heads), READER), query)
    absent = await _changes(served_by(_store(shared, shared_heads), READER), query)
    assert [(k.key, k.kind) for k in page.keys] == [(KEY_ID, kind)]
    assert counts == {kind: 1}
    assert (page, counts, sent) == absent
    if case == "kept_newest":
        held, _, _ = await _changes(served_by(_store(history, heads), HOLDER), query)
        assert [(k.key, k.version_after) for k in held.keys] == [(KEY_ID, V3)]


# Kept sets past what one parameter carries: each id renders in 20 bytes, so 6,000 of them
# take two form fields. The kept version is under the last.
MANY_KEPT = tuple(10**18 + i for i in range(6000))


async def test_thousands_of_kept_sets_are_bound_in_parameters_that_fit(served_by: Any) -> None:
    """A shadow whose kept sets the reader does not read pass one parameter's size binds
    them in as many as they take, each within one form field, and still leaves out a
    kept version under the last of them. Fails when the sets are bound whole in one
    parameter, which ClickHouse refuses, so every read of the past of that namespace
    fails for such a reader."""
    reader = replace(READER, kept={SHADOW: frozenset(MANY_KEPT)})
    ch = served_by(_store((SHARED, _row(SHADOW, V2, "B", label=MANY_KEPT[-1])), (SHARED,)), reader)
    answer = (await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(V4))).answers[KEY]
    assert answer.serves_value and answer.row is not None and answer.row.version == V1
    assert any("uk_sets_1" in params for _, params in ch.sent)


async def test_a_reader_of_no_set_of_the_shadow_sends_no_kept_term(served_by: Any) -> None:
    """A reader who reads no set of the shadow reads none of its rows, so its statements
    carry no term for the shadow's kept sets: they are those of a scope that holds none.
    Fails when the term is sent for a shadow the read does not name."""
    unread = LabelScope(targets=(NS,), kept={SHADOW: frozenset({KEPT})})

    async def read(label: LabelScope) -> tuple[Any, list[Any]]:
        ch = served_by(_with_kept(KEPT_LIVE), label)
        return (await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(V4))), ch.sent

    with_kept, sent = await read(unread)
    answer = with_kept.answers[KEY]
    assert answer.serves_value and answer.row is not None and answer.row.version == V1
    assert (with_kept, sent) == await read(LabelScope(targets=(NS,)))


# A line of `EXPLAIN actions = 1` that filters a statement's rows, a `PREWHERE` one too, by
# the kept-set term over an empty list.
_TERM_FILTER = re.compile(r"\b(?:Prewhere filter|Filter) column: .*\bhas\(\[\], label_set_id\)")


async def test_the_statements_do_not_depend_on_another_persons_kept_set(
    served_by: Any,
) -> None:
    """A reader of a set of the shadow sends the kept-set term whatever kept sets the
    shadow holds, an empty list when it holds none the reader does not read: the
    statements of a read by key, a change read and the history's start are the same with
    and without another person's kept set, and only the bound sets differ, so neither
    the statements nor the columns they read tell the reader one exists. With no kept set
    each statement that carries the term still filters its rows by `has` over the empty
    list in its plan (`EXPLAIN actions = 1`), so it reads `label_set_id` as it does with
    one, and a statement that does not carry the term, such as the history's start with no
    fence, binds none of its parameters. Fails when the term is sent only for a shadow that
    holds such a set; when its list is bound inline, since ClickHouse folds `IN` over an
    empty list parameter to false and the statement then reads no `label_set_id`, which
    the bytes it reads would tell; when the list is read through a subquery, which keeps
    the query condition cache from holding the statement's filter; and when a statement
    binds the term's sets without reading them."""
    query = _changes_query(V1 - 3_600_000_000_000, V4)

    async def sent(ch: _Local, label: LabelScope) -> list[tuple[str, dict[str, Any]]]:
        served_by(ch, label)
        await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(V4))
        await _changes(ch, query)
        await _history_start(V1 - 1)
        return ch.sent

    kept = await sent(_with_kept(KEPT_LIVE), READER)
    without = _without_kept()
    none = await sent(without, replace(READER, kept={}))
    assert [sql for sql, _ in kept] == [sql for sql, _ in none]
    termed = [
        (text, params)
        for text, (sql, params) in zip(without.texts, none, strict=True)
        if "uk_shadow" in sql
    ]
    assert termed and all(params["uk_sets"] == [] for _, params in termed)
    for text, params in termed:
        plan = [
            r["explain"]
            for r in await LocalCH.query_all(without, f"EXPLAIN actions = 1 {text}", params)
        ]
        assert any(_TERM_FILTER.search(line) for line in plan), (text, plan)
    assert [params for _, params in kept] == [
        params | ({"uk_sets": [KEPT]} if "uk_sets" in params else {}) for _, params in none
    ]
    unused = [
        (sql, names)
        for sql, params in kept
        if "uk_shadow" not in sql and (names := [n for n in params if n.startswith("uk_")])
    ]
    assert unused == []


# A shadow whose sets the loader read short, its sets stored in ClickHouse: the labelled set
# the reader holds, and a person's kept set past the cap, in no copy the scope holds.
SHARED_ENTRIES, KEPT_ENTRIES = (f"{NS}#1",), (f"{NS}#1", "user:p#kept")
CAPPED_LABELLED = label_scope.label_identity(SHARED_ENTRIES, 0)
CAPPED_KEPT = label_scope.label_identity(KEPT_ENTRIES, 0)
# The person's kept set where its label carries items.
ITEMS = 7
CAPPED_KEPT_ITEMS = label_scope.label_identity(KEPT_ENTRIES, ITEMS)


def _label_sets(kept: int = CAPPED_KEPT, *, removed: int = 0, item_set: int = 0) -> str:
    """The shadow's sets in `loom.label_sets`: the labelled set, and the person's kept set
    `kept`, removed, or carrying the item set `item_set`."""
    return (
        "INSERT INTO loom.label_sets"
        " (org, namespace, label_set_id, input_namespaces, removed, item_set_id, version)"
        f" VALUES ('{ORG}', '{SHADOW}', {CAPPED_LABELLED}, ['{NS}#1'], 0, 0, 1),"
        f" ('{ORG}', '{SHADOW}', {kept}, ['{NS}#1', 'user:p#kept'], {removed}, {item_set}, 1)"
    )


def _capped(reader: str, *, stored_in_clickhouse: bool) -> LabelScope:
    """A capped shadow's scope for `reader`, judged in SQL over `loom.label_sets` when the
    sets are stored in ClickHouse (`admit`), and bound from the loaded copy otherwise."""
    admit = AdmitContext(allowed=frozenset({f"{NS}#1"}), reader=reader)
    return LabelScope(
        targets=(NS,),
        shadows={SHADOW: (CAPPED_LABELLED,)},
        capped=frozenset({SHADOW}),
        org=ORG,
        admit=admit if stored_in_clickhouse else None,
    )


# A reader of the capped shadow who does not hold the kept set, and the person who does.
CAPPED_READER = _capped("r", stored_in_clickhouse=True)
CAPPED_HOLDER = _capped("p", stored_in_clickhouse=True)
CAPPED_KEPT_ROW = _row(SHADOW, V2, "B", label=CAPPED_KEPT, entries=KEPT_ENTRIES)


def _capped_store(
    history: tuple[str, ...], heads: tuple[str, ...] | None = None, *, sets: str = ""
) -> _Local:
    """`_store` of `history` and `heads` (`history` when None), with the shadow's sets
    (`_label_sets` when '')."""
    ch = _store(history, history if heads is None else heads)
    ch.setup += [ddl("label_sets"), sets or _label_sets()]
    return ch


async def _read_by_key(ch: _Local, label: LabelScope, served_by: Any) -> Any:
    served_by(ch, label)
    return (await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(V4))).answers[KEY]


async def test_a_kept_set_past_a_capped_shadows_read_is_left_out(served_by: Any) -> None:
    """A person's kept set the loader did not reach in a capped shadow is left out for a
    reader who does not hold it, where the sets are stored in ClickHouse: the term reads
    the shadow's kept sets the reader does not hold from `loom.label_sets`, so the reader
    is served the shared version, as where the kept version was never written, and the
    person is served their kept version. Fails when the term binds the loaded kept sets
    alone, so the kept version past the cap hides the key."""
    answer = await _read_by_key(_capped_store((SHARED, CAPPED_KEPT_ROW)), CAPPED_READER, served_by)
    assert answer.serves_value and answer.row is not None and answer.row.version == V1
    assert answer == await _read_by_key(_capped_store((SHARED,)), CAPPED_READER, served_by)
    held = await _read_by_key(_capped_store((SHARED, CAPPED_KEPT_ROW)), CAPPED_HOLDER, served_by)
    assert held.serves_value and held.row is not None and held.row.version == V2


async def test_a_kept_set_past_a_capped_shadows_read_is_no_change_and_no_ranked_version(
    served_by: Any,
) -> None:
    """The changes and their counts (`store._changes`, over `_change_range`) and the set a
    search ranks (`as_of_set`) leave out, for a reader of the capped shadow who does not
    hold the person's kept set past its cut, the kept version, as where it was never
    written, with the same statements; the person's changes and ranked set hold it.
    Fails when their term binds the loaded kept sets alone: the kept version is then the
    key's newest, which the reader may not read, so the key is no change and nothing to
    rank."""
    query = _changes_query(V1 - 3_600_000_000_000, V4)

    async def read(history: tuple[str, ...], label: LabelScope) -> tuple[Any, ...]:
        ch = served_by(_capped_store(history), label)
        page, counts, _ = await _changes(ch, query)
        ranked = await _as_of(ch, label)
        return page, counts, ranked, ch.sent

    page, counts, ranked, sent = await read((SHARED, CAPPED_KEPT_ROW), CAPPED_READER)
    assert [(k.key, k.kind) for k in page.keys] == [(KEY_ID, "added")]
    assert (counts, ranked) == ({"added": 1}, [(*KEY_ID, V1, "a" * 64, [])])
    assert (page, counts, ranked, sent) == await read((SHARED,), CAPPED_READER)
    held, _, ranked, _ = await read((SHARED, CAPPED_KEPT_ROW), CAPPED_HOLDER)
    assert [(k.key, k.version_after) for k in held.keys] == [(KEY_ID, V2)]
    assert ranked == [(*KEY_ID, V2, "b" * 64, [])]


async def test_a_list_names_a_key_below_a_capped_shadows_kept_set_as_if_it_were_absent(
    served_by: Any,
) -> None:
    """A key held in the capped shadow alone: the reader's version under the labelled set,
    below a person's kept version past the cut. The statement that names a list's keys
    reads the shadow's kept sets the reader does not hold from `loom.label_sets` and leaves
    the kept version out, so the reader's page lists the key with its labelled version,
    as where the kept version was never written, with the same statements; the person's
    page lists their kept version. Fails when the naming statement judges the version that
    decides over the kept version too: it decides, the reader may not read it, and the
    page leaves the key out."""
    labelled = _row(SHADOW, V1, "A", label=CAPPED_LABELLED, entries=SHARED_ENTRIES)

    async def page(history: tuple[str, ...], label: LabelScope) -> tuple[Any, list[Any]]:
        ch = served_by(_capped_store(history), label)
        read = await past_time.read_scope(
            _query(),
            _at(V4),
            after=None,
            limit=10,
            stated_dates_only=False,
            served=SERVED,
            lists=lambda answer: answer.found,
        )
        return read, ch.sent

    listed, sent = await page((labelled, CAPPED_KEPT_ROW), CAPPED_READER)
    row = listed.answers[KEY_ID].row if KEY_ID in listed.answers else None
    assert listed.listed == (KEY_ID,) and row is not None and row.version == V1
    assert (listed, sent) == await page((labelled,), CAPPED_READER)
    held, _ = await page((labelled, CAPPED_KEPT_ROW), CAPPED_HOLDER)
    row = held.answers[KEY_ID].row
    assert held.listed == (KEY_ID,) and row is not None and row.version == V2


async def test_a_wildcard_read_takes_the_holder_past_a_capped_shadows_kept_set(
    served_by: Any,
) -> None:
    """`store.holders_at`, whose term tests `memory_versions.label_set_id` as its select
    list names the newest version's set `label_set_id`, takes for a reader of the capped
    shadow who does not hold a person's kept set past its cut the holder it takes where
    that kept version was never written, as in the case of a shadow loaded whole above,
    with the same statements; the person is served their kept version. Fails when the
    term binds the loaded kept sets alone, so the kept version hides the person's group
    and the other identity answers, or when it tests the column by its name alone, which
    is then the aggregate the alias names, refused in a `WHERE`."""
    v5 = V4 + 3_600_000_000_000

    def labelled(version: int, value: str, *, deleted: bool = False) -> str:
        """The person's version under the labelled set the reader reads."""
        return _row(
            SHADOW,
            version,
            value,
            label=CAPPED_LABELLED,
            user="p",
            entries=SHARED_ENTRIES,
            deleted=deleted,
        )

    person = (labelled(V1, "A"), labelled(V3, "A", deleted=True), labelled(v5, "M"))
    kept = _row(SHADOW, V4, "L", label=CAPPED_KEPT, user="p", entries=KEPT_ENTRIES)
    other = (_row(NS, V1, "C", agent="b"), _row(NS, V2, "C", agent="b", deleted=True))
    heads = (person[-1], other[-1])

    async def holders(history: tuple[str, ...], label: LabelScope) -> tuple[Any, Any, list[Any]]:
        ch = served_by(_capped_store(history, heads), label)
        found = await store.holders_at(ORG, NS, [KEY], V4 + 1, user_id=None, scope=WHOLE_NAMESPACE)
        read = await past_time.read_keys(ORG, NS, ("*", "-", "-"), [KEY], _at(V4))
        return found, read.answers[KEY], ch.sent

    found, answer, sent = await holders((*person, kept, *other), CAPPED_READER)
    assert found == {KEY: ("a", "p", "-", KEY)}
    assert not answer.serves_value and answer.newest is not None
    assert answer.newest.version == V3
    assert (found, answer, sent) == await holders((*person, *other), CAPPED_READER)
    held = (await holders((*person, kept, *other), CAPPED_HOLDER))[1]
    assert held.serves_value and held.row is not None and held.row.value == "L"


async def test_an_erasure_fence_drops_no_key_for_a_capped_shadows_kept_set_past_its_cut(
    served_by: Any,
) -> None:
    """Under the fence of an unfinished user erasure (`fenced_and`, whose subquery carries
    the term), a person's consolidated kept version past a capped shadow's cut drops no key
    for a reader who does not hold its set: the read by key serves the shared version, and
    the changes, their counts and where the history starts are those of a namespace that
    never held the kept version, with the same statements. The person has the key dropped
    by each. Fails when the fence's term binds the loaded kept sets alone, so the kept
    version drops the key from the changes and the history's start, or the read by key
    answers it hidden."""
    kept = _row(SHADOW, V2, "B", label=CAPPED_KEPT, entries=KEPT_ENTRIES, tags=("consolidated",))
    users = (FENCED,)
    query = replace(_changes_query(V1 - 3_600_000_000_000, V4), fenced_users=users)

    async def fenced(history: tuple[str, ...], label: LabelScope) -> tuple[Any, ...]:
        ch = _capped_store(history)
        ch.setup.append(_ERASURE)
        answer = await _read_by_key(ch, label, served_by)
        page, counts, _ = await _changes(ch, query)
        oldest, before = await _history_start(V1 - 1, users)
        return answer, page, counts, oldest, before, ch.sent

    answer, page, counts, oldest, before, sent = await fenced((SHARED, kept), CAPPED_READER)
    assert answer.serves_value and answer.row is not None and answer.row.version == V1
    assert [(k.key, k.kind) for k in page.keys] == [(KEY_ID, "added")]
    assert (counts, oldest, before) == ({"added": 1}, V1, True)
    assert (answer, page, counts, oldest, before, sent) == await fenced((SHARED,), CAPPED_READER)
    held, page, counts, oldest, before, _ = await fenced((SHARED, kept), CAPPED_HOLDER)
    assert held.dropped and not held.serves_value
    assert (page.keys, counts, oldest, before) == ([], {}, 0, False)


async def test_a_removed_kept_set_past_a_capped_shadows_cut_is_left_out_for_everyone(
    served_by: Any,
) -> None:
    """A removed kept set past a capped shadow's cut, whose sets are stored in ClickHouse,
    is read by no request (`_shadow_term` reads sets with `removed = 0`) and left out for
    every one: its version decides nothing, and the reader and the person it named are
    both served the shared version, as where it was never written. Fails when the term
    leaves out only the sets that are not removed, so the removed set's version, which no
    one reads, hides the key from both."""
    sets = _label_sets(removed=1)
    absent = await _read_by_key(_capped_store((SHARED,), sets=sets), CAPPED_READER, served_by)
    for label in (CAPPED_READER, CAPPED_HOLDER):
        answer = await _read_by_key(
            _capped_store((SHARED, CAPPED_KEPT_ROW), sets=sets), label, served_by
        )
        assert answer.serves_value and answer.row is not None and answer.row.version == V1
        assert answer == absent


async def test_a_kept_set_carrying_items_past_a_capped_shadows_cut_is_left_out_for_its_holder(
    served_by: Any,
) -> None:
    """A kept set past a capped shadow's cut whose label carries items is read only by a
    request whose check of its items admits it (`_shadow_term` binds the checked per-item
    sets), so the person whose entries it holds, unchecked, is served the shared version,
    as where it was never written; once their check admits it they are served their kept
    version. Fails when the term leaves out only the sets whose entries the request does
    not hold, so the set's version, which the person does not read, hides the key from
    them; or when it leaves out a checked set too."""
    sets = _label_sets(CAPPED_KEPT_ITEMS, item_set=ITEMS)
    kept = _row(SHADOW, V2, "B", label=CAPPED_KEPT_ITEMS, entries=KEPT_ENTRIES)
    absent = await _read_by_key(_capped_store((SHARED,), sets=sets), CAPPED_HOLDER, served_by)
    unchecked = await _read_by_key(
        _capped_store((SHARED, kept), sets=sets), CAPPED_HOLDER, served_by
    )
    assert unchecked.serves_value and unchecked.row is not None and unchecked.row.version == V1
    assert unchecked == absent
    checked = replace(
        CAPPED_HOLDER,
        shadows={SHADOW: (CAPPED_LABELLED, CAPPED_KEPT_ITEMS)},
        per_item={SHADOW: frozenset({CAPPED_KEPT_ITEMS})},
    )
    held = await _read_by_key(_capped_store((SHARED, kept), sets=sets), checked, served_by)
    assert held.serves_value and held.row is not None and held.row.version == V2


async def test_a_capped_holder_reading_the_kept_set_on_its_own_rows_alone_is_served_the_version_it_wrote(
    served_by: Any,
) -> None:
    """On a capped shadow whose sets ClickHouse stores, the holder's kept set carries items
    its check admits, and the holder reads per-item rows on the rows it wrote alone
    (`include_per_item: "own"`). The term's subquery leaves out no set the holder reads on
    its own rows, so it is served the kept version it wrote, and the shared version where
    another writer wrote the kept one, as a namespace without the kept version answers.
    Fails when the subquery spares only the checked sets the shadow's term binds, which
    under `own` holds none of the holder's own-row sets: the kept version is then left out
    for the holder that wrote it."""
    sets = _label_sets(CAPPED_KEPT_ITEMS, item_set=ITEMS)
    holder = replace(
        CAPPED_HOLDER,
        shadows={SHADOW: (CAPPED_LABELLED, CAPPED_KEPT_ITEMS)},
        per_item={SHADOW: frozenset({CAPPED_KEPT_ITEMS})},
        own_actor=WRITER,
    )

    async def read(*kept_by: str) -> Any:
        kept = tuple(
            _row(SHADOW, V2, "B", label=CAPPED_KEPT_ITEMS, entries=KEPT_ENTRIES, actor=a)
            for a in kept_by
        )
        return await _read_by_key(_capped_store((SHARED, *kept), sets=sets), holder, served_by)

    with label_scope.per_item_ceiling(Rows.OWN):
        own = await read(WRITER)
        assert own.serves_value and own.row is not None and own.row.version == V2
        other = await read("q")
        assert other.serves_value and other.row is not None and other.row.version == V1
        assert other == await read()


async def test_a_kept_set_past_the_cap_stays_under_its_name_where_postgres_stores_the_sets(
    served_by: Any,
) -> None:
    """Where the sets are stored in Postgres a capped shadow's term binds the sets the
    loader read, so a kept set past the cap is judged as any hidden version is: it stays
    among the key's versions under the shadow, where it is the hidden head, so the shadow
    adds nothing and a reader who does not hold it is served the shared version. Once
    loaded it is left out, and the shadow holds no version of the key. Fails when the
    residual changes: the term reads sets it was not given, or a loaded kept set is not
    left out."""

    async def read(label: LabelScope) -> tuple[Any, list[str]]:
        rows = (SHARED, CAPPED_KEPT_ROW)
        answer = await _read_by_key(_store(rows, rows), label, served_by)
        found, _, _ = await store.bounds_and_heads(ORG, NS, [KEY_ID], V4, scope=WHOLE_NAMESPACE)
        return answer, sorted(found[KEY_ID])

    past_cap = _capped("r", stored_in_clickhouse=False)
    hidden, names = await read(past_cap)
    assert hidden.serves_value and hidden.row is not None and hidden.row.version == V1
    assert names == sorted((NS, SHADOW))
    loaded, names = await read(replace(past_cap, kept={SHADOW: frozenset({CAPPED_KEPT})}))
    assert loaded.serves_value and loaded.row is not None and loaded.row.version == V1
    assert names == [NS]


def _query() -> ScopeQuery:
    return ScopeQuery(ORG, NS, "*", "*", "*", head=HeadFilters(served=SERVED))


async def test_a_head_whose_history_holds_only_a_kept_version_is_behind(served_by: Any) -> None:
    """A shared head whose own history row is missing, beside another person's kept
    version of its key, is a head the history lacks for a reader who does not read the
    kept set, as it is where the kept version was never written: the list counts it in
    its gap. Fails when the kept version's row counts as the key's history, so the key
    is neither listed nor behind."""

    async def behind(ch: _Local) -> tuple[dict[Any, Any], list[Any]]:
        served_by(ch, READER)
        heads = await store.heads_behind(
            _query(),
            V4 + 1,
            scope=WHOLE_NAMESPACE,
            after=None,
            up_to=None,
            since_s=0,
            margin_s=0,
        )
        return heads, ch.sent

    kept = (_row(SHADOW, V2, "B", label=KEPT),)
    found, sent = await behind(_store(kept, (SHARED,)))
    assert list(found) == [KEY_ID] and found[KEY_ID].version == V1
    assert (found, sent) == await behind(_store((), (SHARED,)))


async def test_a_list_counts_a_key_it_reads_for_a_hidden_version_as_if_the_kept_version_were_absent(
    served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the shadow, a version the reader reads, another person's kept version above
    it that is `high`, a version of a set the reader does not read above that, the
    version there at the time asked, and today's head, which the reader reads and the
    history holds; under the namespace an older head the reader reads, first written by
    that time, of which the history holds no row; both heads past their own expiry. The
    list leaves the key out for its hidden version and counts it once as `pending`, as
    where the kept version was never written: the key is not `high`, so the head check
    serves the shadow's head, which a read by key serves today as the newer, and the
    namespace's head is above that name's history. A read of the key by its key holds it
    not `high` and adds `pending` too. Fails when the heads statement counts the kept
    version toward the key's `high`: the head check drops the shadow's head past its
    expiry, and the page counts no gap."""
    monkeypatch.setattr(past_time, "utc_now", lambda: START + timedelta(days=1))
    # The shadow's versions but the kept one, one of them of a set the reader does not read.
    history = (
        _row(SHADOW, V1, "A", label=LABELLED),
        _row(SHADOW, V3, "D", label=OTHER),
        _row(SHADOW, V4, "E", label=LABELLED, expires=V4),
    )
    kept = _row(SHADOW, V2, "B", label=KEPT, high=True)
    heads = (history[-1], _row(NS, V2, "C", expires=V4))
    query = ScopeQuery(ORG, NS, "*", "*", "*", head=HeadFilters(served=SERVED))

    async def page(ch: _Local) -> tuple[past_time.PastPage, list[Any]]:
        served_by(ch, READER)
        read = await past_time.read_scope(
            query,
            _at(V3),
            after=None,
            limit=10,
            stated_dates_only=False,
            served=SERVED,
            lists=lambda answer: answer.found,
        )
        return read, ch.sent

    with_kept, sent = await page(_store((*history, kept), heads))
    absent, sent_absent = await page(_store(history, heads))
    assert absent.listed == ()
    assert [sorted(answer.gaps) for answer in absent.behind] == [["pending"]]
    assert with_kept == absent
    assert sent == sent_absent
    served_by(_store((*history, kept), heads), READER)
    answer = (await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(V3))).answers[KEY]
    assert not answer.high and "pending" in answer.gaps


async def test_retained_history_starts_at_the_readers_oldest_version(served_by: Any) -> None:
    """Where the history starts, for a reader who does not read the kept set, is its
    oldest version that is not another person's kept version: a time before it is before
    retained history, as where the kept version was never written. The holder's history
    starts at the kept version. Fails when the kept version counts as the start."""
    history = (_row(SHADOW, V1, "B", label=KEPT), _row(NS, V2, "A"))

    async def start(ch: _Local, label: LabelScope) -> tuple[int, bool, list[Any]]:
        served_by(ch, label)
        oldest, before = await _history_start(V1 + 1)
        return oldest, before, ch.sent

    oldest, before, sent = await start(_store(history, ()), READER)
    assert (oldest, before) == (V2, True)
    assert (oldest, before, sent) == await start(_store(history[1:], ()), READER)
    held = await start(_store(history, ()), HOLDER)
    assert held[:2] == (V1, False)


KEPT_HIGH = (_row(SHADOW, V2, "B", label=KEPT, high=True),)
ALL_KEPT = pytest.mark.parametrize(
    "kept", [KEPT_LIVE, KEPT_DELETED, KEPT_HIGH], ids=["kept_live", "kept_deleted", "kept_high"]
)


@ALL_KEPT
async def test_a_named_version_reads_as_if_the_kept_version_were_absent(
    kept: tuple[str, ...], served_by: Any
) -> None:
    """A read of named versions (`read_versions`, over `versions_naming`) lists, for a
    reader who does not read the kept set, the key's other versions alone, and answers the
    shared version as a namespace that never held the kept version answers it, with the
    same statements. The holder's list holds the kept version. Fails when the named read
    lists the kept version, or its bounds take it as the key's newest, delete or `high`
    version."""
    named = [(KEY_ID, V1)]

    async def named_read(ch: _Local, label: LabelScope) -> tuple[Any, Any, list[Any]]:
        served_by(ch, label)
        listed = await store.versions_naming(
            ORG, NS, [(KEY_ID, V4)], whole=named, scope=WHOLE_NAMESPACE
        )
        read = await past_time.read_versions(
            ORG, NS, named, started_s=int(START.timestamp()), admitted=True
        )
        return listed, read, ch.sent

    listed, read, sent = await named_read(_with_kept(kept), READER)
    assert [r.version for r in listed[(KEY_ID, V4)]] == [V1]
    answer = read.answers[(KEY_ID, V1)]
    assert answer.serves_value and answer.row is not None and not answer.high
    absent = await named_read(_without_kept(), READER)
    assert (listed, read.answers, read.bounds, sent) == (
        absent[0],
        absent[1].answers,
        absent[1].bounds,
        absent[2],
    )
    held, _, _ = await named_read(_with_kept(kept), HOLDER)
    assert [r.namespace for r in held[(KEY_ID, V4)]] == [SHADOW] * len(kept) + [NS]


@ALL_KEPT
async def test_the_bounds_under_the_postgres_authority_leave_out_the_kept_version(
    kept: tuple[str, ...], served_by: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the bounds are still read from ClickHouse's history
    (`_bounds`), apart from the authority's heads, and leave out the kept version for a
    reader who does not read its set, as where it was never written. Fails when the
    bounds statement reads the kept version: the key's newest version, delete or `high`
    label is then the kept version's."""
    monkeypatch.setattr("server.core.pg.enabled", lambda: True)

    async def no_heads(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def no_kept(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr("server.memory.store.pg_memory.key_heads_by_name", no_heads)
    monkeypatch.setattr("server.memory.store.pg_memory.heads_with_undelivered", no_kept)
    monkeypatch.setattr("server.memory.store.pg_memory.head_versions_at_keys", no_kept)

    async def bounds(ch: _Local) -> tuple[Any, list[Any]]:
        served_by(ch, READER)
        found, heads, _ = await store.bounds_and_heads(ORG, NS, [KEY_ID], V4, scope=WHOLE_NAMESPACE)
        assert heads == {}
        return found, ch.sent

    found, sent = await bounds(_with_kept(kept))
    assert list(found[KEY_ID]) == [NS]
    shared = found[KEY_ID][NS]
    assert (shared.newest, shared.last_delete, shared.high) == (V1, None, False)
    assert (found, sent) == await bounds(_without_kept())


@KEPT_HISTORIES
async def test_a_ladder_lists_the_key_as_if_the_kept_version_were_absent(
    kept: tuple[str, ...], served_by: Any
) -> None:
    """The ladder a run's items are read as served by (`store.ladder`, through
    `version_ladder`) lists, for a reader who does not read the kept set, the key's other
    versions alone, as a namespace that never held the kept version lists them, with the
    same statements, so the version the run was served is superseded by none
    (`run_as_served._served_version`). The holder's ladder lists the kept versions. Fails
    when the ladder lists the kept version: it is then above the served version, whose
    `superseded_at` gives its time, and takes a place in a cut list."""
    started_s = int(START.timestamp())

    async def rungs(ch: _Local, label: LabelScope) -> tuple[Any, list[Any]]:
        served_by(ch, label)
        return await store.ladder(ORG, NS, [KEY], scope=WHOLE_NAMESPACE), list(ch.sent)

    ladder, sent = await rungs(_with_kept(kept), READER)
    assert ladder == (
        {KEY: [LadderVersion(KEY_ID, V1, "a" * 64, NS, True, False, "active", V1)]},
        {},
    )
    read = await past_time.read_versions(
        ORG, NS, [(KEY_ID, V1)], started_s=started_s, admitted=True
    )
    above = [r.version for r in ladder[0][KEY] if r.key_id == KEY_ID and r.version > V1]
    served = run_as_served._served_version(
        read.answers[(KEY_ID, V1)], since="current", anonymized_at=None, above=above
    )
    assert served.superseded_at is None
    assert (ladder, sent) == await rungs(_without_kept(), READER)
    held, _ = await rungs(_with_kept(kept), HOLDER)
    assert len(held[0][KEY]) == len(kept) + 1 and held[0][KEY][-1].version == V1


async def test_a_wildcard_read_takes_the_holder_as_if_another_kept_version_were_absent(
    served_by: Any,
) -> None:
    """A read with the `*` agent takes, for a reader who does not read a person's kept set,
    the holder it takes where that person's kept version was never written
    (`store.holders_at`), with the same statements. Under the person's identity in the
    shadow, a labelled version the reader reads is deleted, the person's kept version
    follows the delete and their labelled revision follows that; another identity's newest
    version is an older delete. Between the kept version and its revision the reader is
    answered the person's delete, and the person is served their kept version. Fails when
    the holders group the identity's versions with the kept version among them: its label
    hides the group, and the other identity answers."""
    v5 = V4 + 3_600_000_000_000
    person = (
        _row(SHADOW, V1, "A", label=LABELLED, user="p"),
        _row(SHADOW, V3, "A", label=LABELLED, user="p", deleted=True),
        _row(SHADOW, v5, "M", label=LABELLED, user="p"),
    )
    kept = _row(SHADOW, V4, "L", label=KEPT, user="p")
    other = (_row(NS, V1, "C", agent="b"), _row(NS, V2, "C", agent="b", deleted=True))
    heads = (person[-1], other[-1])

    async def holders(history: tuple[str, ...], label: LabelScope) -> tuple[Any, Any, list[Any]]:
        ch = served_by(_store(history, heads), label)
        found = await store.holders_at(ORG, NS, [KEY], V4 + 1, user_id=None, scope=WHOLE_NAMESPACE)
        read = await past_time.read_keys(ORG, NS, ("*", "-", "-"), [KEY], _at(V4))
        return found, read.answers[KEY], ch.sent

    found, answer, sent = await holders((*person, kept, *other), READER)
    assert found == {KEY: ("a", "p", "-", KEY)}
    assert not answer.serves_value and answer.newest is not None
    assert answer.newest.version == V3
    assert (found, answer, sent) == await holders((*person, *other), READER)
    held = (await holders((*person, kept, *other), HOLDER))[1]
    assert held.serves_value and held.row is not None and held.row.value == "L"


# An unfinished erasure of another user, which reaches the namespace: its fence drops every
# key that holds a version a consolidation wrote.
FENCED = "q"
_ERASURE = (
    "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, status, version)"
    f" VALUES ('00000000-0000-4000-8000-00000000000e', '{ORG}', 'user_id', '{FENCED}',"
    " 'in_progress', 1)"
)


async def test_an_erasure_fence_drops_the_key_where_the_read_by_key_does(
    served_by: Any,
) -> None:
    """Under the fence of an unfinished user erasure, another person's kept version that a
    consolidation wrote drops no key for a reader who does not read its set: the read by
    key serves the shared version, and the changes, their counts and where the history
    starts are those of a namespace that never held the kept version, with the same
    statements. The holder, who reads the kept version, has the key dropped by each.
    Fails when the fence's statement reads the shadow by its names alone, so the kept
    version drops the key from the changes and the history's start while the read by key
    serves it (`app.past_time.Fence.drops` judges the versions that read returned)."""
    kept = _row(SHADOW, V2, "B", label=KEPT, tags=("consolidated",))
    users = (FENCED,)
    query = replace(_changes_query(V1 - 3_600_000_000_000, V4), fenced_users=users)

    async def fenced(history: tuple[str, ...], label: LabelScope) -> tuple[Any, ...]:
        ch = _store(history, history)
        ch.setup.append(_ERASURE)
        served_by(ch, label)
        answer = (await past_time.read_keys(ORG, NS, IDENTITY, [KEY], _at(V4))).answers[KEY]
        page, counts, _ = await _changes(ch, query)
        oldest, before = await _history_start(V1 - 1, users)
        return answer, page, counts, oldest, before, ch.sent

    answer, page, counts, oldest, before, sent = await fenced((SHARED, kept), READER)
    assert answer.serves_value and answer.row is not None and answer.row.version == V1
    assert [(k.key, k.kind) for k in page.keys] == [(KEY_ID, "added")]
    assert (counts, oldest, before) == ({"added": 1}, V1, True)
    assert (answer, page, counts, oldest, before, sent) == await fenced((SHARED,), READER)
    held, page, counts, oldest, before, _ = await fenced((SHARED, kept), HOLDER)
    assert held.dropped and not held.serves_value
    assert (page.keys, counts, oldest, before) == ([], {}, 0, False)
