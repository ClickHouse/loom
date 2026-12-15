"""A document source's sync state in Postgres mode: a head of loom.cursors with its maps
keyed by document in loom.cursor_entries, naming the registry source id it was written
for (server/knowledge/store/sources.py, server/core/pg_cursors.py). ClickHouse sees no
statement of it, a head another source wrote reads as none, a read without `maps` reads
no entry, and nothing reads, writes or erases it before the boot copy has ended. The
statements themselves are checked on a live Postgres
(tests/integration/test_source_states_postgres.py)."""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import pg, pg_cursors
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.sources import (
    SYNC_STATE_CONSUMER,
    SYNC_STATE_COPY,
    KnowledgeSource,
    json_object,
)
from server.knowledge.store import sources as store

ORG = "acme"
NS = "docs"
SID = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
Key = tuple[str, str, str, str]


class Cursors:
    """loom.cursors and loom.cursor_entries in memory, behind the library's functions:
    every statement the module would send is named in `statements`."""

    def __init__(self) -> None:
        self.heads: dict[Key, pg_cursors.Row] = {}
        self.entries: dict[Key, dict[tuple[str, str], str]] = {}
        self.statements: list[str] = []
        self.done = True
        self.written = 0  # member rows a put inserted, updated or deleted

    async def fetchval(self, sql: str, *args: Any) -> Any:
        assert "FROM loom.cursors" in sql and args == (SYNC_STATE_COPY,)
        self.statements.append("record")
        return pg_cursors.DONE if self.done else None

    async def put(self, org: str, consumer: str, ns: str, scope: str, row: pg_cursors.Row) -> None:
        self.statements.append("put")
        key = (org, consumer, ns, scope)
        self.heads[key] = row
        held = self.entries.setdefault(key, {})
        sent = {(m, e): t for m, entries in row.members.items() for e, t in entries.items()}
        gone = [k for k in held if k not in sent]
        changed = [k for k, t in sent.items() if held.get(k) != t]
        for k in gone:
            del held[k]
        for k in changed:
            held[k] = sent[k]
        self.written += len(gone) + len(changed)

    async def get_many(
        self, consumer: str, keys: list[tuple[str, str, str, str]]
    ) -> list[pg_cursors.Head]:
        self.statements.append("get_many")
        out = []
        for org, ns, scope, source_id in keys:
            row = self.heads.get((org, consumer, ns, scope))
            if row is not None and row.source_id == source_id:
                out.append(pg_cursors.Head(org, ns, scope, row.value, row.detail))
        return out

    async def members(self, consumer: str, org: str, ns: str, scope: str) -> list[tuple[str, str]]:
        self.statements.append("members")
        held = self.entries.get((org, consumer, ns, scope), {})
        return [(m, held[(m, e)]) for m, e in sorted(held)]

    async def entries_of(
        self, consumer: str, wanted: list[tuple[str, str, str, str, str]]
    ) -> list[pg_cursors.Member]:
        self.statements.append("entries")
        out = []
        for org, ns, scope, name, entry in wanted:
            text = self.entries.get((org, consumer, ns, scope), {}).get((name, entry))
            if text is not None:
                out.append(pg_cursors.Member(org, ns, scope, name, text))
        return out

    async def failing(
        self,
        consumer: str,
        org: str,
        keys: list[tuple[str, str, str]],
        *,
        passed: tuple[str, ...],
        limit: int,
    ) -> tuple[int, list[tuple[str, str, str]]]:
        self.statements.append("failing")
        found = []
        for ns, scope, source_id in keys:
            row = self.heads.get((org, consumer, ns, scope))
            if row and row.source_id == source_id and row.status not in passed:
                found.append((row.last_synced_at, ns, scope, row.status))
        never = datetime.min.replace(tzinfo=UTC)
        found.sort(key=lambda f: (-(f[0] or never).timestamp(), f[1], f[2]))
        return len(found), [(ns, scope, status) for _, ns, scope, status in found[:limit]]

    async def gap_above(
        self, consumer: str, keys: list[tuple[str, str, str, str]], bound: int, *, limit: int
    ) -> tuple[int, list[tuple[str, str, str, int]]]:
        self.statements.append("gap_above")
        found = []
        for org, ns, scope, source_id in keys:
            row = self.heads.get((org, consumer, ns, scope))
            gap = row.verified_gap_s if row and row.source_id == source_id else None
            if gap is not None and gap > bound:
                found.append((org, ns, scope, gap))
        found.sort()
        return len(found), found[:limit]


