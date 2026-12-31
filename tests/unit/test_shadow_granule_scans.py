"""A read outside `loom.memory` that scans a namespace by its names, with no key or id to
locate (a document listing, a duplicate check, a conversation page, a record query, a
curator section, a namespace's counts), prunes by those names alone and applies the label
condition after it reads. Once parts merge, the granule that holds a namespace's last rows
can hold its derived shadow's first rows, or another namespace's shadow's, so what such a
scan reads, and the `ch` part of `Server-Timing` and the ledger's store figures with it,
grows with a row the caller is not served. Each of these reads holds the request's store
figures back before its first statement (`request_work.withhold_store_parts_under`, or
`withhold_store_parts_in` where it takes no scope), as the memory plane's scans do: by its
scope where that reads a label column, and by the org where the org may hold a labelled
row. In an org that holds none, a read under the plain filter keeps them.

A defect these fail on: a reader that sends a statement before the request holds its
figures where the org may hold a labelled row, or under a scope that reads a label set; a
reader that builds a statement's condition from the scope without holding them; and a
reader that holds them in an org with no labelled row under the plain filter.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.auth import reach as auth_reach
from server.core import diagnostics, label_scope, pg, request_work
from server.core.errors import PreconditionFailedError
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.past_time import Instants
from server.core.ttl_cache import clear_all
from server.identity.api.models_namespace_catalog import (
    NamespaceSummaryInput,
    NamespaceTaxonomyInput,
)
from server.identity.app import namespace_catalog, namespace_summary
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.identity.store import namespace_tune
from server.knowledge.api.models_conversations import ConversationUndoImportInput
from server.knowledge.api.models_sources import (
    KnowledgeSourceEntry,
    KnowledgeSourceInspectOutput,
    KnowledgeSourceSync,
)
from server.knowledge.app import conversation_search, conversation_undo, evidence_recall
from server.knowledge.app import search as knowledge_search
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import (
    chunks,
    conversations,
    decision_strata,
    discussion_turns,
    document_grep,
    document_links,
    document_marks,
    document_parses,
    documents,
    inspect,
    item_links,
    link_checks,
    near_duplicates,
    session_lexical,
    source_documents,
    sources,
    tune,
    vector_copy,
)
from server.knowledge.store import past_time as knowledge_past_time
from server.memory.api.models_curator import CuratorOpinionsRequestInput, CuratorStatusInput
from server.memory.api.models_records import (
    MemoryRecordConflictsInput,
    MemoryRecordHistoryInput,
    MemoryRecordQueryInput,
)
from server.memory.app import curator_requests, curator_status, past_time_records, records
from server.memory.store import (
    ask_precedents,
    curator,
    decision_orphans,
    record_query,
    review_queue,
)
from server.memory.store import records as record_store
from server.observability.event_args import request_work_columns
from server.tasks.store import runs
from server.transport.http import server_timing_header
from tests.unit.session_reach_fakes import everyone

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
VECTOR = [0.1] * 4
AT = datetime(2025, 1, 1, tzinfo=UTC)
REACH = everyone(NS)
COPIES = documents.CopySet(namespace=NS, tag="source-id:s1", suffix="")
OTHER_COPIES = documents.CopySet(namespace="other", tag="source-id:s2", suffix="")
RECORD_ID = "00000000-0000-0000-0000-000000000001"
SOURCE_ID = "11111111-2222-4333-8444-555555555555"
# A source assigned to a worker, whose copies live in NS itself.
ASSIGNED = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="notes",
    kind="mcp",
    source_id=SOURCE_ID,
    access=NAMESPACE_ACCESS,
    credential_mode="worker",
    worker_subject="worker:w1",
)

# The scopes a reader of NS may hold: the plain filter, one that reads label set 1 of the
# shadow, and one that leaves out the rows of NS that carry a removal it does not hold.
PLAIN = LabelScope(targets=(NS,))
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
NARROWS = LabelScope(targets=(NS,), unheld={NS: ("ops#1:everyone",)})


class Statements:
    """A ClickHouse client that answers no row (a count of 0) and keeps, for each statement,
    whether its figures were kept from the request when it was sent: the request held its
    store figures back, the statement ran as private work, which the request counts
    nowhere (`ch.uncounted_in_request`), or it ran outside the request, as a process-wide
    cache's fill does. Each statement's summary is folded into the request as the client
    folds it."""

    def __init__(self) -> None:
        self.held: list[bool] = []

    def _sent(self) -> None:
        kept = request_work.store_parts_withheld() or diagnostics.codes_only()
        self.held.append(kept or not request_work.in_request())
        request_work.note_ch_summary({"read_rows": 3, "read_bytes": 300, "elapsed_ns": 4_000_000})

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._sent()
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self._sent()
        return None


# A read, given the client it reads through; the client is also the process's.
Read = Callable[[Any], Awaitable[Any]]


def _params() -> dict[str, Any]:
    return {"org": ORG, "ns": NS}


def _no_term(params: dict[str, Any]) -> str:
    return "1"


async def _built(build: Callable[[dict[str, Any]], Awaitable[Any]]) -> Any:
    """A statement's condition, built over fresh parameters: the statement goes out after."""
    return await build(_params())


