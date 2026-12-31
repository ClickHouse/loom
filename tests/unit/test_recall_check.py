"""The recall check of content vector search (server/knowledge/app/recall_check.py,
server/knowledge/domain/vector_lists.py, server/knowledge/store/vector_codes.py). Pure:
the choice by request id, what a slice's exact top 10 should have put in the search's top
10, and the probes a slice below the floor is raised to. On clickhouse-local: the exact top
10 ranks only the slice's rows the caller's bitmaps admit, by the int8 dot product, within
the rows it ranks, and leaves the filesystem cache as it was; a slice's window under a model
counts only what came after that model's last training or raise. On fakes: what a search
offers and what is kept in memory, each check's one exact top 10 statement on the search
service under its own deadline and its counts on the writer service, and the daily pass's
marks, one a model.
tests/integration/test_recall_check_pg.py runs them on ClickHouse and Postgres."""

from __future__ import annotations

import math
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import numpy as np
import pytest

from server.core import ch, content_directory, org_registry, request_work
from server.core.logging_config import request_id_var
from server.insights.domain.analysis import LOG_TEXT_CUT
from server.knowledge.app import recall_check
from server.knowledge.domain import vector_lists as vl
from server.knowledge.domain.access_groups import (
    NIL_SOURCE,
    PRINCIPAL_ALL,
    PRINCIPAL_NAMESPACE,
    AccessScope,
    BitmapRow,
    HeadTerms,
)
from server.knowledge.domain.content_vectors import dot, int8_of
from server.knowledge.domain.vector_lists import Candidate, RecallWindow, Rescored, Slice
from server.knowledge.store import vector_codes as store
from server.settings import settings
from server.workers import pass_context
from tests.unit import clickhouse_local
from tests.unit import test_vector_leg as leg
from tests.unit.test_access_groups import _content_ddl
from tests.unit.test_vector_leg import ANA, BOB, DIM, NS, ORG, SRC, WITHHELD, needs_ch

# -- pure ------------------------------------------------------------------------------------


def test_a_search_is_sampled_by_its_keyed_request_id_at_the_share() -> None:
    salt = b"s" * 16
    ids = [uuid.UUID(int=i).hex for i in range(20_000)]
    assert not any(vl.sampled(i, 0.0, salt) for i in ids)
    assert all(vl.sampled(i, 1.0, salt) for i in ids)
    picked = [i for i in ids if vl.sampled(i, 0.05, salt)]
    assert 800 < len(picked) < 1200
    # The same id is chosen the same way each time, and another key chooses others.
    assert picked == [i for i in ids if vl.sampled(i, 0.05, salt)]
    assert picked != [i for i in ids if vl.sampled(i, 0.05, b"t" * 16)]


def test_the_kth_score_is_the_tenth_best_or_none() -> None:
    assert vl.kth_score([float(s) for s in range(20)]) == 10.0
    assert vl.kth_score([3.0, 1.0, 2.0], depth=3) == 1.0
    assert vl.kth_score([1.0] * 9) is None


def _key(n: int) -> vl.Key:
    return (NS, n.to_bytes(16, "big"), 100 + n, 0)


def test_a_slice_counts_only_what_the_searchs_top_10_should_have_held() -> None:
    truth = [(_key(n), 10.0 - n) for n in range(10)]
    # The search rescored the slice's rows 0, 1 and 3; its 10th best score, over every
    # slice, is 7.5, so rows 0 to 2 belong in its top 10 and row 2 was missed.
    found = {_key(0), _key(1), _key(3)}
    assert vl.recall_counts(truth, found, 7.5) == (3, 2)
    # A search that rescored fewer than 10 needed all ten.
    assert vl.recall_counts(truth, found, None) == (10, 3)
    # A row at the 10th score counts; one under it, kept out by other slices, does not.
    assert vl.recall_counts(truth, found, 10.0) == (1, 1)
    assert vl.recall_counts(truth, set(), 11.0) == (0, 0)
    assert vl.recall_counts(truth[:4], found, None) == (4, 3)


def _window(
    samples: int, wanted: int, hits: int, probes: int, *, lists: int = 1000
) -> RecallWindow:
    return RecallWindow(ORG, NS, "acme", "team", "m", samples, wanted, hits, probes, lists)


