"""The content directory (server/core/content_directory.py) and its shards' `placement` rows
(server/core/content_placement.py), without stores: the cache's fence, the shard choice and
the registry's refusals, the ids and writer buckets, the reader's rule on a `placement` row,
a move's or a restore's target check, the name a restore's refusal and a cutover's mismatch
give a namespace, the routing to a warehouse's writer and search services, and the censuses
that keep the directory's tables classified and written by one module and pin the role each
caller of a shard resolves.
tests/integration/test_content_directory_pg.py runs the same rules on Postgres and
ClickHouse."""

from __future__ import annotations

import ast
import contextlib
import random
import re
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import (
    ch,
    ch_errors,
    content_directory,
    content_load,
    content_placement,
    grant_cache,
    naming,
    pg,
    pg_generations,
)
from server.core.cell import ORG_MAX_BYTES
from server.core.content_directory import (
    KIND,
    Entry,
    NamespaceNotPlaced,
    Shard,
    ShardRange,
    ShardRefused,
    Warehouse,
)
from server.core.content_placement import Placed
from server.core.errors import BackendUnavailableError
from server.core.schema import content_migrate
from server.erasure.store import org_scope
from server.erasure.store.steps_pg import PG_NO_MEMORY_CONTENT
from server.knowledge.app import content_cutover
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain.content_seal import DIRECT
from server.knowledge.store import content_cutover as cutover_store
from server.knowledge.store import document_text, source_keys
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
TABLES = (
    "loom.content_namespaces",
    "loom.content_orgs",
    "loom.content_shards",
    "loom.content_warehouses",
)


def _entry(org: str = "acme", namespace: str = "team", **kw: Any) -> Entry:
    values: dict[str, Any] = {
        "org_id": 7,
        "ns_id": 11,
        "shards": content_directory.one_entry(1, 1),
        "state": "active",
        "generation": 1,
        "writer_buckets": 1,
        **kw,
    }
    return Entry(org, namespace, **values)


# -- the cache -----------------------------------------------------------------------------


class _Directory:
    """The directory's rows and cache generations, read as `_READ_ORG` and the poll read
    them, counting the reads per org and the names each read asked for."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.generations: dict[str, int] = {}
        self.reads: list[str] = []
        self.asked: list[list[str]] = []
        self.poll_fails = False
        # Names with a registry or mirror row.
        self.created: set[tuple[str, str]] = set()

    def place(self, org: str, namespace: str, generation: int = 1) -> None:
        self.rows[(org, namespace)] = {
            "namespace": namespace,
            "ns_id": len(self.rows) + 1,
            "shard": [{"first": 0, "last": 0, "shard": 1}],
            "target": [],
            "state": "active",
            "generation": generation,
            "writer_buckets": 1,
            "models": ["prefix:1024:m"],
            "retired": [],
        }

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert sql == content_directory._READ_ORG
        org, names, kind, mirrors = args
        assert kind == KIND
        assert mirrors == [n for n in names if naming.is_mirror_name(n)]
        self.reads.append(org)
        self.asked.append(list(names))
        head = {"g": self.generations.get(org, 0), "org_id": 7}
        found = []
        for name in names:
            row = self.rows.get((org, name))
            if row is None:
                row = {"ns_id": None, "created": (org, name) in self.created}
            found.append({**head, **row, "namespace": name})
        return found

    async def current(self, kind: str, org: str = "") -> int:
        assert kind == KIND
        if self.poll_fails:
            raise OSError("postgres is gone")
        return self.generations.get(org, 0)


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Directory]:
    found = _Directory()
    monkeypatch.setattr(pg, "fetch", found.fetch)
    monkeypatch.setattr(pg_generations, "current", found.current)
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 5.0)
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 10.0)
    grant_cache.clear()
    content_directory.clear()
    yield found
    grant_cache.clear()
    content_directory.clear()


def _age(org: str, seconds: float) -> None:
    """Make what this process read of `org` last found current `seconds` ago."""
    entry = content_directory._orgs.get(org)
    assert entry is not None
    entry.checked_at = time.monotonic() - seconds


async def test_past_the_stale_bound_with_no_notice_and_no_poll_the_directory_is_read(
    directory: _Directory,
) -> None:
    directory.place("acme", "team")
    await content_directory.resolve("acme", ["team"])
    await content_directory.resolve("acme", ["team"])
    assert directory.reads == ["acme"]
    # No listener, and the poll fails: within the stale bound the entry still serves...
    directory.poll_fails = True
    _age("acme", 8)
    await content_directory.resolve("acme", ["team"])
    assert directory.reads == ["acme"]
    # ...and past it, every request reads the directory.
    _age("acme", 11)
    await content_directory.resolve("acme", ["team"])
    _age("acme", 11)
    await content_directory.resolve("acme", ["team"])
    assert directory.reads == ["acme"] * 3


async def test_a_notice_for_one_org_drops_only_that_orgs_entries(directory: _Directory) -> None:
    directory.place("acme", "team")
    directory.place("globex", "team")
    grant_cache.heard()  # the listen session answered: notices are heard
    await content_directory.resolve("acme", ["team"])
    await content_directory.resolve("globex", ["team"])
    directory.generations["acme"] = 1
    grant_cache.generation_heard("acme", KIND, 1)
    await content_directory.resolve("acme", ["team"])
    await content_directory.resolve("globex", ["team"])
    assert directory.reads == ["acme", "globex", "acme"]


async def test_a_process_with_no_listener_drops_an_org_at_the_poll_that_finds_it_raised(
    directory: _Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 0.0)
    directory.place("acme", "team")
    directory.place("globex", "team")
    await content_directory.resolve("acme", ["team"])
    await content_directory.resolve("globex", ["team"])
    await content_directory.resolve("acme", ["team"])  # polled: unchanged
    assert directory.reads == ["acme", "globex"]
    directory.generations["acme"] = 1
    await content_directory.resolve("acme", ["team"])
    await content_directory.resolve("globex", ["team"])
    assert directory.reads == ["acme", "globex", "acme"]


async def test_a_moved_answer_drops_the_org_and_the_next_read_goes_to_postgres(
    directory: _Directory,
) -> None:
    directory.place("acme", "team")
    await content_directory.resolve("acme", ["team"])
    content_directory.forget("acme")
    await content_directory.resolve("acme", ["team"])
    assert directory.reads == ["acme", "acme"]


async def test_a_name_missing_from_the_cache_reads_every_name_and_keeps_the_others(
    directory: _Directory,
) -> None:
    directory.place("acme", "x")
    directory.place("acme", "z")
    await content_directory.resolve("acme", ["x", "z"])
    # y is created without moving the org's generation: the read of it keeps x and z.
    directory.place("acme", "y")
    found = await content_directory.resolve("acme", ["x", "y"])
    assert sorted(found.placed) == ["x", "y"]
    await content_directory.resolve("acme", ["x", "y", "z"])
    assert directory.asked == [["x", "z"], ["x", "y"]]


async def test_a_cached_name_whose_generation_moved_unheard_is_read_with_the_missing_one(
    directory: _Directory,
) -> None:
    """The cached entry still current by its fence, x changed by a move of the org's
    generation this process has not heard of, and y created: the read of y replaces x's row
    too, and neither name is answered as unplaced."""
    directory.place("acme", "x")
    await content_directory.resolve("acme", ["x"])
    directory.generations["acme"] = 1
    directory.rows[("acme", "x")]["state"] = "restoring"
    directory.place("acme", "y")
    directory.created |= {("acme", "x"), ("acme", "y")}
    found = await content_directory.resolve("acme", ["x", "y"])
    assert (list(found.placed), found.left_out) == (["y"], ("x",))
    assert directory.asked == [["x"], ["x", "y"]]


async def test_a_lost_notice_is_bounded_by_the_stale_bound_in_a_listening_process(
    directory: _Directory,
) -> None:
    directory.place("acme", "team")
    grant_cache.heard()  # the listen session answered: notices are heard
    await content_directory.resolve("acme", ["team"])
    # The namespace set restoring and its generation raised, the notice lost.
    directory.generations["acme"] = 1
    directory.rows[("acme", "team")]["state"] = "restoring"
    _age("acme", 8)
    grant_cache.heard()
    assert list((await content_directory.resolve("acme", ["team"])).placed) == ["team"]
    # Past the stale bound the process reads the generation itself, and the row again.
    _age("acme", 11)
    grant_cache.heard()
    found = await content_directory.resolve("acme", ["team"])
    assert (dict(found.placed), found.left_out) == ({}, ("team",))
    assert directory.reads == ["acme", "acme"]


async def test_a_name_with_no_row_is_read_each_time_so_its_creation_is_seen_at_once(
    directory: _Directory,
) -> None:
    assert dict((await content_directory.resolve("acme", ["new"])).placed) == {}
    directory.place("acme", "new")
    assert list((await content_directory.resolve("acme", ["new"])).placed) == ["new"]
    assert directory.reads == ["acme", "acme"]


async def test_resolution_reads_only_the_tokens_org(directory: _Directory) -> None:
    directory.place("globex", "team")
    found = await content_directory.resolve("acme", ["team"])
    assert dict(found.placed) == {}  # globex's namespace of the same name is not acme's


async def test_a_never_created_name_answers_empty_and_a_created_one_with_no_row_raises(
    directory: _Directory,
) -> None:
    # A name of a mirror's form is the one the read looks a mirror row up for.
    mirror = naming.new_mirror_name()
    found = await content_directory.resolve("acme", ["never", mirror])
    assert (dict(found.placed), found.left_out, found.coverage()) == ({}, (), None)
    assert directory.asked[-1] == sorted(["never", mirror])
    directory.created.add(("acme", "never"))
    with pytest.raises(NamespaceNotPlaced):
        await content_directory.resolve("acme", ["never"])


@pytest.mark.parametrize("state", ["restoring", "dropping"])
async def test_a_restoring_or_dropping_namespace_is_left_out_and_named(
    directory: _Directory, state: str
) -> None:
    directory.place("acme", "team")
    directory.place("acme", "other")
    directory.rows[("acme", "team")]["state"] = state
    found = await content_directory.resolve("acme", ["team", "other"])
    assert list(found.placed) == ["other"]
    coverage = found.coverage()
    assert coverage is not None
    assert (coverage.leg, coverage.state, coverage.reason) == (
        "knowledge",
        "partial",
        "namespace_unavailable",
    )
    assert coverage.namespaces == ["team"]


def test_the_directory_caches_are_named() -> None:
    from server.core.ttl_cache import CACHE_NAMES

    assert {"content.directory", "content.registry"} <= CACHE_NAMES


# -- ids and writer buckets ----------------------------------------------------------------


async def test_a_cell_left_at_number_0_issues_no_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two cells left at the default number would issue the same ids."""
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(settings, "cell_number", 0)
    with pytest.raises(RuntimeError, match="LOOM_CELL_NUMBER"):
        await content_directory._draw(_Conn(), "loom.content_ns_ids", 1)


