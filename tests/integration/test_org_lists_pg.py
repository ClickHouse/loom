"""An org's lists on a Postgres database and content shards of the test's own (LOOM_PG_DSN,
LOOM_CH_*) (docs/architecture/content-shards.md#org-lists): a check trains the org's set
from a sample across its namespaces on two shards and re-lists each namespace on its shard;
the masking pass adds each namespace's members to the sums exactly and covers it, and the
next check marks the set complete; a whole-org search reads the lists it picks of every
namespace it reads on each shard, from their partitions alone, and finds the org's exact top
ten; a superseded version's members leave the sums before its rows leave the shard, once,
though a run subtracted them before and its delete did not follow; a row written once the
set is complete joins a list and adds nothing, and moves to the nearest list that keeps a
member once every member of its own was written over; a namespace placed once the set is
complete is re-listed by the next check and covered by the next masking run; a namespace
that stops serving the model leaves the sums exactly, with its rows and records; the set of
a model no namespace serves any more stays through a drop a failed shard delete cut short,
and the next check deletes its rows, though a namespace on another shard serves the model
again; a restore of the cell's ClickHouse drops every set; a restore of an org's rows on a
content shard deletes its rows there and the restored namespaces' on their other shards; and
the statements that bind a default page of keys, lists or namespaces answer on the
server."""

from __future__ import annotations

import dataclasses
from collections import defaultdict
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import numpy as np
import pytest
from clickhouse_connect.driver.exceptions import OperationalError

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, rmt_carry
from server.core.content_directory import ShardRange
from server.erasure.app import content_masking
from server.knowledge.app import content_writer as cw
from server.knowledge.app import org_lists, vector_leg
from server.knowledge.domain import org_lists as domain
from server.knowledge.domain.access_groups import AccessScope, HeadTerms
from server.knowledge.domain.content_batch import Embedded, Read, current
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.org_lists import SummedVersion
from server.knowledge.store import org_lists as store
from server.knowledge.store import vector_codes as code_store
from server.settings import settings
from tests.integration._content_shards import Shards, vector_leg_search, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_content_writers_pg import _heads, _write
from tests.integration.test_vector_leg_pg import _docs, _exact, _query, _values
from tests.integration.test_vector_training_pg import _uri

pytestmark = pytest.mark.asyncio

# A key of a chunk version's rows: (ns_id, doc_key, content_version).
Key = tuple[int, bytes, int]


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


@pytest.fixture(autouse=True)
def _small_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lists of 8 rows, merged below 2, re-listed 8 rows a page; an org of any rows trains
    and never retrains; the state cache and the send bound a check waits out are short; no
    batch starts a check, and a masking run masks what landed up to now."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 0)
    monkeypatch.setattr(settings, "content_retrain_growth", 1e9)
    monkeypatch.setattr(settings, "content_list_rows", 8)
    monkeypatch.setattr(settings, "content_list_min_rows", 2)
    monkeypatch.setattr(settings, "content_relist_page_rows", 8)
    monkeypatch.setattr(settings, "content_org_lists_state_ttl_s", 0.05)
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 0.05)
    monkeypatch.setattr(cw, "_check_training", lambda _b, _shard: None)


async def _org_rows(shard: int, org_id: int) -> dict[tuple[Key, int], int]:
    """The org's rows on the shard: each (key, summed) with its list."""
    c = await content_directory.writer_client(shard)
    rows = await c.query_all(
        "SELECT ns_id, hex(doc_key) AS k, content_version, summed, list FROM vector_codes_org "
        "FINAL WHERE org_id = {o:UInt64}",
        {"o": org_id},
    )
    return {
        (
            (int(r["ns_id"]), bytes.fromhex(str(r["k"])), int(r["content_version"])),
            int(r["summed"]),
        ): int(r["list"])
        for r in rows
    }


