"""Under the Postgres authority an instance export probes each namespace's derived shadow in
the tables Postgres holds (`instance_export.refuse_labelled_shadows`), on a database of the
test's own (LOOM_PG_DSN): a live memory or document head there, or a deletion refusal
recorded under the shadow's name, refuses the export, naming the namespace. A deleted head
with no refusal, the namespace's own rows and another org's shadow refuse nothing."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.cli import instance_export
from server.cli.instance_bundle import TransferRefused
from server.core import pg
from tests.integration._pg_database import own_connection

pytestmark = pytest.mark.asyncio


class _NoClickHouse:
    async def query_all(self, sql: str, *_: Any, **__: Any) -> Any:
        raise AssertionError(f"a ClickHouse statement under the Postgres authority: {sql}")


@pytest.fixture
async def conn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    async with own_connection() as c:
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "fetch", c.fetch)
        yield c


async def _memory(conn: Any, namespace: str, *, org: str = "acme", deleted: bool = False) -> None:
    row = {"tombstoned_at": "2031-05-07 12:00:00" if deleted else None}
    await conn.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ($1, $2, 'a', '-', '-', 'k', $3, 1, 1, $4, $5::jsonb)",
        org,
        namespace,
        uuid.uuid4(),
        "c" * 64,
        row,  # encoded by the connection's codec (`pg.init_connection`)
    )


async def _document(conn: Any, namespace: str, *, org: str = "acme", deleted: bool = False) -> None:
    await conn.execute(
        "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision, "
        "deleted, user_id, row) VALUES ($1, $2, 'a.md', 1, 1, $3, '-', '{}')",
        org,
        namespace,
        deleted,
    )


async def _refusal(
    conn: Any, namespace: str, scope_kind: str = "identity", *, org: str = "acme"
) -> None:
    """A deletion refusal of a row of `namespace`, under its scope `scope_kind` there: a
    delete's (`identity`), a namespace erasure's (`namespace`) or a user erasure's of
    another identity's row (`erased_identity`)."""
    await conn.execute(
        "INSERT INTO loom.memory_refusals (org, namespace, scope_kind, scope_value, actor, "
        "kind, units, digest) VALUES ($1, $2, $3, $2, 'user:a', 'exact', 3, $4)",
        org,
        namespace,
        scope_kind,
        "d" * 64,
    )


async def test_a_live_head_or_a_refusal_in_a_derived_shadow_refuses_the_export(
    conn: Any,
) -> None:
    await _memory(conn, "notes~derived")
    await _document(conn, "team~derived")
    await _memory(conn, "team~derived", deleted=True)
    await _refusal(conn, "team~derived")  # the deleted head's
    await _refusal(conn, "old~derived", "namespace")  # an erasure's, of a shadow it emptied
    await _refusal(conn, "user~derived", "erased_identity")  # a user erasure's, of another's row
    held = (
        "acme/notes (memory), acme/old (deletion refusal), "
        "acme/team (document, deletion refusal), acme/user (deletion refusal)"
    )
    match = (
        "^"
        + re.escape(
            "derived shadows, where writes whose label names a namespace or a person are "
            "stored, hold rows a bundle of this release does not carry for 4 of the namespaces "
            "to export. Export the other namespaces by name (--namespace, or namespaces in "
            f"instance.export) and leave these on the source: {held}."
        )
        + "$"
    )
    with pytest.raises(TransferRefused, match=match):
        await instance_export.refuse_labelled_shadows(
            _NoClickHouse(), {"acme": ["notes", "old", "team", "user"]}
        )


async def test_a_shadow_with_no_live_head_or_refusal_refuses_nothing(conn: Any) -> None:
    await _memory(conn, "notes")  # the namespace's own rows, which the export carries
    await _document(conn, "team")
    await _refusal(conn, "notes")
    await _memory(conn, "notes~derived", deleted=True)
    await _document(conn, "team~derived", deleted=True)
    await _memory(conn, "other~derived")  # of a namespace the export does not carry
    # another org's shadows of the same names
    await _memory(conn, "notes~derived", org="other")
    await _document(conn, "team~derived", org="other")
    await _refusal(conn, "notes~derived", org="other")
    await instance_export.refuse_labelled_shadows(_NoClickHouse(), {"acme": ["notes", "team"]})
