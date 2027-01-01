"""A read whose address check runs under a native withhold sends the withhold's tags read
first (`copy_freshness.kept`), counted, which takes the rows at the addresses whatever
label columns they carry: every row of the target (`documents.tags_of`), or under a scope
whose condition reads a label column the versions of the names it judges, a hidden one of
the target included (`documents.served_tags`). A document there that carries a withheld
source's tag is left out before anything else is read, so its address answers early and
skips the holds the path of an address that holds nothing takes later. The request holds
its store figures back before the tags read: by the scope a reader passes, without asking
the org under a label-reading scope (`request_work.withhold_store_parts_under`), and with
no scope where the org may hold a labelled row (`request_work.withhold_store_parts_in`). So
`Server-Timing` and the ledger row's `out_ch_*` and `out_pg_*` columns are the same for a
hidden document at a withheld address and for an empty address: `knowledge.outline`, the
chunks `knowledge.synthesize` reads of a document (`document_reads.served_chunks`),
`knowledge.get` at a revision (`past_time._head`), the held item a release or a purge names
(`held_items._admitted_item`) and `GET /v1/knowledge.download`, each of which takes the
target's scope and holds by it first, with or without a withhold
(`documents.judged_scope`). In an org that holds no labelled row, every reader reads every
row at the address and the figures stay.

The world, its fakes and the figures of one request are those of the label-judged heads
test: each counted statement sent before the request holds its figures back is noted in
`before_hold`."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, NamedTuple, cast

import pytest
from fastapi import HTTPException

from server.core import pg
from server.core.errors import NotFoundError
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeOutlineInput,
    KnowledgeOutlineOutput,
)
from server.knowledge.app import (
    copy_freshness,
    document_reads,
    download_routes,
    held_items,
    past_time,
)
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import chunks as chunks_store
from server.knowledge.store import held_items as held_store
from server.memory.app.search import pg_validation
from server.observability import degradations
from tests.unit.test_label_judged_heads_figures import (
    NS,
    ORG,
    PLAIN,
    REMOVED,
    URI,
    WITHHELD,
    _counted,
    _figures,
    _row,
    _store,
)
from tests.unit.test_label_judged_heads_figures import world as world  # the fixture

ITEM = "item-1"  # the held item a release or a purge names


@pytest.fixture
def reads(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The world, with the reads past the address check each entry point sends: a
    document's chunks, the held rows of a source by item id, and what a read at a revision
    asks of the namespace's history, which holds none."""

    async def list_for_doc(org: str, namespace: str, uri: str, **_: Any) -> list[Any]:
        _counted(world, 0, "chunks.list_for_doc")
        return []

    async def item(org: str, namespace: str, name: str, item_id: str, **_: Any) -> Any:
        found = world["held"].get((namespace, item_id))
        _counted(world, int(found is not None), "held_items.item")
        return found

    async def retained_from(org: str, namespace: str) -> int:
        return 0

    async def retention_days(org: str, namespace: str) -> int:
        return 0

    @asynccontextmanager
    async def published_reads(*_a: Any, **_k: Any) -> AsyncIterator[None]:
        yield

    world["held"] = {}
    monkeypatch.setattr(chunks_store, "list_for_doc", list_for_doc)
    monkeypatch.setattr(document_reads, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    monkeypatch.setattr(held_store, "item", item)
    monkeypatch.setattr(past_time.store, "retained_from", retained_from)
    monkeypatch.setattr(past_time, "namespace_retention_days", retention_days)
    monkeypatch.setattr(pg_validation, "published_reads", published_reads)
    return world


def _hide(world: dict[str, Any]) -> None:
    """Store at `URI` a document the request's scope hides that carries a withheld
    source's tag, and a held item of it."""
    _store(world, {**_row(URI, 2, (REMOVED,)), "tags": [WITHHELD]})
    world["held"][(NS, ITEM)] = {"item_id": ITEM, "source_uri": URI, "namespace": NS}


async def _outline() -> Any:
    out = await document_reads.handle_knowledge_outline(
        KnowledgeOutlineInput(org=ORG, namespace=NS, source_uri=URI)
    )
    return out.model_dump()


async def _served_chunks() -> Any:
    return await document_reads.served_chunks(ORG, NS, URI)


async def _get_revision() -> Any:
    """`knowledge.get` at revision 1 of `URI`: today's head names what the read serves."""
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, revision=1)
    )
    return out.found, out.source_uri


