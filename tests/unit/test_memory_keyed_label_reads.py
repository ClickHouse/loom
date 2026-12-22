"""Keyed, by-id and Postgres memory reads take their namespace condition from `label_scope`.

Under a request whose scope leaves out rows of the namespace (a removal entry lapsed and
the reader does not hold it), a read of one key or one id tests `reach_removed` where
versions are resolved (a FINAL WHERE, an `argMax` HAVING), and names the namespaces
alone where it runs before them (a PREWHERE, a locate without FINAL, a fetch of located
versions). A read that loads heads and filters them in Python applies `admits`; a
Postgres head read binds the condition beside its other terms. A write that goes above a
key's head, or refuses or scrubs by it, reads it whatever its caller may read.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import label_scope, naming, pg
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import conflicts
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.domain.search_types import RowKey
from server.memory.store import Identity, conflict_candidates, dedup, history, pg_memory
from server.memory.store import conflicts as conflicts_repo
from server.memory.store import reads as memory_reads
from server.memory.store.rows import version_over
from server.memory.store.sql import with_label
from tests.unit.ch_fake import RecordingCH
from tests.unit.memory_rows import projection_row

ORG, NS = "acme", "team"
ENTRY = "finance#0:default_label"
HIDING = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)})
TESTS = "NOT hasAny(reach_removed, {ls_u0:Array(String)})"
NAMES = "namespace IN {lk_n:Array(String)}"
MID = "00000000-0000-0000-0000-000000000001"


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


def _identity(agent: str = "bot") -> Identity:
    return Identity(org=ORG, namespace=NS, agent=agent, user_id="-", session_id="-")


def _before_and_after(sql: str) -> tuple[str, str]:
    """A statement's PREWHERE and what follows it."""
    before, after = sql.split("PREWHERE", 1)[1].split("\n        WHERE", 1)
    return before, after


