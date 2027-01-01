"""`memory.list` at a past time beside a key the reader's label scope leaves out at the
time asked.

The statement that names a page's keys (`store.scope_reduction`) judges each key by the
request's label condition on the version that may decide at the bound: about the record
alone its head then, and about a world time its head too where the head starts by then,
else any live version not below the last delete. A key whose deciding version the reader
may not read is then never named, walked or checked, so the statements the request
counts, their parameters, the answer and its coverage are those of a namespace without
that key. A key whose hidden head does not decide, above a version the reader reads, is
still named and listed. A read judges each name a key is held under apart, so the
readable versions of a case sit under the name its hidden versions are stored under,
unless the case is about a hidden version under the other name. The heads the history
holds no readable row of are read by the real statement (`store.heads_behind`). A read by
key and `memory.history` beside a hidden version answer as without it too, a hidden
version takes none of the places of the versions one read walks of a key under a name,
and one the walk passes over changes no answer. The content `run.reliance` reads of a
run's receipts answers as without a key's hidden versions, which take none of the places
of the versions its ladder lists."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch as ch_module
from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.past_time import bound_time, record_bound_ns, resolve_instants
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemoryListInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import past_time, past_time_list
from server.memory.app.search import past_time as past_search
from server.memory.domain.past_time import list_served_statuses
from server.memory.domain.read_receipts import MEMORY
from server.memory.store import Identity, history, past_time_search
from server.memory.store.rows import identity_key
from server.settings import settings
from server.tasks.app import run_as_served
from server.tasks.domain.reliance import Served, reliance
from server.tasks.store import runs as runs_store
from tests.unit._past_time_labels import (
    HIDDEN,
    MINE,
    NS,
    ORG,
    READER,
    REMOVAL,
    SHADOW,
    SHARED,
    THEIRS,
    Recorded,
)
from tests.unit.clickhouse_local import CLICKHOUSE, ddl
from tests.unit.clock_fake import ManualClock
from tests.unit.test_past_time_kept_heads_pg import _authority, _stored

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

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
    " valid_at, valid_to, expires_at, tombstoned_at, source_trace, status, tags, sensitivity,"
    " invalid_at, temporal_anchor"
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
    first: datetime = _WRITTEN,
    valid_at: datetime | None = None,
    valid_to: datetime | None = None,
    expires_at: datetime | None = None,
    deleted: bool = False,
    trace: str = "",
    status: str = "active",
    version: int | None = None,
    tags: tuple[str, ...] = (),
    session: str = "-",
    sensitivity: str = "",
    invalid_at: datetime | None = None,
    anchor: datetime | None = None,
    agent: str = "a",
) -> str:
    """A version of `key` in `namespace` written by `agent`, recorded at `at`, stamped
    `version` when given, of a life first written at `first`, under an id of its key's
    own, stated to hold from `valid_at` until `valid_to` and to expire at `expires_at`, a
    delete when `deleted`, written from `trace`, in `status`, with `tags` in `session`,
    labelled `sensitivity`, counting from `invalid_at` where that is later than its stamp
    (`domain.past_time.counts_from`), its text anchored at `anchor`."""
    set_id, entries = label
    stamp = record_bound_ns(at) if version is None else version
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '{session}', '{key}', 'semantic', 'v',"
        f" {stamp}, {set_id}, {list(entries)}, {list(removed)},"
        f" {_at(first)}, {_at(at)}, '{uuid.uuid5(uuid.NAMESPACE_URL, key)}',"
        f" {_at(valid_at)}, {_at(valid_to)}, {_at(expires_at)}, {_at(at if deleted else None)},"
        f" '{trace}', '{status}', {list(tags)}, '{sensitivity}', {_at(invalid_at)},"
        f" {_at(anchor)})"
    )


# Two keys the reader reads: one in the namespace, and one kept for the reader in the
# shadow above an older version of the namespace the reader may not read.
_READABLE = (
    _values(NS, "a", SHARED),
    _values(NS, "z", SHARED, (REMOVAL,)),
    _values(SHADOW, "z", MINE, at=_BETWEEN),
)


def _hidden(way: str, *, key: str = "m", **fields: Any) -> str:
    """A version of `key`, between the readable keys in key order, hidden from the reader
    in `way`, with `fields` as `_values` takes them."""
    if way == "kept-for-another":
        return _values(SHADOW, key, THEIRS, **fields)
    return _values(NS, key, SHARED, (REMOVAL,), **fields)


def _readable(way: str, *, key: str = "m", across: bool = False, **fields: Any) -> str:
    """A version of `key` the reader reads, under the name the versions hidden in `way`
    are stored under, or with `across` under the other name: a read judges each name a
    key is held under apart, so a hidden version decides for a readable one only under
    the same name."""
    if (way == "kept-for-another") != across:
        return _values(SHADOW, key, MINE, **fields)
    return _values(NS, key, SHARED, **fields)


def _hidden_then(way: str, *, across: bool = False) -> tuple[str, ...]:
    """The key `m` with a version the reader reads, a hidden one above it, which is the
    head at the time asked under its name, and one the reader reads after that time,
    today's head: all under one name, or with `across` the readable ones under the
    other name."""
    return (
        _readable(way, across=across),
        _hidden(way, at=_BETWEEN),
        _readable(way, across=across, at=_LATER),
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

    def install(setup: list[str]) -> Recorded:
        ch = Recorded(tmp_path / f"db-{next(made)}", setup)
        monkeypatch.setattr(past_time, "get_client", lambda: ch)
        monkeypatch.setattr(ch_module, "get_client", lambda: ch)
        return ch

    return install


def _asked(world: datetime | None, **fields: Any) -> MemoryListInput:
    """The list at the record time asked, and about the world time `world`."""
    times = {"known_as_of": _ASKED} | ({"as_of": world} if world else {})
    return MemoryListInput(org=ORG, namespace=NS, agent="a", **times, **fields)


async def _pages(world: datetime | None, limit: int, **fields: Any) -> list[tuple[Any, Any]]:
    """Every page of the list with the input `fields`, each as its answer less its cursor,
    and the key the cursor continues after: a cursor is sealed afresh on each page."""
    pages: list[tuple[Any, Any]] = []
    cursor: str | None = None
    while True:
        input = _asked(world, limit=limit, cursor=cursor, **fields)
        asked = past_time_list.asked(input)
        assert asked is not None
        out = await past_time_list.list_at(input, *asked)
        cursor = out.next_cursor
        after = None
        if cursor is not None:
            again = past_time_list.asked(_asked(world, limit=limit, cursor=cursor, **fields))
            assert again is not None
            after = again[1]
        pages.append((out.model_dump(exclude={"next_cursor"}), after))
        if cursor is None:
            return pages


def _listed(pages: list[tuple[Any, Any]]) -> list[str]:
    return [entry["memory_key"] for page, _ in pages for entry in page["entries"]]


async def _list(
    clickhouse: Any,
    setup: list[str],
    *,
    world_time: bool | datetime,
    limit: int,
    **fields: Any,
) -> tuple[list[tuple[Any, Any]], list[tuple[str, dict[str, Any]]]]:
    """Every page of the list with the input `fields` over a namespace `setup` makes, and
    the statements the request counted: about the time asked as a world time too with
    `world_time`, or about the world time it names."""
    ch = clickhouse(setup)
    about = world_time if isinstance(world_time, datetime) else _ASKED if world_time else None
    with request_work.http_owner({}):
        pages = await _pages(about, limit, **fields)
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
@pytest.mark.parametrize("hidden", HIDDEN)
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


@pytest.mark.parametrize("hidden", HIDDEN)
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
        _values(NS, "e", SHARED, **ended),
        _readable(hidden, **ended),
        _hidden(hidden, at=_BETWEEN),
        # Today's head, which the reader reads.
        _readable(hidden, at=_LATER),
    )
    runs = [
        await _list(clickhouse, _setup(*held, *extra), world_time=_BEFORE_1970, limit=10)
        for extra in ((_hidden(hidden, key="g", **ended),), ())
    ]
    for pages, _ in runs:
        assert _listed(pages) == ["e", "m"]
    assert runs[0] == runs[1]


@pytest.mark.parametrize("hidden", HIDDEN)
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
@pytest.mark.parametrize("hidden", HIDDEN)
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


def _versions_of_m(pages: list[tuple[Any, Any]]) -> list[int]:
    return [
        entry["version"]
        for page, _ in pages
        for entry in page["entries"]
        if entry["memory_key"] == "m"
    ]


@pytest.mark.parametrize("limit", [1, 10])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("hidden", HIDDEN)
async def test_a_hidden_head_under_one_name_leaves_the_key_listed_under_the_other(
    clickhouse: Any, hidden: str, world_time: bool, limit: int
) -> None:
    """A key whose versions the reader reads sit under one name, and whose head at the
    time asked under the other name is hidden, is listed at its readable version then,
    about the record alone and about a world time the head starts by, and the page
    answers and counts as one over a namespace without the hidden head: a read by key
    judges each name apart, so the hidden head decides nothing under the name the reader
    reads. Fails when the statement that names the keys judges the two names' versions
    together: the hidden head is then the key's head, and the key is left out."""
    held = _hidden_then(hidden, across=True)
    hidden_head = held[1]
    runs = [
        await _list(clickhouse, _setup(*_READABLE, *versions), world_time=world_time, limit=limit)
        for versions in (held, tuple(v for v in held if v != hidden_head))
    ]
    for pages, _ in runs:
        assert _listed(pages) == ["a", "m", "z"]
        assert _versions_of_m(pages) == [record_bound_ns(_WRITTEN)]
    (pages, counted), (pages_without, counted_without) = runs
    assert pages == pages_without
    assert counted == counted_without


@pytest.mark.parametrize("hidden", HIDDEN)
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
        _readable(hidden),
        _hidden(hidden, at=_BETWEEN, valid_at=_LATER),
        # Today's head, which the reader reads.
        _readable(hidden, at=_LATER),
    )
    pages, _ = await _list(clickhouse, _setup(*_READABLE, *held), world_time=True, limit=10)
    assert _listed(pages) == ["a", "m", "z"]
    entry = pages[0][0]["entries"][1]
    assert (entry["memory_key"], entry["version"]) == ("m", record_bound_ns(_WRITTEN))


@pytest.mark.parametrize("hidden", HIDDEN)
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
        _readable(hidden),
        _hidden(hidden, at=_BETWEEN, valid_at=_LATER),
        # Today's head, which the reader reads.
        _readable(hidden, at=_LATER),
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
            served=served,
            lists=lambda answer: answer.found and answer.row is not None,
        )
    assert [key[3] for key in page.listed] == ["a", "m", "z"]
    row = page.answers[page.listed[1]].row
    assert row is not None and row.version == record_bound_ns(_WRITTEN)
    named = [params for sql, params in ch.counted() if "AS admitted" in sql]
    assert named and {params["w_s"] for params in named} == {int(_ASKED.timestamp())}


