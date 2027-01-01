"""The term statistics on the test's own stores (LOOM_PG_DSN, LOOM_CH_*), under the Postgres
authority (docs/architecture/content-shards.md#term-statistics): the refresh copies what
content shards' `term_df` changed to the cell's `loom.content_term_stats`, writes the same
rows when it reads an hour again and picks up a later delta; an hour of more terms than a
page is read in pages, and a turn cut short carries its rest on; a word only documents
written since the refresh hold is found; a whole-org plan over namespaces on two shards
reads the rollup once and no shard's `term_df`; each namespace is read at its own boundary;
a short list is read whole, what was written since its counts too; and a read cut where a
level ends scans its own range beside other namespaces' longer short lists."""

from __future__ import annotations

import math
import random
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import bm25, ch, content_directory
from server.core.content_directory import Entry
from server.knowledge.app import content_bm25, content_term_stats
from server.knowledge.domain import content_postings as postings
from server.knowledge.store import content_postings as store
from server.knowledge.store import content_search as search_store
from server.knowledge.store import content_term_stats as rollup
from server.settings import settings
from tests.integration import _content_documents as documents
from tests.integration._content_shards import (
    Shards,
    own_shards,
    refresh_term_stats,
    settle_term_changes,
    shard_term_counts,
    term_stats,
)
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = pytest.mark.asyncio

_TEXT = ["alpha beta gamma", "beta gamma delta alpha", "gamma epsilon"]


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with own_shards(monkeypatch) as found:
        # The refresh writes, and the planner reads, the cell's term statistics.
        await ch.get_client().connect()
        content_bm25.reset_cache()
        try:
            yield found
        finally:
            content_bm25.reset_cache()
            await ch.get_client().disconnect()


async def _namespace(
    org: str, namespace: str, shard: int
) -> tuple[ch.ContentShardClient, documents.Ns, Entry]:
    """`namespace` of `org` placed on `shard`, with group 0 namespace-wide."""
    entry = await directory_cases.place(org, namespace, shard)
    c = await content_directory.writer_client(shard)
    ns = documents.Ns(org, namespace, entry.org_id, entry.ns_id)
    await documents.group(c, ns, "", 0, wide=True)
    return c, ns, entry


async def _stamp(ns: documents.Ns, shard: int) -> int:
    rows = await ch.get_client().query_all(
        f"SELECT toUnixTimestamp64Milli(refreshed) AS at FROM {rollup.TABLE} FINAL "
        "WHERE org_id = {org_id:UInt64} AND term = 0 AND ns_id = {ns_id:UInt64} "
        "AND shard = {shard:UInt64}",
        {"org_id": ns.org_id, "ns_id": ns.ns_id, "shard": shard},
    )
    return int(rows[0]["at"])


async def test_the_refresh_copies_the_shards_counts_again_and_picks_up_a_delta(
    shards: Shards,
) -> None:
    shard = shards.pooled[0]
    c, ns, _ = await _namespace(unique_org("ts-refresh"), "docs", shard)
    first = await documents.write(c, ns, "a", _TEXT)
    await refresh_term_stats([shard])
    copied = await term_stats(ns.org_id, ns.ns_id, shard)
    assert copied == await shard_term_counts(c, ns.org_id, ns.ns_id)
    assert set(copied) == {postings.CORPUS_TERM, *(p.term for p in first)}
    assert copied[postings.CORPUS_TERM][:2] == (3, 9)
    stamp = await _stamp(ns, shard)

    # Nothing changed since: the next pass reads no hour and writes nothing.
    await refresh_term_stats([shard])
    assert (
        await term_stats(ns.org_id, ns.ns_id, shard) == copied and await _stamp(ns, shard) == stamp
    )
    # An hour read again writes the same rows.
    await c.execute(
        "INSERT INTO term_changes (org_id, ns_id, term, hour) "
        "SELECT org_id, ns_id, term, toDateTime('2000-01-01 00:00:00', 'UTC') FROM term_df "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
        {"org_id": ns.org_id, "ns_id": ns.ns_id},
    )
    await refresh_term_stats([shard])
    assert await term_stats(ns.org_id, ns.ns_id, shard) == copied
    assert await _stamp(ns, shard) > stamp

    # The document ends and another is written: an ended term is deleted.
    await documents.end(c, ns, "a", first)
    await documents.write(c, ns, "b", ["alpha zeta"])
    await refresh_term_stats([shard])
    now = await term_stats(ns.org_id, ns.ns_id, shard)
    assert now == await shard_term_counts(c, ns.org_id, ns.ns_id)
    assert set(now) == {postings.CORPUS_TERM, *content_bm25.query_terms("alpha zeta")}
    assert now[postings.CORPUS_TERM][:2] == (1, 2)


