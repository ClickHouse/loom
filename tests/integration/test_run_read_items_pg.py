"""A run's item reads under the Postgres authority (`server.memory.store.run_reads_pg`):
two items of one mirror are two rows, a repeated read moves an entry's time forward, two
delegators' reads stay apart, an MCP read in its session's run that serves one item twice
records it once per key for a write there, a repeated marker keeps its latest time, a
writer identity's old marker refuses nothing and its newest within the window is read back
as the time its hold runs from, the sweep, the erasure steps and a
document's purge leave none of their rows, and a session's erasure leaves another
session's read of the same entry. Runs in a database of its own; needs only
LOOM_PG_DSN."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets
from server.core import pg
from server.core.datetimes import naive_utc_now, naive_utc_now_ms
from server.core.label_scope import ItemRef
from server.core.request_work import Served
from server.erasure.store import steps_pg
from server.knowledge.store import pg_documents
from server.memory.app import labels, run_reads
from server.memory.domain import labels as rules
from server.memory.domain.labels import Claims, principal_of
from server.memory.store import run_reads_pg
from server.observability import run_context
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ORG = "acme"
MIRROR = "acl-" + "ab" * 12
P = ItemRef(MIRROR, "https://docs.example.com/plan")
P3 = ItemRef(MIRROR, "https://docs.example.com/budget")
X = principal_of(Claims("x@example.com", token_id="jti-x", person="x@example.com"))
BOT_FOR_X = principal_of(Claims("x@example.com", token_id="jti-b", act="sa:b"))
BOT_FOR_Z = principal_of(Claims("z@example.com", token_id="jti-b", act="sa:b"))
WID_X = "wid:tok:jti-x"
WID_B = "wid:bot:sa:b"


@contextlib.asynccontextmanager
async def _authority(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    import asyncpg

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        admin = await asyncpg.connect(dsn)
        try:
            yield admin
        finally:
            await admin.close()
            await pg.close_pool()


def _item(
    key: str,
    ref: ItemRef,
    p: Any = X,
    *,
    kind: str = "item",
    session: str = "-",
    audience: str = "",
    ago: timedelta = timedelta(0),
) -> dict[str, Any]:
    # The session the read was made in, of the namespace its request named as its own.
    ident = run_reads.Ident(session_id=session, namespace="team", actor=p.subject)
    row = run_reads._row(
        ORG,
        key,
        kind,
        ref.mirror,
        0,
        audience,
        p,
        ident,
        item=ref.source_uri,
        reader_person=p.delegator or p.subject,
        delegator=p.delegator,
    )
    row["first_read_at"] = naive_utc_now_ms() - ago
    return row


async def _open() -> str:
    """The run record's gate, open as for a current fleet, without the deployment-wide key
    the real gate stores: this process sends no heartbeat."""
    return "open"


async def test_two_items_of_one_mirror_are_two_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _authority(monkeypatch) as admin:
        await run_reads_pg.record(
            [run_reads._row(ORG, "run:r1", "read", MIRROR, 0, "", X, run_reads.Ident())],
            [_item("run:r1", P), _item("run:r1", P3)],
        )
        assert await admin.fetchval("SELECT count(*) FROM loom.run_read_items") == 2
        got = await run_reads.reads_of(ORG, "run:r1")
        assert {e.item for e in got.items} == {P, P3}
        assert got.entries == frozenset({f"{MIRROR}#0"})


async def test_a_repeated_read_moves_the_entry_forward_and_counts_within_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = timedelta(seconds=settings.labels_token_run_window_s)
    async with _authority(monkeypatch) as admin:
        await run_reads_pg.record([], [_item(WID_X, P, ago=window * 1.5)])
        await run_reads_pg.record([], [_item(WID_X, P, ago=window * 0.6)])
        assert await admin.fetchval("SELECT count(*) FROM loom.run_read_items") == 1
        got = await run_reads.reads_of(ORG, "run:r2", extra_keys=(WID_X,))
        assert [e.item for e in got.items] == [P]


async def test_two_delegators_reads_stay_apart_and_a_context_keeps_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _authority(monkeypatch) as admin:
        await run_reads_pg.record([], [_item(WID_B, P, BOT_FOR_X), _item(WID_B, P, BOT_FOR_Z)])
        assert await admin.fetchval("SELECT count(*) FROM loom.run_read_items") == 2
        got = await run_reads.reads_of(ORG, "run:r9", extra_keys=(WID_B,))
        kept = rules.item_evidence(
            got.items,
            got.mirror_reads,
            lost=got.items_lost,
            writer_key=WID_B,
            context=("z@example.com", ""),
            recorded=True,
            token_reads=(),
            unrecorded_until=datetime.min,
            since=datetime.min,
        )
        assert [e.delegator for e in kept.entries] == ["z@example.com"]


async def test_an_mcp_read_in_its_session_run_records_an_item_a_write_there_carries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read whose request run is its MCP session's run serves `P` as a document and in a
    shadow row's item set: its one transaction stores one entry per key, and a write in
    that run carries `P`."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(run_reads, "gate", _open)
    monkeypatch.setattr(run_reads.instances, "every_live_replica_at", lambda m: True)
    monkeypatch.setattr(run_reads, "returns_content", lambda op: True)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def shadow_sets(org: str, wanted: Any) -> dict[str, ShadowSets]:
        return {"team~derived": ShadowSets((ShadowSet(7, ("team#0",), 42, 1),))}

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {42: (P,)}

    monkeypatch.setattr(run_reads.namespace_labels, "facts", facts)
    monkeypatch.setattr(run_reads.namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(run_reads.namespace_labels, "item_sets", item_sets)
    for cache in (run_reads._families, run_reads._seen, run_reads._items_seen):
        cache.clear()
    auth = AuthInfo("x@example.com", ORG, ("team",), (), False, token_id="jti-x")
    served = Served({MIRROR, "team"}, label_sets={("team~derived", 7)}, items={P})
    async with _authority(monkeypatch) as admin:
        op = OPERATIONS_BY_NAME["memory.get"]
        rec = await run_reads.recording(op, auth, ORG, SimpleNamespace(org=ORG), MIRROR)
        assert rec is not None
        await run_reads.record_reply(rec, op, MIRROR, served)
        rows = await admin.fetch("SELECT run_key, item FROM loom.run_read_items ORDER BY 1")
        assert [tuple(r) for r in rows] == [("run:s-1", P.source_uri), (WID_X, P.source_uri)]
        p = run_reads.principal(auth)
        assert p is not None
        ctx = labels.WriteContext(ORG, "team", OPERATIONS_BY_NAME["memory.set"], auth, p, "")
        run, own = await labels._run_reads(ctx, p, person_reads=True, items=True)
        assert own
        evidence = await labels.item_evidence(ctx, run)
        assert {e.item for e in evidence.entries} == {P} and not evidence.incomplete
    for cache in (run_reads._families, run_reads._seen, run_reads._items_seen):
        cache.clear()


async def test_a_repeated_marker_keeps_one_row_at_its_latest_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _authority(monkeypatch) as admin:
        marker = _item("run:r1", ItemRef("", ""), kind="item_incomplete", ago=timedelta(hours=1))
        later = {**marker, "first_read_at": naive_utc_now_ms()}
        await run_reads_pg.record([], [marker])
        await run_reads_pg.record([], [later])
        rows = await admin.fetch("SELECT first_read_at FROM loom.run_read_items")
        assert len(rows) == 1
        assert rows[0]["first_read_at"].replace(tzinfo=None) == later["first_read_at"]
        assert (await run_reads.reads_of(ORG, "run:r1")).items_lost == {"run:r1"}


async def test_an_old_identity_marker_refuses_nothing_and_a_runs_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = timedelta(seconds=settings.labels_token_run_window_s + 60)
    async with _authority(monkeypatch):
        await run_reads_pg.record(
            [],
            [
                _item(WID_X, ItemRef("", ""), kind="item_incomplete", ago=old),
                _item("run:r1", ItemRef("", ""), kind="item_incomplete", ago=old),
            ],
        )
        assert not (await run_reads.reads_of(ORG, "run:r2", extra_keys=(WID_X,))).items_lost
        assert (await run_reads.reads_of(ORG, "run:r1")).items_lost == {"run:r1"}


async def test_a_writer_identitys_newest_marker_within_the_window_is_its_lost_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the statement does not run, or reads another key's marker, an item entry
    or a marker older than the window as the one the hold's `Retry-After` runs from."""
    old = timedelta(seconds=settings.labels_token_run_window_s + 60)
    marker = _item(WID_X, ItemRef("", ""), kind="item_incomplete", ago=timedelta(minutes=5))
    async with _authority(monkeypatch):
        await run_reads_pg.record(
            [],
            [
                marker,
                _item(WID_X, P),
                _item(WID_B, ItemRef("", ""), BOT_FOR_X, kind="item_incomplete"),
                _item("wid:tok:jti-old", ItemRef("", ""), kind="item_incomplete", ago=old),
            ],
        )
        assert await run_reads.identity_lost_at(ORG, WID_X) == marker["first_read_at"]
        assert await run_reads.identity_lost_at(ORG, "wid:tok:jti-old") is None
        assert await run_reads.identity_lost_at(ORG, "wid:tok:jti-none") is None


