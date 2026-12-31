"""`memory.list` at a past time beside a key the reader's label scope leaves out at the
time asked.

The statement that names a page's keys (`store.scope_reduction`) judges each key by the
request's label condition on the version that may decide at the bound: about the record
alone its head then, and about a world time its head too where the head starts by then,
else any live version not below the last delete. A key whose deciding version the reader
may not read is then never named, walked or checked, so the statements the request
counts, their parameters, the answer and its coverage are those of a namespace without
that key. A key whose hidden head does not decide, above a version the reader reads, is
still named and listed. The heads the history holds no readable row of are read by the
real statement (`store.heads_behind`). A read by key and `memory.history` beside a hidden
version answer as without it too, a hidden version takes none of the places of the
versions one read walks of a key, and one the walk passes over changes no answer. The
content `run.reliance` reads of a run's receipts answers as without a key's hidden
versions, which take none of the places of the versions its ladder lists."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch as ch_module
from server.core import label_scope, pg, request_work
from server.core.diagnostics import codes_only
from server.core.errors import ValidationError
from server.core.label_scope import LabelScope
from server.core.past_time import bound_time, record_bound_ns, resolve_instants
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import past_time, past_time_list
from server.memory.domain.past_time import list_served_statuses
from server.memory.domain.read_receipts import MEMORY
from server.memory.store import Identity, history
from server.settings import settings
from server.tasks.app import run_as_served
from server.tasks.domain.reliance import Served, reliance
from server.tasks.store import runs as runs_store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.clock_fake import ManualClock

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SHADOW = "o", "n", "n~derived"
# A removal the namespace's rows written under it carry, which the reader does not hold.
REMOVAL = "hr#3:default_label"
# The reader reads the shadow's label set 1, its own kept rows, and lacks the removal.
READER = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, unheld={NS: (REMOVAL,)})
_MINE = (1, ("user:owner#kept",))
_THEIRS = (2, ("user:someone#kept",))
_SHARED: tuple[int, tuple[str, ...]] = (0, ())
# When a key is first written, a time after it, the time asked and a time after that.
_WRITTEN, _BETWEEN, _ASKED, _LATER = (datetime(2026, 1, d, tzinfo=UTC) for d in (1, 2, 3, 4))
# Now, for the server's clock.
_NOW = datetime(2026, 2, 1, tzinfo=UTC)

# A world time before 1970, which no DateTime start is at or before, and one past the end
# of a DateTime column, which every start is at or before: its seconds as an unsigned
# 32-bit number wrap to January 1970.
_BEFORE_1970 = datetime(1960, 1, 1, tzinfo=UTC)
_AFTER_2106 = datetime(2106, 3, 1, tzinfo=UTC)

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version,"
    " label_set_id, input_namespaces, reach_removed, created_at, updated_at, memory_id,"
    " valid_at, valid_to, expires_at, tombstoned_at, source_trace, status, tags, temporal_anchor"
)


def _at(when: datetime | None) -> str:
    return "NULL" if when is None else f"'{when:%Y-%m-%d %H:%M:%S}'"


def _values(
    namespace: str,
    key: str,
    label: tuple[int, tuple[str, ...]],
    removed: tuple[str, ...] = (),
    *,
    at: datetime = _WRITTEN,
    valid_at: datetime | None = None,
    valid_to: datetime | None = None,
    expires_at: datetime | None = None,
    deleted: bool = False,
    trace: str = "",
    status: str = "active",
    version: int | None = None,
    first: datetime = _WRITTEN,
    tags: tuple[str, ...] = (),
    anchor: datetime | None = None,
    agent: str = "a",
) -> str:
    """A version of `key` in `namespace` written by `agent`, recorded at `at`, stamped
    `version` when given, of a life first written at `first`, under an id of its key's
    own, stated to hold from `valid_at` until `valid_to` and to expire at `expires_at`, a
    delete when `deleted`, written from `trace`, in `status`, with `tags`, its text
    anchored at `anchor`."""
    set_id, entries = label
    stamp = record_bound_ns(at) if version is None else version
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '-', '{key}', 'semantic', 'v',"
        f" {stamp}, {set_id}, {list(entries)}, {list(removed)},"
        f" {_at(first)}, {_at(at)}, '{uuid.uuid5(uuid.NAMESPACE_URL, key)}',"
        f" {_at(valid_at)}, {_at(valid_to)}, {_at(expires_at)}, {_at(at if deleted else None)},"
        f" '{trace}', '{status}', {list(tags)}, {_at(anchor)})"
    )


# Two keys the reader reads: one in the namespace, and one kept for the reader in the
# shadow above an older version of the namespace the reader may not read.
_READABLE = (
    _values(NS, "a", _SHARED),
    _values(NS, "z", _SHARED, (REMOVAL,)),
    _values(SHADOW, "z", _MINE, at=_BETWEEN),
)
# The ways a version is one the reader may not read: kept for another person in the
# shadow, or written to the namespace under the removal.
_HIDDEN = ("kept-for-another", "under-a-removal")


def _hidden(way: str, *, key: str = "m", **fields: Any) -> str:
    """A version of `key`, between the readable keys in key order, hidden from the reader
    in `way`, with `fields` as `_values` takes them."""
    if way == "kept-for-another":
        return _values(SHADOW, key, _THEIRS, **fields)
    return _values(NS, key, _SHARED, (REMOVAL,), **fields)


def _readable(way: str, *, key: str = "m", **fields: Any) -> str:
    """A version of `key` the reader reads, in the name a version hidden in `way` is not
    in: the namespace beside another person's kept version in the shadow, and the
    reader's own kept version in the shadow beside one written under the removal. Each
    name holds a head of its own, so the hidden version and this one are both heads."""
    if way == "kept-for-another":
        return _values(NS, key, _SHARED, **fields)
    return _values(SHADOW, key, _MINE, **fields)


def _hidden_then(way: str) -> tuple[str, ...]:
    """The key `m` with a version the reader reads, a hidden one above it, which is the
    key's head at the time asked, and one the reader reads after that time, today's
    head."""
    return (
        _values(NS, "m", _SHARED),
        _hidden(way, at=_BETWEEN),
        _values(NS, "m", _SHARED, at=_LATER),
    )


def _setup(*versions: str, heads: tuple[str, ...] | None = None) -> list[str]:
    """The history holding `versions`, and the heads `heads`, by default each version."""
    held = versions if heads is None else heads
    return [
        ddl("memory"),
        ddl("memory_versions"),
        ddl("namespaces"),
        ddl("org_retention"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {', '.join(versions)}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(held)}",
    ]


class _Recorded(KeptCH):
    """A `KeptCH` that keeps each statement it is sent with its parameters, and of each
    whether the request counts it."""

    def __init__(self, path: Path, setup: list[str]) -> None:
        path.mkdir()
        super().__init__(path, *setup)
        self.sent: list[tuple[str, dict[str, Any], bool]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> list[Any]:
        rows = await super().query_all(sql, params, **kw)
        self.sent.append((sql, dict(params or {}), not codes_only()))
        return rows

    def counted(self) -> list[tuple[str, dict[str, Any]]]:
        return [(sql, params) for sql, params, counted in self.sent if counted]


@pytest.fixture
def clickhouse(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Each read runs on clickhouse-local under the ClickHouse authority and the reader's
    label scope, with no erasure unfinished and no deletion to probe, on a clock that
    stands still at `_NOW`: `clickhouse(setup)` installs a client over a database `setup`
    makes."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(READER, targets=targets)

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    async def no_sizes(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        return [], [[] for _ in probes]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(past_time, "_fence", no_erasure)
    monkeypatch.setattr(past_time.store, "ledger_and_sizes", no_sizes)
    # Each page binds the second it started at, for the erasure fence, and judges the
    # retention window at now.
    monkeypatch.setattr(past_time.time, "time", ManualClock(t=_NOW.timestamp()).time)
    monkeypatch.setattr(past_time, "utc_now", lambda: _NOW)
    made = iter(range(100))

    def install(setup: list[str]) -> _Recorded:
        ch = _Recorded(tmp_path / f"db-{next(made)}", setup)
        monkeypatch.setattr(past_time, "get_client", lambda: ch)
        monkeypatch.setattr(ch_module, "get_client", lambda: ch)
        return ch

    return install


def _asked(world: datetime | None, **fields: Any) -> MemoryListInput:
    """The list at the record time asked, and about the world time `world`."""
    times = {"known_as_of": _ASKED} | ({"as_of": world} if world else {})
    return MemoryListInput(org=ORG, namespace=NS, agent="a", **times, **fields)


async def _pages(world: datetime | None, limit: int) -> list[tuple[Any, Any]]:
    """Every page of the list, each as its answer less its cursor, and the key the cursor
    continues after: a cursor is sealed afresh on each page."""
    pages: list[tuple[Any, Any]] = []
    cursor: str | None = None
    while True:
        input = _asked(world, limit=limit, cursor=cursor)
        asked = past_time_list.asked(input)
        assert asked is not None
        out = await past_time_list.list_at(input, *asked)
        cursor = out.next_cursor
        after = None
        if cursor is not None:
            again = past_time_list.asked(_asked(world, limit=limit, cursor=cursor))
            assert again is not None
            after = again[1]
        pages.append((out.model_dump(exclude={"next_cursor"}), after))
        if cursor is None:
            return pages


def _listed(pages: list[tuple[Any, Any]]) -> list[str]:
    return [entry["memory_key"] for page, _ in pages for entry in page["entries"]]


async def _list(
    clickhouse: Any, setup: list[str], *, world_time: bool | datetime, limit: int
) -> tuple[list[tuple[Any, Any]], list[tuple[str, dict[str, Any]]]]:
    """Every page of the list over a namespace `setup` makes, and the statements the
    request counted: about the time asked as a world time too with `world_time`, or
    about the world time it names."""
    ch = clickhouse(setup)
    about = world_time if isinstance(world_time, datetime) else _ASKED if world_time else None
    with request_work.http_owner({}):
        pages = await _pages(about, limit)
    return pages, ch.counted()


async def _runs(
    clickhouse: Any,
    held: tuple[str, ...],
    *,
    world_time: bool | datetime,
    limit: int,
    heads: tuple[str, ...] | None = None,
    kept: tuple[str, ...] = (),
) -> tuple[Any, Any]:
    """Every page of the list and the statements the request counted, over a namespace
    whose history holds the readable keys and `held`, and whose heads are those versions
    or the readable keys and `heads`, and over one whose history holds the readable keys
    and `kept` alone, with the same heads. Both list the readable keys alone."""
    with_heads = None if heads is None else (*_READABLE, *heads)
    runs = [
        await _list(
            clickhouse,
            _setup(*_READABLE, *held, heads=with_heads),
            world_time=world_time,
            limit=limit,
        ),
        await _list(
            clickhouse,
            _setup(*_READABLE, *kept, heads=with_heads),
            world_time=world_time,
            limit=limit,
        ),
    ]
    for pages, _ in runs:
        assert _listed(pages) == ["a", "z"]
    return runs[0], runs[1]


def _behind(pages: list[tuple[Any, Any]]) -> list[tuple[str, int]]:
    """The keys every page counts as left out by a history that is behind or a retention
    window: a window in force also reports that keys may have left, with no count."""
    return [
        (gap["reason"], gap["count"])
        for page, _ in pages
        for gap in page["coverage"]["gaps"]
        if gap["reason"] in ("pending", "retention_window") and gap["count"]
    ]


@pytest.mark.parametrize("limit", [1, 10])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("hidden", _HIDDEN)
async def test_a_list_beside_a_hidden_only_key_answers_and_counts_as_without_it(
    clickhouse: Any, hidden: str, world_time: bool, limit: int
) -> None:
    """Every page of `memory.list` at a past record time, alone and about a world time,
    lists the two keys the reader reads, and the statements the request counts, with
    their parameters, and every answer are those of a namespace that never held the key
    whose one version the reader may not read. Fails when the statement that names the
    keys reads them by the namespace's names alone: it names the hidden key, which takes
    a place among the keys a page names and checks, so pages of one send more
    statements, a second naming statement among them, and a page of ten checks the hidden
    key's bounds and head."""
    (pages, counted), (pages_without, counted_without) = await _runs(
        clickhouse, (_hidden(hidden),), world_time=world_time, limit=limit
    )
    assert pages == pages_without
    assert len(counted) == len(counted_without)
    assert counted == counted_without