async def _sums(org_id: int, model: str, generation: int) -> dict[int, tuple[list[int], int]]:
    """Each list's sums and member count on the cell, of the lists with a member."""
    rows = await ch.get_client().query_all(
        "SELECT list, sumForEachMerge(sums) AS s, sum(size) AS n FROM loom.content_org_lists "
        "WHERE org_id = {o:UInt64} AND model = {m:String} AND generation = {g:UInt8} "
        "AND level = {fine:UInt8} GROUP BY list",
        {"o": org_id, "m": model, "g": generation, "fine": domain.FINE},
    )
    return {int(r["list"]): ([int(x) for x in r["s"]], int(r["n"])) for r in rows if int(r["n"])}


def _expected(
    rows: Mapping[tuple[Key, int], int], values: Mapping[Key, Sequence[int]]
) -> dict[int, tuple[list[int], int]]:
    """Each list's sums and member count from its summed rows' vectors."""
    sums: dict[int, np.ndarray] = {}
    counts: dict[int, int] = defaultdict(int)
    for (key, summed), lst in rows.items():
        if summed:
            sums[lst] = sums.get(lst, 0) + np.asarray(values[key], dtype=np.int64)
            counts[lst] += 1
    return {lst: ([int(x) for x in s], counts[lst]) for lst, s in sums.items()}


async def _parts_read(shard: int, org_id: int, lists: Sequence[int]) -> tuple[int, int]:
    """The parts of the shard's `vector_codes_org` left to read for the org's `lists` once
    the partitions are pruned, and the parts of the lists' partitions."""
    c = await content_directory.writer_client(shard)
    rows = await c.query_all(
        "EXPLAIN indexes = 1 SELECT count() FROM vector_codes_org WHERE org_id = {o:UInt64} "
        "AND list IN {lists:Array(UInt32)}",
        {"o": org_id, "lists": sorted(lists)},
    )
    lines = [str(r["explain"]).strip() for r in rows]
    pruned = next(t for t in lines[lines.index("Partition") :] if t.startswith("Parts:"))
    read = int(pruned.removeprefix("Parts:").split("/")[0])
    held = await c.query_one(
        "SELECT uniqExact(_part) AS n FROM vector_codes_org "
        "WHERE _partition_id IN {ids:Array(String)}",
        {"ids": sorted({str(lst % 64) for lst in lists})},
    )
    return read, int((held or {}).get("n") or 0)


async def _mask(shard: int) -> content_masking.Result:
    result = content_masking.Result()
    await content_masking.mask_shard(shard, result)
    return result


def _vector(entry: content_directory.Entry, uri: str, version: int, i: int) -> Embedded:
    return Embedded(
        doc_key=doc_address(uri),
        content_version=version,
        chunk=0,
        model=entry.models[0],
        values=_values(entry, i),
        scale=0.01,
        input_hmac=b"\x01" * 32,
        hidden=False,
        hidden_passage=0,
    )


async def _write_over(entry: content_directory.Entry, i: int) -> None:
    """Document `i` written over, its new version with no vector."""
    head = current(await _heads(entry, _uri(i)))
    assert head is not None
    over = _write(
        entry, f"text {i} over", Read(head.content_version, head.head_version), uri=_uri(i)
    )
    assert await cw.write(entry.org, entry.namespace, 0, [over]) == [None]