def test_a_new_row_covers_every_bucket_and_a_key_finds_its_buckets_shard() -> None:
    low, middle, high = bytes(16), bytes([0x80]) + bytes(15), b"\xff" * 16
    one = _entry(shards=content_directory.one_entry(5, 16), writer_buckets=16)
    content_directory.check_ranges(one.shards, 16)
    assert {one.shard_of(k) for k in (low, middle, high)} == {5}
    spread = _entry(shards=(ShardRange(0, 31, 5), ShardRange(32, 63, 6)), writer_buckets=64)
    content_directory.check_ranges(spread.shards, 64)
    assert (spread.shard_of(low), spread.shard_of(middle), spread.shard_of(high)) == (5, 6, 6)
    assert content_directory.doc_bucket(middle, 64) == 32
    assert spread.shard_ids() == (5, 6)


def test_a_documents_bucket_is_the_first_8_bytes_of_its_shard_key() -> None:
    """A document's writer and its readers place it by `doc_bucket` alone."""
    assert content_directory.doc_bucket(bytes(8) + b"\xff" * 8, 64) == 0
    assert content_directory.doc_bucket(bytes(7) + b"\xff" + bytes(8), 2) == 0
    assert content_directory.doc_bucket(bytes([0x40]) + bytes(15), 4) == 1


def test_writer_buckets_take_up_to_16_on_one_shard_and_64_on_each_shard_spread() -> None:
    with pytest.raises(ShardRefused, match="1 to 16"):
        content_directory.check_ranges(content_directory.one_entry(5, 17), 17)
    with pytest.raises(ShardRefused, match="at most 64"):
        content_directory.check_ranges((ShardRange(0, 64, 5), ShardRange(65, 129, 6)), 130)
    # No cap on the total: three shards of 64.
    spread = (ShardRange(0, 63, 5), ShardRange(64, 127, 6), ShardRange(128, 191, 7))
    content_directory.check_ranges(spread, 192)
    content_directory.check_ranges((ShardRange(0, 7, 5), ShardRange(8, 47, 6)), 48)
    with pytest.raises(ShardRefused, match="a multiple of 3"):
        content_directory.check_ranges(
            (ShardRange(0, 9, 5), ShardRange(10, 19, 6), ShardRange(20, 31, 7)), 32
        )
    # A shard holds one contiguous range: two entries on one shard are refused, apart or
    # side by side.
    with pytest.raises(ShardRefused, match="one contiguous range"):
        content_directory.check_ranges((ShardRange(0, 7, 5), ShardRange(8, 15, 5)), 16)
    with pytest.raises(ShardRefused, match="one contiguous range"):
        content_directory.check_ranges(
            (ShardRange(0, 7, 5), ShardRange(8, 15, 6), ShardRange(16, 23, 5)), 24
        )
    with pytest.raises(ShardRefused, match="once, in order"):
        content_directory.check_ranges((ShardRange(0, 3, 5), ShardRange(5, 7, 6)), 8)
    with pytest.raises(ShardRefused, match="every writer bucket"):
        content_directory.check_ranges((ShardRange(0, 3, 5),), 8)


def test_a_bucket_ranges_keys_are_those_its_documents_begin_with() -> None:
    """A split's copies, checks and drop select a range's rows by the first 8 bytes of
    their document keys, so the range's keys are exactly those `doc_bucket` places in it."""
    for n, first, last in ((16, 8, 15), (48, 24, 31), (48, 0, 0), (7, 3, 5), (64, 63, 63)):
        lo, hi = content_directory.bucket_keys(first, last, n)

        def bucket(key8: int, n: int = n) -> int:
            return content_directory.doc_bucket(key8.to_bytes(8, "big") + bytes(8), n)

        assert (bucket(lo), bucket(hi)) == (first, last)
        if first:
            assert bucket(lo - 1) == first - 1
        if last < n - 1:
            assert bucket(hi + 1) == last + 1
    assert content_directory.bucket_keys(0, 15, 16) == (0, (1 << 64) - 1)


def test_a_split_moves_the_start_or_the_end_of_one_shards_range() -> None:
    entry = _entry(shards=content_directory.one_entry(5, 16), writer_buckets=16)
    assert content_directory.moved_ranges(entry, 8, 15, 6) == (
        ShardRange(0, 7, 5),
        ShardRange(8, 15, 6),
    )
    assert content_directory.moved_ranges(entry, 0, 7, 6) == (
        ShardRange(0, 7, 6),
        ShardRange(8, 15, 5),
    )
    assert content_directory.moved_ranges(entry, 0, 15, 6) == (ShardRange(0, 15, 6),)
    with pytest.raises(ShardRefused, match="start or end"):
        content_directory.moved_ranges(entry, 4, 11, 6)
    with pytest.raises(ShardRefused, match="on that shard already"):
        content_directory.moved_ranges(entry, 8, 15, 5)
    spread = _entry(shards=(ShardRange(0, 23, 5), ShardRange(24, 47, 6)), writer_buckets=48)
    assert content_directory.moved_ranges(spread, 32, 47, 7) == (
        ShardRange(0, 23, 5),
        ShardRange(24, 31, 6),
        ShardRange(32, 47, 7),
    )
    with pytest.raises(ShardRefused, match="one shard's entry"):
        content_directory.moved_ranges(spread, 20, 27, 7)
    with pytest.raises(ShardRefused, match="on that shard already"):
        content_directory.moved_ranges(spread, 32, 47, 5)
    # 15 buckets cannot spread over two shards: a bucket count that is not a multiple of the
    # shards is refused.
    odd = _entry(shards=content_directory.one_entry(5, 15), writer_buckets=15)
    with pytest.raises(ShardRefused, match="a multiple of 2"):
        content_directory.moved_ranges(odd, 8, 14, 6)


def test_a_shard_owns_the_keys_of_its_buckets_of_a_spread_namespace() -> None:
    one = _entry(shards=content_directory.one_entry(5, 16), writer_buckets=16)
    spread = _entry(ns_id=12, shards=(ShardRange(0, 7, 5), ShardRange(8, 15, 6)), writer_buckets=16)
    assert one.owned(5) is None
    assert spread.owned(5) == content_directory.bucket_keys(0, 7, 16)
    assert spread.owned(6) == content_directory.bucket_keys(8, 15, 16)
    assert spread.owned(7) is None
    assert content_directory.owned_keys([one, spread], 6) == {12: spread.owned(6)}