async def test_an_hour_of_more_terms_than_a_page_is_read_in_pages_and_a_cut_turn_carries_on(
    shards: Shards,
) -> None:
    shard = shards.pooled[0]
    c, ns, _ = await _namespace(unique_org("ts-pages"), "docs", shard)
    page = content_term_stats.PAGE
    words = [f"word{i}" for i in range(page + 500)]
    await documents.write(c, ns, "a", [" ".join(words[j::20]) for j in range(20)])
    await settle_term_changes([shard])
    settle = settings.knowledge_content_term_stats_settle_s
    (hour,) = await rollup.settled_hours(c, settle)
    # A turn whose share of the pass is spent reads one page, carries the rest to a
    # partition a second on and drops the hour.
    result = content_term_stats.Result()
    pace = content_term_stats._Pace()
    assert await content_term_stats._turn(shard, time.monotonic(), [], pace, result)
    assert (result.hours, result.carried, result.rows) == (0, 1, page)
    (rest,) = await rollup.settled_hours(c, settle)
    assert rest.partition == str(int(hour.partition) + 1)
    left = await c.query_all(
        "SELECT count() AS n FROM term_changes WHERE _partition_id = {p:String}",
        {"p": rest.partition},
    )
    assert int(left[0]["n"]) == len(words) + 1 - page
    # The next pass reads the rest, the corpus row with it.
    await content_term_stats.refresh([shard])
    copied = await term_stats(ns.org_id, ns.ns_id, shard)
    assert len(copied) == len(words) + 1
    assert copied == await shard_term_counts(c, ns.org_id, ns.ns_id)
    assert not await rollup.settled_hours(c, settle)


async def test_a_word_only_documents_written_since_the_refresh_hold_is_found(
    shards: Shards,
) -> None:
    shard = shards.pooled[0]
    c, ns, _ = await _namespace(unique_org("ts-new-word"), "docs", shard)
    await documents.write(c, ns, "a", _TEXT)
    await refresh_term_stats([shard])
    await documents.write(c, ns, "b", ["alpha newword"])
    terms = content_bm25.query_terms("newword")
    scope = await content_bm25.scope_stats(
        ns.org_id, [(ns.ns_id, shard)], terms, max_age_s=math.inf
    )
    assert scope.terms == {}
    plan = content_bm25.lexical_plan(scope, terms, {ns.ns_id: 1.0})
    assert [r.limit is not None for r in plan.reads] == [True]
    # The candidate statement's lexical arm, the reader's bitmap holding group index 0.
    params: dict[str, Any] = {"org_id": ns.org_id, "rg": [0]}
    summed = plan.summed
    arm = search_store.lexical_sql(params, [ns.ns_id], plan.reads, summed.idfs, summed.avgdl, 10)
    rows = await c.query_all(f"WITH bitmapBuild({{rg:Array(UInt32)}}) AS _r0 {arm}", params)
    assert {int(r["doc_key8"]) for r in rows} == {postings.doc_key8(documents.doc_key("b"))}


