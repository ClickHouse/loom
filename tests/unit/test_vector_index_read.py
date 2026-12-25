"""A document vector search through a namespace's vector index
(`server/knowledge/app/vector_index_read.py`): which namespaces a request reads through
their index, the candidate statement and the keyed read, the filtered read and its
refill, the fallback to the scan, and what the answer says ranked it.

A defect these fail on: a search that reads an index no fresh `ready` row vouches for,
one of another reset, model or width, or one stamped before a process below the
migration beat; an oversized, past-time or brute-force request sent to an index, or a
filtered one whose filters keep too few of its rows; a graph read that asks for more
candidates than the ceiling, or that the engine's cap would turn into a scan; a filtered
read that is refilled more than once, past the rescoring bound or by reading again the
keys it read, or served short, or that names `filtered` when only label removals
filtered it; label removals weighed by anything but a count of the chunk rows they
leave; a retired version sent to the keyed read; a short page
served as whole; a failed or slow index read that fails the search or is tried again at
once; two lists merged out of distance order; an answer that does not name the method
or the reason; a fallback counted against a provider; a distance that differs between
the two tables; an index that lost rows since its build counted them served as a whole
page; a rescoring bound checked for fewer candidates than the read asks for, or raised
by removals that were not read; a fleet read for every org; and a graph read before
every replica has loaded it, or a slow graph read named anything but `cold`.
"""

from __future__ import annotations

import dataclasses
import json
import math
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.ch import sequential_reads_var
from server.core.errors import BackendTimeoutError
from server.core.past_time import record_bound_ns
from server.core.read_envelope import VectorLeg
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods, warm
from server.core.vectors.index import state as index_state
from server.knowledge.app import search, vector_index_read
from server.knowledge.app.search import HybridSearchQuery, hybrid_search
from server.knowledge.domain import vector_index as docs
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.docset import DocSetFilter
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.observability import degradations, provider_health
from server.settings import settings as live
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.clock_fake import ManualClock

ORG, MODEL, WIDTH = "acme", "m", 8
S = index_state.sql(DOCUMENT_INDEX)
NOTE = "knowledge: vector_index_fallback ({})"
# The path a namespace whose graph does not serve a read takes.
SCAN = methods.class_scan("documents")
# The cluster's one replica, started at its clock's 100 s, and the build's warm-up of a
# graph on it at 200 s.
REPLICA = warm.ReplicaStart("ch-1", 100.0)
WARMED = {"ch-1": {"at": 200.0, "cold": False}}


def _state(namespace: str = "docs", *, detail: dict[str, Any] | None = None, **over: Any):
    """A namespace's state as the search reads it: `hnsw`, with a `ready` row of the
    newest reset, the model and the width, written twenty seconds ago, whose graphs the
    one replica has loaded."""
    held = {"reset": 7, "model": MODEL, "width": WIDTH, "estimate": 2560, vi.WARM: WARMED}
    held |= detail or {}
    row = {
        "org": ORG,
        "namespace": namespace,
        "method": vi.HNSW,
        "method_age_ms": 3_600_000,
        "reset": 7,
        "reset_pending": 0,
        "build": vi.READY,
        "build_age_ms": 20_000,
        "build_detail": json.dumps(held),
        **over,
    }
    return vi.index_state(row)


class _CH:
    """Answers the filter count, the candidate statement, the keyed read and the scan,
    and records each with its parameters and settings."""

    def __init__(
        self,
        *,
        candidates: list[dict[str, Any]] | None = None,
        live: list[tuple[str, str, int, int]] | None = None,
        scan: list[dict[str, Any]] | None = None,
        candidate_error: Exception | None = None,
        matches: int = 0,
    ) -> None:
        self.candidates = candidates or []
        self.live = live
        self.scan = scan or []
        self.candidate_error = candidate_error
        self.matches = matches
        self.calls: list[tuple[str, str, dict[str, Any], dict[str, Any] | None]] = []

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        params = params or {}
        if sql.startswith("SELECT count() AS n FROM loom.chunks"):
            self.calls.append(("count", sql, params, settings))
            return [{"n": self.matches}]
        if "FROM loom.chunk_vectors" in sql:
            self.calls.append(("candidates", sql, params, settings))
            if self.candidate_error is not None:
                raise self.candidate_error
            return self.candidates[: params["c"]]
        if "IN {keys:" in sql:
            self.calls.append(("keyed", sql, params, settings))
            held = params["keys"] if self.live is None else self.live
            return [_chunk(*key) for key in params["keys"] if key in held]
        self.calls.append(("scan", sql, params, settings))
        rows = [r for r in self.scan if r["namespace"] in params["nss"]]
        return sorted(rows, key=lambda r: r["distance"])[: params["top_k"]]

    def kinds(self) -> list[str]:
        return [kind for kind, *_ in self.calls]

    def of(self, kind: str) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
        (found,) = [call[1:] for call in self.calls if call[0] == kind]
        return found


def _chunk(namespace: str, uri: str, idx: int = 0, version: int = 1) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_uri": uri,
        "chunk_idx": idx,
        "doc_version": version,
        "revision": 0,
        "content": f"text of {uri}",
        "context": "",
        "tags": [],
        "chunk_metadata": "{}",
        "ingested_at": None,
        "agent": "writer",
        "session_id": "-",
        "source_class": "asserted",
    }


def _candidate(uri: str, distance: float, *, namespace: str = "docs", retired: int = 0, v: int = 1):
    return {
        "namespace": namespace,
        "source_uri": uri,
        "chunk_idx": 0,
        "doc_version": v,
        "distance": distance,
        "retired": retired,
    }


def _scanned(uri: str, distance: float, namespace: str = "docs") -> dict[str, Any]:
    return {**_chunk(namespace, uri), "distance": distance}


def _q(**over: Any) -> HybridSearchQuery:
    base: dict[str, Any] = {
        "org": ORG,
        "namespaces": ("docs",),
        "embedding_model": MODEL,
        "query_vec": [0.5] * WIDTH,
        "top_k": 10,
    }
    return HybridSearchQuery(**{**base, **over})