async def _turns(ch: Any) -> Any:
    """The label a past-session read of NS takes, which every statement of the read then
    renders."""
    return await session_lexical.load_label(
        session_lexical.TurnFilter(org=ORG, namespaces=[NS], reach=REACH)
    )


async def _undo(ch: Any) -> Any:
    batch = "imp_0123456789abcdef"
    return await conversation_undo.handle_conversation_undo_import(
        ConversationUndoImportInput(org=ORG, namespace=NS, batch_id=batch, dry_run=True)
    )


async def _opinions_request(ch: Any) -> Any:
    """`curator.opinions_request`, whose gates read the namespace side by side and then
    refuse: none of them is met."""
    request = CuratorOpinionsRequestInput(org=ORG, namespace=NS, memory_ids=[RECORD_ID])
    with pytest.raises(PreconditionFailedError):
        await curator_requests._request(request)


def _record_query() -> MemoryRecordQueryInput:
    return MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name="decision")


async def _inspected_withheld(ch: Any) -> Any:
    """`knowledge.source.inspect`'s count of a withheld assigned source's copies."""
    output = KnowledgeSourceInspectOutput(
        name="notes", kind="mcp", sync=KnowledgeSourceSync(copies_withheld=0)
    )
    await source_ops._fill_inspected_sync(ASSIGNED, output, {})


async def _listed_withheld(ch: Any) -> Any:
    """`knowledge.source.list`'s counts of its withheld assigned sources' copies."""
    entry = KnowledgeSourceEntry(
        name="notes", kind="mcp", sync=KnowledgeSourceSync(copies_withheld=0)
    )
    await source_ops._count_withheld(ORG, NS, [ASSIGNED], [entry])


