"""The keys a write's conflict read takes from its namespace's graph or clusters
(`memory_vector_leg.peer_keys`), through fakes of the state, the fleet, both reads and
the counts of the index's rows.

A defect these fail on: a read of the shared scope's rows, or of another model's; more
keys than the read's candidates, or keys out of the index's order; a key placed by its
key vector, or a key row's distance; the write's own key, a move's renamed key or a key
outside the writer's user or session taking a place; a page that hides where the keys
it did not propose begin, or names a bound for a read that gave every key; a graph or a
copy read for a scan method, under the indexes switched off, for candidates past half
the ceiling, or for a graph that is not built, vouched for, of the write's model and
width or within the rescoring bound, or a copy while a process below its migration is
live or while it is read as one cluster; a copy read of every cluster, or of the
graph's candidate count; a narrowed writer read through the index when its rows are a
small share of the scope's, or when a count failed or found no row, or with the
unfiltered candidate count when it holds part of the scope; a share counted again
within its period; a failed read that raises, or that is read again before its skip
ends.
"""

from __future__ import annotations

from typing import Any, cast

import numpy as np
import pytest

from server.core import instances
from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import Method
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app.retrieval import memory_vector_leg as leg
from server.memory.domain.vector_copy import MEMORY_COPY_MIGRATION
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store.vector_copy import FactKey
from server.settings import settings

ORG, NS, MODEL = "acme", "team", "m"
VECTOR = [0.1] * 8
ALICE = ReadFilters(scope="own_user", user_id="alice", session_id=None)
# The copy's serving generation: four clusters of ten rows beside the fresh tier, whose
# check settled on a codes multiplier past the setting's.
CENTROIDS = ivf.Centroids(
    generation=3,
    matrix=np.eye(4, 8, dtype=np.float32),
    ids=np.arange(1, 5, dtype=np.uint32),
    sizes={0: 5, 1: 10, 2: 10, 3: 10, 4: 10},
    band=0,
    probes=2,
    codes_multiplier=64,
)


def _row(
    key: str, distance: float, *, leg_name: str = "value", user: str = "-", session: str = "-"
) -> dict[str, Any]:
    """One row of an index read, as `leg_rows` and `value_rows` return it."""
    return {
        "agent": "bot",
        "user_id": user,
        "session_id": session,
        "memory_key": key,
        "leg_name": leg_name,
        "distance": distance,
    }


# The index's rows nearest first: thirty keys' value rows, each beside its key row.
ROWS = [
    r
    for i in range(30)
    for r in (_row(f"k{i:02d}", i / 100), _row(f"k{i:02d}", i / 100 + 0.001, leg_name="key"))
]


class _Verified:
    """The org's vouched graphs: the build unit of the namespace's `private` scope,
    refused for `why`, its rows to rescore `rescored`; the unit, model and width each
    refusal was asked about."""

    def __init__(self, why: str = "", rescored: int = 100) -> None:
        self.why, self.rescored = why, rescored
        self.states: dict[tuple[str, str], _Verified] = {(NS, "private"): self}
        self.asked: list[tuple[str, str, str, int]] = []

    def refusal(self, namespace: str, scope: str = "", *, model: str, width: int) -> str:
        self.asked.append((namespace, scope, model, width))
        return self.why

    def rescored_rows(self) -> int:
        return self.rescored


