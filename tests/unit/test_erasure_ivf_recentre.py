"""An erasure's re-centre of a clustered document copy
(`vector_ivf_maintenance.recentre_and_delete`), over an in-memory namespace
(`ivf_copy_world`).

A defect these fail on: a centroid left computed from an erased vector, among them one a
first training took from a row its id does not hold (also in a generation a build served
before the means of the members), a cluster id changed under a writer that assigns by
it, a cluster with no row left kept at its old centroid, a generation other than the
serving one left (a training may have sampled an erased vector), a row deleted while
another holder keeps the namespace's lease, a step that stopped anywhere and, run again,
leaves an older generation or a stale centroid, two erasures at once whose re-centres
lose one another's, a re-centre that moves the time the copy was trained, a centroid
left computed from a row of the user a purge deleted before the erasure (also where the
user has no row left), a build under way that loses its generation to the erasure of a
user who wrote nothing there, or whose generation's recorded clusters are never
re-centred once it serves, a record of such a cluster dropped though a purge recorded it
again after the re-centre read it, a purge that deletes rows it could not record or
leaves a row a copy wrote back after its delete, a re-verify of a saga whose own step
re-centred, a re-verify that leaves the centroids an earlier build's erasure left, also
once a later re-centre moved some of them, or re-centres a copy trained since, a
re-centre of every cluster that starts over at each hold of the lease, or deletes the
rows before it ends, a re-verify that goes on from one begun before its census, a
recorded cluster dropped while the serving generation is stored under another model, a
centroid left computed from a row of the user the retention TTL took, also where the
user has no row left, and an erasure that moves every cluster and, run again, starts
over, moves again a namespace it ended in, goes on after another writer moved a cluster
it had moved, or skips a namespace it ended in after another writer moved a cluster
there, and a graph namespace's clusters build under way that keeps its generation after
the erasure of a user who wrote there.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pytest

from server.core import leases
from server.core.ch import query_tag
from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf, methods
from server.knowledge.app import vector_ivf_build
from server.knowledge.app import vector_ivf_maintenance as upkeep
from server.knowledge.domain.vector_copy import CopyRows
from server.knowledge.store import vector_recentre
from tests.unit import ivf_copy_world as cw

ORG, NS, MODEL = cw.ORG, cw.NS, cw.MODEL


def _namespace(monkeypatch: pytest.MonkeyPatch) -> cw.World:
    """Generation 3 serves clusters 1, 2 and 3: cluster 1 holds rows of alice and bob,
    cluster 2 bob's alone, cluster 3 alice's alone, and the fresh tier one of bob's.
    Generation 5 is a training's, not served."""
    w = cw.install(monkeypatch, cw.World())
    for i, v in enumerate(cw.blob(0, 20, seed=1)):
        w.add(f"doc://a/{i:02d}", v, 1, user="bob" if i % 4 == 0 else "alice")
    for i, v in enumerate(cw.blob(1, 10, seed=2)):
        w.add(f"doc://b/{i:02d}", v, 2, user="bob")
    for i, v in enumerate(cw.blob(2, 10, seed=3)):
        w.add(f"doc://c/{i:02d}", v, 3, user="alice")
    w.add("doc://fresh", cw.blob(3, 1, seed=4)[0], 0, user="bob")
    w.serve(3, [1, 2, 3], np.stack([cw.mean_of(w.vectors(c)) for c in (1, 2, 3)]))
    w.gens[5] = w.gens[3]
    return w


def _erase(w: cw.World, user: str) -> object:
    return upkeep.recentre_and_delete(
        ORG,
        CopyRows("user_id = {uid:String}", {"uid": user}),
        lambda ns, model: w.delete_user(ns, model, user),
    )


def _recentred(w: cw.World, before: np.ndarray) -> None:
    """The serving generation is the only one; it keeps the ids, each cluster that held
    a row of bob sits at the mean of its rows left (or is emptied), and the others are
    as they were."""
    serving = w.serving()
    assert set(w.gens) == {serving} and serving > 3
    held = w.gens[serving]
    assert held.ids.tolist() == [1, 2, 3]
    assert np.allclose(held.matrix[0], cw.unit(cw.mean_of(w.vectors(1))), atol=1e-5)
    assert not held.matrix[1].any() and w.vectors(2) == []
    assert held.matrix[2].tolist() == before[2].tolist()
    assert (held.rows[1], held.rows[2], held.rows[3]) == (15, 0, 10)
    assert all(r["user_id"] != "bob" for r in w.copy.values())


async def test_an_erasure_recentres_the_clusters_it_touched_before_the_rows_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _namespace(monkeypatch)
    before = w.gens[3].matrix.copy()

    assert await _erase(w, "bob") == 16

    _recentred(w, before)
    assert w.serving() == 6
    # the copy was trained when its generation first served, not now
    assert w.slots[cw.GEN]["detail"] == {
        "band": 72,
        "clusters": 2,
        "recentred": 2,
        "reason": "erasure",
        "trained_at": cw.SERVED_AT,
        upkeep.OF_MEMBERS: 6,
    }
    # an erasure that finds no row, and no cluster a purge took rows from, reads the two
    # and does nothing else
    calls = w.calls
    assert await _erase(w, "bob") == 0
    assert w.serving() == 6 and w.calls - calls == 2
    # one that moves no cluster (its row is in the fresh tier) of a namespace that holds
    # only the serving generation is sent no generation delete
    sent = w.other_deletes
    w.add("doc://late", cw.blob(3, 1, seed=5)[0], 0, user="bob")
    assert await _erase(w, "bob") == 1
    assert set(w.gens) == {6} and w.other_deletes == sent