async def _audience(read: Awaitable[Any]) -> Any:
    """`read` for an audience that narrows what the request reads."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(auth_reach, "narrowed", lambda: True)
        return await read


# Each read of NS by its names, with no key to locate, that the request's label scope then
# narrows: those that take the scope.
SCOPED: dict[str, Read] = {
    # documents: knowledge.list, knowledge.add's duplicate checks, the counts beside them
    "documents._current_where": lambda ch: _built(lambda p: documents._current_where(ORG, NS, p)),
    "documents.own_document_counts": lambda ch: documents.own_document_counts(ORG, NS, ch=ch),
    "documents.shared_document_exists": lambda ch: documents.shared_document_exists(ORG, NS, ch=ch),
    "documents.shared_document_count": lambda ch: documents.shared_document_count(ORG, NS, ch=ch),
    "documents.current_document_counts": lambda ch: documents.current_document_counts(
        ORG, [NS], ch=ch
    ),
    "documents.live_uris_by_link": lambda ch: documents.live_uris_by_link(
        ORG, NS, ["https://example.com/a"], ch=ch
    ),
    "documents.documents_term": lambda ch: documents.documents_term(
        ORG,
        [NS],
        include_superseded=False,
        tag_filter=None,
        tags_none=(),
        dated=None,
        property_equals=None,
        exclude_replaced=False,
        exclude=None,
    ),
    "documents.list_with_chunk_counts": lambda ch: documents.list_with_chunk_counts(
        ORG, [NS], ch=ch
    ),
    "documents.list_deleted": lambda ch: documents.list_deleted(
        ORG, NS, window_start=AT, before=None, ch=ch
    ),
    "documents.directory_entries": lambda ch: documents.directory_entries(
        ORG, [NS], prefix="", limit=5, ch=ch
    ),
    "chunks.find_doc_duplicate_clusters": lambda ch: chunks.find_doc_duplicate_clusters(
        ORG, NS, ch=ch
    ),
    "chunks.find_chunk_duplicate_clusters": lambda ch: chunks.find_chunk_duplicate_clusters(
        ORG, NS, ch=ch
    ),
    "chunks.find_doc_by_content_sha256": lambda ch: chunks.find_doc_by_content_sha256(
        ORG, NS, "0" * 64, ch=ch
    ),
    "chunks.count_matching_chunk_hashes": lambda ch: chunks.count_matching_chunk_hashes(
        ORG, NS, ["0" * 64], ch=ch
    ),
    "document_parses.repos_of_namespaces": lambda ch: document_parses.repos_of_namespaces(
        ORG, [NS], ch=ch
    ),
    "document_parses._scoped": lambda ch: _built(lambda p: document_parses._scoped(p, ORG, NS)),
    "document_links.gone_sources": lambda ch: document_links.gone_sources(
        ORG, NS, after=None, limit=5, ch=ch
    ),
    "document_marks.stale_page": lambda ch: document_marks.stale_page(
        ORG, [NS], repo_id="r1", after=(False, AT, "", ""), limit=5, ch=ch
    ),
    "item_links.witness_candidates": lambda ch: item_links.witness_candidates(
        ORG, item_links.CandidateFilter(namespaces=(NS,)), after=("", ""), n=5, ch=ch
    ),
    "document_grep.grep_keys": lambda ch: document_grep.grep_keys(
        ORG, [NS], after=None, prefixes=[], exclude=_no_term, limit=5, bytes_max=None, ch=ch
    ),
    "inspect._docs": lambda ch: _built(lambda p: inspect._docs(p, ORG, NS)),
    "inspect._live_chunks": lambda ch: _built(lambda p: inspect._live_chunks(p, ORG, NS)),
    "inspect._retired_chunks": lambda ch: _built(lambda p: inspect._retired_chunks(p, ORG, NS)),
    "tune._live": lambda ch: _built(lambda p: tune._live(p, ORG, NS)),
    "near_duplicates._compared": lambda ch: _built(lambda p: near_duplicates._compared(p, ORG, NS)),
    "near_duplicates.section_counts": lambda ch: near_duplicates.section_counts(
        ORG, NS, model="m", ch=ch
    ),
    "near_duplicates.other_model_documents": lambda ch: near_duplicates.other_model_documents(
        ORG, NS, model="m", ch=ch
    ),
    "past_time.retired_in_second": lambda ch: knowledge_past_time.retired_in_second(
        ORG, NS, AT, ch=ch
    ),
    "past_time.retained_from": lambda ch: knowledge_past_time.retained_from(ORG, NS, ch=ch),
    "past_time.holds_imported": lambda ch: knowledge_past_time.holds_imported(ORG, NS, ch=ch),
    "source_documents.uris_by_link": lambda ch: source_documents.uris_by_link(
        ORG, NS, ["https://example.com/a"], per_link=2
    ),
    "vector_copy.candidates": lambda ch: vector_copy.candidates(
        ORG, [NS], model="m", vector=VECTOR, count=5, seconds=5, ch=ch
    ),
    "decision_strata._names": lambda ch: _built(lambda p: decision_strata._names(ORG, [NS], p)),
    "link_checks._filled": lambda ch: _built(
        lambda p: link_checks._filled("SELECT 1 WHERE {namespaces}", p, ORG, NS)
    ),
    "sources.sample_source_uris": lambda ch: sources.sample_source_uris(
        ORG, NS, "source-id:s1", 5, ch=ch
    ),
    # the withheld copies of an assigned source, counted for the caller
    "knowledge.source.inspect's withheld count": _inspected_withheld,
    "knowledge.source.list's withheld counts": _listed_withheld,
    "knowledge search's condition": lambda ch: knowledge_search._common_where(
        knowledge_search.HybridSearchQuery(
            org=ORG, namespaces=(NS,), embedding_model="m", query_vec=VECTOR, top_k=5
        )
    ),
    # conversations and past sessions
    "conversations.list_saved_messages": lambda ch: conversations.list_saved_messages(
        ORG, NS, "a", scope=WHOLE_NAMESPACE, user_id="-", listed=0, reach=REACH, ch=ch
    ),
    "conversations.recent_threads": lambda ch: conversations.recent_threads(
        ORG, NS, window_days=7, limit=5, reach=REACH, ch=ch
    ),
    "session_lexical.load_label": _turns,
    "conversation vector search": lambda ch: conversation_search.vector_search(
        conversation_search.ConversationVectorQuery(
            org=ORG,
            namespace=NS,
            agent="a",
            embedding_model="m",
            query_vec=VECTOR,
            top_k=5,
            scope=WHOLE_NAMESPACE,
            reach=REACH,
        ),
        ch=ch,
    ),
    # records
    "memory.record.query": lambda ch: records.handle_memory_record_query(_record_query()),
    "memory.record.query, for an audience": lambda ch: _audience(
        records.handle_memory_record_query(_record_query())
    ),
    "memory.record.query, at a past time": lambda ch: past_time_records.query_at(
        _record_query(), Instants(clock="record", record_ns=1_700_000_000_000_000_000)
    ),
    "memory.record.history": lambda ch: records.handle_memory_record_history(
        MemoryRecordHistoryInput(org=ORG, namespace=NS, record_id=RECORD_ID)
    ),
    "memory.record.history, for an audience": lambda ch: _audience(
        records.handle_memory_record_history(
            MemoryRecordHistoryInput(org=ORG, namespace=NS, record_id=RECORD_ID)
        )
    ),
    "record_query.active_record_tally": lambda ch: record_query.active_record_tally(ORG, NS, ch=ch),
    "records.assessed_fields": lambda ch: record_store.assessed_fields(
        ORG, NS, "decision", [RECORD_ID], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "review_queue.queue_keys": lambda ch: review_queue.queue_keys(
        ORG,
        NS,
        review_queue.QueueFilters(origins=("recorded",), since=None, kinds=("unreviewed",)),
        aliases=(),
        after=None,
        limit=5,
        ch=ch,
    ),
    "ask_precedents.evidence_for": lambda ch: ask_precedents.evidence_for(
        ORG, [(NS, "decision:k")], ch=ch
    ),
    "ask_precedents.record_classes": lambda ch: ask_precedents.record_classes(
        ORG, [NS], ["decision:k"], ch=ch
    ),
    # curator reads
    "curator.citing_rows": lambda ch: curator.citing_rows(
        ORG, NS, statuses=["active"], limit=5, ch=ch
    ),
    "curator.status": lambda ch: curator_status._status(CuratorStatusInput(org=ORG, namespace=NS)),
    "curator.opinions_request": _opinions_request,
    # a namespace's taxonomy, summary and tuning reads
    "namespace.taxonomy": lambda ch: namespace_catalog.handle_namespace_taxonomy(
        NamespaceTaxonomyInput(org=ORG, namespace=NS)
    ),
    "namespace.summary": lambda ch: namespace_summary.handle_namespace_summary(
        NamespaceSummaryInput(org=ORG, namespace=NS)
    ),
    "namespace_tune._label": lambda ch: _built(lambda p: namespace_tune._label(p, ORG, NS)),
    "namespace_tune.row_identities": lambda ch: namespace_tune.row_identities(
        ORG, NS, ["m1"], scope=WHOLE_NAMESPACE, ch=ch
    ),
    # a run's derivations
    "runs.written_keys": lambda ch: runs.written_keys(ch, ORG, NS, "r1", scope=WHOLE_NAMESPACE),
    "runs.observation_count": lambda ch: runs.observation_count(
        ch, ORG, NS, "r1", scope=WHOLE_NAMESPACE
    ),
}

# Each read of NS by its names, with no key to locate, that binds the names with no label
# condition: a count, a probe or a page that answers what its caller then serves.
NAMED: dict[str, Read] = {
    "documents.uris_at_address_sha256": lambda ch: documents.uris_at_address_sha256(
        ORG, NS, ["0" * 64], ch=ch
    ),
    "documents.protected_in": lambda ch: documents.protected_in(ORG, [NS], ch=ch),
    "documents.holds_protected": lambda ch: documents.holds_protected(ORG, NS, ch=ch),
    "documents.shared_items": lambda ch: documents.shared_items(ORG, COPIES, OTHER_COPIES, ch=ch),
    "documents.held_items": lambda ch: documents.held_items(ORG, COPIES, ch=ch),
    "documents.item_addresses": lambda ch: documents.item_addresses(
        ORG, COPIES, OTHER_COPIES, after="", limit=5, ch=ch
    ),
    "document_marks.namespace_open_counts": lambda ch: document_marks.namespace_open_counts(
        ORG, [NS], ch=ch
    ),
    "document_marks.open_count": lambda ch: document_marks.open_count(ORG, NS, 5, ch=ch),
    "document_marks.open_oldest": lambda ch: document_marks.open_oldest(ORG, NS, 5, ch=ch),
    "document_marks.namespace_states": lambda ch: document_marks.namespace_states(ORG, NS, ch=ch),
    "document_marks.repo_open_count": lambda ch: document_marks.repo_open_count(
        ORG, [NS], "r1", ch=ch
    ),
    "document_marks.precision_counts": lambda ch: document_marks.precision_counts(
        ORG, "r1", [NS], since=AT, ch=ch
    ),
    "sources.source_documents": lambda ch: sources.source_documents(ORG, NS, "source-id:s1", ch=ch),
    "sources.count_documents": lambda ch: sources.count_documents(ORG, NS, "source-id:s1", ch=ch),
    "sources.count_items": lambda ch: sources.count_items(ORG, NS, "source-id:s1", ch=ch),
    "sources.count_assigned_copies": lambda ch: sources.count_assigned_copies(
        ORG, NS, SOURCE_ID, ch=ch
    ),
    "sources.count_copies_by_source": lambda ch: sources.count_copies_by_source(
        ORG, NS, [SOURCE_ID], ch=ch
    ),
    "sources.count_stale_lists": lambda ch: sources.count_stale_lists(
        ORG, NS, {SOURCE_ID: AT}, ch=ch
    ),
    "discussion_turns.precision_counts": lambda ch: discussion_turns.precision_counts(
        ORG, NS, "source-id:s1", ch=ch
    ),
    "conversation.undo_import": _undo,
    "evidence recall page": lambda ch: evidence_recall.recall_page(
        org=ORG,
        namespace=NS,
        reach=REACH,
        scope=WHOLE_NAMESPACE,
        tokens=["employer"],
        match="any",
        since=None,
        until=None,
        agent=None,
        session_id=None,
        role=None,
        user_id=None,
        order="recent",
        limit=5,
        offset=0,
        cursor=None,
    ),
    "memory.record.conflicts": lambda ch: records.handle_memory_record_conflicts(
        MemoryRecordConflictsInput(org=ORG, namespace=NS)
    ),
    "record_query.shared_record_count": lambda ch: record_query.shared_record_count(ORG, NS, ch=ch),
    "records.any_decision_record": lambda ch: record_store.any_decision_record(ORG, NS, ch=ch),
    "decision_orphans.exists": lambda ch: decision_orphans.exists(ORG, NS, ch=ch),
    "decision_orphans.count": lambda ch: decision_orphans.count(ORG, NS, 5, ch=ch),
    "decision_orphans.ids": lambda ch: decision_orphans.ids(ORG, NS, 5, ch=ch),
}

READERS: dict[str, Read] = {**SCOPED, **NAMED}

# The scoped readers that read the targets alone (`label_scope.without_shadows`): their
# scope reads no label set, so they hold by the org check alone, as a plain read does.
TARGETS_ONLY = {
    "decision_strata._names",
    "documents.live_uris_by_link",
    "documents.own_document_counts",
    "knowledge.source.inspect's withheld count",
    "knowledge.source.list's withheld counts",
    "source_documents.uris_by_link",
    "vector_copy.candidates",
}

# The counts of an assigned source's copies an op answers its caller, under the caller's
# scope of the source's namespace.
COPY_COUNTS = {
    "knowledge.source.inspect's withheld count",
    "knowledge.source.list's withheld counts",
}


def _cases(names: Any) -> list[Any]:
    """`names` in order, as cases; the protection reads run as written, which the unit
    fixtures otherwise answer with no protected document (`review_rules`)."""
    protection = {"documents.protected_in", "documents.holds_protected"}
    return [
        pytest.param(n, marks=pytest.mark.review_rules) if n in protection else n
        for n in sorted(names)
    ]


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked, under
    the ClickHouse memory authority, and a caller whose writer list holds one writer."""
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def writers(org: str, owner: str) -> list[str]:
        return ["human:ana"]

    monkeypatch.setattr(conversation_undo, "my_writer_list", writers)

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


