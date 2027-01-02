"""A knowledge read that takes a target's documents or their heads by address, counted in
the request, and judges their labels after the read holds the request's store figures
back, decided before its first counted statement whatever it finds: `documents.label_split`,
`label_hidden`, `admitted_heads`, `known_uris` and `revision_heads`,
`document_reads.document_heads` and `document_heads_split` (which read every head through
`document_reads.served_heads` first), `note_documents`, `readable_heads`,
`document_state.stored_at`, `knowledge.dataset_get` and `knowledge.dataset_approve`,
`knowledge.get` at an address a native withhold leaves out, `knowledge.query`'s
live versions, the documents `knowledge.source.inspect` names, the items
`knowledge.source.consolidate` names, a code index page's purpose lines,
`facet_dictionaries.served_catalogs` and `item_links_read.head_rows`. A
read that judges by the request's scope of the target holds them back by
that scope and the org (`documents.judged_scope`), for a list of no address
too, since a caller may pass what its own read found; a read with no scope before it, a
write's label read of the documents it cites, judged by a scope built from what it found,
the live versions a dictionary facet reads, whose condition leaves out a document that
carries a removal entry, a links read's head read, judged by its caller, and a withhold's
address check, holds them back where the org may hold a labelled row
(`request_work.withhold_store_parts_in`). A native withhold applies in the target, so a
withhold's address check reads the tags of every row at its addresses first, counted, and
the fakes note each counted statement sent before the hold, which fails the two-world
case.

The target's read takes a head at an address whatever label columns it carries, so its
rows and bytes, and under the Postgres authority its statements, would tell a document
there that carries a removal its caller does not hold from no document. With the figures
held back, `Server-Timing` and the ledger row's `out_ch_*` and `out_pg_*` columns are the
same either way. `loom.documents` sorts by namespace name, so under the plain filter a
granule at the edge of the target's rows can hold rows of a derived shadow sorted beside
it, which the read takes too: a caller under the plain filter keeps the figures only in an
org that holds no labelled row."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any, NamedTuple, cast

import pytest

from server.auth import namespace_labels
from server.core import ch, label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.knowledge.api.models_knowledge import (
    KnowledgeDatasetApproveInput,
    KnowledgeDatasetApproveOutput,
    KnowledgeDatasetGetInput,
    KnowledgeDatasetGetOutput,
    KnowledgeGetInput,
    KnowledgeGetOutput,
)
from server.knowledge.api.models_query import KnowledgeQueryInput
from server.knowledge.api.models_sources import ConsolidateRetiring
from server.knowledge.app import (
    code_drafts,
    consolidate,
    copy_freshness,
    datasets,
    document_reads,
    document_state,
    facet_dictionaries,
    item_links_read,
    query,
    source_access,
    sources,
)
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource, source_tag
from server.knowledge.store import (
    document_drafts,
    document_marks,
    document_parses,
    document_removals,
    pg_documents,
)
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import sources as sources_store
from server.observability import degradations
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS = "acme", "docs"
SHADOW = naming.shadow_of(NS)
# The address a hidden document may be at, and one that holds a document every scope reads.
URI, URI2 = "kb://plan.md", "kb://notes.md"
REMOVED = "legal#0:r"  # a removal entry the hidden document carries
# The tag of a native source whose admin chose withhold and whose deletion clock is past its
# bound: an address whose document carries it is left out (`copy_freshness.Withheld`).
WITHHELD = source_tag("wiki")
AT = datetime(2030, 1, 1)
TAG = "knowledge.get req-1"
# A scope whose condition reads a label column: its reader does not hold `REMOVED`.
LEAVES_OUT = LabelScope(targets=(NS,), unheld={NS: (REMOVED,)})
PLAIN = LabelScope(targets=(NS,))


def _row(uri: str, version: int, removed: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "source_uri": uri,
        "doc_id": "11111111-1111-1111-1111-111111111111",
        "title": "Plan",
        "content": "text",
        "content_sha256": "a" * 64,
        "user_id": "-",
        "tags": [],
        "metadata": "{}",
        "version": version,
        "revision": version,
        "superseded_at": None,
        "ingested_at": AT,
        "source_class": "user",
        "actor": "writer",
        "label_set_id": 0,
        "input_namespaces": [],
        "reach_removed": list(removed),
    }


def _check_held(state: dict[str, Any], what: str) -> None:
    """Note `what` in `before_hold` when the request counts it before it holds its figures
    back. Noted, not raised: a reader may catch what its read raises (a withhold's tags read
    that fails leaves the addresses out), and the test asserts the list is empty."""
    if not request_work.store_parts_withheld():
        state["before_hold"].append(what)


def _counted(state: dict[str, Any], rows: int, what: str) -> None:
    """Note a ClickHouse statement that read `rows` rows, 100 bytes each, on the bound work."""
    _check_held(state, what)
    request_work.note_ch_summary(
        {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
    )


def _pg_counted(state: dict[str, Any], what: str) -> None:
    """Note a Postgres statement, as `_counted` notes a ClickHouse one."""
    _check_held(state, what)
    request_work.note_pg_statement(1.0)


class _CH:
    """`loom.documents` rows by (namespace, address); each statement notes its summary on
    the bound work (`_counted`)."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.rows: dict[tuple[str, str], dict[str, Any]] = state["rows"]

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if "groupUniqArrayArray(tags)" in sql and "ns" not in params:
            return self._served_tags(params)
        if "groupUniqArrayArray(tags)" in sql:
            # The withhold's tags read (`documents.tags_of`): every row at the addresses.
            tagged = [r for u in params["uris"] if (r := self.rows.get((params["ns"], u)))]
            _counted(self.state, len(tagged), "documents.tags_of")
            return [{"source_uri": r["source_uri"], "tags": r["tags"]} for r in tagged]
        if "SELECT DISTINCT source_uri FROM loom.documents" in sql:
            # The addresses whose hash is among those sent (`uris_at_address_sha256`).
            sent = {v for value in params.values() if isinstance(value, list) for v in value}
            uris = [u for ns, u in self.rows if ns == params["ns"]]
            params = {**params, "uris": [u for u in uris if address_sha256(u).upper() in sent]}
        else:
            assert "FROM loom.documents FINAL" in sql, sql
        found = [
            dict(self.rows[(params["ns"], u)])
            for u in params["uris"]
            if (params["ns"], u) in self.rows
        ]
        for row in found:
            row["deleted"] = row["superseded_at"] is not None
            row["text_bytes"] = len(row["content"])
        _counted(self.state, len(found), sql.split(" WHERE ")[0])
        if "empty(reach_removed)" in sql:  # applied after the merge, once the row is read
            found = [row for row in found if not row["reach_removed"]]
        return found

    def _served_tags(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The withhold's tags read under the request's scope (`documents.served_tags`):
        every row of the target and its shadow at the addresses, counted, by name, the
        target's and those of the shadow the scope admits, each marked when its name has a
        say, one version each here: the head served, a live one, the newest, the target's,
        and the target's whenever admitted."""
        scope = self.state["scope"]
        read = [r for (ns, u), r in self.rows.items() if ns in (NS, SHADOW) and u in params["uris"]]
        _counted(self.state, len(read), "documents.served_tags")
        out = []
        for r in read:
            admitted = label_scope.admits(r, scope)
            if r["namespace"] != NS and not admitted:
                continue
            uri = r["source_uri"]
            rivals = [o for o in read if o["source_uri"] == uri and label_scope.admits(o, scope)]
            served = max(
                rivals,
                key=lambda o: (o["superseded_at"] is None, o["version"], o["namespace"] == NS),
                default=None,
            )
            say = admitted and (r is served or r["namespace"] == NS)
            out.append(
                {"source_uri": uri, "namespace": r["namespace"], "tags": r["tags"], "has_say": say}
            )
        return out


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The target holds a published document at `URI2`; the request's scope of the target
    and the scope a write's label judges cited heads by are `scope`, and the org check
    answers `possible`, noting in `asked` each org it is asked about before the request
    holds its figures back: an ask after that decides no hold. A native withhold
    applies in the target, so every address check reads the tags of the rows there
    (`copy_freshness.served`; `documents.tags_of`, or `documents.served_tags` under a
    scope whose condition reads a label column), counted, before the address is read.
    Each counted statement sent before the request holds its figures back is noted in
    `before_hold`."""
    state: dict[str, Any] = {
        "heads": {},
        "rows": {},
        "scope": LEAVES_OUT,
        "possible": True,
        "asked": [],
        "before_hold": [],
    }

    async def heads(
        org: str, namespace: str, uris: list[str], *, columns: Any = ()
    ) -> dict[str, pg_documents.Head]:
        _pg_counted(state, "pg_documents.heads")
        return {u: h for u in uris if (h := state["heads"].get((namespace, u))) is not None}

    async def head_hashes(org: str, namespace: str, held: Any) -> dict[str, pg_documents.HeadHash]:
        _pg_counted(state, "pg_documents.head_hashes")
        found = {u: h for u in held if (h := state["heads"].get((namespace, u))) is not None}
        return {
            u: pg_documents.HeadHash(int(h.row["version"]), False, "", "-", int(h.row["revision"]))
            for u, h in found.items()
        }

    async def head_revisions(
        org: str, namespace: str, held: Any
    ) -> dict[str, pg_documents.HeadRevision]:
        _pg_counted(state, "pg_documents.head_revisions")
        found = {u: h for u in held if (h := state["heads"].get((namespace, u))) is not None}
        return {
            u: pg_documents.HeadRevision(
                int(h.row["version"]), int(h.row["revision"]), deleted=False, text_bytes=0
            )
            for u, h in found.items()
        }

    async def purges(addresses: Any, *, ch: Any = None) -> list[Any]:
        return []

    async def withheld_for(org: str, pairs: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return copy_freshness.Withheld(org=ORG, tagged=frozenset({(NS, WITHHELD)}))

    async def source_documents(
        org: str, namespace: str, tag: str, *, labels: LabelScope, ch: Any = None
    ) -> list[dict[str, Any]]:
        """The documents a source wrote (`store.source_documents`), counted: every row of
        the namespace, whatever label columns it carries, which leaves the label condition
        to the judgement after the read."""
        found = [dict(r) for (ns, _u), r in state["rows"].items() if ns == namespace]
        _counted(state, len(found), "sources.source_documents")
        return found

    async def no_drafts(*_a: Any, **_k: Any) -> list[Any]:
        return []

    def address_read(name: str) -> Callable[..., Awaitable[dict[Any, Any]]]:
        """A counted read at the documents' addresses that takes no label condition, as the
        marks read's first round does (the parse records and the open marks): none found."""

        async def read(org: str, docs: Any, **_: Any) -> dict[Any, Any]:
            _check_held(state, name)
            return {}

        return read

    async def scope_of(org: str, names: Any) -> LabelScope:
        assert list(names) == [NS]
        # A loader reads the label state over a few turns of the loop, so a read started
        # beside it can run first.
        for _ in range(3):
            await asyncio.sleep(0)
        scope: LabelScope = state["scope"]
        return scope

    @asynccontextmanager
    async def citing(org: str, namespace: str, cited: Any) -> AsyncIterator[LabelScope]:
        yield state["scope"]

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        return SimpleNamespace(marked=False)

    async def possible(org: str) -> bool:
        if not request_work.store_parts_withheld():
            state["asked"].append(org)
        for _ in range(3):  # as the loader: the check reads the org's label state
            await asyncio.sleep(0)
        return bool(state["possible"])

    monkeypatch.setattr(documents_repo, "_default_client", lambda: _CH(state))
    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(pg_documents, "head_hashes", head_hashes)
    monkeypatch.setattr(pg_documents, "head_revisions", head_revisions)
    monkeypatch.setattr(document_removals, "purges", purges)
    monkeypatch.setattr(copy_freshness, "withheld_for", withheld_for)
    monkeypatch.setattr(sources_store, "source_documents", source_documents)
    monkeypatch.setattr(document_drafts, "of_documents", no_drafts)
    monkeypatch.setattr(
        document_parses, "section_index", address_read("document_parses.section_index")
    )
    monkeypatch.setattr(document_marks, "open_reads", address_read("document_marks.open_reads"))
    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(namespace_labels, "citing", citing)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    _store(state, _row(URI2, 1))
    return state


def _hidden_row(case: _Reader) -> dict[str, Any]:
    """The document at `URI` that `LEAVES_OUT` hides, carrying `WITHHELD` where `case` asks."""
    row = _row(URI, 2, (REMOVED,))
    return {**row, "tags": [WITHHELD]} if case.withheld else row


def _store(state: dict[str, Any], row: dict[str, Any]) -> None:
    """Store `row` in the target, published: its head and its ClickHouse row."""
    key = (row["namespace"], row["source_uri"])
    state["heads"][key] = pg_documents.Head(row, owed=False)
    state["rows"][key] = row


async def _label_split() -> Any:
    kept, hidden = await documents_repo.label_split(ORG, NS, [URI, URI2], own_write=True)
    rows = {u: [(r["namespace"], r["version"]) for r in held] for u, held in kept.items()}
    return rows, sorted(hidden)


async def _label_hidden() -> Any:
    return sorted(await documents_repo.label_hidden(ORG, NS, [URI, URI2], own_write=True))


async def _label_hidden_of_none() -> Any:
    """`label_hidden` of no address: what a caller passes whose own read of the target
    found nothing."""
    return sorted(await documents_repo.label_hidden(ORG, NS, []))


async def _known_uris() -> Any:
    return sorted(await documents_repo.known_uris(ORG, NS, [URI, URI2]))


async def _known_uris_of_none() -> Any:
    return sorted(await documents_repo.known_uris(ORG, NS, []))


async def _admitted_heads_of_none() -> Any:
    return await documents_repo.admitted_heads(ORG, NS, [])


async def _label_split_of_none() -> Any:
    return await documents_repo.label_split(ORG, NS, [], own_write=True)


async def _revision_heads_of_none() -> Any:
    """`revision_heads` of no address: what a caller passes once a withhold left out every
    address it asked."""
    return await documents_repo.revision_heads(ORG, NS, [])


async def _revision_heads_at_uri() -> Any:
    """`revision_heads` at `URI` alone, which finds nothing there where `URI` holds
    nothing, and judges what it found by `label_hidden`."""
    heads = await documents_repo.revision_heads(ORG, NS, [URI])
    return {u: h.version for u, h in heads.items()}


async def _stored_at() -> Any:
    stored = await document_state.stored_at(ORG, NS, [address_sha256(URI), address_sha256(URI2)])
    return sorted(stored)


async def _stored_at_uri() -> Any:
    """`stored_at` of `URI`'s hash alone, which its scan finds no address for where `URI`
    holds nothing, so no head is read there."""
    return sorted(await document_state.stored_at(ORG, NS, [address_sha256(URI)]))


async def _dataset_get() -> Any:
    out = await datasets.handle_knowledge_dataset_get(
        KnowledgeDatasetGetInput(org=ORG, namespace=NS, source_uri=URI)
    )
    return out.model_dump()


async def _dataset_approve() -> Any:
    """`knowledge.dataset_approve` at `URI`, which reads the whole document there as
    `knowledge.dataset_get` does, under the same scope and hold."""
    out = await datasets.handle_knowledge_dataset_approve(
        KnowledgeDatasetApproveInput(
            org=ORG, namespace=NS, source_uri=URI, dataset_id="d1", snapshot_id="1"
        )
    )
    return out.model_dump()


async def _knowledge_get() -> Any:
    """`knowledge.get` at `URI`, whole. Where `URI` holds a hidden document, it carries
    `WITHHELD` too, so the withhold's tags read finds it before any document is read and
    the address answers as withheld, which skips the document read and the drafts' label
    check that hold the figures back where `URI` holds nothing: `knowledge.get` holds them
    back by the scope before it starts either read."""
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI)
    )
    return out.model_dump()