@pytest.mark.parametrize(
    ("window", "raised"),
    [
        # Below the floor: the samples' mean probes, 12, times 1.5.
        (_window(20, 200, 180, 240), 18),
        (_window(25, 120, 100, 250), 15),
        # At most every list of the slice.
        (_window(20, 200, 180, 240, lists=16), 16),
        # At the floor, too few samples, or nothing to judge: no raise.
        (_window(20, 200, 190, 240), None),
        (_window(19, 190, 10, 228), None),
        (_window(20, 0, 0, 240), None),
        # Samples that probed every list, or a slice with no trained lists: more probes
        # cannot find more.
        (_window(20, 200, 10, 240, lists=12), None),
        (_window(20, 200, 10, 240, lists=0), None),
    ],
)
def test_a_slice_below_the_floor_is_raised_past_its_samples_mean_probes(
    window: RecallWindow, raised: int | None
) -> None:
    assert vl.raised_probes(window, floor=0.95, min_samples=20, growth=1.5) == raised


def test_a_raise_is_always_above_the_mean_probes_until_every_list() -> None:
    for probes in range(1, 200):
        w = _window(20, 200, 0, probes * 20, lists=150)
        raised = vl.raised_probes(w, floor=0.95, min_samples=20, growth=1.01)
        assert raised == (min(150, math.ceil(probes * 1.01)) if probes < 150 else None)


# -- the exact top 10 on clickhouse-local ----------------------------------------------------


Shard = leg.Shard


@pytest.fixture
def shard(tmp_path: Path) -> Shard:
    return Shard(tmp_path)


def _scope(*principals: bytes, terms: HeadTerms | None = None) -> AccessScope:
    return AccessScope(frozenset(principals), {NS: terms or HeadTerms()}, frozenset({NS}))


async def _truth(
    shard: Shard, query: np.ndarray, scope: AccessScope, *, rows: int = 1000, depth: int = 10
) -> tuple[list[tuple[vl.Key, float]], int]:
    sql, params = store.truth_sql(ORG, NS, "m", query, scope, rows=rows, depth=depth)
    client: Any = shard
    return await store.truth(client, sql, params, ns_id=NS, threads=2)


def _exact(vectors: np.ndarray, query: np.ndarray, docs: Sequence[int]) -> list[int]:
    """The docs of `docs`, best int8 score first, equal scores by doc."""
    scores = {}
    for n in docs:
        iv = int8_of(vectors[n])
        scores[n] = float(dot(query, iv.values[None, :], np.asarray([iv.scale]))[0])
    return sorted(docs, key=lambda n: (-scores[n], n))


@needs_ch
async def test_the_exact_top_10_ranks_the_slices_rows_the_caller_reads_by_int8(
    shard: Shard,
) -> None:
    rng = np.random.default_rng(11)
    vectors = rng.normal(size=(60, DIM)).astype(np.float32)
    # Docs 0-39 namespace-wide (group 1), 40-49 bob's (group 2), 50-59 a withheld source's.
    leg._codes(shard, vectors[:40], first=0, group=1)
    leg._codes(shard, vectors[40:50], first=40, group=2)
    leg._codes(shard, vectors[50:], first=50, group=3)
    leg._bitmaps(
        shard,
        [
            BitmapRow(PRINCIPAL_NAMESPACE, SRC, (1,), 40),
            BitmapRow(BOB, NIL_SOURCE, (2,), 10),
            BitmapRow(PRINCIPAL_NAMESPACE, WITHHELD, (3,), 10),
            BitmapRow(PRINCIPAL_ALL, SRC, (1, 2), 50),
            BitmapRow(PRINCIPAL_ALL, WITHHELD, (3,), 10),
        ],
    )
    # A kept vector with no code row, an erased version's, is no result.
    gone = int8_of(vectors[0] * 10)
    shard.insert(
        "vectors",
        [
            {
                "org_id": ORG,
                "ns_id": NS,
                "doc_key": (99).to_bytes(16, "big"),
                "content_version": 199,
                "chunk": 0,
                "model": "m",
                "vector": [int(x) for x in gone.values],
                "scale": gone.scale,
            }
        ],
    )
    # Another org's rows at the same ids are not the caller's.
    leg._codes(shard, vectors[:10] * 3, first=0, group=1, org=ORG + 1)
    leg._wide(shard, [1], 10, org=ORG + 1)
    withheld = HeadTerms(copy_sources=frozenset({str(WITHHELD)}))
    for query in rng.normal(size=(3, DIM)).astype(np.float32):
        for scope, docs in (
            (_scope(ANA), [*range(40), *range(50, 60)]),
            (_scope(BOB), list(range(60))),
            (_scope(BOB, terms=withheld), list(range(50))),
        ):
            found, ranked = await _truth(shard, query, scope)
            # Every row of the slice ranked: the 60 coded, and the erased version's.
            assert ranked == 61
            assert [int.from_bytes(k[1], "big") for k, _ in found] == _exact(vectors, query, docs)[
                :10
            ]
            for (ns, doc, version, chunk), score in found:
                n = int.from_bytes(doc, "big")
                assert (ns, version, chunk) == (NS, 100 + n, 0)
                iv = int8_of(vectors[n])
                want = float(dot(query, iv.values[None, :], np.asarray([iv.scale]))[0])
                assert score == pytest.approx(want, rel=1e-5, abs=1e-5)


