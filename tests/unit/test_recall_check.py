"""The recall check of content vector search (server/knowledge/app/recall_check.py,
server/knowledge/domain/vector_lists.py, server/knowledge/store/vector_codes.py). Pure:
the choice by request id, what a slice's exact top 10 should have put in the search's top
10, and the probes a slice below the floor is raised to. On clickhouse-local: the exact top
10 ranks only the slice's rows the caller's bitmaps admit, by the int8 dot product, and a
slice's window counts only what came after its last training or raise. On fakes: what a
search offers and what is kept in memory, each check's statement on the search service
and its counts on the writer service, and the daily pass's marks.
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
from tests.unit import test_vector_leg as leg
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


def _window(samples: int, wanted: int, hits: int, probes: int) -> RecallWindow:
    return RecallWindow(ORG, NS, "acme", "team", samples, wanted, hits, probes)


@pytest.mark.parametrize(
    ("window", "raised"),
    [
        # Below the floor: the samples' mean probes, 12, times 1.5.
        (_window(20, 200, 180, 240), 18),
        (_window(25, 120, 100, 250), 15),
        # At the floor, too few samples, or nothing to judge: no raise.
        (_window(20, 200, 190, 240), None),
        (_window(19, 190, 10, 228), None),
        (_window(20, 0, 0, 240), None),
    ],
)
def test_a_slice_below_the_floor_is_raised_past_its_samples_mean_probes(
    window: RecallWindow, raised: int | None
) -> None:
    assert vl.raised_probes(window, floor=0.95, min_samples=20, growth=1.5) == raised


def test_a_raise_is_always_above_the_mean_probes() -> None:
    for probes in range(1, 200):
        w = _window(20, 200, 0, probes * 20)
        assert vl.raised_probes(w, floor=0.95, min_samples=20, growth=1.01) == math.ceil(
            probes * 1.01
        )


# -- the exact top 10 on clickhouse-local ----------------------------------------------------


class Shard(leg.Shard):
    TABLES = (*leg.Shard.TABLES, "metering", "placement")


@pytest.fixture
def shard(tmp_path: Path) -> Shard:
    return Shard(tmp_path)


def _scope(*principals: bytes, terms: HeadTerms | None = None) -> AccessScope:
    return AccessScope(frozenset(principals), {NS: terms or HeadTerms()}, frozenset({NS}))


async def _truth(
    shard: Shard, query: np.ndarray, scope: AccessScope, *, org: int = ORG, depth: int = 10
) -> list[tuple[vl.Key, float]]:
    sql, params = store.truth_sql(org, NS, "m", query, scope, depth=depth)
    client: Any = shard
    return await store.truth(client, sql, params)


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
            found = await _truth(shard, query, scope)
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
async def test_a_chunk_with_two_rows_is_ranked_once(shard: Shard) -> None:
    vectors = np.random.default_rng(12).normal(size=(12, DIM)).astype(np.float32)
    leg._codes(shard, vectors)
    # Doc 0 coded again in another list, its vector stored twice.
    leg._codes(shard, vectors[:1], list_=7)
    leg._wide(shard, [1], 13)
    found = await _truth(shard, vectors[0], _scope(), depth=12)
    keys = [k for k, _ in found]
    assert len(keys) == len(set(keys)) == 12


@needs_ch
async def test_the_exact_top_10_reads_around_the_cache_with_the_query_log_text_cut(
    shard: Shard,
) -> None:
    leg._codes(shard, np.ones((1, DIM), dtype=np.float32))
    leg._wide(shard, [1], 1)
    await _truth(shard, np.ones(DIM, dtype=np.float32), _scope())
    [(sql, sent)] = shard.sent
    assert sql.startswith("/* content:recall_truth */")
    assert sent == {**store.TRUTH_READ, **LOG_TEXT_CUT}
    # A scan of the slice: none of the keyed-read settings.
    assert not set(sent) & set(ch.SHARD_KEYED_READ)


def _metering(shard: Shard, rows: Sequence[Mapping[str, Any]]) -> None:
    shard.insert("metering", [dict(r) for r in rows])


def _counts(
    hour: datetime, wanted: int, hits: int, probes: int, *, ns: int = NS
) -> list[dict[str, Any]]:
    rows = store.recall_rows(
        ORG, ns, {"org": "acme", "namespace": f"ns{ns}"}, wanted=wanted, hits=hits, probes=probes
    )
    return [{**r, "hour": hour} for r in rows]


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
    for ns in (NS, NS + 1, NS + 2, NS + 3):
        _placed(shard, ns)
    _placed(shard, NS + 4, "dropped")
    # NS: two samples in the window, one before it.
    _metering(shard, _counts(_hours_ago(5), 10, 9, 12))
    _metering(shard, _counts(_hours_ago(2), 6, 6, 14))
    _metering(shard, _counts(_hours_ago(24 * 31), 10, 0, 50))
    # NS + 1: trained three hours ago, so the sample before it is left out.
    _metering(shard, _counts(_hours_ago(6), 10, 0, 20, ns=NS + 1))
    _metering(shard, _counts(_hours_ago(1), 10, 10, 20, ns=NS + 1))
    complete = store.complete_row(ORG, NS + 1, "m", 1, 4, 100)
    shard.insert("vector_centres", [{**complete, "ins_time": _hours_ago(3)}])
    # NS + 2: raised three hours ago, the mark since cleared by a training.
    _metering(shard, _counts(_hours_ago(6), 10, 0, 20, ns=NS + 2))
    _metering(shard, _counts(_hours_ago(1), 10, 4, 30, ns=NS + 2))
    names = {"org": "acme", "namespace": f"ns{NS + 2}"}
    mark = store.mark_row(ORG, NS + 2, names, store.PROBES, probes=30, ins_time=_hours_ago(3))
    shard.insert("pass_marks", [mark, {**mark, "cleared": 1}])
    # NS + 3: no sample since its training.
    _metering(shard, _counts(_hours_ago(9), 10, 0, 20, ns=NS + 3))
    complete = store.complete_row(ORG, NS + 3, "m", 1, 4, 100)
    shard.insert("vector_centres", [{**complete, "ins_time": _hours_ago(2)}])
    # A dropped namespace is not judged.
    _metering(shard, _counts(_hours_ago(1), 10, 0, 20, ns=NS + 4))
    client: Any = shard
    found = await store.recall_windows(client, 30)
    assert found == [
        RecallWindow(ORG, NS, "acme", f"ns{NS}", 2, 16, 15, 26),
        RecallWindow(ORG, NS + 1, "acme", f"ns{NS + 1}", 1, 10, 10, 20),
        RecallWindow(ORG, NS + 2, "acme", f"ns{NS + 2}", 1, 10, 4, 30),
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


class _Client:
    """A shard's client on one service: the statements it was sent and the rows inserted."""

    def __init__(self, service: str, rows: Sequence[Mapping[str, Any]] = ()) -> None:
        self.service = service
        self.rows = list(rows)
        self.sent: list[tuple[str, Any]] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_all(
        self, sql: str, params: Any = None, settings: Any = None
    ) -> list[dict[str, Any]]:
        self.sent.append((sql, settings))
        return self.rows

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