async def test_an_orgs_lists_are_trained_summed_searched_and_kept_exact(shards: Shards) -> None:
    org = unique_org("org-lists")
    a, b = shards.pooled
    docs = await directory_cases.place(org, "docs", a)
    wiki = await directory_cases.place(org, "wiki", a)
    notes = await directory_cases.place(org, "notes", b)
    org_id, model = docs.org_id, docs.models[0]
    assert {e.org_id for e in (wiki, notes)} == {org_id}
    assert {e.models[0] for e in (wiki, notes)} == {model}
    values: dict[Key, tuple[int, ...]] = {}
    of_doc: dict[bytes, int] = {}
    for entry, first in ((docs, 0), (wiki, 100), (notes, 200)):
        written = await _docs(entry, first, 16)
        of_doc.update(written)
        for key, i in written.items():
            [head] = await _heads(entry, _uri(i))
            values[(entry.ns_id, key, head.content_version)] = _values(entry, i)

    # The check trains the org's set and re-lists each namespace on its shard: a summed row
    # of every chunk, under a list of generation 1; no sum yet.
    await org_lists.check(org, org_id)
    g = (await store.state(org_id)).generations[(model, 1)]
    pairs = {(a, docs.ns_id), (a, wiki.ns_id), (b, notes.ns_id)}
    assert not g.complete and set(g.relisted) == pairs and not g.covered
    rows = {**await _org_rows(a, org_id), **await _org_rows(b, org_id)}
    assert {k for k, summed in rows if summed} == set(values) and len(rows) == len(values)
    assert {domain.generation_of(lst) for lst in rows.values()} == {1}
    assert await _sums(org_id, model, 1) == {}

    # The masking pass adds each namespace's members, exactly, and covers it; the next
    # check marks the set complete.
    assert (await _mask(a)).summed > 0 and (await _mask(b)).summed > 0
    assert await _sums(org_id, model, 1) == _expected(rows, values)
    await org_lists.check(org, org_id)
    state = await store.state(org_id)
    g = state.generations[(model, 1)]
    assert g.complete and g.covered == pairs
    assert sum(state.counts.values()) == len(values)

    # A whole-org search reads the lists it picks of every namespace it reads on each shard
    # holding the set, and finds the org's exact top ten.
    query = _query(docs, 0, 1)
    found = await org_lists.search_lists(org_id, model, query, readable_rows=len(values), share=1.0)
    assert found is not None
    lists, covered = found
    assert covered == pairs and set(lists) <= set(rows.values())
    seen = []
    for shard, entries in ((a, (docs, wiki)), (b, (notes,))):
        scope = AccessScope(
            frozenset(),
            {e.ns_id: HeadTerms() for e in entries},
            frozenset(e.ns_id for e in entries),
        )
        client = await content_directory.search_client(shard)
        stats = await code_store.slice_stats(
            client, org_id, {e.ns_id: model for e in entries}, scope
        )
        planned = vector_leg.plan(stats, slice_count=3)
        queries = {model: code_store.leg_query(query)}
        leg, _ = await vector_leg_search(shard, org_id, planned, queries, scope, org_lists=lists)
        seen += leg.candidates
    picked = {k for (k, summed), lst in rows.items() if summed and lst in lists}
    assert {(c.ns_id, c.doc_key, c.content_version) for c in seen} <= picked
    assert {c.ns_id for c in seen} == {docs.ns_id, wiki.ns_id, notes.ns_id}
    assert set(_exact(docs, query, of_doc)) <= {c.doc_key for c in seen}
    # A list lives in one partition of the shard's 64: the scan of the probed lists opens
    # the parts of their partitions alone.
    for shard in (a, b):
        read, held = await _parts_read(shard, org_id, lists)
        assert 0 < read <= held
    # A caller who reads the docs alone gets none of the other namespaces' rows.
    scope = AccessScope(frozenset(), {docs.ns_id: HeadTerms()}, frozenset({docs.ns_id}))
    client = await content_directory.search_client(a)
    stats = await code_store.slice_stats(client, org_id, {docs.ns_id: model}, scope)
    leg, _ = await vector_leg_search(
        a,
        org_id,
        vector_leg.plan(stats, slice_count=1),
        {model: code_store.leg_query(query)},
        scope,
        org_lists=lists,
    )
    assert leg.candidates and {c.ns_id for c in leg.candidates} == {docs.ns_id}

    # Document 0 written over: a run that subtracted its old version and whose delete did
    # not follow, then a masking run, which subtracts nothing twice and deletes its rows.
    # Its new version's vector joins a list of the complete set unsummed, and adds nothing.
    head = current(await _heads(docs, _uri(0)))
    assert head is not None
    old: Key = (docs.ns_id, doc_address(_uri(0)), head.content_version)
    over = _write(docs, "text 0 again", Read(head.content_version, head.head_version), uri=_uri(0))
    assert await cw.write(org, "docs", 0, [over]) == [None]
    new = current(await _heads(docs, _uri(0)))
    assert new is not None and new.content_version > old[2]
    assert await cw.submit_vectors(docs, [_vector(docs, _uri(0), new.content_version, 1)]) == [True]
    c = await content_directory.writer_client(a)
    stale = [SummedVersion(org_id, model, *old, 1)]
    assert await org_lists.subtract(c, a, {org_id: org}, stale, run=1, step="ended", batch=0) == 1
    assert await org_lists.subtract(c, a, {org_id: org}, stale, run=2, step="ended", batch=0) == 0
    result = await _mask(a)
    assert result.subtracted == 0 and result.deletes > 0
    after = {**await _org_rows(a, org_id), **await _org_rows(b, org_id)}
    assert (old, 1) not in after
    renewed: Key = (docs.ns_id, old[1], new.content_version)
    assert (renewed, 0) in after and (renewed, 1) not in after
    assert domain.generation_of(after[(renewed, 0)]) == 1
    assert await _sums(org_id, model, 1) == _expected(after, values)
    gone = await store.subtracted(org_id, model, a, [1], [old])
    assert gone == {(1, *old)}

    # Every member of the new row's list written over: the list's sums go to zero, and the
    # compaction pass moves the row to the nearest list that keeps a member.
    emptied = after[(renewed, 0)]
    entries = {e.ns_id: e for e in (docs, wiki, notes)}
    members = [k for (k, summed), lst in after.items() if summed and lst == emptied]
    for ns_id, doc_key, _ in members:
        await _write_over(entries[ns_id], of_doc[doc_key])
    taken = (await _mask(a)).subtracted + (await _mask(b)).subtracted
    assert taken == len(members) > 0
    left = {**await _org_rows(a, org_id), **await _org_rows(b, org_id)}
    assert emptied not in await _sums(org_id, model, 1)
    assert await _sums(org_id, model, 1) == _expected(left, values)
    assert await org_lists.move_emptied(c, a, {org_id: org}) == 1
    moved = await _org_rows(a, org_id)
    assert emptied not in moved.values() and (renewed, 1) not in moved
    assert moved[(renewed, 0)] in (await _sums(org_id, model, 1))

    # A namespace placed once the set is complete: the next check re-lists it, and a search
    # reads the org's lists where it is placed only once a masking run covered it.
    late = await directory_cases.place(org, "late", b)
    for key, i in (await _docs(late, 300, 8)).items():
        [head] = await _heads(late, _uri(i))
        values[(late.ns_id, key, head.content_version)] = _values(late, i)
    await org_lists.check(org, org_id)
    g = (await store.state(org_id)).generations[(model, 1)]
    assert (b, late.ns_id) in g.relisted and g.covered == pairs
    found = await org_lists.search_lists(org_id, model, query, readable_rows=len(values), share=1.0)
    assert found is not None and found[1] == pairs
    assert (await _mask(b)).summed > 0
    g = (await store.state(org_id)).generations[(model, 1)]
    assert g.covered == pairs | {(b, late.ns_id)}
    final = {**await _org_rows(a, org_id), **await _org_rows(b, org_id)}
    assert await _sums(org_id, model, 1) == _expected(final, values)

    # The wiki stops serving the model: the masking pass takes its members out of the sums,
    # reading its versions from its vectors, then its rows and records of the model leave
    # shard a, and the other namespaces' sums stay exact.
    leaving = dataclasses.replace(wiki, models=("other",), retired=(model,))
    summed_wiki = {key for key, summed in final if summed and key[0] == wiki.ns_id}
    assert await org_lists.retire(c, a, [leaving, docs]) == len(summed_wiki) > 0
    kept = {k: lst for k, lst in final.items() if k[0][0] != wiki.ns_id}
    assert await _sums(org_id, model, 1) == _expected(kept, values)
    assert not any(key[0] == wiki.ns_id for key, _ in await _org_rows(a, org_id))
    g = (await store.state(org_id)).generations[(model, 1)]
    assert (a, wiki.ns_id) not in set(g.relisted) | g.covered | g.awaited

    # A restore of the cell's ClickHouse drops every set: searches read the namespaces' own
    # lists until the org trains again.
    await org_lists.after_restore()
    assert (await store.state(org_id)).generations == {}
    assert await org_lists.search_lists(org_id, model, query, readable_rows=1, share=1.0) is None


