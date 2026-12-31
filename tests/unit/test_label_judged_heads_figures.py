"""A knowledge read that takes a target's document heads by address, counted in the
request, and judges their labels after the read holds the request's store figures back,
decided before the read whatever it finds: `documents.label_split`, `label_hidden`,
`admitted_heads`, `known_uris` and `revision_heads`, `document_reads.document_heads` and
`document_heads_split` (which read every head through `document_reads.served_heads`
first), `note_documents`, `readable_heads`, `document_state.stored_at`,
`knowledge.dataset_get`, `facet_dictionaries.served_catalogs` and
`item_links_read.head_rows`. A read that judges by the request's scope of the target holds
them back by that scope and the org (`documents.judged_scope`), for a list of no address
too, since a caller may pass what its own read found; a read with no scope before it, a
write's label read of the documents it cites, judged by a scope built from what it found,
the live versions a dictionary facet reads, whose condition leaves out a document that
carries a removal entry, and a links read's head read, judged by its caller, holds them
back where the org may hold a labelled row (`request_work.withhold_store_parts_in`).

The target's read takes a head at an address whatever label columns it carries, so its
rows and bytes, and under the Postgres authority its statements, would tell a document
there that carries a removal its caller does not hold from no document. With the figures
held back, `Server-Timing` and the ledger row's `out_ch_*` and `out_pg_*` columns are the
same either way. `loom.documents` sorts by namespace name, so under the plain filter a
granule at the edge of the target's rows can hold rows of a derived shadow sorted beside
it, which the read takes too: a caller under the plain filter keeps the figures only in an
org that holds no labelled row."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest

from server.auth import namespace_labels
from server.core import ch, label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.knowledge.api.models_knowledge import KnowledgeDatasetGetInput
from server.knowledge.app import (
    copy_freshness,
    datasets,
    document_reads,
    document_state,
    facet_dictionaries,
    item_links_read,
    source_access,
)
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.store import document_removals, pg_documents
from server.knowledge.store import documents as documents_repo
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS = "acme", "docs"
SHADOW = naming.shadow_of(NS)
# The address a hidden document may be at, and one that holds a document every scope reads.
URI, URI2 = "kb://plan.md", "kb://notes.md"
REMOVED = "legal#0:r"  # a removal entry the hidden document carries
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


class _CH:
    """`loom.documents` rows by (namespace, address); each statement notes its summary on
    the bound work, 100 bytes a row found."""

    def __init__(self, rows: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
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
        request_work.note_ch_summary(
            {"read_rows": len(found), "read_bytes": 100 * len(found), "elapsed_ns": 1_000_000}
        )
        if "empty(reach_removed)" in sql:  # applied after the merge, once the row is read
            found = [row for row in found if not row["reach_removed"]]
        return found


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The target holds a published document at `URI2`; the request's scope of the target
    and the scope a write's label judges cited heads by are `scope`, and the org check
    answers `possible`, noting each org it is asked about in `asked`."""
    state: dict[str, Any] = {
        "heads": {},
        "rows": {},
        "scope": LEAVES_OUT,
        "possible": True,
        "asked": [],
    }

    async def heads(
        org: str, namespace: str, uris: list[str], *, columns: Any = ()
    ) -> dict[str, pg_documents.Head]:
        request_work.note_pg_statement(1.0)
        return {u: h for u in uris if (h := state["heads"].get((namespace, u))) is not None}

    async def head_hashes(org: str, namespace: str, held: Any) -> dict[str, pg_documents.HeadHash]:
        request_work.note_pg_statement(1.0)
        found = {u: h for u in held if (h := state["heads"].get((namespace, u))) is not None}
        return {
            u: pg_documents.HeadHash(int(h.row["version"]), False, "", "-", int(h.row["revision"]))
            for u, h in found.items()
        }

    async def head_revisions(
        org: str, namespace: str, held: Any
    ) -> dict[str, pg_documents.HeadRevision]:
        request_work.note_pg_statement(1.0)
        found = {u: h for u in held if (h := state["heads"].get((namespace, u))) is not None}
        return {
            u: pg_documents.HeadRevision(
                int(h.row["version"]), int(h.row["revision"]), deleted=False, text_bytes=0
            )
            for u, h in found.items()
        }

    async def purges(addresses: Any, *, ch: Any = None) -> list[Any]:
        return []

    async def served(org: str, namespace: str, uris: Any, **_: Any) -> list[str]:
        return list(dict.fromkeys(uris))

    async def withheld(org: str, namespace: str, uri: str) -> bool:
        return False

    async def scope_of(org: str, names: Any) -> LabelScope:
        assert list(names) == [NS]
        scope: LabelScope = state["scope"]
        return scope

    @asynccontextmanager
    async def citing(org: str, namespace: str, cited: Any) -> AsyncIterator[LabelScope]:
        yield state["scope"]

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        return SimpleNamespace(marked=False)

    async def possible(org: str) -> bool:
        state["asked"].append(org)
        return bool(state["possible"])

    monkeypatch.setattr(documents_repo, "_default_client", lambda: _CH(state["rows"]))
    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(pg_documents, "head_hashes", head_hashes)
    monkeypatch.setattr(pg_documents, "head_revisions", head_revisions)
    monkeypatch.setattr(document_removals, "purges", purges)
    monkeypatch.setattr(copy_freshness, "served", served)
    monkeypatch.setattr(copy_freshness, "hidden", withheld)
    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(namespace_labels, "citing", citing)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    _store(state, _row(URI2, 1))
    return state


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
    return out.found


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
    "knowledge.dataset_get": _Reader(_dataset_get, False, False),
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
    are held back in both worlds, decided before the read: by the scope a read judges by,
    without asking the org, or by the org where the read judges by no scope taken before
    it."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    case = _READERS[reader]
    missing = await _figures(case.read)
    _store(world, _row(URI, 2, (REMOVED,)))
    hidden = await _figures(case.read)
    assert (missing[0], hidden[0]) == (case.missing, case.hidden)
    assert hidden[1:] == missing[1:]
    assert missing[1:] == ("app;dur=5", {}, True)
    assert bool(world["asked"]) is case.by_org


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
