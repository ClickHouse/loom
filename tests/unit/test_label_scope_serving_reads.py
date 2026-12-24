"""Conversation, record, brief, skill, report, working-memory and export reads take their
namespace condition from `label_scope`.

Under a request whose scope leaves out rows of the namespace (a removal entry lapsed and
the reader does not hold it), a serving read tests `reach_removed` where versions are
resolved (a FINAL WHERE, the outer level of a newest-version read, each row of an
append-only table) and names the namespaces alone before that. A read that fetches rows
and filters them in Python applies `admits`. A write's read keeps every row.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.identity.domain.skill_state import NEVER_DECIDE, VOIDING
from server.identity.store import skills
from server.knowledge.app import report_refs
from server.knowledge.store import conversations
from server.knowledge.store import reports as reports_store
from server.memory.api.models_records import MemoryRecordQueryInput
from server.memory.api.models_working_memory import WorkingMemoryGetInput
from server.memory.app import kind_records, snapshot_rows, working_memory
from server.memory.store import (
    pg_memory,
    pg_records,
    record_query,
    session_briefs,
    upstream_reads,
)
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.session_reach_fakes import everyone

pytestmark = pytest.mark.asyncio

ORG, NS = "acme", "team"
ENTRY = "finance#0:default_label"
HIDING = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)})
TESTS = "NOT hasAny(reach_removed, {ls_u0:Array(String)})"
NAMES = "namespace IN {lk_n:Array(String)}"


@pytest.fixture
def hiding(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, tuple[str, ...]]]]:
    """A loader whose scope of the namespace leaves out the rows carrying `ENTRY`; the
    (org, targets) of every call it answers."""
    asked: list[tuple[str, tuple[str, ...]]] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append((org, tuple(targets or ())))
        return replace(HIDING, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    yield asked


async def test_a_thread_read_tests_the_removals_on_each_turn(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a conversation read keeps a namespace term of its own or leaves the
    removals untested: each turn is a row of its own, so the condition applies to it."""
    ch = RecordingCH(strict=False)
    await conversations.list_thread(ORG, NS, None, "t", reach=everyone(NS), ch=ch)
    (statement,) = ch.calls
    assert TESTS in statement.sql and "{ns:String}" not in statement.sql
    assert statement.params["ls_u0"] == [ENTRY] and hiding == [(ORG, (NS,))]


async def test_a_record_query_tests_the_removals_on_the_record_it_serves() -> None:
    """Fails when the record query names the namespace itself, or when its form at a past
    bound tests a removal before each record's row at the bound is chosen."""
    params_input = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name="s")
    sql, params = record_query._build_record_query(params_input, HIDING)
    assert "NOT hasAny(r.reach_removed, {ls_u0:Array(String)})" in sql
    assert "{ns:String}" not in sql and params["ls_u0"] == [ENTRY]
    at, at_params = record_query._build_record_query_at(params_input, 1, None, HIDING)
    source, served = at.split("HAVING first_version <= {k:UInt64}", 1)
    assert NAMES in source and "hasAny" not in source
    assert TESTS in served.split(")", 1)[1] and at_params["lk_n"] == [NS]
    world = datetime(2026, 1, 5, tzinfo=UTC)
    applied, _ = record_query._build_record_query_at(params_input, 1, world, HIDING)
    chosen, judged = applied.split("LIMIT 1 BY", 1)
    assert NAMES in chosen and "hasAny" not in chosen and TESTS in judged


_R1, _R2 = "00000000-0000-0000-0000-0000000000a1", "00000000-0000-0000-0000-0000000000a2"