async def test_a_key_read_tests_the_removals_after_the_merge(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when `get_by_key` tests a removal in its PREWHERE, where an older version that
    lacks it would answer for the key, or serves a row the scope leaves out."""
    ch = RecordingCH(strict=False)
    assert await memory_reads.get_by_key(_identity(), "k", scope=WHOLE_NAMESPACE, ch=ch) is None
    (statement,) = ch.calls
    before, after = _before_and_after(statement.sql)
    assert NAMES in before and "reach_removed" not in before
    assert TESTS in after and "{ns:String}" not in statement.sql
    assert statement.params["lk_n"] == [NS] and statement.params["ls_u0"] == [ENTRY]
    assert hiding == [(ORG, (NS,))]


async def test_an_id_read_locates_by_names_and_tests_the_removals_on_the_head(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    ch = RecordingCH().on(
        "SELECT created_at, memory_key", [{"created_at": "2026-01-01 00:00:00", "memory_key": "k"}]
    )
    ch.on("PREWHERE", [])
    got = await memory_reads.get_by_id(MID, scope=WHOLE_NAMESPACE, org=ORG, namespace=NS, ch=ch)
    assert got is None
    locate, head = ch.calls
    assert NAMES in locate.sql and "reach_removed" not in locate.sql
    before, after = _before_and_after(head.sql)
    assert NAMES in before and "reach_removed" not in before and TESTS in after


async def test_a_bulk_key_read_fetches_its_located_versions_by_names_alone(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    row = projection_row(org=ORG, namespace=NS, memory_key="k", agent="bot")
    head = {c: row[c] for c in ("memory_id", "version", "agent", "user_id", "session_id")}
    head |= {"memory_key": "k", "created_at": row["created_at"]}
    ch = RecordingCH().on("FROM loom.memory FINAL", [head]).on("FROM loom.memory\n", [row])
    got = await memory_reads.get_many_by_keys(_identity(), ["k"], scope=WHOLE_NAMESPACE, ch=ch)
    assert [r.memory_key for r in got] == ["k"]
    locate, fetch = ch.calls
    assert TESTS in locate.sql
    assert NAMES in fetch.sql and "reach_removed" not in fetch.sql
    assert fetch.params["lk_n"] == [NS] and "ns" not in fetch.params


async def test_the_newest_version_of_an_id_is_judged_in_the_having(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a status or version read by id tests a removal before `argMax` picks
    the newest version, which brings back a version a hidden head replaced."""
    ch = RecordingCH(strict=False)
    await memory_reads.statuses_by_ids(ORG, NS, [MID], scope=WHOLE_NAMESPACE, ch=ch)
    await memory_reads.versions_by_ids(ORG, NS, [MID], scope=WHOLE_NAMESPACE, ch=ch)
    assert len(ch.calls) == 2
    for statement in ch.calls:
        grouped, having = statement.sql.split("HAVING", 1)
        assert "argMax(reach_removed, version) AS reach_removed" in grouped
        assert TESTS in having and "reach_removed, {" not in grouped
        assert NAMES in grouped.split("PREWHERE", 1)[1]


async def test_heads_read_by_id_leave_out_what_the_scope_hides(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A serving read by id applies `admits` after the heads are resolved; the write
    path's read keeps every head, so a rewrite never skips a row it was asked for."""
    other = "00000000-0000-0000-0000-000000000002"
    heads = {
        MID: SimpleNamespace(namespace=NS, reach_removed=[ENTRY], label_set_id=0),
        other: SimpleNamespace(namespace=NS, reach_removed=[], label_set_id=0),
    }

    async def resolved(*_a: Any, **_k: Any) -> dict[str, Any]:
        return heads

    monkeypatch.setattr(memory_reads, "_clickhouse_heads_by_ids", resolved)
    assert list(await memory_reads.heads_by_ids(ORG, NS, [MID, other])) == [other]
    assert list(await memory_reads.heads_by_ids_for_write(ORG, NS, [MID, other])) == [MID, other]


async def test_the_heads_of_an_id_are_judged_by_their_own_namespace(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    def head(namespace: str, removed: list[str]) -> dict[str, Any]:
        return {
            "namespace": namespace,
            "id": MID,
            "deleted_at": None,
            "head_status": "active",
            "redacted": False,
            "reach_removed": removed,
            "label_set_id": 0,
        }

    ch = RecordingCH().on("argMax(memory_id", [head(NS, [ENTRY]), head("other", [])])
    heads = await memory_reads.live_heads(ORG, [MID], strong=False, ch=ch)
    assert [h.namespace for h in heads] == ["other"]
    assert sorted(hiding) == [(ORG, ("other",)), (ORG, (NS,))]


async def test_both_authorities_resolve_an_id_in_the_same_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the Postgres heads of an id are read in other namespaces than the
    ClickHouse statement names, so an id held in a readable shadow resolves under one
    authority alone."""
    shadow = naming.shadow_of(NS)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={shadow: (5,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = RecordingCH(strict=False)
    await memory_reads.live_heads(ORG, [MID], [NS], strong=False, ch=ch)
    (statement,) = ch.calls
    assert statement.params[label_scope.names_param()] == [NS, shadow]
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        calls.append((sql, args))
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    await memory_reads.live_heads(ORG, [MID], [NS], strong=False)
    ((_sql, args),) = calls
    assert [NS] in args and shadow in args and [5] in args


async def test_a_pooled_row_is_scoped_by_its_target(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a dedupe read of the rows a search pooled scopes a shadow's row by the
    shadow's name, where a read by id scopes it by its target."""
    shadow = naming.shadow_of(NS)
    row = RowKey(shadow, "bot", "-", "-", "k")
    ch = RecordingCH(strict=False)
    await dedup.status_by_rows(ORG, [row], scope=WHOLE_NAMESPACE, ch=ch)
    await dedup.superseded_successors(ORG, [row], scope=WHOLE_NAMESPACE, ch=ch)
    await dedup.canonical_rows_by_ids(ORG, [shadow], [MID], scope=WHOLE_NAMESPACE, ch=ch)
    await dedup.live_ids_in_scope(ORG, [shadow], [MID], scope=WHOLE_NAMESPACE, ch=ch)
    assert hiding == [(ORG, (NS,))] * 4


async def test_a_postgres_read_of_pooled_ids_is_scoped_by_their_target(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fetch(sql: str, *args: Any) -> list[Any]:
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    shadow = naming.shadow_of(NS)
    await pg_memory.keys_by_ids(ORG, [shadow], [MID], scope=WHOLE_NAMESPACE)
    await pg_memory.active_heads_by_ids(ORG, [shadow], [MID], scope=WHOLE_NAMESPACE)
    assert hiding == [(ORG, (NS,))] * 2


async def test_the_postgres_search_reads_of_the_heads_bind_the_condition(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a Postgres read that decides what a search serves (a document's head, a
    chunk's heads and parent, a pooled row's status, the usage rows) reads a head the
    request's scope leaves out; a redaction's read of the chunk heads keeps every head."""
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        calls.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    await pg_memory.duplicate_status(ORG, [RowKey(NS, "bot", "-", "-", "k")], scope=WHOLE_NAMESPACE)
    await pg_memory.live_versions(ORG, [(NS, "bot", "-", "-", "k", "", 1, "")])
    await pg_memory.chunk_heads(ORG, [(NS, "bot", "-", "k")])
    await pg_memory.parent_heads(ORG, NS, [("bot", "-", "-", "k")], ["k"])
    await pg_memory.usage_rows(ORG, [NS], ["k"])
    assert len(calls) == 5
    for sql, args in calls:
        assert "?|" in sql and [ENTRY] in args and [NS] in args, sql
    calls.clear()
    await pg_memory.chunk_heads(ORG, [(NS, "bot", "-", "k")], servable=False)
    ((sql, args),) = calls
    assert "?|" not in sql and [ENTRY] not in args


async def test_a_history_reads_each_version_under_the_condition(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    ch = RecordingCH(strict=False)
    assert await history.list_history(_identity(), "k", scope=WHOLE_NAMESPACE, ch=ch) == []
    (statement,) = ch.calls
    assert statement.sql.count(TESTS) == 2  # memory_versions, and the unmerged rows
    assert "{ns:String}" not in statement.sql


async def test_the_conflict_listing_fetches_values_by_names_alone(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    located = {
        "memory_id": MID,
        "version": 1,
        "conflict_with": [],
        "sensitivity": "normal",
        "memory_key": "k",
    }
    ch = RecordingCH().on("FROM loom.memory FINAL", [located]).on("value\n", [])
    rows = await conflicts_repo.list_conflicted(ORG, NS, scope=WHOLE_NAMESPACE, ch=ch)
    assert [r["memory_id"] for r in rows] == [MID]
    listing, fetch = ch.calls
    assert TESTS in listing.sql
    assert NAMES in fetch.sql and "reach_removed" not in fetch.sql


def test_every_peer_statement_carries_the_condition_where_versions_are_resolved() -> None:
    """Fails when a conflict check's statement keeps a namespace term of its own, or tests
    a removal in a PREWHERE."""
    params: dict[str, Any] = {}
    stage_a = with_label(conflict_candidates._peer_candidates_sql(32), HIDING, params)
    stage_b = with_label(conflict_candidates._PEER_ROWS_SQL, HIDING, params)
    pinned = with_label(conflict_candidates.pinned_peers_sql(), HIDING, params)
    for sql in (stage_a, stage_b, pinned):
        assert "/*" not in sql and "{ns:String}" not in sql
    assert TESTS in stage_a
    before, after = stage_b.split("PREWHERE", 1)[1].split("WHERE", 1)
    assert NAMES in before and "reach_removed" not in before and TESTS in after
    assert pinned.count("NOT hasAny(m.reach_removed, {ls_u0:Array(String)})") == 2
    assert TESTS in pinned  # the pinned rows' vectors
    assert params["ls_u0"] == [ENTRY] and params["lk_n"] == [NS]


async def test_a_shared_copy_check_prunes_by_names_and_tests_the_vectors(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a promotion's check against the shared copies drops the namespace prune
    on `loom.shared`, which holds no label column, or reads a vector row the scope hides."""
    ch = RecordingCH(strict=False)

    async def threshold(*_a: Any, **_k: Any) -> float:
        return 0.9

    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    monkeypatch.setattr(conflicts, "_resolve_threshold", threshold)
    await conflicts.check_against_shared(
        org=ORG, namespace=NS, target_key="k", memory_type="semantic", embedding=[0.1, 0.2]
    )
    (statement,) = ch.calls
    assert "s.namespace IN {lk_n:Array(String)}" in statement.sql
    assert "NOT hasAny(e.reach_removed, {ls_u0:Array(String)})" in statement.sql
    assert statement.params["lk_n"] == [NS] and hiding == [(ORG, (NS,))]


async def test_the_peer_heads_leave_out_what_the_scope_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def head(key: str, removed: list[str]) -> dict[str, Any]:
        return {
            "namespace": NS,
            "agent": "bot",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "memory_id": str(uuid.uuid4()),
            "memory_type": "semantic",
            "value": "v",
            "status": "active",
            "reach_removed": removed,
            "label_set_id": 0,
        }

    async def heads_by_keys(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        return {k: head(k[-1], [ENTRY] if k[-1] == "hidden" else []) for k in keys}

    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    monkeypatch.setattr(conflicts, "_live_peer", lambda _h: True)
    candidates = [
        {"agent": "bot", "user_id": "-", "session_id": "-", "memory_key": key}
        for key in ("hidden", "shown")
    ]
    params = {"org": ORG, "ns": NS, "mt": "semantic"}
    rows = await conflicts._peer_heads(params, candidates, HIDING)
    assert [r["memory_key"] for r in rows] == ["shown"]


async def test_a_postgres_key_read_binds_the_condition_beside_its_terms(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(sql: str, *args: Any) -> None:
        calls.append((sql, args))

    async def fetch(sql: str, *args: Any) -> list[Any]:
        calls.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    monkeypatch.setattr(pg, "fetch", fetch)
    key = (ORG, NS, "bot", "-", "-", "k")
    assert await pg_memory.head_by_key(key, label=HIDING, scope=WHOLE_NAMESPACE) is None
    assert await pg_memory.head_by_id(MID, scope=WHOLE_NAMESPACE, org=ORG, namespace=NS) is None
    assert len(calls) == 2
    for sql, args in calls:
        assert "?|" in sql and "namespace = $" not in sql.replace("namespace = ANY", "")
        assert [ENTRY] in args and [NS] in args


async def test_a_write_reads_the_head_whatever_its_caller_may_read(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when the head read of a write that refuses or scrubs by it consults the
    caller's label scope: a hidden head would read as absent to it."""
    ch = RecordingCH(strict=False)
    await memory_reads.get_by_key_for_write(_identity(), "k", ch=ch)
    (statement,) = ch.calls
    assert "hasAny(reach_removed" not in statement.sql
    assert "(namespace = {ls_t0:String})" in statement.sql
    assert hiding == []


@pytest.mark.parametrize("version, refusal", [(7, None), (6, "LOCKED")])
async def test_a_redaction_is_refused_by_a_head_its_caller_cannot_read(
    hiding: list[tuple[str, tuple[str, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    refusal: str | None,
) -> None:
    """Fails when `memory.redact` reads the key's head through the caller's label scope: a
    head the scope leaves out would read as absent, so its live version would be scrubbed
    and its lock would not refuse the scrub of an older one."""
    from server.memory.app import curation
    from server.memory.store.history import HistoryTarget

    head = projection_row(
        org=ORG, namespace=NS, agent="bot", memory_key="k", memory_id=MID, version=7
    )
    head |= {"reach_removed": [ENTRY], "lock_mode": "no_delete"}
    ch = RecordingCH().on("FROM loom.memory FINAL", [head])
    monkeypatch.setattr(memory_reads, "_default_client", lambda: ch)
    target = HistoryTarget.from_row({**head, "version": version})
    if refusal is None:
        out = await curation.redact_version(
            ORG, target, version, memory_id=MID, reason="r", redacted_by="t"
        )
        assert out.refused_head is True and out.redacted is False
    else:
        with pytest.raises(Exception, match=refusal):
            await curation.redact_version(
                ORG, target, version, memory_id=MID, reason="r", redacted_by="t"
            )
    assert hiding == []


def _hidden_head(**cols: Any) -> dict[str, Any]:
    head = projection_row(
        org=ORG, namespace=NS, agent="bot", memory_key="k", memory_id=MID, version=7, **cols
    )
    return head | {"reach_removed": [ENTRY]}


async def _set_reads(
    monkeypatch: pytest.MonkeyPatch, authority: str, head: dict[str, Any]
) -> tuple[Any, str]:
    """The head `memory.set` reads under `authority` while the store holds `head`, and the
    statement it read it with. The store leaves the head out of a statement that tests its
    removal, as the label condition does."""
    from server.memory.app import conflicts as write_config
    from server.memory.app import write

    monkeypatch.setattr(write_config, "start_write_config", lambda *_a: None)
    sent: list[str] = []
    if authority == "postgres":

        async def fetchrow(sql: str, *_args: Any) -> dict[str, Any] | None:
            sent.append(sql)
            if "?|" in sql:
                return None
            typed = {col: head[col] for col in TYPED_HEAD_FIELDS}
            return typed | {"row": pg_memory.encode_row(head)} | dict.fromkeys(_FOLDED)

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "fetchrow", fetchrow)
    else:
        ch = RecordingCH().on(
            "FROM loom.memory FINAL",
            lambda sql, _p: [] if "hasAny(reach_removed" in sql else [head],
        )
        monkeypatch.setattr(memory_reads, "_default_client", lambda: ch)
    _config, read = await write._set_fetch_existing(_set_input())
    (sql,) = sent or [statement.sql for statement in ch.calls]
    return read, sql


_FOLDED = ("folded_evidence", "folded_recall", "folded_recalled_at")


def _set_input(**over: Any) -> MemorySetInput:
    return MemorySetInput(
        org=ORG, namespace=NS, agent="bot", memory_key="k", value="new", classify=False, **over
    )


@pytest.mark.parametrize(
    "authority, deleted", [("clickhouse", False), ("postgres", False), ("postgres", True)]
)
async def test_a_set_goes_above_a_head_its_caller_cannot_read(
    hiding: list[tuple[str, tuple[str, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
    deleted: bool,
) -> None:
    """Fails when `memory.set` reads its key's head through the caller's label scope: a
    hidden head would read as absent, so under Postgres the commit's recheck would find a
    head the write never read and send it back every round, and on ClickHouse the write
    would mint another memory_id below nothing that guards the key."""
    tomb = {"tombstoned_at": datetime(2026, 1, 1)} if deleted else {}
    head = _hidden_head(**tomb)
    read, sql = await _set_reads(monkeypatch, authority, head)
    assert read is not None and read.memory_id == MID and ENTRY in read.reach_removed
    assert "hasAny(reach_removed" not in sql and "?|" not in sql
    assert hiding == []
    assert version_over(read, 5) > 7
    if authority == "postgres":
        row = {"pinned": 0, "version": version_over(read, 5), "content_sha256": "0" * 64}
        pg_memory.write_recheck(read, row)(head)  # the head it read: the write lands
        with pytest.raises(pg_memory.HeadMoved):
            pg_memory.write_recheck(None, row)(head)


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_a_hidden_heads_lock_and_pin_refuse_a_set(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Fails when a head the caller cannot read stops guarding its key: its lock refuses a
    set and a pin, and its pin refuses a set that does not pin."""
    from server.memory.app.write import _guard_existing_row

    locked, _sql = await _set_reads(monkeypatch, authority, _hidden_head(lock_mode="read_only"))
    for over in ({}, {"pinned": True}):
        with pytest.raises(HTTPException) as refused:
            _guard_existing_row(locked, _set_input(**over), "")
        assert refused.value.status_code == 423
    pinned, _sql = await _set_reads(monkeypatch, authority, _hidden_head(pinned=1))
    with pytest.raises(HTTPException) as refused:
        _guard_existing_row(pinned, _set_input(), "")
    assert refused.value.detail["code"] == "PINNED_CONFLICT"
    assert _guard_existing_row(pinned, _set_input(pinned=True), "") == (False, None)


async def test_a_plain_scope_selects_no_label_column() -> None:
    """Fails when a read that resolves versions with argMax selects the label columns for a
    scope that tests none of them, or leaves them out for one that does."""
    for label, selected in ((LabelScope(targets=(NS,)), False), (HIDING, True)):
        for sql in (
            memory_reads._STATUSES_SQL,
            memory_reads._LIVE_VERSIONS_SQL,
        ):
            rendered = with_label(sql, label, {})
            assert ("argMax(reach_removed" in rendered) is selected
            assert "/*newest_label*/" not in rendered and "/*key*/" not in rendered
        rendered = memory_reads._live_heads_sql(label, {})
        assert ("argMax(reach_removed" in rendered) is selected
    # Every namespace's heads, each judged by its own namespace's scope, carry them.
    assert "argMax(reach_removed, version)" in memory_reads._live_heads_sql(None, {})


async def test_with_nothing_left_out_a_key_read_is_the_plain_filter() -> None:
    ch = RecordingCH(strict=False)
    await memory_reads.get_by_key(_identity(), "k", scope=WHOLE_NAMESPACE, ch=ch)
    (statement,) = ch.calls
    assert "(namespace = {ls_t0:String})" in statement.sql
    assert "reach_removed" not in statement.sql.split("FROM loom.memory FINAL", 1)[1]