def _truth_rows(docs: Sequence[int]) -> list[dict[str, Any]]:
    """A truth statement's rows for `docs`, best first."""
    return [
        {
            "doc_key_hex": n.to_bytes(16, "big").hex(),
            "content_version": 100 + n,
            "chunk": 0,
            "score": 9.0 - i,
        }
        for i, n in enumerate(docs)
    ]


async def test_each_sample_ranks_its_truth_on_the_search_service_and_counts_on_the_writer(
    services: dict[tuple[str, int], _Client],
) -> None:
    services[("search", 1)] = _Client("search", _truth_rows(range(10)))
    rescored = [_rescored(1, NS, n, 9.0 - n) for n in (0, 1, 2, 3, 4, 5, 6, 7, 8, 12)]
    slices = {3: [Slice(NS, "m", 9)], 1: [Slice(NS, "m", 9)], 2: [Slice(NS + 1, "m", 4)]}
    assert _offer(slices, rescored) == 3
    assert recall_check._checking is not None
    await recall_check._checking
    # Shard 1: its exact top 10 against a search that found 9 of them.
    [(sql, sent)] = services[("search", 1)].sent
    assert sql.startswith("/* content:recall_truth */")
    assert sent == {**store.TRUTH_READ, **LOG_TEXT_CUT}
    [(table, rows)] = services[("writer", 1)].inserted
    assert table == "metering"
    assert {r["metric"]: r["value"] for r in rows} == {
        store.RECALL_SAMPLES: 1,
        store.RECALL_WANTED: 10,
        store.RECALL_HITS: 9,
        store.RECALL_PROBES: 9,
    }
    assert {(r["org_id"], r["ns_id"], r["org"], r["namespace"]) for r in rows} == {
        (ORG, NS, "acme", "team")
    }
    # Shard 3 failed and shard 2 ranked nothing: neither counted, and neither stopped the
    # others.
    assert ("writer", 2) not in services and ("writer", 3) not in services
    assert not recall_check._pending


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
    """What the pass noted: each failure's type, and `idle`."""
    noted: list[str] = []
    monkeypatch.setattr(
        pass_context, "note_failure", lambda e, what="": noted.append(type(e).__name__)
    )
    monkeypatch.setattr(pass_context, "check_stop", lambda: None)
    monkeypatch.setattr(pass_context, "mark_idle", lambda: noted.append("idle"))

    async def refused() -> list[str]:
        return ["suspended"]

    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org not in refused)
    yield noted