@needs_ch
async def test_the_exact_top_10_is_found_among_the_rows_it_ranks(shard: Shard) -> None:
    rng = np.random.default_rng(13)
    vectors = rng.normal(size=(40, DIM)).astype(np.float32)
    # Docs 0-29 are bob's alone, 30-39 namespace-wide.
    leg._codes(shard, vectors[:30], first=0, group=2)
    leg._codes(shard, vectors[30:], first=30, group=1)
    leg._bitmaps(
        shard,
        [
            BitmapRow(BOB, NIL_SOURCE, (2,), 30),
            BitmapRow(PRINCIPAL_NAMESPACE, SRC, (1,), 10),
            BitmapRow(PRINCIPAL_ALL, SRC, (1, 2), 40),
        ],
    )
    query = rng.normal(size=DIM).astype(np.float32)
    best = _exact(vectors, query, list(range(40)))
    # The best 15 rows: ana reads those of them that are namespace-wide, best first, and
    # each row carries how many were ranked.
    found, ranked = await _truth(shard, query, _scope(ANA), rows=15)
    assert ranked == 15
    assert [int.from_bytes(k[1], "big") for k, _ in found] == [n for n in best[:15] if n >= 30]
    # Bob reads all 15, of which the best 10 come back.
    found, _ = await _truth(shard, query, _scope(BOB), rows=15)
    assert [int.from_bytes(k[1], "big") for k, _ in found] == best[:10]
    # A caller who reads nothing still learns how many were ranked.
    nobody = AccessScope(frozenset(), {NS: HeadTerms()}, frozenset())
    assert await _truth(shard, query, nobody, rows=15) == ([], 15)


@needs_ch
async def test_a_chunk_with_two_rows_is_ranked_once(shard: Shard) -> None:
    vectors = np.random.default_rng(12).normal(size=(12, DIM)).astype(np.float32)
    leg._codes(shard, vectors)
    # Doc 0 coded again in another list, its vector stored twice.
    leg._codes(shard, vectors[:1], list_=7)
    leg._wide(shard, [1], 13)
    found, ranked = await _truth(shard, vectors[0], _scope(), depth=12)
    keys = [k for k, _ in found]
    assert len(keys) == len(set(keys)) == 12
    assert ranked == 13


@needs_ch
async def test_the_exact_top_10_reads_around_the_cache_with_the_query_log_text_cut(
    shard: Shard,
) -> None:
    leg._codes(shard, np.ones((1, DIM), dtype=np.float32))
    leg._wide(shard, [1], 1)
    await _truth(shard, np.ones(DIM, dtype=np.float32), _scope())
    [(sql, sent)] = shard.sent
    assert sql.startswith("/* content:recall_truth */")
    assert sent == {**store.TRUTH_READ, "max_threads": 2, **LOG_TEXT_CUT}
    # A scan of the slice: none of the keyed-read settings.
    assert not set(sent) & set(ch.SHARD_KEYED_READ)


# The shard's vector tables on a filesystem cache over a local object store, as a Cloud
# service keeps them; the cache's path is under clickhouse-local's own.
_CACHED = """<clickhouse><storage_configuration>
<disks>
<blob><type>object_storage</type><object_storage_type>local_blob_storage</object_storage_type>
<metadata_type>local</metadata_type><path>{blob}/</path></blob>
<cached><type>cache</type><disk>blob</disk><path>fs_cache</path><max_size>64Mi</max_size>
<max_file_segment_size>16Mi</max_file_segment_size></cached>
</disks>
<policies><cached><volumes><main><disk>cached</disk></main></volumes></cached></policies>
</storage_configuration></clickhouse>
"""