def _record_version(
    rid: str, version: int, status: str, created: str, *, ends: str = "NULL", hidden: bool = False
) -> str:
    removed = [ENTRY] if hidden else []
    return (
        f"('{rid}', '{ORG}', '{NS}', '{rid}', 's', 'plan', '{status}', '{created}', {ends},"
        f" {version}, {removed})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_record_query_at_a_world_time_judges_the_record_that_applied() -> None:
    """One writer's record r1, ending in the future, then r2 under its key, which the scope
    hides. At a world time inside both, r2 applied: it answers a reader who holds the
    removal, and nothing answers one who does not. Fails when the condition drops r2 before
    the record that applied is chosen, which serves r1 in its place."""
    columns = (
        "record_id, org, namespace, schema_id, schema_name, memory_key, status, created_at,"
        " valid_to, version, reach_removed"
    )
    versions = [
        _record_version(_R1, 1, "active", "2026-01-01 00:00:00", ends="'2026-01-10 00:00:00'"),
        _record_version(_R2, 2, "active", "2026-01-01 01:00:00", hidden=True),
        # The close of r1 keeps the end it stated.
        _record_version(_R1, 3, "superseded", "2026-01-01 00:00:00", ends="'2026-01-10 00:00:00'"),
    ]
    ch = LocalCH(
        ddl("memory_record_versions"),
        f"INSERT INTO loom.memory_record_versions ({columns}) VALUES " + ", ".join(versions),
    )
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name="s")
    world = datetime(2026, 1, 5, tzinfo=UTC)
    for label, served in ((HIDING, []), (LabelScope(targets=(NS,)), [_R2])):
        sql, params = record_query._build_record_query_at(query, 3, world, label)
        assert [r["rid"] for r in await ch.query_all(sql, params)] == served