@pytest.mark.parametrize("hidden", _HIDDEN)
async def test_a_list_about_a_world_time_before_1970_answers_as_without_a_hidden_key(
    clickhouse: Any, hidden: str
) -> None:
    """About a world time before 1970, which no stored start is at or before, the list
    serves a key whose version holds from no known start until a stated end, and one
    whose hidden head at the time asked has a start, so does not hold then, above such a
    version the reader reads. The page answers and counts as one over a namespace without
    a hidden key of the first shape. Fails when the statement that names the keys binds
    the world time as an unsigned second, since ClickHouse refuses the negative value, or
    judges the head: the second key is never named."""
    ended = {"valid_to": _WRITTEN}
    held = (
        _values(NS, "e", _SHARED, **ended),
        _values(NS, "m", _SHARED, **ended),
        _hidden(hidden, at=_BETWEEN),
        # Today's head, which the reader reads.
        _values(NS, "m", _SHARED, at=_LATER),
    )
    runs = [
        await _list(clickhouse, _setup(*held, *extra), world_time=_BEFORE_1970, limit=10)
        for extra in ((_hidden(hidden, key="g", **ended),), ())
    ]
    for pages, _ in runs:
        assert _listed(pages) == ["e", "m"]
    assert runs[0] == runs[1]


@pytest.mark.parametrize("hidden", _HIDDEN)
async def test_a_list_about_a_world_time_after_2106_judges_the_head(
    clickhouse: Any, hidden: str
) -> None:
    """About a world time past the end of a DateTime column, which every stored start is
    at or before, a key whose head at the time asked is hidden, above a version the
    reader reads, is left out as the head decides, and the page answers and counts as one
    over a namespace without the key. Fails when the statement binds the world time's
    seconds as they are: the value wraps to January 1970, no head starts by it, and the
    statement names the key for the readable version below."""
    with_key, without = await _runs(
        clickhouse, _hidden_then(hidden), world_time=_AFTER_2106, limit=10
    )
    assert with_key == without


@pytest.mark.parametrize("limit", [1, 10])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("hidden", _HIDDEN)
async def test_a_list_at_a_time_whose_head_then_is_hidden_counts_as_without_the_key(
    clickhouse: Any, hidden: str, world_time: bool, limit: int
) -> None:
    """A key whose head at the time asked is a version the reader may not read, above
    one it reads and below today's head, which it reads too, is not listed at that time,
    about the record alone or about a world time the head starts by, and the page answers
    and counts as one over a namespace without the key: the version that decides is the
    head then, which hides the key, so the statement that names the keys judges that
    version and leaves the key out. Fails when it names a key for any version it admits
    at the time asked."""
    with_key, without = await _runs(
        clickhouse, _hidden_then(hidden), world_time=world_time, limit=limit
    )
    assert with_key == without


@pytest.mark.parametrize("hidden", _HIDDEN)
async def test_a_key_whose_hidden_head_starts_after_the_world_time_is_listed(
    clickhouse: Any, hidden: str
) -> None:
    """About a world time, a key whose head at the time asked is hidden and stated to hold
    from after the world time, above a version the reader reads that holds then, is
    listed with that version: the head does not decide, so the statement that names the
    keys takes any live version the reader reads. Fails when it judges the head about a
    world time as it does about the record alone: the key is never named, and the list
    leaves out a version the read serves."""
    held = (
        _values(NS, "m", _SHARED),
        _hidden(hidden, at=_BETWEEN, valid_at=_LATER),
        # Today's head, which the reader reads.
        _values(NS, "m", _SHARED, at=_LATER),
    )
    pages, _ = await _list(clickhouse, _setup(*_READABLE, *held), world_time=True, limit=10)
    assert _listed(pages) == ["a", "m", "z"]
    entry = pages[0][0]["entries"][1]
    assert (entry["memory_key"], entry["version"]) == ("m", record_bound_ns(_WRITTEN))


@pytest.mark.parametrize("hidden", _HIDDEN)
async def test_a_page_names_its_keys_about_the_world_time_of_its_instants(
    clickhouse: Any, hidden: str
) -> None:
    """`past_time.read_scope` names a page's keys about the world time the instants it
    is given carry, as a read about a world time builds its scope with no head filter
    and no time of its own: a key whose hidden head starts after that world time, above
    a version the reader reads that holds then, is on the page with that version. Fails
    when the statement that names the keys is told any other world time than the
    instants': with none, it judges the key by its head and never names it."""
    held = (
        _values(NS, "m", _SHARED),
        _hidden(hidden, at=_BETWEEN, valid_at=_LATER),
        # Today's head, which the reader reads.
        _values(NS, "m", _SHARED, at=_LATER),
    )
    ch = clickhouse(_setup(*_READABLE, *held))
    input = _asked(_ASKED, limit=10)
    asked = past_time_list.asked(input)
    assert asked is not None and asked[0].world is not None
    served = list_served_statuses()
    with request_work.http_owner({}):
        page = await past_time.read_scope(
            past_time.store.ScopeQuery(ORG, NS, input.agent, input.user_id, input.session_id),
            asked[0],
            after=None,
            limit=10,
            stated_dates_only=False,
            rule=past_time.ReadRule(served, served, expiry_applies=False),
            lists=lambda answer: answer.found and answer.row is not None,
        )
    assert [key[3] for key in page.listed] == ["a", "m", "z"]
    row = page.answers[page.listed[1]].row
    assert row is not None and row.version == record_bound_ns(_WRITTEN)
    named = [params for sql, params in ch.counted() if "AS admitted" in sql]
    assert named and {params["w_s"] for params in named} == {int(_ASKED.timestamp())}


