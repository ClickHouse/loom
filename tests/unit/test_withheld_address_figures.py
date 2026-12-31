"""A read of one document address under a native withhold, and the coverage of a
namespace's history, answer and count the same whether a row the caller's labels hide is
there or not.

`knowledge.get`, `knowledge.outline` and the chunks `knowledge.synthesize` reads of a
document (`document_reads.served_chunks`) ask first whether the namespace withholds the
address (`copy_freshness.hidden`). Under a native withhold that reads the tags of the
address's rows (`documents.tags_of`), counted, and an address it leaves out answers before
the document read that holds the request's store figures back
(`source_claims.served_document`). Each reader takes the request's label scope of the
target and holds the figures back by it and the org before its first statement
(`request_work.withhold_store_parts_under`), and the tags read keeps only the rows that
scope admits, under the target and the shadows it reads: a document a label hides decides
neither whether the address is withheld nor anything the request counts.

`namespace.history_coverage` reads where the namespace's document history starts
(`store.retained_from`) and, for a period, how many keys changed (`store.change_counts`),
counted, each under the label condition, so its rows and bytes grow with versions the
condition leaves out. It holds the figures back the same way at its start.

The answer, `Server-Timing` and the ledger row's `out_ch_*` and `out_pg_*` columns are
compared in two worlds that differ by one row the caller's labels hide. An org that holds
no labelled row keeps its figures."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest

from server.core import ch, label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.identity.api.models import NamespaceHistoryCoverageInput
from server.identity.app import namespace_history_coverage as coverage_op
from server.identity.app import past_reads
from server.identity.store import namespace_guides, skills
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeOutlineInput
from server.knowledge.app import copy_freshness, document_reads, source_access
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import chunks as chunks_store
from server.knowledge.store import (
    document_drafts,
    document_marks,
    document_parses,
    document_removals,
    pg_documents,
)
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import past_time as document_past_store
from server.memory.app import past_time as memory_past
from server.memory.app.search import pg_validation
from server.memory.store import past_time as memory_past_store
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS, URI = "acme", "docs", "kb://plan.md"
SHADOW = naming.shadow_of(NS)
REMOVED = "legal#0:r"  # a removal entry the hidden document carries
SHARED, OTHER = 8, 7  # a set of the shadow the scope reads, and one it does not
# The tag of a native source whose admin chose withhold and whose deletion clock is past
# its bound: an address whose document carries it is left out (`copy_freshness.Withheld`).
WITHHELD = source_tag("wiki")
AT = datetime(2030, 1, 1)
TAG = "knowledge.get req-1"
# The caller holds no `REMOVED` and reads the shadow's set `SHARED`: its condition reads
# label columns.
LEAVES_OUT = LabelScope(
    targets=(NS,),
    unheld={NS: (REMOVED,)},
    shadows={SHADOW: (SHARED,)},
    loaded={SHADOW: frozenset({SHARED})},
)
PLAIN = LabelScope(targets=(NS,))


def _row(
    namespace: str,
    version: int,
    *,
    removed: tuple[str, ...] = (),
    label: int = 0,
    tags: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "source_uri": URI,
        "doc_id": "11111111-1111-1111-1111-111111111111",
        "title": "Plan",
        "content": "text",
        "content_sha256": "a" * 64,
        "user_id": "-",
        "tags": list(tags),
        "metadata": "{}",
        "version": version,
        "revision": version,
        "superseded_at": None,
        "ingested_at": AT,
        "source_class": "user",
        "actor": "writer",
        "label_set_id": label,
        "input_namespaces": ["hr#0"] if label else [],
        "reach_removed": list(removed),
    }


# A document of the target that `LEAVES_OUT` hides, of the withheld native source.
HIDDEN = _row(NS, 3, removed=(REMOVED,), tags=(WITHHELD,))
# Documents `LEAVES_OUT` hides that carry the withheld source's tag: under the target, with
# a removal its caller does not hold, and in the shadow, of a set it does not read.
_HIDDEN = {
    "target removal": HIDDEN,
    "shadow set": _row(SHADOW, 3, label=OTHER, tags=(WITHHELD,)),
}
# A document of the shadow of a set `LEAVES_OUT` reads, which no source wrote.
READABLE = _row(SHADOW, 2, label=SHARED)


def _counted(rows: int) -> None:
    """Note a ClickHouse statement that read `rows` rows, 100 bytes each, on the bound work."""
    request_work.note_ch_summary(
        {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
    )


class _CH:
    """`loom.documents` rows by (namespace, address): the withhold's tags read and the
    keyed head reads. Each statement notes every row it reads, the ones its condition
    then leaves out included."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows: dict[tuple[str, str], dict[str, Any]] = self.state["rows"]
        if "groupUniqArrayArray(tags)" in sql:
            if "ns" in params:  # the address's rows under the namespace's own name alone
                read = [r for u in params["uris"] if (r := rows.get((params["ns"], u)))]
                kept = read
            else:  # under the scope's condition: its targets and the shadows it reads
                names = {v for v in params.values() if isinstance(v, str)} & {NS, SHADOW}
                read = [r for (n, u), r in rows.items() if n in names and u in params["uris"]]
                kept = [r for r in read if label_scope.admits(r, self.state["scope"])]
            _counted(len(read))
            tags: dict[str, set[str]] = {}
            for r in kept:
                tags.setdefault(r["source_uri"], set()).update(r["tags"])
            return [{"source_uri": u, "tags": sorted(t)} for u, t in tags.items()]
        assert "FROM loom.documents FINAL" in sql, sql
        found = [dict(rows[(params["ns"], u)]) for u in params["uris"] if (params["ns"], u) in rows]
        for row in found:
            row["deleted"] = row["superseded_at"] is not None
            row["text_bytes"] = len(row["content"])
        _counted(len(found))
        return found


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A native withhold applies in the target. The request's scope of the target is
    `scope`, and the org check answers `possible`."""
    state: dict[str, Any] = {"heads": {}, "rows": {}, "scope": LEAVES_OUT, "possible": True}

    async def heads(
        org: str, namespace: str, uris: list[str], *, columns: Any = ()
    ) -> dict[str, pg_documents.Head]:
        request_work.note_pg_statement(1.0)
        return {u: h for u in uris if (h := state["heads"].get((namespace, u))) is not None}

    async def purges(addresses: Any, *, ch: Any = None) -> list[Any]:
        return []

    async def withheld_for(org: str, pairs: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return copy_freshness.Withheld(org=ORG, tagged=frozenset({(NS, WITHHELD)}))

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return {}

    async def no_drafts(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def no_chunks(*_a: Any, **_k: Any) -> list[Any]:
        _counted(0)
        return []

    async def scope_of(org: str, names: Any) -> LabelScope:
        assert list(names) == [NS]
        # A loader reads the label state over a few turns of the loop, so a read started
        # beside it can run first.
        for _ in range(3):
            await asyncio.sleep(0)
        scope: LabelScope = state["scope"]
        return scope

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        return SimpleNamespace(marked=False)

    async def possible(org: str) -> bool:
        return bool(state["possible"])

    monkeypatch.setattr(documents_repo, "_default_client", lambda: _CH(state))
    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(document_removals, "purges", purges)
    monkeypatch.setattr(copy_freshness, "withheld_for", withheld_for)
    monkeypatch.setattr(document_drafts, "of_documents", no_drafts)
    monkeypatch.setattr(document_parses, "section_index", nothing)
    monkeypatch.setattr(document_marks, "open_reads", nothing)
    monkeypatch.setattr(chunks_store, "list_for_doc", no_chunks)
    monkeypatch.setattr(document_reads, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    return state


def _store(state: dict[str, Any], row: dict[str, Any]) -> None:
    """Store `row`, published: its head and its ClickHouse row."""
    key = (row["namespace"], row["source_uri"])
    state["heads"][key] = pg_documents.Head(row, owed=False)
    state["rows"][key] = row


async def _get() -> Any:
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI)
    )
    return out.found, out.source_uri


async def _outline() -> Any:
    out = await document_reads.handle_knowledge_outline(
        KnowledgeOutlineInput(org=ORG, namespace=NS, source_uri=URI)
    )
    return out.found, out.source_uri


async def _served_chunks() -> Any:
    return await document_reads.served_chunks(ORG, NS, URI)


async def _ordinary_row() -> Any:
    """The row `knowledge.get` serves at `URI` (`document_reads._ordinary_get_row`)."""
    row = await document_reads.ordinary_row(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI)
    )
    return None if row is None else (row.namespace, row.version)


class _Reader(NamedTuple):
    read: Callable[[], Awaitable[Any]]
    missing: Any  # the answer of an address that holds nothing the caller may read


_READERS = {
    "knowledge.get": _Reader(_get, (False, URI)),
    "knowledge.outline": _Reader(_outline, (False, URI)),
    "document_reads.served_chunks": _Reader(_served_chunks, ([], 0)),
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


@pytest.mark.parametrize("hidden_row", list(_HIDDEN))
@pytest.mark.parametrize("reader", list(_READERS))
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_hidden_document_at_a_withheld_address_moves_no_figure(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    reader: str,
    hidden_row: str,
) -> None:
    """Fails when a document the caller's labels hide, of a source the namespace withholds,
    changes the answer or the store figures of a read at its address: the tags read takes
    it, and an address left out on its tag answered before the document read that holds
    the figures back, so `Server-Timing` and the ledger row told it from an empty address.
    Both worlds answer as an address that holds nothing, with the figures held back."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    case = _READERS[reader]
    empty = await _figures(case.read)
    _store(world, _HIDDEN[hidden_row])
    hidden = await _figures(case.read)
    assert (empty[0], hidden[0]) == (case.missing, case.missing)
    assert hidden[1:] == empty[1:] == ("app;dur=5", {}, True)


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_hidden_documents_tag_does_not_withhold_the_document_served(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a document the caller's labels hide decides whether the document the
    caller is served at the address is withheld: beside a readable document of the
    shadow, a hidden document of the target that carries the withheld source's tag left
    the address out, where without it the shadow's document is served."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _store(world, READABLE)
    alone = await _figures(_ordinary_row)
    _store(world, HIDDEN)
    beside = await _figures(_ordinary_row)
    assert alone[0] == beside[0] == (SHADOW, 2)
    assert beside[1:] == alone[1:] == ("app;dur=5", {}, True)


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_readable_document_of_the_withheld_source_stays_withheld(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when the tags read under the caller's condition leaves out a document the
    caller reads: one that carries the withheld source's tag, under the target or the
    shadow, still withholds its address."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _store(world, _row(SHADOW, 2, label=SHARED, tags=(WITHHELD,)))
    assert (await _figures(_ordinary_row))[0] is None
    world["rows"].clear()
    world["heads"].clear()
    _store(world, _row(NS, 2, tags=(WITHHELD,)))
    assert (await _figures(_ordinary_row))[0] is None


@pytest.mark.parametrize("reader", list(_READERS))
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_an_org_with_no_labelled_row_keeps_its_figures(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool, reader: str
) -> None:
    """Fails when a caller under the plain filter, in an org that holds no labelled row,
    loses the figures of a read at a withheld address: every reader reads every row at
    the address there, so nothing hidden can move them."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    world["scope"], world["possible"] = PLAIN, False
    _store(world, _row(NS, 2, tags=(WITHHELD,)))
    answer, timing, ledger, held = await _figures(_READERS[reader].read)
    assert answer == _READERS[reader].missing
    assert held is False
    assert timing.startswith("app;dur=5, ch;") and ledger["out_ch_statements"] != "0"


# -- namespace.history_coverage ------------------------------------------------------

NOW = datetime(2030, 6, 1, tzinfo=UTC)


@pytest.fixture
def coverage(monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]) -> dict[str, Any]:
    """The reads of `namespace.history_coverage`, each counted where it is counted. The
    oldest ingestion's read (`store.retained_from`) and the change counts
    (`store.change_counts`) read every version in their ranges, `hidden` more where a
    version the caller's labels hide is there; the oldest memory version is read
    uncounted, as `_history_start` reads it. `readable` is what the caller's gate check
    answers for the namespace."""
    state: dict[str, Any] = {"hidden": 0, "readable": True}

    async def admit(*_a: Any, **_k: Any) -> bool:
        return False

    async def bounds_and_heads(*_a: Any, **_k: Any) -> Any:
        _counted(1)  # the directory leg alone
        return {}, {}, None

    async def oldest_version(*_a: Any, **_k: Any) -> int:
        return 0

    async def change_counts(*_a: Any, **_k: Any) -> dict[str, int]:
        _counted(2 + state["hidden"])
        return {"added": 2}

    async def fence(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def shared(_org: str, _ns: str, bounds: list[int], _p: str = "") -> list[Any]:
        return [memory_past.SharedSet() for _ in bounds]

    async def reach(org: str, namespaces: list[str], **_: Any) -> Any:
        found = list(namespaces) if state["readable"] else []
        return found, set(), set()

    async def first_acts(*_a: Any) -> tuple[None, None]:
        return None, None

    async def first_written(*_a: Any) -> None:
        return None

    async def retained_from(*_a: Any, **_k: Any) -> int:
        _counted(1 + state["hidden"])
        return 1_000_000_000

    async def not_fenced(*_a: Any) -> bool:
        return False

    from server.erasure.app import ledger_reads

    monkeypatch.setattr(pg_validation, "admit", admit)
    monkeypatch.setattr(memory_past_store, "bounds_and_heads", bounds_and_heads)
    monkeypatch.setattr(memory_past_store, "oldest_version", oldest_version)
    monkeypatch.setattr(memory_past_store, "change_counts", change_counts)
    monkeypatch.setattr(ledger_reads, "unfinished_reaching", fence)
    monkeypatch.setattr(memory_past, "shared_at_each", shared)
    monkeypatch.setattr(coverage_op, "reach", reach)
    monkeypatch.setattr(skills, "first_acts", first_acts)
    monkeypatch.setattr(namespace_guides, "first_written", first_written)
    monkeypatch.setattr(document_past_store, "retained_from", retained_from)
    monkeypatch.setattr(past_reads, "fenced", not_fenced)
    monkeypatch.setattr(coverage_op, "utc_now", lambda: NOW)
    return state


async def _history_coverage() -> Any:
    out = await coverage_op.handle_namespace_history_coverage(
        NamespaceHistoryCoverageInput(org=ORG, namespace=NS, since=NOW - timedelta(days=2))
    )
    return out.changes, [k.retained_from for k in out.coverage.kinds or ()]


@pytest.mark.parametrize("readable", [True, False], ids=["readable", "gate unverified"])
async def test_a_hidden_version_moves_no_figure_of_the_history_coverage(
    coverage: dict[str, Any], readable: bool
) -> None:
    """Fails when `namespace.history_coverage` keeps the figures of its reads under the
    label condition, whose rows and bytes grow with a version the caller's labels hide:
    the ledger row and `Server-Timing` told a namespace that holds one from one that holds
    none. Held back at the op's start, whatever the caller's gate check answers."""
    coverage["readable"] = readable
    none = await _figures(_history_coverage)
    coverage["hidden"] = 1
    one = await _figures(_history_coverage)
    assert one == none
    assert none[1:] == ("app;dur=5", {}, True)


async def test_the_history_coverage_of_an_org_with_no_labelled_row_keeps_its_figures(
    coverage: dict[str, Any], world: dict[str, Any]
) -> None:
    """Fails when the plain filter, in an org that holds no labelled row, loses the
    coverage's figures: no version there is hidden from any reader."""
    world["scope"], world["possible"] = PLAIN, False
    _, timing, ledger, held = await _figures(_history_coverage)
    assert held is False
    assert timing.startswith("app;dur=5, ch;") and ledger["out_ch_statements"] != "0"