@pytest.mark.parametrize("hidden", HIDDEN)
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
        _readable(hidden),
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
        _readable(hidden, at=_LATER),
    )
    pages, _ = await _list(clickhouse, _setup(*_READABLE, *held), world_time=True, limit=10)
    assert _listed(pages) == ["a", "m", "z"]
    entry = pages[0][0]["entries"][1]
    assert (entry["memory_key"], entry["version"]) == ("m", record_bound_ns(_WRITTEN))


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("verdict", ["pending", "not_retained"])
@pytest.mark.parametrize("way", HIDDEN)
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
        heads: tuple[str, ...] = (_readable(way, at=_LATER),)
        kept: tuple[str, ...] = ()
    else:
        monkeypatch.setattr(settings, "retention_memory_days", 3650)
        expired = _readable(way, at=_LATER, expires_at=_LATER + timedelta(days=1))
        heads, kept = (expired,), (expired,)
    (pages, counted), (pages_without, counted_without) = await _runs(
        clickhouse, (hidden, *kept), world_time=world_time, limit=10, heads=heads, kept=kept
    )
    assert _behind(pages) == ([("pending", 1)] if verdict == "pending" else [])
    assert pages == pages_without
    assert counted == counted_without


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("across", [False, True])
@pytest.mark.parametrize("shape", ["pending", "pending_at_the_bound", "not_retained"])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_whose_head_then_is_hidden_counts_the_gap_of_its_head_today(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    way: str,
    shape: str,
    across: bool,
    world_time: bool,
) -> None:
    """A key with a version the reader reads, a hidden one above it under the same name
    that is the head at the time asked, and a head today the reader reads that the
    history lacks (`pending`, written after that time or at or before it) or that is in
    the history and past the retention window (`not_retained`) is counted in that gap,
    once, as in the namespace without the hidden version, which names the key for the
    readable one, and as a read by key answers it: the head check answers before the
    label check. With `across`, the hidden head is under the other name and decides
    nothing under the name the reader reads, so both namespaces name the key and count
    the gap. Every page answers as in that namespace. Fails when the statement that reads
    the heads the history lacks passes over every key with a history row the reader reads
    under the head's name: the statement that names the keys leaves this one out, and no
    gap counts it."""
    readable = _readable(way, across=across)
    hidden = _hidden(way, at=_BETWEEN)
    if shape == "pending":
        heads: tuple[str, ...] = (_readable(way, across=across, at=_LATER),)
        history: tuple[str, ...] = ()
    elif shape == "pending_at_the_bound":
        at_the_bound = _readable(way, across=across, at=_BETWEEN + timedelta(hours=12))
        heads, history = (at_the_bound,), ()
    else:
        monkeypatch.setattr(settings, "retention_memory_days", 3650)
        expired = _readable(way, across=across, at=_LATER, expires_at=_LATER + timedelta(days=1))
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
@pytest.mark.parametrize("across", [False, True])
@pytest.mark.parametrize("shape", ["below_the_head", "above_a_delete"])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_version_that_decides_nothing_moves_no_gap(
    clickhouse: Any, way: str, shape: str, across: bool, world_time: bool
) -> None:
    """A key whose head today the reader reads and the history lacks, with a hidden
    version below the head at the time asked (`below_the_head`), or above a delete the
    reader reads that the namespace without the hidden version takes as the head then
    (`above_a_delete`), counts as in that namespace: once as `pending` where the readable
    head then is named and judged, and in no gap where that head is a delete, which the
    namespace without the hidden version names no key for, with the readable versions
    under the hidden one's name or, with `across`, under the other name. Fails when the
    statement that reads the heads the history lacks counts a key the naming statement
    names, or one a namespace without the hidden version would not name."""
    if shape == "below_the_head":
        head_then = _readable(way, across=across, at=_BETWEEN)
        readable: tuple[str, ...] = (_hidden(way), head_then)
        kept: tuple[str, ...] = (head_then,)
        expected = [("pending", 1)]
    else:
        delete = _readable(way, across=across, deleted=True)
        readable, kept, expected = (delete, _hidden(way, at=_BETWEEN)), (delete,), []
    heads = (_readable(way, across=across, at=_LATER),)
    (pages, _), (pages_without, _) = await _runs(
        clickhouse, readable, world_time=world_time, limit=10, heads=heads, kept=kept
    )
    assert _behind(pages_without) == expected
    assert pages == pages_without


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("readable_status", ["active", "superseded"])
@pytest.mark.parametrize("way", HIDDEN)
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
    `below_precision`."""
    other = "superseded" if readable_status == "active" else "active"
    readable = _readable(way, across=True, status=readable_status)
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
@pytest.mark.parametrize("way", HIDDEN)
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
    readable, today = _readable(way, across=True), _readable(way, across=True, at=_LATER)
    hidden = _hidden(way, at=_LATER + timedelta(hours=1))
    with_hidden = await _read_key(clickhouse, (readable, hidden), (today, hidden), at)
    without = await _read_key(clickhouse, (readable,), (today,), at)
    assert without[0][0] == "pending"
    assert with_hidden == without


# A hidden version above every version the reader reads is the head under its own name,
# which hides the key there, so the `newest` shape holds it under the other name alone,
# and the `deleted` shape under the same name puts it below today's head.
_FIELD_SHAPES = [
    ("marked", False),
    ("marked", True),
    ("next", False),
    ("next", True),
    ("newest", True),
    ("deleted", False),
    ("deleted", True),
]


@pytest.mark.parametrize(("shape", "across"), _FIELD_SHAPES)
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_version_changes_no_field_of_a_served_version(
    clickhouse: Any, way: str, shape: str, across: bool
) -> None:
    """A read by key that serves a version the reader reads answers every field as in the
    namespace without a hidden version under the served version's name, or with
    `across` under the key's other name: `status_dated` beside a hidden version one stamp
    below the one served (`marked`), `superseded_at` beside one between the time asked
    and the next version the reader reads (`next`), and `since` beside one above every
    version the reader reads, in another status (`newest`), or a delete above the served
    version (`deleted`): above every version the reader reads under the other name, or
    between the time asked and today's head under the same name, where the namespace
    without it answers `current`. Fails when the rule dates a status by the version below
    whatever its label, or when the bounds take the next version, the newest one and the
    last delete from every version of the key under a name."""
    first = _readable(way, across=across)
    if shape == "marked":
        below = record_bound_ns(_BETWEEN)
        served = _readable(way, across=across, at=_BETWEEN, version=below + 1)
        hidden = _hidden(way, at=_BETWEEN, version=below)
        versions, heads = (first, served), (served,)
    else:
        today = _readable(way, across=across, at=_LATER)
        if shape == "next":
            hidden = _hidden(way, at=_ASKED + timedelta(hours=1))
        else:
            # Under the same name, below today's head, which a hidden version above would
            # be.
            at = _LATER + timedelta(hours=1) if across else _ASKED + timedelta(hours=1)
            hidden = _hidden(way, at=at, status="superseded", deleted=shape == "deleted")
        versions, heads = (first, today), (today,)
    with_hidden = await _read_key(clickhouse, (*versions, hidden), (*heads, hidden), _ASKED)
    without = await _read_key(clickhouse, versions, heads, _ASKED)
    assert without[0][0] == "value"
    assert with_hidden == without


async def _changes_of(
    clickhouse: Any,
    versions: tuple[str, ...],
    heads: tuple[str, ...],
    since: datetime = _ASKED,
) -> Any:
    """The keys `memory.changes` lists between `since` and an hour after `_LATER`, with
    their kinds, before and after versions and when each change took effect, and its
    counts, over a namespace whose history holds `versions` and whose heads are `heads`."""
    ch = clickhouse(_setup(*versions, heads=heads))
    query = past_time.store.ChangeQuery(
        ORG,
        NS,
        None,
        None,
        None,
        record_bound_ns(since),
        record_bound_ns(_LATER + timedelta(hours=1)),
        now_s=int(_NOW.timestamp()),
    )
    page = await past_time.store.changed_keys(
        query, scope=WHOLE_NAMESPACE, kinds=[], after=None, limit=20, ch=ch
    )
    assert page is not None
    counts = await past_time.store.change_counts(query, scope=WHOLE_NAMESPACE, ch=ch)
    listed = [
        (k.key[3], k.kind, k.version_before, k.version_after, k.took_effect) for k in page.keys
    ]
    return listed, counts


def _deleted_across(
    way: str, hidden_first: bool, deleted: bool
) -> tuple[tuple[str, ...], str, tuple[str, ...]]:
    """A key served at the time asked from a version the reader reads under one name, whose
    other name then takes a version the reader reads, after which the first name's version
    is deleted by a delete the reader reads, and the other name takes a hidden version, a
    delete or not, below that name's head today, which the reader reads, stamped before the
    readable delete with `hidden_first`, else after it: the versions the reader reads, the
    hidden one, and the heads. In the namespace without the hidden version no delete ended
    the key (`domain.past_time.key_delete`): the readable delete was stamped while the other
    name held a version the reader reads."""
    readable_at, hidden_at = (3, 2) if hidden_first else (2, 3)
    served = _readable(way, across=True)
    other = _readable(way, at=_ASKED + timedelta(hours=1))
    delete = _readable(way, across=True, at=_ASKED + timedelta(hours=readable_at), deleted=True)
    hidden = _hidden(way, at=_ASKED + timedelta(hours=hidden_at), deleted=deleted)
    today = _readable(way, at=_LATER)
    return (served, other, delete, today), hidden, (delete, today)


@pytest.mark.parametrize("deleted", [True, False])
@pytest.mark.parametrize("hidden_first", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_version_under_one_name_ends_the_key_under_neither(
    clickhouse: Any, way: str, hidden_first: bool, deleted: bool
) -> None:
    """Over `_deleted_across`'s key, a read by key answers every field, and
    `memory.changes` lists the key with its kind, as in the namespace without the hidden
    version. A change window that starts at half past two counts the key as that
    namespace does, `revised`: with `hidden_first` it starts between the hidden version
    and the readable delete, and its before version is the first name's, as the other
    name's version then is one the reader may not read, which compares as no version;
    otherwise it starts between the readable delete and the hidden version, and the two
    list the same change. A window that starts above both takes the other name's hidden
    version as no version too, so its before version is the readable delete and it counts
    the key `restored`, where that namespace counts it `revised`. Fails when a name's
    turns hold a version the reader may not read: a hidden delete ends the key, and a
    hidden version before the readable delete leaves the other name with no version the
    reader reads, so the readable delete ends it, the read by key answers `since`
    `deleted`, and `memory.changes` counts the key `restored`."""
    versions, hidden, heads = _deleted_across(way, hidden_first, deleted)
    with_hidden = await _read_key(clickhouse, (*versions, hidden), heads, _ASKED)
    without = await _read_key(clickhouse, versions, heads, _ASKED)
    assert without[0][:3] == ("value", record_bound_ns(_WRITTEN), "current")
    assert with_hidden == without
    changed = await _changes_of(clickhouse, (*versions, hidden), heads)
    changed_without = await _changes_of(clickhouse, versions, heads)
    assert changed_without[1] == {"revised": 1}
    assert changed == changed_without
    between = _ASKED + timedelta(hours=2, minutes=30)
    counted = await _changes_of(clickhouse, (*versions, hidden), heads, between)
    counted_without = await _changes_of(clickhouse, versions, heads, between)
    assert counted_without[1] == {"revised": 1}
    assert counted[1] == counted_without[1]
    if not hidden_first:
        assert counted == counted_without
    above = _ASKED + timedelta(hours=3, minutes=30)
    counted = await _changes_of(clickhouse, (*versions, hidden), heads, above)
    counted_without = await _changes_of(clickhouse, versions, heads, above)
    assert (counted[1], counted_without[1]) == ({"restored": 1}, {"revised": 1})


@pytest.mark.parametrize("deleted", [True, False])
@pytest.mark.parametrize("hidden_first", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_search_keeps_the_key_a_read_by_key_serves_beside_a_hidden_version(
    clickhouse: Any, way: str, hidden_first: bool, deleted: bool
) -> None:
    """Over `_deleted_across`'s key, where a read by key answers `since` `current` with
    the hidden version and without it, the set a search at the time asked ranks
    (`past_time_search.as_of_set`) holds the key at its served version in both: each
    name's turns there hold only the versions the reader reads, begun at the name's
    newest such version at the bound. Fails when the search's turns place a version the
    reader may not read: a hidden delete, or a hidden version before the readable delete,
    ends the key, and the search leaves it out where a read by key serves it."""
    versions, hidden, heads = _deleted_across(way, hidden_first, deleted)
    search = past_time_search.SearchSet(
        query=past_time.store.ScopeQuery(ORG, NS, "*", "*", "*"),
        served=tuple(list_served_statuses()),
        excluded_types=(),
    )
    for held in ((*versions, hidden), versions):
        read = await _read_key(clickhouse, held, heads, _ASKED)
        assert read[0][:3] == ("value", record_bound_ns(_WRITTEN), "current")
        ch = clickhouse(_setup(*held, heads=heads))
        as_of = past_time_search.as_of_set(
            search,
            record_bound_ns(_ASKED),
            world=None,
            scope=WHOLE_NAMESPACE,
            label=READER,
            since_s=0,
            margin_s=0,
            today=past_time_search.HeadsToday(0, None),
        )
        rows = await ch.query_all(as_of.sql, as_of.params)
        kept = [(r["memory_key"], r["head_version"]) for r in rows]
        assert kept == [("m", record_bound_ns(_WRITTEN))]


@pytest.mark.parametrize("reads_shadow", [True, False])
async def test_a_search_keeps_the_key_past_a_hidden_delete_a_read_by_key_passes_over(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, reads_shadow: bool
) -> None:
    """A key served at the time asked from a version of the namespace the reader reads,
    deleted after that time by a delete written under the removal the reader lacks, and
    written again today: a read by key at that time serves the version as `current`, as in
    the namespace without the delete, and the set a search then ranks holds the key in both,
    whether the reader reads the shadow (`past_time_search._by_name`) or not, when the
    search reads the key from the namespace alone. Fails when a search reads a key's newest
    delete over the versions the reader may not read too: the hidden delete ends the key
    there."""
    label = READER if reads_shadow else replace(READER, shadows={})

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(label, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    served = _readable("under-a-removal")
    hidden = _hidden("under-a-removal", at=_ASKED + timedelta(hours=2), deleted=True)
    today = _readable("under-a-removal", at=_LATER)
    search = past_time_search.SearchSet(
        query=past_time.store.ScopeQuery(ORG, NS, "*", "*", "*"),
        served=tuple(list_served_statuses()),
        excluded_types=(),
    )
    reads = []
    for held in ((served, hidden, today), (served, today)):
        read = await _read_key(clickhouse, held, (today,), _ASKED)
        reads.append(read[0][:4])
        ch = clickhouse(_setup(*held, heads=(today,)))
        as_of = past_time_search.as_of_set(
            search,
            record_bound_ns(_ASKED),
            world=None,
            scope=WHOLE_NAMESPACE,
            label=label,
            since_s=0,
            margin_s=0,
            today=past_time_search.HeadsToday(0, None),
        )
        rows = await ch.query_all(as_of.sql, as_of.params)
        kept = [(r["memory_key"], r["head_version"]) for r in rows]
        assert kept == [("m", record_bound_ns(_WRITTEN))]
    assert reads[0] == reads[1]
    assert reads[1][:3] == ("value", record_bound_ns(_WRITTEN), "current")


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_search_begins_each_names_turns_at_its_newest_version_the_reader_reads(
    clickhouse: Any, way: str
) -> None:
    """A key with a version the reader reads under each name at the time asked, the hidden
    name's below a hidden delete written before that time, and the other name's deleted
    by a delete the reader reads after it: that delete came while the hidden name's version,
    of those the reader reads, was one that is no delete, so it ended nothing, and the set
    a search then ranks holds the key, as in the namespace without the hidden delete.
    Fails when the search begins a name's turns at its newest version at the bound
    whatever the reader may read: the hidden delete is then where they begin, and the
    readable delete ends the key."""
    older = _readable(way, at=_WRITTEN + timedelta(hours=1))
    hidden = _hidden(way, at=_BETWEEN, deleted=True)
    served = _readable(way, across=True)
    delete = _readable(way, across=True, at=_ASKED + timedelta(hours=2), deleted=True)
    today = _readable(way, at=_LATER)
    search = past_time_search.SearchSet(
        query=past_time.store.ScopeQuery(ORG, NS, "*", "*", "*"),
        served=tuple(list_served_statuses()),
        excluded_types=(),
    )
    for held in ((older, hidden, served, delete, today), (older, served, delete, today)):
        ch = clickhouse(_setup(*held, heads=(delete, today)))
        as_of = past_time_search.as_of_set(
            search,
            record_bound_ns(_ASKED),
            world=None,
            scope=WHOLE_NAMESPACE,
            label=READER,
            since_s=0,
            margin_s=0,
            today=past_time_search.HeadsToday(0, None),
        )
        rows = await ch.query_all(as_of.sql, as_of.params)
        assert [r["memory_key"] for r in rows] == ["m"]


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_search_places_a_late_version_a_hidden_one_stamped_above_it_does_not_overtake(
    clickhouse: Any, way: str
) -> None:
    """A key served at the time asked from a version the reader reads under one name,
    whose other name then holds a delete the reader reads, a hidden version stamped above
    it, and between the two a version the reader reads that counts from an hour after that
    time (`domain.past_time.counts_from`, as a judged retirement does): a delete the
    reader reads under the served name two hours after that time came while the other name
    held that version, so it ended nothing, and a read by key at that time answers `since`
    `current`, superseded when the late version counts, as in the namespace without the
    hidden version. The set a search then ranks holds the key in both. Fails when the
    search overtakes a name's late versions from its newest version at the bound whatever
    the reader may read (`store.past_time._turns`' floor): the hidden version drops the
    late one, the other name then holds the delete, and the readable delete ends the
    key."""
    served = _readable(way, across=True)
    delete = _readable(way, at=_WRITTEN + timedelta(hours=1), deleted=True)
    late = _readable(way, at=_BETWEEN, invalid_at=_ASKED + timedelta(hours=1))
    hidden = _hidden(way, at=_BETWEEN + timedelta(hours=1))
    ended = _readable(way, across=True, at=_ASKED + timedelta(hours=2), deleted=True)
    today = _readable(way, at=_LATER)
    versions, heads = (served, delete, late, ended, today), (ended, today)
    search = past_time_search.SearchSet(
        query=past_time.store.ScopeQuery(ORG, NS, "*", "*", "*"),
        served=tuple(list_served_statuses()),
        excluded_types=(),
    )
    reads = []
    for held in ((*versions, hidden), versions):
        read = await _read_key(clickhouse, held, heads, _ASKED)
        reads.append(read[0])
        ch = clickhouse(_setup(*held, heads=heads))
        as_of = past_time_search.as_of_set(
            search,
            record_bound_ns(_ASKED),
            world=None,
            scope=WHOLE_NAMESPACE,
            label=READER,
            since_s=0,
            margin_s=0,
            today=past_time_search.HeadsToday(0, None),
        )
        rows = await ch.query_all(as_of.sql, as_of.params)
        kept = [(r["memory_key"], r["head_version"]) for r in rows]
        assert kept == [("m", record_bound_ns(_WRITTEN))]
    assert reads[0] == reads[1]
    # A version's times are read back with no zone.
    at = (_ASKED + timedelta(hours=1)).replace(tzinfo=None)
    assert reads[1][:4] == ("value", record_bound_ns(_WRITTEN), "current", at)


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_change_beside_a_hidden_version_at_the_window_end_took_effect_when_it_counts(
    clickhouse: Any, way: str
) -> None:
    """A key written in the change window under one name, whose other name then takes a
    version the reader reads, picked over it, and then a hidden version, that name's
    version at the window's end, below its head today, written after the window:
    `memory.changes` lists the key as added at the first name's version, as the bounds
    take the hidden version as no version (`store.past_time._picked_rank`), and dates the
    change no earlier than when the hidden version counts, where a read by key at a bound
    began to serve the first name's version. Fails when the change is dated from the
    turns alone, which hold no version the reader may not read: the other name's readable
    version is never ended in them, and the change is dated at the first name's write."""
    written_at, hidden_at = _ASKED + timedelta(minutes=30), _ASKED + timedelta(hours=2)
    written = _readable(way, across=True, at=written_at)
    picked = _readable(way, at=_ASKED + timedelta(hours=1))
    hidden = _hidden(way, at=hidden_at)
    today = _readable(way, at=_LATER + timedelta(hours=2))
    listed, counts = await _changes_of(
        clickhouse, (written, picked, hidden, today), (written, today)
    )
    after = record_bound_ns(written_at)
    assert listed == [("m", "added", None, after, record_bound_ns(hidden_at))]
    assert counts == {"added": 1}


@pytest.mark.parametrize("stamped", ["by_the_bound", "after_the_bound"])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_version_under_the_other_name_overtakes_no_version_that_ends_the_served_one(
    clickhouse: Any, way: str, stamped: str
) -> None:
    """A key served at the time asked from a version the reader reads under one name,
    whose other name holds a version the reader reads that counts from three hours after
    that time (`domain.past_time.counts_from`, as a judged retirement does), stamped by
    the time asked or after it, and a hidden version stamped above it that counts before
    it: a read by key answers every field as in the namespace without the hidden
    version, where the version that counts later supersedes the served one when it
    counts. Fails when a version the reader may not read overtakes one it reads
    (`domain.past_time.overtaken`): by the rows read for a version stamped by the time
    asked, and by the name's turns (`store.past_time._turns`) for one stamped after it,
    so the served version is superseded only at the other name's head today."""
    stamp = _BETWEEN if stamped == "by_the_bound" else _ASKED + timedelta(hours=1)
    served = _readable(way, across=True)
    late = _readable(way, at=stamp, invalid_at=_ASKED + timedelta(hours=3))
    hidden = _hidden(way, at=stamp + timedelta(hours=1))
    today = _readable(way, at=_LATER)
    versions, heads = (served, late, today), (served, today)
    with_hidden = await _read_key(clickhouse, (*versions, hidden), heads, _ASKED)
    without = await _read_key(clickhouse, versions, heads, _ASKED)
    # A version's times are read back with no zone.
    at = (_ASKED + timedelta(hours=3)).replace(tzinfo=None)
    assert without[0][:4] == ("value", record_bound_ns(_WRITTEN), "current", at)
    assert with_hidden == without


@pytest.mark.parametrize("across", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_read_by_key_dates_its_first_write_by_the_versions_it_reads(
    clickhouse: Any, way: str, across: bool
) -> None:
    """A key with no version at the time asked, whose readable version was first written
    after that time, answers `no_recorded_assertion`, as in the namespace without a
    hidden version written between the two and first written before that time, under
    the readable version's name or, with `across`, under the other name: nothing the
    reader reads was held then. Fails when the bounds take the first write from every
    version under a name: the hidden one's earlier first write makes the key answer
    `not_retained`, which says a version of it was held then."""
    readable = _readable(way, across=across, at=_LATER, first=_LATER)
    hidden = _hidden(way, at=_ASKED + timedelta(hours=1))
    with_hidden = await _read_key(clickhouse, (readable, hidden), (readable, hidden), _ASKED)
    without = await _read_key(clickhouse, (readable,), (readable,), _ASKED)
    assert without[0][0] == "no_recorded_assertion"
    assert with_hidden == without


@pytest.mark.parametrize("across", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_correction_moves_no_start_of_the_version_above_it(
    clickhouse: Any, way: str, across: bool
) -> None:
    """About a world time, a version the reader reads above a hidden bounded correction,
    whose span starts after the world time, serves from its own start, as in the
    namespace without the correction, under the readable versions' name or, with
    `across`, under the other name. Fails when the rule takes the version below from
    every version: it lifts the start of the version above to the end of the hidden
    correction's span, past the world time, and serves the version below it instead."""
    first, copy = _readable(way, across=across), _readable(way, across=across, at=_ASKED)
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


@pytest.mark.parametrize("way", HIDDEN)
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
    readable, today = _readable(way, across=True), _readable(way, across=True, at=_LATER)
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
@pytest.mark.parametrize("way", HIDDEN)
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
    readable = _readable(way, tags=("consolidated",))
    hidden = _hidden(way, at=_BETWEEN)
    heads = (_readable(way, at=_LATER),)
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
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_written_again_after_the_bound_counts_the_gap_of_its_new_head(
    clickhouse: Any, way: str, world_time: bool
) -> None:
    """A key whose hidden version decides at the time asked, above a version the reader
    reads, then deleted and written again after the settle window, with a new head the
    history lacks, counts once as `pending`, as in the namespace without the hidden
    version, which names the key for its life at that time, and as a read by key
    answers. Fails when the heads statement leaves out every head first written after
    the settle window: the new life's head is one, so no gap counts the key."""
    readable = _readable(way)
    hidden = _hidden(way, at=_BETWEEN)
    deleted = _readable(way, at=_ASKED + timedelta(hours=1), deleted=True)
    heads = (_readable(way, at=_LATER, first=_LATER),)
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
@pytest.mark.parametrize("way", HIDDEN)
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
    readable = _readable(way)
    hidden = _hidden(way, at=_BETWEEN, tags=("consolidated",))
    heads = (_readable(way, at=_LATER),)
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
@pytest.mark.parametrize("way", HIDDEN)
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
    heads = (_readable(way, at=_LATER),)
    world = _ASKED if world_time else None
    read, _ = await _read_key(clickhouse, (hidden,), heads, _ASKED, world)
    assert read[6], "a read by key keeps the key"
    (pages, _), (pages_without, _) = await _runs(
        clickhouse, (hidden,), world_time=world_time, limit=10, heads=heads
    )
    assert _behind(pages_without) == [("pending", 1)]
    assert pages == pages_without


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_whose_readable_versions_decide_nothing_about_the_world_time_is_not_read(
    clickhouse: Any, way: str
) -> None:
    """About a world time, the statement that reads the heads the history lacks does not
    read a key whose hidden version decides, above two rows the reader reads of one
    version under the same name, as the history holds them until a merge folds them, that
    differ in status, are deletes and start after the world time, with a live version the
    reader reads below them and a head today it reads that the history lacks: in the
    namespace without the hidden version no version decides under that name, so its
    naming statement leaves the key out too and no gap counts it. The history holds the
    two rows unfolded (`_unfolded`), which a page's `FINAL` reads would fold, so the
    statement is called alone over each namespace. Fails when the statement takes such a
    key for its readable head's differing rows (`head_differs`) without the naming
    statement's test of the deciding version over the readable versions (`unhidden`): it
    returns the key where the namespace without the hidden version returns nothing."""
    late = {"at": _BETWEEN, "deleted": True, "valid_at": _LATER}
    readable = (
        _readable(way),
        _readable(way, status="active", **late),
        _readable(way, status="superseded", **late),
    )
    hidden = _hidden(way, at=_BETWEEN + timedelta(hours=12))
    heads = (_readable(way, at=_LATER),)
    found = [
        await _heads_behind(clickhouse(_unfolded(*held, heads=heads)), _ASKED)
        for held in ((*readable, hidden), readable)
    ]
    assert found == [{}, {}]


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("shape", ["under_the_other_name_alone", "beside_a_served_head"])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_left_out_for_a_hidden_version_counts_the_gap_of_the_head_served_today(
    clickhouse: Any, way: str, shape: str, world_time: bool
) -> None:
    """A key with a version the reader reads and a hidden one above it under one name,
    the head there at the time asked, and under the other name a version the reader reads
    written after that time, below a head today the reader reads and the history lacks,
    counts once as `pending`, as in the namespace without the hidden version: that one
    names the key for the readable version and judges it by the head a read by key serves
    today, the other name's, whose history is behind. The key's head under the first name
    is the hidden version (`under_the_other_name_alone`), or a version the reader reads
    written after that time and held by the history (`beside_a_served_head`), older than
    the other name's head. Fails when the statement that reads the heads the history
    lacks judges such a key by its head under the name where the hidden version decides
    alone: there is none there the reader reads, or one the history holds, and no gap
    counts the key."""
    readable, hidden = _readable(way), _hidden(way, at=_BETWEEN)
    other_then = _readable(way, across=True, at=_ASKED + timedelta(hours=1))
    history: tuple[str, ...] = (readable, other_then)
    heads: tuple[str, ...] = (_readable(way, across=True, at=_LATER),)
    if shape == "under_the_other_name_alone":
        heads += (hidden,)
    else:
        own_today = _readable(way, at=_ASKED + timedelta(hours=2))
        history, heads = (*history, own_today), (*heads, own_today)
    (pages, _), (pages_without, _) = await _runs(
        clickhouse,
        (*history, hidden),
        world_time=world_time,
        limit=10,
        heads=heads,
        kept=history,
    )
    assert _behind(pages_without) == [("pending", 1)]
    assert pages == pages_without


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("due", [True, False])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_left_out_for_a_hidden_version_counts_a_deleted_head_the_window_removes(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, due: bool, world_time: bool
) -> None:
    """A key with a version the reader reads, a hidden one above it under the same name
    that decides at the time asked, and a delete the reader reads after that time, today's
    head and in the history, counts once as `retention_window` when the delete is past its
    own expiry under a retention window, as in the namespace without the hidden version,
    which names the key for the readable version, and as a read by key answers: the head
    check tests the window before the delete. A delete within its expiry counts in no
    gap: a read by key serves it as the delete it is, and the hidden version decides at
    the time asked, so the key answers as one that never existed. Fails when the heads
    statement passes over a deleted head: no gap counts the key the window removes."""
    monkeypatch.setattr(settings, "retention_memory_days", 3650)
    readable, hidden = _readable(way), _hidden(way, at=_BETWEEN)
    expires = {"expires_at": _LATER} if due else {}
    deleted = _readable(way, at=_ASKED + timedelta(hours=1), deleted=True, **expires)
    world = _ASKED if world_time else None
    read, _ = await _read_key(clickhouse, (readable, hidden, deleted), (deleted,), _ASKED, world)
    if not due:
        assert read[6], "a read by key keeps the key"
        pages, _ = await _list(
            clickhouse,
            _setup(*_READABLE, readable, hidden, deleted, heads=(*_READABLE, deleted)),
            world_time=world_time,
            limit=10,
        )
        assert _listed(pages) == ["a", "z"]
        assert _behind(pages) == []
        return
    assert read[0] == "not_retained"
    (pages, _), (pages_without, _) = await _runs(
        clickhouse,
        (readable, hidden, deleted),
        world_time=world_time,
        limit=10,
        heads=(deleted,),
        kept=(readable, deleted),
    )
    assert _behind(pages_without) == [("retention_window", 1)]
    assert pages == pages_without


# A shadow set the reader reads, a shared line's, and a reader of it and of the shadow's set
# 1 who does not read the person's kept set `THEIRS`, which the loader marks kept.
_LINE_SET: tuple[int, tuple[str, ...]] = (3, ())
_KEPT_READER = replace(READER, shadows={SHADOW: (1, 3)}, kept={SHADOW: frozenset({THEIRS[0]})})


@pytest.mark.parametrize("world_time", [False, True])
async def test_a_key_left_out_for_a_hidden_version_counts_the_gap_of_a_head_below_a_kept_one(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, world_time: bool
) -> None:
    """A key whose version under the namespace that decides at the time asked carries a
    removal the reader lacks, above one the reader reads, and whose shared line in the
    shadow ends before that time in a delete past its own expiry under a retention window,
    with another person's kept version stored over that delete as the shadow row key's
    head, counts once as `retention_window`, as in the namespace without the kept version,
    whose shadow head is the delete, and as a read by key answers (`not_retained`), which
    takes the shadow's head from the history below the kept version. Both read by key
    alike, by the same statements, and every page answers alike. Fails when the statement
    that reads the heads of the keys a list reads for a hidden version reads the kept head
    under the whole condition alone: the key then has no head the reader may read under
    either name, and no gap counts it."""
    monkeypatch.setattr(settings, "retention_memory_days", 3650)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(_KEPT_READER, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    target = (_values(NS, "m", SHARED), _values(NS, "m", SHARED, (REMOVAL,), at=_BETWEEN))
    line = (
        _values(SHADOW, "m", _LINE_SET),
        _values(SHADOW, "m", _LINE_SET, at=_BETWEEN, deleted=True, expires_at=_LATER),
    )
    kept = _values(SHADOW, "m", THEIRS, at=_LATER)
    worlds = (
        ((*target, *line, kept), (target[-1], kept)),
        ((*target, *line), (target[-1], line[-1])),
    )
    world = _ASKED if world_time else None
    reads = [
        await _read_key(clickhouse, versions, heads, _ASKED, world) for versions, heads in worlds
    ]
    assert reads[1][0][0] == "not_retained"
    assert reads[0] == reads[1]
    runs = [
        await _list(
            clickhouse,
            _setup(*_READABLE, *versions, heads=(*_READABLE, *heads)),
            world_time=world_time,
            limit=10,
        )
        for versions, heads in worlds
    ]
    assert _listed(runs[1][0]) == ["a", "z"]
    assert _behind(runs[1][0]) == [("retention_window", 1)]
    assert runs[0] == runs[1]


# The namespace's head of the key `m` beside a shadow line under a kept head: the hidden
# version that decides at the time asked, or a version the reader reads that the history
# lacks, as a write cut off between the head and its history row leaves.
_NAMESPACE_HEADS = {
    "hidden": _values(NS, "m", SHARED, (REMOVAL,), at=_BETWEEN),
    "behind": _values(NS, "m", SHARED, at=_LATER),
}


@pytest.mark.parametrize("namespace_head", list(_NAMESPACE_HEADS))
@pytest.mark.parametrize("world_time", [False, True])
async def test_under_postgres_a_list_counts_a_key_below_a_kept_head_as_a_read_by_key(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, world_time: bool, namespace_head: str
) -> None:
    """Under the Postgres authority, where no memory window applies, a key whose version
    under the namespace that decides at the time asked carries a removal the reader lacks,
    and whose shared line in the shadow ends in a delete before that time with another
    person's kept version stored over it as the shadow row key's authority head, answers a
    read by key as in the namespace without the kept version, by the same statements: the
    authority's shadow head is taken from the history below the kept version. A list
    leaves the key out and counts it as that read answers it, as in that namespace: once
    as `pending` where the namespace's head is a version the history lacks, and not at all
    where that head is the hidden version. Fails when a read by key reads the authority's
    kept head under the whole condition alone, so the shadow answers nothing where the
    namespace without the kept version answers its delete, or when a list's gap count and
    a read by key's part."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(_KEPT_READER, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)

    def authority(setup: list[str]) -> Any:
        ch = clickhouse(setup)
        _authority(ch, monkeypatch)
        return ch

    target = (_values(NS, "m", SHARED), _values(NS, "m", SHARED, (REMOVAL,), at=_BETWEEN))
    line = (
        _values(SHADOW, "m", _LINE_SET),
        _values(SHADOW, "m", _LINE_SET, at=_BETWEEN, deleted=True),
    )
    kept = _values(SHADOW, "m", THEIRS, at=_LATER)
    head = _NAMESPACE_HEADS[namespace_head]
    worlds = (((*target, *line, kept), (head, kept)), ((*target, *line), (head, line[-1])))
    world = _ASKED if world_time else None
    reads = [
        await _read_key(authority, versions, heads, _ASKED, world) for versions, heads in worlds
    ]
    runs = [
        await _list(
            authority,
            _setup(*_READABLE, *versions, heads=(*_READABLE, *heads)),
            world_time=world_time,
            limit=10,
        )
        for versions, heads in worlds
    ]
    # The statements alike: the authority's kept heads are bound as values.
    for (kept_world, kept_sent), (never_world, never_sent) in (reads, runs):
        assert kept_world == never_world
        assert [sql for sql, _ in kept_sent] == [sql for sql, _ in never_sent]
    assert _listed(runs[0][0]) == ["a", "z"]
    gaps = reads[0][0][5]
    assert ("pending" in gaps) == (namespace_head == "behind")
    assert _behind(runs[0][0]) == ([("pending", 1)] if "pending" in gaps else [])


async def _both_worlds(
    clickhouse: Any,
    history: tuple[str, ...],
    hidden: str,
    heads: tuple[str, ...],
    *,
    world_time: bool,
) -> tuple[list[tuple[Any, Any]], list[tuple[Any, Any]]]:
    """Every page of the list over a namespace whose history holds the readable keys,
    `history` and `hidden`, and over one without `hidden`, each with the readable keys
    and `heads` as its heads."""
    held = (*_READABLE, *heads)
    pages = [
        (
            await _list(
                clickhouse,
                _setup(*_READABLE, *versions, heads=held),
                world_time=world_time,
                limit=10,
            )
        )[0]
        for versions in ((*history, hidden), history)
    ]
    return pages[0], pages[1]


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_left_out_for_a_hidden_version_counts_a_head_the_history_lacks_beside_it(
    clickhouse: Any, way: str, world_time: bool
) -> None:
    """A key with a version the reader reads and a hidden one above it under one name, the
    head there at the time asked, below a head today the reader reads there and the
    history holds, and under the other name a head the reader reads, first written before
    that time and older than the first name's head, of which the history holds no row,
    counts once as `pending`, as in the namespace without the hidden version: a read by
    key serves the first name's head today, which the head check serves, and adds
    `pending` for the other name's head, which the history lacks. That namespace lists the
    key for its readable version, where the hidden version decides at the time asked and
    the key answers as one that never existed. Fails when the page judges a key read for a
    hidden version by the head served today alone: no gap counts the other name's head;
    and when it also counts that head as a head the history lacks: `pending` counts it
    twice."""
    today = _readable(way, at=_LATER)
    history = (_readable(way), today)
    heads = (today, _readable(way, across=True, at=_ASKED + timedelta(hours=1)))
    pages, pages_without = await _both_worlds(
        clickhouse, history, _hidden(way, at=_BETWEEN), heads, world_time=world_time
    )
    assert _listed(pages) == ["a", "z"]
    assert _listed(pages_without) == ["a", "m", "z"]
    assert _behind(pages_without) == [("pending", 1)]
    assert _behind(pages) == _behind(pages_without)


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_the_heads_cap_takes_every_head_of_the_last_key_read_for_a_hidden_version(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, world_time: bool
) -> None:
    """With room for one head, the statement that reads the heads the history lacks
    returns both heads of a key it reads for a hidden version, one under the namespace
    and one under its derived shadow, and the page counts the key once as `pending`, as
    in the namespace without the hidden version: the key is the one of
    `test_a_key_left_out_for_a_hidden_version_counts_a_head_the_history_lacks_beside_it`.
    Fails when the cap cuts a key's heads: one head comes back, and the page judges the
    key by that head alone."""
    monkeypatch.setattr(past_time.store, "HEADS_BEHIND_MAX", 1)
    today = _readable(way, at=_LATER)
    history = (_readable(way), today)
    heads = (today, _readable(way, across=True, at=_ASKED + timedelta(hours=1)))
    hidden = _hidden(way, at=_BETWEEN)
    held = (*_READABLE, *heads)
    world = _ASKED if world_time else None
    found = await _heads_behind(clickhouse(_setup(*_READABLE, *history, hidden, heads=held)), world)
    assert [key[3] for key in found] == ["m"]
    (key_read,) = found.values()
    assert isinstance(key_read, past_time.store.HiddenKey)
    assert sorted(key_read.heads) == sorted([NS, SHADOW])
    pages, pages_without = await _both_worlds(
        clickhouse, history, hidden, heads, world_time=world_time
    )
    assert _behind(pages_without) == [("pending", 1)]
    assert _behind(pages) == _behind(pages_without)


@pytest.mark.parametrize("world_time", [False, True])
async def test_the_heads_cap_leaves_out_the_head_past_it_of_another_key(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, world_time: bool
) -> None:
    """With room for one head, of two keys, each with one head the history lacks, the
    statement returns the first alone, and the page counts it once as `pending`: the
    statement asks for one head past the cap, which it keeps only beside the other head
    of its own key. Fails when the head past the cap is kept: both keys come back, and
    the page counts two."""
    monkeypatch.setattr(past_time.store, "HEADS_BEHIND_MAX", 1)
    heads = (*_READABLE, _values(NS, "b", SHARED), _values(NS, "c", SHARED))
    world = _ASKED if world_time else None
    found = await _heads_behind(clickhouse(_setup(*_READABLE, heads=heads)), world)
    assert [key[3] for key in found] == ["b"]
    pages, _ = await _list(
        clickhouse, _setup(*_READABLE, heads=heads), world_time=world_time, limit=10
    )
    assert _listed(pages) == ["a", "z"]
    assert _behind(pages) == [("pending", 1)]


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_left_out_for_a_hidden_version_counts_pending_once_when_its_head_today_serves(
    clickhouse: Any, way: str, world_time: bool
) -> None:
    """A key with a version the reader reads and a hidden one above it under one name, the
    head there at the time asked, below a head today the reader reads there and the
    history holds, and under the other name a version the reader reads written after that
    time, below a head today the reader reads and the history lacks, older than the first
    name's head and of a life begun by that time, counts `pending` once, as in the
    namespace without the hidden version: a read by key serves the first name's head
    today, which the head check serves, and adds `pending` for the other name's head the
    history lacks. That namespace lists the key for its readable version, where the
    hidden version decides at the time asked and the key answers as one that never
    existed. Fails when the page counts a key read for a hidden version only by the head
    a read by key serves today (`served_head`): it counts no gap."""
    today = _readable(way, at=_LATER)
    other_then = _readable(way, across=True, at=_ASKED + timedelta(hours=1))
    history = (_readable(way), today, other_then)
    heads = (today, _readable(way, across=True, at=_ASKED + timedelta(hours=2)))
    pages, pages_without = await _both_worlds(
        clickhouse, history, _hidden(way, at=_BETWEEN), heads, world_time=world_time
    )
    assert _listed(pages) == ["a", "z"]
    assert _listed(pages_without) == ["a", "m", "z"]
    assert _behind(pages_without) == [("pending", 1)]
    assert _behind(pages) == _behind(pages_without)


# A tag that names a person, and one that names none.
_PEOPLE_TAG, _PLAIN_TAG = "decision:owner:k1", "deploy"
# Where a key's `high` version is: the hidden one, or the one the reader reads.
_HIGH_IN = ("hidden", "readable")


@pytest.mark.parametrize("high", _HIGH_IN)
async def test_a_key_left_out_for_a_hidden_version_counts_no_gap_under_a_people_tag_if_high(
    clickhouse: Any, high: str
) -> None:
    """Under a tag filter that names a people tag, a list about the record alone, where
    the statement that names the keys tests each head, counts in no gap a key with a
    version the reader reads that carries the tag and a hidden one above it, the head at
    the time asked, below a head today the reader reads and the history lacks, all under
    one name, when one of its versions is `high`, the hidden one or the one the reader
    reads: that statement names no key under a name with a `high` version under such a
    filter, and a read by key holds the key `high` whichever version is. Under a filter
    that names no people tag the same key counts `pending`. Fails when the heads
    statement reads such a key for its hidden deciding version under a people tag:
    `pending` counts it."""
    way, tags = "under-a-removal", (_PEOPLE_TAG, _PLAIN_TAG)
    labelled = {name: {"sensitivity": "high"} if high == name else {} for name in _HIGH_IN}
    readable = _readable(way, tags=tags, **labelled["readable"])
    hidden = _hidden(way, at=_BETWEEN, tags=tags, **labelled["hidden"])
    setup = _setup(*_READABLE, readable, hidden, heads=(*_READABLE, _readable(way, at=_LATER)))
    counted = {}
    for tag in (_PEOPLE_TAG, _PLAIN_TAG):
        pages, _ = await _list(clickhouse, setup, world_time=False, limit=10, tags=[tag])
        assert _listed(pages) == []
        counted[tag] = _behind(pages)
    assert counted == {_PEOPLE_TAG: [], _PLAIN_TAG: [("pending", 1)]}


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("high", [*_HIGH_IN, None])
async def test_a_key_left_out_for_a_hidden_version_counts_no_gap_if_high_and_expired_today(
    clickhouse: Any, high: str | None, world_time: bool
) -> None:
    """A key with a version the reader reads and a hidden one above it under the
    namespace, the head there at the time asked, below a head today the reader reads and
    the history holds, and under the shadow a head today the reader reads and the history
    lacks, older than the first, both heads past their own expiry, counts in no gap when
    one of its versions is `high`, the hidden one or the one the reader reads, as a read
    by key answers: the namespace's head is the one served today, which the head check
    drops for a `high` key past its expiry, so the shadow's `pending` does not answer for
    the key. With no `high` version the check serves that head and the key counts
    `pending` for the shadow's, as a read by key adds it. Fails when the heads statement
    judges the key it reads for a hidden version as one with no `high` version: the key
    counts `pending`."""
    way = "under-a-removal"
    labelled = {name: {"sensitivity": "high"} if high == name else {} for name in _HIGH_IN}
    expired = {"expires_at": _ASKED + timedelta(hours=3)}
    today = _readable(way, at=_ASKED + timedelta(hours=2), **expired)
    shadow_today = _readable(way, across=True, at=_ASKED + timedelta(hours=1), **expired)
    history = (
        _readable(way, **labelled["readable"]),
        _hidden(way, at=_BETWEEN, **labelled["hidden"]),
        today,
    )
    world = _ASKED if world_time else None
    read, _ = await _read_key(clickhouse, history, (today, shadow_today), _ASKED, world)
    pages, _ = await _list(
        clickhouse,
        _setup(*_READABLE, *history, heads=(*_READABLE, today, shadow_today)),
        world_time=world_time,
        limit=10,
    )
    assert _listed(pages) == ["a", "z"]
    expected = [] if high else [("pending", 1)]
    assert _behind(pages) == expected
    assert ("pending" in read[5]) == bool(expected)


@pytest.mark.parametrize("way", HIDDEN)
async def test_memory_history_probes_a_version_below_a_hidden_delete_as_without_it(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """`memory.history` of a key with a version the reader reads, a hidden delete above
    it and a version the reader reads above that, today's head and in the history, all
    under one name and of one first write, probes the refusals of each text it returns as
    in the namespace without the hidden delete: against every refusal, as versions of the
    key's live history. Fails when the guard groups the versions by the newest delete of
    every version under the name: the version below the hidden delete is probed against
    erasures alone, as retained history of a deleted key, so a writer's deletion that
    matches its text does not withhold it."""
    probes: list[tuple[str, bool, int]] = []

    async def recorded(
        _org: str, _ns: str, user_id: str, values: Any, *, erasure_only: bool
    ) -> set[int]:
        probes.append((user_id, erasure_only, len(values)))
        return set()

    monkeypatch.setattr(past_time, "refused_texts", recorded)
    first, today = _readable(way), _readable(way, at=_LATER)
    hidden = _hidden(way, at=_BETWEEN, deleted=True)
    identity = Identity(org=ORG, namespace=NS, agent="a", user_id="-", session_id="-")

    async def probed(versions: tuple[str, ...]) -> list[tuple[str, bool, int]]:
        probes.clear()
        ch = clickhouse(_setup(*versions, heads=(today,)))
        with request_work.http_owner({}):
            rows = await history.list_history(identity, "m", scope=WHOLE_NAMESPACE, ch=ch)
            await past_time.history_guard(ORG, NS, "m", rows, int(_NOW.timestamp()))
        return sorted(probes)

    with_hidden = await probed((first, hidden, today))
    without = await probed((first, today))
    assert without == [("-", False, 2)]
    assert with_hidden == without


# The key `m` under both names, in each layout of the namespace head the history lacks:
# today's served head (`namespace`, written after the shadow's head today) or a row the
# namespace held at the time asked, older than the shadow's head today (`shadow`).
_NS_HEAD = {
    "namespace": _values(NS, "m", SHARED, at=_LATER + timedelta(days=1)),
    "shadow": _values(NS, "m", SHARED, at=_BETWEEN + timedelta(hours=12)),
}
# A version of `m` the reader reads in the shadow, and the shadow's head today above it.
_IN_SHADOW = (_values(SHADOW, "m", MINE), _values(SHADOW, "m", MINE, at=_LATER))
# A version of `m` kept for another person, the shadow's head at the time asked.
_HIDDEN_IN_SHADOW = _hidden("kept-for-another", at=_BETWEEN)


def _with_ns_head(decides: str, hidden: bool, *others: str) -> list[str]:
    """The readable keys, `others` in the history and as heads, and `m`, with the shadow's
    hidden head at the time asked when `hidden`, and the namespace head of `decides`,
    which the history holds no row of."""
    held = (_IN_SHADOW[0], *((_HIDDEN_IN_SHADOW,) if hidden else ()), _IN_SHADOW[1])
    return _setup(
        *_READABLE,
        *others,
        *held,
        heads=(*_READABLE, *others, _IN_SHADOW[1], _NS_HEAD[decides]),
    )


async def _read_by_key(world_time: bool) -> past_time.KeyAnswer:
    """What a read of `m` by its key answers at the time asked."""
    asked = past_time_list.asked(_asked(_ASKED if world_time else None))
    assert asked is not None
    with request_work.http_owner({}):
        read = await past_time.read_keys(ORG, NS, ("a", "-", "-"), ["m"], asked[0])
    return read.answers["m"]


_M = ("a", "-", "-", "m")


async def _searched(
    ch: Any,
    world_time: bool,
    ranked: tuple[tuple[str, str, str, str], ...] = (_M,),
    *,
    top_k: int = 10,
) -> tuple[list[str], list[int]]:
    """The hits of a search at the time asked of `top_k` whose candidates are the keys of
    `ranked`, in rank order, each matched at the version it serves, through the guards
    (`past_time.read_ranked`), the block's per-key cap and the heads statement, and the
    count of its `pending` gap."""
    input = MemorySearchInput(
        org=ORG,
        namespace=NS,
        agent="a",
        query="v",
        top_k=top_k,
        known_as_of=_ASKED,
        **({"as_of": _ASKED} if world_time else {}),
    )
    asked = past_time_list.asked(_asked(_ASKED if world_time else None))
    assert asked is not None
    instants = asked[0]
    # Every version here carries the hash column's default, read as the legs read it.
    (row,) = await ch.query_all(
        "SELECT DISTINCT toStringCutToZero(content_sha256) AS sha FROM loom.memory_versions", {}
    )
    candidates = [
        past_search._Fused(key, str(row["sha"]), 2.0 - i, None) for i, key in enumerate(ranked)
    ]
    search, rule = past_search._search_set(input, instants)
    with request_work.http_owner({}):
        read, served = await past_search._private_hits(
            input,
            instants,
            search,
            rule,
            past_search._Ranked(candidates, candidates, None, None, horizon_s=None),
            int(_NOW.timestamp()),
        )
    coverage = read.coverage(
        instants, NS, searched=(), cut=False, shared=past_time.SharedSet(), shared_cut=False
    )
    pending = [g.count or 0 for g in coverage.gaps if (g.kind, g.reason) == ("memory", "pending")]
    return [hit.memory_key for hit, _ in served], pending


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("decides", ["namespace", "shadow"])
async def test_a_key_whose_namespace_head_the_history_lacks_counts_pending_once(
    clickhouse: Any, decides: str, world_time: bool
) -> None:
    """A key with a version the reader reads in the shadow and a head in the namespace the
    history holds no row of, either today's served head or a row the namespace held at
    the time asked, answers `pending` once on a read by key, a list and a search, about
    the record alone and about a world time, with and without a version kept for another
    person as the shadow's head then. Served today, the namespace head decides the key.
    Held then, it may be the row a read then served, so a read that serves the shadow's
    version adds `pending`; where the hidden version decides the shadow's name, the key
    answers `pending` alone. Fails when the read by key serves the shadow's version with
    no gap beside a namespace row held then, or when the list or the search counts the
    namespace head of a key it judged again: `pending` twice, or once less."""
    for hidden in (True, False):
        ch = clickhouse(_with_ns_head(decides, hidden))
        with request_work.http_owner({}):
            pages = await _pages(_ASKED if world_time else None, 10)
        answer = await _read_by_key(world_time)
        hits, pending = await _searched(ch, world_time)
        assert _behind(pages) == [("pending", 1)]
        assert pending == [1]
        if decides == "shadow" and not hidden:
            assert (_listed(pages), _versions_of_m(pages), hits) == (
                ["a", "m", "z"],
                [record_bound_ns(_WRITTEN)],
                ["m"],
            )
            assert answer.row is not None and answer.row.version == record_bound_ns(_WRITTEN)
            assert (answer.verdict, answer.gaps) == ("value", {"pending"})
        else:
            assert (_listed(pages), hits) == (["a", "z"], [])
            assert (answer.verdict, answer.gaps) == ("pending", {"pending"})


@pytest.mark.parametrize("world_time", [False, True])
async def test_a_hidden_shadow_head_beside_todays_namespace_head_counts_as_without_it(
    clickhouse: Any, world_time: bool
) -> None:
    """Where today's served head is the namespace's, which the history holds no row of,
    a version kept for another person as the shadow's head at the time asked changes no
    page: with it the statement that names the keys leaves the key out and the heads the
    history lacks count it; without it the page names the key from the shadow and judges
    it `pending` by the namespace head. Fails when the heads statement counts that key
    again: the namespace without the hidden version counts it twice."""
    pages = []
    for hidden in (True, False):
        clickhouse(_with_ns_head("namespace", hidden))
        with request_work.http_owner({}):
            pages.append(await _pages(_ASKED if world_time else None, 10))
    assert _behind(pages[0]) == [("pending", 1)]
    assert pages[0] == pages[1]


@pytest.mark.parametrize("world_time", [False, True])
async def test_a_namespace_head_whose_life_began_after_the_time_asked_adds_no_gap(
    clickhouse: Any, world_time: bool
) -> None:
    """A namespace head the history holds no row of, whose life began after the time
    asked and below the shadow's head today, held no row then: a read by key, a list and
    a search serve the shadow's version with no gap. Fails when a read adds `pending` for
    any namespace head above its history, whenever its life began."""
    later = _values(NS, "m", SHARED, at=_LATER, first=_LATER)
    today = _values(SHADOW, "m", MINE, at=_LATER + timedelta(days=1))
    ch = clickhouse(_setup(*_READABLE, _IN_SHADOW[0], today, heads=(*_READABLE, today, later)))
    with request_work.http_owner({}):
        pages = await _pages(_ASKED if world_time else None, 10)
    answer = await _read_by_key(world_time)
    hits, pending = await _searched(ch, world_time)
    assert (_listed(pages), _behind(pages), hits, pending) == (["a", "m", "z"], [], ["m"], [])
    assert (answer.verdict, answer.gaps) == ("value", frozenset())


@pytest.mark.parametrize("world_time", [False, True])
async def test_a_key_the_fence_drops_counts_no_pending(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, world_time: bool
) -> None:
    """A key named from its shadow's history whose version there a consolidation wrote,
    under a user's erasure, is dropped by the page's fence and by the search's guards, as
    a read by key drops it, so its namespace head the history lacks counts in no gap. The
    heads statement's own fence check holds no version of the key and does not see the
    consolidation. Fails when the page or the search leaves only the keys the guards did
    not drop out of the heads statement's count: the dropped key counts `pending` once."""

    async def erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence(users=frozenset({"someone"}))

    async def ledger(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        return [("user_id", "someone")], [[] for _ in probes]

    monkeypatch.setattr(past_time, "_fence", erasure)
    monkeypatch.setattr(past_time.store, "ledger_and_sizes", ledger)
    consolidated = _values(SHADOW, "m", MINE, tags=("consolidated",))
    ch = clickhouse(
        _setup(*_READABLE, consolidated, heads=(*_READABLE, consolidated, _NS_HEAD["namespace"]))
    )
    with request_work.http_owner({}):
        pages = await _pages(_ASKED if world_time else None, 10)
    answer = await _read_by_key(world_time)
    hits, pending = await _searched(ch, world_time)
    assert (_listed(pages), _behind(pages), hits, pending) == (["a", "z"], [], [], [])
    assert answer.dropped


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("reach", ["top_k", "per_key_cap"])
async def test_a_search_counts_a_kept_candidate_it_does_not_reach_as_a_key_it_never_ranked(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, reach: str, world_time: bool
) -> None:
    """A candidate the guards keep but the search does not reach, ranked below a served
    one past `top_k` or left out by the block's per-key cap beside another writer's row
    of the same key, is counted by the heads statement as a key the search never ranked:
    its namespace head, held at the time asked, which the history lacks, counts `pending`
    once, as a read of it by its key answers. Fails when the search leaves every candidate
    it judged out of that statement's count: the key counts in no gap."""
    if reach == "top_k":
        setup, ranked, top_k = _with_ns_head("shadow", False), (("a", "-", "-", "a"), _M), 1
        expected = ["a"]
    else:
        monkeypatch.setattr(settings, "memory_search_per_key_cap", 1)
        # Another session's row of the same key, which the cap of one keeps.
        setup = _with_ns_head("shadow", False, _values(NS, "m", SHARED, session="s2"))
        ranked, top_k, expected = (("a", "-", "s2", "m"), _M), 10, ["m"]
    ch = clickhouse(setup)
    hits, pending = await _searched(ch, world_time, ranked, top_k=top_k)
    assert (hits, pending) == (expected, [1])
    answer = await _read_by_key(world_time)
    assert (answer.verdict, answer.gaps) == ("value", {"pending"})


@pytest.mark.parametrize("world_time", [False, True])
async def test_a_namespace_head_above_an_older_readable_row_counts_pending_once(
    clickhouse: Any, world_time: bool
) -> None:
    """A namespace head the history lacks above an older version the reader reads there,
    held at the time asked, beside the shadow's row served today, adds `pending` to the
    shadow's version on a read by key, a list and a search: the heads statement does not
    count it, since the namespace's history holds a readable row of the key. Fails when a
    read adds `pending` only for a namespace whose history holds no row of the key."""
    shadow = (_values(SHADOW, "m", MINE, at=_WRITTEN + timedelta(hours=1)), _IN_SHADOW[1])
    older = _values(NS, "m", SHARED)
    held = (older, *shadow)
    ch = clickhouse(_setup(*_READABLE, *held, heads=(*_READABLE, shadow[1], _NS_HEAD["shadow"])))
    with request_work.http_owner({}):
        pages = await _pages(_ASKED if world_time else None, 10)
    answer = await _read_by_key(world_time)
    hits, pending = await _searched(ch, world_time)
    first = record_bound_ns(_WRITTEN + timedelta(hours=1))
    assert (_listed(pages), _versions_of_m(pages), _behind(pages)) == (
        ["a", "m", "z"],
        [first],
        [("pending", 1)],
    )
    assert (hits, pending) == (["m"], [1])
    assert answer.row is not None and answer.row.version == first
    assert (answer.verdict, answer.gaps) == ("value", {"pending"})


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


async def _heads_behind(ch: Any, world: datetime | None) -> dict[Any, Any]:
    """What `store.heads_behind` reads for a list of the whole namespace at the time
    asked, about the world time `world` when one is given, with no retention window."""
    return await past_time.store.heads_behind(
        _query(world is not None),
        record_bound_ns(_ASKED),
        scope=WHOLE_NAMESPACE,
        after=None,
        up_to=None,
        since_s=int(_NOW.timestamp()),
        margin_s=60,
        listed=past_time.store.Listed(
            world, None, _NOW, list_served_statuses(), stated_dates_only=False
        ),
        ch=ch,
    )


# The rows that share a key's head version, one in the namespace and one in the shadow:
# whether each is one the reader reads.
_PAIRS = [(True, False), (False, True), (False, False)]


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize(("in_namespace", "in_shadow"), _PAIRS)
async def test_a_key_is_named_when_a_row_of_its_head_version_is_readable(
    clickhouse: Any, in_namespace: bool, in_shadow: bool, world_time: bool
) -> None:
    """`store.keys_at` names a key whose head version has a row under the namespace and
    one under the shadow, written at the same record time, when the reader reads either
    row, and does not name it when it reads neither, about the record alone and about a
    world time the head starts by. Fails when the statement names a key for a row the
    reader may not read, or leaves out one whose row under either name it reads."""
    ns_row = _values(NS, "m", SHARED) if in_namespace else _values(NS, "m", SHARED, (REMOVAL,))
    shadow_row = _values(SHADOW, "m", MINE if in_shadow else THEIRS)
    named = await _named(clickhouse(_setup(ns_row, shadow_row)), world_time)
    assert named == (["m"] if in_namespace or in_shadow else [])


def _unfolded(*held: str, heads: tuple[str, ...] | None = None) -> list[str]:
    """The setup of `_setup(*held, heads=heads)` with the history inserted unfolded
    (`optimize_on_insert = 0`), which keeps every row of a version in the insert's one part
    of each month, as the history holds them until a merge folds them: an insert that
    folds would fold them at once, and no merge takes a month's only part. A `FINAL` read
    folds them as it folds the history's."""
    insert = f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES"
    unfolded = (
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) SETTINGS optimize_on_insert = 0 VALUES"
    )
    return [statement.replace(insert, unfolded, 1) for statement in _setup(*held, heads=heads)]


@pytest.mark.parametrize("readable_first", [True, False])
@pytest.mark.parametrize("world_time", [False, True])
async def test_a_key_is_named_when_one_row_of_its_head_version_under_a_name_is_readable(
    clickhouse: Any, world_time: bool, readable_first: bool
) -> None:
    """`store.keys_at` names a key whose head version has two rows under the namespace,
    one the reader reads and one written under the removal it lacks, with the same
    state, about the record alone and about a world time the head starts by, with the
    rows written in either order: where rows share the head version, one the condition
    admits is enough. Fails when the statement judges the head version by one of its
    rows: in one of the orders that row is the hidden one, and the key is left out."""
    rows = (_values(NS, "m", SHARED), _values(NS, "m", SHARED, (REMOVAL,)))
    held = rows if readable_first else rows[::-1]
    assert await _named(clickhouse(_unfolded(*held)), world_time) == ["m"]


@pytest.mark.parametrize("late_first", [True, False])
async def test_a_key_is_named_about_a_world_time_when_a_row_of_its_head_starts_after_it(
    clickhouse: Any, late_first: bool
) -> None:
    """About a world time, `store.keys_at` names a key whose hidden head version has two
    rows under the namespace, one stated to start after the world time and one with no
    stated start, which starts by it, above a version the reader reads, with the rows
    written in either order: not every row of the head starts by the world time, so the
    read may take the late one, the head then does not decide, and the readable version
    below serves. Fails when the statement reads the head version's start from one of
    its rows: in one of the orders that row starts by the world time, the statement
    judges the hidden head, and the key is left out."""
    head = (
        _hidden("under-a-removal", at=_BETWEEN, valid_at=_LATER),
        _hidden("under-a-removal", at=_BETWEEN),
    )
    held = (_values(NS, "m", SHARED), *(head if late_first else head[::-1]))
    assert await _named(clickhouse(_unfolded(*held)), world_time=True) == ["m"]


async def test_a_key_is_named_about_a_world_time_for_a_live_row_tied_with_a_delete(
    clickhouse: Any,
) -> None:
    """About a world time, `store.keys_at` names a key whose hidden head starts after the
    world time, above a version with a row the reader reads and a hidden delete under
    the same name, as the history holds them until a merge folds the two rows: the rule
    orders the versions by version alone, so when the live row is read first it serves.
    Fails when the statement asks for a live version above the last delete rather than
    one not below it."""
    held = (
        _values(NS, "m", SHARED),
        _values(NS, "m", SHARED, (REMOVAL,), deleted=True),
        _hidden("under-a-removal", at=_BETWEEN, valid_at=_LATER),
    )
    assert await _named(clickhouse(_unfolded(*held)), world_time=True) == ["m"]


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
            SHARED,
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
@pytest.mark.parametrize("way", HIDDEN)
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
    today = _values(NS, "m", SHARED, at=_LATER)
    with_hidden = await _read_key(
        clickhouse, (*readable, hidden, today), (today, hidden), _ASKED, _ASKED
    )
    without = await _read_key(clickhouse, (*readable, today), (today,), _ASKED, _ASKED)
    if shape == "served_below":
        assert without[0][:2] == ("value", _LONG_FROM)
    else:
        assert without[0][0] == "no_recorded_assertion" and without[0][5] == []
    assert with_hidden == without


@pytest.mark.parametrize("way", HIDDEN)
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
    today = _values(NS, "m", SHARED, at=_LATER)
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
@pytest.mark.parametrize("way", HIDDEN)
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
    today = _values(NS, "m", SHARED, at=_LATER)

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


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_row_below_the_last_version_a_read_walks_is_left_out_as_without_it(
    clickhouse: Any, way: str
) -> None:
    """About a world time, a key with one more readable version than one read walks,
    whose lowest alone starts by then, and a hidden row between the lowest two, which
    starts by then too, answers and sends the statements as in the namespace without the
    hidden row: with no version and a `cut` gap. Fails when the read keeps a row with as
    many readable rows above it as it walks, which holds the lowest version and the
    hidden row: the hidden row decides, and the key answers as one the reader may not
    read."""
    readable = _long(past_time.store.VERSIONS_PER_KEY + 1, first_holds=True)
    hidden = _hidden(way, version=_LONG_FROM + _STEP // 2)
    today = _values(NS, "m", SHARED, at=_LATER)
    with_hidden = await _read_key(
        clickhouse, (*readable, hidden, today), (today, hidden), _ASKED, _ASKED
    )
    without = await _read_key(clickhouse, (*readable, today), (today,), _ASKED, _ASKED)
    assert without[0][0] != "value" and "cut" in without[0][5]
    assert with_hidden == without


@pytest.mark.parametrize("way", HIDDEN)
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
    served = _readable(way, across=True, version=_LONG_FROM)
    hidden = _hidden(way, version=_LONG_FROM, valid_at=_LATER)
    today = _values(NS, "m", SHARED, at=_LATER)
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


@pytest.mark.parametrize("way", HIDDEN)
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
    held = _readable(way, across=True, version=_LONG_FROM)
    hidden = tuple(
        _hidden(way, version=_LONG_FROM + (i + 1) * _STEP, valid_at=_LATER) for i in range(cap)
    )
    today = _values(NS, "m", SHARED, at=_LATER)
    with_hidden = await _read_key(
        clickhouse, (held, *hidden, today), (today, held, hidden[-1]), _ASKED, _ASKED
    )
    without = await _read_key(clickhouse, (held, today), (today, held), _ASKED, _ASKED)
    assert without[0][:2] == ("value", _LONG_FROM)
    assert with_hidden == without


def _rows_returned(clickhouse: Any, returned: list[tuple[str, int]]) -> Any:
    """`clickhouse` whose client also keeps in `returned` each statement it is sent, with
    the number of rows it returns."""

    def install(setup: list[str]) -> Any:
        ch = clickhouse(setup)
        query_all = ch.query_all

        async def keeping(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
            rows = await query_all(sql, params, **kw)
            returned.append((sql, len(rows)))
            return rows

        ch.query_all = keeping
        return ch

    return install


def _versions_returned(returned: list[tuple[str, int]]) -> list[int]:
    """The rows each statement of a key's versions under a label scope, or of named
    versions under any scope, returned, in the order sent."""
    return [n for sql, n in returned if "readable_above" in sql or "asked_above" in sql]


def _cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two versions walked a key and four rows a list, the ratio the store holds them at."""
    monkeypatch.setattr(past_time.store, "VERSIONS_PER_KEY", 2)
    monkeypatch.setattr(past_time.store, "LIST_ROWS_MAX", 4)


# The field of a read by key's answer that says whether its status is dated.
_DATED = 4


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_readable_head_above_more_hidden_ones_than_a_list_holds_answers_as_without_them(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, world_time: bool
) -> None:
    """With four rows a list, a read by key of a key whose newest version the reader reads
    sits above five hidden ones under its name answers with that version, its coverage
    and the statements it counts as the namespace without them: the newest of the four
    rows read decides. Its status alone is undated, since the rows read leave the version
    below it unread, as a read of the newest two rows whatever their labels leaves it.
    Fails when the read answers with no version, a `cut` gap or another version, or dates
    the status by a version below it that it did not read."""
    _cap(monkeypatch)
    newest = _readable(way, version=_LONG_FROM + 5 * _STEP)
    hidden = tuple(_hidden(way, version=_LONG_FROM + i * _STEP) for i in range(5))
    world = _ASKED if world_time else None
    with_hidden = await _read_key(clickhouse, (*hidden, newest), (newest,), _ASKED, world)
    without = await _read_key(clickhouse, (newest,), (newest,), _ASKED, world)
    assert without[0][:2] == ("value", _LONG_FROM + 5 * _STEP)
    assert (with_hidden[0][_DATED], without[0][_DATED]) == (False, True)
    assert with_hidden[0][:_DATED] + with_hidden[0][_DATED + 1 :] == (
        without[0][:_DATED] + without[0][_DATED + 1 :]
    )
    assert with_hidden[1] == without[1]


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_of_hidden_versions_alone_past_what_a_list_holds_answers_as_a_missing_key(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, world_time: bool
) -> None:
    """With four rows a list, a read by key of a key whose five versions the reader may
    not read answers, with its coverage and the statements it counts, as a read of a key
    the namespace never held. Fails when such a key answers with a `cut` gap, or
    otherwise apart from a missing one."""
    _cap(monkeypatch)
    other = _values(NS, "a", SHARED)
    hidden = tuple(_hidden(way, version=_LONG_FROM + i * _STEP) for i in range(5))
    world = _ASKED if world_time else None
    answer = await _read_key(clickhouse, (other, *hidden), (other, *hidden), _ASKED, world)
    missing = await _read_key(clickhouse, (other,), (other,), _ASKED, world)
    assert answer == missing
    assert answer[0][:2] == ("no_recorded_assertion", None)


_KEY_H = ("a", "-", "-", "h")


def _dated(pages: list[tuple[Any, Any]], key: str) -> tuple[list[bool], list[tuple[Any, Any]]]:
    """Whether each entry of `key` in `pages` has its status dated, and `pages` with
    those entries saying nothing of it."""
    dated = [e["status_dated"] for p, _ in pages for e in p["entries"] if e["memory_key"] == key]
    left = [
        (
            p
            | {
                "entries": [
                    e | {"status_dated": None} if e["memory_key"] == key else e
                    for e in p["entries"]
                ]
            },
            after,
        )
        for p, after in pages
    ]
    return dated, left


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_list_and_a_search_beside_keys_past_what_a_list_holds_answer_as_without_them(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, world_time: bool
) -> None:
    """With four rows a list, a list and a search over a namespace holding a key whose
    newest version the reader reads above five hidden ones, and a key of five hidden
    versions alone, list and return the first as the namespace without the hidden
    versions does, and the second as a key it never held: the pages, the statements the
    list counts, the hits and the search's `pending` count are the same, but for the
    first key's status, undated as in a read of it by key. Fails when a list or a search
    that walks such a key drops or cuts the first key, lists the second, or counts
    another page, gap or statement."""
    _cap(monkeypatch)
    newest = _readable(way, version=_LONG_FROM + 5 * _STEP)
    hidden = tuple(_hidden(way, version=_LONG_FROM + i * _STEP) for i in range(5))
    alone = tuple(_hidden(way, key="h", version=_LONG_FROM + i * _STEP) for i in range(5))
    worlds = {
        "hidden": (*_READABLE, *hidden, newest, *alone),
        "without": (*_READABLE, newest),
    }
    answers = {}
    for world, versions in worlds.items():
        pages, counted = await _list(clickhouse, _setup(*versions), world_time=world_time, limit=10)
        hits = await _searched(clickhouse(_setup(*versions)), world_time, (_KEY_H, _M))
        dated, left = _dated(pages, "m")
        answers[world] = (dated, (left, counted, hits))
    assert _listed(answers["hidden"][1][0]) == ["a", "m", "z"]
    assert answers["hidden"][1][2][0] == ["m"]
    assert (answers["hidden"][0], answers["without"][0]) == ([False], [True])
    assert answers["hidden"][1] == answers["without"][1]


@pytest.mark.parametrize("hidden", [5, 2])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_name_whose_rows_reach_what_a_list_holds_short_of_its_readable_versions_is_cut(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, hidden: int
) -> None:
    """With two versions walked a key and four rows a list, a read by key about the time
    asked of a key under one name, whose newest version and lowest version the reader
    reads, the newest starting after that time and the lowest holding from its first
    write, with `hidden` hidden versions between them that start after that time too:
    with five, the newest four rows hold no version that decides, so it answers no
    version and `cut`, as a read of the newest two rows whatever their labels answers;
    with two, the lowest version is the fourth row and answers, as in the namespace
    without the hidden versions, where a read of the newest two rows whatever their
    labels answers `cut`. Fails when a name whose rows reach what a list holds with no
    version that decides is not cut, or when a list holds fewer rows than that."""
    _cap(monkeypatch)
    lowest = _readable(way, version=_LONG_FROM)
    top = _readable(way, version=_LONG_FROM + (hidden + 1) * _STEP, valid_at=_LATER)
    between = tuple(
        _hidden(way, version=_LONG_FROM + (1 + i) * _STEP, valid_at=_LATER) for i in range(hidden)
    )
    versions = (lowest, *between, top)
    answer, _ = await _read_key(clickhouse, versions, versions, _ASKED, _ASKED)
    without, _ = await _read_key(clickhouse, (lowest, top), (lowest, top), _ASKED, _ASKED)
    assert without[:2] == ("value", _LONG_FROM) and "cut" not in without[5]
    if hidden == 5:
        assert (answer[0], answer[1], answer[5]) == ("no_recorded_assertion", None, ["cut"])
    else:
        assert answer == without


@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_readable_correction_past_the_newest_rows_moves_a_start_as_without_hidden_ones(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, mirror: bool
) -> None:
    """With two versions walked a key and four rows a list, a read by key about the time
    asked of a key under one name whose head today the reader reads: a hidden version
    starting after that time, below it a version holding from before it, then a readable
    bounded correction whose span lies after it, and a readable version holding from
    before it. The correction lifts the start of the version above it past the time
    asked, as in the namespace without the hidden versions: where that version is
    readable nothing decides and the read is `cut`; with `mirror` it is hidden and no
    longer decides, and the lowest version answers. A read of the newest two rows
    whatever their labels does not reach the correction, so it serves the readable
    version with an undated status, or with `mirror` answers as a key that never
    existed. The hidden version on top widens the read to the other identities, as any
    hidden newest version of the caller's own does (`past_time._holds`), so the answers
    alone are compared. Fails when the read stops at the newest two rows."""
    _cap(monkeypatch)
    span = {
        "valid_at": datetime(2026, 1, 10, tzinfo=UTC),
        "valid_to": datetime(2026, 1, 20, tzinfo=UTC),
    }
    lowest = _readable(way, version=_LONG_FROM, valid_at=_WRITTEN)
    correction = _readable(way, version=_LONG_FROM + _STEP, trace="amend:span", **span)
    held = (_hidden if mirror else _readable)(
        way, version=_LONG_FROM + 2 * _STEP, valid_at=_WRITTEN
    )
    top = _hidden(way, version=_LONG_FROM + 3 * _STEP, valid_at=_LATER)
    today = _readable(way, at=_LATER)
    versions = (lowest, correction, held, top, today)
    left = (lowest, correction, today) if mirror else (lowest, correction, held, today)
    answer, _ = await _read_key(clickhouse, versions, (today,), _ASKED, _ASKED)
    without, _ = await _read_key(clickhouse, left, (today,), _ASKED, _ASKED)
    if mirror:
        assert without[:2] == ("value", _LONG_FROM)
    else:
        assert (without[0], without[1], without[5]) == ("no_recorded_assertion", None, ["cut"])
    assert answer == without


async def _plain(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
    """The label scope of a reader of the namespace with nothing to leave out."""
    return LabelScope(targets=targets)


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
    """With three versions walked a key, a read of the newest four of seven readable
    versions answers each, and its statement returns each version under the versions
    asked once: six rows. Fails when the key is read again below its list at each version
    asked, which returns twelve rows for the windows that overlap. Under a scope with
    nothing to leave out, fails too when the statement keeps a key's newest versions and
    not those under each version asked."""
    if not labelled:
        monkeypatch.setattr(label_scope, "_loader", _plain)
    monkeypatch.setattr(past_time.store, "VERSIONS_PER_KEY", 3)
    stamps = [_LONG_FROM + i * _STEP for i in range(7)]
    versions = tuple(_values(NS, "m", SHARED, version=v) for v in stamps)
    asked = [(_KEY_M, v) for v in reversed(stamps[3:])]
    returned: list[tuple[str, int]] = []
    answers = await _read_named(_rows_returned(clickhouse, returned), versions, asked)
    assert answers == [("value", v) for _, v in asked]
    assert _versions_returned(returned) == [6]


@pytest.mark.parametrize("way", HIDDEN)
async def test_hidden_versions_under_several_versions_asked_count_once(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """With three versions walked a key, a read of the newest three of six readable
    versions, with two hidden versions below the third asked, answers as the namespace
    without them, and its statement returns each version once: seven rows with them,
    five without. Fails when the key is read again at each version asked below its list:
    the two windows that hold the hidden versions return them twice, thirteen rows, and
    nine without."""
    monkeypatch.setattr(past_time.store, "VERSIONS_PER_KEY", 3)
    stamps = [_LONG_FROM + i * _STEP * 10 for i in range(6)]
    readable = tuple(_values(NS, "m", SHARED, version=v) for v in stamps)
    hidden = tuple(_hidden(way, version=stamps[2] + i * _STEP) for i in (1, 2))
    asked = [(_KEY_M, v) for v in reversed(stamps[3:])]
    returned: list[tuple[str, int]] = []
    install = _rows_returned(clickhouse, returned)
    without = await _read_named(install, readable, asked)
    assert without == [("value", v) for _, v in asked]
    assert await _read_named(install, readable + hidden, asked) == without
    assert _versions_returned(returned) == [5, 7]


@pytest.mark.parametrize("way", HIDDEN)
async def test_each_version_asked_holds_what_a_read_at_it_alone_holds_where_hidden_ones_fill_it(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """With two versions walked a key and four rows a list, a read of named versions of a
    key with four hidden versions above each of two of its readable ones holds, under
    each version asked, a hidden one too, the versions `versions_at` at that version
    alone reads: at most four rows, ending where hidden ones fill them. Fails when the
    one read limits a key's rows under all its versions asked together, which leaves the
    lower versions asked short, or when a version asked takes more rows from it than a
    list holds."""
    _cap(monkeypatch)
    readable_v = [_LONG_FROM + i * 10 * _STEP for i in range(6)]
    hidden_v = [readable_v[i] + j * _STEP for i in (1, 3) for j in range(1, 5)]
    rows = (
        *(_readable(way, version=v) for v in readable_v),
        *(_hidden(way, version=v) for v in hidden_v),
    )
    clickhouse(_setup(*rows))
    asked = [(_KEY_M, v) for v in (readable_v[5], readable_v[4], readable_v[2], hidden_v[-1])]
    store = past_time.store
    with request_work.http_owner({}):
        named = await store.versions_naming(ORG, NS, asked, whole=asked, scope=WHOLE_NAMESPACE)
        alone = {
            target: (await store.versions_at(ORG, NS, [_KEY_M], target[1], scope=WHOLE_NAMESPACE))[
                _KEY_M
            ]
            for target in asked
        }
    assert {t: [r.version for r in named[t]] for t in asked} == {
        t: [r.version for r in alone[t]] for t in asked
    }
    assert [len(named[t]) for t in asked] == [2, 4, 4, 4]


# Every column of a version that comes of its content, and a value for each.
_CONTENT = (
    "value_json, entities, concepts, files, evidence, grounding, rejection_reason,"
    " lock_reason, expire_reason, content_sha256, verified_sha256, capture_sha256"
)
_CONTENT_VALUES = (
    "'{\"said\": \"v\"}', ['Ada'], ['ledger'], ['notes.md'], 'quoted', 'cited', 'refused',"
    " 'held', 'lapsed', 'c0ffee', 'beef', 'cafe'"
)


@pytest.mark.parametrize("way", HIDDEN)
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


@pytest.mark.parametrize("way", HIDDEN)
async def test_each_version_asked_holds_what_a_read_at_it_alone_holds(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """With two versions walked a key, a read of named versions of a key whose readable
    versions have hidden ones between and above them, beside readable ones under its
    other name, holds, under each version asked, a hidden one too, the versions
    `versions_at` at that version alone reads, newest first. Fails when a version asked
    takes its list from the one read by counting the hidden versions, or the other name's,
    toward the versions walked, or stops at the wrong one: a list is short of a readable
    version, or holds one a read at it alone leaves out."""
    monkeypatch.setattr(past_time.store, "VERSIONS_PER_KEY", 2)
    readable_v = [_LONG_FROM + i * 10 * _STEP for i in range(6)]
    hidden_v = [readable_v[1] + _STEP, readable_v[3] + _STEP, readable_v[3] + 2 * _STEP]
    hidden_v.append(readable_v[5] + _STEP)
    rows = (
        *(_readable(way, version=v) for v in readable_v),
        *(_hidden(way, version=v) for v in hidden_v),
        *(_readable(way, across=True, version=readable_v[i] + _STEP) for i in (2, 4)),
    )
    clickhouse(_setup(*rows))
    asked = [(_KEY_M, v) for v in (hidden_v[-1], readable_v[5], readable_v[4], *readable_v[1:3])]
    store = past_time.store
    with request_work.http_owner({}):
        named = await store.versions_naming(ORG, NS, asked, whole=asked, scope=WHOLE_NAMESPACE)
        alone = {
            target: (await store.versions_at(ORG, NS, [_KEY_M], target[1], scope=WHOLE_NAMESPACE))[
                _KEY_M
            ]
            for target in asked
        }
    assert {t: [(r.namespace, r.version) for r in named[t]] for t in asked} == {
        t: [(r.namespace, r.version) for r in alone[t]] for t in asked
    }
    # the hidden versions between the readable ones are among them
    assert (_KEY_M, readable_v[4]) in named
    assert hidden_v[1] in [r.version for r in named[(_KEY_M, readable_v[4])]]


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_search_judges_a_consolidations_version_below_a_names_newest_by_what_it_reads(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """With three versions walked a key, the guards of a search (`past_time.read_ranked`)
    over a candidate whose newest version the reader reads and decides, above three
    hidden versions, a version a consolidation wrote and a readable version below it,
    keep the key where the consolidation's version is hidden, as where it was never
    written, and turn it down where the reader reads it. The set a search ranks, which
    `_searched` does not run, leaves such a key out for the hidden version too. Fails
    when the guards test every version read for a consolidation's: the hidden one, below
    the key's three newest, then turns the key down, which the guards keep for a reader
    of the hidden versions, whose read stops above it."""
    monkeypatch.setattr(past_time.store, "VERSIONS_PER_KEY", 3)
    below, consolidated = _LONG_FROM, _LONG_FROM + _STEP
    above = [_LONG_FROM + (2 + i) * _STEP for i in range(3)]
    newest = _LONG_FROM + 5 * _STEP
    rows = (
        _readable(way, version=below),
        *(_hidden(way, version=v) for v in above),
        _readable(way, version=newest),
    )
    worlds = {
        "hidden": _hidden(way, version=consolidated, tags=("consolidated",)),
        "readable": _readable(way, version=consolidated, tags=("consolidated",)),
        "none": None,
    }
    hits = {}
    for world, version in worlds.items():
        ch = clickhouse(_setup(*rows, *((version,) if version else ())))
        hits[world], _ = await _searched(ch, False)
    assert hits == {"hidden": ["m"], "readable": [], "none": ["m"]}


# ------------------------------------------------------- what a walk's hidden rows decide

# A world time between the first write of a key's readable version and the hidden
# versions above it, and a time before that first write.
_HALF_DAY = datetime(2026, 1, 1, 12, tzinfo=UTC)
_EARLIER = datetime(2025, 12, 31, tzinfo=UTC)


def _passed_over(way: str, shape: str) -> str:
    """A hidden version of `m` the rule passes over about `_HALF_DAY`, above the readable
    version written at `_WRITTEN` that decides there under the same name, by the part of
    its stop test `shape` names: a start taken from its text's anchor (`anchored_after`)
    or from its first write (`first_written_after`) after the world time; a bounded
    correction whose span the world time is outside (`correction_elsewhere`); a start
    after the world time with an expiry before the record time, which the rule tests on
    the head alone (`expired_under_the_head`); and a delete below the version that decides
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
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_version_the_rule_passes_over_changes_no_answer(
    clickhouse: Any, way: str, shape: str
) -> None:
    """About a world time, a read by key whose walk under a name reads a hidden version
    that decides nothing there (`_passed_over`), between a readable version that decides
    and today's head, which starts after the world time, answers every field and sends
    the statements the request counts, with their parameters, as the namespace without
    the hidden version: with the readable version. Fails when the rule takes a stand-in
    start, a correction's span, an expiry or a delete of a hidden version that the walk
    passes over as one that decides, or lets it move the start or the date of a readable
    version."""
    readable = _readable(way)
    today = _readable(way, at=_LATER, valid_at=_LATER)
    hidden = _passed_over(way, shape)
    at = _LATER + timedelta(hours=2)
    with_hidden = await _read_key(clickhouse, (readable, hidden, today), (today,), at, _HALF_DAY)
    without = await _read_key(clickhouse, (readable, today), (today,), at, _HALF_DAY)
    assert without[0][:2] == ("value", record_bound_ns(_WRITTEN))
    assert with_hidden == without


@pytest.mark.parametrize("verdict", ["not_retained", "pending"])
@pytest.mark.parametrize("way", HIDDEN)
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
    with_hidden = await _read_key(clickhouse, (hidden, today), (today,), at, _EARLIER)
    without = await _read_key(clickhouse, (today,), (today,), at, _EARLIER)
    assert without[0][:2] == (verdict, None)
    assert with_hidden == without


# ------------------------------------------------------------- the run receipts' ladder


def _receipts_db(
    versions: tuple[tuple[str, str], ...], heads: tuple[str, ...] | None = None
) -> list[str]:
    """A namespace whose history holds `versions`, each a version as `_values` renders it
    with its content hash, whose heads are `heads`, by default those versions (each
    name's newest of an identity), and whose history of shared copies is empty."""
    rows = ", ".join(f"{row[:-1]}, '{sha}')" for row, sha in versions)
    held = heads if heads is not None else tuple(row for row, _ in versions)
    return [
        ddl("memory"),
        ddl("memory_versions"),
        ddl("namespaces"),
        ddl("org_retention"),
        ddl("shared_versions"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}, content_sha256) VALUES {rows}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(held)}",
    ]


@pytest.fixture
def receipts(clickhouse: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """`receipts(versions, seen)`: what `run.reliance` with `include_content` reads of a
    run whose receipts of the key `m` are `seen`, each a content hash and a version, over
    a namespace whose history holds `versions` (`_receipts_db`): the lowest version
    listed of each key whose ladder is cut, every field of the item's revisions and of
    its `now`, the gaps of the answer's coverage and whether a revision was matched by
    the nearest version; the statements the request counted; and, with `postgres`, the
    Postgres authority's head reads it made, in order, the authority played by the rows of
    `loom.memory` for the past-time store (`_authority`, and today's rows by key,
    `heads_by_keys`), else none."""
    monkeypatch.setattr(run_as_served, "utc_now", lambda: _NOW)

    async def read(
        versions: tuple[tuple[str, str], ...],
        seen: tuple[tuple[str, int], ...],
        *,
        postgres: bool = False,
    ) -> tuple[Any, list[tuple[str, dict[str, Any]]], list[str]]:
        ch = clickhouse(_receipts_db(versions))
        calls: list[str] = []
        if postgres:
            calls = _authority(ch, monkeypatch)

            async def heads_by_keys(keys: Sequence[Any]) -> dict[Any, dict[str, Any]]:
                calls.append("heads_by_keys")
                return {identity_key(r): r for r in await _stored(ch) if identity_key(r) in keys}

            monkeypatch.setattr("server.memory.store.pg_memory.heads_by_keys", heads_by_keys)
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
            (
                floors,
                [revision.model_dump() for revision in content.revisions[item]],
                content.now[item].model_dump(),
                [(gap.kind, gap.reason, gap.count) for gap in coverage.gaps],
                content.nearest,
            ),
            ch.counted(),
            calls,
        )

    return read


# A content hash a readable version and a hidden one above it share.
_SAME = "c" * 64
# The stamps of a microsecond, the precision a version's time is told at (`bound_time`).
_MICROSECOND = 1_000


def _ladder_shape(
    way: str, shape: str
) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...], tuple[tuple[str, int], ...]]:
    """The readable versions of `m`, the hidden ones in `way`, and the receipts of a run,
    for `shape`: a served version below as many hidden versions as the ladder lists of a
    list, under its own name and below a readable head of today (`above`); a served
    version beside one more hidden version of another identity (`another_identity`); a
    served version with a hidden row of its identity at its version under the other name
    (`tied`); a served version below a hidden one under the other name and a readable
    one above that (`between`); a receipt that names a readable version's hash, which a
    hidden version above it shares, under a version the history does not hold
    (`same_hash`); and a receipt of a version below every version held, beside a hidden
    version above the readable one of its identity (`guard`) or of another identity
    (`holder`). But for `above`, the readable versions lie under the name the hidden ones
    are not under, so the name of today's head the reader reads holds no hidden head."""
    served = _LONG_FROM
    seen: tuple[tuple[str, int], ...] = (("", served),)
    ladder = past_time.store.LADDER_VERSIONS
    readable: tuple[tuple[str, str], ...] = ((_readable(way, across=True, version=served), ""),)
    if shape == "above":
        top = served + (ladder + 1) * _STEP
        readable = ((_readable(way, version=served), ""), (_readable(way, version=top), ""))
        hidden = tuple((_hidden(way, version=served + (i + 1) * _STEP), "") for i in range(ladder))
    elif shape == "another_identity":
        hidden = tuple(
            (_hidden(way, version=served + (i + 1) * _STEP, agent="b"), "")
            for i in range(ladder + 1)
        )
    elif shape == "tied":
        hidden = ((_hidden(way, version=served), ""),)
    elif shape == "between":
        readable += ((_readable(way, across=True, version=served + 2 * _MICROSECOND), ""),)
        hidden = ((_hidden(way, version=served + _MICROSECOND), ""),)
    elif shape == "same_hash":
        readable = ((_readable(way, across=True, version=served), _SAME),)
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
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_run_s_receipts_read_as_without_the_hidden_versions_of_their_key(
    receipts: Any, way: str, shape: str
) -> None:
    """`run.reliance` with `include_content` over a key with versions the caller may not
    read answers every field of the item, the floor of each cut ladder, the gaps and the
    statements the request counts, with their parameters, as in the namespace without
    them (`_ladder_shape`): with the served version and no `cut`, its `superseded_at` the
    next readable version's, the readable version that holds the receipt's hash, and the
    key's version of today for a receipt the history holds no version of. Fails when the
    ladder counts hidden versions toward the versions it lists of a list: the served
    version is left out and named below the floor, so it answers `none` with a `cut` gap
    and a read of the shared copies. Fails too when a hidden version gives its hash to
    the receipt, takes the place of the readable row of its version, or counts toward the
    identities that hold the key or the newest version its `now` is judged at."""
    readable, hidden, seen = _ladder_shape(way, shape)
    with_hidden = await receipts((*readable, *hidden), seen)
    without = await receipts(readable, seen)
    (floors, revisions, now, gaps, _), _, _ = without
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


# The content hashes of two versions of a shared line.
_FIRST_SHA, _SECOND_SHA = "a" * 64, "b" * 64


@pytest.mark.parametrize("since", ["current", "changed"])
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_receipt_of_a_shared_version_under_a_kept_head_reads_as_without_it(
    receipts: Any, monkeypatch: pytest.MonkeyPatch, postgres: bool, since: str
) -> None:
    """A receipt of a version of the shared line in the shadow, over which another person's
    kept version is stored as the row key's head, answers every field of the item, the
    floor and the gaps as in the namespace without the kept version, by the same
    statements and the same Postgres reads, under either authority: the served version,
    matched by its hash, and today's head of the line, with its text where the line
    changed since (`changed`: a newer shared version with another hash lies between the
    served version and the kept one). The ladder leaves the kept version out, the read of
    the served version takes the row key's head from the history below it, whether
    ClickHouse's stored heads or the Postgres authority's hold the kept version, the
    item's `now` is judged at that head, and its text is that head's row in the history.
    Fails when the read of the versions reads the kept head under the whole condition
    alone: the row key has no head, so the served version is not read; and, where the
    line changed, when today's text is read from the stored row, which is the kept
    version, so `now` has no value."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(_KEPT_READER, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    served = _LONG_FROM
    top = served + (_STEP if since == "changed" else 0)
    line = [(_values(SHADOW, "m", _LINE_SET, version=served), _FIRST_SHA)]
    if since == "changed":
        line.append((_values(SHADOW, "m", _LINE_SET, version=top), _SECOND_SHA))
    kept = (_values(SHADOW, "m", THEIRS, version=top + _STEP, at=_BETWEEN), "")
    seen = ((_FIRST_SHA, served),)
    with_kept, kept_sent, kept_calls = await receipts((*line, kept), seen, postgres=postgres)
    without, never_sent, never_calls = await receipts(tuple(line), seen, postgres=postgres)
    (floors, revisions, now, gaps, nearest) = without
    [revision] = revisions
    assert revision["match"] == "hash"
    assert (revision["served"]["version"], revision["served"]["since"]) == (str(served), since)
    assert floors == {} and not gaps and not nearest
    assert (now["found"], now["version"]) == (True, str(top))
    assert now["value"] == ("v" if since == "changed" else None)
    assert with_kept == without
    # The authority's kept heads are bound as values, so only the text is alike there.
    assert [sql for sql, _ in kept_sent] == [sql for sql, _ in never_sent]
    if postgres:
        reads = ["heads_with_undelivered", "key_heads_by_name", "head_versions_at_keys"]
        assert kept_calls == never_calls == reads
    else:
        assert kept_sent == never_sent and kept_calls == never_calls == []


@pytest.mark.parametrize("shape", ["another_identity", "between", "named"])
@pytest.mark.parametrize("way", HIDDEN)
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
    readable = ((_readable(way, across=True, version=served), ""),)
    if shape == "another_identity":
        hidden = ((_hidden(way, version=served - _STEP, agent="b"), ""),)
        seen = (("", served + _STEP),)
    else:
        hidden = ((_hidden(way, version=served + _STEP), ""),)
        seen = (("", served + (2 if shape == "between" else 1) * _STEP),)
    (floors, revisions, now, gaps, nearest), _, _ = await receipts((*readable, *hidden), seen)
    (_, revisions_without, now_without, _, _), _, _ = await receipts(readable, seen)
    [revision], [without] = revisions, revisions_without
    assert without["match"] == "nearest_version"
    assert without["served"]["version"] == str(served)
    assert revision["match"] == "none" and revision["served"] is None and not nearest
    assert now == now_without
    assert (now["found"], now["version"]) == (True, str(served))
    assert floors == {} and ("memory", "cut", None) not in gaps


async def _ladder(
    clickhouse: Any, versions: tuple[tuple[str, str], ...], keys: list[str]
) -> tuple[dict[str, list[tuple[int, str, bool]]], dict[str, int], Any]:
    """The ladder of `keys` over a namespace whose history holds `versions`: the versions
    of each key it lists, each with its hash and whether the reader may read it, the floor
    of each key whose list is cut, and the client."""
    ch = clickhouse(_receipts_db(versions))
    with request_work.http_owner({}):
        listed, floors = await past_time.version_ladder(ORG, NS, keys)
    out = {key: [(v.version, v.sha256, v.readable) for v in rows] for key, rows in listed.items()}
    return out, floors, ch


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_ladder_lists_a_name_down_to_its_last_readable_version(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """With two versions a ladder lists of a list, a key of three readable versions
    under one name and a hidden version above each of the two lowest, all of one content,
    lists the two newest readable versions with their hash and the hidden version
    between them with none, and names the second as the floor of its cut list. Fails
    when the ladder counts a hidden version toward the versions it lists, when it lists a
    hidden version below the last readable one it lists, which the floor already says may
    be left out, or when it gives a hidden version its hash."""
    monkeypatch.setattr(past_time.store, "LADDER_VERSIONS", 2)
    r1, r2, r3 = (_LONG_FROM + i * 10 * _STEP for i in range(3))
    versions = (
        (_readable(way, version=r1), _SAME),
        (_hidden(way, version=r1 + _STEP), _SAME),
        (_readable(way, version=r2), _SAME),
        (_hidden(way, version=r2 + _STEP), _SAME),
        (_readable(way, version=r3), _SAME),
    )
    listed, floors, _ = await _ladder(clickhouse, versions, ["m"])
    assert listed["m"] == [(r3, _SAME, True), (r2 + _STEP, "", False), (r2, _SAME, True)]
    assert floors == {"m": r2}


async def test_a_ladder_list_that_reaches_its_rows_is_cut_at_its_lowest_row(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two versions a ladder lists of a list and three rows a list, a key whose
    readable head stands above three hidden versions and one readable version lists the
    head and the two hidden versions below it, and names the lowest of them as the floor
    of its cut list: a version below it may be one the list left out. With rows enough
    it lists every version and cuts nothing. Fails when a list returns its hidden
    versions without bound, or reaches the bound uncut."""
    monkeypatch.setattr(past_time.store, "LADDER_VERSIONS", 2)
    low, top = _LONG_FROM, _LONG_FROM + 4 * _STEP
    hidden = [_LONG_FROM + i * _STEP for i in (3, 2, 1)]
    versions = (
        (_readable("under-a-removal", version=top), ""),
        *((_hidden("under-a-removal", version=v), "") for v in hidden),
        (_readable("under-a-removal", version=low), ""),
    )
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 3)
    listed, floors, _ = await _ladder(clickhouse, versions, ["m"])
    assert [v for v, _, _ in listed["m"]] == [top, *hidden[:2]]
    assert floors == {"m": hidden[1]}
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 6)
    listed, floors, _ = await _ladder(clickhouse, versions, ["m"])
    assert [v for v, _, _ in listed["m"]] == [top, *hidden, low]
    assert floors == {}