class CachedShard(Shard):
    """A `Shard` whose `vectors` and `vector_codes` read through a filesystem cache."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.sent = []
        self.config = path / "cached.xml"
        self.config.write_text(_CACHED.format(blob=path / "blob"))
        ddl = [
            d.replace("\nSETTINGS ", "\nSETTINGS storage_policy = 'cached', ")
            if d.startswith(("CREATE TABLE vectors\n", "CREATE TABLE vector_codes\n"))
            else d
            for d in _content_ddl(*self.TABLES)
        ]
        self.run_all(["USE loom", *ddl])

    def run_all(self, setup: list[str]) -> list[dict[str, Any]]:
        return clickhouse_local.run(setup, "SELECT 1", path=self.path, config=self.config)

    def run(self, statement: str) -> None:
        self.run_all(["USE loom", statement])

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, settings: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.sent.append((sql, settings))
        return clickhouse_local.run(
            ["USE loom"], sql, params, path=self.path, settings=settings, config=self.config
        )

    def cached_after(
        self, sql: str, params: dict[str, Any], settings: dict[str, Any] | None
    ) -> int:
        """The cache's bytes after `sql` ran on an emptied cache, in one process: a new
        process reads each part's metadata through the cache as it loads the tables, in the
        background, so a read of each waits for that load before the cache is emptied."""
        loaded = [f"SELECT count() FROM {t} FORMAT Null" for t in ("vectors", "vector_codes")]
        [row] = clickhouse_local.run(
            ["USE loom", *loaded, "SYSTEM DROP FILESYSTEM CACHE", f"{sql} FORMAT Null"],
            "SELECT sum(downloaded_size) AS n FROM system.filesystem_cache",
            params,
            path=self.path,
            settings=settings,
            config=self.config,
        )
        return int(row["n"])


@needs_ch
async def test_the_exact_top_10_leaves_the_filesystem_cache_as_it_was(tmp_path: Path) -> None:
    shard = CachedShard(tmp_path)
    vectors = np.random.default_rng(14).normal(size=(200, DIM)).astype(np.float32)
    leg._codes(shard, vectors)
    leg._wide(shard, [1], 200)
    found, _ = await _truth(shard, vectors[0], _scope())
    assert len(found) == 10
    [(_, sent)] = shard.sent
    sql, params = store.truth_sql(ORG, NS, "m", vectors[0], _scope(), rows=1000, depth=10)
    assert shard.cached_after(sql, params, sent) == 0
    # The same statement without the setting fills the cache, as a search's reads do.
    assert shard.cached_after(sql, params, None) > 0


def _metering(shard: Shard, rows: Sequence[Mapping[str, Any]]) -> None:
    shard.insert("metering", [dict(r) for r in rows])


def _counts(
    hour: datetime, wanted: int, hits: int, probes: int, *, ns: int = NS, model: str = "m"
) -> list[dict[str, Any]]:
    names = {"org": "acme", "namespace": f"ns{ns}"}
    rows = store.recall_rows(ORG, ns, model, names, wanted=wanted, hits=hits, probes=probes)
    return [{**r, "hour": hour} for r in rows]


def _trained(shard: Shard, ns: int, model: str, lists: int, hours_ago: float) -> None:
    complete = store.complete_row(ORG, ns, model, 1, lists, 100)
    shard.insert("vector_centres", [{**complete, "ins_time": _hours_ago(hours_ago)}])


def _placed(shard: Shard, ns: int, state: str = "active") -> None:
    shard.insert(
        "placement",
        [
            {
                "org_id": ORG,
                "ns_id": ns,
                "generation": 1,
                "state": state,
                "cell": 0,
                "org": "acme",
                "namespace": f"ns{ns}",
            }
        ],
    )


def _hours_ago(n: float) -> datetime:
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0, tzinfo=None)
    return now - timedelta(hours=n)


@needs_ch
async def test_a_slices_window_counts_its_samples_since_its_last_training_or_raise(
    shard: Shard,
) -> None:
    for ns in (NS, NS + 1, NS + 2, NS + 3, NS + 5):
        _placed(shard, ns)
    _placed(shard, NS + 4, "dropped")
    # NS: two samples in the window, one before it.
    _metering(shard, _counts(_hours_ago(5), 10, 9, 12))
    _metering(shard, _counts(_hours_ago(2), 6, 6, 14))
    _metering(shard, _counts(_hours_ago(24 * 31), 10, 0, 50))
    # NS + 1: trained three hours ago, so the sample before it is left out.
    _metering(shard, _counts(_hours_ago(6), 10, 0, 20, ns=NS + 1))
    _metering(shard, _counts(_hours_ago(1), 10, 10, 20, ns=NS + 1))
    _trained(shard, NS + 1, "m", 4, 3)
    # NS + 2: raised three hours ago, the mark since cleared by a training.
    _metering(shard, _counts(_hours_ago(6), 10, 0, 20, ns=NS + 2))
    _metering(shard, _counts(_hours_ago(1), 10, 4, 30, ns=NS + 2))
    names = {"org": "acme", "namespace": f"ns{NS + 2}"}
    probes = store.probes_pass("m")
    mark = store.mark_row(ORG, NS + 2, names, probes, probes=30, ins_time=_hours_ago(3))
    shard.insert("pass_marks", [mark, {**mark, "cleared": 1}])
    # NS + 3: no sample since its training.
    _metering(shard, _counts(_hours_ago(9), 10, 0, 20, ns=NS + 3))
    _trained(shard, NS + 3, "m", 4, 2)
    # A dropped namespace is not judged.
    _metering(shard, _counts(_hours_ago(1), 10, 0, 20, ns=NS + 4))
    # NS + 5: the model a change of model builds, "n", trained after the serving one: its
    # training and a raise of its probes start no window of "m", and its own samples are a
    # window of their own.
    _trained(shard, NS + 5, "m", 8, 10)
    _trained(shard, NS + 5, "n", 6, 4)
    names = {"org": "acme", "namespace": f"ns{NS + 5}"}
    raised = store.mark_row(
        ORG, NS + 5, names, store.probes_pass("n"), probes=9, ins_time=_hours_ago(3)
    )
    shard.insert("pass_marks", [raised])
    _metering(shard, _counts(_hours_ago(5), 10, 7, 16, ns=NS + 5))
    _metering(shard, _counts(_hours_ago(1), 10, 8, 16, ns=NS + 5))
    _metering(shard, _counts(_hours_ago(1), 10, 2, 3, ns=NS + 5, model="n"))
    client: Any = shard
    found = await store.recall_windows(client, 30)
    assert found == [
        RecallWindow(ORG, NS, "acme", f"ns{NS}", "m", 2, 16, 15, 26, 0),
        RecallWindow(ORG, NS + 1, "acme", f"ns{NS + 1}", "m", 1, 10, 10, 20, 4),
        RecallWindow(ORG, NS + 2, "acme", f"ns{NS + 2}", "m", 1, 10, 4, 30, 0),
        RecallWindow(ORG, NS + 5, "acme", f"ns{NS + 5}", "m", 2, 20, 15, 32, 8),
        RecallWindow(ORG, NS + 5, "acme", f"ns{NS + 5}", "n", 1, 10, 2, 3, 6),
    ]
    [(sql, sent)] = shard.sent
    assert sql.startswith("/* content:recall_windows */") and sent is None


# -- the samples, on fakes ---------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _samples(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every search sampled, each test with no sample pending and no check running."""
    monkeypatch.setattr(settings, "content_recall_sample_share", 1.0)
    monkeypatch.setattr(settings, "content_recall_pending", 32)
    recall_check._pending.clear()
    token = request_id_var.set("req-1")
    yield
    request_id_var.reset(token)
    recall_check._pending.clear()