@pytest.fixture
def index(monkeypatch: pytest.MonkeyPatch):
    """A namespace whose graph is ready and vouched for, whose copy is served through
    its clusters (`cents`, None for one cluster), every process at the copies'
    migration; each read gives `rows` (`ROWS`), and the scope's value rows count
    `total`, `writer` of them a writer's."""
    leg.reset_caches()
    held: dict[str, Any] = {
        "verified": _Verified(),
        "cents": CENTROIDS,
        "fleet": True,
        "fail": None,
        "reads": [],
        "rows": ROWS,
        "total": 1000,
        "writer": 1000,
        "counts": [],
    }

    async def verified_states(spec: Any, org: str) -> Any:
        assert spec is MEMORY_INDEX and org == ORG
        return held["verified"]

    def read(index: str) -> Any:
        async def rows(org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
            held["reads"].append({"index": index, "org": org, "namespace": namespace, **kw})
            if held["fail"] is not None:
                raise held["fail"]
            return held["rows"]

        return rows

    def scope_rows(index: str) -> Any:
        async def count(org: str, namespace: str, **kw: Any) -> int:
            held["counts"].append({"index": index, "org": org, "namespace": namespace, **kw})
            answer = held["writer"] if kw.get("terms") else held["total"]
            if isinstance(answer, Exception):
                raise answer
            return int(answer)

        return count

    async def centroids(*_args: Any) -> ivf.Centroids | None:
        return held["cents"]

    async def fleet_at_cached(migration: int) -> bool:
        assert migration == MEMORY_COPY_MIGRATION
        return held["fleet"]

    monkeypatch.setattr(index_state, "verified_states", verified_states)
    monkeypatch.setattr(leg.repo, "leg_rows", read("graph"))
    monkeypatch.setattr(leg.copy_repo, "value_rows", read("copy"))
    monkeypatch.setattr(leg.repo, "scope_rows", scope_rows("graph"))
    monkeypatch.setattr(leg.copy_repo, "scope_rows", scope_rows("copy"))
    monkeypatch.setattr(leg.copy_routers, "centroids", centroids)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    yield held
    leg.reset_caches()


async def _keys(
    method: str,
    limit: int = 12,
    scope: ReadFilters = WHOLE_NAMESPACE,
    skipped: frozenset[str] = frozenset({"me"}),
) -> leg.PeerKeys | None:
    served = cast("Method", method)
    return await leg.peer_keys(
        ORG, NS, served, model=MODEL, vector=VECTOR, limit=limit, read_scope=scope, skipped=skipped
    )


def _first(limit: int, user: str = "-") -> tuple[FactKey, ...]:
    return tuple(("bot", user, "-", f"k{i:02d}") for i in range(limit))


async def test_a_ready_graph_proposes_the_nearest_keys_of_the_namespaces_own_rows(
    index: dict[str, Any],
) -> None:
    """The keys of the first `limit` value rows, nearest first, from the scope `private`
    partition of the write's model, read row by row as a search of `limit` rows reads
    the graph; the rows past them begin at the next key's distance."""
    assert await _keys("hnsw") == leg.PeerKeys(_first(12), 0.12)
    count = leg._candidate_count(12)
    (read,) = index["reads"]
    assert (read["index"], read["org"], read["namespace"]) == ("graph", ORG, NS)
    assert (read["scope"], read["model"], read["vector"], read["count"]) == (
        "private",
        MODEL,
        VECTOR,
        count,
    )
    assert read["candidate_list"] == max(settings.vector_hnsw_ef_search, count)
    assert read["seconds"] == vi.SEARCH_READ_SECONDS
    assert index["verified"].asked == [(NS, "private", MODEL, len(VECTOR))]
    assert index["counts"] == [], "a namespace-wide read counts nothing"


async def test_served_clusters_propose_the_nearest_keys_of_the_namespaces_own_rows(
    index: dict[str, Any],
) -> None:
    """The copy's value rows of the scope `private`, of the fresh tier and the probed
    clusters, codes first with the multiplier the clusters' check settled on. The read
    holds no key row, so it asks for twice `limit` rows, for the replaced versions the
    copy holds until its audit, and none of the graph's candidates for key rows."""
    assert await _keys("ivf") == leg.PeerKeys(_first(12), 0.12)
    (read,) = index["reads"]
    assert (read["index"], read["org"], read["namespace"]) == ("copy", ORG, NS)
    assert (read["scope"], read["model"], read["vector"]) == ("private", MODEL, VECTOR)
    assert read["cids"][0] == 0 and sorted(read["cids"]) == [0, 1, 2, 3, 4]
    assert read["count"] == leg._peer_count(12, clustered=True) == 24
    assert read["count"] < (leg._candidate_count(12) or 0)
    assert read["multiplier"] == max(settings.vector_ivf_codes_multiplier, 64)
    assert read["seconds"] == vi.SEARCH_READ_SECONDS


async def test_a_copy_read_as_one_cluster_reads_and_counts_nothing(
    index: dict[str, Any],
) -> None:
    """A copy with no serving generation is read as one cluster: its read would rank
    every value row of the scope's copy, which costs what the scan costs, so the check
    scans, and sends no count for a writer that names its user."""
    index["cents"] = None
    assert await _keys("ivf") is None
    assert await _keys("ivf", scope=ALICE) is None
    assert index["reads"] == [] and index["counts"] == []


async def test_a_key_is_placed_by_its_value_vector_alone(index: dict[str, Any]) -> None:
    """A key whose key vector is nearest takes its place by its value row, and one the
    read found by its key vector alone takes none: the check weighs value vectors, as the
    scan ranks them. A key an older version proposes again keeps its first place."""
    index["rows"] = [
        _row("named", 0.001, leg_name="key"),
        _row("near", 0.01),
        _row("named", 0.02, leg_name="key"),
        _row("near", 0.03),
        _row("far", 0.5),
        _row("named", 0.9),
    ]
    page = await _keys("hnsw", limit=12)
    assert page is not None
    assert [key for *_identity, key in page.keys] == ["near", "far", "named"]


async def test_the_writes_own_key_and_a_renamed_key_take_no_place(
    index: dict[str, Any],
) -> None:
    """The keys the check leaves out never take one of the `limit` places, so the page
    still holds `limit` other keys."""
    page = await _keys("hnsw", limit=4, skipped=frozenset({"k00", "k02"}))
    assert page is not None
    assert [key for *_identity, key in page.keys] == ["k01", "k03", "k04", "k05"]
    assert page.beyond == 0.06


@pytest.mark.parametrize("full", [False, True], ids=["short-read", "full-read"])
async def test_a_page_short_of_its_places_names_where_the_unread_rows_begin(
    index: dict[str, Any], full: bool
) -> None:
    """A read whose value rows leave places empty proposes every key it read. When it
    gave every row it asked for, the keys it did not read lie past its farthest row,
    which a reach past that row may hold; a shorter read gave every row the index
    holds."""
    count = leg._candidate_count(12) or 0
    rows = [_row("near", 0.0)]
    rows += [_row(f"x{i:03d}", 0.1 + i / 10_000, leg_name="key") for i in range(count - 2)]
    if full:
        rows.append(_row("last", 0.2, leg_name="key"))
    index["rows"] = rows
    page = await _keys("hnsw", limit=12)
    assert page is not None and page.keys == (("bot", "-", "-", "near"),)
    if full:
        assert page.beyond == 0.2 and page.reaches(0.2) and not page.reaches(0.19)
    else:
        assert page.beyond is None and not page.reaches(2.0)


@pytest.mark.parametrize("method", ["exact", "codes_first"])
async def test_a_scan_method_reads_no_index(index: dict[str, Any], method: str) -> None:
    assert await _keys(method) is None and index["reads"] == []


@pytest.mark.parametrize(
    ("method", "refused"),
    [
        ("hnsw", {"verified": None}),  # the state or the fleet cannot be read
        ("hnsw", {"verified": _Verified(why=vi.SKIP_UNVERIFIED)}),  # not vouched for
        ("hnsw", {"verified": _Verified(rescored=vi.RESCORING_BOUND_ROWS)}),  # merging
        ("ivf", {"fleet": False}),  # a process below the copies' migration is live
    ],
    ids=["unread", "refused", "merging", "older-process"],
)
async def test_an_index_that_cannot_serve_reads_nothing(
    index: dict[str, Any], method: str, refused: dict[str, Any]
) -> None:
    index.update(refused)
    assert await _keys(method) is None and index["reads"] == []


async def test_an_unbuilt_graph_reads_nothing(index: dict[str, Any]) -> None:
    index["verified"].states = {}
    assert await _keys("hnsw") is None and index["reads"] == []


@pytest.mark.parametrize("method", ["hnsw", "ivf"])
async def test_switched_off_indexes_or_too_many_candidates_read_nothing(
    index: dict[str, Any], monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A read of more than half the ceiling's rows, which a read whose candidates are
    half key rows cannot fill, scans, as a search's does; so does every read while the
    budget turns the indexes off."""
    assert await _keys(method, limit=settings.vector_index_candidate_ceiling // 2 + 1) is None
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    assert await _keys(method) is None and index["reads"] == []


@pytest.mark.parametrize(("method", "skipped"), [("hnsw", "private"), ("ivf", "ivf:private")])
async def test_a_failed_read_scans_and_is_not_read_again_for_a_while(
    index: dict[str, Any], method: str, skipped: str
) -> None:
    """The scope is skipped as a search's failed read skips it, by the same key, so the
    searches of the scope scan too."""
    index["fail"] = RuntimeError("Code: 159. TIMEOUT_EXCEEDED")
    assert await _keys(method) is None and len(index["reads"]) == 1
    assert (ORG, NS, skipped) in leg._skips
    index["fail"] = None
    assert await _keys(method) is None and len(index["reads"]) == 1
    leg.reset_caches()
    assert await _keys(method) == leg.PeerKeys(_first(12), 0.12)


@pytest.mark.parametrize(("method", "counted"), [("hnsw", "graph"), ("ivf", "copy")])
async def test_a_writer_holding_the_whole_scope_reads_the_index_with_the_plain_count(
    index: dict[str, Any], method: str, counted: str
) -> None:
    """A write that names its user is weighed by the share of the scope's value rows in
    the index that the user holds: all of them, so the read asks for the candidates a
    namespace-wide read asks for, and its keys are the user's own."""
    index["rows"] = [_row(f"k{i:02d}", i / 100, user="alice") for i in range(30)]
    assert await _keys(method, scope=ALICE) == leg.PeerKeys(_first(12, "alice"), 0.12)
    (read,) = index["reads"]
    assert read["count"] == leg._peer_count(12, clustered=method == "ivf")
    total, writer = sorted(index["counts"], key=lambda c: bool(c.get("terms")))
    assert (total["index"], total["scope"], total.get("terms", ())) == (counted, "private", [])
    assert writer["terms"] == ["user_id = {scope_uid:String}"]
    assert writer["params"] == {"scope_uid": "alice"}


async def test_a_writer_holding_part_of_the_scope_reads_the_post_filter_count_of_its_keys(
    index: dict[str, Any],
) -> None:
    """At or past `vector_filter_postfilter_min_share` the read asks for the post-filter
    count, as a filtered search does, and keys outside the writer's scope take no place;
    a second write within the counts' period counts nothing again."""
    index["writer"] = int(index["total"] * settings.vector_filter_postfilter_min_share)
    index["rows"] = [
        _row(f"k{i:02d}", i / 100, user="alice" if i % 2 else "bob") for i in range(30)
    ]
    page = await _keys("hnsw", limit=4, scope=ALICE)
    assert page == leg.PeerKeys(
        tuple(("bot", "alice", "-", f"k{i:02d}") for i in (1, 3, 5, 7)), 0.09
    )
    wanted, _ = vi.postfilter_count(
        leg._candidate_count(4) or 0,
        settings.vector_filter_fetch_multiplier,
        settings.vector_index_candidate_ceiling,
    )
    assert index["reads"][0]["count"] == wanted
    await _keys("hnsw", limit=4, scope=ALICE)
    assert len(index["counts"]) == 2 and len(index["reads"]) == 2


@pytest.mark.parametrize(
    ("total", "writer"),
    [
        (1000, 100),  # the writer's rows are a small share of the scope's
        (0, 0),  # the index holds no row of the scope
        (1000, RuntimeError("Code: 241. MEMORY_LIMIT_EXCEEDED")),  # a count failed
    ],
    ids=["small-share", "no-rows", "count-failed"],
)
async def test_a_writer_the_index_cannot_serve_scans_its_own_rows(
    index: dict[str, Any], total: int, writer: Any
) -> None:
    index.update(total=total, writer=writer)
    assert await _keys("hnsw", scope=ALICE) is None and index["reads"] == []


async def test_a_writers_count_past_its_time_limit_reads_the_post_filter_count(
    index: dict[str, Any],
) -> None:
    """A share whose count passed its time limit is unknown: the read asks for the
    post-filter count, as a filtered search's does."""
    index["writer"] = RuntimeError("Code: 159. TIMEOUT_EXCEEDED")
    index["rows"] = [
        _row(f"k{i:02d}", i / 100, user="alice", session="s1" if i % 3 else "s2") for i in range(30)
    ]
    session = ReadFilters(scope="own_session", user_id="alice", session_id="s1")
    page = await _keys("ivf", limit=2, scope=session)
    assert page is not None and [key for *_identity, key in page.keys] == ["k01", "k02"]
    wanted, _ = vi.postfilter_count(
        leg._peer_count(2, clustered=True) or 0,
        settings.vector_filter_fetch_multiplier,
        settings.vector_index_candidate_ceiling,
    )
    assert index["reads"][0]["count"] == wanted
    (writer,) = [c for c in index["counts"] if c.get("terms")]
    assert writer["terms"] == ["user_id = {scope_uid:String}", "session_id = {scope_sid:String}"]