async def test_a_whole_org_plan_reads_the_rollup_once_and_no_shards_term_df(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every term of so small a scope is in more than a tenth of its chunks.
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 1.0)
    org = unique_org("ts-plan")
    a, b = shards.pooled
    placed: list[tuple[ch.ContentShardClient, documents.Ns, Entry]] = [
        await _namespace(org, "one", a),
        await _namespace(org, "two", a),
        await _namespace(org, "three", b),
    ]
    for i, (c, ns, _) in enumerate(placed):
        await documents.write(c, ns, "doc", _TEXT[: i + 1])
    await refresh_term_stats([a, b])
    terms = content_bm25.query_terms("alpha gamma epsilon unseenword")
    entries = [entry for _, _, entry in placed]
    org_id = entries[0].org_id
    scope_slices = content_bm25.slices(entries)
    assert {shard for _, shard in scope_slices} == {a, b}

    tag = f"it-scope-{uuid.uuid4().hex[:12]}"
    with ch.query_tag(tag):
        scope = await content_bm25.scope_stats(org_id, scope_slices, terms, max_age_s=math.inf)
        plan = content_bm25.lexical_plan(scope, terms, dict.fromkeys(scope.namespaces, 1.0))
        # A second search of the scope is served from the process's entry.
        again = await content_bm25.scope_stats(org_id, scope_slices, terms, max_age_s=math.inf)
        assert again == scope
    # The scope's three documents: 1 + 2 + 3 chunks of 3, 4 and 2 words.
    assert (scope.chunks, scope.length) == (6, 3 + (3 + 4) + (3 + 4 + 2))
    one, two, three = (ns.ns_id for _, ns, _ in placed)
    assert {t: {ns: s.chunks for ns, s in held.items()} for t, held in scope.terms.items()} == {
        postings.term_id("alpha"): {one: 1, two: 2, three: 2},
        postings.term_id("gamma"): {one: 1, two: 2, three: 3},
        postings.term_id("epsilon"): {three: 1},
    }
    assert plan.summed.n == 6 and set(plan.summed.idfs) == set(terms)
    # Each held list is within the budget, so read whole in its namespace; a namespace that
    # holds no posting of a word reads it to the target.
    target = math.ceil(
        settings.knowledge_content_lexical_read_margin
        * settings.knowledge_content_lexical_postings_per_term
    )
    held = {postings.TermRead(ns, t) for t, by_ns in scope.terms.items() for ns in by_ns}
    unheld = {
        postings.TermRead(ns, t, limit=target)
        for t in terms
        for ns in (one, two, three)
        if ns not in scope.terms.get(t, {})
    }
    assert set(plan.reads) == held | unheld and len(plan.reads) == 3 * len(terms)
    assert plan.cut == frozenset()

    client = ch_client_from_env()
    try:
        client.command("SYSTEM FLUSH LOGS query_log")
        found = client.query(
            "SELECT query_kind, tables FROM system.query_log "
            "WHERE type = 'QueryFinish' AND splitByChar(' ', log_comment)[1] = {tag:String} "
            "AND event_date >= yesterday()",
            parameters={"tag": tag},
        ).result_rows
    finally:
        client.close()
    assert [(kind, rollup.TABLE in tables) for kind, tables in found] == [("Select", True)]
    shard_tables = {f"{db}.term_df" for db in shards.databases}
    assert not [t for _, tables in found for t in tables if t in shard_tables]


# -- each namespace's boundary ------------------------------------------------------------


async def _bulk(c: ch.ContentShardClient, ns: documents.Ns, prefix: str, texts: list[str]) -> None:
    """Documents `prefix`-0, `prefix`-1, ... of one chunk each, `texts`, written as one
    batch: their postings in one insert and their `term_df` delta in another. Each its own
    document key, so a key cut takes a share of them."""
    rows = [
        row
        for i, text in enumerate(texts)
        for row in postings.posting_rows(
            org_id=ns.org_id,
            ns_id=ns.ns_id,
            doc_key=documents.doc_key(f"{prefix}-{i}"),
            content_version=1,
            group_index=0,
            chunks=[postings.Chunk(0, text)],
        )[0]
    ]
    await store.insert_postings(c, rows)
    delta = postings.term_counts(rows, chunk_sign=1, posting_sign=1)
    await store.insert_term_counts(c, delta, f"{ns.ns_id}:{prefix}")