@pytest.mark.parametrize("served_again", [False, True])
async def test_a_model_drop_cut_short_keeps_its_set_until_the_next_check_deletes_its_rows(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, served_again: bool
) -> None:
    """The org's one namespace comes to serve another model, so the check drops the set of
    the old one. A shard delete that fails cuts the drop short: the set's rows other than
    its own stay on the cell, the next check finds the model there and deletes its rows on
    the shard, also when a namespace placed on the other shard serves the model by then."""
    org = unique_org("org-lists-model-drop")
    a, b = shards.pooled
    docs = await directory_cases.place(org, "docs", a)
    org_id, model = docs.org_id, docs.models[0]
    await _docs(docs, 0, 16)
    await org_lists.check(org, org_id)
    assert (await _mask(a)).summed > 0
    assert len(await _org_rows(a, org_id)) == 16

    # No row is coded under the new model, so no set is trained for it.
    async with content_directory.writing() as w:
        assert await content_directory.set_models(w, docs, ("other",), ()) is not None
    drop_other = store.drop_other

    async def failing(*args: Any) -> None:
        monkeypatch.setattr(store, "drop_other", drop_other)
        raise OperationalError("the shard did not answer")

    monkeypatch.setattr(store, "drop_other", failing)
    with pytest.raises(OperationalError):
        await org_lists.check(org, org_id)
    assert (model, 1) in await store.present(org_id)
    assert (model, 1) not in (await store.state(org_id)).generations
    assert len(await _org_rows(a, org_id)) == 16

    if served_again:
        more = await directory_cases.place(org, "more", b)
        assert more.models[:1] == (model,)
    await org_lists.check(org, org_id)
    assert await _org_rows(a, org_id) == {}
    assert all(m != model for m, _ in await store.present(org_id))


