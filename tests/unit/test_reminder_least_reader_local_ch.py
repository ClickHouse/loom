"""The weekly reminder's counts of rows that carry labels, read as the namespace's reader
who reads least (`label_scope.every_reader_reads`), on clickhouse-local against the real
tables: each counts in a world with a row that carries an entry whose removal lapsed what
it counts in the same world without that row, and sends the same statements, while the
worker's plain filter counts the row. The open marks behind `stale_sections`, the open
reports behind `reports_open` and the agents' document drafts behind
`document_drafts_pending`; the proposals are in
`test_curator_pin_hidden_rows_local_ch.py`."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.core import label_scope
from server.knowledge.store import document_drafts, document_marks
from server.knowledge.store import reports as reports_store
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "ns"
# A removal entry of `ns` whose removal lapsed: a reader the gate no longer admits does
# not hold it, and does not read the rows that carry it.
LAPSED = "r#0:default_label"
READER = {NS: (LAPSED,)}


@pytest.fixture(autouse=True)
def _no_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker's process: no caller, so the plain filter outside the block."""
    monkeypatch.setattr(label_scope, "_loader", None)


def _document(uri: str, entries: tuple[str, ...] = ()) -> str:
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version,"
        f" revision, reach_removed) VALUES ('{ORG}', '{NS}', '{uri}', 'text', [], 7, 2,"
        f" {list(entries)})"
    )


def _mark(n: int, uri: str, alarm_day: int) -> str:
    return (
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, section_path, repo_ids, worst_state, sorts_last, returned_only, opened_at,"
        " oldest_alarm_at, changed_at, version) VALUES"
        f" ('{ORG}', '{NS}', '{uri}', 's', 'code', '00000000-0000-4000-8000-0000000000{n:02d}',"
        " ['Guide', 's'], ['r1'], 'changed', 0, 0, toDateTime64('2026-03-01 09:00:00', 3),"
        f" toDateTime64('2026-03-{alarm_day:02d} 09:00:00', 3),"
        " toDateTime64('2026-03-01 09:00:00', 3), 1)"
    )


def _report(report_id: str, entries: tuple[str, ...] = ()) -> str:
    return (
        "INSERT INTO loom.knowledge_reports (org, namespace, agent, user_id, session_id,"
        " report_id, kind, state, target_kind, target_key, version, created_at, reach_removed)"
        f" VALUES ('{ORG}', '{NS}', 'writer', '-', '-', '{report_id}', 'incorrect', 'open',"
        f" 'memory', 'k-{report_id}', 1, toDateTime64('2026-03-01 09:00:00', 3),"
        f" {list(entries)})"
    )


def _draft(n: int, uri: str) -> str:
    return (
        "INSERT INTO loom.document_drafts (org, namespace, source_uri, draft_id, actor, content,"
        " content_sha256, base_revision, replaces, state, created_at, updated_at, version)"
        f" VALUES ('{ORG}', '{NS}', '{uri}', '00000000-0000-4000-8000-00000000000{n}',"
        f" 'agent:a', 'edit', '', 2, [], 'open', '2026-03-04 05:06:0{n}',"
        " '2026-03-04 05:06:00', 1)"
    )


async def _both_worlds(
    tables: tuple[str, ...],
    shown: tuple[str, ...],
    hidden: tuple[str, ...],
    read: Callable[[RecordedCH], Awaitable[Any]],
) -> tuple[Any, Any, Any]:
    """What `read` answers as the least reader with `hidden` beside `shown` and without
    it, after checking that the two sent the same statements, and what the plain filter
    answers with `hidden`."""
    setup = [ddl(t) for t in tables]
    answers, sent = [], []
    for rows in ((*shown, *hidden), shown):
        ch = RecordedCH(*setup, *rows)
        with label_scope.every_reader_reads(READER):
            answers.append(await read(ch))
        sent.append([(sql, sorted(params.items())) for sql, params, _ in ch.answers])
    assert sent[0] == sent[1]
    plain = await read(RecordedCH(*setup, *shown, *hidden))
    return answers[0], answers[1], plain


async def test_the_stale_sections_count_no_mark_of_a_document_some_reader_does_not_read() -> None:
    """Fails when the open marks are counted under the namespace alone: the marks of a
    document whose removal lapsed then move the count, and the oldest one's days, which
    post a reminder by themselves."""

    async def read(ch: RecordedCH) -> tuple[int, Any]:
        return await document_marks.open_summary(ORG, NS, ch=ch)  # type: ignore[arg-type]

    with_hidden, without, plain = await _both_worlds(
        ("documents", "document_open_marks"),
        (_document("a.md"), _mark(1, "a.md", 9)),
        (_document("d.md", (LAPSED,)), _mark(2, "d.md", 2)),
        read,
    )
    assert with_hidden == without
    assert (with_hidden[0], str(with_hidden[1])[:10]) == (1, "2026-03-09")
    assert (plain[0], str(plain[1])[:10]) == (2, "2026-03-02")


async def test_the_open_reports_count_none_some_reader_does_not_read() -> None:
    """Fails when the open reports are counted under the worker's plain filter: a report
    that carries an entry whose removal lapsed then counts."""

    async def read(ch: RecordedCH) -> int:
        row = await reports_store.open_counts(ORG, NS, ch=ch)  # type: ignore[arg-type]
        return int(row["incorrect"])

    with_hidden, without, plain = await _both_worlds(
        ("knowledge_reports",), (_report("r1"),), (_report("r2", (LAPSED,)),), read
    )
    assert (with_hidden, without, plain) == (1, 1, 2)


@pytest.mark.document_drafts
async def test_the_document_drafts_count_none_at_a_document_some_reader_does_not_read() -> None:
    """Fails when the agents' document drafts are counted under the worker's plain filter:
    a draft at a document whose removal lapsed then counts."""

    async def read(ch: RecordedCH) -> int:
        found = await document_drafts.open_counts(ORG, [NS], ch=ch)  # type: ignore[arg-type]
        return found[NS].total if NS in found else 0

    with_hidden, without, plain = await _both_worlds(
        ("documents", "document_drafts"),
        (_document("a.md"), _draft(1, "a.md")),
        (_document("d.md", (LAPSED,)), _draft(2, "d.md")),
        read,
    )
    assert (with_hidden, without, plain) == (1, 1, 2)
