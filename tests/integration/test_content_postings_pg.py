"""Postings and term counts on content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*),
under the Postgres authority (docs/architecture/content-shards.md#postings-and-term-counts):
a retried delta adds nothing; the marked namespace's recount corrects a delta counted twice,
in one term range or several and with heavy terms read in document slices, finds nothing in
exact counts, clears the mark in the check that ends the sweep, and repeats a pass killed
before it clears the mark; a restore's recount reads its ranges at once and writes what it
writes reading them one at a time; the start check finds a mark beside a shard that does not
answer; a pass whose lease went stale after its reads writes nothing; a pass's reads are
bounded by half of its time, not the read class's deadline, and a pass without twice that
deadline left sends none; a batch in flight at a read holds back only the keys its document
holds; the statistics leave out what a reader of the namespace may not see; and the lexical
leg, planned from the cell's term statistics, reads a bounded range of a term at any number
of parts, a stale posting count changes only what it reads, and a narrow reader's leg finds
its best rows. A retried delta adds no second row of an hour to `term_changes` either, on
any server profile."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import AsyncIterator, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.codegen import content_schema
from scripts.gates.testsupport.fault_gate import directory_cases, recount_cases
from server.core import ch, content_directory
from server.core.schema import content_migrate
from server.knowledge.app import content_bm25, content_recount
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain.content_postings import Chunk
from server.knowledge.domain.hidden_text import ChunkMark
from server.knowledge.store import content_postings as store
from server.knowledge.store import content_search as search_store
from server.settings import settings
from server.workers import leader, pass_context
from tests.integration import _content_documents as documents
from tests.integration._content_shards import (
    Shards,
    own_shards,
    refresh_term_stats,
    term_changes,
    term_changes_unmerged,
)
from tests.integration._resources import (
    LEVEL_WITH_THE_VIEW_SETTING_OFF,
    add_insert_settings,
    ch_client_from_env,
    unique_org,
)

pytestmark = pytest.mark.asyncio

_SETTLE_S = 0.5
_HIDDEN = ChunkMark("screen", "ab" * 32, 1)


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with own_shards(monkeypatch) as found:
        monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", _SETTLE_S)
        # The refresh writes, and the planner reads, the cell's term statistics.
        await ch.get_client().connect()
        content_bm25.reset_cache()
        try:
            yield found
        finally:
            content_bm25.reset_cache()
            await ch.get_client().disconnect()


async def _namespace(
    shard: int, label: str, namespace: str = "docs"
) -> tuple[ch.ContentShardClient, documents.Ns]:
    """A namespace of an org of its own placed on `shard`, with group 0 namespace-wide."""
    org = unique_org(label)
    entry = await directory_cases.place(org, namespace, shard)
    c = await content_directory.writer_client(shard)
    ns = documents.Ns(org, namespace, entry.org_id, entry.ns_id)
    await documents.group(c, ns, "", 0, wide=True)
    return c, ns


async def _mark(c: ch.ContentShardClient, ns: documents.Ns) -> store.Mark:
    await store.mark_recount(
        c, org_id=ns.org_id, ns_id=ns.ns_id, org=ns.org, namespace=ns.namespace
    )
    (mark,) = [m for m in await store.marks(c) if (m.org_id, m.ns_id) == (ns.org_id, ns.ns_id)]
    return mark


async def _marked(c: ch.ContentShardClient, ns: documents.Ns) -> bool:
    return any((m.org_id, m.ns_id) == (ns.org_id, ns.ns_id) for m in await store.marks(c))


async def _quiet() -> None:
    """Wait until the documents written so far are older than the recount's settle time
    before its reads, so none of them holds a correction back."""
    await asyncio.sleep(2 * _SETTLE_S)


async def test_a_retried_delta_adds_nothing(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry adds nothing to `term_df`, and no second `term_changes` row of an hour, even
    at a `compatibility` level whose default for the view's deduplication is 0."""
    c, ns = await _namespace(shards.pooled[0], "tp-retry")
    async with term_changes_unmerged(c):
        rows = await documents.write(c, ns, "doc", ["alpha beta beta", "gamma alpha"])
        want = documents.expected((rows, True))
        assert await documents.term_df(c, ns) == want
        key = documents.doc_key("doc")
        added = postings.term_counts(rows, chunk_sign=1, posting_sign=1)
        token = postings.dedup_token(ns.org_id, ns.ns_id, key, 1, "add@1")
        await store.insert_term_counts(c, added, token)
        assert await documents.term_df(c, ns) == want
        with monkeypatch.context() as m:
            add_insert_settings(c, m, {"compatibility": LEVEL_WITH_THE_VIEW_SETTING_OFF})
            await store.insert_term_counts(c, added, token)
        assert await documents.term_df(c, ns) == want
        terms = {r.term for r in added}
        assert await term_changes(c, ns.org_id, ns.ns_id) == {(t, 1) for t in terms}
    await documents.end(c, ns, "doc", rows)
    ended = postings.term_counts(rows, chunk_sign=-1, posting_sign=-1)
    await store.insert_term_counts(
        c, ended, postings.dedup_token(ns.org_id, ns.ns_id, key, 1, "end@2")
    )
    assert await documents.term_df(c, ns) == {}
    # The same delta of another namespace on the shard is a delta of its own.
    c, other = await _namespace(shards.pooled[0], "tp-retry-other")
    again = await documents.write(c, other, "doc", ["alpha beta beta", "gamma alpha"])
    assert await documents.term_df(c, other) == documents.expected((again, True))


