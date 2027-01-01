"""knowledge.inspect, for a caller who does not read the set a labelled write moved a
document into the derived shadow under, reports what it reports of a namespace whose
address never held a document: the report of that one document lists nothing; the
namespace's document counts and retired versions count neither the tombstone the write
left under the namespace nor the chunks that tombstone retired; its live chunks leave out
those left below the tombstone; and its ingestion figures take the address's failed job
for one of a source with no document that no write replaced. The reads of the document
rows, the chunks and the jobs run on clickhouse-local against the real tables; every other
read is the inspect harness's stub (`test_knowledge_inspect.Stubs`). Each report
runs inside an HTTP request whose statements each note a summary of every row the world
stores, as a scan of the namespace reads the rows its condition leaves out too, so its
`Server-Timing` and its ledger row would tell the two worlds apart unless the request
holds its store figures back, which an org that may hold labelled rows does. The
statements a request counts are compared apart from that: private work must count none
of those that judge the shadow's owed heads."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import naming, pg, request_work
from server.knowledge.app import inspect as ki
from server.knowledge.store import documents as documents_store
from server.knowledge.store import inspect as store
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH
from tests.unit.test_knowledge_inspect import Stubs, _Authority, _inp
from tests.unit.test_knowledge_inspect_sql import _MOVED, _moved_row_owed, _moved_world, _reads

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# The reads that run on clickhouse-local, as written, before the harness stubs them. A
# one-document report sends only the first.
_LOCAL = {
    name: getattr(store, name)
    for name in (
        "one_document",
        "document_groups",
        "retired_versions",
        "chunk_models",
        "ingestion_health",
        "sources_without_document",
        "source_jobs",
    )
}
URI = f"docs/a.md#{_MOVED}"


class _Scanned(LocalCH):
    """`LocalCH` whose every statement notes, in the request's work, a summary of every row
    the world stores."""

    def _note(self) -> None:
        stored = sum(1 for sql in self.setup if sql.startswith("INSERT"))
        request_work.note_ch_summary(
            {"read_rows": stored, "read_bytes": 100 * stored, "elapsed_ns": 1000}
        )

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self._note()
        return await super().query_all(sql, params, **kw)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self._note()
        return await super().query_one(sql, params, **kw)


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch) -> Stubs:
    return Stubs(monkeypatch)


def _on_local(
    monkeypatch: pytest.MonkeyPatch, stubs: Stubs, moved: bool, *, published: bool = True
) -> None:
    """The `_LOCAL` reads on clickhouse-local over the world `moved` and `published`
    pick, each call recorded as the harness records its stubs'."""
    ch = _Scanned(*_moved_world(moved, published=published))
    for name, real in _LOCAL.items():

        async def call(*a: Any, _name: str = name, _real: Any = real, **kw: Any) -> Any:
            stubs.calls.setdefault(_name, []).append(a)
            return await _real(*a, ch=ch, **kw)

        monkeypatch.setattr(store, name, call)


async def _report(**fields: Any) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """The report, its `Server-Timing` and what its work counts, inside an HTTP request
    with its own work: its ledger row's columns (`event_args.request_work_columns`) and
    the statements it counted, which the ledger row leaves out once the request holds its
    store figures back."""
    work = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(work):
        out = await ki.handle_knowledge_inspect(_inp(**fields))
        timing = server_timing_header(0, narrowed=False)
    counted = {
        "ledger": request_work_columns(work),
        "ch_statements": work.ch_statements,
        "pg_statements": work.pg_statements,
        "pg_elapsed_ms": work.pg_elapsed_ms,
    }
    return out.model_dump(exclude={"computed_at"}), timing, counted