def _low(org: str, ns: int, probes: int = 240) -> RecallWindow:
    return RecallWindow(ORG, ns, org, f"ns{ns}", 20, 200, 150, probes)


async def test_the_daily_pass_raises_each_slice_below_the_floor_and_no_other(
    monkeypatch: pytest.MonkeyPatch, daily: list[str]
) -> None:
    shards = _Shards(
        {
            1: [_low("acme", 1), RecallWindow(ORG, 2, "acme", "ns2", 30, 300, 299, 300)],
            # A suspended org's slice is not raised; a shard that answers nothing is noted.
            2: [_low("suspended", 3), _low("acme", 4, probes=100)],
            3: [],
        }
    )
    monkeypatch.setattr(store, "recall_windows", shards.recall_windows)

    async def writer(shard: int) -> _Client:
        return shards.clients[shard]

    monkeypatch.setattr(content_directory, "writer_client", writer)
    result = await recall_check.adjust([1, 2, 3])
    assert result.as_dict() == {"judged": 4, "raised": 2}
    marks = {
        s: [
            (table, r["ns_id"], r["pass"], r["probes"], r["namespace"])
            for table, rows in c.inserted
            for r in rows
        ]
        for s, c in shards.clients.items()
    }
    assert marks == {
        1: [("pass_marks", 1, "probes", 18, "ns1")],
        2: [("pass_marks", 4, "probes", 8, "ns4")],
        3: [],
    }
    assert daily == ["ConnectionError"]


async def test_a_pass_that_raises_nothing_is_idle_and_a_shut_cell_gate_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, daily: list[str]
) -> None:
    shards = _Shards({1: [RecallWindow(ORG, 2, "acme", "ns2", 30, 300, 299, 300)]})
    monkeypatch.setattr(store, "recall_windows", shards.recall_windows)

    async def writer(shard: int) -> _Client:
        return shards.clients[shard]

    monkeypatch.setattr(content_directory, "writer_client", writer)
    assert (await recall_check.adjust([1])).as_dict() == {"judged": 1, "raised": 0}
    assert daily == ["idle"]

    async def shut() -> None:
        return None

    monkeypatch.setattr(org_registry, "work_refused", shut)
    assert (await recall_check.adjust([1])).as_dict() == {"judged": 0, "raised": 0}
