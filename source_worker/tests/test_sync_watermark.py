"""The cursor the sync engine stores for each reference reader over the model upstream,
against a Loom held in memory: a failed put keeps it before the document, so the next
turn holds every document; and a document edited in the newest second a listing read is
listed by the next changed-since turn."""

from __future__ import annotations

import math
from datetime import timedelta
from pathlib import Path

import pytest
from loom_source_worker.conformance.fake_loom import MemoryLoom
from loom_source_worker.sync_types import Page
from model_upstream import ADAPTERS, Adapter, ModelBackend, ModelUpstream, turn

TURN_S = 600


def _ids(pages: list[Page]) -> list[str]:
    return [item.id for page in pages for item in page.items]


async def _walk(
    adapter: Adapter, model: ModelUpstream, scratch: Path, checkpoint: str | None
) -> list[Page]:
    """A fresh reader's pages from `checkpoint` to the listing's end."""
    reader = adapter.reader(model, adapter.origin(model), scratch)
    pages: list[Page] = []
    while True:
        async for page in reader.list_since(checkpoint, full=True, deadline=math.inf):
            pages.append(page)
        if not pages or not pages[-1].more:
            return pages
        checkpoint = pages[-1].checkpoint


def _model(documents: int) -> ModelUpstream:
    model = ModelUpstream()
    for n in range(documents):
        model.create(f"text of page {n}")
    return model


@pytest.mark.parametrize("name", sorted(ADAPTERS))
async def test_a_failed_put_keeps_the_cursor_before_its_document(name: str, tmp_path: Path) -> None:
    adapter, model = ADAPTERS[name], _model(7)
    pages = await _walk(adapter, model, tmp_path, None)
    assert len(pages) >= 2
    failed = pages[1].items[-1].id
    loom = MemoryLoom(turn_ends_in_s=TURN_S, fail_put=failed)
    backend = ModelBackend(model, adapter, tmp_path)

    report = await turn(loom, backend)
    assert (report.outcome, report.error) == ("done", "internal")
    assert failed not in loom.held
    resumed = _ids(await _walk(adapter, model, tmp_path, loom.checkpoint or None))
    assert resumed == _ids(pages[1:])

    loom.fail_put = None
    await turn(loom, backend)
    revisions = {adapter.prefix + one: adapter.revision(model, one) for one in model.order}
    assert loom.held == revisions


@pytest.mark.parametrize("name", sorted(ADAPTERS))
async def test_an_edit_in_the_newest_second_read_is_listed_next(name: str, tmp_path: Path) -> None:
    adapter, model = ADAPTERS[name], _model(4)
    loom = MemoryLoom(turn_ends_in_s=TURN_S)
    backend = ModelBackend(model, adapter, tmp_path)
    await turn(loom, backend)
    assert loom.held.keys() == {adapter.prefix + one for one in model.order}

    # The upstream stamps an edit of the first page within the second of the newest
    # modified time the turn read, after the turn read it.
    newest = max(doc.modified for doc in model.docs.values())
    first = model.order[0]
    model.docs[first].text = "edited within the second"
    model.docs[first].modified = newest + timedelta(milliseconds=500)
    loom.full = False
    await turn(loom, backend)
    assert loom.held[adapter.prefix + first] == adapter.revision(model, first)
