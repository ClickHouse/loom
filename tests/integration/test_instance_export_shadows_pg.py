"""Under the Postgres authority an instance export probes each namespace's derived shadow in
the heads Postgres holds (`instance_export.refuse_labelled_shadows`), on a database of the
test's own (LOOM_PG_DSN): a live memory or document head there refuses the export, naming
the namespace, and a deleted head, or one of another namespace, refuses nothing."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.cli import instance_export
from server.cli.instance_bundle import TransferRefused
from server.core import pg
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio


class _NoClickHouse:
    async def query_all(self, sql: str, *_: Any, **__: Any) -> Any:
        raise AssertionError(f"a ClickHouse statement under the Postgres authority: {sql}")


@pytest.fixture
async def conn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    import asyncpg

    async with own_database() as dsn:
        c = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(c)
            monkeypatch.setattr(pg, "enabled", lambda: True)
            monkeypatch.setattr(pg, "fetch", c.fetch)
            yield c
        finally:
            await c.close()


async def _memory(conn: Any, namespace: str, *, deleted: bool = False) -> None:
    row = {"tombstoned_at": "2031-05-07 12:00:00" if deleted else None}
    await conn.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ('acme', $1, 'a', '-', '-', 'k', $2, 1, 1, $3, $4::jsonb)",
        namespace,
        uuid.uuid4(),
        "c" * 64,
        row,  # encoded by the connection's codec (`pg.init_connection`)
    )


async def _document(conn: Any, namespace: str, *, deleted: bool = False) -> None:
    await conn.execute(
        "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision, "
        "deleted, user_id, row) VALUES ('acme', $1, 'a.md', 1, 1, $2, '-', '{}')",
        namespace,
        deleted,
    )


async def test_a_live_head_in_a_derived_shadow_refuses_the_export(conn: Any) -> None:
    await _memory(conn, "notes~derived")
    await _document(conn, "team~derived")
    await _memory(conn, "team~derived", deleted=True)
    match = (
        r"^the derived shadows of these namespaces hold labelled rows, which a bundle of "
        r"this release does not carry: acme/notes \(memory\), acme/team \(document\)\. "
        r"Export on a later release\.$"
    )
    with pytest.raises(TransferRefused, match=match):
        await instance_export.refuse_labelled_shadows(_NoClickHouse(), {"acme": ["notes", "team"]})


async def test_a_shadow_with_no_live_head_refuses_nothing(conn: Any) -> None:
    await _memory(conn, "notes")  # the namespace's own head, which the export carries
    await _document(conn, "team")
    await _memory(conn, "notes~derived", deleted=True)
    await _document(conn, "team~derived", deleted=True)
    await _memory(conn, "other~derived")  # of a namespace the export does not carry
    await instance_export.refuse_labelled_shadows(_NoClickHouse(), {"acme": ["notes", "team"]})