@pytest.fixture
def replicas(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The replicas `warm.replicas` answers: the one replica, or what a test puts here
    (`None`: the read failed)."""
    held: list[Any] = [(REPLICA,)]

    async def read(*, ch: Any = None) -> Any:
        return held[0]

    monkeypatch.setattr(warm, "replicas", read)
    return held


@pytest.fixture(autouse=True)
def _clean(replicas: list[Any]) -> Any:
    index_state.reset_cache()
    vector_index_read.reset_skips()
    degradations.begin()
    yield
    index_state.reset_cache()
    vector_index_read.reset_skips()
    degradations.begin()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    return clock


def _slots(*states: vi.IndexState) -> index_state._State:
    """The org's state rows as the method of a namespace is read from them: its `method`
    and `build` slots."""
    rows = [
        {"namespace": s.namespace, "slot": slot, "value": value}
        for s in states
        for slot, value in (("method", s.method), ("build", s.build))
    ]
    return index_state._State(rows, frozenset(s.namespace for s in states), WIDTH)


def _hold(*states: vi.IndexState, below_age_ms: int = 10**12, read_ago_s: float = 0.0) -> None:
    """Put the org's state in the process's caches, as a read `read_ago_s` ago found it."""
    now = time.monotonic()
    index_state._cache[(DOCUMENT_INDEX, ORG)] = (math.inf, _slots(*states))
    index_state._fleet[DOCUMENT_INDEX] = (now, below_age_ms)
    index_state._verified[(DOCUMENT_INDEX, ORG)] = index_state.Verified(
        {s.namespace: s for s in states}, below_age_ms, now - read_ago_s
    )


async def _search(q: HybridSearchQuery, ch: _CH) -> tuple[list[Any], vector_index_read.Report]:
    with vector_index_read.reporting() as report:
        hits = await hybrid_search(q, ch=ch)  # type: ignore[arg-type]
    return hits, report


async def test_a_ready_stamped_namespace_is_read_through_the_index(clock: ManualClock) -> None:
    """The leg issues the candidate statement and then the keyed read on `loom.chunks`,
    and returns the rows in distance order, each with the candidate's distance."""
    _hold(_state())
    near = [_candidate("doc://b", 0.1), _candidate("doc://c", 0.2), _candidate("doc://a", 0.3)]
    ch = _CH(candidates=near)

    hits, report = await _search(_q(), ch)

    assert ch.kinds() == ["candidates", "keyed"]
    sql, params, settings = ch.of("candidates")
    assert "ORDER BY distance ASC LIMIT {c:UInt32}" in sql
    assert params == {"org": ORG, "idx": ["docs"], "model": MODEL, "q": [0.5] * WIDTH, "c": 80}
    assert settings == {
        "vector_search_with_rescoring": 1,
        "hnsw_candidate_list_size_for_search": 256,
        "max_limit_for_vector_search_queries": 80,
        "max_execution_time": 1.0,
        "timeout_overflow_mode": "throw",
    }
    sql, params, _ = ch.of("keyed")
    assert "FROM loom.chunks WHERE org = {org:String} AND (namespace = {ls_t0:String})" in sql
    assert "embedding_dim > 0" in sql and "loom.chunk_supersessions" in sql
    assert params["org"] == ORG and params["ls_t0"] == "docs" and params["model"] == MODEL
    assert params["keys"] == sorted(("docs", f"doc://{d}", 0, 1) for d in "abc")
    assert "q" not in params and "top_k" not in params
    assert [(h.source_uri, h.distance) for h in hits] == [
        ("doc://b", 0.1),
        ("doc://c", 0.2),
        ("doc://a", 0.3),
    ]
    assert hits[0].score == pytest.approx(0.9) and hits[0].content == "text of doc://b"
    assert report.vector_methods() == ["hnsw"] and report.vector_index_skipped() == []
    assert degradations.current() == []


async def test_an_unread_state_takes_the_scan_and_says_brute_force() -> None:
    """With no state to read, a search is the one statement on `loom.chunks`, and no
    reason: the scan is the method an unread state serves."""
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    hits, report = await _search(_q(), ch)

    assert ch.kinds() == ["scan"] and [h.source_uri for h in hits] == ["doc://a"]
    assert report.vector_methods() == ["brute_force"] and report.vector_index_skipped() == []


@pytest.mark.parametrize("codes", [True, False])
async def test_the_scan_is_named_as_it_reads(monkeypatch: pytest.MonkeyPatch, codes: bool) -> None:
    """The scan reads codes first only where they apply: with the codes switched off it
    sends none, and the answer names it `exact`, not the class's `codes_first`."""
    monkeypatch.setattr(live, "vector_search_quantized_codes", codes)
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    _hits, report = await _search(_q(), ch)

    sql, _params, _settings = ch.of("scan")
    method = SCAN if codes else "exact"
    assert ("vector_search_use_quantized_codes" in sql) == (method == "codes_first")
    assert report.ranked == {"docs": method}


async def test_a_namespace_with_no_method_row_takes_the_class_default(clock: ManualClock) -> None:
    """A namespace the state holds no row of takes `vector_method_default_documents`:
    `hnsw`, for which no build begins without a `method` row, so the scan ranks it and
    names no reason."""
    _hold(_state("wiki"))
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    _hits, report = await _search(_q(), ch)

    assert ch.kinds() == ["scan"] and report.ranked == {"docs": SCAN}
    assert report.vector_index_skipped() == []


async def test_a_leg_outside_a_report_records_nothing_and_notes_nothing(clock: ManualClock) -> None:
    """A caller that keeps no report gets the leg and no note in its answer."""
    _hold(_state(build_age_ms=700_000))
    await hybrid_search(_q(), ch=_CH(scan=[_scanned("doc://a", 0.4)]))  # type: ignore[arg-type]
    assert degradations.current() == []


@pytest.mark.parametrize(
    ("over", "below_age_ms", "read_ago_s", "reason"),
    [
        ({"build": vi.BUILDING}, 10**12, 0.0, "building"),
        ({"build": vi.FAILED}, 10**12, 0.0, "building"),
        ({"reset": 8}, 10**12, 0.0, "building"),  # the row names an older reset
        ({"reset_pending": 1}, 10**12, 0.0, "building"),
        ({"detail": {"model": "another"}}, 10**12, 0.0, "building"),
        ({"detail": {"width": WIDTH * 2}}, 10**12, 0.0, "building"),
        ({"build_age_ms": 600_001}, 10**12, 0.0, "unverified"),
        ({"build_age_ms": 590_000}, 10**12, 20.0, "unverified"),  # stale since it was read
        ({}, 10_000, 0.0, "unverified"),  # a process below the migration beat after it
    ],
)
async def test_an_index_no_row_vouches_for_is_not_read(
    clock: ManualClock, over: dict[str, Any], below_age_ms: int, read_ago_s: float, reason: str
) -> None:
    """The search is the scan, the answer names the namespace and the reason, and only
    `unverified` is noted in `degraded`."""
    _hold(_state(**over), below_age_ms=below_age_ms, read_ago_s=read_ago_s)
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    hits, report = await _search(_q(), ch)

    assert ch.kinds() == ["scan"] and [h.source_uri for h in hits] == ["doc://a"]
    assert report.vector_methods() == ["brute_force"]
    assert report.vector_index_skipped() == [("docs", reason)]
    noted = [NOTE.format(reason)] if reason == "unverified" else []
    assert degradations.current() == noted


async def test_a_stamp_at_the_edge_of_ten_minutes_is_still_read(clock: ManualClock) -> None:
    _hold(_state(build_age_ms=600_000))
    _hits, report = await _search(_q(), _CH(candidates=[_candidate("doc://a", 0.1)]))
    assert report.vector_methods() == ["hnsw"]


async def test_an_unreadable_fleet_is_a_scan_that_says_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail closed: the method is `hnsw` and the fleet cannot be read, so no index is."""
    index_state._cache[(DOCUMENT_INDEX, ORG)] = (math.inf, _slots(_state()))

    async def unreadable(*_: Any, **__: Any) -> Any:
        raise ConnectionError("no fleet")

    monkeypatch.setattr(index_state.instances, "read_below", unreadable)
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    _hits, report = await _search(_q(), ch)

    assert ch.kinds() == ["scan"] and report.vector_index_skipped() == [("docs", "unverified")]
    assert degradations.current() == [NOTE.format("unverified")]


async def test_the_search_state_is_read_once_and_kept(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """The fleet is read once for the process and each org's state once, the beat
    before the states, with the first searches of a cache period; a later search reads
    neither. Once the period has passed the next search reads the fleet again, and each
    org's state with its own next search: no state outlasts the beat it was read
    beside."""
    orgs = (ORG, "another-org")
    for org in orgs:
        index_state._cache[(DOCUMENT_INDEX, org)] = (math.inf, _slots(_state(org=org)))
    reads: list[str] = []

    async def below(_ch: Any, migration: int) -> tuple[int, bool]:
        reads.append(f"below {migration}")
        return 10**12, False

    async def states(spec: vi.IndexSpec, org: str) -> list[vi.IndexState]:
        # a `building` row or a reset another replica just took is in the read
        assert sequential_reads_var.get()
        reads.append(f"states {org}")
        return [_state(org=org)]

    async def searched(org: str) -> None:
        ch = _CH(candidates=[_candidate("doc://a", 0.1)])
        _hits, report = await _search(_q(org=org), ch)
        assert report.vector_methods() == ["hnsw"]

    monkeypatch.setattr(index_state.instances, "read_below", below)
    monkeypatch.setattr(index_state, "org_build_states", states)
    fleet = f"below {DOCUMENT_INDEX.migration}"
    for _ in range(2):
        for org in orgs:
            await searched(org)
    assert reads == [fleet, f"states {ORG}", "states another-org"]

    clock.advance(vi.STATE_CACHE_SECONDS - 1)
    await searched(ORG)
    assert len(reads) == 3
    clock.advance(1)
    await searched("another-org")
    await searched("another-org")
    assert reads[3:] == [fleet, "states another-org"]
    await searched(ORG)
    assert reads[5:] == [f"states {ORG}"]


# Every field of the query: a filter on the chunks, or named here as none.
_NOT_A_FILTER = {
    "org",
    "namespaces",
    "embedding_model",
    "query_vec",
    "top_k",
    "tags_every",  # narrows only a search that names `tags`
    "keys",
    "tokens",
    "idfs",
    "avgdl",
    "recent",
    "after",
    "brute_force",
    "rows_after_fusion",  # when the lexical leg's rows are read; the vector leg reads its own
    "include_hidden",  # widens the scope past what an index holds: scanned, as a filter is
    "literals",  # the literal leg's terms: that leg is a scan of its own, the others read none
    "literal_leg",  # marks the literal leg's scan, which reads no vector index
}
_FILTERS: dict[str, Any] = {
    "tags": ["policy"],
    "exclude_tags": ["draft"],
    "since_seconds": 3600,
    "dated": DateRange(datetime(2020, 1, 1, tzinfo=UTC), None),
    "uri_prefixes": ["doc://a"],
    "session_ids": ["s-1"],
    "source_classes": ["asserted"],
    "formats": ["sql"],
    "block_types": ["paragraph"],
    "shared_only": True,
    "every_token": ["policy"],
    "docset": DocSetFilter(contains="policy excerpt"),
    "record_ns": record_bound_ns(datetime(2020, 1, 1, tzinfo=UTC)),
}


def _narrows(q: HybridSearchQuery) -> bool:
    """Whether the plan holds the request against an index: a reason of the request
    itself, or a filter it counts."""
    return bool(vector_index_read._request_reason(q) or search._filters(q)[0])


def test_every_field_of_the_query_is_a_filter_or_named_as_none() -> None:
    """A field added to the query is classified here before an index serves it: a
    filter the index read does not know would be applied after the graph."""
    fields = {f.name for f in dataclasses.fields(HybridSearchQuery)}
    assert fields == _NOT_A_FILTER | set(_FILTERS)
    assert not _narrows(_q())
    for name, value in _FILTERS.items():
        assert _narrows(_q(**{name: value})), name
    # The literal leg's own scan filters on its terms; it never reads an index.
    assert _narrows(_q(literals=("X",), literal_leg=True))


@pytest.mark.parametrize(
    ("over", "method", "reason"),
    [
        ({"brute_force": True}, "exact", "requested"),
        ({"include_hidden": True}, SCAN, "filtered"),
        ({"record_ns": _FILTERS["record_ns"]}, SCAN, "version_resolved"),
        ({"top_k": 126}, SCAN, "page_size"),
    ],
)
async def test_a_request_the_index_cannot_answer_is_scanned(
    clock: ManualClock, over: dict[str, Any], method: str, reason: str
) -> None:
    """A request for brute force (the exact scan), a read of hidden passages (which no
    index holds), a read at a past time and a page over 125 rows are answered by the
    scan, with the reason and no note: that is how the method works. None of them
    counts a filter."""
    _hold(_state(detail={"rows": 1000}))
    ch = _CH(scan=[_scanned("doc://a", 0.4)], matches=1000)

    _hits, report = await _search(_q(**over), ch)

    assert ch.kinds() == ["scan"]
    assert report.ranked == {"docs": method} and report.vector_methods() == ["brute_force"]
    assert report.vector_index_skipped() == [("docs", reason)]
    assert degradations.current() == []


@pytest.mark.parametrize(
    ("name", "value"), [(name, value) for name, value in _FILTERS.items() if name != "record_ns"]
)
async def test_a_filter_that_keeps_too_few_rows_is_scanned(
    clock: ManualClock, name: str, value: Any
) -> None:
    """Each filter is counted against the rows the build counted; one that keeps less
    than `vector_filter_postfilter_min_share` of them is answered by the scan, named
    `filtered`. The count stops at its time limit and reads no graph."""
    _hold(_state(detail={"rows": 1000}))
    ch = _CH(scan=[_scanned("doc://a", 0.4)], matches=299)

    _hits, report = await _search(_q(**{name: value}), ch)

    assert ch.kinds() == ["count", "scan"]
    sql, params, settings = ch.of("count")
    assert "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}" in sql
    assert "hidden = 0" in sql and (params["org"], params["ns"]) == (ORG, "docs")
    assert settings is not None
    assert (settings["max_execution_time"], settings["timeout_overflow_mode"]) == (0.25, "break")
    assert report.ranked == {"docs": SCAN} and report.vector_index_skipped() == [
        ("docs", "filtered")
    ]
    assert degradations.current() == []


async def test_a_filter_count_is_kept_for_the_searches_that_send_the_same_filters(
    clock: ManualClock,
) -> None:
    """A second search with the same filter and values reads no count; another value
    is counted again."""
    _hold(_state(detail={"rows": 1000}))
    for tags in (["policy"], ["policy"], ["draft"]):
        await _search(_q(tags=tags), _CH(scan=[_scanned("doc://a", 0.4)], matches=10))
    ch = _CH(scan=[_scanned("doc://a", 0.4)], matches=10)
    await _search(_q(tags=["draft"]), ch)
    assert ch.kinds() == ["scan"]
    ch = _CH(scan=[_scanned("doc://a", 0.4)], matches=10)
    await _search(_q(tags=["other"]), ch)
    assert ch.kinds() == ["count", "scan"]


def _filtered_index(live: int) -> _CH:
    """A namespace of 1,000 index rows whose filter keeps half of them, of which the
    `live` nearest pass the keyed read."""
    near = [_candidate(f"doc://{n:04d}", n / 10_000) for n in range(1000)]
    keep = [("docs", f"doc://{n:04d}", 0, 1) for n in range(live)]
    return _CH(candidates=near, live=keep, scan=[_scanned("doc://s", 0.5)], matches=500)


async def test_a_filtered_read_takes_more_candidates_and_its_filters_on_the_keyed_read(
    clock: ManualClock,
) -> None:
    """A filter that keeps half the rows sends the read to the graph with
    `vector_filter_fetch_multiplier` times its candidates, and the keyed read takes the
    filter and the keys the share needs: the page and its spares, divided by it."""
    _hold(_state(detail={"rows": 1000}))
    ch = _filtered_index(live=1000)

    hits, report = await _search(_q(tags=["policy"]), ch)

    assert ch.kinds() == ["count", "candidates", "keyed"]
    _sql, params, settings = ch.of("candidates")
    assert params["c"] == 800 and settings is not None
    assert settings["hnsw_candidate_list_size_for_search"] == 800
    sql, params, _settings = ch.of("keyed")
    assert "tags" in sql and len(params["keys"]) == (10 + docs.CANDIDATE_SPARE_KEYS) * 2
    assert len(hits) == 10 and report.ranked == {"docs": "hnsw"}
    assert report.vector_index_skipped() == []


async def test_a_filtered_read_past_the_ceiling_is_cut(clock: ManualClock) -> None:
    """No graph read asks for more candidates than `vector_index_candidate_ceiling`: a
    filtered read of 30 rows wants 2,400 and asks for 1,000, the engine's own cap sent
    beside them."""
    _hold(_state(detail={"rows": 1000}))
    ch = _filtered_index(live=1000)

    _hits, report = await _search(_q(tags=["policy"], top_k=30), ch)

    _sql, params, settings = ch.of("candidates")
    assert params["c"] == 1000 and settings is not None
    assert settings["max_limit_for_vector_search_queries"] == 1000
    assert report.ranked == {"docs": "hnsw"}


async def test_a_short_filtered_page_is_refilled_once_then_scanned(clock: ManualClock) -> None:
    """A filtered read whose keys leave the page short reads the rest of its candidates,
    then asks the graph once more at the ceiling; still short, the namespace takes its
    scan, named `filtered`, with no note and no skip of its index."""
    _hold(_state(detail={"rows": 1000}))
    ch = _filtered_index(live=3)

    hits, report = await _search(_q(tags=["policy"]), ch)

    assert [params["c"] for kind, _sql, params, _s in ch.calls if kind == "candidates"] == [
        800,
        1000,
    ]
    assert ch.kinds()[-1] == "scan" and [h.source_uri for h in hits] == ["doc://s"]
    assert report.ranked == {"docs": SCAN} and report.vector_index_skipped() == [
        ("docs", "filtered")
    ]
    assert degradations.current() == [] and len(vector_index_read._skips) == 0


@pytest.mark.parametrize(
    ("scope", "asked"),
    [
        (label_scope.LabelScope(targets=("docs",), unheld={"docs": ("acme/private",)}), 800),
        (label_scope.LabelScope(targets=("docs",), summary_unread=True), 80),
    ],
    ids=["half_hidden", "summary_unread"],
)
async def test_a_page_label_removals_leave_short_is_scanned_as_permission(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, asked: int
) -> None:
    """A request with no filter whose label removals leave half the chunk rows, by a
    count under the label predicate, reads the graph post-filtered under it, at ten times
    its candidates; removals that were not read name no entry to count and read it at
    its own. A page that stays short at the ceiling falls to the scan, named
    `permission`, with no note and no skip of its index."""

    async def scoped(org: str, targets: Any) -> label_scope.LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "scope", scoped)
    _hold(_state(detail={"rows": 1000}))
    ch = _filtered_index(live=3)

    hits, report = await _search(_q(), ch)

    counts = [sql for kind, sql, _params, _s in ch.calls if kind == "count"]
    assert len(counts) == len(scope.unheld)
    assert all("NOT hasAny(reach_removed, {kept_u0:Array(String)})" in sql for sql in counts)
    assert [params["c"] for kind, _sql, params, _s in ch.calls if kind == "candidates"] == [
        asked,
        1000,
    ]
    assert ch.kinds()[-1] == "scan" and [h.source_uri for h in hits] == ["doc://s"]
    assert report.ranked == {"docs": SCAN} and report.vector_index_skipped() == [
        ("docs", "permission")
    ]
    assert degradations.current() == [] and len(vector_index_read._skips) == 0


async def test_a_refill_that_fills_the_page_serves_it(clock: ManualClock) -> None:
    """The refill's page is whole when it is full: the graph serves it."""
    _hold(_state(detail={"rows": 1000}))
    near = [_candidate(f"doc://{n:04d}", n / 10_000) for n in range(1000)]
    keep = [("docs", f"doc://{n:04d}", 0, 1) for n in range(900, 1000)]
    ch = _CH(candidates=near, live=keep, matches=500)

    hits, report = await _search(_q(tags=["policy"]), ch)

    assert ch.kinds().count("candidates") == 2 and "scan" not in ch.kinds()
    assert [h.source_uri for h in hits] == [f"doc://{n:04d}" for n in range(900, 910)]
    assert report.ranked == {"docs": "hnsw"} and report.vector_index_skipped() == []
    # The refill reads only the 200 keys the first read did not.
    keyed = [
        key for kind, _sql, params, _s in ch.calls if kind == "keyed" for key in params["keys"]
    ]
    assert len(keyed) == len(set(keyed)) == 1000


async def test_a_refill_past_the_rescoring_bound_falls_to_the_scan_at_once(
    clock: ManualClock,
) -> None:
    """A filtered read whose planned candidates stay under the rescoring bound is not
    refilled where the ceiling would pass it: an estimate of 7,000 rescores 35,000 rows
    at 800 candidates and 43,750 at 1,000, so its short page falls to the scan, named
    `filtered`, after one graph read."""
    _hold(_state(detail={"rows": 1000, "estimate": 7_000}))
    ch = _filtered_index(live=3)

    hits, report = await _search(_q(tags=["policy"]), ch)

    assert [params["c"] for kind, _sql, params, _s in ch.calls if kind == "candidates"] == [800]
    assert ch.kinds()[-1] == "scan" and [h.source_uri for h in hits] == ["doc://s"]
    assert report.ranked == {"docs": SCAN} and report.vector_index_skipped() == [
        ("docs", "filtered")
    ]
    assert degradations.current() == [] and len(vector_index_read._skips) == 0


async def test_the_graph_takes_its_candidate_list_from_the_setting(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`vector_hnsw_ef_search` sets the graph's candidate list, never under the count."""
    monkeypatch.setattr(live, "vector_hnsw_ef_search", 64)
    _hold(_state())
    ch = _CH(candidates=[_candidate("doc://a", 0.1)])
    await _search(_q(), ch)
    _sql, params, settings = ch.of("candidates")
    assert params["c"] == 80 and settings is not None
    assert settings["hnsw_candidate_list_size_for_search"] == 80


async def test_a_page_of_125_rows_asks_for_a_thousand_candidates(clock: ManualClock) -> None:
    _hold(_state())
    ch = _CH(candidates=[_candidate("doc://a", 0.1)])
    _hits, report = await _search(_q(top_k=125), ch)
    _sql, params, settings = ch.of("candidates")
    assert params["c"] == 1000 and settings is not None
    assert settings["hnsw_candidate_list_size_for_search"] == 1000
    assert report.vector_methods() == ["hnsw"]


async def test_a_small_page_asks_for_sixty_candidates(clock: ManualClock) -> None:
    _hold(_state())
    ch = _CH(candidates=[_candidate("doc://a", 0.1)])
    await _search(_q(top_k=3), ch)
    assert ch.of("candidates")[1]["c"] == 60


async def test_indexes_that_rescore_too_many_rows_are_scanned(clock: ManualClock) -> None:
    """The estimates of the request's indexes are summed against the bound; a row that
    holds no estimate counts as the bound."""
    half = vi.RESCORING_BOUND_ROWS // 2
    _hold(
        _state("docs", detail={"estimate": half}),
        _state("notes", detail={"estimate": half}),
        _state("wiki", detail={"estimate": None}),
    )
    scan = [_scanned("doc://a", 0.4), _scanned("doc://n", 0.5, "notes")]

    ch = _CH(scan=scan)
    _hits, report = await _search(_q(namespaces=("docs", "notes")), ch)
    assert ch.kinds() == ["scan"]
    assert report.vector_index_skipped() == [("docs", "merging"), ("notes", "merging")]
    assert degradations.current() == []

    ch = _CH(scan=scan)
    _hits, report = await _search(_q(namespaces=("wiki",)), ch)
    assert ch.kinds() == ["scan"] and report.vector_index_skipped() == [("wiki", "merging")]

    ch = _CH(candidates=[_candidate("doc://a", 0.1)])
    _hits, report = await _search(_q(namespaces=("docs",)), ch)
    assert ch.kinds() == ["candidates", "keyed"] and report.vector_index_skipped() == []


@pytest.mark.parametrize(
    ("top_k", "estimate", "read"),
    [
        (20, 39_999, True),  # 160 candidates: the estimate as the build recorded it
        (45, 17_777, True),  # 360 candidates: 2.25 times the estimate, under the bound
        (45, 17_778, False),
        (125, 6_399, True),  # 1,000 candidates: 6.25 times the estimate
        (125, 6_400, False),
    ],
)
async def test_the_rescoring_bound_is_checked_for_the_reads_own_candidates(
    clock: ManualClock, top_k: int, estimate: int, read: bool
) -> None:
    """The build records the rows a read of 160 candidates rescores, and ClickHouse
    rescores a granule for each candidate: a read that asks for more candidates counts
    the estimate that many times over before it is held against the bound."""
    assert vi.candidate_count(20) == vi.CANDIDATE_COUNT
    _hold(_state(detail={"estimate": estimate}))
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.1)])

    _hits, report = await _search(_q(top_k=top_k), ch)

    assert ch.kinds() == (["candidates", "keyed"] if read else ["scan"])
    assert report.vector_index_skipped() == ([] if read else [("docs", "merging")])
    assert degradations.current() == []