def _rescored(shard: int, ns: int, n: int, score: float) -> Rescored:
    candidate = Candidate(shard, ns, "m", n.to_bytes(16, "big"), 100 + n, 0, 0)
    return Rescored(candidate, score, False, 0)


QUERY = store.leg_query(np.ones(DIM, dtype=np.float32))
MIRROR_NS = 77


def _offer(slices: Mapping[int, Sequence[Slice]], rescored: Sequence[Rescored], **kw: Any) -> int:
    scope = AccessScope(frozenset({ANA}), {}, frozenset({NS, NS + 1}))
    names = {NS: "team", NS + 1: "docs", MIRROR_NS: "mirror"}
    return recall_check.offer("acme", ORG, slices, names, {"m": QUERY}, scope, rescored, **kw)


def _no_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recall_check, "_start", lambda: None)


async def test_a_sampled_search_keeps_each_slice_it_probed_with_what_it_rescored_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_check(monkeypatch)
    rescored = [_rescored(1, NS, n, 20.0 - n) for n in range(6)]
    rescored += [_rescored(2, NS + 1, n, 10.0 - n) for n in range(6)]
    slices = {
        1: [Slice(NS, "m", 9)],
        # A slice read whole and a mirror namespace's are not kept.
        2: [Slice(NS + 1, "m", 4), Slice(NS + 2, "m", 0), Slice(MIRROR_NS, "m", 5)],
    }
    shown = [UUID(int=5)]
    assert _offer(slices, rescored, shown=shown) == 2
    first, second = recall_check._pending
    assert (first.shard, first.org, first.namespace) == (1, "acme", "team")
    assert first.slice == slices[1][0]
    assert first.found == {_key(n) for n in range(6)}
    assert (second.shard, second.namespace, second.slice.probes) == (2, "docs", 4)
    assert second.found == {(NS + 1, n.to_bytes(16, "big"), 100 + n, 0) for n in range(6)}
    # The search's 10th best over both slices, and its query and access, held in memory.
    assert first.kth == second.kth == 7.0
    assert first.shown == frozenset(shown)
    assert np.array_equal(first.query, QUERY.vector)


async def test_a_search_not_chosen_marked_or_with_no_request_id_keeps_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_check(monkeypatch)
    slices = {1: [Slice(NS, "m", 9)]}
    monkeypatch.setattr(settings, "content_recall_sample_share", 0.0)
    assert _offer(slices, []) == 0
    monkeypatch.setattr(settings, "content_recall_sample_share", 1.0)
    monkeypatch.setattr(request_work, "mirror_marked", lambda: True)
    assert _offer(slices, []) == 0
    monkeypatch.setattr(request_work, "mirror_marked", lambda: False)
    request_id_var.set(None)
    assert _offer(slices, []) == 0
    assert not recall_check._pending


