"""Run on clickhouse-local: each section read of `erasure.export` walked a page at a time
past its last key (`Key.after`), one row past the page `WITH TIES` and cut by `page_cut`,
holds every row once, in its key's order, a tie group on one page."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.erasure.store import exports
from server.erasure.store.exports import Key, page_cut
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "acme"
Read = Callable[[Sequence[Any] | None, int], Awaitable[list[Any]]]


def _walk(read: Read, key: Key, limit: int) -> list[list[Any]]:
    """Every page of a read: each asks `limit + 1` rows past the last key served."""
    pages: list[list[Any]] = []
    after: Sequence[Any] | None = None
    while len(pages) < 20:
        rows = asyncio.run(read(after, limit + 1))
        kept, after = page_cut(rows, limit, key)
        pages.append(kept)
        if after is None:
            return pages
    raise AssertionError("the walk did not end")


@pytest.mark.parametrize("limit", [1, 2, 5])
def test_memory_pages_through_the_users_rows_in_key_order(limit: int) -> None:
    rows = [
        ("ops", "a", "k1", "1", 1),
        ("eng", "b", "k2", "2", 1),
        ("eng", "a", "k3", "3", 1),
        ("eng", "a", "k1", "4", 1),
        ("eng", "a", "k1", "5", 2),  # a later version of the row before: FINAL keeps one
        ("ops", "a", "k0", "6", 1),
    ]
    values = ", ".join(
        f"('{ORG}', '{ns}', '{agent}', 'u1', '-', '{key}', generateUUIDv4(), '\"{v}\"', {version})"
        for ns, agent, key, v, version in rows
    )
    ch = LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, value, version) VALUES {values}",
    )

    async def read(after: Sequence[Any] | None, n: int) -> list[Any]:
        return await exports.export_memory(
            ORG, "user_id", "u1", include_tombstoned=True, limit=n, after=after, ch=ch
        )

    pages = _walk(read, exports.MEMORY_KEY, limit)
    served = [(r["namespace"], r["agent"], r["memory_key"], r["value"]) for p in pages for r in p]
    assert served == [
        ("eng", "a", "k1", '"5"'),
        ("eng", "a", "k3", '"3"'),
        ("eng", "b", "k2", '"2"'),
        ("ops", "a", "k0", '"6"'),
        ("ops", "a", "k1", '"1"'),
    ]
    assert all(len(p) <= limit for p in pages)


@pytest.mark.parametrize("limit", [1, 2, 5])
def test_memory_records_page_through_the_users_rows_in_key_order(limit: int) -> None:
    rows = [
        ("ops", "decision", "d1", "00000000-0000-0000-0000-000000000005", '{"owner":"Ada"}', 1),
        ("eng", "contact", "c1", "00000000-0000-0000-0000-000000000002", '{"phone":"old"}', 1),
        ("eng", "contact", "c1", "00000000-0000-0000-0000-000000000002", '{"phone":"new"}', 2),
        ("eng", "contact", "", "00000000-0000-0000-0000-000000000001", '{"phone":"anon"}', 1),
        ("eng", "decision", "d0", "00000000-0000-0000-0000-000000000003", '{"category":"bill"}', 1),
    ]
    values = ", ".join(
        f"('{rid}', '{ORG}', '{ns}', '00000000-0000-0000-0000-000000000099', '{schema}',"
        f" '{key}', 'desk', 'u1', '-', '{payload}', {version})"
        for ns, schema, key, rid, payload, version in rows
    )
    ch = LocalCH(
        ddl("memory_records"),
        "INSERT INTO loom.memory_records (record_id, org, namespace, schema_id, schema_name,"
        f" memory_key, identity_agent, user_id, session_id, record_json, version) VALUES {values}",
    )

    async def read(after: Sequence[Any] | None, n: int) -> list[Any]:
        return await exports.export_memory_records(
            ORG, "user_id", "u1", include_tombstoned=True, limit=n, after=after, ch=ch
        )

    pages = _walk(read, exports.RECORD_KEY, limit)
    served = [
        (r["namespace"], r["schema_name"], r["memory_key"], r["record_json"])
        for p in pages
        for r in p
    ]
    assert served == [
        ("eng", "contact", "", '{"phone":"anon"}'),
        ("eng", "contact", "c1", '{"phone":"new"}'),
        ("eng", "decision", "d0", '{"category":"bill"}'),
        ("ops", "decision", "d1", '{"owner":"Ada"}'),
    ]
    assert all(len(p) <= limit for p in pages)


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_knowledge_pages_in_the_tables_key_order_a_chunks_versions_on_one_page(
    limit: int,
) -> None:
    """The walk reads in the table's own order, the model before the address, so a page
    starts at its position in the primary index. A chunk ingested twice under one model is
    two rows of one key: they share a page, even a page of one."""
    chunks = [
        ("doc-a", 0, "m1", "v1"),
        ("doc-a", 0, "m1", "v2"),
        ("doc-a", 1, "m1", "v1"),
        ("doc-a", 0, "m2", "v1"),
        ("doc-b", 0, "m1", "v1"),
    ]
    values = ", ".join(
        f"('{ORG}', 'eng', '{uri}', {idx}, 'text {uri} {idx} {v}', '{model}')"
        for uri, idx, model, v in chunks
    )
    # The production table less its vector codec, which refuses the empty vector these
    # rows carry.
    ch = LocalCH(
        re.sub(r" CODEC\(Quantized\([^)]*\)\)", "", ddl("chunks")),
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content,"
        f" embedding_model) VALUES {values}",
    )

    async def read(after: Sequence[Any] | None, n: int) -> list[Any]:
        return await exports.export_knowledge(ORG, "namespace", "eng", limit=n, after=after, ch=ch)

    pages = _walk(read, exports.KNOWLEDGE_KEY, limit)
    served = [r for p in pages for r in p]
    assert [(r["embedding_model"], r["source_uri"], r["chunk_idx"]) for r in served] == [
        ("m1", "doc-a", 0),
        ("m1", "doc-a", 0),
        ("m1", "doc-a", 1),
        ("m1", "doc-b", 0),
        ("m2", "doc-a", 0),
    ]
    assert sorted(r["content"] for r in served) == sorted(
        f"text {uri} {idx} {v}" for uri, idx, _model, v in chunks
    )
    for page in pages:
        keys = [(r["embedding_model"], r["source_uri"], r["chunk_idx"]) for r in page]
        assert keys.count(("m1", "doc-a", 0)) in (0, 2)


@pytest.mark.parametrize("limit", [1, 2])
def test_threads_page_through_their_latest_versions(limit: int) -> None:
    values = ", ".join(
        f"('{ORG}', 'eng', 'bot', '{tid}', '{title}', 'u1', '2026-01-01', '{updated}', NULL)"
        for tid, title, updated in [
            ("t2", "old", "2026-01-01"),
            ("t2", "new", "2026-01-02"),
            ("t1", "one", "2026-01-01"),
            ("t3", "three", "2026-01-01"),
        ]
    )
    ch = LocalCH(
        ddl("conversation_threads"),
        "INSERT INTO loom.conversation_threads (org, namespace, agent, thread_id, title,"
        f" user_id, created_at, updated_at, tombstoned_at) VALUES {values}",
    )

    async def read(after: Sequence[Any] | None, n: int) -> list[Any]:
        return await exports.export_conversation_threads(
            ORG, "user_id", "u1", include_tombstoned=True, limit=n, after=after, ch=ch
        )

    pages = _walk(read, exports.THREAD_KEY, limit)
    served = [(r["thread_id"], r["title"]) for p in pages for r in p]
    assert served == [("t1", "one"), ("t2", "new"), ("t3", "three")]


_AUDIT = [
    ("eng", "memory.set", "2026-01-01 00:00:03", "r3", "d"),
    ("eng", "memory.set", "2026-01-01 00:00:02", "r2", "b"),
    ("eng", "memory.set", "2026-01-01 00:00:02", "r2", "c"),
    ("eng", "erasure.exported", "2026-01-01 00:00:04", "r4", "e"),
    ("eng", "memory.set", "2026-01-01 00:00:01", "r1", "a"),
    ("ops", "memory.set", "2026-01-01 00:00:00", "r0", "f"),
    ("eng", "memory.set", "2026-03-01 00:00:00", "r9", "later"),
]


def _audit_ch(rows: Sequence[tuple[str, str, str, str, str]]) -> LocalCH:
    values = ", ".join(
        f"('{ts}', '{ORG}', '{ns}', '{event}', '{{\"k\":\"{tag}\"}}', '{rid}')"
        for ns, event, ts, rid, tag in rows
    )
    return LocalCH(
        ddl("audit_log"),
        "INSERT INTO loom.audit_log (ts, org, namespace, event_type, subject, request_id)"
        f" VALUES {values}",
    )


def _timed(rows: list[Any]) -> list[Any]:
    return [{**r, "ts": datetime.fromisoformat(str(r["ts"]))} for r in rows]


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_the_audit_log_pages_in_its_tables_order_a_requests_rows_together(limit: int) -> None:
    """Rows by namespace, event type and time, as the table sorts them after `org`; two
    rows one request wrote at one instant tie, and a row after `as_of` is in no page."""
    ch = _audit_ch(_AUDIT)

    async def read(after: Sequence[Any] | None, n: int) -> list[Any]:
        got = await exports.export_audit_namespaces(
            ORG, ["eng", "ops"], limit=n, after=after, as_of=datetime(2026, 2, 1), ch=ch
        )
        return _timed(got)

    pages = _walk(read, exports.AUDIT_KEY, limit)
    served = [r["subject"] for p in pages for r in p]
    assert served[0] == '{"k":"e"}' and sorted(served[2:4]) == ['{"k":"b"}', '{"k":"c"}']
    assert [served[1], *served[4:]] == ['{"k":"a"}', '{"k":"d"}', '{"k":"f"}']
    for page in pages:
        tied = [r for r in page if r["request_id"] == "r2"]
        assert len(tied) in (0, 2)


def test_a_subject_read_holds_each_row_whose_stored_subject_holds_the_needle() -> None:
    """A user's audit rows match the id as a substring of the stored subject, so a row
    naming an id that holds another matches both reads. The export decides which read
    serves it, on the subject as its caller is answered it (`handlers._audit_page`)."""
    ch = _audit_ch(
        [
            ("eng", "memory.set", "2026-01-01 00:00:01", "r1", "ana"),
            ("eng", "memory.set", "2026-01-01 00:00:02", "r2", "ana.ruiz"),
            ("eng", "memory.set", "2026-01-01 00:00:03", "r3", "bo"),
        ]
    )

    async def read(needle: str) -> list[str]:
        got = await exports.export_audit_by_subject_substring(ORG, needle, limit=10, ch=ch)
        return sorted(r["request_id"] for r in got)

    assert asyncio.run(read("ana")) == ["r1", "r2"]
    assert asyncio.run(read("ana.ruiz")) == ["r2"]
    assert asyncio.run(read("bo")) == ["r3"]


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_the_ledger_pages_in_its_tables_order(limit: int) -> None:
    """The ledger reads both event tables in their order after `org` (namespace, agent,
    time), the private table's rows among the others, each row once."""
    events = [
        ("agent_events", "eng", "b", "2026-01-01 00:00:01", "r1"),
        ("agent_events", "eng", "a", "2026-01-01 00:00:03", "r3"),
        ("agent_events_private", "eng", "a", "2026-01-01 00:00:02", "r2"),
        ("agent_events", "eng", "a", "2026-01-01 00:00:02", "r4"),
        ("agent_events", "ops", "a", "2026-01-01 00:00:00", "r0"),
        ("agent_events", "eng", "a", "2026-03-01 00:00:00", "r9"),
    ]
    inserts = [
        f"INSERT INTO loom.{table} (ts, org, namespace, agent, user_id, session_id, operation,"
        f" request_id) VALUES ('{ts}', '{ORG}', '{ns}', '{agent}', 'u1', '-', 'memory.set',"
        f" '{rid}')"
        for table, ns, agent, ts, rid in events
    ]
    ch = LocalCH(ddl("agent_events"), ddl("agent_events_private"), *inserts)

    async def read(after: Sequence[Any] | None, n: int) -> list[Any]:
        got = await exports.export_agent_events(
            ORG, "user_id", "u1", limit=n, after=after, as_of=datetime(2026, 2, 1), ch=ch
        )
        return _timed(got)

    pages = _walk(read, exports.LEDGER_KEY, limit)
    assert [r["request_id"] for p in pages for r in p] == ["r2", "r4", "r3", "r1", "r0"]
    assert all(len(p) <= limit for p in pages)