def _texts(n: int, *, pad: int, seed: int, word: str = "alpha") -> list[str]:
    """`n` chunks, each holding `word` one to three times among `pad` other words."""
    rng = random.Random(seed)
    return [" ".join([word] * rng.choice([1, 1, 2, 3]) + ["padding"] * pad) for _ in range(n)]


async def _arm(
    c: ch.ContentShardClient, org_id: int, ns_ids: list[int], plan: postings.LexicalPlan
) -> list[dict[str, Any]]:
    """A shard's lexical arm of the candidate statement over `ns_ids`, each namespace's
    bitmap holding group index 0, keeping every candidate."""
    params: dict[str, Any] = {"org_id": org_id}
    bitmaps = []
    for i, ns in enumerate(ns_ids):
        params[f"rn{i}"] = ns
        bitmaps.append(f"bitmapBuild([toUInt32(0)]) AS _r{i}")
    summed = plan.summed
    arm = search_store.lexical_sql(params, ns_ids, plan.reads, summed.idfs, summed.avgdl, 100_000)
    return await c.query_all(f"WITH {', '.join(bitmaps)} {arm}", params)


async def _best(
    c: ch.ContentShardClient, ns: documents.Ns, term: int, plan: postings.LexicalPlan, n: int
) -> tuple[set[tuple[int, int]], int]:
    """The best `n` postings of `term` in `ns` by BM25 with the plan's statistics, of a
    full read of its postings, as (posting key, chunk), and how many postings it holds."""
    rows = await c.query_all(
        "SELECT doc_key8, chunk, term_count, chunk_length FROM postings "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND term = {term:UInt64}",
        {"org_id": ns.org_id, "ns_id": ns.ns_id, "term": term},
    )
    idf, avgdl = plan.summed.idfs[term], plan.summed.avgdl

    def order(r: dict[str, Any]) -> tuple[float, int, int]:
        tf, dl = float(r["term_count"]), float(r["chunk_length"])
        return -bm25.term(tf, idf, dl=dl, avgdl=avgdl), int(r["doc_key8"]), int(r["chunk"])

    # Equal scores by posting key, the order a cut at a level takes them in.
    scored = sorted(rows, key=order)
    return {(int(r["doc_key8"]), int(r["chunk"])) for r in scored[:n]}, len(rows)


async def test_each_namespace_is_read_at_its_own_boundary_and_keeps_its_own_best(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    budget = 16
    monkeypatch.setattr(settings, "knowledge_content_lexical_postings_per_term", budget)
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 1.0)
    org = unique_org("ts-boundary")
    a, b = shards.pooled
    # Short chunks weigh most, long ones least; small's list is within the target.
    heavy = await _namespace(org, "heavy", a)
    light = await _namespace(org, "light", b)
    small = await _namespace(org, "small", a)
    for (c, ns, _), n, pad in ((heavy, 240, 3), (light, 120, 300), (small, 10, 20)):
        await _bulk(c, ns, "doc", _texts(n, pad=pad, seed=ns.ns_id))
    await refresh_term_stats([a, b])
    entries = [entry for _, _, entry in (heavy, light, small)]
    alpha = postings.term_id("alpha")
    scope = await content_bm25.scope_stats(
        entries[0].org_id, content_bm25.slices(entries), [alpha], max_age_s=math.inf
    )
    plan = content_bm25.lexical_plan(scope, [alpha], dict.fromkeys(scope.namespaces, 1.0))
    assert plan.cut == {heavy[1].ns_id, light[1].ns_id}

    found: dict[int, set[tuple[int, int]]] = {}
    for c, ns_ids in ((heavy[0], [heavy[1].ns_id, small[1].ns_id]), (light[0], [light[1].ns_id])):
        for r in await _arm(c, entries[0].org_id, ns_ids, plan):
            found.setdefault(int(r["ns_id"]), set()).add((int(r["doc_key8"]), int(r["chunk"])))
    for c, ns, _ in (heavy, light, small):
        best, held = await _best(c, ns, alpha, plan, budget)
        assert best <= found[ns.ns_id]
        if held > 2 * budget:
            assert 1.5 * budget <= len(found[ns.ns_id]) <= 2.5 * budget
        else:
            assert len(found[ns.ns_id]) == held
    # One boundary over the whole scope leaves the light namespace nothing.
    whole = postings.merged([s for held in scope.terms.values() for s in held.values()])
    one = postings.term_read(0, alpha, whole, 2 * budget)
    assert one.level is not None and one.level < scope.terms[alpha][light[1].ns_id].crossings[0][0]