async def test_a_run_s_receipt_below_a_list_its_rows_cut_answers_none(
    receipts: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two versions a ladder lists of a list and three rows a list, a run served the
    readable version below three hidden versions and a readable head of today reads the
    list as cut at its third row: `run.reliance` lists a `cut` gap under memory, names
    that row as the key's floor and answers the receipt of the version below it `match:
    "none"`, as below any cut list, with the key's head of today as its `now`. With rows
    enough it serves the version, with no gap. Fails when a list its rows stopped reads
    as whole, so a receipt is matched on a list that may leave versions out."""
    monkeypatch.setattr(past_time.store, "LADDER_VERSIONS", 2)
    low, top = _LONG_FROM, _LONG_FROM + 4 * _STEP
    hidden = [_LONG_FROM + i * _STEP for i in (3, 2, 1)]
    versions = (
        (_readable("under-a-removal", version=top), ""),
        *((_hidden("under-a-removal", version=v), "") for v in hidden),
        (_readable("under-a-removal", version=low), ""),
    )
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 3)
    (floors, [revision], now, gaps, _), _, _ = await receipts(versions, (("", low),))
    assert floors == {"m": hidden[1]} and ("memory", "cut", None) in gaps
    assert revision["match"] == "none" and revision["served"] is None
    assert (now["found"], now["version"]) == (True, str(top))
    monkeypatch.setattr(past_time.store, "LADDER_ROWS_MAX", 6)
    (floors, [revision], now, gaps, _), _, _ = await receipts(versions, (("", low),))
    assert floors == {} and ("memory", "cut", None) not in gaps
    assert revision["match"] == "version" and revision["served"]["version"] == str(low)


async def test_a_ladder_with_nothing_to_leave_out_sends_the_plain_statement(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a scope with nothing to leave out every version is one the request may
    read: the ladder sends the plain statement, with no window and no row bound beyond
    its versions a list, and lists each version as readable with its hash. Fails when it
    counts with the window there."""

    async def plain(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", plain)
    stamps = [_LONG_FROM + i * _STEP for i in range(3)]
    versions = tuple((_values(NS, "m", SHARED, version=v), _SAME) for v in stamps)
    listed, floors, ch = await _ladder(clickhouse, versions, ["m"])
    assert listed["m"] == [(v, _SAME, True) for v in reversed(stamps)] and floors == {}
    [(sql, params, _)] = [sent for sent in ch.sent if "content_sha256" in sent[0]]
    assert "OVER" not in sql and "list_rows" not in params