async def _held_item() -> Any:
    """The held item `ITEM` a release of a namespace source's value names."""
    src = SimpleNamespace(org=ORG, namespace=NS, name="wiki", access=NAMESPACE_ACCESS, mirror="")
    try:
        await held_items._admitted_item(cast(KnowledgeSource, src), ITEM)
    except NotFoundError as e:
        return e.code, str(e)
    raise AssertionError("the held item was admitted")


async def _download() -> Any:
    try:
        await download_routes._download(ORG, NS, URI, inline=False)
    except HTTPException as e:
        return e.status_code, e.detail
    raise AssertionError("the download was served")


class _Entry(NamedTuple):
    read: Callable[[], Awaitable[Any]]
    # The answer for an address that holds nothing, and for one whose document is hidden
    # and carries a withheld source's tag.
    answer: Any


_NO_HELD_ITEM = ("RESOURCE_NOT_FOUND", f"No held item {ITEM} in source 'wiki'.")
_NO_DOCUMENT = (
    404,
    {"code": "NOT_FOUND", "message": "no document at this source_uri in the namespace"},
)

_ENTRIES: dict[str, _Entry] = {
    "knowledge.outline": _Entry(
        _outline, KnowledgeOutlineOutput(found=False, source_uri=URI).model_dump()
    ),
    "document_reads.served_chunks": _Entry(_served_chunks, ([], 0)),
    "knowledge.get at a revision": _Entry(_get_revision, (False, URI)),
    "held_items._admitted_item": _Entry(_held_item, _NO_HELD_ITEM),
    "knowledge.download": _Entry(_download, _NO_DOCUMENT),
}


@pytest.mark.parametrize("entry", list(_ENTRIES))
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_withheld_hidden_document_answers_with_the_figures_of_an_empty_address(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool, entry: str
) -> None:
    """Fails when a read whose address check sends the withhold's tags read keeps the
    request's store figures for a hidden document whose withheld tag answers the address
    early, where an empty address goes on to a read that holds them back: `Server-Timing`
    and the ledger row would tell the hidden document from no document. The figures are
    held back in both worlds before the first counted statement, and the tags read
    answers: one that failed would leave the address out as well."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    case = _ENTRIES[entry]
    with degradations.scoped():
        missing = await _figures(case.read)
        _hide(reads)
        hidden = await _figures(case.read)
        noted = degradations.current()
    assert (missing[0], hidden[0]) == (case.answer, case.answer)
    assert hidden[1:] == missing[1:]
    assert missing[1:] == ("app;dur=5", {}, True)
    assert reads["before_hold"] == []
    assert not [n for n in noted if "source_withhold_unread" in n]


@pytest.mark.parametrize("entry", list(_ENTRIES))
async def test_an_org_that_holds_no_labelled_row_keeps_the_figures(
    reads: dict[str, Any], entry: str
) -> None:
    """Fails when the hold before the tags read is taken whatever the org holds: in an org
    with no label set and no removal entry every reader reads every row at the address, so
    the answer keeps its figures."""
    reads["scope"], reads["possible"] = PLAIN, False
    case = _ENTRIES[entry]
    answer, timing, ledger, withheld = await _figures(case.read)
    assert answer == case.answer
    assert not withheld and set(reads["asked"]) == {ORG}
    assert "ch;" in timing and ledger["out_ch_statements"] != "0"


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_download_of_a_hidden_document_answers_with_the_figures_of_an_empty_address(
    reads: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a download reads the document at the address, counted, and judges its
    labels after the read without holding the request's store figures back: with no
    withhold in the namespace, a ledger row the download files would tell a document there
    that the caller's labels hide from no document. The read takes the target's scope and
    holds first (`documents.judged_scope`)."""

    async def nothing_withheld(org: str, pairs: Any, *, ch: Any = None) -> Any:
        return copy_freshness.Withheld()

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(copy_freshness, "withheld_for", nothing_withheld)
    missing = await _figures(_download)
    _store(reads, _row(URI, 2, (REMOVED,)))
    hidden = await _figures(_download)
    assert (missing[0], hidden[0]) == (_NO_DOCUMENT, _NO_DOCUMENT)
    assert hidden[1:] == missing[1:] == ("app;dur=5", {}, True)
    assert reads["before_hold"] == [] and reads["asked"] == []