@pytest.mark.parametrize("outer", ["erasure.request req-1", "worker.erasure_recovery"])
async def test_a_recentres_statements_keep_their_callers_tag_first(
    monkeypatch: pytest.MonkeyPatch, outer: str
) -> None:
    """Fails when the step tags its statements with its own name alone:
    `insights.store.usage_measures` counts a request's statements by the operation and
    the request id first in the tag, and `insights.store.usage` counts a worker's by the
    `worker.` prefix."""
    w = _namespace(monkeypatch)
    with query_tag(outer):
        assert await _erase(w, "bob") == 16
    assert w.tags == {f"{outer} {upkeep.RECENTRE_TAG}"}


async def test_a_lease_held_past_the_wait_fails_the_step_with_nothing_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _namespace(monkeypatch)
    before = w.gens[3].matrix.copy()
    held = dict(w.copy)
    w.lease_free = False

    with pytest.raises(leases.LeaseBusy):
        await _erase(w, "bob")
    assert w.copy == held and set(w.gens) == {3, 5} and w.serving() == 3

    w.lease_free = True
    assert await _erase(w, "bob") == 16
    _recentred(w, before)


async def test_an_erasure_stopped_at_any_call_and_run_again_leaves_no_older_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run again, the step finds the rows it did not delete and re-centres from them,
    or finds none; either way no generation but the serving one is left, and no
    centroid holds an erased vector."""
    w = _namespace(monkeypatch)
    await _erase(w, "bob")
    total = w.calls

    for crash_at in range(1, total + 1):
        w = _namespace(monkeypatch)
        before = w.gens[3].matrix.copy()
        w.crash_at = crash_at
        with pytest.raises(cw.Crash):
            await _erase(w, "bob")
        await _erase(w, "bob")
        _recentred(w, before)


async def test_two_erasures_at_once_end_with_each_centroid_the_mean_of_its_rows_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _namespace(monkeypatch)
    lock = asyncio.Lock()

    @asynccontextmanager
    async def lease(org: str, namespace: str, *, wait_s: float = 0.0):
        async with lock:
            yield True

    means = w.survivor_means

    async def slow_means(*args, **kw):
        await asyncio.sleep(0)  # the other erasure runs here unless the lease holds it
        return await means(*args, **kw)

    monkeypatch.setattr(upkeep, "clusters_lease", lease)
    monkeypatch.setattr(upkeep.copy_repo, "survivor_means", slow_means)

    await asyncio.gather(_erase(w, "alice"), _erase(w, "bob"))

    serving = w.serving()
    assert set(w.gens) == {serving}
    held = w.gens[serving]
    assert held.ids.tolist() == [1, 2, 3]
    assert w.copy == {}  # every row was alice's or bob's, the fresh tier's too
    assert not held.matrix.any()
    assert w.deleted == ["alice", "bob"]


def _bobs(w: cw.World, cid: int) -> list[str]:
    return sorted(k[2] for k, r in w.copy.items() if k[1] == cid and r["user_id"] == "bob")


async def test_a_version_purged_before_the_erasure_leaves_no_centroid_that_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Generation 3 took cluster 1's mean with bob's rows. A purge deletes them outside
    the clusters lease, so bob's erasure finds no row of his in cluster 1; the clusters
    the purge recorded are re-centred beside the ones the erasure touched."""
    w = _namespace(monkeypatch)
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    for uri in _bobs(w, 1):
        await w.purge(uri)
    assert w.slots[methods.RECENTRE_SLOT]["value"] == "1"

    await _erase(w, "bob")

    held = w.gens[w.serving()]
    assert set(w.gens) == {w.serving()} and held.ids.tolist() == [1, 2, 3]
    alice = cw.unit(cw.mean_of(w.vectors(1)))
    assert np.allclose(held.matrix[0], alice, atol=1e-5) and held.rows[1] == 15
    assert w.slots[methods.RECENTRE_SLOT]["value"] == ""

    # bob with no row left anywhere, and no generation but the serving one: the erasure
    # re-centres the recorded clusters alone, deletes the generation before and settles
    # the record
    w = _namespace(monkeypatch)
    del w.gens[5]
    for uri in sorted(k[2] for k, r in w.copy.items() if r["user_id"] == "bob"):
        await w.purge(uri)
    assert await _erase(w, "bob") == 0
    held = w.gens[w.serving()]
    assert np.allclose(held.matrix[0], cw.unit(cw.mean_of(w.vectors(1))), atol=1e-5)
    assert not held.matrix[1].any() and set(w.gens) == {w.serving()}
    assert w.slots[methods.RECENTRE_SLOT]["value"] == ""


def _expire(w: cw.World, uris: list[str]) -> None:
    """The copy's retention TTL takes the rows of `uris`: no lease, and no record."""
    w.copy = {k: r for k, r in w.copy.items() if k[2] not in uris}
    w.live = {k for k in w.live if k[0] not in uris}