async def test_the_recount_corrects_a_delta_counted_twice_and_finds_nothing_in_exact_counts(
    shards: Shards,
) -> None:
    shard = shards.pooled[0]
    c, ns = await _namespace(shard, "tp-recount")
    await documents.group(c, ns, "private", 1, wide=False)
    plain = await documents.write(
        c, ns, "plain", ["alpha beta", Chunk(1, "beta gamma", "", _HIDDEN)]
    )
    private = await documents.write(
        c, ns, "private", ["alpha delta"], group_name="private", group_index=1, counted=False
    )
    labelled = await documents.write(
        c, ns, "labelled", ["alpha zeta"], label_set_id=7, counted=False
    )
    old = await documents.write(c, ns, "edited", ["epsilon"])
    new = await documents.write(c, ns, "edited", ["epsilon eta"], version=2)
    await documents.end(c, ns, "edited", old, state="superseded")
    want = documents.expected((plain, True), (private, False), (labelled, False), (new, True))
    assert await documents.term_df(c, ns) == want
    assert await store.recount(c, ns.org_id, ns.ns_id) == []

    twice = postings.term_counts(plain, chunk_sign=1, posting_sign=1)
    await store.insert_term_counts(c, twice, f"{ns.org}:retried")
    corrections = await store.recount(c, ns.org_id, ns.ns_id)
    assert sorted(corrections) == sorted(
        r._replace(chunks=-r.chunks, postings=-r.postings) for r in twice
    )
    await _mark(c, ns)
    await _quiet()
    result = await content_recount.recount([shard])
    assert result.held == 0 and result.corrections >= len(twice)
    assert await documents.term_df(c, ns) == want
    assert not await _marked(c, ns)