def test_neighbouring_entries_on_one_shard_merge() -> None:
    ranges = (ShardRange(0, 7, 5), ShardRange(8, 11, 5), ShardRange(12, 15, 6))
    assert content_directory.merged(ranges) == (ShardRange(0, 11, 5), ShardRange(12, 15, 6))


def test_a_namespaces_writer_leases_name_each_bucket() -> None:
    entry = _entry(org_id=7, ns_id=11, writer_buckets=3)
    assert entry.lease_names() == [
        "content-writer:7:11:0",
        "content-writer:7:11:1",
        "content-writer:7:11:2",
    ]


# -- the shard registry and the shard choice -----------------------------------------------


class _Conn:
    """A transaction's connection over registry rows: the statements `_pick` and
    `register_shard` send. `loads` holds the totals recorded on a shard's row, by shard;
    a shard with none was never metered."""

    def __init__(
        self,
        shards: Sequence[Shard] = (),
        warehouses: Sequence[str] = (),
        loads: Mapping[int, content_load.Load] | None = None,
    ) -> None:
        self.shards = list(shards)
        self.warehouses = set(warehouses)
        self.loads = loads or {}
        self.inserted: list[tuple[Any, ...]] = []
        self.drawn = 0

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "WHERE warehouse = $1" in sql:
            return [vars(s) for s in self.shards if s.warehouse == args[0]]
        assert "kind = 'pooled'" in sql
        return [
            {**vars(s), **_load_row(self.loads.get(s.shard))}
            for s in self.shards
            if s.state == "active" and (s.org == args[0] or s.kind == "pooled")
        ]

    async def fetchrow(self, sql: str, shard: int) -> dict[str, Any] | None:
        return next((vars(s) for s in self.shards if s.shard == shard), None)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "FROM loom.content_warehouses" in sql:
            return args[0] in self.warehouses or None
        if "FROM loom.content_shards WHERE shard = $1" in sql:
            return any(s.shard == args[0] for s in self.shards) or None
        if "nextval('loom.content_shard_ids')" in sql:
            # The cell's number above the sequence's next value.
            self.drawn += 1
            return [(args[0] << content_directory.ID_BITS) | (100 + self.drawn)]
        if "INSERT INTO loom.cache_generations" in sql or "cache_generations" in sql:
            return 1
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self.inserted.append(args)
        return ""


def _shard(shard: int, kind: str = "pooled", org: str = "", warehouse: str = "w1") -> Shard:
    return Shard(shard, kind, org, warehouse, f"db{shard}", "active", 1 << 30)


SHARDS = (
    _shard(1),
    _shard(2),
    _shard(3, "dedicated", "acme", "w2"),
    _shard(4, "dedicated", "globex", "w3"),
)


async def test_a_pass_walks_every_shard_but_one_a_restore_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = {1: "active", 2: content_directory.REPLACED, 3: "closed"}
    shards = {n: Shard(n, "pooled", "", "w1", f"db{n}", s, 1 << 30) for n, s in states.items()}

    async def registry() -> content_directory._Registry:
        return content_directory._Registry(0, 0.0, shards, {})

    monkeypatch.setattr(content_directory, "registry", registry)
    assert await content_directory.serving_shards() == [1, 3]


Load = content_load.Load
HOUR = datetime(2001, 2, 3, 4, tzinfo=UTC)


def _load_row(load: Load | None) -> dict[str, Any]:
    if load is None:
        return {"metered_hour": None, "stored_bytes": 0, "written_bytes": 0, "search_cpu_us": 0}
    return {"metered_hour": load.hour, **{k: v for k, v in vars(load).items() if k != "hour"}}


@pytest.fixture
def no_shard_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shard choice reads Postgres alone: a candidate's ClickHouse is never reached."""

    async def refused(*args: Any) -> Any:
        raise AssertionError("the shard choice reached a content shard")

    monkeypatch.setattr(ch, "content_shard_client", refused)


@pytest.fixture
def seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Placement's draw from a fixed seed, so each count below is the same every run."""
    monkeypatch.setattr(content_load, "_RANDOM", random.Random(0))


async def _picks(conn: _Conn, org: str = "initech", times: int = 400) -> Counter[int]:
    return Counter([(await content_directory._pick(conn, org, None)).shard for _ in range(times)])


@pytest.mark.usefixtures("no_shard_reads", "seeded")
async def test_place_takes_the_orgs_dedicated_shard_first() -> None:
    conn = _Conn(SHARDS)
    assert (await content_directory._pick(conn, "acme", None)).shard == 3
    # Never another org's dedicated shard: an org with none goes to a pooled one, either
    # of the two while none is metered.
    assert set(await _picks(conn)) == {1, 2}
    with pytest.raises(ShardRefused, match="no active content shard"):
        await content_directory._pick(_Conn(), "initech", None)


@pytest.mark.usefixtures("no_shard_reads", "seeded")
async def test_place_reads_the_totals_recorded_on_the_candidates_rows() -> None:
    """Of the pooled shards, or of an org's dedicated shards, the less used takes more of
    the namespaces: by stored bytes, written bytes or search CPU."""
    loads = {1: Load(HOUR, stored_bytes=1 << 29), 2: Load(HOUR, stored_bytes=1 << 28)}
    picks = await _picks(_Conn(SHARDS, loads=loads))
    assert picks[2] > picks[1] > 0
    # Shard 2 holds less, but takes nine tenths of the writes.
    loads[2] = Load(HOUR, stored_bytes=1 << 28, written_bytes=900)
    loads[1] = Load(HOUR, stored_bytes=1 << 29, written_bytes=100)
    picks = await _picks(_Conn(SHARDS, loads=loads))
    assert picks[1] > picks[2] > 0
    # And the search CPU counts as the writes do.
    loads[2] = Load(HOUR, stored_bytes=1 << 28, search_cpu_us=10)
    loads[1] = Load(HOUR, stored_bytes=1 << 28, search_cpu_us=90)
    picks = await _picks(_Conn(SHARDS, loads=loads))
    assert picks[2] > picks[1] > 0
    dedicated = (*SHARDS, _shard(5, "dedicated", "acme", "w2"))
    loads[3] = Load(HOUR, stored_bytes=1 << 29)
    loads[5] = Load(HOUR, stored_bytes=1 << 28)
    picks = await _picks(_Conn(dedicated, loads=loads), "acme")
    assert picks[5] > picks[3] > 0 and set(picks) == {3, 5}


DRAWS = 10_000


def _choose(candidates: Sequence[tuple[int, int, Load | None]], seed: int = 0) -> Counter[int]:
    rng = random.Random(seed)
    return Counter([content_load.by_free_capacity(candidates, rng) for _ in range(DRAWS)])


def _drawn_by_use(candidates: Sequence[tuple[int, int, Load | None]], uses: list[float]) -> None:
    """Each candidate takes its weight's share of the draws, within 0.02, its weight
    1 / (use + 0.1) with `uses` worked out by hand from the candidates' totals."""
    weights = [1 / (u + 0.1) for u in uses]
    picks = _choose(candidates)
    for (shard, _, _), weight in zip(candidates, weights, strict=True):
        assert abs(picks[shard] / DRAWS - weight / sum(weights)) < 0.02, (shard, picks)


def test_each_measure_counts_against_its_fair_share_however_many_candidates() -> None:
    """A shard's use is its largest share of the stored bytes, written bytes and search
    CPU, over its share of the target bytes: ten shards half full and a new one, which
    takes more than its tenth while it carries its share of the writes and less once it
    carries 40% of them; with two, a shard's bytes and writes weigh alike."""
    half = Load(HOUR, stored_bytes=50, written_bytes=6)
    old = [(n, 100, half) for n in range(1, 11)]
    # 50 of 500 stored bytes and 6 of 66 written, over 100 of 1,100 target bytes.
    _drawn_by_use([*old, (11, 100, Load(HOUR, written_bytes=6))], [1.1] * 10 + [1.0])
    _drawn_by_use([*old, (11, 100, Load(HOUR, written_bytes=40))], [1.1] * 10 + [4.4])
    # 50 of 100 is fuller than 60 of 1,000: each one's bytes over its target's share.
    _drawn_by_use([(1, 100, Load(HOUR, 50)), (2, 1000, Load(HOUR, 60))], [5.0, 0.6])
    # Nine tenths of the writes against 60 of the 70 stored bytes: about even.
    busy = Load(HOUR, stored_bytes=10, written_bytes=9)
    _drawn_by_use([(1, 100, busy), (2, 100, Load(HOUR, 60, written_bytes=1))], [1.8, 12 / 7])
    cpu = Load(HOUR, stored_bytes=10, search_cpu_us=9)
    _drawn_by_use([(1, 100, cpu), (2, 100, Load(HOUR, 60, search_cpu_us=1))], [1.8, 12 / 7])


