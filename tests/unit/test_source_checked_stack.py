"""Checked stack fallback rebuilds every knowledge-derived field from ordinary rows."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.auth import reach
from server.auth.reader_identity import ReaderIdentity
from server.core import per_item_scope, pg, request_work
from server.core.field_classes import EVERY, MASKED, Declaration
from server.knowledge.app import (
    field_masking,
    hit_documents,
    pg_serving,
    search,
    source_access,
    source_search,
    source_search_passes,
    synced_from,
)
from server.knowledge.app.search import ChunkHit
from server.knowledge.app.source_search import Hydrated
from server.knowledge.domain.access_list import AccessList
from server.knowledge.store import field_classes as field_classes_store
from server.knowledge.store import source_candidates
from server.memory.api.models_lifecycle import MemoryStackInput, _StackEntry
from server.memory.api.models_procedure import _ProcedureMatch
from server.memory.app import stack, stack_knowledge
from server.observability import degradations
from server.settings import settings
from tests.unit._field_class_world import (
    classed_world,
    parties_world,
    requests_with_another_party,
)
from tests.unit.principals import acting_as, principal
from tests.unit.synced_from_world import Reads, copy_address, sync_state, upload_row

NS = "acl-" + "1" * 24
SID = "11111111-1111-4111-8111-111111111111"
URI = "gdrive:file#" + SID


def hit(name, *, tags=(), content=None, distance=0.5):
    return ChunkHit("docs", name, 0, content or name, list(tags), distance, score=1 - distance)


@pytest.fixture
def world(monkeypatch):
    token = request_work._current.set(None)
    request_work.begin()
    assert request_work.mark_mirrored()
    clock = SimpleNamespace(at=datetime(2025, 1, 1, tzinfo=UTC))
    monkeypatch.setattr(source_access, "now", lambda: clock.at)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 5)
    reader = ReaderIdentity("lee", frozenset({"lee@example.com"}), frozenset())
    plan = source_access.ReadPlan(
        "acme",
        sources={(NS, SID): "docs"},
        listing_starts={(NS, SID): clock.at},
        reader=reader,
        marked=True,
        _bindings=((NS, SID, "docs"),),
    )
    item = source_access.Admitted(
        "docs",
        {
            "namespace": NS,
            "source_uri": URI,
            "chunk_idx": 0,
            "doc_version": 10,
            "revision": 0,
            "distance": 0.05,
            "lexical": 0.0,
            "matched": [],
        },
        {
            "namespace": NS,
            "source_uri": URI,
            "version": 10,
            "revision": 0,
            "ingested_at": clock.at,
            "tags": ["source-id:" + SID],
        },
        AccessList(emails=("lee@example.com",)),
        reader_emails=reader.emails,
    )
    state = SimpleNamespace(
        admit=True,
        revoked=False,
        chunk_gone=False,
        first=[hit("first-a"), hit("first-b")],
        wide=[hit("wide-a"), hit("wide-b")],
        queries=[],
        embeddings=[],
        prefix_calls=0,
        first_error=None,
        wide_error=None,
        content="private",
        metadata="",
    )

    async def check(candidates, **_kwargs):
        return [item] if candidates and state.admit and not state.revoked else []

    async def prepare(org, namespaces):
        assert org == "acme" and namespaces == ["docs"]
        assert request_work.mark_mirrored()
        return plan

    async def discover(_plan, query, **_kwargs):
        assert _plan is plan and query.namespaces == ("docs",)
        return {"semantic": [item]} if state.admit and not state.revoked else {}

    async def hydrate(_plan, pools, **_kwargs):
        return {
            leg: [
                Hydrated(entry, {"content": state.content, "chunk_metadata": state.metadata})
                for entry in entries
            ]
            for leg, entries in pools.items()
        }

    async def keys(org, model, keys, *, embedded_only=True):
        assert org == "acme" and model == "fake"
        return [] if state.chunk_gone else keys

    async def profile(_input, fill):
        state.prefix_calls += 1
        fill.add(
            _StackEntry(
                section="profile",
                memory_key="profile.render",
                memory_type="profile",
                value="prefix",
                tokens=1,
            )
        )

    class Embedder:
        model_name = "fake"

        async def embed(self, text):
            state.embeddings.append(text)
            return [1.0]

    async def ranked(query):
        assert query.keys == query.tokens == []
        assert query.namespaces == ("docs",)
        state.queries.append(query.top_k)
        error = state.first_error if query.top_k == 2 else state.wide_error
        if error is not None:
            raise error
        return state.first if query.top_k == 2 else state.wide

    monkeypatch.setattr(plan, "check", check)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(source_search_passes, "discover", discover)
    monkeypatch.setattr(source_search_passes, "hydrate", hydrate)
    monkeypatch.setattr(source_candidates, "chunk_keys", keys)
    monkeypatch.setattr(stack, "get_client", lambda: SimpleNamespace())
    monkeypatch.setattr(stack, "_stack_profile", profile)
    monkeypatch.setattr(stack, "_stack_pinned", AsyncMock())
    monkeypatch.setattr(stack, "_stack_recent", AsyncMock(return_value=""))
    monkeypatch.setattr("server.embedding.get_embedder", Embedder)
    monkeypatch.setattr(search, "hybrid_search", ranked)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    yield SimpleNamespace(state=state, plan=plan, clock=clock, item=item)
    request_work._current.reset(token)


def request(**changes):
    return MemoryStackInput(
        org="acme",
        namespace="docs",
        agent="reader",
        seed_query="question",
        procedure_limit=0,
        include_knowledge=True,
        knowledge_top_k=2,
        **changes,
    )


@pytest.mark.parametrize("admit", [False, True])
async def test_marked_stack_uses_exact_separate_widths_and_one_seed_embedding(world, admit):
    world.state.admit = admit
    output = await stack.handle_memory_stack(request())
    assert world.state.queries == [2, 8] and world.state.embeddings == ["question"]
    values = [entry.value for entry in output.entries if entry.section == "knowledge"]
    assert values == (["private", "first-a"] if admit else ["first-a", "first-b"])
    assert world.state.prefix_calls == 1


async def test_a_stack_whose_scope_leaves_its_sources_out_counts_their_copies(world, monkeypatch):
    """A pack that serves no item gives the stack a plan that leaves its sources out: the
    stack serves its ordinary passages and counts the copies its first width ranks, a
    plan that leaves nothing out still answers the entry, and a plan prepared without the
    count (`memory.stack`'s own) counts nothing, so another read's count names no number."""
    counted = []

    async def count_left_out(plan, query, *, legs, ordinary):
        counted.append((plan, query.namespaces, query.top_k, legs, ordinary))
        per_item_scope.note_left_out([(NS, URI)])

    monkeypatch.setattr(source_search, "count_left_out", count_left_out)
    left_out = source_access.ReadPlan(
        "acme", left_out_sources={(NS, SID): "docs"}, counts_left_out=True
    )
    scope = per_item_scope.PerItemScope(
        per_item_scope.Items.NONE, per_item_scope.Rows.NONE, counts=True
    )
    with per_item_scope.bound(scope):
        checked = await stack.run_checked_stack(request(), left_out)
        entry = per_item_scope.applied_entry()
    assert [e.value for e in checked.output.entries] == ["prefix", "first-a", "first-b"]
    # The documents of the first width's ordinary passages shadow their copies.
    ordinary = {("docs", "first-a"), ("docs", "first-b")}
    assert counted == [(left_out, ("docs",), 2, ("semantic",), ordinary)]
    assert entry is not None and entry.left_out == 1
    with per_item_scope.bound(scope):
        await stack.run_checked_stack(
            request(), source_access.ReadPlan("acme", counts_left_out=True)
        )
        entry = per_item_scope.applied_entry()
    assert len(counted) == 1 and entry is not None and entry.left_out == 0
    with per_item_scope.bound(scope):
        await stack.run_checked_stack(request(), source_access.ReadPlan("acme"))
        assert per_item_scope.applied_entry() is None
        per_item_scope.note_left_out()  # another read of the request counts
        entry = per_item_scope.applied_entry()
    assert len(counted) == 1 and entry is not None and entry.left_out is None


async def test_a_stack_that_serves_copies_counts_those_a_collection_limit_left_out(
    world, monkeypatch
):
    """A clamped plan serves one collection's copies and leaves another's out: the stack
    serves the first and counts the second's from its first width."""
    counted = []

    async def count_left_out(plan, query, *, legs, ordinary):
        counted.append((plan.left_out_sources, query.top_k, legs))

    monkeypatch.setattr(source_search, "count_left_out", count_left_out)
    refused = {("acl-" + "2" * 24, SID): "refused"}
    world.plan.left_out_sources, world.plan.counts_left_out = refused, True
    world.state.admit = True
    scope = per_item_scope.PerItemScope(
        per_item_scope.Items.ADMITTED,
        per_item_scope.Rows.ADMITTED,
        clamp=frozenset({per_item_scope.RECALL_LIMIT}),
        counts=True,
    )
    with per_item_scope.bound(scope):
        checked = await stack.run_checked_stack(request(), world.plan)
    assert "private" in [e.value for e in checked.output.entries]
    assert counted == [(refused, 2, ("semantic",))]


async def test_memory_stack_under_a_refusing_limit_counts_nothing_and_answers_no_entry(
    world, monkeypatch
):
    """`memory.stack` prepares its plan without the count: the collection a limit refuses
    leaves the plan with no source to count, so the stack runs no count and its answer
    carries no entry, as under a limit that admits the caller."""
    counted = []

    async def count_left_out(plan, query, *, legs, ordinary):
        counted.append(plan)

    async def prepare(org, namespaces):
        # `prepare`'s clamp step over the fixture's mapped sources.
        await source_access._clamp(world.plan)
        source_access._bind(world.plan)
        return world.plan

    limits = {per_item_scope.RECALL_LIMIT: "off", per_item_scope.BULK_LIMIT: "off"}
    monkeypatch.setattr(source_search, "count_left_out", count_left_out)
    monkeypatch.setattr(
        source_access.per_item_limits, "limits_for", AsyncMock(return_value={"docs": limits})
    )
    monkeypatch.setattr(source_access, "prepare", prepare)
    scope = per_item_scope.PerItemScope(
        per_item_scope.Items.ADMITTED,
        per_item_scope.Rows.ADMITTED,
        clamp=frozenset({per_item_scope.RECALL_LIMIT}),
        counts=True,
    )
    with per_item_scope.bound(scope):
        await stack.handle_memory_stack(request())
        entry = per_item_scope.applied_entry()
    assert world.plan.discovery_sources == world.plan.left_out_sources == {}
    assert counted == [] and entry is None


async def test_a_stacks_count_is_shadowed_by_the_ordinary_heads_a_served_pass_reads(
    world, monkeypatch
):
    """An ordinary passage the serving rule leaves out of the pools shadows no copy in the
    stack's count, as it shadows none in a pass that served the copies."""
    counted = []

    async def count_left_out(plan, query, *, legs, ordinary):
        counted.append(ordinary)

    async def keep_served_apart(_org, page, pools, *, by_date=False):
        return page, [h for h in pools if h.source_uri != "first-b"]

    monkeypatch.setattr(source_search, "count_left_out", count_left_out)
    monkeypatch.setattr(pg_serving, "keep_served_apart", keep_served_apart)
    left_out = source_access.ReadPlan(
        "acme", left_out_sources={(NS, SID): "docs"}, counts_left_out=True
    )
    scope = per_item_scope.PerItemScope(
        per_item_scope.Items.NONE, per_item_scope.Rows.NONE, counts=True
    )
    with per_item_scope.bound(scope):
        await stack.run_checked_stack(request(), left_out)
    assert counted == [{("docs", "first-a")}]


@pytest.mark.parametrize("loss", ["revoked", "chunk_gone", "failed", "unread"])
async def test_later_loss_rebuilds_the_whole_stack_without_retrieval_or_prefix_replay(world, loss):
    checked = await stack.run_checked_stack(request(), world.plan)
    assert checked.output.entries[-2].value == "private"
    if loss in {"failed", "unread"}:
        setattr(world.plan, loss, True)
    else:
        setattr(world.state, loss, True)
    actual = await checked.current()
    assert [entry.value for entry in actual.entries] == ["prefix", "first-a", "first-b"]
    assert checked.lost and checked.fresh()
    assert await checked.current() == actual and await checked.ordinary() == actual
    assert world.state.queries == [2, 8] and world.state.prefix_calls == 1
    assert world.state.embeddings == ["question"]


# --- a field class hidden from the request ------------------------------------------------

ONE = "doc://made-up/one"
STORED = "Renewal call. ACME-7 asked for a second seat."
SHOWN = f"Renewal call. {MASKED} asked for a second seat."
DECLARED = [Declaration("docs", "customer", "customer_id", "facet:plans/customer")]


def _knowledge(output):
    return [entry for entry in output.entries if entry.section == "knowledge"]


async def test_a_stacks_knowledge_entries_mask_the_values_of_a_class_the_request_does_not_read(
    world, monkeypatch
):
    """A knowledge entry's `value` is its chunk masked under the item that stores it, and
    `tokens` and the budget count the masked text. The plan is marked, so the mixed and the
    ordinary selection both hold the hit: it is masked, and counted, once. A request that
    reads the class is served the stored text with no values read."""
    classed = classed_world(monkeypatch, DECLARED)
    classed.value(ONE, "ACME-7", ns="docs")
    world.state.admit = False
    world.state.first = [hit(ONE, content=STORED), hit("first-b")]

    output = await stack.handle_memory_stack(request())

    entry, other = _knowledge(output)
    assert (entry.memory_key, entry.value, other.value) == (ONE, SHOWN, "first-b")
    assert entry.tokens == stack._est_tokens(SHOWN)
    assert output.tokens_used == sum(e.tokens for e in output.entries)
    assert classed.counted == [("customer_id", "search", 1)]
    assert [items for items, _, _ in classed.reads] == [[("docs", ONE), ("docs", "first-b")]]
    classed.held["docs"] = EVERY
    whole = _knowledge(await stack.handle_memory_stack(request()))[0]
    assert (whole.value, whole.tokens) == (STORED, stack._est_tokens(STORED))
    assert len(classed.reads) == len(classed.counted) == 1


async def test_a_stack_on_an_unmarked_plan_masks_its_knowledge_entries(world, monkeypatch):
    """A plan that marks no source serves the stack's one ordinary selection: the entry's
    `value` is its chunk masked under the item that stores it, counted once under the
    surface `search`, in one values read that names the item."""
    classed = classed_world(monkeypatch, DECLARED)
    classed.value(ONE, "ACME-7", ns="docs")
    world.state.first = [hit(ONE, content=STORED)]

    checked = await stack.run_checked_stack(request(), source_access.ReadPlan("acme"))

    [entry] = _knowledge(checked.output)
    assert (entry.memory_key, entry.value) == (ONE, SHOWN)
    assert classed.counted == [("customer_id", "search", 1)]
    assert [items for items, _, _ in classed.reads] == [[("docs", ONE)]]


async def test_a_stack_served_after_a_lost_proof_masks_its_ordinary_entries(world, monkeypatch):
    """A marked stack masks its mixed and its ordinary selection in one values read: the
    mirrored copy under its mirror, whose namespace declares for it, and the ordinary hit
    both selections hold once. The ordinary entries served once the proof is lost are the
    masked ones, with no further read."""
    classed = classed_world(monkeypatch, DECLARED)
    classed.owners[("acme", NS)] = "docs"
    classed.value(ONE, "ACME-7", ns="docs")
    classed.value(URI, "ACME-7", ns=NS)
    world.state.content = "Seats of ACME-7."
    world.state.first = [hit(ONE, content=STORED), hit("first-b")]

    checked = await stack.run_checked_stack(request(), world.plan)

    mixed = [entry.value for entry in _knowledge(checked.output)]
    assert mixed == [f"Seats of {MASKED}.", SHOWN]
    assert sorted(classed.counted) == [("customer_id", "search", 2)]
    world.state.revoked = True
    ordinary = [entry.value for entry in _knowledge(await checked.current())]
    assert checked.lost and ordinary == [SHOWN, "first-b"]
    assert len(classed.reads) == len(classed.counted) == 1


async def test_a_stack_whose_classes_cannot_be_read_serves_no_knowledge_entry(world, monkeypatch):
    """Declarations that cannot be read drop the knowledge section, as any failure of it
    does: the stack serves its other sections, no entry of a document, and `degraded` names
    `knowledge_dropped` with the reason `field_classes_unavailable`."""

    async def unread(org):
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    world.state.admit = False
    world.state.first = [hit(ONE, content=STORED), hit("first-b")]
    degradations.begin()

    output = await stack.handle_memory_stack(request())

    assert [entry.value for entry in output.entries] == ["prefix"]
    assert degradations.current() == ["memory.stack: knowledge_dropped (field_classes_unavailable)"]


async def test_a_stack_run_through_another_party_masks_its_knowledge_entries(world, monkeypatch):
    """The classes a request reads are those every party of it reads: a stack an admin of
    the namespace runs under an audience, through a bot or through a trusted caller, and an
    agent's of a bot, serve the entry masked where that party's grant lists no class; the
    same person alone reads the stored text, with no values read."""
    parties_world(monkeypatch, DECLARED)
    reads = []

    async def item_values(org, items, pairs, *, limit, **_):
        reads.append(list(items))
        return [field_classes_store.ItemValue("docs", ONE, "customer", "ACME-7", "keyword")]

    monkeypatch.setattr(field_classes_store, "item_values", item_values)
    world.state.admit = False
    world.state.first = [hit(ONE, content=STORED)]

    async def served(auth, bound):
        with acting_as(auth), reach.bound(bound, metered=False):
            return _knowledge(await stack.handle_memory_stack(request()))[0].value

    requests = await requests_with_another_party(
        monkeypatch, "memory.stack", org="acme", namespace="docs"
    )
    assert len(requests) == 5
    for auth, bound in requests:
        assert await served(auth, bound) == SHOWN, auth
    assert reads == [[("docs", ONE)]] * 5
    alone = principal(
        "admin", org="acme", namespaces=("docs",), subject="u1", service_account=False
    )
    assert await served(alone, reach.for_token(alone, "acme")) == STORED
    assert len(reads) == 5


async def test_private_token_overflow_cannot_leave_the_ordinary_stack_truncated(world):
    world.state.content = "private" * 200
    checked = await stack.run_checked_stack(request(token_budget=200), world.plan)
    assert checked.output.truncated and len(checked.output.entries) == 1
    world.state.revoked = True
    actual = await checked.current()
    assert not actual.truncated and actual.section_counts["knowledge"] == 2
    world.state.admit = False
    baseline = await stack.run_checked_stack(request(token_budget=200), world.plan)
    assert actual.model_dump() == (await baseline.current()).model_dump()


async def test_a_lost_proof_serves_the_ordinary_copy_with_its_source_state(world, monkeypatch):
    """A marked stack reads its copies' source state once, for its mixed selection and
    the ordinary one together. Fails when the read covers the mixed selection alone: a
    worker's copy only the ordinary selection holds reads `unknown` once the proof is
    lost."""
    copy = replace(hit(copy_address("page-1")), source_class="imported")
    world.state.first = [hit("first-a"), copy]
    store = Reads([upload_row("docs", "page-1")], {"docs": {"notes": sync_state(status="blocked")}})
    monkeypatch.setattr(hit_documents.documents, "page_documents", store.page_documents)
    monkeypatch.setattr(synced_from.store, "read_states", store.read_states)
    reads = ([("acme", [("docs", copy.source_uri)])], [("acme", "docs", ["notes"])])
    checked = await stack.run_checked_stack(request(), world.plan)
    assert [e.value for e in checked.output.entries] == ["prefix", "private", "first-a"]
    assert (store.document_reads, store.state_reads) == reads
    world.state.revoked = True
    served = (await checked.current()).entries[-1]
    assert served.memory_key == copy.source_uri
    assert served.use_guidance.freshness.source == "not_syncing"
    assert (store.document_reads, store.state_reads) == reads


async def test_suppressed_mixed_widening_uses_saved_complete_ordinary_wider_pass(world):
    world.state.first = [
        hit("rule", tags=("source-kind:assistant_turn", "agent:other")),
        hit("first-b"),
    ]
    checked = await stack.run_checked_stack(request(), world.plan)
    assert [entry.value for entry in checked.output.entries] == ["prefix", "private", "first-b"]
    world.state.revoked = True
    output = await checked.current()
    assert [entry.value for entry in output.entries] == ["prefix", "wide-a", "wide-b"]
    assert world.state.queries == [2, 8]


async def test_a_copy_only_the_mixed_selection_holds_is_served_with_its_source_state(
    world, monkeypatch
):
    """The one read of a marked stack covers its mixed selection. Another agent's rule
    sends the ordinary selection to the wider pass, which holds no copy, so the worker's
    copy ranked ahead of the rule is in the mixed selection alone. Fails when the read
    covers the ordinary selection alone: no document is read and the served copy reads
    `unknown`."""
    copy = replace(hit(copy_address("page-1"), distance=0.2), source_class="imported")
    world.state.first = [copy, hit("rule", tags=("source-kind:assistant_turn", "agent:other"))]
    store = Reads([upload_row("docs", "page-1")], {"docs": {"notes": sync_state(status="blocked")}})
    monkeypatch.setattr(hit_documents.documents, "page_documents", store.page_documents)
    monkeypatch.setattr(synced_from.store, "read_states", store.read_states)
    reads = ([("acme", [("docs", copy.source_uri)])], [("acme", "docs", ["notes"])])
    checked = await stack.run_checked_stack(request(), world.plan)
    served = checked.output.entries[-1]
    assert [e.value for e in checked.output.entries] == ["prefix", "private", copy.source_uri]
    assert served.use_guidance.freshness.source == "not_syncing"
    assert (store.document_reads, store.state_reads) == reads
    # The ordinary selection, served once the proof is lost, holds no copy.
    world.state.revoked = True
    output = await checked.current()
    assert [entry.value for entry in output.entries] == ["prefix", "wide-a", "wide-b"]
    assert (store.document_reads, store.state_reads) == reads


def _procedure(situation: str) -> _ProcedureMatch:
    return _ProcedureMatch(
        name=situation,
        situation=situation,
        steps=[],
        similarity=0.9,
        memory_key=situation,
        namespace="docs",
    )


async def test_a_seed_query_runs_both_searches_beside_the_listing(world, monkeypatch):
    """With a seed query the procedure match and the knowledge search start with the
    listing. Here the recent layer ends only once both have begun, and the match only once
    the knowledge section's first search has begun. Fails when either search waits for the
    listing, or the knowledge for the match: the waiting side runs out its bound. The
    entries keep their order: the listing's, the procedure, the knowledge."""
    matching = asyncio.Event()
    searching = asyncio.Event()
    situations = []
    ranked = search.hybrid_search

    async def searched(query):
        searching.set()
        return await ranked(query)

    async def recent(_ch, _input, _fill):
        await asyncio.wait_for(asyncio.gather(matching.wait(), searching.wait()), 5)
        return ""

    async def matched(_input, seed):
        matching.set()
        situations.append(seed)
        await asyncio.wait_for(searching.wait(), 5)
        return [_procedure("matched")]

    monkeypatch.setattr(search, "hybrid_search", searched)
    monkeypatch.setattr(stack, "_stack_recent", recent)
    monkeypatch.setattr(stack, "_matched_procedures", matched)
    # Both searches get the query stripped.
    asked = request().model_copy(update={"seed_query": " question ", "procedure_limit": 2})
    checked = await stack.run_checked_stack(asked, world.plan)
    values = [entry.value for entry in checked.output.entries]
    assert values == ["prefix", "matched", "private", "first-a"]
    assert world.state.queries == [2, 8]
    assert situations == ["question"] and world.state.embeddings == ["question"]


async def test_the_procedures_fill_after_the_listing_however_soon_they_are_matched(
    world, monkeypatch
):
    """Procedures matched before the listing ends still fill the stack after it, from the
    budget it leaves: the second procedure no longer fits. Fails when a procedure is added
    as soon as it is matched."""
    matched_all = asyncio.Event()

    async def recent(_ch, _input, fill):
        await asyncio.wait_for(matched_all.wait(), 5)
        fill.add(
            _StackEntry(
                section="recent_recall",
                memory_key="r",
                memory_type="semantic",
                value="recent",
                tokens=196,
            )
        )
        return ""

    async def matched(_input, _seed):
        matched_all.set()
        return [_procedure("a" * 8), _procedure("b" * 8)]

    monkeypatch.setattr(stack, "_stack_recent", recent)
    monkeypatch.setattr(stack, "_matched_procedures", matched)
    asked = request(token_budget=200).model_copy(
        update={"procedure_limit": 2, "include_knowledge": False}
    )
    output = (await stack.run_checked_stack(asked, world.plan)).output
    assert [entry.value for entry in output.entries] == ["prefix", "recent", "a" * 8]
    assert output.truncated


async def test_a_listing_that_fails_stops_both_searches(world, monkeypatch):
    """A listing layer that raises while the two searches are in flight fails the stack and
    stops both, so no search outlives it. Fails when either is left running."""
    started = []
    both = asyncio.Event()
    stopped = []

    async def held(name):
        started.append(name)
        if len(started) == 2:
            both.set()
        try:
            # Cancelled long before 5 s pass, unless the stack leaves this search running.
            await asyncio.sleep(5)
        finally:
            stopped.append(name)

    async def matched(_input, _seed):
        await held("match")

    async def knowledge(_input, _seed, _plan):
        await held("knowledge")

    async def pinned(_ch, _input, _fill):
        await asyncio.wait_for(both.wait(), 5)
        raise RuntimeError("pinned")

    monkeypatch.setattr(stack, "_matched_procedures", matched)
    monkeypatch.setattr(stack, "_stack_knowledge", knowledge)
    monkeypatch.setattr(stack, "_stack_pinned", pinned)
    asked = request().model_copy(update={"procedure_limit": 2})
    with pytest.raises(RuntimeError, match="pinned"):
        await stack.run_checked_stack(asked, world.plan)
    assert sorted(stopped) == ["knowledge", "match"]


async def test_a_knowledge_search_the_failed_listing_stops_names_no_count(world, monkeypatch):
    """A knowledge search counting what the request leaves out, stopped by a listing layer
    that raises, has counted part of it: the answer's entry names no count, never a partial
    one."""
    searching = asyncio.Event()

    async def collect(*_args):
        searching.set()
        await asyncio.sleep(5)  # cancelled long before 5 s pass

    async def pinned(_ch, _input, _fill):
        await asyncio.wait_for(searching.wait(), 5)
        raise RuntimeError("pinned")

    monkeypatch.setattr(stack_knowledge, "collect", collect)
    monkeypatch.setattr(stack, "_stack_pinned", pinned)
    scope = per_item_scope.PerItemScope(
        per_item_scope.Items.NONE, per_item_scope.Rows.NONE, counts=True
    )
    with per_item_scope.bound(scope):
        with pytest.raises(RuntimeError, match="pinned"):
            await stack.run_checked_stack(
                request(), source_access.ReadPlan("acme", counts_left_out=True)
            )
        entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out is None


@pytest.mark.parametrize("seed_query", ["", "  "])
async def test_without_a_seed_query_the_knowledge_seeds_from_the_recent_layers_first_excerpt(
    world, monkeypatch, seed_query
):
    """A stack with no seed query, or a blank one, matches no procedure, and its knowledge
    search starts after the listing, seeded with the first excerpt the recent layer
    serves."""
    seeds = []
    matched = []

    async def match(match_input):
        matched.append(match_input)

    async def recent(_ch, _input, _fill):
        # yields: a knowledge search started beside the listing takes its first step here
        await asyncio.sleep(0)
        assert not seeds
        return "the first excerpt"

    async def knowledge(_input, seed, _plan):
        seeds.append(seed)

    monkeypatch.setattr("server.memory.app.procedure.handle_procedure_match", match)
    monkeypatch.setattr(stack, "_stack_recent", recent)
    monkeypatch.setattr(stack, "_stack_knowledge", knowledge)
    asked = request().model_copy(update={"seed_query": seed_query, "procedure_limit": 2})
    await stack.run_checked_stack(asked, world.plan)
    assert (seeds, matched) == (["the first excerpt"], [])


async def test_a_stack_that_asks_for_no_procedure_matches_none(monkeypatch):
    """With a `procedure_limit` of 0 the match finds no procedure and notes nothing. Fails
    when the match leaves the limit to procedure.match, which refuses its input, and the
    stack is noted `procedures_dropped`."""
    matched = []

    async def match(match_input):
        matched.append(match_input)
        raise RuntimeError("no match is asked for")

    monkeypatch.setattr("server.memory.app.procedure.handle_procedure_match", match)
    asked = request().model_copy(update={"procedure_limit": 0})
    with degradations.scoped() as noted:
        matches = await stack._matched_procedures(asked, "question")
    assert (matched, matches, noted) == ([], [], [])


async def test_optional_wider_failure_keeps_the_first_ordinary_pass_without_retry(world, caplog):
    world.state.first = [
        hit("rule", tags=("source-kind:assistant_turn", "agent:other")),
        hit("first-b"),
    ]
    world.state.wide_error = RuntimeError("private backend marker")
    checked = await stack.run_checked_stack(request(), world.plan)
    world.state.revoked = True
    output = await checked.current()
    assert [entry.value for entry in output.entries] == ["prefix", "first-b"]
    assert world.state.queries == [2, 8]
    assert "private backend marker" not in caplog.text


async def test_first_failure_is_not_rescued_by_wide_success(world):
    world.state.first_error = RuntimeError("private first failure")
    output = await stack.handle_memory_stack(request())
    assert [entry.value for entry in output.entries] == ["prefix"]
    assert world.state.queries == [2]


async def test_pure_outer_freshness_detects_expiry_after_another_pool_waits(world):
    checked = await stack.run_checked_stack(request(), world.plan)
    assert checked.fresh()
    world.clock.at += timedelta(seconds=6)
    assert not checked.fresh()
    output = await checked.current()
    assert [entry.value for entry in output.entries] == ["prefix", "first-a", "first-b"]


async def test_wider_cancellation_propagates(world):
    world.state.wide_error = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await stack.handle_memory_stack(request())


async def test_wrong_org_plan_refuses_before_the_first_provider(world):
    with pytest.raises(ValueError, match="document read scope changed"):
        await stack.run_checked_stack(request(), replace(world.plan, org="other"))
    assert world.state.prefix_calls == 0 and not world.state.queries and not world.state.embeddings


async def test_retired_ordinary_fallback_and_shadow_disappear_from_the_same_snapshot(
    world, monkeypatch
):
    world.state.first = [hit("gdrive:file")]
    calls = 0

    async def keep(_org, hits):
        nonlocal calls
        calls += 1
        kept = hits if calls == 1 else [h for h in hits if h.source_uri != "gdrive:file"]
        return kept, len(hits) - len(kept)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_serving, "keep_served", keep)
    checked = await stack.run_checked_stack(request(), world.plan)
    assert [entry.value for entry in checked.output.entries] == ["prefix", "private"]
    world.state.revoked = True
    assert [entry.value for entry in (await checked.current()).entries] == ["prefix"]
    assert world.state.queries == [2, 8]