async def _query_live_versions() -> Any:
    """`knowledge.query`'s live versions of the sources at `URI` and `URI2`."""
    asked = cast(KnowledgeQueryInput, SimpleNamespace(org=ORG, namespace=NS))
    return await query._live_versions(asked, [URI, URI2])


async def _inspect_documents() -> Any:
    """The stored documents `knowledge.source.inspect` names of a source."""
    src = cast(KnowledgeSource, SimpleNamespace(org=ORG, namespace=NS, name="wiki"))
    return [d["source_uri"] for d in await sources._served_documents(src)]


async def _consolidate_names() -> Any:
    """The items only a retiring registration holds, named to a consolidate's caller from a
    page of its copies' addresses (`URI` and `URI2`): all but one the label condition
    hides."""
    view = ConsolidateRetiring.model_validate({"namespace": NS, "name": "wiki", "only_here": 2})
    src = cast(KnowledgeSource, SimpleNamespace(access=NAMESPACE_ACCESS))
    copies = documents_repo.CopySet(NS, WITHHELD, "")
    await consolidate._name(ORG, src, copies, [URI, URI2], view)
    return view.only_here_named


async def _purpose_lines() -> Any:
    """A code index page's purpose lines of `URI` and `URI2`, which hold no draft."""
    lines = await code_drafts.purpose_lines(ORG, NS, [URI, URI2], requester="writer")
    return {u: None if line is None else line.text for u, line in lines.items()}