async def test_a_recount_in_term_ranges_ends_exact(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace of more postings than a range holds is read a range at a time and ends
    with the counts the postings give."""
    shard = shards.pooled[0]
    c, ns = await _namespace(shard, "tp-ranges")
    rows = await documents.write(c, ns, "doc", ["alpha beta gamma", "delta epsilon zeta eta"])
    rows += await documents.write(c, ns, "other", ["theta iota kappa lambda"])
    want = await documents.term_df(c, ns)
    twice = postings.term_counts(rows, chunk_sign=1, posting_sign=1)
    await store.insert_term_counts(c, twice, f"{ns.org}:retried")
    await _mark(c, ns)
    await _quiet()
    monkeypatch.setattr(settings, "knowledge_content_recount_range_postings", 6)
    reads: list[tuple[int, int]] = []
    recount = store.recount

    async def counted(*args: Any) -> list[postings.TermCount]:
        reads.append(args[3:5])
        return await recount(*args)

    monkeypatch.setattr(store, "recount", counted)
    result = await content_recount.recount([shard])
    # 22 postings as the doubled term_df counts them, 6 a range: 4 ranges, each read once.
    assert len(reads) == 4 and len(set(reads)) == 4
    assert result.recounted == 1 and result.held == 0
    assert await documents.term_df(c, ns) == want
    assert not await _marked(c, ns)


async def test_heavy_terms_read_in_document_slices_end_exact(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The corpus term and a term in every chunk hold more postings than a range: each is
    read a document-key slice at a time, apart from its range, and the counts end exact."""
    shard = shards.pooled[0]
    c, ns = await _namespace(shard, "tp-heavy")
    rows = await documents.write(c, ns, "a", ["alpha beta", "alpha gamma"])
    rows += await documents.write(c, ns, "b", ["alpha delta"])
    want = await documents.term_df(c, ns)
    twice = postings.term_counts(rows, chunk_sign=1, posting_sign=1)
    await store.insert_term_counts(c, twice, f"{ns.org}:retried")
    await _mark(c, ns)
    await _quiet()
    monkeypatch.setattr(settings, "knowledge_content_recount_range_postings", 2)
    found = await store.plan(c, ns.org_id, ns.ns_id, 2)
    alpha = postings.term_id("alpha")
    # 3 corpus postings; alpha's 3 postings counted twice.
    assert found.heavy == {postings.CORPUS_TERM: 3, alpha: 6} and found.postings == 12
    slices: list[int] = []
    term_slice = store.term_slice

    async def counted(*args: Any) -> store.Counts:
        slices.append(args[3])
        return await term_slice(*args)

    monkeypatch.setattr(store, "term_slice", counted)
    result = await content_recount.recount([shard])
    assert sorted(slices) == sorted([postings.CORPUS_TERM] * 2 + [alpha] * 3)
    assert result.recounted == 1 and result.held == 0
    assert await documents.term_df(c, ns) == want
    assert not await _marked(c, ns)


async def test_a_recount_now_reads_its_ranges_at_once_and_writes_what_one_at_a_time_does(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two namespaces of the same documents, each with every delta counted twice and heavy
    terms read in slices: `recount_now` at 4 ranges at a time on one and at 1 on the other
    writes the same corrections of each range and leaves both exact. Run again with the
    same run it writes nothing, and its corrections sent again add nothing."""
    shard = shards.pooled[0]
    monkeypatch.setattr(settings, "knowledge_content_recount_range_postings", 2)
    insert, recount = store.insert_term_counts, store.recount
    sent: dict[int, list[tuple[list[postings.TermCount], str]]] = {}
    # Range statements running now, and the most at once.
    running = most = 0

    async def recorded(
        c: ch.ContentShardClient, rows: Sequence[postings.TermCount], token: str
    ) -> None:
        sent.setdefault(rows[0].ns_id, []).append((list(rows), token))
        await insert(c, rows, token)

    async def counted(*args: Any) -> list[postings.TermCount]:
        nonlocal running, most
        running += 1
        most = max(most, running)
        try:
            return await recount(*args)
        finally:
            running -= 1

    monkeypatch.setattr(store, "recount", counted)
    # Each range's corrections, by its first term, as the same rows of either namespace.
    corrections: dict[int, dict[int, list[tuple[int, int, int, int]]]] = {}
    for concurrency, label in ((4, "tp-now-a"), (1, "tp-now-b")):
        c, ns = await _namespace(shard, label)
        rows = await documents.write(c, ns, "a", ["alpha beta", "alpha gamma"])
        rows += await documents.write(c, ns, "b", ["alpha delta epsilon", "zeta eta"])
        want = await documents.term_df(c, ns)
        twice = postings.term_counts(rows, chunk_sign=1, posting_sign=1)
        await insert(c, twice, f"{ns.org}:retried")
        found = await store.plan(c, ns.org_id, ns.ns_id, 2)
        # 18 postings as the doubled term_df counts them, alpha's 6 apart, 2 a range.
        assert (
            len(postings.recount_steps(found.postings, found.heavy, 2, 0, postings.LAST_TERM)) == 6
        )
        monkeypatch.setattr(settings, "knowledge_content_recount_now_concurrency", concurrency)
        monkeypatch.setattr(store, "insert_term_counts", recorded)
        most = 0
        assert await content_recount.recount_now(c, ns.org_id, ns.ns_id, "it-now") > 0
        assert most == concurrency
        assert await documents.term_df(c, ns) == want
        assert await content_recount.recount_now(c, ns.org_id, ns.ns_id, "it-now") == 0
        monkeypatch.setattr(store, "insert_term_counts", insert)
        for written, token in sent[ns.ns_id]:
            await insert(c, written, token)
        assert await documents.term_df(c, ns) == want
        corrections[concurrency] = {
            int(token.rsplit(":", 2)[1]): [(r.term, r.level, r.chunks, r.postings) for r in written]
            for written, token in sent[ns.ns_id]
        }
    assert len(corrections[1]) > 1 and corrections[4] == corrections[1]


async def test_a_sweeps_last_check_clears_its_mark_before_the_next_check(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two marked namespaces, each with a delta counted twice: the check that ends the first
    one's sweep clears its mark, so at the second one's check the first is exact and no
    longer marked."""
    shard = shards.pooled[0]
    marked: list[tuple[documents.Ns, Any]] = []
    for label in ("tp-clear-a", "tp-clear-b"):
        c, ns = await _namespace(shard, label)
        plain = await documents.write(c, ns, "plain", ["alpha beta"])
        twice = postings.term_counts(plain, chunk_sign=1, posting_sign=1)
        await store.insert_term_counts(c, twice, f"{ns.org}:retried")
        await _mark(c, ns)
        marked.append((ns, documents.expected((plain, True))))
    # The pass takes them in key order.
    first, second = sorted(marked, key=lambda found: (found[0].org_id, found[0].ns_id))
    await _quiet()
    # Each check's namespace, and whether the first one was still marked and exact then.
    at_checks: list[tuple[int, int, bool, bool]] = []
    written_since = store.written_since

    async def recorded(c: ch.ContentShardClient, org_id: int, ns_id: int, since: int) -> bool:
        ns, want = first
        at_checks.append(
            (org_id, ns_id, await _marked(c, ns), await documents.term_df(c, ns) == want)
        )
        return await written_since(c, org_id, ns_id, since)

    monkeypatch.setattr(store, "written_since", recorded)
    result = await content_recount.recount([shard])
    assert at_checks == [
        (first[0].org_id, first[0].ns_id, True, False),
        (second[0].org_id, second[0].ns_id, False, True),
    ]
    assert result.recounted == 2
    for ns, want in (first, second):
        assert await documents.term_df(c, ns) == want and not await _marked(c, ns)


async def test_a_recount_killed_before_it_clears_its_mark_is_repeated(shards: Shards) -> None:
    assert await recount_cases.recount_killed_midway(shards.pooled[0]) == []


async def test_a_shard_that_does_not_answer_leaves_the_start_check_to_the_others(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A serving shard on a service that takes connections and never answers, read before
    the shard that holds a mark. The start check cuts its connect at the shard's own bound,
    half the supervisor's, and still finds the mark; with the mark cleared it reads "not
    due" within the supervisor's bound, which never fires."""
    from server.knowledge.workers import content_recount as worker
    from server.workers import registry, supervisor

    monkeypatch.setattr(supervisor, "FIRST_PASS_DUE_TIMEOUT_SECONDS", 6.0)
    monkeypatch.setattr(worker, "FIRST_PASS_DUE_TIMEOUT_SECONDS", 6.0)
    caplog.set_level(logging.WARNING)
    done = asyncio.Event()

    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Held until the test ends, then closed: the server's close waits for it.
        await done.wait()
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    endpoint = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
    prefix = shards.databases[0].rpartition("_")[0]
    spec = registry.worker_spec("content_recount")
    registered: list[int] = []
    try:
        async with content_directory.writing() as w:
            await content_directory.register_warehouse(w, f"{prefix}-silent", endpoint, endpoint)
            for warehouse, database in (("silent", "silent"), ("pooled", "later")):
                registered.append(
                    await content_directory.register_shard(
                        w, "pooled", "", f"{prefix}-{warehouse}", f"{prefix}_{database}", 1 << 40
                    )
                )
        hung, later = registered
        # Read again at once, as the registration's notice would have this process read it.
        content_directory.clear()
        await content_migrate.apply_shard(later)
        assert (await content_directory.serving_shards())[-2:] == [hung, later]
        c, ns = await _namespace(later, "tp-silent")
        await _mark(c, ns)
        assert await supervisor.first_pass_is_due(spec)
        for pass_name in (store.RECOUNT, store.UNEMBEDDED):
            for mark in await store.marks(c, pass_name):
                await store.clear_mark(c, mark, pass_name)
        assert not await supervisor.first_pass_is_due(spec)
        warned = [
            r.getMessage()
            for r in caplog.records
            if "start check" in r.getMessage() or "first_pass_due" in r.getMessage()
        ]
        assert warned == 2 * [
            f"content_recount: shard {hung} did not answer the start check: TimeoutError()"
        ]
    finally:
        if registered:
            async with content_directory.writing() as w:
                for shard in registered:
                    await content_directory.set_shard_state(w, shard, content_directory.REPLACED)
            admin = await content_directory.endpoint_client(shards.writer)
            await admin.execute(f"DROP DATABASE IF EXISTS {prefix}_later SYNC")
        done.set()
        server.close()
        await server.wait_closed()


async def _stale_pass(shard: int) -> None:
    """A supervised pass that ends because its lease went stale."""
    pass_context.begin("content_recount")
    try:
        with pytest.raises(pass_context.PassStopped):
            await content_recount.recount([shard])
    finally:
        pass_context.clear()


async def test_a_runner_whose_lease_went_stale_after_its_reads_writes_nothing(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass whose workers lease goes stale after a step's reads leaves `term_df` and the
    mark as they are. When the next runner reads the same drift meanwhile, it corrects the
    drift and clears the mark, and the stale runner then adds nothing: one correction."""
    shard = shards.pooled[0]
    c, ns = await _namespace(shard, "tp-stale")
    plain = await documents.write(c, ns, "plain", ["alpha beta"])
    twice = postings.term_counts(plain, chunk_sign=1, posting_sign=1)
    await store.insert_term_counts(c, twice, f"{ns.org}:retried")
    drifted = await documents.term_df(c, ns)
    await _mark(c, ns)
    await _quiet()
    stale = False
    monkeypatch.setattr(
        leader, "current", lambda: SimpleNamespace(fresh=lambda: False) if stale else None
    )
    written_since = store.written_since

    async def stale_after_the_reads(*args: Any) -> bool:
        nonlocal stale
        stale = True
        return await written_since(*args)

    monkeypatch.setattr(store, "written_since", stale_after_the_reads)
    await _stale_pass(shard)
    assert await documents.term_df(c, ns) == drifted and await _marked(c, ns)

    async def next_runner() -> content_recount.Result:
        pass_context.clear()  # this task's copy of the context: outside the stale pass
        return await content_recount.recount([shard])

    # Asserted after the stale pass: an assertion inside the patched read would be caught
    # as that namespace's failure and hidden.
    next_result: content_recount.Result | None = None

    async def next_runner_reads_the_same_drift(*args: Any) -> bool:
        nonlocal stale, next_result
        if not stale:
            stale = True
            next_result = await asyncio.create_task(next_runner())
        return await written_since(*args)

    stale = False
    monkeypatch.setattr(store, "written_since", next_runner_reads_the_same_drift)
    await _stale_pass(shard)
    assert next_result is not None
    assert next_result.recounted == 1 and next_result.corrections == len(twice)
    assert await documents.term_df(c, ns) == documents.expected((plain, True))
    assert not await _marked(c, ns)


# A marker of each of the recount's reads, as the query log shows its text.
_RECOUNT_READS = {
    "plan": "AS heavy",
    "now_ms": "now64(3)) AS ms",
    "range": "FROM postings AS p",
    "written_since": "SELECT 1 AS written FROM heads",
    "touched": "SELECT DISTINCT term, level FROM postings",
}


async def test_the_recounts_reads_get_half_the_pass_not_the_read_deadline(
    shards: Shards, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a pass with an hour left, the plan, the shard's clock, the range read and the
    check's reads reach the shard bounded by at most half of the pass's time, not by the
    read class's 30 s: a head lands after the read, so the check also asks which keys a
    written document holds."""
    monkeypatch.setattr(settings, "ch_timeout_read_s", 30.0)
    shard = shards.pooled[0]
    c, ns = await _namespace(shard, "tp-bounds")
    plain = await documents.write(c, ns, "plain", ["alpha beta"])
    twice = postings.term_counts(plain, chunk_sign=1, posting_sign=1)
    await store.insert_term_counts(c, twice, f"{ns.org}:retried")
    await _mark(c, ns)
    recount = store.recount

    async def head_lands_after_the_read(*args: Any) -> list[postings.TermCount]:
        found = await recount(*args)
        await documents.head(c, ns, documents.doc_key("other"), 1)
        return found

    monkeypatch.setattr(store, "recount", head_lands_after_the_read)
    tag = f"recount-bounds-{ns.org}"
    ctx = pass_context.begin("content_recount")
    ctx.deadline_at = time.monotonic() + 3600
    try:
        with ch.query_tag(tag):
            result = await content_recount.recount([shard])
    finally:
        pass_context.clear()
    assert result.held_steps == 1
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    sent = ch_client.query(
        "SELECT query, Settings['max_execution_time'] FROM system.query_log "
        "WHERE type = 'QueryFinish' AND event_date >= yesterday() "
        "AND startsWith(log_comment, {tag:String})",
        parameters={"tag": tag},
    ).result_rows
    bounds = {
        read: [float(bound) for query, bound in sent if marker in query]
        for read, marker in _RECOUNT_READS.items()
    }
    assert all(bounds.values()), bounds
    assert all(30 < b <= 1800 for found in bounds.values() for b in found), bounds


async def test_a_pass_without_twice_the_read_class_left_sends_no_read_and_keeps_the_turn(
    shards: Shards, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass with the read class's 30 s left after the settle wait, under twice that, sends
    neither the plan nor a step's reads: it notes that it had no time for a step, leaves the
    mark and does not move the cursor past it. A pass with an hour left then recounts it."""
    monkeypatch.setattr(settings, "ch_timeout_read_s", 30.0)
    shard = shards.pooled[0]
    c, ns = await _namespace(shard, "tp-floor")
    plain = await documents.write(c, ns, "plain", ["alpha beta"])
    twice = postings.term_counts(plain, chunk_sign=1, posting_sign=1)
    await store.insert_term_counts(c, twice, f"{ns.org}:retried")
    await _mark(c, ns)
    await _quiet()
    tag = f"recount-floor-{ns.org}"
    ctx = pass_context.begin("content_recount")
    ctx.deadline_at = time.monotonic() + _SETTLE_S + 30
    try:
        with ch.query_tag(tag):
            await content_recount.recount([shard])
    finally:
        pass_context.clear()
    assert ctx.count == 1 and ctx.behind
    assert ctx.first() == (
        "content recount pass",
        "TimeoutError",
        "a step needs twice ch_timeout_read_s left after the settle wait",
    )
    assert json.loads(ctx.cursor) == {"after": None, "sweeps": []}
    assert await _marked(c, ns)
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    sent = [
        query
        for (query,) in ch_client.query(
            "SELECT query FROM system.query_log "
            "WHERE type = 'QueryFinish' AND event_date >= yesterday() "
            "AND startsWith(log_comment, {tag:String})",
            parameters={"tag": tag},
        ).result_rows
    ]
    # The marks were read under the tag; no plan, clock or range read was sent.
    assert sent
    markers = [_RECOUNT_READS[read] for read in ("plan", "now_ms", "range")]
    assert not [query for query in sent if any(marker in query for marker in markers)], sent
    ctx = pass_context.begin("content_recount")
    ctx.deadline_at = time.monotonic() + 3600
    try:
        result = await content_recount.recount([shard])
    finally:
        pass_context.clear()
    assert result.recounted == 1 and not await _marked(c, ns)
    assert await documents.term_df(c, ns) == documents.expected((plain, True))


async def test_a_batch_in_flight_at_a_read_holds_back_the_keys_its_document_holds(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch whose postings and delta are in and whose head is not reads, at that moment,
    as counts with no live version. Its head lands after the pass's read: the keys its
    document holds are held back, the drift on the others is written, and the next pass
    ends exact."""
    shard = shards.pooled[0]
    c, ns = await _namespace(shard, "tp-in-flight")
    plain = await documents.write(c, ns, "plain", ["alpha beta"])
    twice = postings.term_counts(plain, chunk_sign=1, posting_sign=1)
    await store.insert_term_counts(c, twice, f"{ns.org}:retried")
    await _quiet()
    key = documents.doc_key("doc")
    rows, _ = postings.posting_rows(
        org_id=ns.org_id,
        ns_id=ns.ns_id,
        doc_key=key,
        content_version=1,
        group_index=0,
        chunks=[Chunk(0, "gamma delta")],
    )
    await store.insert_postings(c, rows)
    delta = postings.term_counts(rows, chunk_sign=1, posting_sign=1)
    await store.insert_term_counts(
        c, delta, postings.dedup_token(ns.org_id, ns.ns_id, key, 1, "add@1")
    )
    await _mark(c, ns)
    recount = store.recount

    async def head_lands_after_the_read(*args: Any) -> list[postings.TermCount]:
        found = await recount(*args)
        terms = {(r.term, -r.chunks) for r in delta if r.term != postings.CORPUS_TERM}
        assert {(r.term, r.chunks) for r in found} >= terms
        await documents.head(c, ns, key, 1)
        return found

    monkeypatch.setattr(store, "recount", head_lands_after_the_read)
    result = await content_recount.recount([shard])
    want = documents.expected((plain, True), (rows, True))
    # The corpus row, gamma and delta, which the document holds, were held back; alpha and
    # beta were not.
    found = await documents.term_df(c, ns)
    assert result.held == 3 and await _marked(c, ns)
    assert {k: v for k, v in found.items() if k[0] != postings.CORPUS_TERM} == {
        k: v for k, v in want.items() if k[0] != postings.CORPUS_TERM
    }
    assert found != want
    monkeypatch.setattr(store, "recount", recount)
    await _quiet()
    result = await content_recount.recount([shard])
    assert result.recounted == 1 and await documents.term_df(c, ns) == want
    assert not await _marked(c, ns)


async def test_a_head_written_during_a_step_holds_it_with_nothing_to_correct(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch in flight at a read can cancel a drifted key's correction, so a step during
    which any head row lands keeps the mark though it found nothing to correct; the next
    pass, with no write since, clears it."""
    shard = shards.pooled[0]
    c, ns = await _namespace(shard, "tp-written")
    rows = await documents.write(c, ns, "plain", ["alpha beta"])
    await _mark(c, ns)
    await _quiet()
    recount = store.recount

    async def head_lands_after_the_read(*args: Any) -> list[postings.TermCount]:
        found = await recount(*args)
        await documents.head(c, ns, documents.doc_key("other"), 1)
        return found

    monkeypatch.setattr(store, "recount", head_lands_after_the_read)
    result = await content_recount.recount([shard])
    assert (result.recounted, result.corrections, result.held, result.held_steps) == (0, 0, 0, 1)
    assert await _marked(c, ns)
    monkeypatch.setattr(store, "recount", recount)
    await _quiet()
    result = await content_recount.recount([shard])
    assert result.recounted == 1 and not await _marked(c, ns)
    assert await documents.term_df(c, ns) == documents.expected((rows, True))


_TEXT = ["alpha beta gamma", "beta gamma delta alpha", "gamma epsilon"]


async def test_statistics_leave_out_what_a_reader_of_the_namespace_may_not_see(
    shards: Shards,
) -> None:
    shard = shards.pooled[0]
    terms = content_bm25.query_terms("alpha beta gamma delta epsilon")
    c, alone = await _namespace(shard, "tp-alone")
    await documents.write(c, alone, "a", _TEXT)
    c, mixed = await _namespace(shard, "tp-mixed")
    await documents.write(c, mixed, "a", _TEXT)
    await documents.group(c, mixed, "private", 1, wide=False)
    await documents.write(
        c, mixed, "private", _TEXT, group_name="private", group_index=1, counted=False
    )
    await documents.write(c, mixed, "labelled", _TEXT, label_set_id=3, counted=False)
    hidden = [Chunk(i, t, "", _HIDDEN) for i, t in enumerate(_TEXT)]
    await documents.write(c, mixed, "hidden", hidden)
    # Another org's identical documents on the same shard.
    c, other = await _namespace(shard, "tp-other")
    await documents.write(c, other, "a", _TEXT)
    await documents.write(c, other, "b", _TEXT)
    # A mirror: every document under an access list.
    c, mirror = await _namespace(shard, "tp-mirror", "acl-0123456789abcdef01234567")
    await documents.group(c, mirror, "list", 1, wide=False)
    await documents.write(c, mirror, "a", _TEXT, group_name="list", group_index=1, counted=False)

    await refresh_term_stats([shard])

    def seen(stats: postings.ScopeStats) -> tuple[int, int, dict[int, int]]:
        return stats.chunks, stats.length, {t: postings.chunks_of(stats, t) for t in stats.terms}

    async def of(ns: documents.Ns) -> postings.ScopeStats:
        return await content_bm25.scope_stats(
            ns.org_id, [(ns.ns_id, shard)], terms, max_age_s=math.inf
        )

    base = await of(alone)
    assert base.chunks == 3 and base.length == 3 + 4 + 2
    assert seen(await of(mixed)) == seen(base)
    mirrored = await of(mirror)
    assert (mirrored.chunks, mirrored.length) == (0, 0)
    held = [s for by_ns in mirrored.terms.values() for s in by_ns.values()]
    assert held and {s.chunks for s in held} == {0}
    assert all(s.crossings for s in held)
    for ns in (mixed, mirror):
        assert await store.recount(c, ns.org_id, ns.ns_id) == []


# The lexical leg's namespace: one term's postings, uniform document keys, most counts 1 and
# a few high ones, in chunks of 120 to 280 words, each in one of 100 groups, and its
# `term_df` rows. Its levels fill as a common term's do: a few hundred postings in the best.
_ROWS = 1_000_000
_TERM = 7
# The level weight: bm25.K1 and bm25.B at the reference length.
_WEIGHT = "tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * words / 200))"
_FILL = f"""
INSERT INTO postings (org_id, ns_id, term, level, doc_key8, content_version, chunk,
    term_count, chunk_length, group_index)
SELECT {{org_id:UInt64}}, {{ns_id:UInt64}}, {_TERM},
    1023 - least(1023, toUInt16(floor(({_WEIGHT}) * 1024 / 2.2))),
    sipHash64(number), 1, 0, tf, words, number % 100
FROM (
    SELECT number, toUInt16(1 + (number % 7 = 0) + 3 * (number % 997 = 0)) AS tf,
        toUInt32(120 + sipHash64(number) % 161) AS words
    FROM numbers({{start:UInt64}}, {{count:UInt64}})
)
"""
_COUNT = """
INSERT INTO term_df (org_id, ns_id, term, level, chunks, postings)
SELECT org_id, ns_id, term, level, toInt64(count()), toInt64(count()) FROM postings
WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} GROUP BY org_id, ns_id, term, level
UNION ALL
SELECT org_id, ns_id, 0, 0, toInt64(count()), toInt64(sum(chunk_length)) FROM postings
WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} GROUP BY org_id, ns_id
"""
_EXACT = """
SELECT {idf:Float64} * term_count * 2.2
    / greatest(term_count + 1.2 * (0.25 + 0.75 * chunk_length / {avgdl:Float64}), 1.0) AS score
FROM postings
WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND term = {term:UInt64}
  AND group_index IN {groups:Array(UInt32)}
ORDER BY score DESC
LIMIT 10
"""
_GRANULE = int(content_schema.tables()["postings"].settings["index_granularity"])
# The chunk versions the leg keeps: more than the 10 best each case compares.
_KEEP = 200


def _fill(client: Any, ns: documents.Ns, parts: int) -> None:
    client.command("SYSTEM STOP MERGES postings")
    per = _ROWS // parts
    for p in range(parts):
        client.command(
            _FILL,
            parameters={"org_id": ns.org_id, "ns_id": ns.ns_id, "start": p * per, "count": per},
            settings={"insert_deduplicate": 0, "max_insert_block_size": _ROWS},
        )
    client.command(_COUNT, parameters={"org_id": ns.org_id, "ns_id": ns.ns_id})
    active = client.query(
        "SELECT count() FROM system.parts WHERE database = currentDatabase() "
        "AND table = 'postings' AND active AND partition = toString({p:UInt64})",
        parameters={"p": ns.ns_id % 64},
    ).result_rows[0][0]
    assert active == parts


class _Leg:
    """The leg of one namespace's one term, run on a client that reports the rows read."""

    def __init__(self, client: Any, c: ch.ContentShardClient, shard: int, ns: documents.Ns) -> None:
        self.client, self.c, self.shard, self.ns = client, c, shard, ns

    async def stats(self) -> postings.ScopeStats:
        return await content_bm25.scope_stats(
            self.ns.org_id, [(self.ns.ns_id, self.shard)], [_TERM], max_age_s=math.inf
        )

    async def statement(
        self, groups: list[int], share: float, stale: float
    ) -> tuple[str, dict[str, Any]]:
        """The leg's statement, with the term's posting counts `stale` times what they
        are."""
        stats = await self.stats()
        held = stats.terms[_TERM][self.ns.ns_id]
        crossings = tuple((lv, before * stale, n * stale) for lv, before, n in held.crossings)
        terms = {_TERM: {self.ns.ns_id: postings.TermStats(held.chunks, crossings)}}
        scope = postings.ScopeStats(stats.chunks, stats.length, terms, stats.namespaces)
        plan = content_bm25.lexical_plan(scope, [_TERM], {self.ns.ns_id: share})
        # The candidate statement's lexical arm, the reader's bitmap holding `groups`.
        params: dict[str, Any] = {"org_id": self.ns.org_id, "rg": groups}
        arm = search_store.lexical_sql(
            params, [self.ns.ns_id], plan.reads, plan.summed.idfs, plan.summed.avgdl, _KEEP
        )
        return f"WITH bitmapBuild({{rg:Array(UInt32)}}) AS _r0 {arm}", params

    async def run(
        self, groups: list[int], share: float, *, stale: float = 1.0
    ) -> tuple[list[float], int]:
        """The leg's scores, best first, and the rows it read. Every row it keeps is of one
        of `groups`."""
        sql, params = await self.statement(groups, share, stale)
        result = self.client.query(sql, parameters=params)
        assert {int(r[4]) for r in result.result_rows} <= set(groups)
        return [float(r[-1]) for r in result.result_rows], int(result.summary["read_rows"])

    async def key_ranges(self, groups: list[int], share: float) -> int:
        """The primary-key ranges the leg's plan reads, over every part."""
        sql, params = await self.statement(groups, share, 1.0)
        plan = self.client.query(f"EXPLAIN indexes = 1 {sql}", parameters=params)
        (line,) = [str(r[0]) for r in plan.result_rows if str(r[0]).strip().startswith("Ranges:")]
        return int(line.split(":")[1])

    async def exact(self, groups: list[int]) -> list[float]:
        """The best 10 scores of the readable postings, read whole."""
        summed = postings.summed(await self.stats(), [_TERM])
        params = {
            "idf": summed.idfs[_TERM],
            "avgdl": summed.avgdl,
            "org_id": self.ns.org_id,
            "ns_id": self.ns.ns_id,
            "term": _TERM,
            "groups": groups,
        }
        return [float(r[0]) for r in self.client.query(_EXACT, parameters=params).result_rows]


@pytest.mark.parametrize("parts", [1, 10, 30])
async def test_the_leg_reads_a_bounded_range_and_a_narrow_reader_finds_its_best_rows(
    shards: Shards, parts: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The term is in every chunk: past the df share cap the leg would read none of it.
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 1.0)
    c, ns = await _namespace(shards.pooled[0], f"tp-leg-{parts}")
    client = ch_client_from_env(database=shards.databases[0])
    try:
        _fill(client, ns, parts)
        await refresh_term_stats([shards.pooled[0]])
        leg = _Leg(client, c, shards.pooled[0], ns)
        # The term's postings fill hundreds of levels; its statistics keep a few.
        held = (await leg.stats()).terms[_TERM][ns.ns_id]
        assert len(held.crossings) <= _ROWS.bit_length() + 1
        # The planner aims at twice the budget and reads up to two and a half times it.
        per_term = settings.knowledge_content_lexical_postings_per_term
        assert settings.knowledge_content_lexical_read_margin == 2.0
        everyone = list(range(100))
        scores, read = await leg.run(everyone, 1.0)
        assert read <= 2.5 * per_term + _GRANULE * parts, (read, parts)
        # One key range a part for the term.
        assert await leg.key_ranges(everyone, 1.0) == parts
        best = await leg.exact(everyone)
        assert scores[:10] == pytest.approx(best)
        # Posting counts a quarter of what they are: the leg reads as much or more (a granule
        # a part already covers both reads at 10 and 30 parts), and finds the same.
        stale_scores, stale_read = await leg.run(everyone, 1.0, stale=0.25)
        assert stale_read >= read
        assert stale_scores[:10] == pytest.approx(best)
        # A reader of 3% of the namespace reads up to eight times as many and finds its best.
        narrow = [0, 1, 2]
        narrow_scores, narrow_read = await leg.run(narrow, 0.03)
        assert narrow_read <= 8 * 2.5 * per_term + _GRANULE * parts, (narrow_read, parts)
        assert narrow_scores[:10] == pytest.approx(await leg.exact(narrow))
    finally:
        client.command("SYSTEM START MERGES postings")
        client.close()