async def test_unread_removals_leave_the_rescoring_bound_as_it_was(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removals that were not read add no candidates: a leg of 45 rows still asks for
    360, so an index whose estimate is under the bound at 360 is read through it."""

    async def scoped(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=tuple(sorted(targets)), summary_unread=True)

    monkeypatch.setattr(label_scope, "scope", scoped)
    _hold(_state(detail={"estimate": 17_777}))
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.1)])

    _hits, report = await _search(_q(top_k=45), ch)

    assert ch.of("candidates")[1]["c"] == 360
    assert report.ranked == {"docs": "hnsw"} and report.vector_index_skipped() == []


async def test_a_flagged_candidate_is_not_sent_to_the_keyed_read(clock: ManualClock) -> None:
    """A retired version and a key's second row are dropped before the keyed read."""
    _hold(_state())
    near = [
        _candidate("doc://old", 0.05, retired=1),
        _candidate("doc://a", 0.1),
        _candidate("doc://a", 0.1),
        _candidate("doc://b", 0.2),
    ]
    ch = _CH(candidates=near)

    hits, _report = await _search(_q(), ch)

    assert ch.of("keyed")[1]["keys"] == [("docs", "doc://a", 0, 1), ("docs", "doc://b", 0, 1)]
    assert [h.source_uri for h in hits] == ["doc://a", "doc://b"]


async def test_spare_keys_absorb_a_deleted_chunk(clock: ManualClock) -> None:
    """The keyed read takes ten keys beyond the page, so an index row whose chunk is
    gone costs one of them and the page is still the nearest live rows."""
    _hold(_state())
    near = [_candidate(f"doc://{n:02d}", n / 100) for n in range(60)]
    live = [("docs", f"doc://{n:02d}", 0, 1) for n in range(60) if n != 1]
    ch = _CH(candidates=near, live=live)

    hits, report = await _search(_q(top_k=3), ch)

    assert ch.kinds() == ["candidates", "keyed"]
    assert len(ch.of("keyed")[1]["keys"]) == 3 + docs.CANDIDATE_SPARE_KEYS
    assert [h.source_uri for h in hits] == ["doc://00", "doc://02", "doc://03"]
    assert report.vector_methods() == ["hnsw"] and report.vector_index_skipped() == []


async def test_a_short_page_runs_the_scan_and_says_failed(clock: ManualClock) -> None:
    """The index returned as many candidates as asked for and fewer live rows than the
    page among the keys read: nearer live chunks may lie beyond them, so the scan
    answers."""
    _hold(_state())
    near = [_candidate(f"doc://{n:02d}", n / 100) for n in range(60)]
    ch = _CH(
        candidates=near,
        live=[("docs", "doc://00", 0, 1), ("docs", "doc://59", 0, 1)],
        scan=[_scanned("doc://00", 0.0), _scanned("doc://59", 0.59), _scanned("doc://x", 0.6)],
    )

    hits, report = await _search(_q(top_k=3), ch)

    assert ch.kinds() == ["candidates", "keyed", "scan"]
    assert ch.of("scan")[1]["nss"] == ["docs"]
    assert [h.source_uri for h in hits] == ["doc://00", "doc://59", "doc://x"]
    assert report.vector_methods() == ["brute_force"]
    assert report.vector_index_skipped() == [("docs", "failed")]
    assert degradations.current() == [NOTE.format("failed")]


async def test_a_page_the_whole_index_cannot_fill_is_whole(clock: ManualClock) -> None:
    """Fewer candidates than asked for are the whole index when they are as many rows
    as its build counted: with every unflagged key read, a page shorter than the limit
    is the namespace's and no scan runs."""
    _hold(_state(detail={"rows": 2}))
    near = [_candidate("doc://a", 0.1), _candidate("doc://gone", 0.2)]
    ch = _CH(candidates=near, live=[("docs", "doc://a", 0, 1)])

    hits, report = await _search(_q(), ch)

    assert ch.kinds() == ["candidates", "keyed"]
    assert [h.source_uri for h in hits] == ["doc://a"] and report.vector_methods() == ["hnsw"]


@pytest.mark.parametrize("returned", [0, 59])
async def test_an_index_that_lost_rows_runs_the_scan_and_says_failed(
    clock: ManualClock, returned: int
) -> None:
    """The index table loses rows only by a partition drop. A read that returns fewer
    candidates than it asked for, and fewer than the build counted when it vouched
    for the index, is of a partition that was dropped since, empty or being filled
    again: its rows are not the namespace's nearest, so the scan answers and no keyed
    read runs. Across namespaces the counts add up."""
    _hold(_state(detail={"rows": 5_000}), _state("notes", detail={"rows": 30}))
    near = [_candidate(f"doc://{n:02d}", n / 100) for n in range(returned)]
    scan = [_scanned("doc://00", 0.0), _scanned("doc://x", 0.6)]

    ch = _CH(candidates=near, scan=scan)
    hits, report = await _search(_q(top_k=3), ch)

    assert ch.kinds() == ["candidates", "scan"]
    assert [h.source_uri for h in hits] == ["doc://00", "doc://x"]
    assert report.vector_methods() == ["brute_force"]
    assert report.vector_index_skipped() == [("docs", "failed")]
    assert degradations.current() == [NOTE.format("failed")]

    # both namespaces of a request: fewer rows than the two builds counted together,
    # and with 59 returned more than either build counted alone
    vector_index_read.reset_skips()
    _hold(_state(detail={"rows": 40}), _state("notes", detail={"rows": 30}))
    ch = _CH(candidates=[_candidate("doc://n", 0.1, namespace="notes")] * 30 + near[:29], scan=scan)
    _hits, report = await _search(_q(top_k=3, namespaces=("docs", "notes")), ch)
    assert ch.kinds() == ["candidates", "scan"]
    assert report.vector_index_skipped() == [("docs", "failed"), ("notes", "failed")]


@pytest.mark.parametrize(
    "error",
    [BackendTimeoutError("read past its deadline"), RuntimeError("Code: 159. TIMEOUT_EXCEEDED")],
)
async def test_a_time_limit_runs_the_scan_names_it_cold_and_skips_the_index_for_30_s(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A candidate statement that passes `vector_index_read_timeout_ms`, in ClickHouse or
    in this process, is answered by the scan in the same request and named `cold`: no
    `degraded` note, the leg's tier and the request's ledger say it. The process then
    leaves the namespace's index alone for 30 s, as `cold`, and reads it again after."""
    monkeypatch.setattr(live, "vector_index_read_timeout_ms", 250)
    _hold(_state())
    slow = _CH(candidate_error=error, scan=[_scanned("doc://a", 0.4)])

    work = request_work.RequestWork()
    with request_work.bind(work):
        hits, report = await _search(_q(), slow)

    assert slow.kinds() == ["candidates", "scan"] and [h.source_uri for h in hits] == ["doc://a"]
    # The read's limit is the setting's, in ClickHouse, which throws past it.
    _sql, _params, sent = slow.of("candidates")
    assert sent is not None and sent["max_execution_time"] == 0.25
    assert sent["timeout_overflow_mode"] == "throw"
    assert report.vector_index_skipped() == [("docs", vi.SKIP_COLD)]
    assert degradations.current() == []
    assert work.vector_fallback == [vi.SKIP_COLD]
    legs = [VectorLeg(namespace="docs", method="exact", skipped=vi.SKIP_COLD)]
    assert vector_index_read.leg_tier(legs) == vi.SKIP_COLD
    assert warm.read_timeouts()[DOCUMENT_INDEX.index_name] >= 1

    clock.advance(vi.INDEX_SKIP_SECONDS - 1)
    _hold(_state())
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.4)])
    _hits, report = await _search(_q(), ch)
    assert ch.kinds() == ["scan"] and report.vector_index_skipped() == [("docs", vi.SKIP_COLD)]

    clock.advance(1)
    _hold(_state())
    _hits, report = await _search(_q(), ch)
    assert ch.kinds() == ["scan", "candidates", "keyed"]
    assert report.vector_methods() == ["hnsw"] and report.vector_index_skipped() == []