class RefusingCH:
    """A ClickHouse client that fails the test on any statement."""

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        raise AssertionError(f"ClickHouse statement: {sql}")

    async def query_one(self, sql: str, params: Any = None) -> Any:
        raise AssertionError(f"ClickHouse statement: {sql}")

    async def insert(self, table: str, rows: Any, **_: Any) -> None:
        raise AssertionError(f"ClickHouse insert into {table}")


@pytest.fixture
def cursors(monkeypatch: pytest.MonkeyPatch) -> Cursors:
    fake = Cursors()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetchval", fake.fetchval)
    monkeypatch.setattr(pg_cursors, "_done", set())
    for name in ("put", "get_many", "members", "failing", "gap_above"):
        monkeypatch.setattr(pg_cursors, name, getattr(fake, name))
    monkeypatch.setattr(pg_cursors, "entries", fake.entries_of)
    monkeypatch.setattr(store, "_default_client", RefusingCH)
    return fake


def _detail(documents: int) -> dict[str, Any]:
    uris = [f"gdrive://file/{i:06d}" for i in range(documents)]
    return {
        "status": "ok",
        "last_synced_at": "2026-11-01T10:00:00+00:00",
        "requested_at": "",
        "checks_held": {"gdrive://file/000000": "suite"},
        "mined": {u: f"rev-{i}" for i, u in enumerate(uris)},
        "file_waits": {u: ["rev", 1, "pending"] for u in uris[:3]},
        "worker_copies": {
            f"digest-{i}": {"copied_at": "2026-11-01T09:00:00+00:00"} for i in range(3)
        },
    }


async def _write(name: str, detail: dict[str, Any], *, source_id: str = SID, ns: str = NS) -> None:
    await store.write_state(ORG, ns, name, source_id=source_id, state_value="2026", detail=detail)


async def test_a_state_is_written_and_read_in_postgres_alone(cursors: Cursors) -> None:
    detail = _detail(10)
    await _write("drive", detail)
    await store.write_state(
        ORG, "loom-mirror-x", SID, source_id=SID, state_value="", detail={"status": "ok"}
    )
    one = await store.read_states(ORG, NS, {"drive": SID}, maps=True)
    assert json.loads(one["drive"]["detail"]) == detail
    assert one["drive"]["state_value"] == "2026"
    of = await store.read_states_of(ORG, {(NS, "drive"): SID}, maps=True)
    assert json.loads(of[(NS, "drive")]["detail"]) == detail
    across = await store.read_states_across(
        {(ORG, NS, "drive"): SID, (ORG, "loom-mirror-x", SID): SID}
    )
    assert set(across) == {(ORG, NS, "drive"), (ORG, "loom-mirror-x", SID)}
    assert (ORG, SYNC_STATE_CONSUMER, "loom-mirror-x", SID) in cursors.heads


async def test_one_statement_reads_many_keys_and_the_pass_pages_by_ten_thousand(
    cursors: Cursors,
) -> None:
    keys = {(NS, f"s{i}"): SID for i in range(5000)}
    await store.read_states_of(ORG, keys)
    assert cursors.statements == ["record", "get_many"]
    cursors.statements.clear()
    across = {(f"org{i % 3}", NS, f"s{i}"): SID for i in range(20_000)}
    await store.read_states_across(across)
    assert cursors.statements == ["get_many", "get_many"]