async def test_fresh_serving_uses_physical_rows_and_the_actual_refill_query(world, monkeypatch):
    old = replace(hit("gdrive:file", content="old"), doc_version=10, revision=0)
    new = replace(old, content="current", doc_version=11, revision=1)
    queries, candidates = [], []
    calls = 0

    async def ranked(query):
        queries.append(query.top_k)
        return [old, new]

    async def keep(_org, hits):
        nonlocal calls
        calls += 1
        # A headless first read admits both versions; publication races its refill.
        kept = hits if calls <= 2 else [h for h in hits if h.doc_version == 11]
        return kept, len(hits) - len(kept)

    original = source_search_passes.discover

    async def discover(plan, query, **kwargs):
        candidates.append(query.top_k)
        return await original(plan, query, **kwargs)

    monkeypatch.setattr(search, "hybrid_search", ranked)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_serving, "keep_served", keep)
    monkeypatch.setattr(source_search_passes, "discover", discover)
    checked = await stack.run_checked_stack(request(), world.plan)
    assert queries == [2, 4, 8]
    assert candidates == [4, 8]
    # The live new raw row still shadows the source family, while the old physical
    # fallback is gone. Logical-key membership must not retain the old object.
    assert [entry.value for entry in checked.output.entries] == ["prefix"]