async def test_a_shard_restore_deletes_the_restored_namespaces_rows_on_each_of_their_shards(
    shards: Shards,
) -> None:
    """A restore of an org's rows on shard a deletes every org list row of the org there,
    and on shard b those of the restored namespace spread over both; another namespace of
    the org on b, which serves, keeps its rows, and so does another org."""
    org = unique_org("org-lists-restore")
    a, b = shards.pooled
    docs = await directory_cases.place(org, "docs", a)
    notes = await directory_cases.place(org, "notes", b)
    other = await directory_cases.place(unique_org("org-lists-other"), "docs", a)
    spread = dataclasses.replace(
        docs,
        shards=(ShardRange(0, 0, a), ShardRange(1, 1, b)),
        state="restoring",
        writer_buckets=2,
    )

    def row(entry: content_directory.Entry, i: int) -> dict[str, Any]:
        key = (doc_address(_uri(i)), 1, 0)
        values = np.ones(4, dtype=np.int8)
        list_ = domain.list_id(1, 0)
        return store.code_row(
            entry.org_id, entry.ns_id, entry.models[0], key, values, list_=list_, group_index=0
        )

    ca = await content_directory.writer_client(a)
    cb = await content_directory.writer_client(b)
    await ca.insert(store.SHARD_TABLE, [row(docs, 0), row(other, 1)])
    await cb.insert(store.SHARD_TABLE, [row(docs, 2), row(notes, 3), row(other, 4)])
    await org_lists.after_shard_restore({docs.org_id: org}, ca, a, [spread])
    assert await _org_rows(a, docs.org_id) == {}
    assert {key[0] for key, _ in await _org_rows(b, docs.org_id)} == {notes.ns_id}
    assert len(await _org_rows(a, other.org_id)) == len(await _org_rows(b, other.org_id)) == 1


