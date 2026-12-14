"""Postgres's erasure ledger as the readers' fences read it under the Postgres authority
(`pg_ledger.unfinished_since`, `unfinished_reaching`, `open_namespace_erasures`): the rows
each returns, the index `erasure_ledger_unfinished` each statement reads among an org's
many completed rows, and a saga run again reopening a row the recovery worker abandoned.
Each test runs in a database of its own (`own_database`); needs only LOOM_PG_DSN."""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import pg_ledger
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ORG, NS = "o", "team"
_INSERT = (
    "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, requested_at, "
    "completed_at, abandoned_at) VALUES ($1, $2, $3, $4, $5, $6, $7)"
)
_LIST = json.dumps({"namespaces": [NS], "external": True})
_SESSION = json.dumps({"namespace": NS, "session_id": "s"})


@contextlib.asynccontextmanager
async def _ledger(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The server's Postgres pool on a migrated database of this test's own, and an admin
    connection to it."""
    import asyncpg

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        admin = await asyncpg.connect(dsn)
        try:
            yield admin
        finally:
            await admin.close()
            await pg.close_pool()


async def test_the_fences_read_the_open_rows_and_those_completed_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    since = datetime.now(UTC) - timedelta(hours=1)
    before, after = since - timedelta(days=1), since + timedelta(minutes=10)
    rows = {
        "open": (ORG, "namespace", NS, None, None),
        "other": (ORG, "namespace", "other", None, None),
        "done_before": (ORG, "namespace", NS, before, None),
        "done_after": (ORG, "namespace", NS, after, None),
        "abandoned": (ORG, "namespace", NS, None, before),
        "u1": (ORG, "user_id", "u1", None, None),
        "u2": (ORG, "user_id", "u2", None, None),
        "list": (ORG, "namespace_list", _LIST, None, None),
        "session": (ORG, "session", _SESSION, None, None),
        "other_org": ("p", "namespace", NS, None, None),
    }
    ids = {name: uuid.uuid4() for name in rows}
    async with _ledger(monkeypatch) as admin:
        for name, (org, scope_type, value, completed, abandoned) in rows.items():
            await admin.execute(
                _INSERT, org, ids[name], scope_type, value, before, completed, abandoned
            )
        named = {str(v): k for k, v in ids.items()}

        found = await pg_ledger.unfinished_since(ORG, since, None)
        assert {named[r["erasure_id"]]: r["state"] for r in found} == {
            "open": "in_progress",
            "other": "in_progress",
            "done_after": "completed",
            "abandoned": "failed",
            "u1": "in_progress",
            "u2": "in_progress",
            "list": "in_progress",
        }
        assert all(
            (r["scope_type"], r["scope_value"]) == rows[named[r["erasure_id"]]][1:3] for r in found
        )
        assert len(await pg_ledger.unfinished_since(ORG, since, 1)) == 1

        async def reaching(user_id: str | None, *, skip_abandoned: bool) -> list[tuple[str, str]]:
            found = await pg_ledger.unfinished_reaching(
                ORG, NS, user_id, since, skip_abandoned=skip_abandoned
            )
            return sorted((r["scope_type"], r["scope_value"]) for r in found)

        own, listed = ("namespace", NS), ("namespace_list", _LIST)
        u1, u2 = ("user_id", "u1"), ("user_id", "u2")
        # The open row, the one completed since and the abandoned one.
        assert await reaching(None, skip_abandoned=False) == sorted([own] * 3 + [listed, u1, u2])
        assert await reaching("u1", skip_abandoned=True) == sorted([own] * 2 + [listed, u1])
        assert await reaching("", skip_abandoned=True) == sorted([own] * 2 + [listed])

        open_scopes = await pg_ledger.open_namespace_erasures(ORG)
        assert sorted((r["scope_type"], r["scope_value"]) for r in open_scopes) == sorted(
            [own, ("namespace", "other"), listed]
        )


def _index_names(plan: dict[str, Any]) -> set[str]:
    names = {plan["Index Name"]} if "Index Name" in plan else set()
    for child in plan.get("Plans", []):
        names |= _index_names(child)
    return names


async def test_each_fence_reads_the_unfinished_index_among_many_completed_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    since = datetime.now(UTC) - timedelta(hours=1)
    async with _ledger(monkeypatch) as admin:
        assert await admin.fetchval(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'loom' "
            "AND indexname = 'erasure_ledger_unfinished'"
        ) == (
            "CREATE INDEX erasure_ledger_unfinished ON loom.erasure_ledger "
            "USING btree (org, completed_at)"
        )
        # A year of an org's completed erasures, a few open ones, and another org's.
        for org in (ORG, "p"):
            await admin.execute(
                "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, "
                "requested_at, completed_at) SELECT $1, gen_random_uuid(), 'user_id', 'u' || g, "
                "now() - interval '1 year', now() - interval '1 day' - g * interval '1 minute' "
                "FROM generate_series(1, 5000) g",
                org,
            )
        for scope_type, value in (("namespace", NS), ("user_id", "u1"), ("namespace_list", _LIST)):
            await admin.execute(_INSERT, ORG, uuid.uuid4(), scope_type, value, since, None, None)
        await admin.execute("ANALYZE loom.erasure_ledger")

        plans: list[set[str]] = []
        real = pg.fetch

        async def fetch(sql: str, *args: Any) -> list[Any]:
            raw = await admin.fetchval(f"EXPLAIN (FORMAT JSON) {sql}", *args)
            plans.append(_index_names(json.loads(raw)[0]["Plan"]))
            return await real(sql, *args)

        monkeypatch.setattr(pg, "fetch", fetch)
        assert len(await pg_ledger.unfinished_since(ORG, since, None)) == 3
        assert len(await pg_ledger.unfinished_since(ORG, since, 1)) == 1
        assert (
            len(await pg_ledger.unfinished_reaching(ORG, NS, None, since, skip_abandoned=False))
            == 3
        )
        assert len(await pg_ledger.open_namespace_erasures(ORG)) == 2
        assert plans == [{"erasure_ledger_unfinished"}] * 4


async def test_a_saga_run_again_reopens_its_abandoned_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    erasure_id = uuid.uuid4()
    row = {
        "org": ORG,
        "id": erasure_id,
        "scope_type": "namespace",
        "scope_value": NS,
        "purge": True,
        "requester": "ops",
        "urgency": "normal",
        "requested_at": requested,
        "mirror_marked": False,
    }
    stored = {
        **row,
        "pg_steps": [],
        "completed_at": None,
        "abandoned_at": None,
    }
    sql = "SELECT * FROM loom.erasure_ledger WHERE org = $1 AND id = $2"

    async def fenced() -> list[dict[str, Any]]:
        return await pg_ledger.unfinished_reaching(ORG, NS, "", requested, skip_abandoned=True)

    async with _ledger(monkeypatch) as admin:
        await pg_ledger.record(row)
        abandoned_at, completed_at = (
            requested + timedelta(minutes=5),
            requested + timedelta(minutes=9),
        )
        await pg_ledger.abandon(ORG, str(erasure_id), abandoned_at)
        assert dict(await admin.fetchrow(sql, ORG, erasure_id)) == {
            **stored,
            "abandoned_at": abandoned_at,
        }
        assert await pg_ledger.open_namespace_erasures(ORG) == []
        assert await fenced() == []

        # `loom erasure-re-verify --resume` runs the saga again, which records its row.
        await pg_ledger.record(row)
        assert dict(await admin.fetchrow(sql, ORG, erasure_id)) == stored
        assert await pg_ledger.open_namespace_erasures(ORG) == [
            {"scope_type": "namespace", "scope_value": NS}
        ]
        assert await fenced() == [{"scope_type": "namespace", "scope_value": NS}]

        await pg_ledger.complete(ORG, str(erasure_id), completed_at)
        await pg_ledger.record(row)  # a completed row stays completed
        assert dict(await admin.fetchrow(sql, ORG, erasure_id)) == {
            **stored,
            "completed_at": completed_at,
        }