def test_two_shards_whose_use_is_close_split_an_hours_creations() -> None:
    """With two candidates, the same totals all hour: neither takes every namespace, and a
    shard at a tenth of its target that took 96% of the hour's writes takes about as many
    as one at 95% of its target that took 4%."""
    close = [(1, 1000, Load(HOUR, 500, 10)), (2, 1000, Load(HOUR, 499, 10))]
    _drawn_by_use(close, [1000 / 999, 1.0])
    written = Load(HOUR, stored_bytes=10, written_bytes=96)
    stored = Load(HOUR, stored_bytes=95, written_bytes=4)
    _drawn_by_use([(1, 100, written), (2, 100, stored)], [1.92, 2 * 95 / 105])


def test_a_shard_past_its_target_is_passed_over_while_another_has_room() -> None:
    """Shard 1, full, is the less used by its shares, since the others take every write."""
    full = Load(HOUR, stored_bytes=100)
    busy = Load(HOUR, stored_bytes=90, written_bytes=99)
    assert set(_choose([(1, 100, full), (2, 100, busy), (3, 100, busy)])) == {2, 3}
    # With none under its target, all are drawn from: 100 and 150 of 250 stored bytes.
    _drawn_by_use([(1, 100, full), (2, 100, Load(HOUR, stored_bytes=150))], [0.8, 1.2])


def test_an_hours_creations_spread_over_the_shards_the_least_used_taking_most() -> None:
    """The same totals all hour: each shard takes a share by its use, the most used the
    smallest; shards alike take alike."""
    loads = [(n, 100, Load(HOUR, stored_bytes=10 * n)) for n in range(1, 5)]
    _drawn_by_use(loads, [0.4, 0.8, 1.2, 1.6])
    _drawn_by_use([(n, 100, Load(HOUR)) for n in range(1, 4)], [0.0] * 3)


def test_a_shard_never_metered_counts_as_its_fair_share() -> None:
    """Neither empty nor full: a shard the worker has not yet metered takes more than one
    over its share and less than one under it; with no shard metered, each is as likely
    as the next."""
    over, under = Load(HOUR, written_bytes=9), Load(HOUR, written_bytes=1)
    _drawn_by_use([(1, 100, None), (2, 100, over), (3, 100, under)], [1.0, 1.8, 0.2])
    _drawn_by_use([(n, 100, None) for n in range(1, 4)], [1.0] * 3)


def test_a_shard_whose_totals_trail_the_newest_by_over_an_hour_is_left_out() -> None:
    """The worker records the totals of a shard it reaches, so one that stopped answering
    keeps its last record, however low: left out once it trails the newest by more than
    an hour, while one an hour behind, which the pass has not reached yet, and one never
    metered stay. When every record is as old, all stay."""
    live = Load(HOUR, stored_bytes=1000)
    stale = Load(HOUR - timedelta(hours=2), stored_bytes=1)
    behind = Load(HOUR - timedelta(hours=1), stored_bytes=1)
    assert _choose([(1, 2000, stale), (2, 2000, live)]) == {2: DRAWS}
    assert set(_choose([(1, 2000, behind), (2, 2000, live)])) == {1, 2}
    # Left out of the sums too: shard 2 is the one metered candidate, at its fair share, so
    # it takes as many as shard 3, never metered.
    picks = _choose([(1, 2000, stale), (2, 2000, live), (3, 2000, None)])
    assert picks[1] == 0 and abs(picks[2] - picks[3]) < 0.04 * DRAWS
    assert set(_choose([(1, 2000, stale), (2, 2000, stale)])) == {1, 2}


async def test_place_and_a_move_refuse_another_orgs_dedicated_shard() -> None:
    with pytest.raises(ShardRefused, match="dedicated to another org"):
        await content_directory._pick(_Conn(SHARDS), "initech", 3)
    with pytest.raises(ShardRefused, match="dedicated to another org"):
        content_directory.check_shard_for(SHARDS[2], "globex")
    content_directory.check_shard_for(SHARDS[2], "acme")
    closed = Shard(5, "pooled", "", "w1", "db5", "closed", 1)
    with pytest.raises(ShardRefused, match="takes no new namespace"):
        content_directory.check_shard_for(closed, "acme")


class _RowConn(_Conn):
    """A namespace's directory row, two writer buckets on shard 1, beside the registry rows:
    what `set_state` reads before it writes. Its update is recorded, and answers no row."""

    def __init__(self, shards: Sequence[Shard]) -> None:
        super().__init__(shards)
        self.updates: list[tuple[Any, ...]] = []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        if "FROM loom.content_shards" in sql:
            return await super().fetchrow(sql, *args)
        if "FOR UPDATE" in sql:
            return {"writer_buckets": 2}
        self.updates.append(args)
        return None


@pytest.mark.parametrize(
    ("target", "refusal"),
    [
        ((ShardRange(0, 0, 2),), "every writer bucket"),
        ((ShardRange(0, 1, 2), ShardRange(1, 1, 2)), "once, in order"),
        ((ShardRange(0, 1, 4),), "dedicated to another org"),
        ((ShardRange(0, 1, 9),), "not registered"),
        ((ShardRange(0, 1, 5),), "takes no new namespace"),
    ],
)
async def test_a_move_target_is_checked_before_it_is_written(
    target: tuple[ShardRange, ...], refusal: str
) -> None:
    closed = Shard(5, "pooled", "", "w1", "db5", "closed", 1)
    conn = _RowConn((*SHARDS, closed))
    with pytest.raises(ShardRefused, match=refusal):
        await content_directory.set_state(
            content_directory.Writing(conn), "acme", "team", "moving", target=target
        )
    assert conn.updates == []


@pytest.mark.parametrize(
    ("kind", "org", "warehouse", "database", "refusal"),
    [
        ("dedicated", "", "w2", "db9", "names its one org"),
        ("pooled", "acme", "w1", "db9", "names its one org"),
        ("pooled", "", "w9", "db9", "not registered"),
        ("dedicated", "acme", "w1", "db9", "never both"),
        ("pooled", "", "w2", "db9", "never both"),
        ("dedicated", "initech", "w2", "db9", "another org's"),
        ("pooled", "", "w1", "db1", "already holds a shard in that database"),
        ("pooled", "", "w1", "Bad-Name", "database name"),
        ("sharded", "", "w1", "db9", "one of"),
    ],
)
async def test_register_shard_refuses(
    kind: str, org: str, warehouse: str, database: str, refusal: str
) -> None:
    conn = _Conn(SHARDS, warehouses=("w1", "w2", "w3"))
    with pytest.raises(ShardRefused, match=refusal):
        await content_directory.register_shard(
            content_directory.Writing(conn), kind, org, warehouse, database, 1 << 30
        )
    assert conn.inserted == []


async def test_register_shard_writes_a_dedicated_row_with_its_org_and_a_pooled_without() -> None:
    conn = _Conn(SHARDS, warehouses=("w1", "w2"))
    w = content_directory.Writing(conn)
    assert await content_directory.register_shard(w, "dedicated", "acme", "w2", "db9", 5) == 101
    assert await content_directory.register_shard(w, "pooled", "", "w1", "db8", 5) == 102
    assert conn.inserted == [
        ("acme", 101, "dedicated", "w2", "db9", 5),
        ("", 102, "pooled", "w1", "db8", 5),
    ]


async def test_a_new_shard_id_carries_the_cells_number_and_another_cells_id_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cell's new shard id has its number above the sequence, as an org's id does, so no
    two cells give one id to two shards; a shard another cell registered keeps that cell's
    id here. An id this registry holds already is refused, a drawn one too, and so is one
    with this cell's number, which its own sequence draws."""
    monkeypatch.setattr(settings, "cell_number", 3)
    conn = _Conn(SHARDS, warehouses=("w1",))
    w = content_directory.Writing(conn)
    assert (
        await content_directory.register_shard(w, "pooled", "", "w1", "db8", 5) == (3 << 48) | 101
    )
    theirs = (5 << 48) | 7
    kept = await content_directory.register_shard(w, "pooled", "", "w1", "db9", 5, shard_id=theirs)
    assert kept == theirs and conn.drawn == 1
    with pytest.raises(ShardRefused, match="registered here already"):
        await content_directory.register_shard(w, "pooled", "", "w1", "db7", 5, shard_id=1)
    mine = (3 << 48) | 200
    with pytest.raises(ShardRefused, match="carries this cell's number"):
        await content_directory.register_shard(w, "pooled", "", "w1", "db7", 5, shard_id=mine)
    # A sequence rewound by a restore draws an id it gave before.
    conn.shards.append(_shard((3 << 48) | 102))
    with pytest.raises(ShardRefused, match="registered here already"):
        await content_directory.register_shard(w, "pooled", "", "w1", "db7", 5)
    assert conn.drawn == 2 and len(conn.inserted) == 2