async def test_samples_past_the_pending_bound_are_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_check(monkeypatch)
    monkeypatch.setattr(settings, "content_recall_pending", 3)
    slices = {1: [Slice(NS, "m", 9)], 2: [Slice(NS + 1, "m", 4)]}
    assert _offer(slices, []) == 2
    assert _offer(slices, []) == 1
    assert _offer(slices, []) == 0
    assert recall_check.pending() == 3


async def test_a_full_queue_with_no_check_running_starts_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked: list[int] = []

    async def check(sample: recall_check.Sample) -> tuple[int, int]:
        checked.append(sample.slice.ns_id)
        return 0, 0

    monkeypatch.setattr(recall_check, "check", check)
    monkeypatch.setattr(settings, "content_recall_pending", 3)
    # One search over more probed slices than the bound, with no check running: the bound's
    # worth is kept and checked, and the rest left out.
    slices = {s: [Slice(NS, "m", 9)] for s in range(1, 6)}
    assert _offer(slices, []) == 3
    assert recall_check._checking is not None
    await recall_check._checking
    assert (checked, recall_check.pending()) == ([NS] * 3, 0)
    # A queue left full with no check running: nothing more is kept, and a check starts.
    checked.clear()
    recall_check._pending.extend(_sample() for _ in range(3))
    assert _offer(slices, []) == 0
    await recall_check._checking
    assert (checked, recall_check.pending()) == ([NS] * 3, 0)


class _Client:
    """A shard's client on one service: the statements it was sent, answered by marker,
    each one's deadline scope (0 for none), and the rows inserted."""

    def __init__(self, service: str, answers: Mapping[str, list[dict[str, Any]]] = {}) -> None:
        self.service = service
        self.answers = dict(answers)
        self.sent: list[tuple[str, Any, Any]] = []
        self.deadlines: list[float] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_all(
        self, sql: str, params: Any = None, settings: Any = None
    ) -> list[dict[str, Any]]:
        self.sent.append((sql, params, settings))
        self.deadlines.append(ch.statement_timeout_var.get())
        return next((rows for m, rows in self.answers.items() if sql.startswith(m)), [])

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted.append((table, rows))


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, int], _Client]:
    """Each shard's search and writer clients, made on first use; shard 3 answers nothing."""
    made: dict[tuple[str, int], _Client] = {}

    def client(service: str) -> Any:
        async def get(shard: int) -> _Client:
            if shard == 3:
                raise ConnectionError("shard 3 is down")
            return made.setdefault((service, shard), _Client(service))

        return get

    monkeypatch.setattr(content_directory, "search_client", client("search"))
    monkeypatch.setattr(content_directory, "writer_client", client("writer"))
    return made


TRUTH = "/* content:recall_truth */"
SLICES = "/* content:vector_slices */"


def _truth_rows(docs: Sequence[int], *, ranked: int = 100) -> list[dict[str, Any]]:
    """A truth statement's rows for readable `docs`, best first."""
    return [
        {
            "doc_key_hex": n.to_bytes(16, "big").hex(),
            "content_version": 100 + n,
            "chunk": 0,
            "score": 9.0 - i,
            "readable": 1,
            "ranked": ranked,
        }
        for i, n in enumerate(docs)
    ]


def _stats_rows(rows: int, readable: int) -> list[dict[str, Any]]:
    """A slice's plan statement's row: its code rows and the caller's readable ones."""
    return [
        {
            "ns_id": NS,
            "gens": [],
            "probes": 0,
            "cleared": 0,
            "rows": rows,
            "readable": readable,
            "unembedded": 0,
        }
    ]