def _erase_whole(w: cw.World, user: str, saga: str = "") -> object:
    """The user step's re-centre, of `saga` when given, in a namespace that serves a
    generation and holds a document of the user (`saga_steps._clustered_of`)."""
    return upkeep.recentre_and_delete(
        ORG,
        CopyRows("user_id = {uid:String}", {"uid": user}),
        lambda ns, model: w.delete_user(ns, model, user),
        whole=[NS],
        erasure=saga,
    )


def _all_of_members(w: cw.World) -> None:
    """The serving generation is the only one, keeps the ids, and each centroid is the
    mean of the rows its cluster holds, a cluster with none emptied."""
    serving = w.serving()
    assert set(w.gens) == {serving} and serving > 3
    held = w.gens[serving]
    assert held.ids.tolist() == [1, 2, 3]
    for i, cid in enumerate(held.ids.tolist()):
        rows = w.vectors(cid)
        if rows:
            assert np.allclose(held.matrix[i], cw.unit(cw.mean_of(rows)), atol=1e-5), cid
        else:
            assert not held.matrix[i].any(), cid
    detail = w.slots[cw.GEN]["detail"]
    assert detail[upkeep.OF_MEMBERS] == serving and upkeep.RECENTRED_AT in detail
    assert all(r["user_id"] != "bob" for r in w.copy.values())


async def test_rows_the_retention_ttl_took_leave_no_centroid_once_every_cluster_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Generation 3 took cluster 1's mean with bob's rows there, which the copy's
    retention TTL has taken since, recording nothing; his rows of cluster 2 are left, so
    re-centring the clusters that hold one would keep cluster 1 at a mean of his
    vectors. The namespace holds a document of his, so the erasure moves every cluster,
    and goes on from no other writer's re-centre of every cluster: one may have taken a
    mean with a row the TTL took since."""
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    w = _namespace(monkeypatch)
    _expire(w, _bobs(w, 1))
    w.slots[cw.GEN]["detail"] |= {upkeep.MEMBERS_TO: [3, 3], upkeep.MEMBERS_SINCE: cw.SERVED_AT}

    assert await _erase_whole(w, "bob") == 11

    _all_of_members(w)
    assert w.slots[cw.GEN]["detail"]["recentred"] == 3


async def test_an_erasure_that_finds_no_row_still_moves_every_cluster_of_its_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The TTL took every copy row of bob's while his documents remain: the erasure
    finds no row and deletes none, and still moves every cluster from the rows left."""
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    w = _namespace(monkeypatch)
    _expire(w, sorted(k[2] for k, r in w.copy.items() if r["user_id"] == "bob"))

    assert await _erase_whole(w, "bob") == 0

    _all_of_members(w)
    assert w.deleted == []


async def test_an_erasure_run_again_goes_on_from_its_own_holds_and_reads_each_cluster_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The TTL took every row of bob's, so his erasure moves every cluster and finds none
    of his. Its step stops between two holds; run again, it goes on after the clusters
    its first run moved, each centroid taken from that run's first hold on. Run again
    once it ended, it reads no cluster: his rows went in the hold that ended it. Another
    saga's erasure of him moves every cluster from the first."""
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    w = _namespace(monkeypatch)
    _expire(w, sorted(k[2] for k, r in w.copy.items() if r["user_id"] == "bob"))
    taken = _short_holds(monkeypatch, w, stop=3)
    sent = _means_read(monkeypatch, w)

    with pytest.raises(cw.Crash):
        await _erase_whole(w, "bob", "e1")
    assert sent == [[1], [2]]
    assert await _erase_whole(w, "bob", "e1") == 0
    assert sent == [[1], [2], [3]]
    _all_of_members(w)
    assert w.slots[cw.GEN]["detail"][upkeep.RECENTRED_AT] == taken[0]

    sent.clear()
    assert await _erase_whole(w, "bob", "e1") == 0
    assert sent == []
    assert await _erase_whole(w, "bob", "e2") == 0
    assert sent == [[1], [2], [3]]
    _all_of_members(w)


async def test_an_erasure_run_again_starts_over_once_another_writer_moved_its_clusters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bob's erasure stopped after moving clusters 1 and 2. A purge then records cluster
    1, another erasure re-centres it with every row it holds, bob's among them, and the
    TTL takes his rows there: run again, his step moves every cluster from the first, so
    cluster 1 holds none of his vectors."""
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    w = _namespace(monkeypatch)
    del w.gens[5]
    _short_holds(monkeypatch, w, stop=3)
    sent = _means_read(monkeypatch, w)

    with pytest.raises(cw.Crash):
        await _erase_whole(w, "bob", "e1")
    assert sent == [[1], [2]]
    assert w.slots[cw.GEN]["detail"][upkeep.MEMBERS_BY]
    alice = sorted(k[2] for k, r in w.copy.items() if k[1] == 1 and r["user_id"] == "alice")
    await w.purge(alice[0])
    assert await _erase(w, "dave") == 0
    assert upkeep.MEMBERS_BY not in w.slots[cw.GEN]["detail"]
    _expire(w, _bobs(w, 1))

    sent.clear()
    assert await _erase_whole(w, "bob", "e1") == 11
    assert sent == [[1], [2], [3]]
    _all_of_members(w)


async def test_an_erasure_run_again_moves_every_cluster_once_another_writer_moved_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bob's erasure moved every cluster, then its delete failed, so his rows stay. A
    purge records cluster 1, another erasure re-centres it with every row it holds, bob's
    among them, and the TTL takes all of his rows: run again, his step finds none and
    still moves every cluster, so cluster 1 holds none of his vectors."""
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    w = _namespace(monkeypatch)

    async def failed(ns: str, model: str) -> int:
        raise cw.Crash(0)

    bob = CopyRows("user_id = {uid:String}", {"uid": "bob"})
    with pytest.raises(cw.Crash):
        await upkeep.recentre_and_delete(ORG, bob, failed, whole=[NS], erasure="e1")
    assert w.slots[cw.GEN]["detail"][upkeep.RECENTRED_BY]
    alice = sorted(k[2] for k, r in w.copy.items() if k[1] == 1 and r["user_id"] == "alice")
    await w.purge(alice[0])
    assert await _erase(w, "dave") == 0
    assert upkeep.RECENTRED_BY not in w.slots[cw.GEN]["detail"]
    _expire(w, sorted(k[2] for k, r in w.copy.items() if r["user_id"] == "bob"))

    assert await _erase_whole(w, "bob", "e1") == 0

    _all_of_members(w)