async def _served_catalogs() -> Any:
    """The catalog a dictionary facet reads of a dataset of `URI`: none of a document that
    carries a removal entry, as of no document."""
    return await facet_dictionaries.served_catalogs(ORG, NS, [(URI, "d1")])


async def _admitted_heads() -> Any:
    heads = await documents_repo.admitted_heads(ORG, NS, [URI, URI2])
    return {u: h["version"] for u, h in heads.items()}


async def _document_heads() -> Any:
    heads = await document_reads.document_heads(ORG, NS, [URI, URI2])
    return {u: h.version for u, h in heads.items()}


async def _document_heads_split() -> Any:
    heads, hidden = await document_reads.document_heads_split(ORG, NS, [URI, URI2], noted=True)
    return {u: h.version for u, h in heads.items()}, sorted(hidden)


async def _note_documents() -> Any:
    return await document_reads.note_documents(ORG, NS, [URI, URI2])


async def _readable_heads() -> Any:
    heads = await document_reads.readable_heads(ORG, NS, [URI, URI2])
    return sorted((h["source_uri"], h["version"]) for h in heads)


async def _head_rows() -> Any:
    heads = await item_links_read.head_rows(ORG, [(NS, URI), (NS, URI2)])
    return {at: h["version"] for at, h in heads.items()}