async def test_each_sample_ranks_its_truth_on_the_search_service_and_counts_on_the_writer(
    services: dict[tuple[str, int], _Client],
) -> None:
    services[("search", 1)] = _Client(
        "search", {SLICES: _stats_rows(100, 100), TRUTH: _truth_rows(range(10))}
    )
    rescored = [_rescored(1, NS, n, 9.0 - n) for n in (0, 1, 2, 3, 4, 5, 6, 7, 8, 12)]
    slices = {3: [Slice(NS, "m", 9)], 1: [Slice(NS, "m", 9)], 2: [Slice(NS + 1, "m", 4)]}
    assert _offer(slices, rescored) == 3
    assert recall_check._checking is not None
    await recall_check._checking
    # Shard 1: the slice's plan read for the caller's share, then its exact top 10 within
    # the slice's best rows, against a search that found 9. The plan read keeps the read
    # class's deadline; the exact top 10, a scan of the slice, runs under its own.
    [(plan, _, _), (sql, params, sent)] = services[("search", 1)].sent
    assert plan.startswith(SLICES) and sql.startswith(TRUTH)
    assert (params["rows"], params["depth"]) == (settings.content_recall_truth_rows, 10)
    assert sent == {
        **store.TRUTH_READ,
        "max_threads": settings.content_recall_truth_threads,
        **LOG_TEXT_CUT,
    }
    assert services[("search", 1)].deadlines == [0, settings.content_recall_truth_seconds]
    [(table, rows)] = services[("writer", 1)].inserted
    assert table == "metering"
    assert {r["metric"]: r["value"] for r in rows} == {
        "recall_samples:m": 1,
        "recall_wanted:m": 10,
        "recall_hits:m": 9,
        "recall_probes:m": 9,
    }
    assert {(r["org_id"], r["ns_id"], r["org"], r["namespace"]) for r in rows} == {
        (ORG, NS, "acme", "team")
    }
    # Shard 3 failed and shard 2 ranked nothing: neither counted, and neither stopped the
    # others.
    assert ("writer", 2) not in services and ("writer", 3) not in services
    assert not recall_check._pending


def _sample(probes: int = 9) -> recall_check.Sample:
    scope = AccessScope(frozenset({ANA}), {}, frozenset({NS}))
    return recall_check.Sample(
        shard=1,
        org="acme",
        org_id=ORG,
        namespace="team",
        slice=Slice(NS, "m", probes),
        query=QUERY.vector,
        scope=scope,
        shown=frozenset(),
        found=frozenset(_key(n) for n in range(10)),
        kth=None,
    )


class _Slice:
    """A slice of `rows` rows, best first, the caller reading every `every`th, ranked by
    each truth statement up to its `rows` parameter."""

    def __init__(self, rows: int, every: int) -> None:
        self.rows, self.every = rows, every
        self.asked: list[int] = []

    async def truth(
        self, _client: Any, _sql: str, params: Mapping[str, Any], *, ns_id: int, threads: int
    ) -> tuple[list[tuple[vl.Key, float]], int]:
        self.asked.append(params["rows"])
        ranked = min(self.rows, params["rows"])
        readable = [n for n in range(ranked) if n % self.every == 0][: params["depth"]]
        return [(_key(n), -float(n)) for n in readable], ranked


