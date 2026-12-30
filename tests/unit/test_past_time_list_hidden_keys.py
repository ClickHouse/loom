"""`memory.list` at a past time beside a key the reader's label scope leaves out at the
time asked.

The statement that names a page's keys (`store.scope_reduction`) judges each key by the
request's label condition on its versions at the bound: about the record alone on its
head then, about a world time on every version counted then. A key the reader may not
read there is never named, walked or checked, so the statements the request counts,
their parameters and the answer are those of a namespace without that key."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch as ch_module
from server.core import label_scope, pg, request_work
from server.core.diagnostics import codes_only
from server.core.label_scope import LabelScope
from server.core.past_time import record_bound_ns
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import past_time, past_time_list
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

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version,"
    " label_set_id, input_namespaces, reach_removed, created_at, updated_at, memory_id"
)


def _values(
    namespace: str,
    key: str,
    label: tuple[int, tuple[str, ...]],
    removed: tuple[str, ...] = (),
    *,
    at: datetime = _WRITTEN,
) -> str:
    """A version of `key` in `namespace` recorded at `at`, of a life first written at
    `_WRITTEN`, under an id of its key's own."""
    set_id, entries = label
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{key}', 'semantic', 'v',"
        f" {record_bound_ns(at)}, {set_id}, {list(entries)}, {list(removed)},"
        f" '{_WRITTEN:%Y-%m-%d %H:%M:%S}', '{at:%Y-%m-%d %H:%M:%S}',"
        f" '{uuid.uuid5(uuid.NAMESPACE_URL, key)}')"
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


def _hidden(way: str, *, at: datetime = _WRITTEN) -> str:
    """A version of the key `m`, between the readable keys in key order, recorded at `at`,
    hidden from the reader in `way`."""
    if way == "kept-for-another":
        return _values(SHADOW, "m", _THEIRS, at=at)
    return _values(NS, "m", _SHARED, (REMOVAL,), at=at)


def _hidden_then(way: str) -> tuple[str, ...]:
    """The key `m` with a version the reader reads, a hidden one above it, which is the
    key's head at the time asked, and one the reader reads after that time, today's
    head."""
    return (
        _values(NS, "m", _SHARED),
        _hidden(way, at=_BETWEEN),
        _values(NS, "m", _SHARED, at=_LATER),
    )


def _setup(*versions: str) -> list[str]:
    """The history holding `versions`, each its key's head too."""
    rows = ", ".join(versions)
    return [
        ddl("memory"),
        ddl("memory_versions"),
        ddl("namespaces"),
        ddl("org_retention"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {rows}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {rows}",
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
    label scope, with no erasure unfinished, no deletion to probe and every head held by
    the history, on a clock that stands still: `world(setup)` installs a client over a
    database `setup` makes."""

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
    # Each page binds the second it started at, for the erasure fence.
    monkeypatch.setattr(past_time.time, "time", ManualClock(t=_ASKED.timestamp() + 86_400).time)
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


async def _runs(
    world: Any, held: tuple[str, ...], *, world_time: bool, limit: int
) -> tuple[Any, Any]:
    """Every page of the list and the statements the request counted, over a namespace
    that holds the readable keys and `held`, and over one that holds the readable keys
    alone."""
    runs = []
    for setup in (_setup(*_READABLE, *held), _setup(*_READABLE)):
        ch = world(setup)
        with request_work.http_owner({}):
            pages = await _pages(world_time, limit)
        runs.append((pages, ch.counted()))
    (pages, counted), without = runs
    listed = [entry["memory_key"] for page, _ in pages for entry in page["entries"]]
    assert listed == ["a", "z"]
    return (pages, counted), without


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
@pytest.mark.parametrize("hidden", _HIDDEN)
async def test_a_list_at_a_record_time_whose_head_then_is_hidden_counts_as_without_the_key(
    world: Any, hidden: str, limit: int
) -> None:
    """A key whose head at the time asked is a version the reader may not read, above
    one it reads and below today's head, which it reads too, is not listed at that time
    about the record alone, and the page answers and counts as one over a namespace
    without the key: the version that decides is the head then, which hides the key, so
    the statement that names the keys judges that version and leaves the key out. Fails
    when it names a key for any version it admits at the time asked."""
    (pages, counted), without = await _runs(
        world, _hidden_then(hidden), world_time=False, limit=limit
    )
    assert (pages, counted) == without
