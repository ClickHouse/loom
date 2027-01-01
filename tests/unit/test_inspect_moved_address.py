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
`Server-Timing` would tell the two worlds apart unless the request holds its store
figures back, which an org that may hold labelled rows does."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import naming, request_work
from server.knowledge.app import inspect as ki
from server.knowledge.store import inspect as store
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH
from tests.unit.test_knowledge_inspect import Stubs, _inp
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


async def _report(**fields: Any) -> tuple[dict[str, Any], str]:
    """The report and its `Server-Timing`, inside an HTTP request with its own work."""
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        out = await ki.handle_knowledge_inspect(_inp(**fields))
        return out.model_dump(exclude={"computed_at"}), server_timing_header(0, narrowed=False)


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
    too when the report reads other statements, or carries other `Server-Timing` figures,
    than the same report where the address never held a document. So it does under the
    Postgres authority while the moved row waits on its publication to ClickHouse after
    the tombstone landed (`_moved_row_owed`), where the shadow's owed heads are read and
    judged once, as private work. A reader of the set is reported the moved document, its
    chunks and the write that replaced the job."""
    _reads(monkeypatch, 8)
    fields = {"source_uri": URI} if one else {}
    reports = []
    for moved in (False, True):
        stubs.calls.clear()
        owed = None if published or not moved else _moved_row_owed(monkeypatch)
        _on_local(monkeypatch, stubs, moved, published=published)
        out, timing = await _report(**fields)
        # Each read the report sent, by how many times: its arguments hold the run's objects.
        reports.append((out, timing, {name: len(sent) for name, sent in stubs.calls.items()}))
        assert owed is None or owed == [naming.shadow_of("ns")]
    assert reports[0] == reports[1]
    _, timing, calls = reports[0]
    assert timing == "app;dur=0"
    assert ("one_document" in calls) is one
    assert one or set(_LOCAL) - {"one_document"} <= set(calls)
    if not published:
        return
    _reads(monkeypatch, 7)
    stubs.calls.clear()
    _on_local(monkeypatch, stubs, True)
    seen, _ = await _report(**fields)
    if one:
        assert [(d["source_uri"], d["deleted_at"]) for d in seen["listed"]] == [(URI, None)]
    else:
        assert (seen["documents"]["live"], seen["documents"]["deleted"]) == (2, 1)
        assert [(m["model"], m["live"]) for m in seen["chunks"]["by_model"]] == [("embed-a", 2)]
        assert seen["ingestions"]["without_document"] == 0
