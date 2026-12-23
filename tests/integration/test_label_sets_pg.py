"""A user erasure of the label state under the Postgres authority
(`server/erasure/store/steps_pg.py`): the label sets that hold the user's person entry,
plain (`user:<p>`) or in a bot's form (`user:<p>/<bot>`), in any case, go with the run
reads of such an entry, the census counts none of them left, and the sets of another
person or of namespaces alone stay. Runs in a database of its own; needs only
LOOM_PG_DSN."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import steps_pg
from server.memory.app import run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.store import label_sets_pg, run_reads_pg
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ORG = "acme"
BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))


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


async def _residue() -> tuple[int, int]:
    """The label sets and run reads a census of P1's erasure counts."""
    held = await steps_pg.pg_residue(ORG, "user_id", "P1", spellings=["p1"])
    return held["pg:loom.label_sets"], held[f"pg:{steps_pg._RUN_READS}"]


async def test_a_user_erasure_takes_each_form_of_the_persons_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _authority(monkeypatch) as admin:
        for set_id, entries in (
            (1, ["user:p1"]),
            (2, ["r1#0", "user:P1/sa:x"]),
            (3, ["user:p10/sa:x"]),
            (4, ["r1#0"]),
        ):
            await label_sets_pg.insert_set(ORG, "c~derived", set_id, entries, actor="sa:x")
        ident = run_reads.Ident(actor="sa:x")
        # A bot's read of a row labelled for P1 names P1 among its subjects.
        await run_reads_pg.insert(
            [
                run_reads._row(ORG, "run:x0", "read", "user:p1/sa:x", 0, "user:p1", BOT, ident),
                run_reads._row(ORG, "run:x1", "read", "r1", 0, "", BOT, ident),
            ]
        )
        assert await _residue() == (2, 1)
        assert await steps_pg.delete_pg_label_sets_by_user(ORG, "P1") == 2
        await steps_pg.delete_pg_run_reads_by_user(ORG, "P1", ["p1"])
        assert await _residue() == (0, 0)
        kept = "SELECT array_agg(label_set_id ORDER BY label_set_id) FROM loom.label_sets"
        assert await admin.fetchval(kept) == [3, 4]
        assert await admin.fetchval("SELECT array_agg(run_key) FROM loom.run_reads") == ["run:x1"]