@pytest.mark.parametrize("hidden", _HIDDEN)
async def test_a_key_whose_hidden_head_follows_a_hidden_correction_is_listed(
    clickhouse: Any, hidden: str
) -> None:
    """About a world time, a key whose hidden head at the time asked is the copy
    `memory.amend` writes above a hidden bounded correction whose span starts and ends
    after the world time, above a version the reader reads that holds then, is listed
    with that version: the copy starts at the span's end, so it does not decide, the
    correction does not cover the world time, and the version below serves. Fails when
    the statement that names the keys judges the head about a world time as it does
    about the record alone: the key is never named."""
    held = (
        _values(NS, "m", _SHARED),
        _hidden(
            hidden,
            at=_BETWEEN,
            valid_at=_LATER,
            valid_to=_LATER + timedelta(days=1),
            trace="amend:fix",
        ),
        # The copy written above the correction, whose stated start `memory.amend`
        # moves to the span's end.
        _hidden(hidden, at=_BETWEEN + timedelta(hours=12), valid_at=_LATER + timedelta(days=1)),
        # Today's head, which the reader reads.
        _values(NS, "m", _SHARED, at=_LATER),
    )
    pages, _ = await _list(clickhouse, _setup(*_READABLE, *held), world_time=True, limit=10)
    assert _listed(pages) == ["a", "m", "z"]
    entry = pages[0][0]["entries"][1]
    assert (entry["memory_key"], entry["version"]) == ("m", record_bound_ns(_WRITTEN))


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("verdict", ["pending", "not_retained"])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_key_hidden_at_the_bound_answers_as_without_its_hidden_version(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, verdict: str, world_time: bool
) -> None:
    """A key whose one version at the time asked is hidden, and whose head today the
    reader reads, answers and counts as in a namespace without that hidden version,
    whatever that head answers: one the history holds no row of (`pending`), counted
    once on both, or one in the history past its expiry under a retention window
    (`not_retained`), counted on neither. Fails when the statement that names the keys
    names the key, since the head check answers before the label check and the page
    reads its bounds and head, or when the statement that reads the heads the history
    lacks counts the hidden version as the key's history: the key adds no `pending` gap
    where the namespace without that version adds one."""
    hidden = _hidden(way)
    if verdict == "pending":
        # Today's head, which the history holds no row of.
        heads: tuple[str, ...] = (_values(NS, "m", _SHARED, at=_LATER),)
        kept: tuple[str, ...] = ()
    else:
        monkeypatch.setattr(settings, "retention_memory_days", 3650)
        expired = _values(NS, "m", _SHARED, at=_LATER, expires_at=_LATER + timedelta(days=1))
        heads, kept = (expired,), (expired,)
    (pages, counted), (pages_without, counted_without) = await _runs(
        clickhouse, (hidden, *kept), world_time=world_time, limit=10, heads=heads, kept=kept
    )
    assert _behind(pages) == ([("pending", 1)] if verdict == "pending" else [])
    assert pages == pages_without
    assert counted == counted_without


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("shape", ["pending", "pending_at_the_bound", "not_retained"])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_key_whose_head_then_is_hidden_counts_the_gap_of_its_head_today(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, shape: str, world_time: bool
) -> None:
    """A key with a version the reader reads, a hidden one above it that is the head at
    the time asked, and a head today the reader reads that the history lacks (`pending`,
    written after that time or at or before it) or that is in the history and past the
    retention window (`not_retained`) is counted in that gap, once, as in the namespace
    without the hidden version, which names the key for the readable one, and as a read
    by key answers it: the head check answers before the label check. Every page answers
    as in that namespace. Fails when the statement that reads the heads the history lacks
    passes over every key with a history row the reader reads: the statement that names
    the keys leaves this one out, and no gap counts it."""
    readable = _values(NS, "m", _SHARED)
    hidden = _hidden(way, at=_BETWEEN)
    if shape == "pending":
        heads: tuple[str, ...] = (_values(NS, "m", _SHARED, at=_LATER),)
        history: tuple[str, ...] = ()
    elif shape == "pending_at_the_bound":
        heads, history = (_values(NS, "m", _SHARED, at=_BETWEEN + timedelta(hours=12)),), ()
    else:
        monkeypatch.setattr(settings, "retention_memory_days", 3650)
        expired = _values(NS, "m", _SHARED, at=_LATER, expires_at=_LATER + timedelta(days=1))
        heads, history = (expired,), (expired,)
    (pages, _), (pages_without, _) = await _runs(
        clickhouse,
        (readable, hidden, *history),
        world_time=world_time,
        limit=10,
        heads=heads,
        kept=(readable, *history),
    )
    reason = "retention_window" if shape == "not_retained" else "pending"
    assert _behind(pages_without) == [(reason, 1)]
    assert pages == pages_without


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("shape", ["below_the_head", "above_a_delete"])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_hidden_version_that_decides_nothing_moves_no_gap(
    clickhouse: Any, way: str, shape: str, world_time: bool
) -> None:
    """A key whose head today the reader reads and the history lacks, with a hidden
    version below the head at the time asked (`below_the_head`), or above a delete the
    reader reads that the namespace without the hidden version takes as the head then
    (`above_a_delete`), counts as in that namespace: once as `pending` where the readable
    head then is named and judged, and in no gap where that head is a delete, which the
    namespace without the hidden version names no key for. Fails when the statement that
    reads the heads the history lacks counts a key the naming statement names, or one a
    namespace without the hidden version would not name."""
    if shape == "below_the_head":
        readable: tuple[str, ...] = (_hidden(way), _values(NS, "m", _SHARED, at=_BETWEEN))
        kept: tuple[str, ...] = (_values(NS, "m", _SHARED, at=_BETWEEN),)
        expected = [("pending", 1)]
    else:
        delete = _values(NS, "m", _SHARED, deleted=True)
        readable, kept, expected = (delete, _hidden(way, at=_BETWEEN)), (delete,), []
    heads = (_values(NS, "m", _SHARED, at=_LATER),)
    (pages, _), (pages_without, _) = await _runs(
        clickhouse, readable, world_time=world_time, limit=10, heads=heads, kept=kept
    )
    assert _behind(pages_without) == expected
    assert pages == pages_without


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("readable_status", ["active", "superseded"])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_hidden_row_of_the_head_version_changes_no_page(
    clickhouse: Any, way: str, readable_status: str, world_time: bool
) -> None:
    """A key whose head version at the time asked has a row the reader reads and a hidden
    row in the other name, in another status, answers and counts, with the statements the
    request counts and their parameters, as in the namespace without the hidden row: it
    is listed with the readable row while that row's status is served, left out with no
    gap while it is not, and never counted as `below_precision`. Fails when the statement
    that names the keys judges the head version by every row of it: the two rows differ,
    so it names the key whatever the readable row passes and the page adds
    `below_precision`, and when the walk may take the hidden row, which hides the key."""
    other = "superseded" if readable_status == "active" else "active"
    readable = _readable(way, status=readable_status)
    runs = [
        await _list(clickhouse, _setup(*_READABLE, *held), world_time=world_time, limit=10)
        for held in ((readable, _hidden(way, status=other)), (readable,))
    ]
    listed = ["a", "m", "z"] if readable_status == "active" else ["a", "z"]
    assert _listed(runs[1][0]) == listed
    assert runs[0] == runs[1]