@pytest.mark.asyncio
@pytest.mark.parametrize("one", [True, False], ids=["one document", "namespace"])
@pytest.mark.parametrize("published", [True, False], ids=["published", "moved row owed"])
async def test_a_report_at_a_moved_address_is_the_report_of_an_empty_one(
    stubs: Stubs, monkeypatch: pytest.MonkeyPatch, one: bool, published: bool
) -> None:
    """Fails when knowledge.inspect, under a label scope that does not read the set a
    labelled write moved a document into the derived shadow under, reports the tombstone
    that write left: the report of that document lists it as deleted, or the namespace's
    document counts count it deleted, its revisions as earlier ones or the chunks it
    retired among the retired versions, the live chunks count those left below it, or the
    ingestion figures take it for a write that replaced the address's failed job. Fails
    too when the report reads other statements, or carries other `Server-Timing` or
    ledger figures, than the same report where the address never held a document. So it
    does under the Postgres authority while the moved row waits on its publication to
    ClickHouse after the tombstone landed (`_moved_row_owed`, the report's other reads of
    the authority answering nothing owed): the shadow's owed heads are read once, for the
    namespace up to the cap and for one document at its address, as in the world where
    nothing is owed, and judged as private work, so the statements the request counts
    match too. A reader of the set is reported the moved document, its chunks and the
    write that replaced the job."""
    _reads(monkeypatch, 8)
    fields = {"source_uri": URI} if one else {}
    reports, reads = [], []
    for moved in (False, True):
        stubs.calls.clear()
        owed = None
        if not published:
            _Authority(monkeypatch)
            owed = _moved_row_owed(monkeypatch, [URI] if moved else [])
        _on_local(monkeypatch, stubs, moved, published=published)
        out, timing, counted = await _report(**fields)
        # Each read the report sent, by how many times: its arguments hold the run's objects.
        reports.append((out, timing, counted, {n: len(sent) for n, sent in stubs.calls.items()}))
        reads.append(None if owed is None else (owed.pages, owed.at))
    assert reports[0] == reports[1]
    shadow = naming.shadow_of("ns")
    if published:
        assert reads == [None, None]
    else:
        page = (shadow, documents_store.MAX_SHADOW_OWED + 1)
        once = ([], [(shadow, (URI,))]) if one else ([page], [])
        assert reads == [once, once]
    _, timing, counted, calls = reports[0]
    assert timing == "app;dur=0"
    assert counted["pg_statements"] == 0
    assert ("one_document" in calls) is one
    assert one or set(_LOCAL) - {"one_document"} <= set(calls)
    if not published:
        return
    _reads(monkeypatch, 7)
    stubs.calls.clear()
    _on_local(monkeypatch, stubs, True)
    seen, _, _ = await _report(**fields)
    if one:
        assert [(d["source_uri"], d["deleted_at"]) for d in seen["listed"]] == [(URI, None)]
    else:
        assert (seen["documents"]["live"], seen["documents"]["deleted"]) == (2, 1)
        assert [(m["model"], m["live"]) for m in seen["chunks"]["by_model"]] == [("embed-a", 2)]
        assert seen["ingestions"]["without_document"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [pg.PostgresUnavailableError, pg.PgPoolBusyError], ids=["unavailable", "busy"]
)
async def test_an_authority_found_down_first_is_not_asked_by_the_sections_that_judge_a_move(
    stubs: Stubs, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    """Under the Postgres authority, the report's first read of it (the namespace's
    unpublished commits) finds it not answering. Fails when a section that judges a moved
    document's tombstone asks the authority again for the derived shadow's owed heads, or
    answers from ClickHouse's rows alone, which count the tombstone of a move whose row
    waits on its publication: each such section is named in `skipped` with the class of
    the first failure, and the outage once."""
    _reads(monkeypatch, 8)
    authority = _Authority(monkeypatch)
    authority.unpublished = error("Postgres did not answer")
    asked = _moved_row_owed(monkeypatch, [URI])
    _on_local(monkeypatch, stubs, True, published=False)
    out, _, _ = await _report()
    assert (asked.pages, asked.at) == ([], [])
    name = error.__name__
    assert {"documents", "documents.retired_versions", "chunks", "ingestions"} <= {
        s.removesuffix(f": {name}") for s in out["skipped"] if s.endswith(f": {name}")
    }
    assert len([s for s in out["skipped"] if s.startswith("documents.projection: ")]) == 1


@pytest.mark.asyncio
async def test_a_shadow_backlog_past_the_cap_names_the_sections_that_judge_a_move_in_skipped(
    stubs: Stubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the derived shadow owes ClickHouse more heads than
    the moved addresses are judged over (`MAX_SHADOW_OWED`). Fails when a section that
    judges a moved document's tombstone answers from a part of them, which could count a
    moved document's tombstone, or reads them again: each such section is named in
    `skipped` with `ShadowOwedTooMany`, a reason of its own, and no head is judged."""
    _reads(monkeypatch, 8)
    _Authority(monkeypatch)
    backlog = [URI, *(f"docs/owed/{n:05d}.md" for n in range(documents_store.MAX_SHADOW_OWED))]
    asked = _moved_row_owed(monkeypatch, backlog)
    _on_local(monkeypatch, stubs, True, published=False)
    out, _, _ = await _report()
    reason = documents_store.ShadowOwedTooMany.__name__
    assert {"documents", "documents.retired_versions", "chunks", "ingestions"} <= {
        s.removesuffix(f": {reason}") for s in out["skipped"] if s.endswith(f": {reason}")
    }
    assert (len(asked.pages), asked.judged) == (1, [])