async def test_a_build_under_way_where_the_user_wrote_nothing_keeps_its_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge took a row of cluster 1 of a namespace whose `ivf` build is under way with
    generation 5, and dave, whose erasure runs, wrote nothing there. The erasure moves
    cluster 1 of the serving generation to the mean of its rows and deletes only the
    generation that re-centre replaced: the build keeps its generation, and the record
    stays, since that generation may hold the purged vector. Once it serves, the upkeep
    re-centres the recorded cluster in it and settles the record."""
    w = _namespace(monkeypatch)
    w.state = vi.index_state(
        {"org": ORG, "namespace": NS, "method": vi.IVF, "build": vi.CLUSTERING}
    )
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    building = w.gens[5]
    await w.purge(_bobs(w, 1)[0])

    assert await _erase(w, "dave") == 0

    assert w.serving() == 6 and set(w.gens) == {5, 6} and w.gens[5] is building
    left = cw.unit(cw.mean_of(w.vectors(1)))
    assert np.allclose(w.gens[6].matrix[0], left, atol=1e-5)
    assert w.gens[6].matrix[1:].tolist() == building.matrix[1:].tolist()
    assert set((await vector_recentre.due_in(ORG, NS)).clusters) == {1}

    # the build serves generation 5 and is ready: the upkeep's turn re-centres cluster 1
    w.state = vi.index_state({"org": ORG, "namespace": NS, "method": vi.IVF, "build": vi.READY})
    w.slots[cw.GEN] |= {"value": "5", "detail": {"band": 72, upkeep.OF_MEMBERS: 5}}
    p = upkeep._Pass(model=MODEL, started=1e18, slots={})
    monkeypatch.setattr(upkeep._Pass, "spent", lambda self: False)
    assert await upkeep._turn(p, ORG, NS) == "counted"
    assert set(w.gens) == {w.serving()} and w.serving() == 7
    assert np.allclose(w.gens[7].matrix[0], left, atol=1e-5)
    assert (await vector_recentre.due_in(ORG, NS)).clusters == {}


async def test_a_cluster_recorded_again_after_the_recentre_read_it_stays_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge that records cluster 1 after a re-centre read the record may have deleted
    a row the re-centre counted: settling what it read keeps that cluster."""
    w = _namespace(monkeypatch)
    first, second = _bobs(w, 1)[:2]
    await w.purge(first)
    read = await vector_recentre.due_in(ORG, NS)
    await w.purge(second)

    await vector_recentre.settle(ORG, NS, read)

    assert set((await vector_recentre.due_in(ORG, NS)).clusters) == {1}
    await vector_recentre.settle(ORG, NS, await vector_recentre.due_in(ORG, NS))
    assert (await vector_recentre.due_in(ORG, NS)).clusters == {}