async def test_a_state_written_for_another_source_reads_as_none(cursors: Cursors) -> None:
    await _write(
        "drive", {**_detail(5), "status": "failed", "verified_gap_s": 9000}, source_id=OTHER
    )
    assert await store.read_states(ORG, NS, {"drive": SID}, maps=True) == {}
    assert await store.read_states_of(ORG, {(NS, "drive"): SID}) == {}
    assert await store.read_states_across({(ORG, NS, "drive"): SID}) == {}
    assert "members" not in cursors.statements
    # The source added again under the name replaces the head and every earlier member.
    await _write("drive", {"status": "ok", "mined": {"gdrive://new": "r1"}})
    state = await store.read_states(ORG, NS, {"drive": SID}, maps=True)
    assert json_object(state["drive"]["detail"])["mined"] == {"gdrive://new": "r1"}
    assert len(cursors.entries[(ORG, SYNC_STATE_CONSUMER, NS, "drive")]) == 1


async def test_the_maps_are_members_and_the_detail_does_not_grow_with_the_source(
    cursors: Cursors,
) -> None:
    small = store.state_row(SID, "", _detail(10))
    large = store.state_row(SID, "", _detail(5000))
    assert len(small.detail) == len(large.detail)
    assert "checks_held" in json.loads(large.detail)
    assert len(large.members["mined"]) == 5000
    assert set(large.members) == {"mined", "file_waits", "worker_copies"}
    # An empty map writes no member and reads back absent, as every reader takes it.
    empty = store.state_row(SID, "", {"status": "ok", "mined": {}})
    assert empty.members == {} and json.loads(empty.detail) == {"status": "ok"}


async def test_a_head_with_no_members_reads_back_as_written(cursors: Cursors) -> None:
    await _write("drive", {"status": "ok", "b": 1, "a": [1, 2]})
    state = await store.read_states(ORG, NS, {"drive": SID}, maps=True)
    assert state["drive"]["detail"] == json.dumps(
        {"status": "ok", "b": 1, "a": [1, 2]}, sort_keys=True
    )


async def test_a_put_changing_one_entry_writes_one_row(cursors: Cursors) -> None:
    detail = _detail(5000)
    await _write("drive", detail)
    cursors.written = 0
    detail["mined"]["gdrive://file/000007"] = "rev-new"
    await _write("drive", detail)
    assert cursors.written == 1
    cursors.written = 0
    del detail["mined"]["gdrive://file/000008"]
    await _write("drive", detail)
    assert cursors.written == 1


async def test_nul_and_lone_surrogates_round_trip(cursors: Cursors) -> None:
    odd = "a\x00b\udc80"
    detail = {
        "status": "ok",
        "channels": [{"name": odd}],
        "error": odd,
        "mined": {f"slack://{odd}": "r"},
        "worker_copies": {odd: {"copied_at": "t"}},
    }
    await _write("chat", detail)
    state = await store.read_states(ORG, NS, {"chat": SID}, maps=True)
    assert json.loads(state["chat"]["detail"]) == detail


async def test_a_read_without_maps_reads_no_member(cursors: Cursors) -> None:
    await _write("drive", _detail(10))
    state = await store.read_states(ORG, NS, {"drive": SID})
    detail = json.loads(state["drive"]["detail"])
    assert "mined" not in detail and detail["checks_held"]
    assert "members" not in cursors.statements and "entries" not in cursors.statements
    # The search path reads the entries of the page's copies alone.
    named = await store.read_states(
        ORG, NS, {"drive": SID}, entries={"drive": {"worker_copies": ["digest-1"]}}
    )
    copies = json.loads(named["drive"]["detail"])["worker_copies"]
    assert list(copies) == ["digest-1"] and "mined" not in json.loads(named["drive"]["detail"])