WRITER = "writer.internal:8443"
SEARCH = "search.internal:8443"


def _warehouse_row(
    services: list[str],
    replicas: tuple[int, int] = (1, 1),
    cloud_service: str = "",
    writer_replicas: int = 1,
) -> dict[str, Any]:
    least, most = replicas
    return {
        "warehouse": "w1",
        "services": services,
        "search_replicas_min": least,
        "search_replicas_max": most,
        "cloud_service": cloud_service,
        "writer_replicas": writer_replicas,
    }


async def test_register_warehouse_writes_the_writer_service_then_the_search_service() -> None:
    conn = _Conn()
    row = await content_directory.register_warehouse(
        content_directory.Writing(conn), "w1", WRITER, SEARCH, search_replicas=(2, 8)
    )
    assert row == Warehouse("w1", WRITER, SEARCH, (2, 8))
    assert conn.inserted[0] == ("w1", [WRITER, SEARCH], 2, 8, "")
    # The registry reads the row back as written.
    assert content_directory._warehouse(_warehouse_row([WRITER, SEARCH], (2, 8))) == row


async def test_a_single_service_warehouse_registers_its_one_endpoint_in_both_roles() -> None:
    conn = _Conn()
    row = await content_directory.register_warehouse(
        content_directory.Writing(conn), "w1", WRITER, WRITER
    )
    assert row == Warehouse("w1", WRITER, WRITER, (1, 1))
    assert conn.inserted[0] == ("w1", [WRITER, WRITER], 1, 1, "")


async def test_a_warehouse_registers_the_cloud_service_whose_backups_hold_it() -> None:
    conn = _Conn()
    row = await content_directory.register_warehouse(
        content_directory.Writing(conn), "w1", WRITER, SEARCH, cloud_service="svc-1"
    )
    assert row == Warehouse("w1", WRITER, SEARCH, (1, 1), "svc-1")
    assert conn.inserted[0] == ("w1", [WRITER, SEARCH], 1, 1, "svc-1")
    read = content_directory._warehouse(_warehouse_row([WRITER, SEARCH], cloud_service="svc-1"))
    assert read == row


@pytest.mark.parametrize(
    ("name", "writer", "search", "replicas", "refusal"),
    [
        ("", WRITER, SEARCH, (1, 1), "a name"),
        ("w1", "no-port", SEARCH, (1, 1), "host:port"),
        ("w1", WRITER, "no-port", (1, 1), "host:port"),
        ("w1", WRITER, SEARCH, (0, 4), "replicas"),
        ("w1", WRITER, SEARCH, (3, 2), "replicas"),
    ],
)
async def test_register_warehouse_refuses(
    name: str, writer: str, search: str, replicas: tuple[int, int], refusal: str
) -> None:
    conn = _Conn()
    with pytest.raises(ShardRefused, match=refusal):
        await content_directory.register_warehouse(
            content_directory.Writing(conn), name, writer, search, search_replicas=replicas
        )
    assert conn.inserted == []


class _Replicas(_Conn):
    """A connection whose one warehouse row is `w1`'s, recording the writer replicas set."""

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if sql.startswith("UPDATE loom.content_warehouses SET writer_replicas = $2"):
            self.inserted.append(args)
            return args[0] if args[0] == "w1" else None
        return await super().fetchval(sql, *args)


async def test_a_warehouse_records_how_many_replicas_its_writer_service_runs() -> None:
    """Fails when the count is not written, the registry's generation is not bumped so
    processes keep the old count, or the registry does not read it back."""
    conn = _Replicas()
    w = content_directory.Writing(conn)
    await content_directory.set_writer_replicas(w, "w1", 2)
    assert conn.inserted == [("w1", 2)] and w.notices
    read = content_directory._warehouse(_warehouse_row([WRITER, SEARCH], writer_replicas=2))
    assert read == Warehouse("w1", WRITER, SEARCH, writer_replicas=2)
    # A warehouse is registered with one, which waits for no replica.
    assert Warehouse("w1", WRITER, SEARCH).writer_replicas == 1


@pytest.mark.parametrize(
    ("name", "replicas", "refusal"),
    [("w1", 0, "at least 1"), ("w2", 2, "not registered")],
)
async def test_the_writer_replicas_refuse_fewer_than_one_and_an_unregistered_warehouse(
    name: str, replicas: int, refusal: str
) -> None:
    conn = _Replicas()
    w = content_directory.Writing(conn)
    with pytest.raises(ShardRefused, match=refusal):
        await content_directory.set_writer_replicas(w, name, replicas)
    assert not w.notices


@pytest.mark.parametrize("services", [[], [WRITER], [WRITER, SEARCH, "other.internal:8443"]])
def test_a_registry_row_without_exactly_two_services_raises(services: list[str]) -> None:
    with pytest.raises(ValueError):
        content_directory._warehouse(_warehouse_row(services))


# -- routing ----------------------------------------------------------------------------

SPLIT = Warehouse("w1", WRITER, SEARCH)


def test_a_shards_writes_go_to_the_writer_service_and_searches_to_the_search_service() -> None:
    a, b = _shard(1), _shard(2)
    assert content_directory.writer_route(a, SPLIT) == ("writer.internal", 8443, "db1")
    assert content_directory.writer_route(b, SPLIT) == ("writer.internal", 8443, "db2")
    assert content_directory.search_route(a, SPLIT) == ("search.internal", 8443, "db1")
    assert content_directory.search_route(b, SPLIT) == ("search.internal", 8443, "db2")


def test_a_single_service_warehouse_serves_both_roles_from_its_one_endpoint() -> None:
    one = Warehouse("w1", WRITER, WRITER)
    for shard in (_shard(1), _shard(2)):
        route = ("writer.internal", 8443, shard.database)
        assert content_directory.writer_route(shard, one) == route
        assert content_directory.search_route(shard, one) == route


def _refused_for_its_endpoint(e: BackendUnavailableError) -> None:
    """The error of a service that does not answer (a request answers 503), whose cause
    tells a step that waits for one (`ch_errors.shard_cause`) that this one will not answer
    later either."""
    assert e.status_code == 503
    cause = ch_errors.shard_cause(e)
    assert isinstance(cause, ShardRefused)
    assert "'no-port'" in str(cause)
    assert not ch_errors.no_answer(cause)


@pytest.mark.parametrize("route", [content_directory.writer_route, content_directory.search_route])
def test_a_service_with_no_host_port_endpoint_refuses_its_statements(
    route: Callable[[Shard, Warehouse], tuple[str, int, str]],
) -> None:
    with pytest.raises(BackendUnavailableError, match="host:port") as e:
        route(_shard(1), Warehouse("w1", "no-port", "no-port"))
    _refused_for_its_endpoint(e.value)


async def test_a_client_of_a_service_with_no_host_port_endpoint_refuses_as_its_routes_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def get_warehouse(name: str) -> Warehouse:
        return Warehouse(name, "no-port", "no-port")

    monkeypatch.setattr(content_directory, "get_warehouse", get_warehouse)
    with pytest.raises(BackendUnavailableError, match="host:port") as e:
        await content_directory.warehouse_client("w1")
    _refused_for_its_endpoint(e.value)
    with pytest.raises(BackendUnavailableError, match="host:port") as e:
        await content_directory.endpoint_client("no-port")
    _refused_for_its_endpoint(e.value)


class _Endpoint:
    """A shard client that records the endpoint and database it was made for, and each
    statement's kind, on `sent`."""

    def __init__(self, sent: list[tuple[str, int, str, str]], at: tuple[str, int, str]) -> None:
        self.sent = sent
        self.at = at

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sent.append((*self.at, "read"))
        return []

    async def insert(self, table: str, rows: Any) -> None:
        self.sent.append((*self.at, "insert"))


@pytest.fixture
def endpoints(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, str, str]]:
    """The registry of `SHARDS` with warehouse w1 split into a writer and a search service,
    and every shard client the callers make, recorded."""
    sent: list[tuple[str, int, str, str]] = []

    async def shard_client(host: str, port: int, database: str) -> _Endpoint:
        return _Endpoint(sent, (host, port, database))

    async def registry() -> content_directory._Registry:
        return content_directory._Registry(
            0, time.monotonic(), {s.shard: s for s in SHARDS}, {"w1": SPLIT}
        )

    monkeypatch.setattr(ch, "content_shard_client", shard_client)
    monkeypatch.setattr(content_directory, "registry", registry)
    return sent