async def test_a_row_a_copy_writes_back_after_a_purge_is_deleted_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy that read a row before the purge's delete masked it, and committed after
    the copy's own check, writes it back under cluster 7: the purge's read after its
    delete finds it, records cluster 7 and deletes again."""
    w = _namespace(monkeypatch)
    [row] = [dict(r) for k, r in w.copy.items() if k[2] == "doc://b/00"]

    def written_back() -> None:
        w.copy[w._key({**row, "cid": 7})] = {**row, "cid": 7}

    await w.purge("doc://b/00", written_back=written_back)

    assert all(k[2] != "doc://b/00" for k in w.copy)
    assert w.deletes == ["doc://b/00", "doc://b/00"]
    assert set((await vector_recentre.due_in(ORG, NS)).clusters) == {2, 7}


async def test_a_purge_that_cannot_record_its_clusters_deletes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _namespace(monkeypatch)
    [uri, *_] = _bobs(w, 1)

    @asynccontextmanager
    async def busy(org: str, namespace: str) -> AsyncIterator[bool]:
        yield False

    monkeypatch.setattr(vector_recentre, "lease", busy)
    held = dict(w.copy)
    with pytest.raises(leases.LeaseBusy):
        await w.purge(uri)
    assert w.copy == held and methods.RECENTRE_SLOT not in w.slots


async def test_a_namespace_erasure_clears_the_rows_the_centroids_and_the_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _namespace(monkeypatch)
    w.slots[cw.UPKEEP] = {"value": upkeep.SPLIT, "detail": {"pairs": [[1, 4]]}, "age_ms": 0}

    async def delete(ns: str) -> int:
        n = len(w.copy)
        w.copy, w.live, w.readers = {}, set(), {}
        return n

    await w.purge(_bobs(w, 1)[0])
    assert await upkeep.clear_namespaces(ORG, [NS], delete) == 40
    assert w.gens == {}
    assert (w.slots[cw.GEN]["value"], w.slots[cw.GEN]["detail"]) == ("", {})
    assert (w.slots[cw.UPKEEP]["value"], w.slots[cw.UPKEEP]["detail"]) == ("", {})
    assert w.slots[methods.RECENTRE_SLOT]["value"] == ""


async def test_a_reverify_recentres_each_copy_an_earlier_erasure_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier build's erasure deleted bob's rows and left the centroids: the
    re-verify of its saga moves every cluster to the mean of the rows it holds now. A
    row of bob's a split copied back beside that erasure goes too, after the re-centre
    that leaves it out."""
    w = _namespace(monkeypatch)
    w.slots[cw.GEN]["detail"]["trained_at"] = "2026-03-04 05:06:07.000"
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    census = datetime(2026, 3, 5)
    before = w.gens[3].matrix.copy()
    bob = CopyRows("user_id = {uid:String}", {"uid": "bob"})

    async def delete(ns: str, model: str) -> int:
        return await w.delete_user(ns, model, "bob")

    async def found(namespaces: list[str] | None, at: datetime = census) -> int:
        return await upkeep.count_stale(ORG, namespaces, before=at, left=bob)

    await w.delete_user(NS, MODEL, "bob")
    assert await found(None) == 1 and await found([NS]) == 1
    assert await found(["other"]) == 0 and await found(None, datetime(2026, 3, 1)) == 0
    w.add("doc://a/00-copy", cw.blob(0, 1, seed=9)[0], 1, user="bob")

    assert await upkeep.reverify(ORG, None, before=census, left=bob, delete=delete) == 0

    _recentred(w, before)
    detail = w.slots[cw.GEN]["detail"]
    assert (detail["reason"], detail["recentred"]) == ("re-verify", 3)
    assert (detail["trained_at"], detail[upkeep.RECENTRED_AT]) == (
        "2026-03-04 05:06:07.000",
        cw.STAMPED_AT,
    )
    assert await found(None) == 0
    # a copy trained since, holding no row of the scope, is left as it is
    del detail[upkeep.RECENTRED_AT]
    detail["trained_at"] = "2026-03-06 00:00:00.000"
    assert await found(None) == 0


