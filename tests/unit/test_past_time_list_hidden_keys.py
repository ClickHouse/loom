"""`memory.list` at a past time beside a key the reader's label scope leaves out at the
time asked.

The statement that names a page's keys (`store.scope_reduction`) judges each key by the
request's label condition on the version that may decide at the bound: about the record
alone its head then, and about a world time its head too where the head starts by then
and no version is a bounded correction, else any live version above the last delete. A
key whose deciding version the reader may not read is then never named, walked or
checked, so the statements the request counts, their parameters, the answer and its
coverage are those of a namespace without that key. A key whose head starts after the
world time, above a version the reader reads, is still named and listed."""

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
from server.core.label_scope import LabelScope
from server.core.past_time import record_bound_ns
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import past_time, past_time_list
from server.memory.domain.past_time import list_served_statuses
from server.settings import settings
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

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version,"
    " label_set_id, input_namespaces, reach_removed, created_at, updated_at, memory_id,"
    " valid_at, expires_at"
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
    expires_at: datetime | None = None,
) -> str:
    """A version of `key` in `namespace` recorded at `at`, of a life first written at
    `_WRITTEN`, under an id of its key's own, stated to hold from `valid_at` and to
    expire at `expires_at`."""
    set_id, entries = label
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{key}', 'semantic', 'v',"
        f" {record_bound_ns(at)}, {set_id}, {list(entries)}, {list(removed)},"
        f" {_at(_WRITTEN)}, {_at(at)}, '{uuid.uuid5(uuid.NAMESPACE_URL, key)}',"
        f" {_at(valid_at)}, {_at(expires_at)})"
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
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Each read runs on clickhouse-local under the ClickHouse authority and the reader's
    label scope, with no erasure unfinished, no deletion to probe and no head the history
    lacks a row of beside the keys it names, on a clock that stands still at `_NOW`:
    `world(setup)` installs a client over a database `setup` makes."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(READER, targets=targets)

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    async def no_sizes(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        return [], [[] for _ in probes]

    async def none_behind(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(past_time, "_fence", no_erasure)
    monkeypatch.setattr(past_time.store, "ledger_and_sizes", no_sizes)
    monkeypatch.setattr(past_time.store, "heads_behind", none_behind)
    # Each page binds the second it started at, for the erasure fence, and judges the
    # retention window at now.
    monkeypatch.setattr(past_time.time, "time", ManualClock(t=_NOW.timestamp()).time)
    monkeypatch.setattr(past_time, "utc_now", lambda: _NOW)
    made = iter(range(100))

    def install(setup: list[str]) -> _Recorded:
        ch = _Recorded(tmp_path / f"world-{next(made)}", setup)
        monkeypatch.setattr(past_time, "get_client", lambda: ch)
        monkeypatch.setattr(ch_module, "get_client", lambda: ch)
        return ch

    return install


def _asked(world: bool, **fields: Any) -> MemoryListInput:
    """The list at the record time asked, and about the same world time with `world`."""
    times = {"known_as_of": _ASKED} | ({"as_of": _ASKED} if world else {})
    return MemoryListInput(org=ORG, namespace=NS, agent="a", **times, **fields)


async def _pages(world: bool, limit: int) -> list[tuple[Any, Any]]:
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
    world: Any, setup: list[str], *, world_time: bool, limit: int
) -> tuple[list[tuple[Any, Any]], list[tuple[str, dict[str, Any]]]]:
    """Every page of the list over a namespace `setup` makes, and the statements the
    request counted."""
    ch = world(setup)
    with request_work.http_owner({}):
        pages = await _pages(world_time, limit)
    return pages, ch.counted()


async def _runs(
    world: Any,
    held: tuple[str, ...],
    *,
    world_time: bool,
    limit: int,
    heads: tuple[str, ...] | None = None,
) -> tuple[Any, Any]:
    """Every page of the list and the statements the request counted, over a namespace
    whose history holds the readable keys and `held`, and whose heads are those versions
    or the readable keys and `heads`, and over one that holds the readable keys alone.
    Both list the readable keys alone."""
    with_heads = None if heads is None else (*_READABLE, *heads)
    runs = [
        await _list(
            world, _setup(*_READABLE, *held, heads=with_heads), world_time=world_time, limit=limit
        ),
        await _list(world, _setup(*_READABLE), world_time=world_time, limit=limit),
    ]
    for pages, _ in runs:
        assert _listed(pages) == ["a", "z"]
    return runs[0], runs[1]


@pytest.mark.parametrize("limit", [1, 10])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("hidden", _HIDDEN)
async def test_a_list_beside_a_hidden_only_key_answers_and_counts_as_without_it(
    world: Any, hidden: str, world_time: bool, limit: int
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
        world, (_hidden(hidden),), world_time=world_time, limit=limit
    )
    assert pages == pages_without
    assert len(counted) == len(counted_without)
    assert counted == counted_without


@pytest.mark.parametrize("limit", [1, 10])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("hidden", _HIDDEN)
async def test_a_list_at_a_time_whose_head_then_is_hidden_counts_as_without_the_key(
    world: Any, hidden: str, world_time: bool, limit: int
) -> None:
    """A key whose head at the time asked is a version the reader may not read, above
    one it reads and below today's head, which it reads too, is not listed at that time,
    about the record alone or about a world time the head starts by, and the page answers
    and counts as one over a namespace without the key: the version that decides is the
    head then, which hides the key, so the statement that names the keys judges that
    version and leaves the key out. Fails when it names a key for any version it admits
    at the time asked."""
    with_key, without = await _runs(world, _hidden_then(hidden), world_time=world_time, limit=limit)
    assert with_key == without


@pytest.mark.parametrize("hidden", _HIDDEN)
async def test_a_key_whose_hidden_head_starts_after_the_world_time_is_listed(
    world: Any, hidden: str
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
    pages, _ = await _list(world, _setup(*_READABLE, *held), world_time=True, limit=10)
    assert _listed(pages) == ["a", "m", "z"]
    entry = pages[0][0]["entries"][1]
    assert (entry["memory_key"], entry["version"]) == ("m", record_bound_ns(_WRITTEN))


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("verdict", ["pending", "not_retained"])
async def test_a_key_hidden_at_the_bound_adds_no_gap_whatever_its_head_answers(
    world: Any, monkeypatch: pytest.MonkeyPatch, verdict: str, world_time: bool
) -> None:
    """A key whose one version at the time asked is hidden, and whose head today the
    reader reads, adds nothing to the page's coverage, whatever that head answers: one the
    history has not caught up with (`pending`), or one past its expiry under a retention
    window (`not_retained`). The page answers and counts as one over a namespace without
    the key. Fails when the statement that names the keys names it: the head check
    answers before the label check, so the key adds a `pending` or `retention_window` gap
    and the page reads its bounds and head."""
    hidden = _hidden("under-a-removal")
    if verdict == "pending":
        # Today's head, which the history holds no row of.
        heads = (hidden, _values(NS, "m", _SHARED, at=_LATER))
        held: tuple[str, ...] = (hidden,)
    else:
        monkeypatch.setattr(settings, "retention_memory_days", 3650)
        expired = _values(NS, "m", _SHARED, at=_LATER, expires_at=_LATER + timedelta(days=1))
        heads, held = (expired,), (hidden, expired)
    (pages, counted), without = await _runs(
        world, held, world_time=world_time, limit=10, heads=heads
    )
    # A window in force reports that keys may have left, with no count; none counts a key.
    gaps = [gap for page, _ in pages for gap in page["coverage"]["gaps"]]
    assert not [g for g in gaps if g["reason"] in ("pending", "retention_window") and g["count"]]
    assert (pages, counted) == without


# The rows that share a key's head version, one in the namespace and one in the shadow:
# whether each is one the reader reads.
_PAIRS = [(True, False), (False, True), (False, False)]


@pytest.mark.parametrize("dated_after", [False, True])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize(("in_namespace", "in_shadow"), _PAIRS)
async def test_a_key_is_named_when_a_row_of_its_head_version_is_readable(
    world: Any,
    in_namespace: bool,
    in_shadow: bool,
    world_time: bool,
    dated_after: bool,
) -> None:
    """`store.keys_at` names a key whose head version at the bound has two rows, one in
    the namespace and one in the shadow, when the reader reads either of them, and does
    not name it when it reads neither: about the record alone, and about a world time
    the head starts by or, stated to hold from after it, does not. Fails when the
    statement judges one row of the head version, chosen by its state, alone: a key whose
    other row the reader reads is left out, though the read may serve that row."""
    starts = {"valid_at": _LATER} if dated_after else {}
    ns_row = (
        _values(NS, "m", _SHARED, **starts)
        if in_namespace
        else _values(NS, "m", _SHARED, (REMOVAL,), **starts)
    )
    shadow_row = _values(SHADOW, "m", _MINE if in_shadow else _THEIRS, **starts)
    ch = world(_setup(ns_row, shadow_row))
    query = past_time.store.ScopeQuery(
        ORG,
        NS,
        "*",
        "*",
        "*",
        head=None if world_time else past_time.store.HeadFilters(list_served_statuses()),
        world=_ASKED if world_time else None,
    )
    named = await past_time.store.keys_at(
        query,
        record_bound_ns(_ASKED),
        scope=WHOLE_NAMESPACE,
        after=None,
        limit=10,
        since_s=int(_NOW.timestamp()),
        margin_s=60,
        ch=ch,
    )
    assert [r.key[3] for r in named] == (["m"] if in_namespace or in_shadow else [])
