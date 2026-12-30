"""A read of memory at a past time leaves out another person's kept version of a key, on
clickhouse-local against the production tables.

A key's shared version lies in the namespace and a person's kept version of it beside it in
the derived shadow, under the same identity and memory id. A reader who does not read the
kept version's label set gets, at a past time, the answer and the statements a namespace
that never held the kept version gives: by key (`memory.get`), in a list (`memory.list`), in
a search (`memory.search`) and in the guards of a history (`memory.history`). The holder of
the kept version is still served it. A hidden version that is not kept still decides as it
did: the key is `high` when such a version is (docs/architecture/labels.md, a read at a past
record time).

A defect these fail on: a version, bounds or reduction statement that groups a key's
versions across the namespace and its shadow with another person's kept version among them,
so that version hides the key, deletes it, labels it `high` or names the version a search
ranks; or one that leaves out a kept version its holder reads, or a hidden version that is
not kept.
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
from server.core.past_time import Instants
from server.core.per_item_scope import Rows
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import past_time
from server.memory.app.past_time import ReadRule
from server.memory.store import past_time as store
from server.memory.store import past_time_search
from server.memory.store.history import HistoryVersion
from server.memory.store.past_time import HeadFilters, ScopeQuery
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
    " label_set_id, sensitivity"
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
) -> str:
    """A version of `key` under `IDENTITY`, in `namespace` under the label set `label`."""
    deleted_at = f"toDateTime({version // 1_000_000_000}, 'UTC')" if deleted else "NULL"
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{key}', '{MEMORY_ID}', 'semantic',"
        f" '{value}', '{value.lower() * 64}', {version}, {_WRITTEN}, {_WRITTEN}, {_WRITTEN},"
        f" {deleted_at}, {label}, '{'high' if high else ''}')"
    )


class _Local(LocalCH):
    """A `LocalCH` that keeps each statement and its parameters, and answers a time as
    a datetime."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((" ".join(sql.split()), dict(params or {})))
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
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {', '.join(history)}",
    ]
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
    fields and the statements of a namespace that never held the kept version; the holder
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
    answers; under the request's own mode it reads the kept version. Fails when the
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
            rule=ReadRule(SERVED, SERVED, expiry_applies=False),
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
        _search_set(), V4 + 1, scope=WHOLE_NAMESPACE, label=label, since_s=0, margin_s=0
    )
    rows = await ch.query_all(as_of.sql, as_of.params)
    return [
        (
            r["agent"],
            r["user_id"],
            r["session_id"],
            r["memory_key"],
            r["head_version"],
            r["head_sha"],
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
    assert ranked == [(*KEY_ID, V1, "a" * 64)]
    assert ranked == await _as_of(_without_kept(), READER)

    async def served(ch: _Local) -> tuple[past_time.RankedRead, list[Any]]:
        served_by(ch, READER)
        ch.sent.clear()
        read = await past_time.read_ranked(
            ORG,
            NS,
            _at(V4),
            [(KEY_ID, "a" * 64)],
            limit=5,
            stated_dates_only=False,
            rule=ReadRule(SERVED, None, expiry_applies=True),
            matches=lambda _row: True,
        )
        return read, ch.sent

    read, sent = await served(with_kept)
    absent, sent_absent = await served(_without_kept())
    row = read.served[KEY_ID].row
    assert row is not None and row.version == V1
    assert read == absent and sent == sent_absent
    if kept is KEPT_LIVE:
        holder = served_by(_with_kept(kept), HOLDER)
        assert await _as_of(holder, HOLDER) == [(*KEY_ID, V2, "b" * 64)]


def _listed(version: int, *, deleted: bool = False) -> HistoryVersion:
    """A version of the shared line as `memory.history` lists it."""
    at = datetime.fromtimestamp(version // 1_000_000_000, UTC).replace(tzinfo=None)
    return HistoryVersion.from_row(
        {
            "memory_id": MEMORY_ID,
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
    """A key whose version of a set the reader does not read is `high` answers `high` at a
    bound below that version, as a version of the key; another person's kept version that
    is `high` labels nothing for the reader, and labels the key for its holder. Fails when
    the bounds count the kept version's label for the reader, or no longer count a hidden
    version's."""
    hidden = (
        _row(NS, V1, "C", key="risk"),
        _row(SHADOW, V2, "D", label=OTHER, high=True, key="risk"),
    )
    kept = (_row(SHADOW, V2, "B", label=KEPT, high=True),)
    history = (SHARED, *kept, *hidden)
    heads = (SHARED, *kept, *hidden)
    keys = [KEY_ID, (*IDENTITY, "risk")]

    async def high(label: LabelScope) -> dict[str, bool]:
        ch = served_by(_store(history, heads), label)
        bounds, _, _ = await store.bounds_and_heads(ORG, NS, keys, V4, scope=WHOLE_NAMESPACE, ch=ch)
        return {key[3]: bounds[key].high for key in keys}

    assert await high(READER) == {KEY: False, "risk": True}
    assert await high(HOLDER) == {KEY: True, "risk": True}
    served_by(_store(history, heads), READER)
    read = await past_time.read_keys(ORG, NS, IDENTITY, [KEY, "risk"], _at(V1))
    assert read.answers["risk"].found and read.answers["risk"].sensitivity == "high"
    assert read.answers[KEY].found and read.answers[KEY].sensitivity == ""