async def test_a_failed_read_is_named_failed_and_noted(clock: ManualClock) -> None:
    """A read that fails for any reason but its time limit is `failed`, with the note."""
    _hold(_state())
    broken = _CH(candidate_error=RuntimeError("Code: 241. MEMORY_LIMIT_EXCEEDED"))
    broken.scan = [_scanned("doc://a", 0.4)]

    _hits, report = await _search(_q(), broken)

    assert report.vector_index_skipped() == [("docs", vi.SKIP_FAILED)]
    assert degradations.current() == [NOTE.format("failed")]
    legs = [VectorLeg(namespace="docs", method="exact", skipped=vi.SKIP_FAILED)]
    assert vector_index_read.leg_tier(legs) is None


@pytest.mark.parametrize(
    ("entries", "reps"),
    [
        # never warmed on the replica
        ({}, (REPLICA,)),
        # warmed before the replica's last start: it restarted since
        ({"ch-1": {"at": 50.0, "cold": False}}, (REPLICA,)),
        # warmed, then its searches missed the cache
        ({"ch-1": {"at": 200.0, "cold": True}}, (REPLICA,)),
        # warm on one replica of two
        (WARMED, (REPLICA, warm.ReplicaStart("ch-2", 100.0))),
        # the replicas could not be read, or none answered
        (WARMED, None),
    ],
)
async def test_a_graph_not_loaded_on_every_replica_reads_the_scan_as_cold(
    clock: ManualClock,
    replicas: list[Any],
    entries: dict[str, Any],
    reps: tuple[warm.ReplicaStart, ...] | None,
) -> None:
    """A search reads a graph only once every replica has loaded it since that replica
    started, with no cache miss since: otherwise the namespace takes its scan, named
    `cold`, and the index is not read at all. The status reads the same plan."""
    replicas[0] = reps
    _hold(_state(detail={vi.WARM: entries}))
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.4)])

    work = request_work.RequestWork()
    with request_work.bind(work):
        _hits, report = await _search(_q(), ch)

    assert ch.kinds() == ["scan"]
    assert report.vector_index_skipped() == [("docs", vi.SKIP_COLD)]
    assert degradations.current() == [] and work.vector_fallback == [vi.SKIP_COLD]
    skip = vector_index_read.default_search_skip
    assert await skip(ORG, "docs", model=MODEL, width=WIDTH, ch=ch) == vi.SKIP_COLD  # type: ignore[arg-type]


