"""A labelled write's label state under the Postgres memory authority
(`server.memory.store.label_sets_pg`): `labels.record_write` stores the set under the
target's shadow and each removal entry once, the loader reads the set back, an id past the
signed range included, and an entry a count cleared is made live again by the next write
that relies on it. Runs in a database of its own; needs LOOM_PG_DSN, and LOOM_CH_HOST for
the namespace label state the write reads."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import grant_cache, pg, set_ids
from server.memory.app import labels
from server.memory.domain.labels import LabelSet
from server.settings import settings
from tests.integration import _in_process
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


def _forget() -> None:
    """What this process knows it stored: a later write reads the stores again."""
    labels._known_sets.clear()
    labels._known_removals.clear()


@contextlib.asynccontextmanager
async def _authority(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    import asyncpg

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        _forget()
        admin = await asyncpg.connect(dsn)
        try:
            async with _in_process.stores():
                yield admin
        finally:
            await admin.close()
            await pg.close_pool()
            _forget()


async def test_a_labelled_write_stores_its_set_and_removal_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _authority(monkeypatch) as admin:
        org = unique_org("label-pg")
        label = LabelSet(("r1#0", "r2#0"), ("e1#0:everyone",), "bot", "agent")
        await labels.record_write(org, "c", label, actor="sa:x")
        sets = await admin.fetch(
            "SELECT namespace, label_set_id, input_namespaces, removed FROM loom.label_sets"
            " WHERE org = $1",
            org,
        )
        assert [
            (r["namespace"], set_ids.u64(r["label_set_id"]), list(r["input_namespaces"]))
            for r in sets
        ] == [("c~derived", label.label_set_id, ["r1#0", "r2#0"])]
        assert [r["removed"] for r in sets] == [False]
        removals = await admin.fetch(
            "SELECT namespace, removed_namespace, incarnation, rule, cleared"
            " FROM loom.label_removals WHERE org = $1",
            org,
        )
        assert [tuple(r) for r in removals] == [("c", "e1", 0, "everyone", False)]

        _forget()
        await labels.record_write(org, "c", label, actor="sa:x")  # the summary holds it live
        assert await admin.fetchval("SELECT count(*) FROM loom.label_sets WHERE org = $1", org) == 1
        count = "SELECT count(*) FROM loom.label_removals WHERE org = $1"
        assert await admin.fetchval(count, org) == 1
        loaded = await namespace_labels.shadow_sets(org, ["c~derived"])
        assert loaded["c~derived"].sets == ((label.label_set_id, ("r1#0", "r2#0")),)


async def test_a_set_id_past_the_signed_range_reads_back_unsigned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = next((f"r{i}#0",) for i in range(256) if set_ids.set_id((f"r{i}#0",)) >= 2**63)
    async with _authority(monkeypatch) as admin:
        org = unique_org("label-pg")
        label = LabelSet(entries, (), "bot", "agent")
        await labels.record_write(org, "c", label, actor="sa:x")
        stored = await admin.fetchval(
            "SELECT label_set_id FROM loom.label_sets WHERE org = $1", org
        )
        assert stored < 0 and set_ids.u64(stored) == label.label_set_id
        loaded = await namespace_labels.shadow_sets(org, ["c~derived"])
        assert loaded["c~derived"].sets == ((label.label_set_id, entries),)


async def test_an_entry_a_count_cleared_is_live_again_after_the_next_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _authority(monkeypatch) as admin:
        org = unique_org("label-pg")
        label = LabelSet((), ("e1#0:everyone",), "bot", "agent")
        await labels.record_write(org, "c", label, actor="sa:x")
        # A count that clears an entry moves the summary's watermark.
        await admin.execute("UPDATE loom.label_removals SET cleared = true WHERE org = $1", org)
        await grant_cache.changed(org, kind=namespace_labels.REMOVALS)
        assert await namespace_labels.live_removals(org, "c") == frozenset()

        await labels.record_write(org, "c", label, actor="sa:x")
        cleared = "SELECT cleared FROM loom.label_removals WHERE org = $1"
        assert await admin.fetchval(cleared, org) is False
        live = await namespace_labels.live_removals(org, "c")
        assert live == frozenset({("e1", 0, "everyone")})