_NO_DATASET = KnowledgeDatasetGetOutput(found=False).model_dump()
_NO_APPROVAL = KnowledgeDatasetApproveOutput(found=False).model_dump()
# The caller writes the namespace, so an address that holds nothing lists no draft.
_GET_MISSING = KnowledgeGetOutput(found=False, source_uri=URI, drafts=[]).model_dump()
_NO_PURPOSE = {URI: None, URI2: ""}


class _Reader(NamedTuple):
    read: Callable[[], Awaitable[Any]]
    # The answer while `URI` holds nothing, and while the target holds a document there
    # that `LEAVES_OUT` hides; `URI2` holds one every scope reads.
    missing: Any
    hidden: Any
    # Whether the hold is the org's alone: the read judges by no scope taken before it.
    by_org: bool = False
    # Whether the read sends a statement under the plain filter.
    plain_reads: bool = True
    # Whether the hidden document carries `WITHHELD` as well.
    withheld: bool = False


_READERS: dict[str, _Reader] = {
    "documents.label_split": _Reader(
        _label_split, ({URI2: [(NS, 1)]}, []), ({URI2: [(NS, 1)]}, [URI])
    ),
    "documents.label_hidden": _Reader(_label_hidden, [], [URI], plain_reads=False),
    "documents.label_hidden of no address": _Reader(
        _label_hidden_of_none, [], [], plain_reads=False
    ),
    "documents.known_uris": _Reader(_known_uris, [URI2], [URI2]),
    "documents.known_uris of no address": _Reader(_known_uris_of_none, [], [], plain_reads=False),
    "documents.admitted_heads of no address": _Reader(
        _admitted_heads_of_none, {}, {}, plain_reads=False
    ),
    "documents.label_split of no address": _Reader(
        _label_split_of_none, ({}, set()), ({}, set()), plain_reads=False
    ),
    "documents.revision_heads": _Reader(_revision_heads_at_uri, {}, {}),
    "documents.revision_heads of no address": _Reader(
        _revision_heads_of_none, {}, {}, plain_reads=False
    ),
    "document_state.stored_at": _Reader(_stored_at, [address_sha256(URI2)], [address_sha256(URI2)]),
    "document_state.stored_at at a hidden address": _Reader(_stored_at_uri, [], []),
    "knowledge.dataset_get": _Reader(_dataset_get, _NO_DATASET, _NO_DATASET),
    "knowledge.dataset_approve": _Reader(_dataset_approve, _NO_APPROVAL, _NO_APPROVAL),
    "knowledge.get at a withheld address": _Reader(
        _knowledge_get, _GET_MISSING, _GET_MISSING, withheld=True
    ),
    "knowledge.query live versions": _Reader(_query_live_versions, {URI2: 1}, {URI2: 1}),
    "knowledge.source.inspect documents": _Reader(_inspect_documents, [URI2], [URI2]),
    "knowledge.source.consolidate names": _Reader(
        _consolidate_names, [URI, URI2], [URI2], by_org=True
    ),
    "code_drafts.purpose_lines": _Reader(_purpose_lines, _NO_PURPOSE, _NO_PURPOSE),
    "facet_dictionaries.served_catalogs": _Reader(
        _served_catalogs, {(URI, "d1"): None}, {(URI, "d1"): None}, by_org=True
    ),
    "documents.admitted_heads": _Reader(_admitted_heads, {URI2: 1}, {URI2: 1}),
    "document_reads.document_heads": _Reader(_document_heads, {URI2: 1}, {URI2: 1}),
    "document_reads.document_heads_split": _Reader(
        _document_heads_split, ({URI2: 1}, []), ({URI2: 1}, [URI])
    ),
    "document_reads.note_documents": _Reader(_note_documents, None, None),
    "document_reads.readable_heads": _Reader(
        _readable_heads, [(URI2, 1)], [(URI2, 1)], by_org=True
    ),
    "item_links_read.head_rows": _Reader(
        _head_rows, {(NS, URI2): 1}, {(NS, URI2): 1, (NS, URI): 2}, by_org=True
    ),
}


