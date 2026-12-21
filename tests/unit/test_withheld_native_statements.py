"""The statements a native withhold changes: the term each takes leaves a withheld native
source's documents out by its tags in the documents table, runs as real SQL on
clickhouse-local over a table that holds no tags of its own, and marks its task's
statements as decision statements until the request, or the worker's pass, ends.

A defect these fail on: a term that hides another source's document, a document of the
same source in another namespace, a copy, or a document with no source tag; a held column
that disagrees with the term; a statement under a native term that keeps the query
condition cache, or one with no native term that loses it; a lexical leg that reads the
postings unnarrowed under a native withhold; and a worker pass that inherits the previous
pass's mark.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch
from server.knowledge.app import copy_freshness, lexical_leg, search
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.store import document_marks
from server.knowledge.store import documents as documents_repo
from server.workers import supervisor
from server.workers.registry import WorkerSpec
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.withheld_copies import SOURCE_ID

ORG, NS, OTHER = "acme", "docs", "ops"
T0 = datetime(2026, 3, 1, 9, 0, 0)
COPY = assigned_uri(SOURCE_ID, "doc-1")
TAGGED = Withheld(org=ORG, tagged=frozenset({(NS, "source:wiki")}))
UNREAD = Withheld(org=ORG, unread_native=frozenset({NS}))
COPIES = Withheld(pairs=frozenset({(NS, SOURCE_ID)}))
# (namespace, address, tags) of each stored document.
STORED = [
    (NS, "kb/wiki.md", ["source:wiki", "team:docs"]),
    (NS, "kb/notes.md", ["source:notes"]),
    (NS, "kb/own.md", []),
    (NS, COPY, ["source:wiki"]),
    (OTHER, "kb/wiki.md", ["source:wiki"]),
]

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")


@pytest.fixture
def local(tmp_path: Path) -> KeptCH:
    store = KeptCH(tmp_path, ddl("documents"), ddl("document_open_marks"))
    for n, (namespace, uri, tags) in enumerate(STORED, start=1):
        asyncio.run(
            store.execute(
                "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version)"
                " SELECT {org:String}, {ns:String}, {uri:String}, 'text', {tags:Array(String)}, 1",
                {"org": ORG, "ns": namespace, "uri": uri, "tags": tags},
            )
        )
        at = T0 + timedelta(days=n)
        asyncio.run(
            store.execute(
                "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key,"
                " cause, mark_id, section_path, repo_ids, worst_state, sorts_last,"
                " returned_only, opened_at, oldest_alarm_at, changed_at, tombstoned_at,"
                " version) SELECT {org:String}, {ns:String}, {uri:String}, 's', 'code',"
                " generateUUIDv4(), ['Guide'], ['r1'], 'changed', 0, 0, {at:DateTime64(3)},"
                " {at:DateTime64(3)}, {at:DateTime64(3)}, NULL, 1",
                {"org": ORG, "ns": namespace, "uri": uri, "at": at},
            )
        )
    return store


# The tests that build a native term are async: the term marks the task that builds it,
# and a test's task never outlives it.
@needs_clickhouse
async def test_the_worklist_reads_leave_a_withheld_native_source_out(local: KeptCH) -> None:
    async def oldest(held: Withheld, namespace: str = NS) -> list[str]:
        exclude = held.sql if held else None
        rows = await document_marks.open_oldest(ORG, namespace, 10, exclude=exclude, ch=local)
        return [r["source_uri"] for r in rows]

    assert await oldest(Withheld()) == ["kb/wiki.md", "kb/notes.md", "kb/own.md", COPY]
    assert await oldest(TAGGED) == ["kb/notes.md", "kb/own.md", COPY]
    assert await oldest(UNREAD) == ["kb/own.md", COPY]
    assert await document_marks.open_count(ORG, NS, 10, exclude=TAGGED.sql, ch=local) == 3
    assert await oldest(TAGGED, OTHER) == ["kb/wiki.md"]


@needs_clickhouse
async def test_the_held_column_and_the_tags_read_agree_with_the_term(local: KeptCH) -> None:
    params: dict[str, Any] = {"org": ORG}
    held, _ = TAGGED.held_sql(params)
    rows = await local.query_all(
        f"SELECT namespace, source_uri, {held} AS held FROM loom.documents"
        " WHERE org = {org:String} ORDER BY namespace, source_uri",
        params,
    )
    assert {(r["namespace"], r["source_uri"]) for r in rows if int(r["held"])} == {
        (NS, "kb/wiki.md")
    }
    tags = await documents_repo.tags_of(ORG, NS, ["kb/wiki.md", "kb/gone.md"], ch=local)
    assert {u: sorted(t) for u, t in tags.items()} == {"kb/wiki.md": ["source:wiki", "team:docs"]}


class _Recorder:
    """A client that answers no rows and records each statement with the settings the
    real client would send with it."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.sent.append((sql, ch.statement_settings(sql, settings)))
        return []


async def _worklist(held: Withheld) -> _Recorder:
    """The worklist's two reads in a task of their own, as one request runs them."""
    client = _Recorder()

    async def request() -> None:
        exclude = held.sql if held else None
        await document_marks.open_count(ORG, NS, 10, exclude=exclude, ch=client)
        await document_marks.open_oldest(ORG, NS, 10, exclude=exclude, ch=client)

    await asyncio.create_task(request())
    return client


async def test_a_native_term_sends_its_statements_with_the_condition_cache_off() -> None:
    client = await _worklist(TAGGED)
    assert len(client.sent) == 2
    for sql, sent in client.sent:
        assert "FROM loom.documents WHERE org = {wh_org:String}" in sql
        assert sent.get("use_query_condition_cache") == 0
    assert not ch.decision_reads_var.get()

    for held in (Withheld(), COPIES):
        plain = await _worklist(held)
        assert all("use_query_condition_cache" not in sent for _, sent in plain.sent)
        assert all("loom.documents" not in sql for sql, _ in plain.sent)


def test_the_lexical_leg_counts_a_native_withhold_as_a_narrowing() -> None:
    q = search.HybridSearchQuery(
        org=ORG, namespaces=(NS,), embedding_model="m", query_vec=[0.1], top_k=5
    )
    assert lexical_leg._narrowed(q, TAGGED) and lexical_leg._narrowed(q, UNREAD)
    assert not lexical_leg._narrowed(q, Withheld())


async def test_a_worker_pass_starts_unmarked(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []
    loop = supervisor.WorkerSupervisor()

    async def run() -> None:
        seen.append(ch.decision_reads_var.get())
        TAGGED.sql({})

    async def sleep(seconds: float) -> None:
        if len(seen) >= 2:
            loop._stopping.set()

    async def begin(spec: Any) -> Any:
        return 0.0, supervisor.LoopState()

    monkeypatch.setattr(loop, "_sleep_or_drain", sleep)
    monkeypatch.setattr(supervisor, "_begin_loop", begin)
    monkeypatch.setattr(supervisor, "_publish_partial", lambda *args: None)
    monkeypatch.setattr(supervisor, "_publish_streak", lambda *args: None)
    monkeypatch.setattr(supervisor, "_finish_pass", lambda *args, **kwargs: None)
    await asyncio.wait_for(loop._supervise(WorkerSpec("withhold-probe", 1.0, run)), timeout=2.0)
    assert seen == [False, False]


def test_copy_freshness_names_the_documents_table_only_in_its_store() -> None:
    """The term is built by the documents store, so a statement over any table reads the
    same held addresses."""
    assert "loom.documents" not in Path(copy_freshness.__file__).read_text()