async def _read_key(
    clickhouse: Any,
    versions: tuple[str, ...],
    heads: tuple[str, ...],
    at: datetime,
    world: datetime | None = None,
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """What a read of the key `m` at the record time `at`, about the world time `world`
    when one is given, answers over a namespace whose history holds `versions` and whose
    heads are `heads`, with its coverage, and the statements the request counted."""
    ch = clickhouse(_setup(*versions, heads=heads))
    instants = resolve_instants(known_as_of=at, as_of=world, now=_NOW)
    assert instants is not None
    with request_work.http_owner({}):
        read = await past_time.read_keys(ORG, NS, ("a", "-", "-"), ["m"], instants)
    answer = read.answers["m"]
    row = answer.row
    return (
        answer.verdict,
        None if row is None else row.version,
        answer.since,
        answer.superseded_at,
        answer.decision.status_dated,
        sorted(answer.gaps),
        answer.dropped,
        read.coverage.model_dump(),
    ), ch.counted()


@pytest.mark.parametrize("at", [_ASKED, _LATER + timedelta(hours=2)])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_read_by_key_whose_head_the_history_lacks_is_pending_beside_a_hidden_version(
    clickhouse: Any, way: str, at: datetime
) -> None:
    """A key whose head today the reader reads and the history lacks answers `pending` at
    a time before that head, and at one after it, as in the namespace without a hidden
    version written later under the key's other name: the history is behind the head
    whatever the reader may not read. Fails when the head check compares the head with
    the newest version of the history the reader may not read too: that hidden version
    is above the head, so the key is served from the version below the time asked, or
    answers as hidden after the hidden version."""
    readable, today = _readable(way), _readable(way, at=_LATER)
    hidden = _hidden(way, at=_LATER + timedelta(hours=1))
    with_hidden = await _read_key(clickhouse, (readable, hidden), (today, hidden), at)
    without = await _read_key(clickhouse, (readable,), (today,), at)
    assert without[0][0] == "pending"
    assert with_hidden == without


@pytest.mark.parametrize("shape", ["marked", "next", "newest", "deleted"])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_hidden_version_changes_no_field_of_a_served_version(
    clickhouse: Any, way: str, shape: str
) -> None:
    """A read by key that serves a version the reader reads answers every field as in the
    namespace without a hidden version under the key's other name: `status_dated` beside
    a hidden version one stamp below the one served (`marked`), `superseded_at` beside one
    between the time asked and the next version the reader reads (`next`), and `since`
    beside one above every version the reader reads, in another status (`newest`) or a
    delete (`deleted`). Fails when the rule dates a status by the version below whatever
    its label, or when the bounds take the next version, the newest one and the last
    delete from every version of the key."""
    first = _readable(way)
    if shape == "marked":
        below = record_bound_ns(_BETWEEN)
        served = _readable(way, at=_BETWEEN, version=below + 1)
        hidden = _hidden(way, at=_BETWEEN, version=below)
        versions, heads = (first, served), (served,)
    else:
        today = _readable(way, at=_LATER)
        if shape == "next":
            hidden = _hidden(way, at=_ASKED + timedelta(hours=1))
        else:
            hidden = _hidden(
                way, at=_LATER + timedelta(hours=1), status="superseded", deleted=shape == "deleted"
            )
        versions, heads = (first, today), (today,)
    with_hidden = await _read_key(clickhouse, (*versions, hidden), (*heads, hidden), _ASKED)
    without = await _read_key(clickhouse, versions, heads, _ASKED)
    assert without[0][0] == "value"
    assert with_hidden == without


@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_read_by_key_dates_its_first_write_by_the_versions_it_reads(
    clickhouse: Any, way: str
) -> None:
    """A key with no version at the time asked, whose readable version was first written
    after that time, answers `no_recorded_assertion`, as in the namespace without a
    hidden version first written before it: nothing the reader reads was held then.
    Fails when the bounds take the first write from every version: the hidden one's
    earlier first write makes the key answer `not_retained`, which says a version of it
    was held then."""
    readable = _readable(way, at=_LATER, first=_LATER)
    hidden = _hidden(way, at=_LATER + timedelta(hours=1))
    with_hidden = await _read_key(clickhouse, (readable, hidden), (readable, hidden), _ASKED)
    without = await _read_key(clickhouse, (readable,), (readable,), _ASKED)
    assert without[0][0] == "no_recorded_assertion"
    assert with_hidden == without


@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_hidden_correction_moves_no_start_of_the_version_above_it(
    clickhouse: Any, way: str
) -> None:
    """About a world time, a version the reader reads above a hidden bounded correction,
    whose span starts after the world time, serves from its own start, as in the
    namespace without the correction. Fails when the rule takes the version below from
    every version: it lifts the start of the version above to the end of the hidden
    correction's span, past the world time, and serves the version below it instead."""
    first, copy = _readable(way), _readable(way, at=_ASKED)
    span = {
        "valid_at": datetime(2026, 1, 10, tzinfo=UTC),
        "valid_to": datetime(2026, 1, 20, tzinfo=UTC),
    }
    correction = _hidden(way, at=_BETWEEN, trace="amend:span", **span)
    at, world = _LATER + timedelta(hours=2), datetime(2026, 1, 5, tzinfo=UTC)
    with_hidden = await _read_key(
        clickhouse, (first, correction, copy), (copy, correction), at, world
    )
    without = await _read_key(clickhouse, (first, copy), (copy,), at, world)
    assert without[0][:2] == ("value", record_bound_ns(_ASKED))
    assert with_hidden == without


@pytest.mark.parametrize("way", _HIDDEN)
async def test_memory_history_hides_a_key_whose_head_it_lacks_beside_a_hidden_version(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """`memory.history` of a key whose head today the reader reads and the history lacks
    lists none of its versions, as in the namespace without a hidden version written
    later under the key's other name: the history is behind the head, and the version it
    lacks may withhold those below. Fails when the head check compares the head with
    the newest version the reader may not read too: that version is above the head, so
    the history serves the versions below it."""

    async def nothing_refused(*_: Any, **__: Any) -> set[int]:
        return set()

    monkeypatch.setattr(past_time, "refused_texts", nothing_refused)
    readable, today = _readable(way), _readable(way, at=_LATER)
    hidden = _hidden(way, at=_LATER + timedelta(hours=1))
    identity = Identity(org=ORG, namespace=NS, agent="a", user_id="-", session_id="-")

    async def listed(versions: tuple[str, ...], heads: tuple[str, ...]) -> Any:
        ch = clickhouse(_setup(*versions, heads=heads))
        with request_work.http_owner({}):
            rows = await history.list_history(identity, "m", scope=WHOLE_NAMESPACE, ch=ch)
            guard = await past_time.history_guard(ORG, NS, "m", rows, int(_NOW.timestamp()))
        read = [r.version for r in rows]
        return read, [r.version for r in rows if not guard.hides(r)], ch.counted()

    with_hidden = await listed((readable, hidden), (today, hidden))
    without = await listed((readable,), (today,))
    assert without[0] and without[1] == []
    assert with_hidden == without


def _user_erasure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A user erasure of another user unfinished: the erasure fence drops every key that
    holds a version a consolidation wrote."""
    erasure = ("user_id", "someone-else")

    async def user_erasure(*_: Any) -> past_time.Fence:
        return past_time._fence_of([erasure], NS)

    async def with_sizes(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        return [erasure], [[] for _ in probes]

    # A page reads the ledger with the refusal sizes, and reads it alone after the heads
    # statement.
    monkeypatch.setattr(past_time, "_fence", user_erasure)
    monkeypatch.setattr(past_time.store, "ledger_and_sizes", with_sizes)


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_key_counted_for_a_hidden_version_is_dropped_by_the_fence_as_without_it(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, world_time: bool
) -> None:
    """While a user erasure is unfinished, a key whose hidden version decides at the time
    asked, above a readable version a consolidation wrote, with a head today the history
    lacks, counts in no gap, as in the namespace without the hidden version: that one
    names the key and the erasure fence drops it for the consolidated version, as a read
    by key does. Fails when the statement that reads the heads the history lacks returns
    the key with no word of its versions: the fence judges it by its identity alone and
    the page counts it as `pending`."""
    _user_erasure(monkeypatch)
    readable = _values(NS, "m", _SHARED, tags=("consolidated",))
    hidden = _hidden(way, at=_BETWEEN)
    heads = (_values(NS, "m", _SHARED, at=_LATER),)
    (pages, _), (pages_without, _) = await _runs(
        clickhouse,
        (readable, hidden),
        world_time=world_time,
        limit=10,
        heads=heads,
        kept=(readable,),
    )
    assert _behind(pages_without) == []
    assert pages == pages_without


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_key_written_again_after_the_bound_counts_the_gap_of_its_new_head(
    clickhouse: Any, way: str, world_time: bool
) -> None:
    """A key whose hidden version decides at the time asked, above a version the reader
    reads, then deleted and written again after the settle window, with a new head the
    history lacks, counts once as `pending`, as in the namespace without the hidden
    version, which names the key for its life at that time, and as a read by key
    answers. Fails when the heads statement leaves out every head first written after
    the settle window: the new life's head is one, so no gap counts the key."""
    readable = _values(NS, "m", _SHARED)
    hidden = _hidden(way, at=_BETWEEN)
    deleted = _values(NS, "m", _SHARED, at=_ASKED + timedelta(hours=1), deleted=True)
    heads = (_values(NS, "m", _SHARED, at=_LATER, first=_LATER),)
    (pages, _), (pages_without, _) = await _runs(
        clickhouse,
        (readable, hidden, deleted),
        world_time=world_time,
        limit=10,
        heads=heads,
        kept=(readable, deleted),
    )
    assert _behind(pages_without) == [("pending", 1)]
    assert pages == pages_without


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_hidden_consolidated_version_drops_a_counted_key_as_a_read_by_key_drops_it(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, world_time: bool
) -> None:
    """While a user erasure is unfinished, a key whose hidden version decides at the time
    asked and was written by a consolidation, above a version the reader reads, with a
    head today the history lacks, counts in no gap: a read by key drops the key for the
    hidden version, and the page drops it too, judging every version at or below that
    time, where a read by key judges its 256 newest. The namespace without the hidden
    version counts it as `pending`: the fence fails closed on what the reader may not
    read. Fails when the statement that reads the heads the history lacks says whether a
    consolidation wrote a version of the key from the readable versions alone: the page
    counts the key as `pending` while a read by key answers as for a key that never
    existed."""
    _user_erasure(monkeypatch)
    readable = _values(NS, "m", _SHARED)
    hidden = _hidden(way, at=_BETWEEN, tags=("consolidated",))
    heads = (_values(NS, "m", _SHARED, at=_LATER),)
    world = _ASKED if world_time else None
    read, _ = await _read_key(clickhouse, (readable, hidden), heads, _ASKED, world)
    assert read[6], "a read by key keeps the key"
    (pages, _), (pages_without, _) = await _runs(
        clickhouse,
        (readable, hidden),
        world_time=world_time,
        limit=10,
        heads=heads,
        kept=(readable,),
    )
    assert _behind(pages) == []
    assert _behind(pages_without) == [("pending", 1)]


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_key_with_no_readable_version_keeps_its_gap_beside_a_hidden_consolidated_one(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, world_time: bool
) -> None:
    """While a user erasure is unfinished, a key whose one version at the time asked is
    hidden and was written by a consolidation, with a head today the reader reads and
    the history lacks, counts once as `pending`, as in the namespace without the hidden
    version: the heads statement finds the key by its lack of a readable history row and
    the fence judges it by its identity, so the hidden consolidated version does not drop
    it, though a read by key drops it. Fails when the page judges such a key by its
    hidden versions."""
    _user_erasure(monkeypatch)
    hidden = _hidden(way, tags=("consolidated",))
    heads = (_values(NS, "m", _SHARED, at=_LATER),)
    world = _ASKED if world_time else None
    read, _ = await _read_key(clickhouse, (hidden,), heads, _ASKED, world)
    assert read[6], "a read by key keeps the key"
    (pages, _), (pages_without, _) = await _runs(
        clickhouse, (hidden,), world_time=world_time, limit=10, heads=heads
    )
    assert _behind(pages_without) == [("pending", 1)]
    assert pages == pages_without


@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_key_whose_readable_versions_decide_nothing_about_the_world_time_counts_no_gap(
    clickhouse: Any, way: str
) -> None:
    """About a world time, a key whose hidden version decides, above two readable rows of
    one version that differ in status, are deletes and start after the world time, with a
    readable live version below them and a head today the history lacks, counts in no
    gap, as in the namespace without the hidden version: there no version decides, so
    the naming statement leaves the key out whatever its rows of the head version, and
    no gap counts it. Fails when the statement that reads the heads the history lacks
    adds a key for its readable head then alone, without asking whether a readable
    version may decide: the rows of that head differ, so it adds the key and the page
    counts it as `pending`."""
    deleted = {"at": _BETWEEN, "deleted": True, "valid_at": _LATER}
    readable = (
        _values(NS, "m", _SHARED),
        _values(NS, "m", _SHARED, status="active", **deleted),
        _values(SHADOW, "m", _MINE, status="superseded", **deleted),
    )
    hidden = _hidden(way, at=_BETWEEN + timedelta(hours=12))
    heads = (_values(NS, "m", _SHARED, at=_LATER),)
    (pages, _), (pages_without, _) = await _runs(
        clickhouse, (*readable, hidden), world_time=True, limit=10, heads=heads, kept=readable
    )
    assert _behind(pages_without) == []
    assert pages == pages_without


def _query(world_time: bool) -> Any:
    """The scope of the whole namespace, about the record alone or about a world time."""
    return past_time.store.ScopeQuery(
        ORG,
        NS,
        "*",
        "*",
        "*",
        head=None if world_time else past_time.store.HeadFilters(list_served_statuses()),
    )


async def _named(ch: Any, world_time: bool) -> list[str]:
    """The keys `store.keys_at` names at the time asked."""
    named = await past_time.store.keys_at(
        _query(world_time),
        record_bound_ns(_ASKED),
        scope=WHOLE_NAMESPACE,
        after=None,
        limit=10,
        since_s=int(_NOW.timestamp()),
        margin_s=60,
        world=_ASKED if world_time else None,
        ch=ch,
    )
    return [r.key[3] for r in named]


# The rows that share a key's head version, one in the namespace and one in the shadow:
# whether each is one the reader reads.
_PAIRS = [(True, False), (False, True), (False, False)]


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize(("in_namespace", "in_shadow"), _PAIRS)
async def test_a_key_is_named_when_a_row_of_its_head_version_is_readable(
    clickhouse: Any, in_namespace: bool, in_shadow: bool, world_time: bool
) -> None:
    """`store.keys_at` names a key whose head version at the bound has two rows, one in
    the namespace and one in the shadow, when the reader reads either of them, and does
    not name it when it reads neither: about the record alone, and about a world time
    the head starts by. Fails when the statement judges one row of the head version,
    chosen by its state, alone: a key whose other row the reader reads is left out,
    though the read may serve that row."""
    ns_row = _values(NS, "m", _SHARED) if in_namespace else _values(NS, "m", _SHARED, (REMOVAL,))
    shadow_row = _values(SHADOW, "m", _MINE if in_shadow else _THEIRS)
    named = await _named(clickhouse(_setup(ns_row, shadow_row)), world_time)
    assert named == (["m"] if in_namespace or in_shadow else [])


async def test_a_key_is_named_about_a_world_time_for_a_live_row_tied_with_a_delete(
    clickhouse: Any,
) -> None:
    """About a world time, `store.keys_at` names a key whose hidden head starts after the
    world time, above a version with a row the reader reads and a hidden delete: the
    rule orders the versions by version alone, so when the live row is read first it
    serves. Fails when the statement asks for a live version above the last delete
    rather than one not below it."""
    held = (
        _values(NS, "m", _SHARED),
        _values(SHADOW, "m", _THEIRS, deleted=True),
        _hidden("under-a-removal", at=_BETWEEN, valid_at=_LATER),
    )
    assert await _named(clickhouse(_setup(*held)), world_time=True) == ["m"]


@pytest.mark.parametrize("world_time", [False, True])
def test_a_scope_with_nothing_to_leave_out_names_keys_with_the_plain_statement(
    world_time: bool,
) -> None:
    """Under a label scope that reads no label column, every row the statement that names
    the keys reads is one the condition admits, so it tests no version by label, reads
    no start for a world time and binds no world time. Fails when it renders the label
    test whatever the scope: each list about a world time then reads the start columns
    of every version for nothing."""
    sql, params = past_time.store.scope_reduction(
        _query(world_time),
        record_bound_ns(_ASKED),
        scope=WHOLE_NAMESPACE,
        label=LabelScope(targets=(NS,)),
        after=None,
        limit=10,
        since_s=int(_NOW.timestamp()),
        margin_s=60,
        world=_ASKED if world_time else None,
    )
    assert "admitted" not in sql and "temporal_anchor" not in sql
    assert "w_s" not in params


# The first version stamp of a key with a long history, and the stamps between two of its
# versions, so a hidden version fits between any two.
_LONG_FROM, _STEP = record_bound_ns(_WRITTEN), 10
_KEY_M = ("a", "-", "-", "m")


def _long(count: int, *, first_holds: bool) -> tuple[str, ...]:
    """`count` versions of `m` the reader reads, `_STEP` stamps apart, each stated to hold
    from after the time asked, the lowest from its first write when `first_holds`."""
    return tuple(
        _values(
            NS,
            "m",
            _SHARED,
            version=_LONG_FROM + i * _STEP,
            valid_at=None if first_holds and i == 0 else _LATER,
        )
        for i in range(count)
    )


# The versions of the cap whose lowest one decides about the time asked (`served_below`),
# and one fewer, none of which decides (`one_short`).
_CAP_SHAPES = {
    "served_below": past_time.store.VERSIONS_PER_KEY,
    "one_short": past_time.store.VERSIONS_PER_KEY - 1,
}


@pytest.mark.parametrize("shape", list(_CAP_SHAPES))
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_hidden_version_takes_no_place_among_the_versions_a_read_by_key_walks(
    clickhouse: Any, way: str, shape: str
) -> None:
    """About a world time, a key whose readable versions all start after it but the
    lowest (`served_below`, as many as one read walks) or every one (`one_short`, one
    fewer), with a hidden version below the newest of them that starts after it too,
    answers and sends the statements, with their parameters, as in the namespace without
    the hidden version: with the lowest version, and with no version and no gap. Fails
    when the versions one read walks count the hidden version: the lowest readable
    version is left unread, so the key answers with no version and a `cut` gap, and a
    key one short of the cap answers with that gap too."""
    count = _CAP_SHAPES[shape]
    readable = _long(count, first_holds=shape == "served_below")
    hidden = _hidden(way, version=_LONG_FROM + (count - 1) * _STEP - _STEP // 2, valid_at=_LATER)
    today = _values(NS, "m", _SHARED, at=_LATER)
    with_hidden = await _read_key(
        clickhouse, (*readable, hidden, today), (today, hidden), _ASKED, _ASKED
    )
    without = await _read_key(clickhouse, (*readable, today), (today,), _ASKED, _ASKED)
    if shape == "served_below":
        assert without[0][:2] == ("value", _LONG_FROM)
    else:
        assert without[0][0] == "no_recorded_assertion" and without[0][5] == []
    assert with_hidden == without


@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_list_counts_no_cut_for_a_hidden_version_among_a_keys_versions(
    clickhouse: Any, way: str
) -> None:
    """About a world time, a list over a key one version short of what one read walks,
    none of which starts by then, below a hidden version that starts after it too,
    answers and counts, with the statements the request counts and their parameters, as
    in the namespace without the hidden version: the key is not listed and no gap counts
    it. Fails when the versions one read walks count the hidden version: the key's list
    is full, so the page counts the key under `cut`."""
    readable = _long(_CAP_SHAPES["one_short"], first_holds=False)
    hidden = _hidden(way, version=_LONG_FROM + len(readable) * _STEP, valid_at=_LATER)
    today = _values(NS, "m", _SHARED, at=_LATER)
    runs = [
        await _list(
            clickhouse,
            _setup(*_READABLE, *readable, *extra, today, heads=(*_READABLE, today, *extra)),
            world_time=True,
            limit=10,
        )
        for extra in ((hidden,), ())
    ]
    pages_without = runs[1][0]
    assert _listed(pages_without) == ["a", "z"]
    assert "cut" not in [g["reason"] for page, _ in pages_without for g in page["coverage"]["gaps"]]
    assert runs[0] == runs[1]


# A read of named versions: the versions of `m` the reader reads, and where the hidden one
# sits among them. `between` puts it below the newest of one fewer than the cap, and the
# read asks for the newest and the lowest; `above` puts it above the newest of the cap, and
# the read asks for it and the newest.
_NAMED_SHAPES = ("between", "above")


@pytest.mark.parametrize("shape", _NAMED_SHAPES)
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_read_of_named_versions_sends_the_statements_of_a_namespace_without_a_hidden_one(
    clickhouse: Any, way: str, shape: str
) -> None:
    """A read of named versions of a key with a hidden version among the versions at or
    below the newest one asked sends the statements, with their parameters, and answers
    each readable version asked as in the namespace without the hidden version. Fails
    when a read that reads a key again below a full list judges the list, and whether a
    version asked is below its newest, by the hidden version too: the list of one fewer
    than the cap with the hidden version reads as full, and the hidden version above the
    cap reads as its newest, so the read reads the key a second time at the lower
    version asked."""
    cap = past_time.store.VERSIONS_PER_KEY
    count = cap - 1 if shape == "between" else cap
    readable = _long(count, first_holds=False)
    newest = _LONG_FROM + (count - 1) * _STEP
    if shape == "between":
        stamp = newest - _STEP // 2
        asked = [(_KEY_M, newest), (_KEY_M, _LONG_FROM)]
    else:
        stamp = newest + _STEP
        asked = [(_KEY_M, stamp), (_KEY_M, newest)]
    hidden = _hidden(way, version=stamp)
    today = _values(NS, "m", _SHARED, at=_LATER)

    async def read(versions: tuple[str, ...], heads: tuple[str, ...]) -> Any:
        ch = clickhouse(_setup(*versions, heads=heads))
        with request_work.http_owner({}):
            out = await past_time.read_versions(ORG, NS, asked, started_s=int(_NOW.timestamp()))
        readable_asked = [target for target in asked if target[1] != stamp]
        answers = [
            (out.answers[t].verdict, out.answers[t].dropped, sorted(out.answers[t].gaps))
            for t in readable_asked
        ]
        return answers, ch.counted()

    with_hidden = await read((*readable, hidden, today), (today, hidden))
    without = await read((*readable, today), (today,))
    assert [verdict for verdict, _, _ in without[0]] == ["value"] * len(without[0])
    assert with_hidden == without


@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_hidden_row_at_the_last_version_a_read_walks_is_left_out_as_without_it(
    clickhouse: Any, way: str
) -> None:
    """About a world time, a key with one more readable version than one read walks,
    whose lowest alone starts by then, and a hidden row at the version of the last one
    the read walks, which starts by then too, answers and sends the statements as in the
    namespace without the hidden row: with no version and a `cut` gap. Fails when the
    read keeps a row with as many readable rows above it as it walks, which holds the
    lowest version and the hidden row, or when it orders the rows of one version in no
    set way, which can put the hidden row above the readable one: either way the hidden
    row decides, and the key answers as one the reader may not read."""
    cap = past_time.store.VERSIONS_PER_KEY
    tied = _LONG_FROM + _STEP
    readable = tuple(r for i, r in enumerate(_long(cap + 1, first_holds=True)) if i != 1)
    twin = _readable(way, version=tied, valid_at=_LATER)
    hidden = _hidden(way, version=tied)
    today = _values(NS, "m", _SHARED, at=_LATER)
    with_hidden = await _read_key(
        clickhouse, (*readable, twin, hidden, today), (today, twin, hidden), _ASKED, _ASKED
    )
    without = await _read_key(clickhouse, (*readable, twin, today), (today, twin), _ASKED, _ASKED)
    assert without[0][0] != "value" and "cut" in without[0][5]
    assert with_hidden == without


@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_list_judged_again_under_a_fence_keeps_a_hidden_row_of_the_served_version(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """While a user erasure is unfinished, a list about a world time over a key with one
    readable version fewer than one read walks, whose lowest alone starts by then, and a
    hidden row at that lowest version, answers and counts, with the statements the
    request counts, as in the namespace without the hidden row. Fails when the whole row
    of the served version takes the place of every row of its version: the hidden row
    reads as the served one when the fence judges the key again, the key's readable
    versions fill what one read walks, and the served version is no longer dated."""
    _user_erasure(monkeypatch)
    count = _CAP_SHAPES["one_short"]
    readable = tuple(r for i, r in enumerate(_long(count, first_holds=True)) if i != 0)
    served = _readable(way, version=_LONG_FROM)
    hidden = _hidden(way, version=_LONG_FROM, valid_at=_LATER)
    today = _values(NS, "m", _SHARED, at=_LATER)
    runs = [
        await _list(
            clickhouse,
            _setup(
                *_READABLE,
                *readable,
                served,
                *extra,
                today,
                heads=(*_READABLE, today, served, *extra),
            ),
            world_time=True,
            limit=10,
        )
        for extra in ((hidden,), ())
    ]
    assert _listed(runs[1][0]) == ["a", "m", "z"]
    assert runs[0] == runs[1]


@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_read_by_key_holds_a_key_whose_readable_version_is_below_its_hidden_ones(
    clickhouse: Any, way: str
) -> None:
    """About a world time, a read by key of a key whose one readable version, which
    starts by then, is below as many hidden versions under the namespace's other name as
    one read walks, each starting after then, answers and sends the statements as in the
    namespace without the hidden versions: with the readable version. Fails when the
    versions the identity is judged by count the hidden ones: its readable version is
    left out, the identity holds nothing, and the read widens to the user's other
    identities with a statement more and answers with no version."""
    cap = past_time.store.VERSIONS_PER_KEY
    held = _readable(way, version=_LONG_FROM)
    hidden = tuple(
        _hidden(way, version=_LONG_FROM + (i + 1) * _STEP, valid_at=_LATER) for i in range(cap)
    )
    today = _values(NS, "m", _SHARED, at=_LATER)
    with_hidden = await _read_key(
        clickhouse, (held, *hidden, today), (today, held, hidden[-1]), _ASKED, _ASKED
    )
    without = await _read_key(clickhouse, (held, today), (today, held), _ASKED, _ASKED)
    assert without[0][:2] == ("value", _LONG_FROM)
    assert with_hidden == without


def _key_of(count: int, hidden: int, *, key: str = "m") -> tuple[str, ...]:
    """`count` versions of `key` the reader reads, the lowest stated to hold from its first
    write, below `hidden` versions kept for another person that start after the time
    asked, `_STEP` stamps apart."""
    readable = tuple(
        _values(
            NS, key, _SHARED, version=_LONG_FROM + i * _STEP, valid_at=None if i == 0 else _LATER
        )
        for i in range(count)
    )
    above = tuple(
        _hidden(
            "kept-for-another", key=key, version=_LONG_FROM + (count + i) * _STEP, valid_at=_LATER
        )
        for i in range(hidden)
    )
    return readable + above


async def _read_keys(clickhouse: Any, versions: tuple[str, ...], keys: list[str]) -> Any:
    """What a read by key of `keys` at the time asked, about that time, answers over a
    namespace whose history holds `versions` and whose heads are the same rows."""
    clickhouse(_setup(*versions))
    instants = resolve_instants(known_as_of=_ASKED, as_of=_ASKED, now=_NOW)
    assert instants is not None
    with request_work.http_owner({}):
        read = await past_time.read_keys(ORG, NS, ("a", "-", "-"), keys, instants)
    return {
        k: (a.verdict, None if a.row is None else a.row.version) for k, a in read.answers.items()
    }


async def test_a_walk_past_its_rows_is_refused_as_too_broad(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read by key whose versions, with the hidden ones above the lowest it walks, pass
    the most rows a walk returns is refused with the 422 of a request too broad. Fails
    when the read returns them all, or when its overflow surfaces as a server fault."""
    monkeypatch.setattr(past_time.store, "WALK_ROWS_MAX", 3)
    with pytest.raises(ValidationError, match=r"narrow it \(fewer keys\)"):
        await _read_keys(clickhouse, _key_of(1, 3), ["m"])


async def test_the_statements_of_a_walk_share_its_rows(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read by key of two keys sent as one statement a key, each returning three rows,
    answers under a walk of six rows and is refused under one of five, which each
    statement alone fits. Fails when each statement is bounded alone: neither passes
    five rows, so the walk returns six."""
    monkeypatch.setattr(past_time.store, "chunks", lambda values: ([v] for v in values))
    versions = (*_key_of(1, 2, key="m1"), *_key_of(1, 2, key="m2"))
    monkeypatch.setattr(past_time.store, "WALK_ROWS_MAX", 6)
    answers = await _read_keys(clickhouse, versions, ["m1", "m2"])
    assert answers == {"m1": ("value", _LONG_FROM), "m2": ("value", _LONG_FROM)}
    monkeypatch.setattr(past_time.store, "WALK_ROWS_MAX", 5)
    with pytest.raises(ValidationError, match=r"narrow it \(fewer keys\)"):
        await _read_keys(clickhouse, versions, ["m1", "m2"])


async def test_a_read_by_key_has_a_budget_for_two_lists_a_key(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a budget of two rows for each list a walk may return, a read by key of two
    keys, each a readable version under two hidden ones, answers: six rows, under the
    budget of four lists, two a key (the identity asked and one it widens to). Fails
    when a walk's budget does not grow with its keys, such as for a definitions list at
    a past time, or grows by one list a key: two lists hold four rows and refuse it."""
    monkeypatch.setattr(past_time.store, "WALK_KEYS_MAX", 1)
    monkeypatch.setattr(past_time.store, "WALK_ROWS_MAX", 2)
    versions = (*_key_of(1, 2, key="m1"), *_key_of(1, 2, key="m2"))
    answers = await _read_keys(clickhouse, versions, ["m1", "m2"])
    assert answers == {"m1": ("value", _LONG_FROM), "m2": ("value", _LONG_FROM)}


async def test_the_rows_of_a_walk_are_those_its_statements_return(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two versions a key walked and a walk of three rows, a key of five readable
    versions answers with its newest: the statement reads five rows of the history and
    returns two. Fails when the bound counts the rows the statement reads before it keeps
    each key's list, which the label condition and the window count over."""
    monkeypatch.setattr(past_time.store, "VERSIONS_PER_KEY", 2)
    monkeypatch.setattr(past_time.store, "WALK_ROWS_MAX", 3)
    versions = tuple(_values(NS, "m", _SHARED, version=_LONG_FROM + i * _STEP) for i in range(5))
    answers = await _read_keys(clickhouse, versions, ["m"])
    assert answers == {"m": ("value", _LONG_FROM + 4 * _STEP)}


async def _read_named(
    clickhouse: Any, versions: tuple[str, ...], asked: list[tuple[Any, int]]
) -> list[tuple[str, int | None]]:
    """What a read of the versions `asked` answers over a namespace whose history holds
    `versions`, each answer's verdict and version."""
    clickhouse(_setup(*versions))
    with request_work.http_owner({}):
        out = await past_time.read_versions(ORG, NS, asked, started_s=int(_NOW.timestamp()))
    return [
        (out.answers[t].verdict, None if out.answers[t].row is None else out.answers[t].row.version)
        for t in asked
    ]


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled", "plain"])
async def test_a_read_of_named_versions_returns_each_version_once(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """With two versions walked a key, a read of the newest four of six readable versions
    holds each version under the versions asked once: five rows, under a walk of six.
    Fails when the key is read again below its list at each version asked, which returns
    eight rows for the windows that overlap, and the read is refused though nothing is
    hidden. Under a scope with nothing to leave out, which sets no budget, fails when the
    statement keeps a key's newest versions and not those under each version asked."""
    if not labelled:

        async def plain(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return LabelScope(targets=targets)

        monkeypatch.setattr(label_scope, "_loader", plain)
    monkeypatch.setattr(past_time.store, "VERSIONS_PER_KEY", 2)
    monkeypatch.setattr(past_time.store, "WALK_ROWS_MAX", 6)
    stamps = [_LONG_FROM + i * _STEP for i in range(6)]
    versions = tuple(_values(NS, "m", _SHARED, version=v) for v in stamps)
    asked = [(_KEY_M, v) for v in reversed(stamps[2:])]
    assert await _read_named(clickhouse, versions, asked) == [("value", v) for _, v in asked]


@pytest.mark.parametrize("way", _HIDDEN)
async def test_hidden_versions_under_several_versions_asked_count_once(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """With three versions walked a key, a read of the newest four of six readable
    versions, with two hidden versions between the third and the fourth asked, answers as
    the namespace without them under a walk of thirteen rows: eight rows with them, six
    without. Fails when the key is read again at each version asked below its list: the
    two windows that hold the hidden versions return them twice, sixteen rows, and two
    hidden versions decide a refusal of a read that twelve readable rows fit."""
    monkeypatch.setattr(past_time.store, "VERSIONS_PER_KEY", 3)
    monkeypatch.setattr(past_time.store, "WALK_ROWS_MAX", 13)
    stamps = [_LONG_FROM + i * _STEP * 10 for i in range(6)]
    readable = tuple(_values(NS, "m", _SHARED, version=v) for v in stamps)
    hidden = tuple(_hidden(way, version=stamps[2] + i * _STEP) for i in (1, 2))
    asked = [(_KEY_M, v) for v in reversed(stamps[2:])]
    without = await _read_named(clickhouse, readable, asked)
    assert without == [("value", v) for _, v in asked]
    assert await _read_named(clickhouse, readable + hidden, asked) == without


async def test_a_read_of_named_versions_has_a_budget_for_a_list_a_version_asked(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one version walked a key and a budget of two rows for each list a walk may
    return, a read of one key at four readable versions answers each: four rows, one
    under each version asked, under the budget of four lists. Fails when the read's
    budget is sized by its keys, or is one budget whatever it asks: one list holds two
    rows and refuses it."""
    monkeypatch.setattr(past_time.store, "VERSIONS_PER_KEY", 1)
    monkeypatch.setattr(past_time.store, "WALK_KEYS_MAX", 1)
    monkeypatch.setattr(past_time.store, "WALK_ROWS_MAX", 2)
    stamps = [_LONG_FROM + i * _STEP for i in range(4)]
    versions = tuple(_values(NS, "m", _SHARED, version=v) for v in stamps)
    asked = [(_KEY_M, v) for v in reversed(stamps)]
    assert await _read_named(clickhouse, versions, asked) == [("value", v) for _, v in asked]


# Every column of a version that comes of its content, and a value for each.
_CONTENT = (
    "value_json, entities, concepts, files, evidence, grounding, rejection_reason,"
    " lock_reason, expire_reason, content_sha256, verified_sha256, capture_sha256"
)
_CONTENT_VALUES = (
    "'{\"said\": \"v\"}', ['Ada'], ['ledger'], ['notes.md'], 'quoted', 'cited', 'refused',"
    " 'held', 'lapsed', 'c0ffee', 'beef', 'cafe'"
)


@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_hidden_version_comes_without_its_text_and_content(
    clickhouse: Any, way: str
) -> None:
    """A version the reader may not read comes, in a read of a key's versions with their
    text and in a read that names it, with its value, stored text and JSON text empty
    and every other column of its content at its type's default, while the readable
    version below it keeps them. Fails when the read gives a hidden version its text or
    its content."""
    readable_v, hidden_v = _LONG_FROM, _LONG_FROM + _STEP
    rows = (_readable(way, version=readable_v), _hidden(way, version=hidden_v))
    filled = ", ".join(f"{row[:-1]}, {_CONTENT_VALUES})" for row in rows)
    ch = clickhouse(
        [
            ddl("memory"),
            ddl("memory_versions"),
            ddl("namespaces"),
            ddl("org_retention"),
            f"INSERT INTO loom.memory_versions ({_COLUMNS}, {_CONTENT}) VALUES {filled}",
            f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(rows)}",
        ]
    )
    answered: list[dict[str, Any]] = []
    query_all = ch.query_all

    async def keeping(sql: str, params: Any = None, **kw: Any) -> Any:
        out = await query_all(sql, params, **kw)
        answered.extend(out)
        return out

    ch.query_all = keeping  # type: ignore[method-assign]
    bound = _LONG_FROM + 2 * _STEP
    store = past_time.store
    await store.versions_at(ORG, NS, [_KEY_M], bound, scope=WHOLE_NAMESPACE)
    asked = [(_KEY_M, hidden_v), (_KEY_M, readable_v)]
    await store.versions_naming(ORG, NS, asked, whole=asked, scope=WHOLE_NAMESPACE)
    content = [c.strip() for c in _CONTENT.split(",")]

    def columns(row: dict[str, Any]) -> list[Any]:
        sha = str(row["content_sha256"]).rstrip("\x00")
        return [
            row["value"],
            row["value_text"],
            *(row[c] for c in content[:-3]),
            sha,
            *(row[c] for c in content[-2:]),
        ]

    hidden = [columns(r) for r in answered if r["version"] == hidden_v]
    readable = [columns(r) for r in answered if r["version"] == readable_v]
    empty = ["", "", "", [], [], [], "", "", "", "", "", "", "", ""]
    assert len(hidden) == len(readable) == 2
    assert hidden == [empty, empty]
    assert all(r[1] == "v" and r[3:6] == [["Ada"], ["ledger"], ["notes.md"]] for r in readable)


# ------------------------------------------------------------- the run receipts' ladder


def _receipts_db(versions: tuple[tuple[str, str], ...]) -> list[str]:
    """A namespace whose history holds `versions`, each a version as `_values` renders it
    with its content hash, whose heads are those versions (each name's newest of an
    identity), and whose history of shared copies is empty."""
    rows = ", ".join(f"{row[:-1]}, '{sha}')" for row, sha in versions)
    heads = ", ".join(row for row, _ in versions)
    return [
        ddl("memory"),
        ddl("memory_versions"),
        ddl("namespaces"),
        ddl("org_retention"),
        ddl("shared_versions"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}, content_sha256) VALUES {rows}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {heads}",
    ]


@pytest.fixture
def receipts(clickhouse: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """`receipts(versions, seen)`: what `run.reliance` with `include_content` reads of a
    run whose receipts of the key `m` are `seen`, each a content hash and a version, over
    a namespace whose history holds `versions` (`_receipts_db`): the lowest version
    listed of each key whose ladder is cut, every field of the item's revisions and of
    its `now`, the gaps of the answer's coverage and whether a revision was matched by
    the nearest version; and the statements the request counted."""
    monkeypatch.setattr(run_as_served, "utc_now", lambda: _NOW)

    async def read(
        versions: tuple[tuple[str, str], ...], seen: tuple[tuple[str, int], ...]
    ) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
        ch = clickhouse(_receipts_db(versions))
        triples = [(sha, version, False) for sha, version in seen]
        items = reliance([Served(NS, MEMORY, "m", triples, _ASKED)], [], NS)
        label = runs_store.run_label("r", (_WRITTEN, _LATER))
        with request_work.http_owner({}):
            _, floors = await past_time.version_ladder(ORG, NS, ["m"])
            ch.sent.clear()
            content = await run_as_served.read_content(
                ORG, NS, items, label, None, started_s=int(_NOW.timestamp())
            )
        coverage = run_as_served.reliance_coverage(
            NS, items, kept=True, truncated=False, content=content
        )
        item = (MEMORY, "m")
        return (
            floors,
            [revision.model_dump() for revision in content.revisions[item]],
            content.now[item].model_dump(),
            [(gap.kind, gap.reason, gap.count) for gap in coverage.gaps],
            content.nearest,
        ), ch.counted()

    return read


# A content hash a readable version and a hidden one above it share.
_SAME = "c" * 64
# The stamps of a microsecond, the precision a version's time is told at (`bound_time`).
_MICROSECOND = 1_000


def _ladder_shape(
    way: str, shape: str
) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...], tuple[tuple[str, int], ...]]:
    """The readable versions of `m`, the hidden ones in `way`, and the receipts of a run,
    for `shape`: a served version below as many hidden versions as the ladder lists of an
    identity (`above`), or below one more hidden version of another identity
    (`another_identity`); a served version with a hidden row of its identity at its
    version under the other name (`tied`); a served version below a hidden one and a
    readable one above that (`between`); a receipt that names a readable version's hash, which a hidden
    version above it shares, under a version the history does not hold (`same_hash`); and
    a receipt of a version below every version held, beside a hidden version above the
    readable one of its identity (`guard`) or of another identity (`holder`)."""
    served = _LONG_FROM
    readable: tuple[tuple[str, str], ...] = ((_readable(way, version=served), ""),)
    seen: tuple[tuple[str, int], ...] = (("", served),)
    ladder = past_time.store.LADDER_VERSIONS
    if shape == "above":
        hidden = tuple((_hidden(way, version=served + (i + 1) * _STEP), "") for i in range(ladder))
    elif shape == "another_identity":
        hidden = tuple(
            (_hidden(way, version=served + (i + 1) * _STEP, agent="b"), "")
            for i in range(ladder + 1)
        )
    elif shape == "tied":
        hidden = ((_hidden(way, version=served), ""),)
    elif shape == "between":
        readable += ((_readable(way, version=served + 2 * _MICROSECOND), ""),)
        hidden = ((_hidden(way, version=served + _MICROSECOND), ""),)
    elif shape == "same_hash":
        readable = ((_readable(way, version=served), _SAME),)
        hidden = ((_hidden(way, version=served + 2 * _STEP), _SAME),)
        seen = ((_SAME, served + _STEP),)
    else:
        agent = "a" if shape == "guard" else "b"
        hidden = ((_hidden(way, version=served + _STEP, agent=agent), ""),)
        seen = (("", served - _STEP),)
    return readable, hidden, seen


@pytest.mark.parametrize(
    "shape", ["above", "another_identity", "tied", "between", "same_hash", "guard", "holder"]
)
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_run_s_receipts_read_as_without_the_hidden_versions_of_their_key(
    receipts: Any, way: str, shape: str
) -> None:
    """`run.reliance` with `include_content` over a key with versions the caller may not
    read answers every field of the item, the floor of each cut ladder, the gaps and the
    statements the request counts, with their parameters, as in the namespace without
    them (`_ladder_shape`): with the served version and no `cut`, its `superseded_at` the
    next readable version's, the readable version that holds the receipt's hash, and the
    key's version of today for a receipt the history holds no version of. Fails when the
    ladder counts hidden versions toward the versions it lists of an identity: the
    served version is left out and named below the floor, so it answers `none` with a
    `cut` gap and a read of the shared copies. Fails too when a hidden version dates the
    served version's `superseded_at`, gives its hash to the receipt, takes the place of
    the readable row of its version, or counts toward the identities that hold the key
    or the newest version its `now` is judged at."""
    readable, hidden, seen = _ladder_shape(way, shape)
    with_hidden = await receipts((*readable, *hidden), seen)
    without = await receipts(readable, seen)
    (floors, revisions, now, gaps, _), _ = without
    [revision] = revisions
    assert floors == {} and ("memory", "cut", None) not in gaps
    if shape in ("guard", "holder"):
        assert revision["match"] == "none" and now["found"] is True
    else:
        assert revision["match"] == ("hash" if shape == "same_hash" else "version")
        assert revision["served"]["version"] == str(_LONG_FROM)
    if shape == "between":
        assert revision["served"]["superseded_at"] == bound_time(_LONG_FROM + 2 * _MICROSECOND)
    assert with_hidden == without


@pytest.mark.parametrize("shape", ["another_identity", "between", "named"])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_receipt_a_hidden_version_may_stand_for_answers_none_beside_today_s_version(
    receipts: Any, way: str, shape: str
) -> None:
    """A receipt the run may have been served a hidden version for answers `match:
    "none"` where the namespace without that version answers with the nearest readable
    version, and the item's `now` is today's readable version, as in that namespace: a
    receipt of a version the history does not hold above a hidden version of another
    identity (`another_identity`) or above a hidden version of the identity of the
    readable one, between the two (`between`), and a receipt that names the hidden
    version (`named`). Fails when the ladder's rung answers with the hidden version: its
    read is dropped, and with it the item's `now`, judged under its identity."""
    served = _LONG_FROM
    readable = ((_readable(way, version=served), ""),)
    if shape == "another_identity":
        hidden = ((_hidden(way, version=served - _STEP, agent="b"), ""),)
        seen = (("", served + _STEP),)
    else:
        hidden = ((_hidden(way, version=served + _STEP), ""),)
        seen = (("", served + (2 if shape == "between" else 1) * _STEP),)
    (floors, revisions, now, gaps, nearest), _ = await receipts((*readable, *hidden), seen)
    (_, revisions_without, now_without, _, _), _ = await receipts(readable, seen)
    [revision], [without] = revisions, revisions_without
    assert without["match"] == "nearest_version"
    assert without["served"]["version"] == str(served)
    assert revision["match"] == "none" and revision["served"] is None and not nearest
    assert now == now_without
    assert (now["found"], now["version"]) == (True, str(served))
    assert floors == {} and ("memory", "cut", None) not in gaps


@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_ladder_lists_an_identity_down_to_its_last_readable_version(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """With two versions a ladder lists of an identity, a key of three readable versions,
    a hidden version above each of the two lowest and a hidden row at the version of the
    second, all of one content, lists the two newest readable versions with their hash
    and the hidden version between them with none, and names the second as the floor of
    its cut list. Fails when the ladder counts a hidden version toward the versions it
    lists, when it lists a hidden version or row below the last readable one it lists,
    which the floor already says may be left out, or when it gives a hidden version its
    hash."""
    monkeypatch.setattr(past_time.store, "LADDER_VERSIONS", 2)
    r1, r2, r3 = (_LONG_FROM + i * 10 * _STEP for i in range(3))
    versions = (
        (_readable(way, version=r1), _SAME),
        (_hidden(way, version=r1 + _STEP), _SAME),
        (_readable(way, version=r2), _SAME),
        (_hidden(way, version=r2), _SAME),
        (_hidden(way, version=r2 + _STEP), _SAME),
        (_readable(way, version=r3), _SAME),
    )
    clickhouse(_receipts_db(versions))
    with request_work.http_owner({}):
        listed, floors = await past_time.version_ladder(ORG, NS, ["m"])
    assert [(version, sha, readable) for _, version, sha, readable in listed["m"]] == [
        (r3, _SAME, True),
        (r2 + _STEP, "", False),
        (r2, _SAME, True),
    ]
    assert floors == {"m": r2}


def _ladder_rows(count: int, hidden: int, *, key: str = "m") -> tuple[tuple[str, str], ...]:
    """`_key_of` with no content hash, as `_receipts_db` takes it."""
    return tuple((row, "") for row in _key_of(count, hidden, key=key))


async def _ladder(clickhouse: Any, versions: tuple[tuple[str, str], ...], keys: list[str]) -> Any:
    """The ladder of `keys` over a namespace whose history holds `versions`: the versions
    of each key it lists, and the floor of each key whose list is cut."""
    clickhouse(_receipts_db(versions))
    with request_work.http_owner({}):
        listed, floors = await past_time.version_ladder(ORG, NS, keys)
    return {key: [v for _, v, _, _ in rows] for key, rows in listed.items()}, floors


# The hint of a ladder refused as too broad: a key alone can take it past its rows.
_LADDER_REFUSED = r"narrow it \(fewer keys, or leave out a key that too many writers hold\)"


async def _plain(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
    """A label scope with nothing to leave out."""
    return LabelScope(targets=targets)


async def test_a_ladder_past_its_rows_is_refused_as_too_broad(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ladder whose versions, with the hidden ones above the lowest readable one of each
    list, pass the most rows a ladder returns is refused with the 422 of a request too
    broad, and answers at that many rows. Fails when the ladder returns them all, or when
    its overflow surfaces as a server fault."""
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 4)
    listed, _ = await _ladder(clickhouse, _ladder_rows(1, 3), ["m"])
    assert len(listed["m"]) == 4
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 3)
    with pytest.raises(ValidationError, match=_LADDER_REFUSED):
        await _ladder(clickhouse, _ladder_rows(1, 3), ["m"])


async def test_the_statements_of_a_ladder_share_its_rows(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ladder of two keys sent as one statement a key, each returning three rows,
    answers under a ladder of six rows and is refused under one of five, which each
    statement alone fits. Fails when each statement is bounded alone."""
    monkeypatch.setattr(past_time.store, "chunks", lambda values: ([v] for v in values))
    versions = (*_ladder_rows(1, 2, key="m1"), *_ladder_rows(1, 2, key="m2"))
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 6)
    listed, _ = await _ladder(clickhouse, versions, ["m1", "m2"])
    assert [len(listed[key]) for key in ("m1", "m2")] == [3, 3]
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 5)
    with pytest.raises(ValidationError, match=_LADDER_REFUSED):
        await _ladder(clickhouse, versions, ["m1", "m2"])


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled", "plain"])
async def test_a_ladder_of_a_key_many_writers_hold_is_refused_under_every_scope(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """A key three writers hold, each with one readable version and nothing hidden,
    answers with its three versions under a ladder of three rows and is refused under
    one of two, under a label scope and under a scope with nothing to leave out alike:
    the refusal does not depend on labels. Fails when a scope with nothing to leave out
    loads every writer's rows with no bound."""
    if not labelled:
        monkeypatch.setattr(label_scope, "_loader", _plain)
    versions = tuple(
        (_values(NS, "m", _SHARED, version=_LONG_FROM + i * _STEP, agent=agent), "")
        for i, agent in enumerate("abc")
    )
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 3)
    listed, floors = await _ladder(clickhouse, versions, ["m"])
    assert sorted(listed["m"]) == [_LONG_FROM + i * _STEP for i in range(3)] and floors == {}
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 2)
    with pytest.raises(ValidationError, match=_LADDER_REFUSED):
        await _ladder(clickhouse, versions, ["m"])


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled", "plain"])
async def test_the_rows_of_a_ladder_are_those_its_statements_return(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """With two versions a ladder lists of an identity and a ladder of three rows, a key
    of five readable versions answers with its two newest and the floor of its cut list:
    the statement reads five rows of the history, and its subquery names the identity
    once for each, and returns three. Fails when the bound counts the rows the statement
    reads, or those of the subquery, before it keeps each identity's list, which the
    label condition and the window count over."""
    if not labelled:
        monkeypatch.setattr(label_scope, "_loader", _plain)
    monkeypatch.setattr(past_time.store, "LADDER_VERSIONS", 2)
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 3)
    stamps = [_LONG_FROM + i * _STEP for i in range(5)]
    versions = tuple((_values(NS, "m", _SHARED, version=v), "") for v in stamps)
    listed, floors = await _ladder(clickhouse, versions, ["m"])
    assert listed == {"m": [stamps[4], stamps[3]]} and floors == {"m": stamps[3]}


async def test_a_ladder_with_nothing_to_leave_out_sends_the_plain_statement(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a scope with nothing to leave out every version is one the request may
    read: the ladder sends the plain statement, with no window, under the ladder's row
    budget, and lists each version as readable. Fails when it counts with the window
    there, or sends no budget."""
    monkeypatch.setattr(label_scope, "_loader", _plain)
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 3)
    stamps = [_LONG_FROM + i * _STEP for i in range(3)]
    versions = tuple((_values(NS, "m", _SHARED, version=v), "") for v in stamps)
    ch = clickhouse(_receipts_db(versions))
    sent: list[tuple[str, dict[str, Any]]] = []
    query_all = ch.query_all

    async def keeping(sql: str, params: Any = None, **kw: Any) -> Any:
        sent.append((sql, kw))
        return await query_all(sql, params, **kw)

    ch.query_all = keeping  # type: ignore[method-assign]
    with request_work.http_owner({}):
        listed, floors = await past_time.version_ladder(ORG, NS, ["m"])
    assert [(v, readable) for _, v, _, readable in listed["m"]] == [
        (v, True) for v in reversed(stamps)
    ]
    assert floors == {}
    [(sql, kw)] = sent
    assert "OVER" not in sql
    assert kw["settings"] == {"max_result_rows": 3, "result_overflow_mode": "throw"}


# ------------------------------------------------------- what a walk's hidden rows decide

# A world time between the first write of a key's readable version and the hidden
# versions above it, and a time before that first write.
_HALF_DAY = datetime(2026, 1, 1, 12, tzinfo=UTC)
_EARLIER = datetime(2025, 12, 31, tzinfo=UTC)


def _passed_over(way: str, shape: str) -> str:
    """A hidden version of `m` the rule passes over about `_HALF_DAY`, above the readable
    version written at `_WRITTEN` that decides there, by the part of its stop test
    `shape` names: a start taken from its text's anchor (`anchored_after`) or from its
    first write (`first_written_after`) after the world time; a bounded correction whose
    span the world time is outside (`correction_elsewhere`); a start after the world time
    with an expiry before the record time, which the rule tests on the head alone
    (`expired_under_the_head`); and a delete below the version that decides
    (`delete_below`)."""
    if shape == "anchored_after":
        return _hidden(way, at=_BETWEEN, anchor=_BETWEEN)
    if shape == "first_written_after":
        return _hidden(way, at=_BETWEEN, first=_BETWEEN)
    if shape == "correction_elsewhere":
        span = {
            "valid_at": datetime(2026, 1, 10, tzinfo=UTC),
            "valid_to": datetime(2026, 1, 20, tzinfo=UTC),
        }
        return _hidden(way, at=_BETWEEN, trace="amend:span", **span)
    if shape == "expired_under_the_head":
        return _hidden(way, at=_BETWEEN, valid_at=_BETWEEN, expires_at=_ASKED)
    return _hidden(way, at=_EARLIER, first=_EARLIER, deleted=True)


@pytest.mark.parametrize(
    "shape",
    [
        "anchored_after",
        "first_written_after",
        "correction_elsewhere",
        "expired_under_the_head",
        "delete_below",
    ],
)
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_hidden_version_the_rule_passes_over_changes_no_answer(
    clickhouse: Any, way: str, shape: str
) -> None:
    """About a world time, a read by key whose walk reads a hidden version that decides
    nothing there (`_passed_over`), between a readable version that decides and today's
    head, which starts after the world time, answers every field and sends the statements
    the request counts, with their parameters, as the namespace without the hidden
    version: with the readable version. Fails when the rule takes a stand-in start, a correction's
    span, an expiry or a delete of a hidden version that the walk passes over as one
    that decides, or lets it move the start or the date of a readable version."""
    readable = _readable(way)
    today = _readable(way, at=_LATER, valid_at=_LATER)
    hidden = _passed_over(way, shape)
    at = _LATER + timedelta(hours=2)
    with_hidden = await _read_key(
        clickhouse, (readable, hidden, today), (today, hidden), at, _HALF_DAY
    )
    without = await _read_key(clickhouse, (readable, today), (today,), at, _HALF_DAY)
    assert without[0][:2] == ("value", record_bound_ns(_WRITTEN))
    assert with_hidden == without


@pytest.mark.parametrize("verdict", ["not_retained", "pending"])
@pytest.mark.parametrize("way", _HIDDEN)
async def test_a_key_whose_versions_at_the_bound_are_hidden_and_passed_over_answers_as_without_them(
    clickhouse: Any, way: str, verdict: str
) -> None:
    """About a world time before a key's first write, a read by key whose one version at
    the record time is hidden, and which the walk passes over for its start, answers every
    field and sends the statements the request counts, with their parameters, as the
    namespace without that version, where no version counts at that time: `not_retained`
    after the readable first write, and `pending` at a record time a write may still land
    at or below. Fails when the rule takes the empty history's answer only when no
    version at all counts: the hidden one counts, the walk passes over it and falls
    through to `no_recorded_assertion`."""
    hidden = _hidden(way)
    if verdict == "not_retained":
        today, at = _readable(way, at=_LATER), _BETWEEN
    else:
        # A record time inside the settle window, and today's head stamped after it.
        today, at = _readable(way, at=_NOW), _NOW - timedelta(seconds=1)
    with_hidden = await _read_key(clickhouse, (hidden, today), (today, hidden), at, _EARLIER)
    without = await _read_key(clickhouse, (today,), (today,), at, _EARLIER)
    assert without[0][:2] == (verdict, None)
    assert with_hidden == without