def _labels(monkeypatch: pytest.MonkeyPatch, possible: bool) -> None:
    """Whether the org may hold a labelled row, as `label_scope.may_hold_labelled_rows`
    answers it."""

    async def labels_possible(org: str) -> bool:
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _run(
    read: Read, monkeypatch: pytest.MonkeyPatch
) -> tuple[Statements, bool, str, dict[str, str]]:
    """`read` in a request of its own: the client it read through, whether the request
    held its store figures back, its `Server-Timing` and its ledger row's work columns."""
    clear_all()
    client = Statements()
    monkeypatch.setattr(ch_mod, "_ch", client)
    with _request() as work:
        await read(client)
        header = server_timing_header(1, narrowed=False)
    return client, work.store_parts_withheld, header, request_work_columns(work)


@pytest.mark.parametrize("name", _cases(READERS))
async def test_a_scan_holds_its_figures_before_it_reads_where_labels_may_be(
    name: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the plain filter, in an org that may hold a labelled row: the request holds
    its figures back before the reader's first statement, or before it builds the
    condition a statement takes, and reports none of them."""
    scope_of(PLAIN)
    _labels(monkeypatch, True)
    client, held, header, columns = await _run(READERS[name], monkeypatch)
    assert held
    assert client.held == [True] * len(client.held), client.held
    assert "ch;dur=" not in header, header
    assert "out_ch_statements" not in columns, columns


@pytest.mark.parametrize("name", _cases(READERS))
async def test_a_scan_under_the_plain_filter_keeps_its_figures_in_an_org_with_no_labelled_row(
    name: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org that holds no labelled row holds no shadow row: a scan under the plain filter
    reads the same rows whatever the caller is served, and the request reports them."""
    scope_of(PLAIN)
    _labels(monkeypatch, False)
    client, held, header, columns = await _run(READERS[name], monkeypatch)
    assert not held
    if not all(client.held):
        assert "ch;dur=" in header, header
        assert int(columns["out_ch_statements"]) > 0, columns


@pytest.mark.parametrize("name", _cases(set(SCOPED) - TARGETS_ONLY))
async def test_a_scope_that_reads_a_label_set_holds_the_figures_of_its_scan(
    name: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope that reads a label set of the shadow reads that set's rows beside every
    other set's: the request holds its figures back by the scope alone, whatever the org
    check answers."""
    scope_of(READS_A_SET)
    _labels(monkeypatch, False)
    client, held, _header, _columns = await _run(SCOPED[name], monkeypatch)
    assert held
    assert client.held == [True] * len(client.held), client.held


@pytest.mark.parametrize("name", sorted(COPY_COUNTS))
async def test_a_copy_count_under_a_scope_that_leaves_out_removed_rows_holds_its_figures(
    name: str, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy count for a caller who does not hold a removal entry reads the source's key
    range whole and leaves the copies that carry it out after the read: the request holds
    its figures back by the scope alone, whatever the org check answers, before the first
    count statement."""
    scope_of(NARROWS)
    _labels(monkeypatch, False)
    client, held, header, columns = await _run(SCOPED[name], monkeypatch)
    assert held
    assert client.held and client.held == [True] * len(client.held), client.held
    assert "ch;dur=" not in header, header
    assert "out_ch_statements" not in columns, columns