async def test_a_graph_loaded_on_every_replica_is_read(
    clock: ManualClock, replicas: list[Any]
) -> None:
    """Every replica warmed since its start: the graph serves, and nothing is noted."""
    replicas[0] = (REPLICA, warm.ReplicaStart("ch-2", 150.0))
    both = {**WARMED, "ch-2": {"at": 151.0, "cold": False, "ms": 1000}}
    _hold(_state(detail={vi.WARM: both}))
    ch = _CH(candidates=[_candidate("doc://a", 0.1)])

    work = request_work.RequestWork()
    with request_work.bind(work):
        _hits, report = await _search(_q(), ch)

    assert ch.kinds() == ["candidates", "keyed"] and report.vector_index_skipped() == []
    assert work.vector_fallback == []


async def test_a_refusal_comes_before_cold(clock: ManualClock, replicas: list[Any]) -> None:
    """A graph that may not serve for another reason keeps that reason when it is also
    cold: an unverified index is `unverified`, whatever the replicas hold."""
    replicas[0] = None
    _hold(_state(build_age_ms=vi.STAMP_FRESH_SECONDS * 1000 + 1))
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    _hits, report = await _search(_q(), ch)

    assert report.vector_index_skipped() == [("docs", vi.SKIP_UNVERIFIED)]