async def _figures(read: Callable[[], Awaitable[Any]]) -> tuple[Any, str, dict[str, str], bool]:
    """The answer of one read in its own HTTP request, its `Server-Timing`, the store
    figures of its ledger row (`out_ch_*`, `out_pg_*`) and whether it holds them back."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        answer = await read()
        timing = server_timing_header(5, narrowed=False)
    ledger = {
        k: v for k, v in request_work_columns(bag).items() if k.startswith(("out_ch_", "out_pg_"))
    }
    return answer, timing, ledger, bag.store_parts_withheld


@pytest.mark.parametrize("reader", list(_READERS))
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_hidden_target_head_tells_nothing_by_the_figures(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool, reader: str
) -> None:
    """Fails when a read of the target's heads, counted in the request, keeps the request's
    store figures while its condition can leave out a document at an address: the rows and
    bytes on the ledger row, and under the Postgres authority the statements, would tell a
    document there that carries a removal its caller does not hold from none. The figures
    are held back in both worlds, decided before the read's first counted statement, the
    withhold's tags read included: by the scope a read judges by, without asking the org,
    or by the org where the read judges by no scope taken before it. Every withhold's
    tags read answers: an address the check leaves out because the read failed would
    answer as missing too, and test no hold before it."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    case = _READERS[reader]
    with degradations.scoped():
        missing = await _figures(case.read)
        _store(world, _hidden_row(case))
        hidden = await _figures(case.read)
        noted = degradations.current()
    assert (missing[0], hidden[0]) == (case.missing, case.hidden)
    assert hidden[1:] == missing[1:]
    assert missing[1:] == ("app;dur=5", {}, True)
    assert bool(world["asked"]) is case.by_org
    assert world["before_hold"] == []
    assert not [n for n in noted if "source_withhold_unread" in n]


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
@pytest.mark.parametrize("reader", list(_READERS))
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_the_plain_filter_keeps_the_figures_only_where_no_labelled_row_may_be(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    reader: str,
    possible: bool,
) -> None:
    """Fails when a caller under the plain filter keeps the store figures in an org that may
    hold a labelled row, whose derived shadow's rows can share a granule with the target's,
    or loses them in an org that holds none, where every reader reads every row at the
    address."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    world["scope"], world["possible"] = PLAIN, possible
    case = _READERS[reader]
    answer, timing, ledger, withheld = await _figures(case.read)
    assert answer == case.missing
    assert withheld is possible and set(world["asked"]) == {ORG}
    if possible:
        assert (timing, ledger) == ("app;dur=5", {})
    else:
        assert ("ch;" in timing) is case.plain_reads
        assert (ledger.get("out_ch_statements", "0") != "0") is case.plain_reads