async def test_a_reverify_still_finds_a_copy_a_later_recentre_moved_in_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier build's erasure of bob left every centroid; after the census an
    erasure of carol re-centres cluster 3 alone, so clusters 1 and 2 still hold bob's
    vectors. The re-centre keeps the copy's `trained_at`, and the re-verify re-centres
    every cluster."""
    w = _namespace(monkeypatch)
    w.slots[cw.GEN]["detail"]["trained_at"] = "2026-03-04 05:06:07.000"
    w.add("doc://c/carol", cw.blob(2, 1, seed=8)[0], 3, user="carol")
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    census = datetime(2026, 3, 5)
    bob = CopyRows("user_id = {uid:String}", {"uid": "bob"})

    async def delete(ns: str, model: str) -> int:
        return await w.delete_user(ns, model, "bob")

    before = w.gens[3].matrix.copy()
    await w.delete_user(NS, MODEL, "bob")
    await _erase(w, "carol")
    kept = w.gens[w.serving()].matrix[0]
    assert kept.tolist() == before[0].tolist()
    assert not np.allclose(kept, cw.unit(cw.mean_of(w.vectors(1))), atol=1e-3)
    assert w.slots[cw.GEN]["detail"]["trained_at"] == "2026-03-04 05:06:07.000"

    assert await upkeep.count_stale(ORG, None, before=census, left=bob) == 1
    assert await upkeep.reverify(ORG, None, before=census, left=bob, delete=delete) == 0

    held = w.gens[w.serving()]
    assert set(w.gens) == {w.serving()} and held.ids.tolist() == [1, 2, 3]
    for at, cid in enumerate(held.ids.tolist()):
        if w.vectors(cid):
            assert np.allclose(held.matrix[at], cw.unit(cw.mean_of(w.vectors(cid))), atol=1e-5)
        else:
            assert not held.matrix[at].any()


def _first_training(w: cw.World) -> np.ndarray:
    """Centroids as a first training leaves them, and the cluster each copy row takes.
    Before the last mean step centroid 1 sits between the axes 0 and 1, and bob's row y,
    nearer axis 1, is nearest it: the step puts y in centroid 1's mean. Axis 0's rows pull
    that mean to them, so y's nearest final centroid, whose cluster its copy row takes,
    is centroid 2."""
    e0, e1 = np.eye(2, cw.DIM, dtype=np.float32)
    rows = [*cw.blob(0, 5, seed=1, spread=0.01), *cw.blob(1, 5, seed=2, spread=0.01)]
    y = 0.45 * e0 + 0.55 * e1
    sample = np.asarray([*rows, y], dtype=np.float16)
    before = ivf.unit_rows(np.stack([e0 + e1, e1]))
    trained, _counts = ivf._exact_means(sample, before, lambda: None)
    ids = np.array([1, 2], dtype=np.uint32)
    cids = ivf.assign(sample, trained, ids).tolist()
    assert ivf.assign(sample[-1:], before, ids).tolist() == [1] and cids[-1] == 2
    for i, (v, c) in enumerate(zip([*rows, y], cids, strict=True)):
        w.add(f"doc://t/{i:02d}", v, c, user="bob" if i == len(rows) else "alice")
    return trained


async def test_an_erasure_leaves_no_centroid_a_first_training_took_from_an_erased_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Served as trained, centroid 1 holds y, whose copy row cluster 2 holds. A generation
    the `generation` row does not name `OF_MEMBERS`, as a build before the means of the
    members served it, has every cluster moved by its first re-centre, so bob's erasure
    leaves centroid 1 at the mean of the rows its id holds; the generation it writes is
    named so, and a later erasure moves only the clusters it touches. The build and the
    back-fill serve the centroids of members instead (`vector_ivf_build.of_members`), and
    then the erasure moves cluster 2 alone."""

    def at_their_rows(w: cw.World, tol: float) -> None:
        held = w.gens[w.serving()]
        assert all(r["user_id"] != "bob" for r in w.copy.values())
        for at, cid in enumerate(held.ids.tolist()):
            assert np.allclose(held.matrix[at], cw.unit(cw.mean_of(w.vectors(cid))), atol=tol)

    w = cw.install(monkeypatch, cw.World())
    trained = _first_training(w)
    w.serve(3, [1, 2], trained, members=False)
    before = w.gens[3].matrix.copy()
    await _erase(w, "bob")
    assert not np.allclose(w.gens[w.serving()].matrix[0], before[0], atol=1e-3)
    at_their_rows(w, 1e-5)
    detail = w.slots[cw.GEN]["detail"]
    assert (detail["recentred"], detail[upkeep.OF_MEMBERS]) == (2, w.serving())
    assert detail[upkeep.RECENTRED_AT] == cw.STAMPED_AT
    w.add("doc://t/carol", cw.blob(1, 1, seed=7, spread=0.01)[0], 2, user="carol")
    await _erase(w, "carol")
    assert w.slots[cw.GEN]["detail"]["recentred"] == 1

    w = cw.install(monkeypatch, cw.World())
    trained = _first_training(w)
    members = await vector_ivf_build.of_members(
        ORG,
        NS,
        model=MODEL,
        dim=cw.DIM,
        ids=np.array([1, 2], dtype=np.uint32),
        capped="",
        seed=3,
    )
    assert members.rows == [5, 6]
    w.serve(3, [1, 2], members.matrix)
    await _erase(w, "bob")
    assert w.slots[cw.GEN]["detail"]["recentred"] == 1
    at_their_rows(w, 5e-3)


def _means_read(monkeypatch: pytest.MonkeyPatch, w: cw.World) -> list[list[int]]:
    """The clusters of each means statement sent from now, in order."""
    sent: list[list[int]] = []
    means = w.survivor_means

    async def recorded(*args: object, cids: list[int], **kw: object) -> object:
        sent.append(list(cids))
        return await means(*args, cids=cids, **kw)

    monkeypatch.setattr(upkeep.copy_repo, "survivor_means", recorded)
    return sent


def _short_holds(monkeypatch: pytest.MonkeyPatch, w: cw.World, *, stop: int = 0) -> list[str]:
    """Each cluster read by a means statement of its own, each hold's budget spent once
    one is read, and the store's clock on day N in the Nth hold: the clocks of the holds
    taken. The hold numbered `stop` stops the step as it begins."""
    monkeypatch.setattr(upkeep.copy_repo, "MEAN_ROWS", 1)
    monkeypatch.setattr(upkeep, "HOLD_SECONDS", -1.0)
    taken: list[str] = []
    lease = w.lease

    @asynccontextmanager
    async def hold(org: str, namespace: str, *, wait_s: float = 0.0) -> AsyncIterator[bool]:
        w.clock = f"2026-06-{len(taken) + 1:02d} 00:00:00.000"
        taken.append(w.clock)
        if len(taken) == stop:
            raise cw.Crash(stop)
        async with lease(org, namespace, wait_s=wait_s) as mine:
            yield mine

    monkeypatch.setattr(upkeep, "clusters_lease", hold)
    return taken


def _at_their_rows(w: cw.World) -> None:
    """The serving generation is the only one, and each centroid sits at the mean of the
    rows its id holds, or is emptied."""
    serving = w.serving()
    assert set(w.gens) == {serving}
    held = w.gens[serving]
    for at, cid in enumerate(held.ids.tolist()):
        if w.vectors(cid):
            assert np.allclose(held.matrix[at], cw.unit(cw.mean_of(w.vectors(cid))), atol=1e-5)
        else:
            assert not held.matrix[at].any()