async def test_a_withheld_source_or_a_failed_read_comes_before_cold(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, replicas: list[Any]
) -> None:
    """A namespace that scans whatever its graph holds keeps that reason when it is also
    cold: `cold` names only a scan the graph's warm-up would have spared."""
    from server.knowledge.app import copy_freshness

    left_out = [copy_freshness.Withheld(unread=frozenset({"docs"}))]

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return left_out[0]

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    replicas[0] = None
    _hold(_state())
    _hits, report = await _search(_q(), _CH(scan=[_scanned("doc://a", 0.4)]))
    assert report.vector_index_skipped() == [("docs", vi.SKIP_FILTERED)]

    # A read that failed skips the graph for 30 s, whether or not it is warm meanwhile.
    left_out[0], replicas[0] = copy_freshness.Withheld(), (REPLICA,)
    broken = _CH(candidate_error=RuntimeError("Code: 241. MEMORY_LIMIT_EXCEEDED"))
    broken.scan = [_scanned("doc://a", 0.4)]
    _hits, report = await _search(_q(), broken)
    replicas[0] = None
    _hold(_state())
    _hits, report = await _search(_q(), _CH(scan=[_scanned("doc://a", 0.4)]))
    assert report.vector_index_skipped() == [("docs", vi.SKIP_FAILED)]


@pytest.mark.parametrize(
    "error", [ConnectionError("gone"), BackendTimeoutError("read past its deadline")]
)
async def test_a_failed_keyed_read_runs_the_scan(clock: ManualClock, error: Exception) -> None:
    """A keyed read of the chunks that fails, even at a time limit, is no slow graph:
    `failed`, noted, and no graph read counted as timed out."""
    _hold(_state())

    class _Broken(_CH):
        async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> Any:
            if "IN {keys:" in sql:
                self.calls.append(("keyed", sql, params, settings))
                raise error
            return await super().query_all(sql, params, settings=settings)

    ch = _Broken(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.1)])
    timed_out = warm.read_timeouts()
    hits, report = await _search(_q(), ch)
    assert ch.kinds() == ["candidates", "keyed", "scan"] and len(hits) == 1
    assert report.vector_index_skipped() == [("docs", "failed")]
    assert degradations.current() == [NOTE.format("failed")]
    assert warm.read_timeouts() == timed_out


