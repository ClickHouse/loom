"""A document read or search at a past time (`past_time.get_past`, `search_past`) holds
the request's store figures back by its label scope and the org before its first read,
whatever it finds (`request_work.withhold_store_parts_under`).

Its statements read rows in their ranges that the label condition then leaves out: the
restore records of a document that carries a removal its caller does not hold
(`store.restores_after`, which reads every record filed under the names), that
document's chunks, which the legs, the retirement read and the start of retained history
pass over, and rows of a derived shadow sorted beside the namespace in a granule a read
takes. A read that reaches the document heads holds the figures back there
(`source_claims.served_document`, `served_heads`), but a search whose legs find no hit and
a read of a withheld address reach none. The store reads below are fakes that note, for
each statement, the rows of the world in its range (100 bytes a row) and answer as the
statement would, the hidden rows left out; the `Server-Timing` and the ledger row's
`out_ch_*` columns come from the real builders.

A defect these fail on: such a read whose request keeps its figures under a scope whose
condition reads a label column, or under the plain filter in an org that may hold a
labelled row, so its `Server-Timing` tells a hidden document from none; one that decides
the hold only after a read; and one that holds them back under the plain filter in an org
that holds no labelled row.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import ch, label_scope, naming, request_work
from server.core.datetimes import utc_now
from server.core.label_scope import LabelScope
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeSearchInput
from server.knowledge.app import knowledge_search as live
from server.knowledge.app import past_time
from server.knowledge.store import past_time as past_store
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.withheld_copies import withhold

ORG, NS = "acme", "team"
SHADOW = naming.shadow_of(NS)
REMOVED, SHARED = "legal#0:r", 8  # a removal the caller does not hold; a set it reads
TAG = "knowledge.past_time req-1"
# The chunks of the readable document every world holds, which matches no query below, and
# those of the hidden document, with the one restore record filed for it after the time.
SEEN_CHUNKS, HIDDEN_CHUNKS = 3, 2
_READ_LABELS = {
    "leaves a removal out": LabelScope(targets=(NS,), unheld={NS: (REMOVED,)}),
    "reads a shadow's set": LabelScope(
        targets=(NS,), shadows={SHADOW: (SHARED,)}, loaded={SHADOW: frozenset({SHARED})}
    ),
}
PLAIN = LabelScope(targets=(NS,))


class _World:
    """The namespace as the reads at a past time find it: a readable document no query
    matches, and with `hidden` a document the request's condition leaves out, which a
    restore wrote again after the time asked. Each statement notes the rows in its range
    and whether the request held its figures back when it was sent."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, hidden: bool) -> None:
        self.hidden = hidden
        self.at = utc_now() - timedelta(days=1)
        self.held_at_reads: list[bool] = []
        embedder = SimpleNamespace(model_name="model-now", embed=AsyncMock(return_value=[0.0]))

        async def resolve(input: KnowledgeSearchInput) -> SimpleNamespace:
            return SimpleNamespace(input=input)

        @asynccontextmanager
        async def published(*_: Any, **__: Any) -> AsyncIterator[None]:
            yield

        monkeypatch.setattr(live, "resolve_search", resolve)
        monkeypatch.setattr(live, "_rerank_endpoint", lambda _input: "")
        monkeypatch.setattr(past_time, "get_embedder", lambda: embedder)
        monkeypatch.setattr(past_time.pg, "enabled", lambda: False)
        monkeypatch.setattr(past_time.pg_validation, "published_reads", published)
        monkeypatch.setattr(past_time, "namespace_retention_days", AsyncMock(return_value=0))
        monkeypatch.setattr(past_time, "_default_client", lambda: None)
        monkeypatch.setattr(past_time, "_ranked_at", self.ranked_at)
        for name in (
            "restores_after",
            "retired_in_second",
            "retained_from",
            "holds_imported",
            "other_model_ingestions",
        ):
            monkeypatch.setattr(past_store, name, getattr(self, name))

    def _read(self, rows: int) -> None:
        self.held_at_reads.append(request_work.store_parts_withheld())
        request_work.note_ch_summary(
            {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
        )

    def _chunks(self) -> int:
        return SEEN_CHUNKS + (HIDDEN_CHUNKS if self.hidden else 0)

    async def ranked_at(self, *_: Any) -> list[Any]:
        """The legs scan the chunks live then and keep none: the readable document does
        not match, and the condition leaves the hidden one out."""
        self._read(self._chunks())
        return []

    async def restores_after(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        """Every restore record filed under the names, whatever its document's label."""
        self._read(int(self.hidden))
        if not self.hidden:
            return []
        record = {"namespace": NS, "source_uri": "notes/hidden.md", "labels": ""}
        return [{**record, "absent": 1, "in_second": 0, "unrecorded": 0, "records": 1}]

    async def retired_in_second(self, *_: Any, **__: Any) -> int:
        self._read(self._chunks())
        return 0

    async def retained_from(self, *_: Any, **__: Any) -> int:
        """The oldest readable ingestion's stamp, read over every chunk of the names."""
        self._read(self._chunks())
        return 1

    async def holds_imported(self, *_: Any, **__: Any) -> bool:
        self._read(1 + int(self.hidden))
        return False

    async def other_model_ingestions(self, *_: Any, **__: Any) -> list[tuple[str, int]]:
        self._read(self._chunks())
        return []

    async def search(self) -> Any:
        out = await past_time.search_past(
            KnowledgeSearchInput(org=ORG, namespace=NS, query="tide tables", known_as_of=self.at)
        )
        return [hit.source_uri for hit in out.results]

    async def get_at(self) -> Any:
        uri = withhold(ORG, NS)
        out = await past_time.get_past(
            KnowledgeGetInput(org=ORG, namespace=NS, source_uri=uri, known_as_of=self.at)
        )
        return out.found

    async def get_revision(self) -> Any:
        uri = withhold(ORG, NS)
        out = await past_time.get_past(
            KnowledgeGetInput(org=ORG, namespace=NS, source_uri=uri, revision=1)
        )
        return out.found


# The reads that reach no document head: a search whose legs find no hit, and a read at a
# time or by revision of an address whose copy is withheld.
_READS: dict[str, Callable[[_World], Awaitable[Any]]] = {
    "search with no hit": _World.search,
    "get at a time of a withheld address": _World.get_at,
    "get by revision of a withheld address": _World.get_revision,
}
_ANSWERS = {
    "search with no hit": [],
    "get at a time of a withheld address": False,
    "get by revision of a withheld address": False,
}


def _scope_is(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def scope_of(org: str, names: Any) -> LabelScope:
        assert (org, list(names)) == (ORG, [NS])
        return scope

    monkeypatch.setattr(label_scope, "scope", scope_of)


def _org_labels(monkeypatch: pytest.MonkeyPatch, possible: bool) -> None:
    async def check(org: str) -> bool:
        assert org == ORG
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", check)


async def _figures(
    world: _World, read: Callable[[_World], Awaitable[Any]]
) -> tuple[Any, str, dict[str, str], bool]:
    """The answer of one read in its own HTTP request, its `Server-Timing`, the store
    figures of its ledger row (`out_ch_*`, `out_pg_*`) and whether it holds them back."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        answer = await read(world)
        timing = server_timing_header(5, narrowed=False)
    ledger = {
        k: v for k, v in request_work_columns(bag).items() if k.startswith(("out_ch_", "out_pg_"))
    }
    return answer, timing, ledger, bag.store_parts_withheld


@pytest.mark.parametrize("scope", list(_READ_LABELS))
@pytest.mark.parametrize("read", list(_READS))
async def test_a_past_read_that_reaches_no_head_tells_no_hidden_document_by_its_figures(
    monkeypatch: pytest.MonkeyPatch, read: str, scope: str
) -> None:
    """Fails when a read at a past time under a scope whose condition reads a label column
    keeps its store figures because it reached no document head, or holds them back only
    after a statement ran: the rows and bytes its statements read grow with a document the
    caller is not served, so `Server-Timing` and the ledger row would tell that document
    from none. The answer is the same either way, and so are both, which carry no store
    figures whether or not the document is there."""
    _scope_is(monkeypatch, _READ_LABELS[scope])
    _org_labels(monkeypatch, True)
    empty = _World(monkeypatch, hidden=False)
    missing = await _figures(empty, _READS[read])
    hidden = _World(monkeypatch, hidden=True)
    assert await _figures(hidden, _READS[read]) == missing
    assert missing == (_ANSWERS[read], "app;dur=5", {}, True)
    assert empty.held_at_reads and all(empty.held_at_reads + hidden.held_at_reads)


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
@pytest.mark.parametrize("read", list(_READS))
async def test_the_plain_filter_keeps_the_figures_only_where_no_labelled_row_may_be(
    monkeypatch: pytest.MonkeyPatch, read: str, possible: bool
) -> None:
    """Fails when a read at a past time under the plain filter, which names the namespace
    alone, keeps its store figures in an org that may hold a labelled row, or loses them in
    one that holds none. Once the parts merge, a granule at the edge of the namespace's
    rows can hold rows of a derived shadow sorted beside it, which a read there takes too;
    in an org with no label set and no removal entry no shadow holds a row, and nothing is
    hidden from any reader."""
    _scope_is(monkeypatch, PLAIN)
    _org_labels(monkeypatch, possible)
    world = _World(monkeypatch, hidden=False)
    answer, timing, ledger, withheld = await _figures(world, _READS[read])
    assert answer == _ANSWERS[read]
    assert withheld is possible
    assert all(world.held_at_reads) is possible
    if possible:
        assert (timing, ledger) == ("app;dur=5", {})
    else:
        assert "ch;" in timing
        assert int(ledger["out_ch_statements"]) == len(world.held_at_reads)