async def test_a_recentre_of_every_cluster_takes_holds_and_goes_on_where_one_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A generation a build before the means of the members served has every cluster
    moved, which reads every row of the copy: a hold whose budget ends writes the
    clusters it moved and names how far it went, and the next hold goes on after them.
    A step stopped between two holds, run again, goes on from there, after it moves
    again the clusters before it that bob is in; his rows go in the hold that ends it."""
    w = _namespace(monkeypatch)
    del w.slots[cw.GEN]["detail"][upkeep.OF_MEMBERS]
    taken = _short_holds(monkeypatch, w, stop=3)
    sent = _means_read(monkeypatch, w)

    with pytest.raises(cw.Crash):
        await _erase(w, "bob")
    assert sent == [[1], [2]] and w.deleted == []
    detail = w.slots[cw.GEN]["detail"]
    assert w.serving() == 7 and detail[upkeep.MEMBERS_TO] == [7, 2]
    assert detail[upkeep.MEMBERS_SINCE] == taken[0]
    assert upkeep.OF_MEMBERS not in detail and upkeep.RECENTRED_AT not in detail

    sent.clear()
    assert await _erase(w, "bob") == 16
    # a hold each: the clusters bob is in, then cluster 3, which ends the sweep
    assert sent == [[1], [2], [3]] and len(taken) == 6
    _at_their_rows(w)
    serving = w.serving()
    detail = w.slots[cw.GEN]["detail"]
    # every centroid was taken from the first hold on
    assert (detail[upkeep.OF_MEMBERS], detail[upkeep.RECENTRED_AT]) == (serving, taken[0])
    assert upkeep.MEMBERS_TO not in detail and upkeep.MEMBERS_SINCE not in detail
    assert all(r["user_id"] != "bob" for r in w.copy.values())


async def test_an_erasure_in_every_cluster_takes_holds_and_reads_each_cluster_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bob is in every cluster of a generation of members: each hold moves one and the
    next goes on after it while the row names the generation it wrote, and his rows go
    in the hold that moves the last. A hold that finds another generation named, as a
    writer between two holds may name one, moves the clusters bob is in from the first."""
    w = _namespace(monkeypatch)
    w.add("doc://c/bob", cw.blob(2, 1, seed=8)[0], 3, user="bob")
    trained = w.gens[3].matrix.copy()
    taken = _short_holds(monkeypatch, w)
    sent = _means_read(monkeypatch, w)

    assert await _erase(w, "bob") == 17
    assert sent == [[1], [2], [3]] and len(taken) == 3
    _at_their_rows(w)
    assert w.slots[cw.GEN]["detail"][upkeep.OF_MEMBERS] == w.serving()
    assert all(r["user_id"] != "bob" for r in w.copy.values())

    w = _namespace(monkeypatch)
    w.add("doc://c/bob", cw.blob(2, 1, seed=8)[0], 3, user="bob")
    taken = _short_holds(monkeypatch, w)
    sent = _means_read(monkeypatch, w)
    hold = upkeep.clusters_lease

    @asynccontextmanager
    async def served_between(
        org: str, namespace: str, *, wait_s: float = 0.0
    ) -> AsyncIterator[bool]:
        if len(taken) == 1:  # the generation as trained, bob's vectors in it, named again
            w.serve(w.serving() + 10, [1, 2, 3], trained)
        async with hold(org, namespace, wait_s=wait_s) as mine:
            yield mine

    monkeypatch.setattr(upkeep, "clusters_lease", served_between)
    assert await _erase(w, "bob") == 17
    assert sent == [[1], [1], [2], [3]] and len(taken) == 4
    _at_their_rows(w)


async def test_a_reverify_of_every_cluster_takes_holds_and_reads_each_cluster_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier build's erasure left every centroid: the re-verify moves every cluster,
    a hold each, each going on after the one before, and none starts over once the last
    stamps the copy from its first hold. Bob's row a split copied back goes in the hold
    that ends it."""
    w = _namespace(monkeypatch)
    w.slots[cw.GEN]["detail"]["trained_at"] = "2026-03-04 05:06:07.000"
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    await w.delete_user(NS, MODEL, "bob")
    w.add("doc://a/00-copy", cw.blob(0, 1, seed=9)[0], 1, user="bob")
    # a run that starts the sweep over stops at its fifth hold
    taken = _short_holds(monkeypatch, w, stop=5)
    sent = _means_read(monkeypatch, w)
    bob = CopyRows("user_id = {uid:String}", {"uid": "bob"})

    async def delete(ns: str, model: str) -> int:
        return await w.delete_user(ns, model, "bob")

    census = datetime(2026, 3, 5)
    assert await upkeep.reverify(ORG, None, before=census, left=bob, delete=delete) == 0

    assert sent == [[1], [2], [3]] and len(taken) == 3
    _at_their_rows(w)
    detail = w.slots[cw.GEN]["detail"]
    assert (detail[upkeep.OF_MEMBERS], detail[upkeep.RECENTRED_AT]) == (w.serving(), taken[0])
    assert upkeep.MEMBERS_TO not in detail
    assert all(r["user_id"] != "bob" for r in w.copy.values())
    assert await upkeep.count_stale(ORG, None, before=census, left=bob) == 0


async def test_a_reverify_goes_on_only_from_a_recentre_begun_after_its_census(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-centre of every cluster stopped at cluster 2. Begun before the census, its
    means may hold a vector the saga erased: the re-verify moves every cluster again.
    Begun after it, they hold none, and the re-verify goes on from cluster 3, its
    `recentred_at` the time that re-centre began."""
    census = datetime(2026, 3, 5)
    bob = CopyRows("user_id = {uid:String}", {"uid": "bob"})
    for since, read, stamped in (
        ("2026-03-04 00:00:00.000", [[1, 2, 3]], cw.STAMPED_AT),
        ("2026-03-06 00:00:00.000", [[3]], "2026-03-06 00:00:00.000"),
    ):
        w = _namespace(monkeypatch)
        monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
        w.slots[cw.GEN]["detail"] |= {
            "trained_at": "2026-03-01 00:00:00.000",
            upkeep.MEMBERS_TO: [3, 2],
            upkeep.MEMBERS_SINCE: since,
        }
        await w.delete_user(NS, MODEL, "bob")
        sent = _means_read(monkeypatch, w)

        async def delete(ns: str, model: str, w: cw.World = w) -> int:
            return await w.delete_user(ns, model, "bob")

        assert await upkeep.reverify(ORG, None, before=census, left=bob, delete=delete) == 0
        assert sent == read
        assert w.slots[cw.GEN]["detail"][upkeep.RECENTRED_AT] == stamped
        assert await upkeep.count_stale(ORG, None, before=census, left=bob) == 0