async def test_indexed_and_unindexed_namespaces_merge_by_distance(clock: ManualClock) -> None:
    """The indexed namespace is read through its index and the other by the scan of
    that namespace alone; the page is the nearest of both, and the answer names both
    methods."""
    _hold(_state("docs"), _state("notes", method=vi.BRUTE_FORCE))
    ch = _CH(
        candidates=[_candidate("doc://a", 0.1), _candidate("doc://c", 0.3)],
        scan=[_scanned("doc://b", 0.2, "notes"), _scanned("doc://d", 0.4, "notes")],
    )

    hits, report = await _search(_q(namespaces=("docs", "notes"), top_k=3), ch)

    assert sorted(ch.kinds()) == ["candidates", "keyed", "scan"]
    assert ch.of("scan")[1]["nss"] == ["notes"] and ch.of("candidates")[1]["idx"] == ["docs"]
    assert [(h.namespace, h.source_uri) for h in hits] == [
        ("docs", "doc://a"),
        ("notes", "doc://b"),
        ("docs", "doc://c"),
    ]
    assert report.vector_methods() == ["brute_force", "hnsw"]
    assert report.vector_index_skipped() == []


async def test_a_deeper_fetch_of_a_namespace_replaces_what_the_first_recorded(
    clock: ManualClock,
) -> None:
    """A search that fetches a deeper page serves that page alone, so the answer names
    what ranked it: a first page read through the index and a deeper one the scan
    ranked is `brute_force` with the reason, and the reverse is `hnsw` with none."""
    _hold(_state())
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.1)])

    with vector_index_read.reporting() as report:
        await hybrid_search(_q(top_k=100), ch=ch)  # type: ignore[arg-type]
        assert report.vector_methods() == ["hnsw"]
        await hybrid_search(_q(top_k=200), ch=ch)  # type: ignore[arg-type]
    assert report.vector_methods() == ["brute_force"]
    assert report.vector_index_skipped() == [("docs", "page_size")]

    with vector_index_read.reporting() as report:
        await hybrid_search(_q(top_k=200), ch=ch)  # type: ignore[arg-type]
        await hybrid_search(_q(top_k=100), ch=ch)  # type: ignore[arg-type]
    assert report.vector_methods() == ["hnsw"]
    assert report.vector_index_skipped() == []


async def test_the_ledger_names_a_would_skip_only_on_a_read_the_graph_does_not_serve(
    clock: ManualClock,
) -> None:
    """A leg's ledger note names its would-skip on a filtered read the scan answered: one
    whose filter keeps too few rows, or whose page its filter left short. A read the
    graph served under its filter names none, nor does a graph read that failed."""
    from server.core import request_work

    async def noted(q: HybridSearchQuery, ch: _CH) -> list[str]:
        bag = request_work.begin()
        await _search(q, ch)
        return bag.vector_legs

    _hold(_state(detail={"rows": 1000}))
    served = await noted(_q(tags=["policy"]), _filtered_index(live=1000))
    assert served == ["docs|documents||hnsw|-|-|search"]
    short = await noted(_q(tags=["policy"]), _filtered_index(live=3))
    assert short == [f"docs|documents||{SCAN}|filtered|filtered|search"]
    few = await noted(_q(tags=["draft"]), _CH(scan=[_scanned("doc://a", 0.4)], matches=299))
    assert few == [f"docs|documents||{SCAN}|filtered|filtered|search"]
    near = [_candidate(f"doc://{n:02d}", n / 100) for n in range(60)]
    failed = await noted(_q(top_k=3), _CH(candidates=near, live=[], scan=[]))
    assert failed == [f"docs|documents||{SCAN}|failed|-|search"]


async def test_a_scan_counts_every_filter_and_a_serving_graph_only_its_own(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filtered read the plan takes from a serving graph for another reason (inside
    its failure window, or past the candidate ceiling) is one the graph would serve: its
    note names no would-skip. On a namespace a scan serves, a scan runs no share count:
    a filter, or label removals the caller does not hold, name one."""
    from server.core import request_work

    async def noted(q: HybridSearchQuery) -> list[str]:
        bag = request_work.begin()
        await _search(q, _CH(scan=[_scanned("doc://a", 0.4)]))
        return bag.vector_legs

    _hold(_state(detail={"rows": 1000}))
    vector_index_read._skips.put((ORG, "docs"), True)
    failing = await noted(_q(tags=["policy"]))
    assert failing == [f"docs|documents||{SCAN}|failed|-|search"]
    vector_index_read.reset_skips()
    wide = await noted(_q(tags=["policy"], top_k=126))
    assert wide == [f"docs|documents||{SCAN}|page_size|-|search"]

    _hold(_state(method=vi.BRUTE_FORCE))
    assert await noted(_q(tags=["policy"])) == [f"docs|documents||{SCAN}|-|filtered|search"]
    assert await noted(_q()) == [f"docs|documents||{SCAN}|-|-|search"]

    async def scoped(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=("docs",), unheld={"docs": ("acme/private",)})

    monkeypatch.setattr(label_scope, "scope", scoped)
    assert await noted(_q()) == [f"docs|documents||{SCAN}|-|permission|search"]


async def test_the_fallback_note_stays_out_of_provider_health(clock: ManualClock) -> None:
    """One namespace's index does not mark the deployment: the note is in `degraded`
    and no provider's failures count it."""
    _hold(_state(build_age_ms=700_000))
    # The state is the process's: a record another test left would age between two
    # reads, so the search starts from none.
    provider_health.reset()

    await _search(_q(), _CH(scan=[_scanned("doc://a", 0.4)]))

    assert degradations.current() == [NOTE.format("unverified")]
    assert provider_health.status() == {"degraded": False, "providers": {}}


def test_the_answer_carries_the_methods_and_the_skipped_namespaces(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """`knowledge.search` copies the request's report to its answer, sends
    `brute_force` to the leg, and answers an empty method list in lexical mode."""
    import asyncio
    from types import SimpleNamespace

    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import knowledge_search as handler

    async def embed(_text: str) -> list[float]:
        return [0.5] * WIDTH

    monkeypatch.setattr(
        handler, "get_embedder", lambda: SimpleNamespace(model_name=MODEL, embed=embed)
    )
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.1)])
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def no_documents(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def no_marks(*_: Any, **__: Any) -> Any:
        return handler.hit_marks.ServedPage({}, {})

    monkeypatch.setattr(handler.hit_documents, "fill", no_documents)
    monkeypatch.setattr(handler.hit_marks, "read", no_marks)
    _hold(_state())
    asked = KnowledgeSearchInput(
        org=ORG, namespace="docs", query="deploys", namespace_scope="this", search_mode="semantic"
    )

    out = asyncio.run(handler.handle_knowledge_search(asked))
    assert out.vector_methods == ["hnsw"] and out.vector_index_skipped == []
    assert [hit.source_uri for hit in out.results] == ["doc://a"]

    out = asyncio.run(
        handler.handle_knowledge_search(asked.model_copy(update={"brute_force": True}))
    )
    assert out.vector_methods == ["brute_force"]
    assert [(s.namespace, s.reason) for s in out.vector_index_skipped] == [("docs", "requested")]
    assert out.model_dump()["vector_index_skipped"] == [
        {"namespace": "docs", "reason": "requested"}
    ]

    out = asyncio.run(
        handler.handle_knowledge_search(asked.model_copy(update={"search_mode": "lexical"}))
    )
    assert out.vector_methods == [] and out.vector_index_skipped == []


def test_the_reference_names_every_reason_and_method() -> None:
    """The reasons and methods an answer can carry are the ones its fields describe."""
    page = (
        Path(__file__).resolve().parents[2] / "docs/reference/operations/knowledge.md"
    ).read_text()
    for word in (*vi.SKIP_REASONS, vi.BRUTE_FORCE, vi.HNSW):
        assert f"`{word}`" in page, word
    assert vi.NOTED_SKIPS < set(vi.SKIP_REASONS)


# --- the two statements, on clickhouse-local ---

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


class _Local:
    """The tables kept under `path`, each statement a clickhouse-local run."""

    def __init__(self, path: Path) -> None:
        self.path = path
        tables = ("chunks", "chunk_supersessions", "chunk_vectors")
        run(["SET enable_quantized_codec = 1", *(ddl(t) for t in tables)], "SELECT 1", path=path)

    async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> Any:
        return run(["USE loom"], sql, params, path=self.path)


_VECTOR = "arrayMap(i -> toFloat32(cityHash64(number, i) % 2000) / 1000 - 1, range(3072))"
_CHUNKS = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, embedding_model, "
    "embedding_dim, embedding, doc_version, agent, user_id, session_id) "
    f"SELECT 'o', 'docs', concat('doc://', toString(number)), 0, 'text', 'm', 3072, {_VECTOR}, "
    "1, 'a1', 'u1', 's1' FROM numbers(12)"
)
_INDEX_ROWS = (
    "INSERT INTO loom.chunk_vectors (org, namespace, embedding_model, source_uri, chunk_idx, "
    "doc_version, agent, user_id, session_id, embedding) "
    "SELECT org, namespace, embedding_model, source_uri, chunk_idx, doc_version, agent, user_id, "
    "session_id, embedding FROM loom.chunks SETTINGS materialize_skip_indexes_on_insert = 0"
)
_RETIRE = (
    "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
    "doc_version, superseded_at) SELECT 'o', 'docs', 'm', 'doc://3', 1, now()"
)