async def test_a_read_modify_write_keeps_the_maps(cursors: Cursors) -> None:
    src = KnowledgeSource(org=ORG, namespace=NS, name="drive", kind="gdrive", source_id=SID)
    await _write("drive", _detail(10))
    state = await source_ops._read_state(src)
    await source_ops._update_state(src, state, {"requested_at": "now"})
    after = json.loads(
        (await store.read_states(ORG, NS, {"drive": SID}, maps=True))["drive"]["detail"]
    )
    assert after == {**_detail(10), "requested_at": "now"}


async def test_nothing_reads_writes_or_erases_before_the_copy(
    cursors: Cursors, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.erasure.store import steps_pg

    cursors.done = False
    calls = [
        store.read_states(ORG, NS, {"drive": SID}),
        store.read_states_of(ORG, {(NS, "drive"): SID}),
        store.read_states_across({(ORG, NS, "drive"): SID}),
        store.write_state(ORG, NS, "drive", source_id=SID, state_value="", detail={}),
        store.failing_sources(ORG, sample=5, scope="", scope_params={}),
        store.sources_with_gap_above(10, limit=5),
        steps_pg.delete_pg_knowledge_by_namespace(ORG, NS),
    ]
    for call in calls:
        with pytest.raises(pg_cursors.NotCopied, match="loom migrate"):
            await call
    assert set(cursors.statements) == {"record"}
    cursors.done = True
    cursors.statements.clear()
    await store.read_states(ORG, NS, {"drive": SID})
    await store.read_states(ORG, NS, {"drive": SID})
    assert cursors.statements == ["record", "get_many", "get_many"]


class RegistryCH:
    """The registry's rows for the two admin reads: answers their ClickHouse statement and
    records it."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        assert "loom.code_index_state" not in sql, sql
        self.sent.append((sql, params or {}))
        return self.rows


async def test_failing_sources_reads_the_registry_then_the_heads(cursors: Cursors) -> None:
    at = "2026-11-0{}T10:00:00+00:00"
    states = {
        "a": ("failed", at.format(2), SID),
        "b": ("ok", at.format(3), SID),
        "c": ("", at.format(3), SID),
        "d": ("provider_removed", at.format(3), SID),
        "e": ("auth_failed", at.format(4), SID),
        "f": ("failed", "", SID),
        "g": ("failed", at.format(5), OTHER),  # an earlier source of the name left it
    }
    for name, (status, synced, source_id) in states.items():
        await _write(name, {"status": status, "last_synced_at": synced}, source_id=source_id)
    ch = RegistryCH([{"namespace": NS, "name": n, "source_id": SID} for n in states])
    failing, sample = await store.failing_sources(ORG, sample=2, scope="", scope_params={}, ch=ch)
    assert failing == 3
    assert sample == [
        {"namespace": NS, "name": "e", "status": "auth_failed"},
        {"namespace": NS, "name": "a", "status": "failed"},
    ]
    [(sql, params)] = ch.sent
    assert "Array" not in sql and params == {"org": ORG}
    assert cursors.statements.count("failing") == 1


async def test_sources_with_gap_above_reads_the_registry_then_the_heads(cursors: Cursors) -> None:
    for name, gap, source_id in (("a", 50, SID), ("b", 10, SID), ("c", 99, OTHER), ("d", 70, SID)):
        await _write(name, {"status": "ok", "verified_gap_s": gap}, source_id=source_id)
    ch = RegistryCH([{"org": ORG, "namespace": NS, "name": n, "source_id": SID} for n in "abcd"])
    found, rows = await store.sources_with_gap_above(20, limit=1, ch=ch)
    assert found == 2 and rows == [store.GapSource(ORG, NS, "a", 50)]
    [(sql, _params)] = ch.sent
    assert "Array" not in sql


def test_typed_columns_come_from_the_detail() -> None:
    row = store.state_row(
        SID,
        "x\x00",
        {"status": 7, "last_synced_at": "nope", "verified_gap_s": -1},
    )
    assert (row.value, row.status, row.last_synced_at, row.verified_gap_s) == ("", "", None, None)
    row = store.state_row(
        SID, "s", {"status": "ok", "last_synced_at": "2026-11-01T10:00:00", "verified_gap_s": 5}
    )
    assert row.last_synced_at == datetime(2026, 11, 1, 10, tzinfo=UTC)
    assert (row.status, row.verified_gap_s) == ("ok", 5)


# Every writer of a sync state, by module and function: one that writes a detail it built
# fresh, or one that read the state with its maps (`maps=True`) under the same lease.
_FRESH = {
    ("assigned_sources", "handle_knowledge_source_worker_assign"),
    ("connected_sources", "_add"),
    ("crawl_sources", "_commit"),
    ("mcp_worker_setup_register", "_write"),
    ("sources", "handle_knowledge_source_add"),
    ("sources", "retire_owner_inactive"),
}
# Writers that write the state their caller read: each of their callers must read it.
_HANDED = {("source_sync", "_write_mirrored_state"), ("sources", "_update_state")}
_READ_MODIFY_WRITE = {
    ("source_sync", "_write_state"),
    ("source_sync", "_write_mined"),
    ("sources", "request_full_turn"),
    ("source_worker_turns", "handle_knowledge_source_worker_commit"),
    ("source_worker_turns", "_record"),
    *_HANDED,
}
# The functions that read a state with its maps for their callers.
_MAPS_HELPERS = {
    ("source_sync", "_turn_start"),
    ("source_sync", "_prompt_start"),
    ("source_sync", "mirror_state"),
    ("sources", "_read_state"),
    ("source_worker_turns", "current"),
}
_STATE_READS = {"read_states", "read_states_of", "read_states_across"}


def _called(call: ast.Call) -> str:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return call.func.id if isinstance(call.func, ast.Name) else ""


def _calls() -> dict[tuple[str, str], list[ast.Call]]:
    """Every call in each function of server/knowledge, by (module, function)."""
    found: dict[tuple[str, str], list[ast.Call]] = {}
    for path in Path("server/knowledge").rglob("*.py"):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                calls = [node for node in ast.walk(fn) if isinstance(node, ast.Call)]
                found.setdefault((path.stem, fn.name), []).extend(calls)
    return found


def _reads_maps(calls: list[ast.Call]) -> bool:
    """Every state read among `calls` passes `maps=True`, and one of them reads the state:
    such a read, or a call to a helper of `_MAPS_HELPERS`."""
    reads = [c for c in calls if _called(c) in _STATE_READS]
    for call in reads:
        maps = [k.value for k in call.keywords if k.arg == "maps"]
        if not (maps and isinstance(maps[0], ast.Constant) and maps[0].value is True):
            return False
    helpers = {name for _, name in _MAPS_HELPERS}
    return bool(reads) or any(_called(c) in helpers for c in calls)


def test_every_write_of_a_sync_state_is_classed() -> None:
    writers = {where for where, calls in _calls().items() if "write_state" in map(_called, calls)}
    assert writers == _FRESH | _READ_MODIFY_WRITE, (
        "class the new writer: a fresh detail, or a read with maps=True under the lease"
    )


def test_every_read_a_write_starts_from_reads_the_maps() -> None:
    """Each read-modify-write, each caller of a writer handed its state, and each helper
    they read through reads the state with its maps."""
    calls = _calls()
    handed = {name for _, name in _HANDED}
    callers = {where for where, found in calls.items() if handed & set(map(_called, found))}
    for where in (_READ_MODIFY_WRITE - _HANDED) | callers | _MAPS_HELPERS:
        assert _reads_maps(calls[where]), where


def test_postgres_mode_writes_no_clickhouse_sync_row() -> None:
    """The ClickHouse insert of `write_state` sits behind the Postgres branch's return."""
    tree = ast.parse(Path("server/knowledge/store/sources.py").read_text())
    [fn] = [
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "write_state"
    ]
    first = fn.body[1]
    assert isinstance(first, ast.If) and "pg.enabled" in ast.unparse(first.test)
    assert isinstance(first.body[-1], ast.Return)
    assert ".insert(" not in ast.unparse(first)