async def test_a_brief_listing_takes_each_briefs_newest_version_then_the_condition(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when the listing tests a removal before each brief's newest version is
    chosen: an older version that lacks it would answer for the brief."""
    ch = RecordingCH().on("/* session_brief_list:1 */", [])
    filters = session_briefs.ListFilters(owner_prefix="")
    rows = await session_briefs.listing(
        ch, ORG, NS, filters=filters, limit=5, scope=WHOLE_NAMESPACE
    )
    assert rows == []
    (statement,) = ch.calls
    inner, outer = statement.sql.split(") AS h", 1)
    assert NAMES in inner and "hasAny" not in inner
    assert "LIMIT 1 BY namespace, brief_key" in inner
    assert "NOT hasAny(h.reach_removed, {ls_u0:Array(String)})" in outer


async def test_a_brief_save_reads_the_newest_version_whatever_the_reader_sees(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    ch = RecordingCH(strict=False)
    await session_briefs.current(ch, ORG, NS, "work/x", scope=WHOLE_NAMESPACE)
    await session_briefs.held_current(ch, ORG, NS, "work/x")
    served, held = ch.calls
    assert TESTS in served.sql
    # The save carries the label columns it reads, and tests none of them.
    assert "namespace = {ns:String}" in held.sql and "hasAny" not in held.sql
    assert hiding == [(ORG, (NS,))]


def _act(name: str, seq: int, act: str, revision: int, *, hidden: bool = False) -> dict[str, Any]:
    return {
        "namespace": NS,
        "name": name,
        "seq": seq,
        "act": act,
        "revision": revision,
        "content_sha256": f"h{revision}",
        "reach_removed": [ENTRY] if hidden else [],
        "label_set_id": 0,
    }


async def test_a_skill_an_act_of_which_is_hidden_reads_as_missing(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a folded skill read tests the removals in its statement, or folds the
    acts left after a hidden one: a hidden `delete` would bring back the revision it
    voided, and a hidden newest `publish` the revision it replaced."""
    acts = [
        *(_act("voided", 1, "save", 1), _act("voided", 2, "publish", 1)),
        _act("voided", 3, "delete", 1, hidden=True),
        *(_act("replaced", 1, "save", 1), _act("replaced", 2, "publish", 1)),
        *(_act("replaced", 3, "save", 2), _act("replaced", 4, "publish", 2, hidden=True)),
        *(_act("plain", 1, "save", 1), _act("plain", 2, "publish", 1)),
    ]
    ch = RecordingCH().on("FROM loom.skills", acts)
    listed = await skills.namespace_acts(ORG, [NS], ch=ch)
    assert {r["name"] for r in listed} == {"plain"}
    (statement,) = ch.calls
    assert NAMES in statement.sql and "hasAny" not in statement.sql
    one = RecordingCH().on("FROM loom.skills", [r for r in acts if r["name"] == "replaced"])
    assert await skills.skill_acts(ORG, NS, "replaced", ch=one) == []
    assert hiding == [(ORG, (NS,)), (ORG, (NS,))]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_last_acts_leave_out_a_skill_an_older_act_of_which_is_hidden(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when the read of each skill's last acts, which the session listing folds,
    answers a skill whose hidden act is below the acts it answers: the reads that fold
    every act (`skill.list`, `skill.get`) answer that skill as missing."""
    acts = [("older", 1, "save", True), ("older", 2, "publish", False)]
    acts += [("plain", 1, "save", False), ("plain", 2, "publish", False)]
    values = ", ".join(
        f"('{ORG}', '{NS}', '{name}', {seq}, '{act}', 1, {[ENTRY] if hidden else []})"
        for name, seq, act, hidden in acts
    )
    ch = LocalCH(
        ddl("skills"),
        "INSERT INTO loom.skills (org, namespace, name, seq, act, revision, reach_removed) "
        f"VALUES {values}",
    )
    last = await skills.last_acts_but(ORG, [NS], NEVER_DECIDE, every=VOIDING, ch=ch)
    assert [(r["name"], r["seq"]) for r in last] == [("plain", 2)]
    assert {r["name"] for r in await skills.namespace_acts(ORG, [NS], ch=ch)} == {"plain"}


async def test_the_last_acts_test_no_label_column_for_a_scope_that_hides_nothing() -> None:
    ch = RecordingCH(strict=False)
    await skills.last_acts_but(ORG, [NS], NEVER_DECIDE, every=VOIDING, ch=ch)
    (statement,) = ch.calls
    assert "reach_removed" not in statement.sql and NAMES in statement.sql


async def test_a_skill_save_reads_every_act(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a save numbers its act from the acts the caller may see: a hidden act
    would take the same number."""
    ch = RecordingCH(strict=False)
    await skills.held_namespace_acts(ORG, NS, ch=ch)
    await skills.held_skill_acts(ORG, NS, "deploy", ch=ch)
    for statement in ch.calls:
        assert "namespace = {ns:String}" in statement.sql
        assert "reach_removed" not in statement.sql
    assert hiding == []


async def test_a_postgres_record_head_whose_writer_row_is_hidden_is_left_out(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Postgres record head holds no label column: the reads that serve heads leave out a
    head whose writer's memory head at its key carries a removal the scope leaves out, as
    the ClickHouse reads leave out the record. Fails when one of them serves the head
    untested, or when a scope that hides nothing adds the test."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)

    async def reads() -> None:
        await pg_records.kind_heads(ORG, NS, "decision", ["k"], tag="decision:proposed")
        await pg_records.writer_records(ORG, NS, "requirement", [("k", "a", "-", "-")])
        await pg_records.heads_of_pairs(ORG, NS, "decision", [("k", _R1)])

    await reads()
    for sql, args in sent:
        assert "AND NOT EXISTS (SELECT 1 FROM loom.memory_current m" in sql
        assert "(m.row->'reach_removed') ?|" in sql and [ENTRY] in args
    monkeypatch.setattr(label_scope, "_loader", None)
    sent.clear()
    await reads()
    assert len(sent) == 3
    assert not any("NOT EXISTS" in sql or "reach_removed" in sql for sql, _ in sent)


async def test_the_postgres_heads_the_upstream_ladder_is_checked_against_judge_each_head(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The heads are read by the names alone, with their label fields. Fails when a head the
    scope hides is dropped rather than named as hidden, which lets an older version of its
    identity the history holds stand for the key, or when the read keeps a namespace term
    of its own."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return [
            {"namespace": NS, "agent": agent, "user_id": "-", "session_id": "-"}
            | {"memory_key": "k", "memory_id": agent, "version": 2, "reach_removed": removed}
            for agent, removed in (("hidden", [ENTRY]), ("shown", None))
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    heads, hidden = await upstream_reads.pg_head_versions(ORG, NS, ["k"], scope=WHOLE_NAMESPACE)
    assert heads == {("shown", "-", "-", "k"): ("shown", 2)}
    assert hidden == {("hidden", "-", "-", "k")}
    ((sql, args),) = sent
    assert "namespace = ANY($3::text[])" in sql and args[2] == [NS]
    assert "reach_removed" in sql and "?|" not in sql and hiding == [(ORG, (NS,))]


async def test_a_record_whose_writer_row_is_hidden_reads_as_headless(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decision reads serve a record's writer's row beside it. Fails when a row the
    scope hides is served, or when a record write no longer reads it."""

    async def rows(idents: list[Any]) -> dict[Any, Any]:
        return {
            i: SimpleNamespace(namespace=NS, memory_key=i[5], reach_removed=removed)
            for i, removed in zip(idents, ([ENTRY], []), strict=True)
        }

    monkeypatch.setattr(kind_records, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(kind_records, "memory_rows_by_identity_keys", rows)
    recs = {key: {"_identity": ("a", "-", "-")} for key in ("hidden", "shown")}
    assert list(await kind_records.writer_heads(ORG, NS, recs)) == ["shown"]
    assert list(await kind_records.held_writer_heads(ORG, NS, recs)) == ["hidden", "shown"]


async def test_a_report_get_answers_a_hidden_report_as_missing(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a get serves a report the scope leaves out, or when the read the writes
    share leaves it out too."""
    stored = {"namespace": NS, "report_id": "r1", "reach_removed": [ENTRY], "label_set_id": 0}

    async def latest(org: str, namespace: str, report_id: str, **_: Any) -> dict[str, Any]:
        return dict(stored)

    monkeypatch.setattr(reports_store, "latest", latest)
    assert await report_refs.served_report(ORG, NS, "r1") is None
    stored["reach_removed"] = []
    assert (await report_refs.served_report(ORG, NS, "r1") or {})["report_id"] == "r1"


async def test_a_postgres_block_the_scope_hides_reads_as_missing(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a Postgres working-memory read serves a block the scope leaves out, or
    reads it without its label columns."""
    at = datetime(2026, 1, 2, 3, 4, 5)
    block = {
        "block_key": "notes",
        "content": "hello",
        "char_limit": 100,
        "version": 1,
        "created_at": at,
        "updated_at": at,
        "namespace": NS,
        "label_set_id": 0,
        "reach_removed": [ENTRY],
    }
    sent: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(sql)
        return [dict(block)]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    read = WorkingMemoryGetInput(
        org=ORG, namespace=NS, agent="a", user_id="u", session_id="s", block_key="notes"
    )
    assert not (await working_memory.handle_working_memory_get(read)).found
    assert "reach_removed" in sent[0] and "label_set_id" in sent[0]
    block["reach_removed"] = []
    got = await working_memory.handle_working_memory_get(read)
    assert got.found and got.content == "hello"


async def test_a_snapshot_exports_only_the_heads_the_scope_admits(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = [
        [
            {"namespace": NS, "created_at": datetime(2026, 1, 1), "k": 1, "reach_removed": []},
            {"namespace": NS, "created_at": datetime(2026, 1, 2), "k": 2, "reach_removed": [ENTRY]},
        ],
        [],
    ]

    async def page(org: str, namespace: str, *, after: Any = None) -> list[dict[str, Any]]:
        return pages[0 if after is None else 1]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_heads_in", page)
    monkeypatch.setattr(snapshot_rows, "identity_key", lambda row: row["k"])
    rows = await snapshot_rows.read_namespace(None, org=ORG, namespace=NS)
    assert [r["k"] for r in rows] == [1]