@pytest.mark.parametrize(
    ("rows", "every", "counted"),
    [
        # Ten readable rows among those ranked: the search found 3 of them.
        (10_000, 4, (10, 3)),
        # A slice of fewer rows than are ranked: every row ranked, fewer than ten readable.
        (30, 4, (8, 3)),
        # A caller who reads too little to find ten among the rows ranked: not counted.
        (10_000, 1_000, (0, 0)),
    ],
)
async def test_the_exact_top_10_is_found_among_the_slices_best_rows_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
    services: dict[tuple[str, int], _Client],
    rows: int,
    every: int,
    counted: tuple[int, int],
) -> None:
    monkeypatch.setattr(settings, "content_recall_truth_rows", 5_000)
    services[("search", 1)] = _Client("search", {SLICES: _stats_rows(rows, rows // every)})
    fake = _Slice(rows, every)
    monkeypatch.setattr(store, "truth", fake.truth)
    assert await recall_check.check(_sample()) == counted
    assert fake.asked == [5_000]
    assert (("writer", 1) in services) == (counted != (0, 0))


async def test_a_caller_who_reads_nothing_of_the_slice_ranks_nothing(
    monkeypatch: pytest.MonkeyPatch, services: dict[tuple[str, int], _Client]
) -> None:
    services[("search", 1)] = _Client("search", {SLICES: _stats_rows(100, 0)})
    assert await recall_check.check(_sample()) == (0, 0)
    assert [sql[:27] for sql, _, _ in services[("search", 1)].sent] == [SLICES]
    assert ("writer", 1) not in services


class _Shards:
    """The daily pass's shards: each writer client's windows, and the marks it inserts."""

    def __init__(self, windows: Mapping[int, Sequence[RecallWindow]]) -> None:
        self.windows = windows
        self.clients = {s: _Client("writer") for s in windows}

    async def recall_windows(self, client: _Client, days: int) -> list[RecallWindow]:
        assert days == settings.content_recall_window_days
        found = next(s for s, c in self.clients.items() if c is client)
        if found == 3:
            raise ConnectionError("shard 3 is down")
        return list(self.windows[found])


@pytest.fixture
def daily(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """What the pass noted: each failure's type, and `idle`. Every namespace serves model
    "m" but `ns5`, which serves "n", and `ns6`, which the directory leaves out."""
    noted: list[str] = []
    monkeypatch.setattr(
        pass_context, "note_failure", lambda e, what="": noted.append(type(e).__name__)
    )
    monkeypatch.setattr(pass_context, "check_stop", lambda: None)
    monkeypatch.setattr(pass_context, "mark_idle", lambda: noted.append("idle"))

    async def refused() -> list[str]:
        return ["suspended"]

    async def resolve(org: str, names: Sequence[str]) -> content_directory.Resolution:
        def entry(name: str) -> content_directory.Entry:
            models = ("n", "m") if name == "ns5" else ("m",)
            return content_directory.Entry(org, name, ORG, 0, (), "active", 1, 1, models=models)

        placed = {n: entry(n) for n in names if n != "ns6"}
        return content_directory.Resolution(placed, ("ns6",) if "ns6" in names else ())

    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org not in refused)
    monkeypatch.setattr(content_directory, "resolve", resolve)
    yield noted


def _low(org: str, ns: int, probes: int = 240, model: str = "m") -> RecallWindow:
    return RecallWindow(ORG, ns, org, f"ns{ns}", model, 20, 200, 150, probes, 1000)


async def test_the_daily_pass_raises_each_slice_below_the_floor_and_no_other(
    monkeypatch: pytest.MonkeyPatch, daily: list[str]
) -> None:
    shards = _Shards(
        {
            1: [
                _low("acme", 1),
                RecallWindow(ORG, 2, "acme", "ns2", "m", 30, 300, 299, 300, 1000),
                # Too few samples to judge.
                RecallWindow(ORG, 7, "acme", "ns7", "m", 19, 190, 0, 300, 1000),
            ],
            # A suspended org's slice is not raised; a window of a model the namespace no
            # longer serves, or of a namespace the directory leaves out, is not judged, and
            # one of the model it serves gets that model's mark; a shard that answers
            # nothing is noted.
            2: [
                _low("suspended", 3),
                _low("acme", 4, probes=100),
                _low("acme", 5),
                _low("acme", 5, probes=60, model="n"),
                _low("acme", 6),
            ],
            3: [],
        }
    )
    monkeypatch.setattr(store, "recall_windows", shards.recall_windows)

    async def writer(shard: int) -> _Client:
        return shards.clients[shard]

    monkeypatch.setattr(content_directory, "writer_client", writer)
    result = await recall_check.adjust([1, 2, 3])
    assert result.as_dict() == {"judged": 5, "unjudged": 1, "raised": 3}
    marks = {
        s: [
            (table, r["ns_id"], r["pass"], r["probes"], r["namespace"])
            for table, rows in c.inserted
            for r in rows
        ]
        for s, c in shards.clients.items()
    }
    assert marks == {
        1: [("pass_marks", 1, "probes:m", 18, "ns1")],
        2: [("pass_marks", 4, "probes:m", 8, "ns4"), ("pass_marks", 5, "probes:n", 5, "ns5")],
        3: [],
    }
    assert daily == ["ConnectionError"]


@pytest.mark.parametrize(("floor", "raised"), [(0.9, 0), (0.95, 1)])
async def test_a_slice_is_raised_only_below_the_recall_floor(
    monkeypatch: pytest.MonkeyPatch, daily: list[str], floor: float, raised: int
) -> None:
    """Fails when a pass judges a slice by another floor than `content_recall_floor`: one
    whose samples found 92% is raised below 0.95 and left at 0.9."""
    monkeypatch.setattr(settings, "content_recall_floor", floor)
    shards = _Shards({1: [RecallWindow(ORG, 2, "acme", "ns2", "m", 30, 300, 276, 300, 1000)]})
    monkeypatch.setattr(store, "recall_windows", shards.recall_windows)

    async def writer(shard: int) -> _Client:
        return shards.clients[shard]

    monkeypatch.setattr(content_directory, "writer_client", writer)
    assert (await recall_check.adjust([1])).raised == raised


async def test_a_pass_that_raises_nothing_is_idle_and_a_shut_cell_gate_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, daily: list[str]
) -> None:
    shards = _Shards({1: [RecallWindow(ORG, 2, "acme", "ns2", "m", 30, 300, 299, 300, 1000)]})
    monkeypatch.setattr(store, "recall_windows", shards.recall_windows)

    async def writer(shard: int) -> _Client:
        return shards.clients[shard]

    monkeypatch.setattr(content_directory, "writer_client", writer)
    assert (await recall_check.adjust([1])).as_dict() == {"judged": 1, "unjudged": 0, "raised": 0}
    assert daily == ["idle"]

    async def shut() -> None:
        return None

    monkeypatch.setattr(org_registry, "work_refused", shut)
    assert (await recall_check.adjust([1])).as_dict() == {"judged": 0, "unjudged": 0, "raised": 0}