async def test_the_placement_insert_and_a_targets_check_reach_the_writer_service(
    endpoints: list[tuple[str, int, str, str]],
) -> None:
    await content_placement.insert_placement([_entry()])
    await content_placement.check_target_shard(1, _entry())
    assert endpoints == [
        ("writer.internal", 8443, "db1", "insert"),
        ("writer.internal", 8443, "db1", "read"),
    ]


async def test_a_reads_placement_check_reaches_the_search_service(
    endpoints: list[tuple[str, int, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def resolve(org: str, names: Sequence[str]) -> content_directory.Resolution:
        return content_directory.Resolution({"team": _entry()})

    monkeypatch.setattr(content_directory, "resolve", resolve)
    assert (await content_placement.served("acme", ["team"])).empty == ("team",)
    assert endpoints == [("search.internal", 8443, "db1", "read")]


async def test_the_held_id_check_of_a_placement_reaches_the_writer_service(
    endpoints: list[tuple[str, int, str, str]],
) -> None:
    class _Warehouses(_Conn):
        async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
            assert "FROM loom.content_warehouses" in sql
            return _warehouse_row([WRITER, SEARCH])

    await content_directory._refuse_held(_Warehouses(), SHARDS[1], 0, [5])
    assert endpoints == [("writer.internal", 8443, "db2", "read")]


async def test_the_shard_schema_is_applied_on_the_writer_service(
    endpoints: list[tuple[str, int, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    applied: list[tuple[str, int, str]] = []

    async def apply_at(host: str, port: int, database: str) -> list[str]:
        applied.append((host, port, database))
        return []

    monkeypatch.setattr(content_migrate, "apply_at", apply_at)
    await content_migrate.apply_shard(2)
    assert applied == [("writer.internal", 8443, "db2")]


# -- the reader's rule -------------------------------------------------------------------


def _placed(entry: Entry, state: str = "active", generation: int = 1, **kw: Any) -> Placed:
    values = {"cell": 0, "org": entry.org, "namespace": entry.namespace, **kw}
    return Placed(entry.org_id, entry.ns_id, generation, state, **values)


@pytest.mark.parametrize(
    ("state", "generation", "answer"),
    [
        ("active", 2, "read"),
        ("active", 1, "read"),  # the newer generation's row is not in yet
        ("active", 3, "moved"),
        ("draining", 2, "moved"),
        ("dropped", 2, "moved"),
        ("restoring", 2, "left_out"),
        ("dropping", 2, "dropping"),
        ("dropping", 1, "dropping"),  # whatever generation the reader holds
    ],
)
def test_the_reader_judges_its_entry_against_the_placement_row(
    state: str, generation: int, answer: str
) -> None:
    entry = _entry(generation=2)
    assert content_placement.verdict(entry, _placed(entry, state, generation)) == answer


def test_a_missing_placement_row_is_empty_at_the_first_generation_and_a_bug_after() -> None:
    assert content_placement.verdict(_entry(generation=1), None) == "empty"
    with pytest.raises(NamespaceNotPlaced):
        content_placement.verdict(_entry(generation=2), None)


class _Shards:
    """The shards' `placement` rows, by (org_id, ns_id), behind `served`."""

    def __init__(self, entries: list[Entry]) -> None:
        self.entries = entries
        self.rows: dict[tuple[int, int], Placed] = {}
        self.resolves = 0

    async def resolve(self, org: str, names: Sequence[str]) -> content_directory.Resolution:
        self.resolves += 1
        return content_directory.Resolution({e.namespace: e for e in self.entries})

    async def found(self, placed: Mapping[str, Entry]) -> dict[str, Placed | None]:
        return {n: self.rows.get((e.org_id, e.ns_id)) for n, e in placed.items()}


@pytest.fixture
def shards(monkeypatch: pytest.MonkeyPatch) -> _Shards:
    found = _Shards([_entry()])
    monkeypatch.setattr(content_directory, "resolve", found.resolve)
    monkeypatch.setattr(content_placement, "_found", found.found)
    return found


async def test_a_moved_row_costs_one_directory_read_and_one_retry(
    shards: _Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = shards.entries[0]
    shards.rows[(7, 11)] = _placed(stale, generation=2)

    async def resolve(org: str, names: Sequence[str]) -> content_directory.Resolution:
        shards.resolves += 1
        if shards.resolves > 1:
            shards.entries = [_entry(generation=2)]
        return content_directory.Resolution({e.namespace: e for e in shards.entries})

    monkeypatch.setattr(content_directory, "resolve", resolve)
    served = await content_placement.served("acme", ["team"])
    assert served.placed["team"].generation == 2
    assert shards.resolves == 2


async def test_a_second_moved_is_a_503_never_an_empty_answer(shards: _Shards) -> None:
    shards.rows[(7, 11)] = _placed(shards.entries[0], "draining")
    with pytest.raises(Exception, match="moved during the read") as e:
        await content_placement.served("acme", ["team"])
    assert getattr(e.value, "status_code", 0) == 503
    assert shards.resolves == 2


async def test_a_restoring_placement_row_is_left_out_and_named(shards: _Shards) -> None:
    shards.rows[(7, 11)] = _placed(shards.entries[0], "restoring")
    served = await content_placement.served("acme", ["team"])
    assert (dict(served.placed), served.left_out) == ({}, ("team",))
    coverage = served.coverage()
    assert coverage is not None and coverage.reason == "namespace_unavailable"


async def test_a_dropping_id_is_read_again_then_answers_empty(shards: _Shards) -> None:
    shards.rows[(7, 11)] = _placed(shards.entries[0], "dropping", generation=2)
    served = await content_placement.served("acme", ["team"])
    assert (dict(served.placed), served.left_out, served.empty) == ({}, (), ("team",))
    assert shards.resolves == 2


# -- a move's or a restore's target --------------------------------------------------------


def test_the_target_check() -> None:
    entry = _entry()
    content_placement.check_target(entry, None, cell=0)
    content_placement.check_target(entry, _placed(entry), cell=0)
    # The id-only row this namespace left on moving away, naming its current cell.
    content_placement.check_target(entry, _placed(entry, "dropped", org="", namespace=""), cell=0)
    for found in (
        _placed(entry, org="globex"),
        _placed(entry, namespace="other"),
        _placed(entry, cell=4),
        _placed(entry, "dropped", org="", namespace="", cell=4),
    ):
        with pytest.raises(ShardRefused):
            content_placement.check_target(entry, found, cell=0)


# -- the name a refusal gives a namespace --------------------------------------------------


class _LockedRow:
    """A transaction's connection that answers the locked read of a namespace's row."""

    def __init__(self, row: Mapping[str, Any] | None) -> None:
        self.row = row

    async def fetchrow(self, sql: str, *_args: Any) -> Mapping[str, Any] | None:
        assert "FOR UPDATE" in sql
        return self.row


# A namespace's org and the name a refusal gives the namespace: a pair that is listed, and
# the longest org name a cell records, whose pair is past the bound on a listed name.
_EACH_NAME = pytest.mark.parametrize(
    ("org", "named"),
    [
        ("acme", "'acme/team'"),
        ("o" * ORG_MAX_BYTES, "(name not shown) with (org_id, ns_id) (7, 11)"),
    ],
    ids=["listed", "not-listed"],
)


@_EACH_NAME
async def test_a_restores_refusals_name_the_namespace_by_its_quoted_name_or_its_ids(
    org: str, named: str
) -> None:
    """A restore refuses a namespace a move or a drop runs on, and one deleted while it was
    restored. Each text names it as one quoted name or, where the pair cannot be listed,
    by its directory row's ids, which tell it from every other namespace."""
    entry = _entry(org, state="restoring")
    dropping = content_directory.Writing(_LockedRow({"state": "dropping"}))
    with pytest.raises(ShardRefused) as refused:
        await content_directory.start_restore(dropping, entry)
    assert str(refused.value) == f"namespace {named} is dropping: retry after it"
    deleted = content_directory.Writing(_LockedRow(None))
    with pytest.raises(ShardRefused) as refused:
        await content_directory.end_restore(deleted, entry, 2)
    assert str(refused.value) == (
        f"namespace {named} was deleted while it was restored: run the restore again"
    )


@_EACH_NAME
def test_a_cutover_mismatch_names_its_namespace_as_a_restores_refusal_does(
    org: str, named: str
) -> None:
    """The cutover copy stops at a namespace whose model is no cut of a served one, and its
    text names the namespace by its quoted name or, where that cannot be listed, its ids."""
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        content_cutover._models(_entry(org, models=("no-cut",)))
    assert str(refused.value) == f"{named}: no-cut is no cut of a model"


def _head(uri: str) -> cutover_store.PageHead:
    """A live head at its first version, with no chunks, as the cutover pages it."""
    return cutover_store.PageHead(uri, 1, 1, False, datetime(2026, 3, 4), None, {}, False)


@_EACH_NAME
async def test_a_cutover_that_left_heads_out_names_their_namespace(
    monkeypatch: pytest.MonkeyPatch, org: str, named: str
) -> None:
    """Fails when the mismatch that ends a copy which left heads out, their chunks not
    holding their text, counts and lists them without the namespace that holds them."""

    async def sources(_org: str, _namespace: str) -> cc.Sources:
        return cc.Sources()

    async def head_page(
        _org: str, _namespace: str, after: str, _limit: int
    ) -> list[cutover_store.PageHead]:
        return [] if after else [_head("doc://a")]

    async def copy_page(*_: Any) -> list[str]:
        return ["doc://a"]

    monkeypatch.setattr(cutover_store, "sources", sources)
    monkeypatch.setattr(cutover_store, "head_page", head_page)
    monkeypatch.setattr(content_cutover, "_copy_page", copy_page)
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover._copy_documents(
            object(),  # type: ignore[arg-type]
            _entry(org),
            content_cutover.Expected(),
        )
    assert str(refused.value) == (
        f"{named}: heads whose chunks under the served model do not hold their text, "
        "1 in all: 'doc://a'"
    )


@_EACH_NAME
async def test_a_cutover_with_no_sealing_key_for_a_source_names_the_namespace(
    monkeypatch: pytest.MonkeyPatch, org: str, named: str
) -> None:
    """Fails when the mismatch for a document whose source has no sealing key names the
    source alone: a key belongs to one (namespace, source id) address, and the direct
    writes' source has the same id in every namespace."""

    async def nothing(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[object]:
        yield object()

    # Main holds no text, chunk or vector of the document, and its source has no key.
    monkeypatch.setattr(document_text, "text_at", nothing)
    monkeypatch.setattr(cutover_store, "chunks", nothing)
    monkeypatch.setattr(cutover_store, "vectors", nothing)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(source_keys, "writer_keys", nothing)
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover._copy_page(
            object(),  # type: ignore[arg-type]
            _entry(org, models=("prefix:4:served",)),
            [_head("doc://a")],
            cc.Sources(),
            content_cutover._Groups(),
            content_cutover.Expected(),
        )
    # A document that names no source is sealed under the direct writes' source.
    assert str(refused.value) == f"{named}: no sealing key for source {DIRECT}"


@_EACH_NAME
async def test_a_cutover_that_does_not_verify_names_the_namespace(
    monkeypatch: pytest.MonkeyPatch, org: str, named: str
) -> None:
    """Fails when the mismatch of a namespace whose shard holds other rows than main holds
    gives what differs without the namespace."""
    held = {
        "heads": {},
        "checksum": 0,
        "documents": 1,
        "segments": 0,
        "vectors": {},
        "vector_codes": {},
        "sync_entries": 0,
        "carried": dict.fromkeys(content_cutover.CARRIED_TABLES, 0),
        "originals": (0, 0),
        "hold_waits": {},
    }

    async def counts(_c: object, org_id: int, ns_id: int, _tables: object) -> dict[str, Any]:
        assert (org_id, ns_id) == (7, 11)
        return held

    monkeypatch.setattr(cutover_store, "counts", counts)
    with pytest.raises(content_cutover.CutoverMismatch) as refused:
        await content_cutover.verify(
            object(),  # type: ignore[arg-type]
            _entry(org),
            content_cutover.Expected(),
        )
    assert str(refused.value) == f"{named} did not verify: (main, shard) {{'documents': (0, 1)}}"


# -- the censuses -------------------------------------------------------------------------


def test_the_directory_tables_hold_no_memory_content_and_say_why() -> None:
    for table in TABLES:
        assert len(PG_NO_MEMORY_CONTENT[table]) >= 20, table
    # Org deletion deletes the org-keyed ones by `forget_org`, once its shard rows are gone.
    assert set(TABLES[:3]) <= set(org_scope.PG_ORG_CONTENT)
    assert not set(TABLES) & {b.table for b in org_scope.PG_ORG_BATCHES}


_WRITE = re.compile(
    r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+loom\.(content_(?:namespaces|orgs|shards|"
    r"warehouses))\b",
    re.I,
)


def test_only_the_directory_module_writes_the_directory_tables() -> None:
    writers = {
        str(path.relative_to(ROOT))
        for path in (ROOT / "server").rglob("*.py")
        if _WRITE.search(path.read_text())
    }
    assert writers == {"server/core/content_directory.py"}


# Every server function that resolves a content shard's endpoint, and the role it resolves.
# The writer service takes every insert, deletion, masking pass, compaction, mutation and
# schema change, and the reads a write or a placement decides by; the search service takes
# every search statement. A new caller fails `test_each_caller_resolves_its_pinned_role`
# until it is pinned here with the role its statements need.
CALLER_ROLES = {
    ("server/core/content_directory.py", "writer_on"): "writer",
    ("server/core/content_directory.py", "writer_client"): "writer",
    ("server/core/content_directory.py", "search_client"): "search",
    ("server/core/content_placement.py", "insert_placement"): "writer",
    ("server/core/content_placement.py", "check_target_shard"): "writer",
    ("server/core/content_placement.py", "_found"): "search",
    ("server/core/schema/content_migrate.py", "apply_shard"): "writer",
    ("server/erasure/app/content_compaction.py", "compact_shard"): "writer",
    ("server/erasure/app/content_compaction.py", "_bounds"): "writer",
    ("server/erasure/app/content_compaction.py", "rewrite_shard"): "writer",
    ("server/erasure/app/content_retired_purge.py", "purge_shard"): "writer",
    ("server/erasure/app/org_delete_content.py", "_keep_ids"): "writer",
    ("server/erasure/app/org_delete_content.py", "_pooled_dropped"): "writer",
    ("server/knowledge/app/content_backups.py", "back_up"): "writer",
    ("server/knowledge/app/content_capacity.py", "_namespace_chunks"): "writer",
    ("server/knowledge/app/content_shard_add.py", "add"): "writer",
    ("server/knowledge/app/content_cutover.py", "_cutover_namespace"): "writer",
    ("server/knowledge/app/content_cutover_run.py", "_check_held"): "writer",
    ("server/knowledge/app/content_cutover_run.py", "_copy_onto"): "writer",
    ("server/knowledge/app/content_cutover_run.py", "_settle_waits"): "writer",
    ("server/knowledge/app/content_documents.py", "_originals"): "writer",
    ("server/knowledge/app/content_documents.py", "_stored"): "writer",
    ("server/knowledge/app/content_documents.py", "restore"): "writer",
    ("server/erasure/app/content_masking.py", "mask_shard"): "writer",
    ("server/erasure/app/content_masking.py", "_daily_step"): "writer",
    ("server/erasure/app/content_masking.py", "_waited"): "writer",
    ("server/knowledge/app/content_erasure.py", "_erase_user_on"): "writer",
    ("server/knowledge/app/content_erasure.py", "_finish_shard"): "writer",
    ("server/knowledge/app/content_erasure.py", "_reached_pages"): "writer",
    ("server/knowledge/app/content_erasure.py", "outside_on_shards"): "writer",
    ("server/knowledge/app/content_holds.py", "lacking_rows"): "writer",
    ("server/knowledge/app/content_holds.py", "_read_back"): "writer",
    ("server/knowledge/app/content_holds.py", "kept_source_keys"): "writer",
    ("server/knowledge/app/content_holds.py", "apply_rule"): "writer",
    ("server/knowledge/app/content_holds.py", "_rule_on_source_copy"): "writer",
    ("server/knowledge/app/content_holds.py", "erasures_waiting"): "writer",
    # The waits a status counts beside main's rows, one row a document, and those released.
    ("server/knowledge/app/content_holds.py", "erasure_waits"): "writer",
    ("server/knowledge/app/content_holds.py", "holds_waiting"): "writer",
    ("server/knowledge/app/content_holds.py", "released"): "writer",
    ("server/knowledge/app/shard_reads.py", "_held_keys"): "search",
    ("server/knowledge/app/content_search.py", "held_on"): "search",
    ("server/knowledge/store/shard_segments.py", "_held"): "search",
    ("server/knowledge/app/content_erasure.py", "mark_dropping"): "writer",
    # A speaker erasure reads the heads, turns and groups its rewrite is checked against on
    # the writer service, as the writer reads them.
    ("server/knowledge/app/content_speaker.py", "found"): "writer",
    ("server/knowledge/app/content_speaker.py", "stored"): "writer",
    ("server/knowledge/app/content_speaker.py", "_turn_maps"): "writer",
    ("server/knowledge/app/content_speaker.py", "_access_lists"): "writer",
    ("server/knowledge/app/content_speaker.py", "held"): "writer",
    # The waits of its held documents, which its census reads, and the decision keys a wait
    # written again keeps.
    ("server/knowledge/app/content_speaker.py", "waited"): "writer",
    ("server/knowledge/app/content_speaker.py", "_decision_keys"): "writer",
    # A preview's key probe, a deleted head's time and the documents built from the person's
    # items.
    ("server/knowledge/app/content_speaker.py", "names_any"): "writer",
    ("server/knowledge/app/content_speaker.py", "_deleted_at"): "writer",
    ("server/knowledge/app/content_speaker.py", "documents_from"): "writer",
    ("server/knowledge/app/content_move_abort.py", "drop_aborted"): "writer",
    ("server/knowledge/app/content_move.py", "_check_target"): "writer",
    # The placement rows of each shard the namespace spans, which the flip moves to the
    # next generation.
    ("server/knowledge/app/content_move.py", "_drain"): "writer",
    ("server/knowledge/app/content_move.py", "_next_generation"): "writer",
    ("server/knowledge/app/content_move.py", "_open"): "writer",
    # The source writer service's endpoint, which the target reads it at.
    ("server/knowledge/app/content_move.py", "_reach"): "writer",
    ("server/knowledge/app/content_recount.py", "_shard_marked"): "writer",
    ("server/knowledge/app/content_recount.py", "recount"): "writer",
    ("server/knowledge/app/content_recount.py", "_unembedded_marks"): "writer",
    ("server/knowledge/app/content_metering.py", "meter_shard"): "writer",
    ("server/knowledge/app/content_metering.py", "_search_cpu"): "search",
    ("server/knowledge/app/content_quotas.py", "on_shard"): "writer",
    ("server/knowledge/app/content_restore.py", "_bring_back"): "writer",
    ("server/knowledge/app/content_restore.py", "_copy_base"): "writer",
    ("server/knowledge/app/content_restore.py", "_restore_database"): "writer",
    ("server/knowledge/app/content_restore.py", "restore_org"): "writer",
    ("server/knowledge/app/content_restore.py", "restore_shard"): "writer",
    ("server/knowledge/app/content_restore.py", "_set_back"): "writer",
    ("server/knowledge/app/content_sync.py", "_embedding_backlog"): "writer",
    ("server/knowledge/app/content_term_stats.py", "_turn"): "writer",
    ("server/knowledge/app/content_writer.py", "_send_to_source_copies"): "writer",
    ("server/knowledge/app/content_writer.py", "_heads"): "writer",
    ("server/knowledge/app/embed_drain.py", "_spent"): "writer",
    ("server/knowledge/app/embed_drain.py", "_turn"): "writer",
    ("server/knowledge/app/content_writer.py", "_shard"): "writer",
    ("server/knowledge/app/model_switch.py", "_covered"): "writer",
    ("server/knowledge/app/model_switch.py", "_retire"): "writer",
    ("server/knowledge/app/org_lists.py", "_code_rows"): "writer",
    ("server/knowledge/app/org_lists.py", "_count"): "writer",
    ("server/knowledge/app/org_lists.py", "_drop_left"): "writer",
    ("server/knowledge/app/org_lists.py", "_sample"): "writer",
    # The restored namespaces' org list rows on their other shards.
    ("server/knowledge/app/org_lists.py", "after_shard_restore"): "writer",
    ("server/knowledge/app/org_lists.py", "relist"): "writer",
    ("server/knowledge/app/org_lists.py", "space_deleted"): "writer",
    ("server/knowledge/app/org_lists.py", "train"): "writer",
    ("server/knowledge/app/permission_feeds.py", "_live_heads"): "writer",
    ("server/knowledge/app/vector_codes_merge.py", "forced_merge"): "writer",
    ("server/knowledge/app/recall_check.py", "_adjust_shard"): "writer",
    ("server/knowledge/app/recall_check.py", "_count"): "writer",
    ("server/knowledge/app/recall_check.py", "_truth"): "search",
    ("server/knowledge/app/content_search.py", "_fresh_client"): "search",
    ("server/knowledge/app/content_search.py", "hedged"): "search",
    ("server/knowledge/app/content_search.py", "_read_plans"): "search",
    ("server/knowledge/app/content_search.py", "admitted"): "search",
    ("server/knowledge/app/shard_reads.py", "_mirror_kept"): "search",
    ("server/knowledge/store/shard_heads.py", "statement"): "search",
    ("server/knowledge/store/shard_segments.py", "_rows"): "search",
    ("server/knowledge/store/shard_tables.py", "statement"): "search",
    ("server/knowledge/store/shard_tables.py", "version_keys"): "search",
    ("server/knowledge/store/shard_sync.py", "_insert_members"): "writer",
    ("server/knowledge/store/shard_sync.py", "statement"): "search",
}
_RESOLVERS = {
    "writer_client": "writer",
    "writer_route": "writer",
    "search_client": "search",
    "search_route": "search",
}
# A client made from an endpoint, not a role, and `content_migrate.apply_at`, which makes
# one from the endpoint it is given: only where the role was resolved just before, or by the
# caller (`apply_shard` gives `apply_at` the writer's endpoint).
_RAW = {"content_shard_client", "ContentShardClient", "apply_at"}
RAW_CLIENTS = {
    ("server/core/ch.py", "content_shard_client"),
    ("server/core/content_directory.py", "writer_on"),
    ("server/core/content_directory.py", "writer_client"),
    ("server/core/content_directory.py", "search_client"),
    # A warehouse's writer service, before a restore names a shard on it.
    ("server/core/content_directory.py", "warehouse_client"),
    # A service by its endpoint: an org deletion drops the caches of a dedicated
    # warehouse's every service (`service_clients`), and the doctor asks whether one still
    # answers.
    ("server/core/content_directory.py", "endpoint_client"),
    ("server/core/schema/content_migrate.py", "apply_at"),
    ("server/core/schema/content_migrate.py", "apply_shard"),
    ("server/knowledge/app/content_search.py", "_fresh_client"),
    # A shard's registration makes its tables before the shard is registered.
    ("server/knowledge/app/content_shard_add.py", "add"),
}


class _Calls(ast.NodeVisitor):
    """The names in `wanted` each function calls, by its innermost enclosing function."""

    def __init__(self, path: str, wanted: set[str]) -> None:
        self.path = path
        self.wanted = wanted
        self.stack: list[str] = []
        self.found: dict[tuple[str, str], set[str]] = {}

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name in self.wanted:
            where = self.stack[-1] if self.stack else "<module>"
            self.found.setdefault((self.path, where), set()).add(name)
        self.generic_visit(node)


def _server_calls(wanted: set[str]) -> dict[tuple[str, str], set[str]]:
    found: dict[tuple[str, str], set[str]] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text()
        # Parsing every server file takes seconds; few name any of `wanted`.
        if not any(name in text for name in wanted):
            continue
        calls = _Calls(str(path.relative_to(ROOT)), wanted)
        calls.visit(ast.parse(text))
        found |= calls.found
    return found


def test_each_caller_resolves_its_pinned_role() -> None:
    roles = {
        where: {_RESOLVERS[n] for n in names}
        for where, names in _server_calls(set(_RESOLVERS)).items()
    }
    assert roles == {where: {role} for where, role in CALLER_ROLES.items()}


def test_a_shard_client_is_made_from_an_endpoint_only_where_its_role_was_resolved() -> None:
    assert set(_server_calls(_RAW)) == RAW_CLIENTS


def test_only_a_restore_and_a_registration_apply_the_shard_schema() -> None:
    """Of the server, only a shard's restore, for the database it restored from a backup an
    older build may have taken, and a shard's registration, for the database it registers,
    import the shard schema's runner; no boot makes a content database, and the switch to
    content shards adds its caller."""
    importers = {
        str(path.relative_to(ROOT))
        for path in (ROOT / "server").rglob("*.py")
        if re.search(r"\bimport content_migrate\b|schema\.content_migrate\b", path.read_text())
    }
    assert importers == {
        "server/knowledge/app/content_restore.py",
        "server/knowledge/app/content_shard_add.py",
    }