async def test_short_lists_read_their_postings_and_at_most_a_granule_more_a_range(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every chunk the statistics count holds every word.
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 1.0)
    org = unique_org("ts-short")
    a, b = shards.pooled
    words = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "theta", "kappa"]
    placed = [await _namespace(org, f"ns{i}", (a, b)[i % 2]) for i in range(8)]
    rng = random.Random(8)
    for c, ns, _ in placed:
        # Six chunks of every word, and other terms enough for each namespace's partition
        # to span many granules.
        await _bulk(c, ns, "doc", [" ".join(words)] * 6)
        filler = [
            postings.Posting(
                ns.org_id, ns.ns_id, rng.getrandbits(64), rng.randrange(1024),
                rng.getrandbits(64), 1, 0, 1, 10, 0, 0, 0,
            )
            for _ in range(20_000)
        ]  # fmt: skip
        await store.insert_postings(c, filler)
    for shard in (a, b):
        c = await content_directory.writer_client(shard)
        await c.execute("OPTIMIZE TABLE postings FINAL")
    await refresh_term_stats([a, b])
    entries = [entry for _, _, entry in placed]
    org_id = entries[0].org_id
    terms = [postings.term_id(w) for w in words]
    scope = await content_bm25.scope_stats(
        org_id, content_bm25.slices(entries), terms, max_age_s=math.inf
    )
    plan = content_bm25.lexical_plan(scope, terms, dict.fromkeys(scope.namespaces, 1.0))
    assert plan.cut == frozenset() and len(plan.reads) == 64
    assert all(r == postings.TermRead(r.ns_id, r.term) for r in plan.reads)

    tag = f"it-short-{uuid.uuid4().hex[:12]}"
    with ch.query_tag(tag):
        for shard in (a, b):
            c = await content_directory.writer_client(shard)
            on = [e.ns_id for e in entries if e.shard_ids() == (shard,)]
            assert len(await _arm(c, org_id, on, plan)) == 6 * len(on)
    client = ch_client_from_env()
    try:
        client.command("SYSTEM FLUSH LOGS query_log")
        [(read,)] = client.query(
            "SELECT sum(read_rows) FROM system.query_log WHERE type = 'QueryFinish' "
            "AND splitByChar(' ', log_comment)[1] = {tag:String} AND event_date >= yesterday()",
            parameters={"tag": tag},
        ).result_rows
    finally:
        client.close()
    # 64 lists of 6 postings, each one range of the one part of its partition.
    granule, ranges, held = 2048, 64, 64 * 6
    assert held <= read <= held + 2 * granule * ranges
    assert (read - held) / ranges <= granule