@needs_clickhouse
async def test_the_same_key_has_the_same_distance_from_both_tables(tmp_path: Path) -> None:
    """The index table stores each chunk's vector as `loom.chunks` does, so the read
    through the index and the scan give one page: the same keys, in the same order, at
    the same distances, without the retired version."""
    ch = _Local(tmp_path)
    for statement in (_CHUNKS, _INDEX_ROWS, _RETIRE):
        await ch.query_all(statement)
    asked = _q(org="o", query_vec=[math.sin(i) for i in range(3072)], top_k=5, embedding_model="m")

    leg = vector_index_read.LegPlan("docs", "hnsw", count=vi.candidate_count(5))
    read = await vector_index_read.page(asked, vector_index_read.Plan((leg,)), ch)  # type: ignore[arg-type]
    scanned = await hybrid_search(asked, ch=ch)  # type: ignore[arg-type]

    through = read.hits
    assert not read.fell and len(scanned) == 5
    assert [h.source_uri for h in through] == [h.source_uri for h in scanned]
    assert "doc://3" not in {h.source_uri for h in through}
    for index_hit, scan_hit in zip(through, scanned, strict=True):
        assert index_hit.distance == pytest.approx(scan_hit.distance, abs=1e-6)
        assert dataclasses.replace(index_hit, distance=0.0, score=0.0) == dataclasses.replace(
            scan_hit, distance=0.0, score=0.0
        )


@needs_clickhouse
def test_the_org_state_read_is_one_row_a_namespace_of_that_org(tmp_path: Path) -> None:
    """The search's state read returns the org's namespaces only, each with its newest
    rows and their ages by ClickHouse's clock."""
    run([ddl("chunk_vector_state")], "SELECT 1", path=tmp_path)
    insert = (
        "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, detail, actor, "
        "written_at) SELECT {org:String}, 'docs', {slot:String}, {value:String}, "
        "{detail:String}, 't', now64(3) - toIntervalSecond({ago:UInt32})"
    )
    detail = json.dumps({"reset": 0, "model": "m", "width": 8})
    for org, slot, value, held, ago in (
        ("o", "method", "hnsw", "", 90),
        ("o", "build", "ready", detail, 30),
        ("other", "method", "hnsw", "", 0),
    ):
        row = {"org": org, "slot": slot, "value": value, "detail": held, "ago": ago}
        run(["USE loom"], insert, row, path=tmp_path)
    rows = run(["USE loom"], S.org_build_states, {"org": "o"}, path=tmp_path)
    (state,) = [vi.index_state(row) for row in rows]
    assert (state.org, state.namespace, state.method, state.build) == ("o", "docs", "hnsw", "ready")
    assert 30_000 <= state.build_age_ms < 90_000
    assert not state.refusal(model="m", width=8, below_age_ms=10**12)
    assert state.refusal(model="m", width=8, below_age_ms=state.build_age_ms) == "unverified"


async def test_the_keyed_read_leaves_out_a_withheld_sources_copies(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read through an index serves a copy the scan would withhold: the
    keyed read on `loom.chunks` carries the term and its values, also for a source that
    passed the bound after the plan was made."""
    from server.knowledge.app import copy_freshness

    source = "11111111-1111-4111-8111-111111111111"
    held = copy_freshness.Withheld(pairs=frozenset({("docs", source)}))
    # What the plan is answered, then what the keyed read is.
    answers = [copy_freshness.Withheld(), held]

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        assert (org, tuple(namespaces)) == (ORG, ("docs",))
        return answers.pop(0)

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    _hold(_state())
    near = [_candidate(f"source-doc:{source}:page", 0.1), _candidate("doc://b", 0.2)]
    ch = _CH(candidates=near, live=[("docs", "doc://b", 0, 1)])

    hits, report = await _search(_q(), ch)

    assert [h.source_uri for h in hits] == ["doc://b"] and not answers
    assert report.vector_methods() == ["hnsw"]
    sql, params, _settings = ch.of("keyed")
    assert "NOT (startsWith(source_uri, {wh_prefix:String}) AND (" in sql
    assert params["wh_pairs"] == [("docs", source)] and params["wh_prefix"] == "source-doc:"


@pytest.mark.parametrize(
    "held",
    [
        {"pairs": frozenset({("docs", "11111111-1111-4111-8111-111111111111")})},
        {"unread": frozenset({"docs"})},
    ],
)
async def test_a_namespace_with_a_withheld_source_is_scanned_as_a_filtered_request_is(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, held: dict[str, Any]
) -> None:
    """Fails when a namespace that holds a withheld source, or whose stamps could not be
    read, is read through its index: the term would cut the graph's page short, so the
    scan ranks it under the term, the reason is `filtered`, no read of the index is
    counted as failed, and a namespace beside it with nothing withheld keeps its index."""
    from server.knowledge.app import copy_freshness

    left_out = copy_freshness.Withheld(**held)

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return left_out

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    _hold(_state(), _state("wiki"))
    near = [_candidate("doc://w", 0.3, namespace="wiki")]
    ch = _CH(candidates=near, scan=[_scanned("doc://b", 0.2)])

    hits, report = await _search(_q(namespaces=("docs", "wiki")), ch)

    assert [(h.namespace, h.source_uri) for h in hits] == [("docs", "doc://b"), ("wiki", "doc://w")]
    assert report.vector_index_skipped() == [("docs", vi.SKIP_FILTERED)]
    assert report.ranked == {"docs": SCAN, "wiki": "hnsw"}
    assert ch.of("candidates")[1]["idx"] == ["wiki"]
    sql, params, _settings = ch.of("scan")
    assert "NOT (startsWith(source_uri, {wh_prefix:String}) AND (" in sql
    assert params["nss"] == ["docs"]
    assert degradations.current() == [] and len(vector_index_read._skips) == 0