@pytest.mark.asyncio
@pytest.mark.parametrize("section", ["_stack_pinned", "_stack_recent"])
async def test_pinned_and_recent_queries_drop_an_ended_validity_interval(
    section: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row whose `valid_to` has passed is not current, so it never rides the stack with
    follow_if_applicable guidance before retention handles it."""
    seen: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: object = None) -> list[dict]:
            seen.append(sql)
            return []

    monkeypatch.setattr(stack, "request_scope", lambda: None)
    monkeypatch.setattr(stack, "scope_and", lambda scope, params: "")
    fill = stack._StackFill(budget=1000)
    await getattr(stack, section)(
        _CH(), MemoryStackInput(org="o", namespace="ns", agent="a", seed_query="q"), fill
    )
    assert "valid_to IS NULL OR valid_to > now()" in seen[0]


@contextmanager
def _noting():
    """An open set of read-receipt notes, as a receipted op holds while it runs."""
    from server.memory.app import read_receipts as rr

    notes = {}
    token = rr._notes.set(rr._Bag(notes))
    try:
        yield notes
    finally:
        rr._notes.reset(token)


def test_a_knowledge_entry_carries_its_document_item_and_notes_its_revision():
    """The stack's hits pass no document search, so the render names the passage an
    entry is and notes its document's revision with its stored version. The item is
    private: no dump holds it. A second render of the same hits notes the same."""
    from server.memory.domain.read_receipts import DOCUMENT, Item, Noted

    shown = ChunkHit(
        "docs", "handbook.md", 3, "ten days carry over", [], 0.2, doc_version=11, revision=4
    )
    with _noting() as notes:
        first = stack._render(stack._StackFill(budget=100), [shown])
        again = stack._render(stack._StackFill(budget=100), [shown])
    [entry] = first.entries
    assert (entry.section, entry.memory_key) == ("knowledge", "handbook.md")
    assert entry._document == Item(DOCUMENT, "docs", "handbook.md", 4, 3)
    assert "_document" not in entry.model_dump() and "_document" not in first.model_dump_json()
    assert notes == {(DOCUMENT, "docs", "handbook.md"): {4: Noted(4, "", 11)}}
    assert again == first


def test_a_hit_that_did_not_fit_carries_no_item():
    """A hit past the stack's budget is never an entry: it has no item and no note."""
    from server.memory.domain.read_receipts import DOCUMENT

    fits = ChunkHit("docs", "short.md", 0, "x" * 40, [], 0.2, revision=2)
    over = ChunkHit("docs", "long.md", 1, "y" * 400, [], 0.3, revision=5)
    with _noting() as notes:
        out = stack._render(stack._StackFill(budget=20), [fits, over])
    assert [e.memory_key for e in out.entries] == ["short.md"] and out.truncated
    assert [e._document.key for e in out.entries] == ["short.md"]
    assert list(notes) == [(DOCUMENT, "docs", "short.md")]


@pytest.mark.parametrize("stored", [11, 0])
async def test_a_discarded_mirrored_stack_leaves_no_note_beside_the_ordinary_passage(world, stored):
    """A mirrored copy and the ordinary copy at its address share a revision and differ in
    stored version. The mirrored stack is rendered under private work, whose notes are
    kept apart, and so is the stack that replaces it once its document is lost: the
    notes made outside private work hold nothing of either. The render outside private
    work notes the ordinary passage at its own stored version, and the answer's passage
    takes that note over the mirrored copy's: a note made under private work names only
    a revision no other note names."""
    from server.memory.app import read_receipts as rr
    from server.memory.domain.read_receipts import DOCUMENT, Item, Noted, receipts

    world.item.candidate["revision"] = world.item.document["revision"] = 4
    world.state.metadata = '{"revision": 4}'
    # The first width holds no ordinary copy to shadow the mirrored one, and a rule of
    # another agent that sends the ordinary selection to the wider width, which does.
    public = replace(hit("gdrive:file", content="public copy"), revision=4, doc_version=stored)
    rule = hit("rule", tags=("source-kind:assistant_turn", "agent:other"))
    world.state.first, world.state.wide = [rule, hit("first-b")], [public]
    passage = Item(DOCUMENT, "docs", "gdrive:file", 4, 0)

    def shown(output):
        return [(e.value, e._document) for e in output.entries if e.section == "knowledge"]

    asked = request()
    bag = rr._Bag()
    token = rr._notes.set(bag)
    try:
        checked = await stack.run_checked_stack(asked, world.plan)
        assert shown(await checked.current())[0] == ("private", passage)
        assert bag.notes == {}
        world.state.revoked = True
        assert shown(await checked.current()) == [("public copy", passage)]
        assert checked.lost and bag.notes == {}
        output = await checked.ordinary()
    finally:
        rr._notes.reset(token)
    assert shown(output) == [("public copy", passage)]
    assert bag.notes == {(DOCUMENT, "docs", "gdrive:file"): {4: Noted(4, "", stored)}}
    assert bag.private  # the mirrored render noted its copy under private work
    assert receipts(rr.stack_items(asked, output), bag.paired()) == [
        (passage, Noted(4, "", stored))
    ]