async def test_a_short_list_that_grows_before_the_refresh_is_read_whole_then_cut(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    budget = 16
    monkeypatch.setattr(settings, "knowledge_content_lexical_postings_per_term", budget)
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 1.0)
    shard = shards.pooled[0]
    c, ns, entry = await _namespace(unique_org("ts-grow"), "docs", shard)
    alpha = postings.term_id("alpha")
    await _bulk(c, ns, "counted", ["alpha padding padding padding"] * 5)
    await refresh_term_stats([shard])

    async def read() -> tuple[postings.LexicalPlan, set[int]]:
        content_bm25.reset_cache()
        scope = await content_bm25.scope_stats(
            ns.org_id, [(ns.ns_id, shard)], [alpha], max_age_s=math.inf
        )
        plan = content_bm25.lexical_plan(scope, [alpha], {ns.ns_id: 1.0})
        return plan, {int(r["doc_key8"]) for r in await _arm(c, ns.org_id, [ns.ns_id], plan)}

    def keys(prefix: str, n: int) -> set[int]:
        return {postings.doc_key8(documents.doc_key(f"{prefix}-{i}")) for i in range(n)}

    # Written since the refresh, past the last counted level: one posting, then ten heavier
    # and forty more past it. Each is read until the refresh.
    await _bulk(c, ns, "one", ["alpha " + "padding " * 200])
    plan, found = await read()
    assert plan.reads == (postings.TermRead(ns.ns_id, alpha),)
    assert found == keys("counted", 5) | keys("one", 1)
    await _bulk(c, ns, "heavier", ["alpha alpha padding"] * 10)
    await _bulk(c, ns, "lighter", ["alpha " + "padding " * 200] * 40)
    plan, found = await read()
    assert plan.cut == frozenset()
    since = keys("one", 1) | keys("heavier", 10) | keys("lighter", 40)
    assert found == keys("counted", 5) | since
    # Once the refresh counts them, the list is cut at its boundary.
    await refresh_term_stats([shard])
    plan, found = await read()
    assert plan.cut == {ns.ns_id}
    assert 1.5 * budget <= len(found) <= 2.5 * budget
    assert keys("counted", 5) | keys("heavier", 10) <= found


async def test_a_list_cut_where_a_level_ends_scans_its_own_range_beside_longer_short_lists(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    budget = 16
    monkeypatch.setattr(settings, "knowledge_content_lexical_postings_per_term", budget)
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 1.0)
    org = unique_org("ts-level-end")
    shard = shards.pooled[0]
    cut = await _namespace(org, "cut", shard)
    short = await _namespace(org, "short", shard)
    alpha = postings.term_id("alpha")
    rng = random.Random(12)

    def posting(ns: documents.Ns, level: int) -> postings.Posting:
        return postings.Posting(
            ns.org_id, ns.ns_id, alpha, level, rng.getrandbits(64), 1, 0, 1, 10, 0, 0, 0
        )

    # The cut list: eight postings a level at levels 0 to 3, so the target of 32 ends where
    # level 3 ends, and 20,000 more at levels 100 to 999. The short list: three at level
    # 950, past every level the cut reads.
    lists = [
        (cut, [posting(cut[1], lv) for lv in range(4) for _ in range(8)]),
        (cut, [posting(cut[1], 100 + i % 900) for i in range(20_000)]),
        (short, [posting(short[1], 950) for _ in range(3)]),
    ]
    for i, ((c, ns, _), rows) in enumerate(lists):
        await store.insert_postings(c, rows)
        delta = postings.term_counts(rows, chunk_sign=1, posting_sign=1)
        await store.insert_term_counts(c, delta, f"{ns.ns_id}:{i}")
    await refresh_term_stats([shard])
    entries = [cut[2], short[2]]
    scope = await content_bm25.scope_stats(
        entries[0].org_id, content_bm25.slices(entries), [alpha], max_age_s=math.inf
    )
    plan = content_bm25.lexical_plan(scope, [alpha], dict.fromkeys(scope.namespaces, 1.0))
    assert set(plan.reads) == {
        postings.TermRead(cut[1].ns_id, alpha, 4),
        postings.TermRead(short[1].ns_id, alpha),
    }

    tag = f"it-level-end-{uuid.uuid4().hex[:12]}"
    with ch.query_tag(tag):
        found = await _arm(cut[0], entries[0].org_id, [cut[1].ns_id, short[1].ns_id], plan)
    assert len(found) == 32 + 3
    client = ch_client_from_env()
    try:
        client.command("SYSTEM FLUSH LOGS query_log")
        [(read,)] = client.query(
            "SELECT sum(read_rows) FROM system.query_log WHERE type = 'QueryFinish' "
            "AND splitByChar(' ', log_comment)[1] = {tag:String} AND event_date >= yesterday()",
            parameters={"tag": tag},
        ).result_rows
    finally:
        client.close()
    # Two ranges, each its postings and at most a granule either side: none of the cut
    # list's levels up to 950.
    assert read <= 32 + 3 + 2 * 2 * 2048