async def test_a_default_page_of_keys_lists_and_namespaces_binds_on_the_server(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The statements that bind keys, lists or namespaces answer for a page of the default
    size through the test's own ClickHouse, whose form fields hold 128 KiB each: a
    subtraction over 2,500 versions takes the org's 16 out of the sums, and reads and
    deletes over 10,000 versions, 20,000 lists and 8,000 namespaces find only the org's."""
    monkeypatch.setattr(settings, "content_relist_page_rows", 10_000)
    org = unique_org("org-lists-page")
    a, _ = shards.pooled
    docs = await directory_cases.place(org, "docs", a)
    org_id, model, ns_id = docs.org_id, docs.models[0], docs.ns_id
    await _docs(docs, 0, 16)
    await org_lists.check(org, org_id)
    assert (await _mask(a)).summed > 0
    g = (await store.state(org_id)).generations[(model, 1)]
    rows = await _org_rows(a, org_id)
    assert len(rows) == 16 and await _sums(org_id, model, 1)

    def absent(i: int) -> bytes:
        return (10**9 + i).to_bytes(16, "big")

    real = sorted({key for key, _ in rows})
    fakes = [(ns_id, absent(i), 7) for i in range(10_000)]
    c = await content_directory.writer_client(a)
    versions = [SummedVersion(org_id, model, *k, 1) for k in [*real, *fakes[:2_484]]]
    done = await org_lists.subtract(c, a, {org_id: org}, versions, run=3, step="ended", batch=0)
    assert done == len(real) and await _sums(org_id, model, 1) == {}

    doc_versions = [(d, cv) for _, d, cv in fakes]
    assert await store.heads_in(c, org_id, ns_id, doc_versions, domain.GONE) == set()
    assert await store.subtracted(org_id, model, a, [1], fakes) == set()
    found = await store.summed_rows(c, org_id, model, [*real, *fakes], dim=g.dim)
    assert sorted(set(found.keys)) == real
    await store.drop_versions(c, org_id, model, 1, ns_id, doc_versions, summed=True)
    moved = [(domain.list_id(1, 0), ns_id, d, cv, 0) for d, cv in doc_versions]
    await store.drop_moved(c, org_id, model, moved)
    lists = [domain.list_id(1, i) for i in range(20_000)]
    leaves = await store.leaves(org_id, model, 1, lists, from_sums=True)
    assert len(leaves.lists) == g.lists
    assert len((await store.list_rows(c, org_id, model, lists, dim=g.dim)).lists) == 0
    others = [n for n in range(1, 8_001) if n != ns_id]
    many = [ns_id, *others]
    assert await store.holders([org_id, *(org_id + 10**12 + n for n in others)]) == {org_id}
    assert await store.relisted_left(c, org_id, model, 1, many) == {ns_id}
    assert sum((await store.ranges(c, org_id, model, 1, many, 4)).values()) == 16
    every = await store.range_rows(c, org_id, model, many, lists[0], g.lists, dim=g.dim)
    assert len(every.lists) == 16 and set(every.ns_ids.tolist()) == {ns_id}
    versions, full = await store.namespace_versions(c, org_id, model, many, limit=100, after=None)
    assert len(versions) == 16 and not full
    await store.drop_relisted(c, org_id, model, 1, others)
    await store.drop_namespace_model(c, org_id, others, model)
    await store.forget_namespaces(org, org_id, model, a, others)
    await store.drop_restored_namespaces(c, org_id, others)
    assert await _org_rows(a, org_id) == rows
    assert (await store.state(org_id)).generations[(model, 1)].covered == {(a, ns_id)}