async def test_the_sweep_deletes_expired_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _authority(monkeypatch) as admin:
        gone = {**_item("run:old", P), "expires_at": naive_utc_now() - timedelta(days=1)}
        await run_reads_pg.record([], [gone, _item("run:new", P)])
        deleted, _ = await run_reads_pg.sweep_expired_items(100)
        assert deleted == 1
        keys = await admin.fetchval("SELECT array_agg(run_key) FROM loom.run_read_items")
        assert keys == ["run:new"]


async def test_the_erasure_steps_and_a_document_purge_leave_none_of_their_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = ItemRef("acl-" + "cd" * 12, "https://docs.example.com/notes")
    async with _authority(monkeypatch) as admin:
        await run_reads_pg.record(
            [],
            [
                _item("run:a", P),
                _item("run:b", other, session="s1"),
                _item("run:c", other, BOT_FOR_Z),
                _item("run:d", P3, BOT_FOR_Z),
            ],
        )
        whole = pg_documents.WHOLE
        await pg_documents.delete_pg_knowledge_by_uris(
            ORG,
            MIRROR,
            [P.source_uri],
            doc_ids=[],
            floors=[whole],
            floor_versions=[whole],
            whole=[True],
            removed_at=[None],
        )
        assert (
            await pg_documents.purge_residue(ORG, MIRROR, [P.source_uri], [whole], [True], [None])
            == []
        )
        await steps_pg.delete_pg_run_read_items_by_session(ORG, "team", "s1")
        await steps_pg.delete_pg_run_read_items_by_namespace(ORG, MIRROR)
        keys = await admin.fetchval("SELECT array_agg(run_key) FROM loom.run_read_items")
        assert keys == ["run:c"]
        await steps_pg.delete_pg_run_read_items_by_user(ORG, "z@example.com", ["Z@example.com"])
        assert await admin.fetchval("SELECT count(*) FROM loom.run_read_items") == 0


async def test_a_session_erasure_leaves_another_sessions_read_of_the_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One entry read in two sessions is two rows, read back as one entry: erasing one
    session leaves the other's read, which a write of the same writer still finds."""
    async with _authority(monkeypatch) as admin:
        await run_reads_pg.record([], [_item(WID_X, P, session="s1")])
        await run_reads_pg.record([], [_item(WID_X, P, session="s2")])
        assert await admin.fetchval("SELECT count(*) FROM loom.run_read_items") == 2
        got = await run_reads.reads_of(ORG, "run:r2", extra_keys=(WID_X,))
        assert [e.item for e in got.items] == [P]
        await steps_pg.delete_pg_run_read_items_by_session(ORG, "team", "s1")
        sessions = await admin.fetchval("SELECT array_agg(session_id) FROM loom.run_read_items")
        assert sessions == ["s2"]
        got = await run_reads.reads_of(ORG, "run:r2", extra_keys=(WID_X,))
        assert [e.item for e in got.items] == [P]