async def test_recorded_clusters_stay_while_the_serving_generation_is_of_another_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The embedder moved to model m2 before the build that replaces the generation of
    m1 serves. The erasure of dave, who wrote nothing there, cannot read that generation
    and moves no cluster: the cluster a purge recorded stays recorded. Bob's erasure
    moves it under m1, the model of the rows it erases, and settles it."""
    w = _namespace(monkeypatch)
    del w.gens[5]
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name="m2"))
    await w.purge(_bobs(w, 1)[0])

    assert await _erase(w, "dave") == 0
    assert w.serving() == 3 and set(w.gens) == {3}
    assert set((await vector_recentre.due_in(ORG, NS)).clusters) == {1}

    assert await _erase(w, "bob") == 15
    held = w.gens[w.serving()]
    assert np.allclose(held.matrix[0], cw.unit(cw.mean_of(w.vectors(1))), atol=1e-5)
    assert (await vector_recentre.due_in(ORG, NS)).clusters == {}


async def test_a_reverify_counts_only_the_sagas_a_build_before_the_recentre_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saga whose copy step re-centred (`chunk_ivf.recentre`) left no centroid of what
    it erased: its re-verify reads no clustered copy, though each was trained before its
    census. One a build before the re-centre ran (`chunk_ivf.delete`) is counted."""
    from server.cli import hygiene

    counted: list[str] = []

    async def count_stale(org: str, namespaces: object, *, before: datetime, left: object) -> int:
        counted.append(org)
        return 1

    monkeypatch.setattr(upkeep, "count_stale", count_stale)
    cut = datetime(2026, 3, 5)
    row = {"id": "e1", "org": ORG, "steps_completed": ["chunk_terms.erase", "chunk_ivf.recentre"]}
    assert await hygiene._clusters_left(object(), row, "user", "bob", cut, resume=False) == 0
    assert counted == []

    row["steps_completed"] = ["chunk_terms.erase", "chunk_ivf.delete"]
    assert await hygiene._clusters_left(object(), row, "user", "bob", cut, resume=False) == 1
    assert counted == [ORG]


async def test_a_user_erasure_takes_a_graph_namespaces_clusters_build_where_the_user_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace whose graph is asked for, by its `method` row or by the class default,
    keeps its clusters build in its `clusters` row, since its graph build holds the
    `build` row. Under way there, the build's generation goes with the erasure of a user
    who wrote a document in it, as an `ivf` build's does: its training may have sampled
    the user's vectors. The same row of a namespace whose method is no longer `hnsw`, or
    whose default graph is not asked for, is no build, nor is a ready one, nor one where
    the user wrote nothing."""
    from server.erasure.app import saga_steps

    async def written(org: str, user_id: str, namespaces: list[str], **_: object) -> list[str]:
        assert (org, user_id) == (ORG, "bob")
        return [ns for ns in namespaces if ns != "unwritten"]

    monkeypatch.setattr(saga_steps.memory_steps, "with_documents_of", written)
    methods_of = {
        "graph": vi.HNSW,
        "checked": vi.HNSW,
        "moved": vi.CODES_FIRST,
        "settled": vi.HNSW,
        "unwritten": vi.HNSW,
        "asked": "",
        "unasked": "",
    }
    clusters = {
        "graph": vi.CLUSTERING,
        "checked": vi.VERIFYING,
        "moved": vi.CLUSTERING,
        "settled": vi.READY,
        "unwritten": vi.CLUSTERING,
        "asked": vi.CLUSTERING,
        "unasked": vi.CLUSTERING,
    }
    # "asked" follows the class default with the reset and graph build row the
    # discovery wrote; "unasked" follows it with no graph asked for.
    graph_build = {"reset": 1, "build_detail": json.dumps({"method": vi.HNSW})}
    states = [
        vi.index_state(
            {
                "org": ORG,
                "namespace": ns,
                "method": m,
                "build": vi.READY,
                **(graph_build if ns == "asked" else {}),
            }
        )
        for ns, m in methods_of.items()
    ]
    rows = [
        {"namespace": ns, "slot": methods.CLUSTERS_SLOT, "value": value}
        for ns, value in clusters.items()
    ]

    assert await saga_steps._clustered_of(ORG, "bob", (states, rows)) == (
        ["asked", "checked", "graph"],
        [],
    )
