"""Deleting an org (docs/architecture/cells.md, "Deleting an org"): org.delete on the first
cell and with no router; the router's deleted post; what the deletion does to each table;
and the org_delete job's steps, on a fake store. The statements run against real stores in
tests/integration/test_org_directory_pg.py (a cell) and
tests/integration/test_org_owner_claims_ch.py (no router)."""

from __future__ import annotations

import asyncio
import copy
import functools
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.auth import local_orgs, org_claims, tenancy
from server.core import (
    authority_copy,
    control_state,
    instances,
    org_registry,
    pg,
    pg_control_state,
    replicas,
    rmt_carry,
)
from server.core import ch as core_ch
from server.core.errors import (
    BackendTimeoutError,
    BackendUnavailableError,
    OrgNameRetiredError,
    OrgRegistryRequiredError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
    caller_text,
)
from server.core.paths import MIGRATIONS_DIR
from server.erasure.app import org_delete, org_delete_content
from server.erasure.store import mutations, org_deletions, org_scope
from server.erasure.store.mutations import MutationFailed, MutationStillRunning
from server.erasure.store.org_deletions import Deletion
from server.identity.api.models_org import OrgDeleteInput
from server.identity.app import orgs as handlers
from server.identity.store import org_replica
from server.knowledge.app import legal_holds
from server.knowledge.app.mcp_worker_credentials import CleanupIncomplete, CleanupProgressed
from server.operations.base import Role
from server.router.org_routes import OrgRoutes
from server.settings import settings
from tests.unit._pg_tables import migrated_sql
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, run
from tests.unit.clickhouse_local import ddl as ddl_of
from tests.unit.clock_fake import ManualClock, idle_time, needs_session_loop
from tests.unit.principals import acting_as, principal
from tests.unit.schema_ddl import columns, tables
from tests.unit.test_ch_replica_bound_retry import _client
from tests.unit.test_decision_moves import _Control
from tests.unit.test_org_suspension import _Reads, _Suspending, _Table
from tests.unit.test_org_suspension import local as local
from tests.unit.test_org_suspension import router_directory as router_directory
from tests.unit.test_org_suspension import table as table

ADMIN = principal(Role.PLATFORM_ADMIN, org="ops")


# -- what the deletion does to each table ----------------------------------------------------


def _ch_tables() -> dict[str, bool]:
    """Every `loom.*` table of the schema dump, and whether it has an `org` column."""
    return {f"loom.{t}": "org" in columns(t) for t in tables()}


def test_every_clickhouse_table_has_an_org_scope_class() -> None:
    found = _ch_tables()
    named = (
        org_scope.ORG_KEPT.keys()
        | org_scope.ORG_STEP.keys()
        | org_scope.ORG_DERIVED.keys()
        | org_scope.ORG_LESS.keys()
    )
    assert not named - found.keys(), "a class names a table the schema does not hold"
    # An org-keyed table is class `org` by default; an org-less one needs its class.
    org_less = {t for t, keyed in found.items() if not keyed}
    assert org_less - org_scope.ORG_STEP.keys() == set(org_scope.ORG_LESS)
    assert not set(org_scope.ORG_LESS) & {t for t, keyed in found.items() if keyed}
    for table_name in org_scope.ORG_KEPT.keys() | org_scope.ORG_DERIVED.keys():
        assert found[table_name], table_name
    for reason in [*org_scope.ORG_KEPT.values(), *org_scope.ORG_DERIVED.values()]:
        assert len(reason) >= 20, reason
    for kind, reason in org_scope.ORG_LESS.values():
        assert kind in ("expiry", "deployment", "dropped") and len(reason) >= 20, reason


def test_the_org_less_tables_named_by_the_design_keep_their_class() -> None:
    assert org_scope.ORG_LESS["loom.scim_users"][0] == "deployment"
    assert org_scope.ORG_LESS["loom.namespace_write_keys"][0] == "dropped"
    assert org_scope.ORG_LESS["loom.revoked_tokens"][0] == "expiry"
    # The audit trail and the tombstone outlive the org.
    assert {"loom.audit_log", "loom.org_directory", "loom.org_deletions"} <= set(org_scope.ORG_KEPT)


def _pg_tables() -> dict[str, list[str]]:
    """Every Postgres table and its primary key's columns."""
    out: dict[str, list[str]] = {}
    for name, body in re.findall(
        r"CREATE (?:UNLOGGED )?TABLE IF NOT EXISTS (loom\.\w+) \((.*?)\n\)[^;\n]*;",
        migrated_sql(),
        re.S,
    ):
        key = re.search(r"PRIMARY KEY \(([^)]*)\)", body)
        inline = re.findall(r"^\s*(\w+) [^,\n]*PRIMARY KEY", body, re.M)
        cols = [c.strip() for c in key.group(1).split(",")] if key else inline
        out[name] = cols if re.search(r"^\s*org ", body, re.M) else []
    return out


def test_every_org_keyed_postgres_table_has_an_org_scope_class() -> None:
    keyed = {t: pk for t, pk in _pg_tables().items() if pk}
    batches = {b.table: b for b in org_scope.PG_ORG_BATCHES}
    classes = [
        set(batches),
        set(org_scope.PG_ORG_KEPT),
        {org_scope.PG_ORG_PUBLISHED},
        set(org_scope.CONTENT_KEY_TABLES),
        set(org_scope.PG_ORG_CONTENT),
    ]
    assert set().union(*classes) == set(keyed)
    assert sum(len(c) for c in classes) == len(keyed), "a table has two classes"
    for reason in (*org_scope.PG_ORG_KEPT.values(), *org_scope.PG_ORG_CONTENT.values()):
        assert len(reason) >= 20, reason
    # A batch walks its table's primary key in order: org, then the batch's keys.
    for name, batch in batches.items():
        assert keyed[name] == ["org", *(k for k, _ in batch.keys)], name


def test_a_batch_reads_one_org_in_key_order_past_its_cursor() -> None:
    deliveries = org_scope.PG_ORG_BATCHES[0]
    first = org_scope._batch_sql(deliveries, None)
    assert "WHERE org = $1 ORDER BY org, namespace, seq LIMIT $2" in first
    assert "make_interval(secs => greatest(left_s, 0) + $3)" in first
    after = org_scope._batch_sql(deliveries, ["ns", "7"])
    assert "(namespace, seq) > ($3::text::text, $4::text::bigint)" in after
    assert "+ $5)" in after  # the insert bound follows the cursor
    # Only the journal, partitioned by time, compares its cursor with a subquery's row.
    for batch in org_scope.PG_ORG_BATCHES:
        if batch.keys:
            picked = org_scope._next_keys(batch, ["x"] * len(batch.keys))
            subquery = batch.table == "loom.memory_journal"
            assert ("> (SELECT $3::text::" in picked) == subquery, batch.table
    fences = next(b for b in org_scope.PG_ORG_BATCHES if not b.keys)
    assert "DELETE FROM loom.idempotency_fences WHERE org = $1" in org_scope._batch_sql(
        fences, None
    )


def test_a_deliveries_batch_moves_the_audit_row_of_the_journal_row_each_points_at() -> None:
    """No foreign key deletes a delivery with its revision: the deliveries' own batch does,
    first, and each one owing its audit row moves the row its journal row holds to the
    outbox."""
    deliveries = org_scope.PG_ORG_BATCHES[0]
    assert deliveries.table == "loom.memory_deliveries" and deliveries.leased
    sql = org_scope._batch_sql(deliveries, ["ns", "7"])
    assert "DELETE FROM loom.memory_deliveries d USING batch b" in sql
    assert "j.payload->'audit' AS audit" in sql
    assert (
        "LEFT JOIN loom.memory_journal j ON (j.org, j.namespace, j.seq, j.committed_at) "
        "= (gone.org, gone.namespace, gone.seq, gone.committed_at)"
    ) in sql
    assert "INSERT INTO loom.audit_outbox" in sql
    assert "+ $5)" in sql  # the insert bound follows the cursor


async def test_a_journal_batch_locks_its_rows_before_it_deletes_them() -> None:
    """A partition drop copies a late-stamped journal row of any org forward under a share
    lock on it, in key order: the journal's batch locks the rows it deletes first, in that
    order, so no copy lands behind the walk. Every other batch sends its delete alone."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    class _Conn:
        async def execute(self, sql: str, *args: Any) -> None:
            sent.append((sql, args))

        async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
            sent.append((sql, args))
            return {"n": 0, "left_s": None, "last": None}

    journal = next(b for b in org_scope.PG_ORG_BATCHES if b.table == "loom.memory_journal")
    after = ["ns", "7", "2030-01-01 00:00:00+00"]
    await org_scope.delete_pg_batch(_Conn(), "o", journal, after, 10)
    [(lock, lock_args), (delete, delete_args)] = sent
    assert lock == (
        "SELECT count(*) FROM (SELECT namespace, seq, committed_at FROM loom.memory_journal "
        "WHERE org = $1 AND (namespace, seq, committed_at) > (SELECT $3::text::text, "
        "$4::text::bigint, $5::text::timestamptz) ORDER BY org, namespace, seq, committed_at "
        "LIMIT $2 FOR UPDATE) k"
    )
    assert delete == org_scope._batch_sql(journal, after)
    assert lock_args == delete_args == ("o", 10, *after)
    sent.clear()
    for batch in org_scope.PG_ORG_BATCHES:
        if batch.table != "loom.memory_journal":
            await org_scope.delete_pg_batch(_Conn(), "o", batch, None, 10)
    assert len(sent) == len(org_scope.PG_ORG_BATCHES) - 1


async def test_the_registry_batch_marks_the_org_changed_when_it_deleted_rows() -> None:
    """A process drops a deleted org's repository entries, fetch tokens included, at its
    next registry read, which reads only the orgs marked since its last."""
    from server.core import pg_code_repos

    class Conn:
        def __init__(self, n: int) -> None:
            self.n = n
            self.sent: list[tuple[str, tuple[Any, ...]]] = []

        async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
            self.sent.append((sql, args))
            return {"n": self.n, "left_s": None, "last": None}

        async def execute(self, sql: str, *args: Any) -> None:
            self.sent.append((sql, args))

    (registry,) = [b for b in org_scope.PG_ORG_BATCHES if b.table == pg_code_repos.TABLE]
    deleted = Conn(2)
    await org_scope.delete_pg_batch(deleted, "acme", registry, None, 100)
    (_, (lock, _), (change, args)) = deleted.sent
    assert lock == pg_code_repos._CHANGE_LOCK
    assert change.startswith("INSERT INTO loom.code_repos_changes") and args == (["acme"],)
    for conn, batch in ((Conn(0), registry), (Conn(2), org_scope.PG_ORG_BATCHES[0])):
        await org_scope.delete_pg_batch(conn, "acme", batch, None, 100)
        assert len(conn.sent) == 1, batch.table


async def test_the_key_batches_mark_the_org_and_count_the_key_tables_deletes() -> None:
    """The batches of keys under the org's wraps, the content keys' and the content shards',
    mark the org, as every transaction that deletes keys does, and run before the retirement
    row's, so no key row outlives its wrap; the retirement row's batch, whose delete deletes
    the org's wraps, and the answer keys' batch count a delete on their table of keys, so
    the `key_tables_rewrite` worker drops the org's rows from those tables' files. A batch
    that deleted nothing does neither."""
    from server.core import content_keys
    from server.erasure.store import key_tables

    class Conn:
        def __init__(self, n: int) -> None:
            self.n = n
            self.sent: list[tuple[str, tuple[Any, ...]]] = []

        async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
            self.sent.append((sql, args))
            return {"n": self.n, "left_s": None, "last": None}

        async def execute(self, sql: str, *args: Any) -> None:
            self.sent.append((sql, args))

        async def fetchval(self, sql: str, *args: Any) -> int:
            self.sent.append((sql, args))
            return 1

    batches = {b.table: b for b in org_scope.PG_ORG_BATCHES}
    order = list(batches)
    # The content shards' keys go at the content key step, before every batch.
    shards = set(org_scope.CONTENT_KEY_TABLES)
    retired = [t.table for t in content_keys.RETIRED_KEY_TABLES]
    assert shards >= {*retired, *content_keys.HOLD_WRAPPED_TABLES} - {"loom.content_speaker_keys"}
    under_wraps = ["loom.content_keys", *(t for t in retired if t not in shards)]
    for name in under_wraps:
        assert order.index(name) < order.index("loom.content_key_retirements"), name
    assert order.index("loom.content_key_retirements") < order.index(key_tables.WRAPS)
    expected = {
        **{name: (content_keys._MARK, ("acme", [])) for name in under_wraps},
        key_tables.WRAPS: (key_tables._COUNT_DELETE, (key_tables.WRAPS,)),
        key_tables.ANSWER_KEYS: (key_tables._COUNT_DELETE, (key_tables.ANSWER_KEYS,)),
        "loom.content_key_retirements": (key_tables._COUNT_DELETE, (key_tables.WRAPS,)),
    }
    for name, sent in expected.items():
        deleted, none = Conn(2), Conn(0)
        await org_scope.delete_pg_batch(deleted, "acme", batches[name], None, 100)
        await org_scope.delete_pg_batch(none, "acme", batches[name], None, 100)
        assert deleted.sent[1:] == ([sent] if sent else []), name
        assert len(none.sent) == 1, name


def test_the_batch_moves_audit_rows_by_the_deliveries_audit_bit() -> None:
    from server.memory.store import pg_memory

    assert org_scope.AUDIT_ROW == pg_memory.AUDIT_ROW


def test_the_deletion_migration_is_the_file_that_adds_its_columns() -> None:
    path = MIGRATIONS_DIR / f"{local_orgs.DELETE_MIGRATION}_org_deletion.sql"
    text = path.read_text()
    assert "ADD COLUMN IF NOT EXISTS deleting_at" in text
    assert "CREATE TABLE IF NOT EXISTS loom.org_deletions" in text


# -- org.delete on the first cell --------------------------------------------------------------


async def _no_holds(org: str) -> list[tuple[str, str]]:
    return []


class _Deleting(_Suspending):
    """The router's routes, with org.delete as the router answers it (`router.orgs.delete`):
    one call suspends the org and schedules its deletion, `immediate` or a call past its
    `delete_after` moves it to `deleting`, a resend answers the row as it is, a reissue
    replaces only the receipt's hash, a call that would write a row at another version
    than the one it names is refused, and a reactivation cancels the schedule."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict[str, Any]] = []

    def _answer(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "delete_after": None,
            "delete_requested_by": "",
            "delete_reason": "",
            "delete_receipt_sha256": None,
            **super()._answer(row),
        }

    def _update(self, body: dict[str, Any]) -> dict[str, Any]:
        if body.get("state") == "active":
            self.rows[body["name"]].update(
                delete_after=None,
                delete_requested_by="",
                delete_reason="",
                delete_receipt_sha256=None,
            )
        return super()._update(body)

    async def ask(self, org: str, what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        if path.endswith("/orgs/delete"):
            body = kw["json"]
            self.sent.append(body)
            row = self.rows[body["name"]]
            after = row.get("delete_after")
            past = row["state"] == "suspended" and after is not None
            past = past and datetime.fromisoformat(after) <= datetime.now(UTC)
            retired = row["state"] in ("deleting", "deleted")
            stale = body["version"] not in (None, row["version"])
            if body["reissue"]:
                if stale:
                    raise PreconditionFailedError("stale", reason="version")
                row["delete_receipt_sha256"] = body["delete_receipt_sha256"]
                row["version"] += 1
                return self._answer(row)
            if not past and (retired or body["due"] or (after and not body["immediate"])):
                return self._answer(row)
            if stale:
                raise PreconditionFailedError("stale", reason="version")
            if after is None:
                row.update(
                    delete_requested_by=body["actor"],
                    delete_reason=body["reason"],
                    delete_receipt_sha256=body["delete_receipt_sha256"] or None,
                )
            if past or body["immediate"]:
                row.update(state="deleting", deleting_at=self.now.isoformat())
            else:
                at = datetime.now(UTC) + timedelta(seconds=body["grace_s"])
                row.update(state="suspended", delete_after=at.isoformat())
                row["suspended_at"] = row.get("suspended_at") or self.now.isoformat()
            row["version"] += 1
            return self._answer(row)
        return await super().ask(org, what, method, path, **kw)


@pytest.fixture
def first_cell(
    router_directory: _Suspending, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_Deleting]:
    fake = _Deleting()
    fake.rows = router_directory.rows
    monkeypatch.setattr(tenancy, "ask_router", fake.ask)

    async def _required() -> org_replica.RegistryState:
        return org_replica.RegistryState(datetime.now(UTC), None)

    monkeypatch.setattr(org_replica, "registry_state", _required)
    monkeypatch.setattr(legal_holds, "active_in_org", _no_holds)
    yield fake


async def _suspended(first_cell: _Deleting) -> None:
    from server.identity.api.models_org import OrgCreateInput, OrgUpdateInput

    await handlers.handle_create(OrgCreateInput(name="acme"))
    await handlers.handle_update(OrgUpdateInput(name="acme", version=1, state="suspended"))


async def test_org_delete_asks_the_router_with_the_grace_and_the_reason(
    first_cell: _Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.observability import audit

    emitted: list[str] = []

    async def _emit(action: str, **_: Any) -> None:
        emitted.append(action)

    monkeypatch.setattr(audit, "emit", _emit)
    monkeypatch.setattr(settings, "org_delete_grace_days", 30)
    with acting_as(ADMIN):
        await _suspended(first_cell)
        row = await handlers.handle_delete(
            OrgDeleteInput(name="acme", immediate=True, reason="  legal request ")
        )
        assert row.state == "deleting"
        sent = first_cell.sent[-1]
        assert sent == {
            "name": "acme",
            "actor": sent["actor"],
            "grace_s": 30 * 86400,
            "immediate": True,
            "reason": "legal request",
            "delete_receipt_sha256": sent["delete_receipt_sha256"],
            "due": False,
            "reissue": False,
            "version": None,
        }
        assert sent["delete_receipt_sha256"] == hashlib.sha256(row.receipt.encode()).hexdigest()
        # A resend answers the deletion under way with no receipt: the first one stays.
        again = await handlers.handle_delete(OrgDeleteInput(name="acme"))
        assert again.state == "deleting" and again.receipt == ""
        # Only an asked reissue answers a new one, in place of the first.
        with pytest.raises(ValidationError, match="takes no immediate or reason"):
            await handlers.handle_delete(
                OrgDeleteInput(name="acme", reissue_receipt=True, reason="lost")
            )
        new = await handlers.handle_delete(OrgDeleteInput(name="acme", reissue_receipt=True))
        assert new.state == "deleting" and len(new.receipt) == 64 and new.receipt != row.receipt
        sent = first_cell.sent[-1]
        assert sent["reissue"] is True
        assert sent["delete_receipt_sha256"] == hashlib.sha256(new.receipt.encode()).hexdigest()
    # The router writes the deletion's audit row; the cell writes none, resend or not.
    assert emitted == []


async def test_an_immediate_delete_states_its_reason(first_cell: _Deleting) -> None:
    with acting_as(ADMIN):
        await _suspended(first_cell)
        with pytest.raises(ValidationError, match="reason"):
            await handlers.handle_delete(OrgDeleteInput(name="acme", immediate=True, reason=" "))
    assert not first_cell.sent


async def test_org_delete_waits_for_the_cells_registry_to_be_required(
    first_cell: _Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _not_required() -> org_replica.RegistryState:
        return org_replica.RegistryState(None, None)

    with acting_as(ADMIN):
        await _suspended(first_cell)
    monkeypatch.setattr(org_replica, "registry_state", _not_required)
    with acting_as(ADMIN), pytest.raises(OrgRegistryRequiredError):
        await handlers.handle_delete(OrgDeleteInput(name="acme"))
    assert not first_cell.sent


async def test_the_routers_refusals_reach_the_caller_by_code() -> None:
    with pytest.raises(OrgNameRetiredError):
        tenancy._raise_router_refusal("acme", 409, {"code": "ORG_NAME_RETIRED", "error": "x"}, None)


def test_the_router_routes_of_a_deletion_check_their_bodies() -> None:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    # Each body here is refused before the cell's credential is read.
    routes = OrgRoutes(None, lambda _cell: "")  # type: ignore[arg-type]
    at = "/cells/v1/cells/{cell}/orgs"
    client = TestClient(
        Starlette(
            routes=[
                Route(f"{at}/delete", routes.delete, methods=["POST"]),
                Route(f"{at}/deleted", routes.deleted, methods=["POST"]),
            ]
        )
    )
    body = {
        "name": "acme",
        "actor": "a",
        "grace_s": 0,
        "immediate": False,
        "reason": "",
        "delete_receipt_sha256": "",
        "due": False,
        "reissue": False,
        "version": None,
    }
    url = "/cells/v1/cells/eu-1/orgs"
    r = client.post(f"{url}/delete", json={k: v for k, v in body.items() if k != "reason"})
    assert r.status_code == 400 and "reason" in r.json()["error"]
    # The version is always sent: null, or the version the caller read.
    r = client.post(f"{url}/delete", json={k: v for k, v in body.items() if k != "version"})
    assert (r.status_code, r.json()["error"]) == (
        400,
        "a delete names actor, delete_receipt_sha256, due, grace_s, immediate, name, reason, "
        "reissue, version",
    )
    refusal = (400, "a delete's version is null or a positive integer")
    for bad in (0, "2", 1.5, True):
        r = client.post(f"{url}/delete", json={**body, "version": bad})
        assert (r.status_code, r.json()["error"]) == refusal, bad
    r = client.post(f"{url}/delete", json={**body, "grace_s": 1.5})
    assert r.status_code == 400 and "grace_s" in r.json()["error"]
    r = client.post(f"{url}/delete", json={**body, "due": "yes"})
    assert r.status_code == 400 and "due" in r.json()["error"]
    r = client.post(f"{url}/delete", json={**body, "delete_receipt_sha256": "ab"})
    assert r.status_code == 400 and "SHA-256" in r.json()["error"]
    # A reissue is a boolean, carries a receipt, and has no immediate or due.
    receipt = {"delete_receipt_sha256": "ab" * 32}
    for bad in (
        {"reissue": "yes"},
        {"reissue": True},
        {"reissue": True, "due": True, **receipt},
        {"reissue": True, "immediate": True, "reason": "x", **receipt},
    ):
        r = client.post(f"{url}/delete", json={**body, **bad})
        assert r.status_code == 400 and "reissue" in r.json()["error"], bad
    r = client.post(f"{url}/delete", json={**body, "immediate": True, "reason": " "})
    assert (r.status_code, r.json()["code"]) == (400, "VALIDATION_FAILED")
    for bad in ({}, {"org": "acme", "extra": 1}, {"org": "-"}, {"org": 7}):
        r = client.post(f"{url}/deleted", json=bad)
        assert r.status_code == 400 and "names its org" in r.json()["error"]


# -- org.delete with no router -------------------------------------------------------------------


def _suspend(table: _Table, *, days_ago: float = 40) -> None:
    table.row.update(
        state="suspended",
        suspended_at=local_orgs._now() - timedelta(days=days_ago),
    )


@pytest.fixture
def deleting(table: _Table, monkeypatch: pytest.MonkeyPatch) -> _Table:
    monkeypatch.setattr(instances, "every_live_replica_at", lambda m: True)
    inserted: list[dict[str, Any]] = []

    class _Client:
        async def insert(self, name: str, rows: list[dict[str, Any]]) -> None:
            inserted.extend(rows)
            table.row = dict(rows[-1])

    monkeypatch.setattr(local_orgs, "get_client", lambda: _Client())
    monkeypatch.setattr(legal_holds, "active_in_org", _no_holds)
    return table


async def test_with_no_router_one_call_suspends_the_org_and_schedules_its_deletion(
    deleting: _Table,
) -> None:
    row = await local_orgs.delete(
        "acme", "admin", grace_s=30 * 86400, reason="moving off", receipt_sha256="ab" * 32
    )
    assert row["state"] == "suspended" and row["suspended_at"]
    kept = deleting.row
    assert kept["delete_after"] - kept["updated_at"] == timedelta(days=30)
    assert (row["delete_requested_by"], row["delete_reason"]) == ("admin", "moving off")
    assert row["delete_receipt_sha256"] == "ab" * 32 and not row["deleting_at"]
    assert deleting.audited[-1] == {
        "immediate": False,
        "reason": "moving off",
        "delete_after": row["delete_after"],
    }
    # The job's call before `delete_after` changes nothing.
    again = await local_orgs.delete("acme", "worker:org_delete", grace_s=0, due=True)
    assert again["version"] == row["version"]
    # A resend changes nothing: the first call's facts, schedule and receipt stay.
    again = await local_orgs.delete("acme", "other", grace_s=0, receipt_sha256="cd" * 32)
    assert again["version"] == row["version"] and again["delete_receipt_sha256"] == "ab" * 32
    # A reissue writes only its new receipt's hash.
    again = await local_orgs.delete(
        "acme", "other", grace_s=0, receipt_sha256="cd" * 32, reissue=True
    )
    assert again["version"] == row["version"] + 1 and deleting.audited[-1] == {}
    assert again["delete_receipt_sha256"] == "cd" * 32
    assert (again["delete_requested_by"], again["delete_after"]) == ("admin", row["delete_after"])
    # Once `delete_after` has passed, the job's call moves it to deleting.
    deleting.row["delete_after"] = local_orgs._now() - timedelta(seconds=1)
    moved = await local_orgs.delete("acme", "worker:org_delete", grace_s=0, due=True)
    assert moved["state"] == "deleting" and moved["deleting_at"]
    assert moved["delete_requested_by"] == "admin"
    assert (deleting.actions[-1], deleting.audited[-1]) == ("deleting", {})


async def test_with_no_router_an_immediate_delete_moves_an_active_org_to_deleting(
    deleting: _Table,
) -> None:
    row = await local_orgs.delete("acme", "admin", grace_s=86400, immediate=True, reason="x")
    assert row["state"] == "deleting" and row["delete_after"] is None
    assert deleting.audited[-1] == {"immediate": True, "reason": "x"}
    # A platform admin's immediate call starts a scheduled deletion too.
    deleting.row.update(state="suspended", delete_after=local_orgs._now() + timedelta(days=9))
    row = await local_orgs.delete("acme", "admin", grace_s=86400, immediate=True, reason="y")
    assert row["state"] == "deleting"


async def test_with_no_router_an_immediate_start_past_delete_after_records_its_reason(
    deleting: _Table,
) -> None:
    """A platform admin's immediate start of an org whose `delete_after` has passed is
    audited as its own start, with the reason it typed; the first call's requester, reason
    and receipt stay."""
    await local_orgs.delete(
        "acme", "admin", grace_s=86400, reason="moving off", receipt_sha256="ab" * 32
    )
    deleting.row["delete_after"] = local_orgs._now() - timedelta(seconds=1)
    row = await local_orgs.delete(
        "acme", "ops", grace_s=86400, immediate=True, reason="legal request"
    )
    assert row["state"] == "deleting" and row["deleting_at"]
    assert (deleting.actions[-1], deleting.audited[-1]) == (
        "delete",
        {"immediate": True, "reason": "legal request"},
    )
    assert (row["delete_requested_by"], row["delete_reason"]) == ("admin", "moving off")
    assert row["delete_receipt_sha256"] == "ab" * 32


async def test_with_no_router_a_delete_naming_another_version_writes_nothing(
    deleting: _Table,
) -> None:
    """A platform admin's start of an org another reactivated since its read is refused,
    as org.update is; a call that would change nothing answers the row as it is."""
    with pytest.raises(PreconditionFailedError) as refused:
        await local_orgs.delete(
            "acme", "admin", grace_s=86400, immediate=True, reason="x", version=2
        )
    assert refused.value.extra["reason"] == "version"
    assert "at version 1, not 2" in str(refused.value)
    assert (deleting.row["state"], deleting.row["version"], deleting.audited) == ("active", 1, [])
    row = await local_orgs.delete(
        "acme", "admin", grace_s=86400, immediate=True, reason="x", version=1
    )
    assert (row["state"], row["version"]) == ("deleting", 2)
    # A resend of the call that landed answers the deletion under way.
    again = await local_orgs.delete(
        "acme", "admin", grace_s=86400, immediate=True, reason="x", version=1
    )
    assert (again["state"], again["version"]) == ("deleting", 2)
    # A reissue writes, so it checks the version too.
    with pytest.raises(PreconditionFailedError) as refused:
        await local_orgs.delete(
            "acme", "admin", grace_s=0, receipt_sha256="cd" * 32, reissue=True, version=1
        )
    assert refused.value.extra["reason"] == "version"
    assert deleting.row["version"] == 2


async def test_with_no_router_a_reactivation_cancels_the_schedule(deleting: _Table) -> None:
    row = await local_orgs.delete("acme", "admin", grace_s=86400, receipt_sha256="ab" * 32)
    back = await local_orgs.update("acme", row["version"], "admin", state="active")
    assert back["state"] == "active" and back["delete_after"] is None
    assert (back["delete_requested_by"], back["delete_reason"]) == ("", "")
    assert back["delete_receipt_sha256"] is None
    # The job's call no longer moves it, and the org has no receipt to reissue.
    moved = await local_orgs.delete("acme", "worker:org_delete", grace_s=0, due=True)
    assert moved["state"] == "active"
    with pytest.raises(PreconditionFailedError) as refused:
        await local_orgs.delete("acme", "admin", grace_s=0, receipt_sha256="cd" * 32, reissue=True)
    assert refused.value.extra["reason"] == "state"


async def test_with_no_router_a_deletion_waits_for_every_replica_to_know_it(
    deleting: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    _suspend(deleting)
    monkeypatch.setattr(
        instances, "every_live_replica_at", lambda m: m < local_orgs.DELETE_MIGRATION
    )
    with pytest.raises(BackendUnavailableError, match="rollout"):
        await local_orgs.delete("acme", "admin", grace_s=0, immediate=False, reason="")
    assert deleting.row["state"] == "suspended"


async def test_with_no_router_a_deleting_org_is_never_active_again_and_its_name_is_retired(
    deleting: _Table,
) -> None:
    _suspend(deleting)
    await local_orgs.delete("acme", "admin", grace_s=0, immediate=True, reason="x")
    version = deleting.row["version"]
    with pytest.raises(PreconditionFailedError) as refused:
        await local_orgs.update("acme", version, "admin", state="active")
    assert refused.value.extra["reason"] == "state"  # no retry at another version helps
    row = await local_orgs.mark_deleted("acme")
    assert (row["state"], row["display_name"], row["request_hash"]) == ("deleted", "", None)
    assert row["deleted_at"] and row["owner_claim_sha256"] is None
    assert (await local_orgs.mark_deleted("acme"))["version"] == row["version"]
    # A resend on the tombstone changes nothing; a reissue writes only a new receipt's hash.
    again = await local_orgs.delete("acme", "admin", grace_s=0, receipt_sha256="cd" * 32)
    assert again["version"] == row["version"]
    again = await local_orgs.delete(
        "acme", "admin", grace_s=0, receipt_sha256="cd" * 32, reissue=True
    )
    assert (again["state"], again["delete_receipt_sha256"]) == ("deleted", "cd" * 32)
    with pytest.raises(OrgNameRetiredError):
        await local_orgs.create(
            "acme", "Acme", "admin", "admin", nonce="", claim_hash=b"\0" * 32, claim_ttl_s=60
        )


async def test_with_no_router_the_close_of_an_org_not_deleting_names_its_state(
    deleting: _Table,
) -> None:
    before = dict(deleting.row)
    with pytest.raises(PreconditionFailedError, match="is active, not deleting") as refused:
        await local_orgs.mark_deleted("acme")
    assert refused.value.extra["reason"] == "state"
    assert deleting.row == before


async def test_with_no_router_org_delete_runs_through_the_handler(
    deleting: _Table, local: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _get(org: str) -> dict[str, Any]:
        return local_orgs.answer(deleting.row)

    monkeypatch.setattr(local_orgs, "get", _get)
    _suspend(deleting)
    with acting_as(ADMIN):
        row = await handlers.handle_delete(OrgDeleteInput(name="acme", immediate=True, reason="x"))
    assert (row.state, row.cell) == ("deleting", "")
    local.states = {"acme": "deleting"}
    org_registry.note_local_change()
    assert await org_registry.work_refused() == ["acme"]


# -- the org_delete job ---------------------------------------------------------------------------


NOW = datetime(2026, 1, 1, tzinfo=UTC)


class _Store:
    """The job's records and the deployment's own record of its orgs, on dicts. A pass works
    on copies of the records, as on rows it read: a change it does not save is lost."""

    def __init__(self) -> None:
        self.states: dict[str, str] = {}
        self.records: dict[str, Deletion] = {}
        self.now = NOW
        self.required = True
        self.saved: list[tuple[str, str]] = []
        self.closed: list[str] = []
        self.d_s = 3600.0  # D, as stop_bound_s answers it
        self.due: list[str] = []  # suspended orgs past their `delete_after`

    async def open_deletions(self) -> tuple[list[str], list[Deletion], list[Deletion]]:
        retired = {o for o, s in self.states.items() if s in ("deleting", "deleted")}
        new = [
            o
            for o in sorted(retired)
            if o not in self.records or self.records[o].step == "cancelled"
        ]
        open_ = [copy.copy(r) for r in self.records.values() if r.completed_at is None]
        return (
            new,
            [r for r in open_ if r.org in retired],
            [r for r in open_ if r.org not in retired],
        )

    async def start(self, org: str, d_s: float) -> Deletion:
        self.records[org] = Deletion(org=org, stop_from=self.now, d_s=d_s, step="wait")
        return copy.copy(self.records[org])

    async def save(self, record: Deletion, conn: Any = None) -> None:
        self.records[record.org] = copy.copy(record)
        self.saved.append((record.org, record.step))

    async def clock(self) -> datetime:
        return self.now

    async def registry_required(self) -> bool:
        return self.required

    async def meter_totals(self, org: str) -> dict[str, dict[str, int]]:
        return {"2026-01-01": {"requests.write": 3}}

    async def org_namespaces(self, org: str) -> list[str]:
        return []

    @functools.cached_property
    def control(self) -> _Control:
        """The control state, whose keys of a decision move's stamp name an org."""
        return _Control()


class _Tables:
    """ClickHouse's org-keyed tables, each org's rows by table."""

    def __init__(self, names: list[str]) -> None:
        self.rows: dict[str, dict[str, int]] = {t: {} for t in names}
        self.deletes: list[tuple[str, list[str]]] = []
        self.running: set[str] = set()
        self.still_running: set[str] = set()
        self.failing: set[str] = set()  # its delete is issued, then keeps failing
        self.after_delete: dict[str, int] = {}  # rows that land in a table after its delete

    async def org_tables(self) -> dict[str, str]:
        return dict.fromkeys(self.rows, "MergeTree")

    async def count_orgs(self, table: str, orgs: list[str]) -> dict[str, int]:
        held = self.rows.get(table, {})
        return {o: held[o] for o in orgs if held.get(o)}

    async def delete_running(self, table: str) -> str | None:
        if table not in self.running:
            return None
        return "Code: 241" if table in self.failing else ""

    async def delete_orgs(self, table: str, engine: str, orgs: list[str], *, wait_s: float) -> None:
        self.deletes.append((table, list(orgs)))
        if table in self.still_running:
            raise MutationStillRunning(table)
        if table in self.failing:
            self.running.add(table)  # ClickHouse keeps the failed mutation and retries it
            raise MutationFailed(table)
        for o in orgs:
            self.rows[table].pop(o, None)
        self.rows[table].update(self.after_delete)


@pytest.fixture
def job(local: _Reads, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[_Store, _Tables]]:
    """The job with no router, on fakes: S = 600 s, D = 3600 s and an insert bound of 60 s."""
    store, chs = _Store(), _Tables(["loom.memory", "loom.chunks"])
    monkeypatch.setattr(settings, "jwt_revocation_max_stale_seconds", 600.0)
    monkeypatch.setattr(settings, "ch_timeout_write_s", 60)
    for name in ("open_deletions", "start", "save", "registry_required", "meter_totals"):
        monkeypatch.setattr(org_deletions, name, getattr(store, name))
    monkeypatch.setattr(org_deletions, "org_namespaces", store.org_namespaces)
    monkeypatch.setattr(org_deletions, "clock", store.clock)
    for name in ("org_tables", "count_orgs", "delete_running", "delete_orgs"):
        monkeypatch.setattr(org_scope, name, getattr(chs, name))

    async def _none(*_a: Any, **_k: Any) -> int:
        return 0

    async def _no_objects(_org: str) -> dict[str, int]:
        return {}

    async def _no_copy() -> None:
        return None

    monkeypatch.setattr(authority_copy, "marker", _no_copy)  # no `loom authority migrate` copy
    monkeypatch.setattr(control_state, "control_state", lambda ch=None: store.control)
    monkeypatch.setattr(org_scope, "object_residue", _no_objects)
    monkeypatch.setattr(org_scope, "delete_objects", _none)
    monkeypatch.setattr(org_delete, "drop_instance_transfers", _none)
    monkeypatch.setattr(org_delete, "delete_check_cursors_by_org", _none)
    monkeypatch.setattr(org_delete.backends, "all_backends", lambda: [])

    async def _mark(org: str) -> dict[str, Any]:
        store.closed.append(org)
        store.states[org] = "deleted"
        return {}

    monkeypatch.setattr(local_orgs, "mark_deleted", _mark)

    async def _deadlines() -> dict[str, float]:
        return {}

    async def _d(org: str, deadlines: dict[str, float]) -> float:
        return store.d_s

    monkeypatch.setattr(org_delete, "worker_deadlines", _deadlines)
    monkeypatch.setattr(org_delete, "stop_bound_s", _d)

    async def _due(after: str, limit: int, **kw: Any) -> list[dict[str, Any]]:
        assert kw == {"on_cell": settings.cell or None, "due": True}
        return [{"org": o} for o in store.due if o > after][:limit]

    async def _start(org: str, actor: str, **kw: Any) -> dict[str, Any]:
        assert kw == {"grace_s": 0, "due": True} and actor == "worker:org_delete"
        store.due.remove(org)
        store.states[org] = "deleting"
        return {}

    directory = SimpleNamespace(list_rows=_due, delete=_start)
    monkeypatch.setattr(org_claims, "org_directory", lambda: directory)
    yield store, chs


async def _passes(store: _Store, *after_s: float) -> None:
    for s in after_s:
        store.now = NOW + timedelta(seconds=s)
        await org_delete.run(600)


async def test_nothing_is_erased_before_the_stop_wait_ends(job: tuple[_Store, _Tables]) -> None:
    store, chs = job
    store.states = {"acme": "deleting"}
    chs.rows["loom.memory"] = {"acme": 5, "other": 2}
    await _passes(store, 0)
    assert store.records["acme"].stop_from == NOW and store.records["acme"].d_s == 3600
    await _passes(store, 4199)  # S + D is 4200 s
    assert not chs.deletes and store.records["acme"].step == "wait"
    await _passes(store, 4200)
    assert chs.deletes == [("loom.memory", ["acme"])]
    assert chs.rows["loom.memory"] == {"other": 2}  # another org is untouched


async def test_the_control_state_keys_that_name_the_org_go_with_it(
    job: tuple[_Store, _Tables],
) -> None:
    """A decision move keeps its stamp in the control state under a key naming the org
    and the memory id (`decision_moves._keep_stamps`), and one a failed move left stays
    until the decision moves again. Fails when the org's deletion leaves such a key, which
    holds one of its namespace names, or closes while one its delete could not take is
    left (one written again after each read), or deletes a key of another org, one whose
    name starts with the org's and a `/` included, or of another feature. Under either
    authority the keys go through the control state's own backend."""
    store, chs = job
    store.states = {"acme": "deleting", "beta": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1, "beta": 1}
    control = store.control
    body = {"from": "acl-000000000000000000000000", "since": 100}
    kept = [
        "decision_move_stamp:acme-two/33333333-3333-4333-8333-333333333333",
        "decision_move_stamp:acme/team/44444444-4444-4444-8444-444444444444",
        "run_reads:gate",
    ]
    held = "decision_move_stamp:beta/55555555-5555-4555-8555-555555555555"
    for key in [
        "decision_move_stamp:acme/11111111-1111-4111-8111-111111111111",
        "decision_move_stamp:acme/22222222-2222-4222-8222-222222222222",
        held,
        *kept,
    ]:
        control.keys[key] = control_state.Versioned(key, 1, "g", "", body)
    delete_if = control.delete_if

    async def written_since(key: str, rev: int, gen: str) -> bool:
        return False if key == held else await delete_if(key, rev, gen)

    control.delete_if = written_since  # type: ignore[method-assign]
    await _passes(store, 0, *(4200 + n * 100 for n in range(8)))
    assert store.closed == ["acme"]
    record = store.records["beta"]
    assert (record.step, record.cursor) == ("stuck", {"left": {"loom.control_state": 1}})
    assert sorted(control.keys) == sorted([held, *kept])


class _KeeperTable:
    """`loom.control_state` on Keeper as a ClickHouse client answers the statements of
    `control_state.KeeperControlState`: its rows by key."""

    def __init__(self, keys: list[str]) -> None:
        body = json.dumps({"from": "acl-000000000000000000000000", "since": 100})
        self.rows = {k: {"key": k, "rev": 1, "by": "b", "gen": "g", "body": body} for k in keys}

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert "FROM loom.control_state WHERE startsWith(key" in sql
        return [r for k, r in sorted(self.rows.items()) if k.startswith(params["prefix"])]

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        assert "FROM loom.control_state WHERE key =" in sql
        return self.rows.get(params["key"])

    async def execute(self, sql: str, params: dict[str, Any]) -> None:
        assert sql.startswith("ALTER TABLE loom.control_state DELETE")
        held = self.rows.get(params["key"])
        if held is not None and (held["rev"], held["gen"]) == (params["rev"], params["gen"]):
            del self.rows[params["key"]]


async def test_under_postgres_the_orgs_keys_the_clickhouse_control_state_holds_go_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the control state is a Postgres table, and a stamp a
    decision move stored before the deployment moved there stays in the ClickHouse one
    (`loom.control_state` on Keeper). Fails when the org's deletion neither deletes nor
    counts such a key, which holds one of the org's namespace names after the org closed,
    or takes another org's key there."""
    acme = [
        "decision_move_stamp:acme/11111111-1111-4111-8111-111111111111",
        "decision_move_stamp:acme/22222222-2222-4222-8222-222222222222",
    ]
    kept = "decision_move_stamp:acme-two/33333333-3333-4333-8333-333333333333"
    keeper = _KeeperTable([acme[0], kept])
    postgres = _Control()
    postgres.keys[acme[1]] = control_state.Versioned(acme[1], 1, "g", "", {"since": 100})
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_control_state, "PgControlState", lambda: postgres)
    monkeypatch.setattr(core_ch, "get_client", lambda: keeper)
    assert await org_scope.control_state_residue("acme") == 2
    await org_scope.delete_control_state("acme")
    assert await org_scope.control_state_residue("acme") == 0
    assert (sorted(keeper.rows), postgres.keys) == ([kept], {})


async def test_the_stop_wait_ends_with_the_deletions_governance_record(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a journal store the deletion records itself before its first erase step, and
    an org whose record is refused waits for the next pass. A pass that writes the record
    again writes the same record id, which the outbox keeps once."""
    from server.core.store import governance_outbox

    store, chs = job
    store.states = {"acme": "deleting"}
    chs.rows["loom.memory"] = {"acme": 5}
    written: list[dict[str, Any]] = []
    refused = [True]

    async def insert_ch(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        if refused[0]:
            raise ConnectionError("outbox down")
        written.extend(rows)

    monkeypatch.setattr(settings, "document_object_store", "s3")
    monkeypatch.setattr(governance_outbox, "insert_ch", insert_ch)
    await _passes(store, 0, 4200)
    assert store.records["acme"].step == "wait" and not chs.deletes and not written
    refused[0] = False
    await _passes(store, 4300)
    assert chs.deletes == [("loom.memory", ["acme"])]
    (row,) = written
    assert (row["kind"], row["effect"], row["org"], row["namespace"], row["filed_on"]) == (
        "org.delete",
        "restrictive",
        "acme",
        "",
        "org",
    )
    assert json.loads(row["body"]) == {"org": "acme"}
    assert await org_delete._recorded(store.records["acme"])
    assert written[1]["record_id"] == row["record_id"]


async def test_a_deadline_raised_during_the_wait_extends_it(job: tuple[_Store, _Tables]) -> None:
    store, chs = job
    store.states = {"acme": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1}
    await _passes(store, 0)
    store.d_s = 7200.0
    await _passes(store, 4200)
    assert store.records["acme"].d_s == 7200 and not chs.deletes
    await _passes(store, 7799)
    assert not chs.deletes
    await _passes(store, 7800)
    assert chs.deletes


async def test_a_restarted_job_keeps_its_stop_from(job: tuple[_Store, _Tables]) -> None:
    store, _ = job
    store.states = {"acme": "deleting"}
    await _passes(store, 0, 100, 200)
    assert store.records["acme"].stop_from == NOW


async def test_nothing_starts_while_the_registry_is_not_required(
    job: tuple[_Store, _Tables],
) -> None:
    store, _ = job
    store.states = {"acme": "deleting"}
    store.required = False
    await _passes(store, 0)
    assert not store.records


async def test_the_count_closes_a_clean_org_once_the_insert_bound_passed(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, chs = job
    monkeypatch.setattr(settings, "ch_timeout_write_s", 60)
    store.states = {"acme": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1}
    await _passes(store, 0, 4200)
    record = store.records["acme"]
    assert record.step == "count" and record.quiet_at == NOW + timedelta(seconds=4260)
    assert record.final_sums == {"2026-01-01": {"requests.write": 3}}
    await _passes(store, 4259)
    assert store.records["acme"].step == "count" and store.records["acme"].counts is None
    await _passes(store, 4260)
    record = store.records["acme"]
    assert record.step == "done" and record.completed_at == store.now
    assert store.closed == ["acme"]
    # The count stored the receipt: each store it counted, all zero, and when.
    assert record.counts == {"clickhouse": 0, "objects": 0}
    assert record.verified_at == store.now


async def test_the_job_starts_the_deletion_of_an_org_past_its_delete_after(
    job: tuple[_Store, _Tables],
) -> None:
    store, chs = job
    store.states = {"acme": "suspended", "beta": "suspended"}
    store.due = ["acme"]  # beta's grace has not passed
    chs.rows["loom.memory"] = {"acme": 1, "beta": 1}
    await _passes(store, 0)
    assert store.states == {"acme": "deleting", "beta": "suspended"}
    # The same pass starts its stop wait.
    assert store.records["acme"].step == "wait" and "beta" not in store.records
    await _passes(store, 4200)
    assert chs.deletes == [("loom.memory", ["acme"])]


async def test_rows_found_by_the_count_send_the_org_back_until_it_is_stuck(
    job: tuple[_Store, _Tables],
) -> None:
    store, chs = job
    store.states = {"acme": "deleting"}
    chs.rows["loom.chunks"] = {"acme": 1}
    chs.after_delete = {"acme": 1}  # a row lands after every delete
    await _passes(store, 0)
    steps = []
    for n in range(1, 8):
        await _passes(store, 4200 + n * 100)
        steps.append(store.records["acme"].step)
    # Each count finds the row and sends the org back through another delete.
    assert steps[:6] == ["count", "erase", "count", "erase", "count", "stuck"]
    assert [t for t, _ in chs.deletes] == ["loom.chunks"] * 3
    record = store.records["acme"]
    assert record.rounds == 3 and record.cursor == {"left": {"loom.chunks": 1}}
    assert store.closed == []


_COPY = authority_copy.Marker("d-1", "c-1")


async def test_a_deleted_org_leaves_a_pre_copy_once_clickhouse_holds_none_of_it(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org's deletion leaves its rows in a `loom authority migrate` pre-copy,
    where a pass never removes its refusals; when it removes them before ClickHouse's delete
    has finished, when a pass could still copy them back; or when the removal waits on the
    org's lock by a clock other than the pass's own."""
    store, chs = job
    store.states = {"acme": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1}
    chs.rows["loom.chunks"] = {"acme": 1}
    chs.still_running = {"loom.chunks"}
    forgotten: list[tuple[str, dict[str, dict[str, int]]]] = []
    monkeypatch.setattr(org_delete, "time", SimpleNamespace(monotonic=lambda: 0.0))

    async def marker() -> authority_copy.Marker:
        return _COPY

    async def forget_org(copy: authority_copy.Marker, org: str, left_s: Any) -> None:
        assert copy == _COPY
        assert left_s() == 600  # the pass's own time left, all of it for the one org
        forgotten.append((org, {t: dict(rows) for t, rows in chs.rows.items()}))

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget_org", forget_org)
    await _passes(store, 0, 4200)
    assert forgotten == [] and store.records["acme"].step == "delete"
    chs.still_running = set()
    await _passes(store, 4300)
    assert forgotten == [("acme", {"loom.memory": {}, "loom.chunks": {}})]
    assert store.records["acme"].step == "count"


@pytest.mark.parametrize(
    ("counting", "quick", "shares_s"),
    [
        (False, False, (300.0, 300.0)),
        (True, False, (200.0, 200.0)),
        (False, True, (300.0, 600.0)),
        (True, True, (200.0, 300.0)),
    ],
)
async def test_each_org_leaves_the_pre_copy_in_a_share_of_the_pass(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    counting: bool,
    quick: bool,
    shares_s: tuple[float, float],
) -> None:
    """Fails when one org's removal from the pre-copy may take all the time a pass has left:
    an org of tens of millions of rows would hold every org after it, and every org at the
    count step, for each of the passes its removal takes. Fails too when an org's share is
    not taken from the time left when it starts, so the time an org that finished at once
    (`quick`) left goes to no other, or when a share does not end once its time is spent."""
    clock = [0.0]
    monkeypatch.setattr(org_delete, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    shares: list[tuple[str, float]] = []
    ended: list[float] = []

    async def marker() -> authority_copy.Marker:
        return _COPY

    async def forget_org(copy: authority_copy.Marker, org: str, left_s: Any) -> None:
        shares.append((org, left_s()))
        if quick and org == "acme":
            return  # removed at once
        clock[0] += left_s()  # the removal takes all of its share
        ended.append(left_s())  # an assert here would count as the removal failing
        raise authority_copy.OutOfTime(org)

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget_org", forget_org)
    records = [Deletion(org=o, stop_from=NOW, d_s=0.0, step="delete") for o in ("acme", "beta")]
    if counting:
        records.append(Deletion(org="gamma", stop_from=NOW, d_s=0.0, step="count"))
    await org_delete._delete(org_delete._Pass(records, 600, NOW))
    assert shares == [("acme", shares_s[0]), ("beta", shares_s[1])]
    assert ended and all(left <= 0 for left in ended)  # a share ends, the pass's time or not
    assert [r.step for r in records[:2]] == ["count" if quick else "delete", "delete"]


async def test_an_orgs_share_of_the_pass_is_a_statements_bound_at_least(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org's share of the pass can be shorter than one Postgres statement's
    bound: with up to 1,000 orgs due, a share could be shorter than one batch of the
    removal, the share's statement_timeout would cancel that batch on every pass, and the
    org would never leave the pre-copy. Fails too when that floor gives an org more time
    than the pass has left."""
    clock = [0.0]
    monkeypatch.setattr(org_delete, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(settings, "pg_statement_timeout_ms", 400_000)
    shares: list[float] = []

    async def marker() -> authority_copy.Marker:
        return _COPY

    async def forget_org(copy: authority_copy.Marker, org: str, left_s: Any) -> None:
        shares.append(left_s())
        clock[0] += left_s()
        raise authority_copy.OutOfTime(org)

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget_org", forget_org)
    records = [Deletion(org=o, stop_from=NOW, d_s=0.0, step="delete") for o in ("acme", "beta")]
    await org_delete._delete(org_delete._Pass(records, 600, NOW))
    # The first takes the floor over its half; the second gets what is left, not the floor.
    assert shares == [400.0, 200.0]


@pytest.mark.parametrize(
    ("step", "failing"),
    [("delete", "marker"), ("delete", "copy"), ("count", "marker"), ("count", "copy")],
)
async def test_an_org_the_pre_copy_may_still_hold_is_not_closed_and_ends_stuck(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: str,
    failing: str,
) -> None:
    """Fails when an org whose removal from the pre-copy, or whose count in it, failed (the
    marker unread, or LOOM_PG_DSN naming another Postgres) moves on and is closed while the
    copy may hold its rows, or is retried forever instead of stuck; or when its stuck line
    names the fix for the other failure."""
    store, chs = job
    store.states = {"acme": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1}
    reads = 0

    async def marker() -> authority_copy.Marker:
        nonlocal reads
        reads += 1  # the delete step reads it first, then each count
        if failing == "marker" and (step == "delete" or reads > 1):
            raise RuntimeError("the marker could not be read")
        return _COPY

    async def forget_org(copy: authority_copy.Marker, org: str, left_s: Any) -> None:
        if step == "delete":
            raise RuntimeError("LOOM_PG_DSN does not name the pre-copy")

    async def org_residue(copy: authority_copy.Marker, org: str, left_s: Any) -> dict[str, int]:
        raise RuntimeError("LOOM_PG_DSN does not name the pre-copy")

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget_org", forget_org)
    monkeypatch.setattr(authority_copy, "org_residue", org_residue)
    first = [0, 4200] if step == "delete" else [0, 4200, 4300]
    await _passes(store, *first)
    assert (store.records["acme"].step, store.records["acme"].rounds) == (step, 1)
    await _passes(store, first[-1] + 100, first[-1] + 200)
    record = store.records["acme"]
    assert record.step == "stuck" and record.rounds == 3
    assert record.cursor == {"failed": "RuntimeError"}
    # The warning names the failure, and the stuck line what to fix before running it again:
    # an unread marker is a ClickHouse read, whether or not a pre-copy ever ran.
    if failing == "marker":
        why = "reading the `loom authority migrate` marker failed: the marker could not be read"
        fix = "fix the failing read of loom.authority_copy first"
    else:
        doing = "removing org 'acme' from" if step == "delete" else "counting org 'acme' in"
        why = f"{doing} the pre-copy failed: LOOM_PG_DSN does not"
        fix = (
            "fix what keeps this worker from the `loom authority migrate` pre-copy first "
            "(most often LOOM_PG_DSN unset or naming another Postgres, or an unfinished "
            "`--abort`), then `loom org erase` runs it again"
        )
    assert why in caplog.text
    assert f"is stuck after 3 rounds (RuntimeError); {fix}" in caplog.text
    assert store.closed == []


_LATER = {
    "out of time": "its time in this pass ran out",
    "sessions busy": "every long Postgres session of this process is in use",
}


@pytest.mark.parametrize("held", ["out of time", "sessions busy"])
async def test_an_org_the_pass_could_not_remove_from_the_pre_copy_goes_on_with_no_round(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    held: str,
) -> None:
    """Fails when an org whose removal from the pre-copy ran out of the pass's time, or
    found every long Postgres session of the process in use, moves on to its count, counts a
    round for it, or is written again unchanged: a large org, or a busy process, would end
    stuck, and every org a pass had no time for would be rewritten in its deadline's margin.
    Fails too when no line says so: with no round counted, it is the only sign of an org
    that keeps waiting."""
    caplog.set_level(logging.INFO, logger=org_delete.log.name)
    store, chs = job
    store.states = {"acme": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1}
    held_back = [True, True, False]

    async def marker() -> authority_copy.Marker:
        return _COPY

    async def forget_org(copy: authority_copy.Marker, org: str, left_s: Any) -> None:
        if held_back.pop(0):
            if held == "out of time":
                raise authority_copy.OutOfTime(org)
            raise pg.PgSessionBusyError("every long Postgres session of this process is open")

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget_org", forget_org)
    await _passes(store, 0, 4200)
    assert (store.records["acme"].step, store.records["acme"].rounds) == ("delete", 0)
    line = f"the pre-copy removal of org 'acme' waits for a later pass: {_LATER[held]}"
    assert [r.levelno for r in caplog.records if line in r.getMessage()] == [logging.INFO]
    saved = len(store.saved)
    await _passes(store, 4300)
    assert len(store.saved) == saved
    assert (store.records["acme"].step, store.records["acme"].rounds) == ("delete", 0)
    await _passes(store, 4400)
    assert (store.records["acme"].step, store.records["acme"].rounds) == ("count", 0)


@pytest.mark.parametrize("step", ["forget_org", "org_residue"])
async def test_a_pass_cut_short_keeps_the_orgs_it_finished(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Fails when the org deletion saves its records only once a whole batch is through: a
    pass cut short at its deadline in one org's removal from the pre-copy, or in its count
    there, would lose every org it had finished before it."""
    store, chs = job
    store.states = {"acme": "deleting", "beta": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1, "beta": 1}

    async def marker() -> authority_copy.Marker:
        return _COPY

    async def forget_org(copy: authority_copy.Marker, org: str, left_s: Any) -> None:
        if step == "forget_org" and org == "beta":
            raise asyncio.CancelledError

    async def org_residue(copy: authority_copy.Marker, org: str, left_s: Any) -> dict[str, int]:
        if step == "org_residue" and org == "beta":
            raise asyncio.CancelledError
        return {}

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget_org", forget_org)
    monkeypatch.setattr(authority_copy, "org_residue", org_residue)
    await _passes(store, 0)
    if step == "org_residue":
        await _passes(store, 4200)
    with pytest.raises(asyncio.CancelledError):
        await _passes(store, 4200 if step == "forget_org" else 4300)
    finished, cut = ("count", "delete") if step == "forget_org" else ("close", "count")
    assert (store.records["acme"].step, store.records["beta"].step) == (finished, cut)


async def test_rows_the_pre_copy_still_holds_at_the_count_send_the_org_back(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the count leaves the pre-copy out: a pass that read a replica the delete
    had not reached yet may have copied the org's refusals back after their removal, and the
    org would be closed with the copy holding them. Fails too when the count waits on the
    org's lock by a clock other than the pass's own."""
    store, chs = job
    # Two orgs, so an org's share of the pass (300 s) is not the pass's time (600 s).
    store.states = {"acme": "deleting", "beta": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1, "beta": 1}
    residue = {"acme": [{"copy:loom.memory_refusals": 2}, {}], "beta": [{}]}
    forgotten: list[str] = []
    clock = [0.0]
    monkeypatch.setattr(org_delete, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    left: list[tuple[float, float]] = []

    async def marker() -> authority_copy.Marker:
        return _COPY

    async def forget_org(copy: authority_copy.Marker, org: str, left_s: Any) -> None:
        forgotten.append(org)

    async def org_residue(copy: authority_copy.Marker, org: str, left_s: Any) -> dict[str, int]:
        assert copy == _COPY
        before = left_s()
        clock[0] += 100  # the count's lock wait
        left.append((before, left_s()))
        clock[0] -= 100  # so the next org's count in this pass starts where this one did
        return residue[org].pop(0)

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget_org", forget_org)
    monkeypatch.setattr(authority_copy, "org_residue", org_residue)
    await _passes(store, 0, 4200, 4300)
    record = store.records["acme"]
    assert (record.step, record.rounds) == ("erase", 1)
    assert store.closed == ["beta"]
    await _passes(store, 4400, 4500)
    assert forgotten == ["acme", "beta", "acme"]  # acme removed again before its next count
    assert store.records["acme"].step == "done" and store.closed == ["beta", "acme"]
    # The pass's own time left, not an org's share of it (300 s), read live: what the
    # count's wait spent is gone from the statements after it.
    assert left and set(left) == {(600.0, 500.0)}


@pytest.mark.parametrize("failing", ["failed", "out of time", "sessions busy"])
async def test_an_org_the_count_cannot_read_in_the_pre_copy_holds_no_other_org(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: str,
) -> None:
    """Fails when an org whose rows in the pre-copy could not be counted stops the count of
    the others, which then never close, or is closed itself; when such a failure counts no
    round, so a Postgres that stays unreachable never leaves the org stuck; or when the
    pass's time running out, or every long Postgres session of the process in use, counts
    one, writes the org again unchanged, or logs no line saying so."""
    caplog.set_level(logging.INFO, logger=org_delete.log.name)
    store, chs = job
    store.states = {"acme": "deleting", "beta": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1, "beta": 1}

    async def marker() -> authority_copy.Marker:
        return _COPY

    async def forget_org(copy: authority_copy.Marker, org: str, left_s: Any) -> None:
        return None

    async def org_residue(copy: authority_copy.Marker, org: str, left_s: Any) -> dict[str, int]:
        if org != "acme":
            return {}
        if failing == "failed":
            raise RuntimeError("the pre-copy's Postgres is unreachable")
        if failing == "sessions busy":
            raise pg.PgSessionBusyError("every long Postgres session of this process is open")
        raise authority_copy.OutOfTime(org)

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget_org", forget_org)
    monkeypatch.setattr(authority_copy, "org_residue", org_residue)
    await _passes(store, 0, 4200, 4300)
    assert store.records["beta"].step == "done" and store.closed == ["beta"]
    record = store.records["acme"]
    assert (record.step, record.rounds) == ("count", 1 if failing == "failed" else 0)
    # Written again only when its round was counted.
    assert store.saved.count(("acme", "count")) == (2 if failing == "failed" else 1)
    unreachable = "counting org 'acme' in the pre-copy failed: the pre-copy's Postgres"
    assert (unreachable in caplog.text) == (failing == "failed")
    if failing != "failed":
        line = f"the pre-copy count of org 'acme' waits for a later pass: {_LATER[failing]}"
        assert [r.levelno for r in caplog.records if line in r.getMessage()] == [logging.INFO]


async def test_a_count_that_cannot_read_the_marker_counts_a_round_for_each_org_logged_once(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when an unread marker at the count fails the pass, closing no org and counting
    no round, so the orgs never end stuck; when it closes an org the pre-copy may still
    hold; or when it logs a line for each org of the batch."""
    store, chs = job
    store.states = {"acme": "deleting", "beta": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1, "beta": 1}
    reads = iter([_COPY, None])

    async def marker() -> authority_copy.Marker:
        if (copy := next(reads)) is None:
            raise RuntimeError("the marker could not be read")
        return copy

    async def forget_org(copy: authority_copy.Marker, org: str, left_s: Any) -> None:
        return None

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget_org", forget_org)
    await _passes(store, 0, 4200, 4300)
    assert [(r.step, r.rounds) for r in store.records.values()] == [("count", 1)] * 2
    assert caplog.text.count("reading the `loom authority migrate` marker failed") == 1
    assert store.closed == []


async def test_a_failed_delete_counts_as_a_round_until_the_org_is_stuck(
    job: tuple[_Store, _Tables], caplog: pytest.LogCaptureFixture
) -> None:
    store, chs = job
    store.states = {"acme": "deleting"}
    chs.rows["loom.chunks"] = {"acme": 1}
    chs.failing = {"loom.chunks"}
    await _passes(store, 0, 4200, 4300)
    assert store.records["acme"].step == "delete"
    with caplog.at_level("ERROR", logger=org_delete.log.name):
        await _passes(store, 4400)
    record = store.records["acme"]
    assert record.step == "stuck" and record.rounds == 3
    assert "loom.chunks keeps failing: Code: 241" in record.cursor["failed"]
    assert "clear that delete first" in caplog.text  # erase alone would go stuck again
    assert chs.deletes == [("loom.chunks", ["acme"])]  # later passes found it failing


async def test_on_a_cell_the_erase_waits_for_a_pending_audit_row_but_not_a_parked_one(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(org_delete.org_admins, "local", lambda: False)
    pending = {"acme": 1}

    async def _pending(org: str) -> int:
        return pending.get(org, 0)

    monkeypatch.setattr(org_scope, "outbox_pending", _pending)
    record = Deletion(org="acme", stop_from=NOW, d_s=0.0, step="erase")
    assert not await org_delete._erase_one(record) and record.step == "erase"
    pending.clear()  # only a parked row is left
    assert await org_delete._erase_one(record) and record.step == "delete"


def _no_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org's content steps with no content namespace: the key step moves it to its
    batches, and the shard step finds nothing to drop."""

    async def _keys(
        record: Deletion,
        left_s: Callable[[], float],
        *,
        abort_left_s: Callable[[], float],
        leads: Callable[[], bool],
    ) -> bool:
        assert left_s() > 0  # its share of the pass's time left
        assert abort_left_s() > 0  # the pass's time left, which a move's abort may take
        record.step = "pg"
        return True

    async def _shards(record: Deletion, left_s: Callable[[], float]) -> bool:
        assert left_s() > 0  # its share of the pass, which bounds its cache drops
        return True

    monkeypatch.setattr(org_delete_content, "key_step", _keys)
    monkeypatch.setattr(org_delete_content, "shard_step", _shards)


async def test_on_a_cell_an_org_the_content_shard_step_waits_for_counts_as_waiting(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org whose content shard step waits (the masking pass, a backup, a
    cache) counts a round, which would leave it stuck, or is left out of the waiting gauge
    the pass records, which is then its only sign; a failure still counts one, and an org
    the step is done with goes on."""
    store, _ = job
    outcomes: dict[str, bool | Exception] = {"acme": False, "beta": True, "gamma": OSError("x")}
    store.states = dict.fromkeys(outcomes, "deleting")
    _on_a_cell(monkeypatch, {})

    seen: list[str] = []

    async def _shards(record: Deletion, left_s: Callable[[], float]) -> bool:
        seen.append(record.org)
        found = outcomes[record.org]
        if isinstance(found, Exception):
            raise found
        return found

    gauges: list[dict[str, int]] = []
    monkeypatch.setattr(org_delete_content, "shard_step", _shards)
    monkeypatch.setattr(org_delete.metrics, "record_org_delete", lambda **kw: gauges.append(kw))
    await _passes(store, 0, 4200)
    assert seen == ["acme", "beta", "gamma"]
    assert gauges == [{"waiting": 0, "stuck": 0}, {"waiting": 1, "stuck": 0}]
    assert store.records["acme"].rounds == 0  # left as read, for a later pass
    assert store.records["beta"].step not in ("content_keys", "content_shards")
    assert (store.records["gamma"].step, store.records["gamma"].rounds) == ("content_shards", 1)


async def test_on_a_cell_the_orgs_the_content_shard_step_has_no_time_for_count_as_waiting(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the orgs the pass ends before at the content shard step are left out of
    the waiting gauge and the log, their only sign until a later pass reaches them, or when
    the step is not handed its share of the pass's time left, which bounds its cache
    drops."""
    store, _ = job
    _on_a_cell(monkeypatch, {})
    store.states = dict.fromkeys(("acme", "beta"), "deleting")
    store.records = {
        o: Deletion(org=o, stop_from=NOW, d_s=0.0, step="content_shards") for o in ("acme", "beta")
    }
    clock = [0.0]
    left: dict[str, float] = {}

    async def _shards(record: Deletion, left_s: Callable[[], float]) -> bool:
        left[record.org] = left_s()
        clock[0] += 600.0  # acme's cache drops overran its share and took the rest of the pass
        return False

    gauges: list[dict[str, int]] = []
    monkeypatch.setattr(org_delete, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(org_delete_content, "shard_step", _shards)
    monkeypatch.setattr(org_delete.metrics, "record_org_delete", lambda **kw: gauges.append(kw))
    with caplog.at_level("INFO", logger=org_delete.log.name):
        await org_delete.run(600)
    assert left == {"acme": 300.0}  # 600 s over acme and beta
    # acme, whose step waits, and beta, which the pass ran out before
    assert gauges == [{"waiting": 2, "stuck": 0}]
    assert "the content shard step of 1 org(s) waits for the next pass" in caplog.text
    assert [(r.step, r.rounds) for r in store.records.values()] == [("content_shards", 0)] * 2


async def test_on_a_cell_each_org_at_the_content_key_step_has_its_share_of_the_pass(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when an org at the content key step is given the whole pass, so one whose
    namespaces outlast it holds every other org's deletion on the cell for good, or when
    one its share runs out on counts a round, is not logged or is left out of the waiting
    gauge. Each org's share is the time left over the orgs from it on, and one for the orgs
    at the later steps, counting one that finished its key step earlier in the pass."""
    store, _ = job
    store.states = dict.fromkeys(("acme", "beta", "gamma"), "deleting")
    _on_a_cell(monkeypatch, {})
    shares: dict[str, float] = {}
    leading: dict[str, list[bool]] = {}

    async def _keys(record: Deletion, left_s: Callable[[], float], **kw: Any) -> bool:
        shares[record.org] = left_s()
        # Whether the first namespace the org stops in this pass leads the step.
        leading.setdefault(record.org, []).append(kw["leads"]())
        if record.org == "acme":
            return False  # its share ran out before its last namespace
        record.step = "pg"
        return True

    gauges: list[dict[str, int]] = []
    monkeypatch.setattr(org_delete_content, "key_step", _keys)
    monkeypatch.setattr(org_delete.metrics, "record_org_delete", lambda **kw: gauges.append(kw))
    with caplog.at_level("INFO", logger=org_delete.log.name):
        await _passes(store, 0, 4200)
    # 600 s over acme, beta and gamma; then over beta and gamma; then over gamma and the
    # later steps, which beta reached.
    assert shares == pytest.approx({"acme": 200, "beta": 300, "gamma": 300}, abs=5)
    assert (store.records["acme"].step, store.records["acme"].rounds) == ("content_keys", 0)
    assert "the content key step of org 'acme' goes on at the next pass" in caplog.text
    assert gauges[-1] == {"waiting": 1, "stuck": 0}
    # Each pass has a lead, which the first namespace it reaches takes: acme's at both.
    await _passes(store, 4800)
    assert leading == {"acme": [True, True], "beta": [False], "gamma": [False]}


async def test_the_content_key_step_keeps_a_share_for_the_count_and_counts_the_orgs_left_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when an org at the content key step takes the whole pass while another org is
    at its count, which then waits with no round and no gauge until the key step ends, or
    when the orgs the pass ends before are left out of the waiting count and the log."""
    steps = {"a": "content_keys", "b": "content_keys", "c": "content_keys", "d": "count"}
    records = [Deletion(org=o, stop_from=NOW, d_s=0.0, step=s) for o, s in steps.items()]
    work = org_delete._Pass(records, 600, NOW)
    shares: dict[str, float] = {}

    async def _keys(record: Deletion, left_s: Callable[[], float], **_kw: Any) -> bool:
        shares[record.org] = left_s()
        work.ends = time.monotonic()  # it overran its share and took the rest of the pass
        return False

    monkeypatch.setattr(org_delete_content, "key_step", _keys)
    with caplog.at_level("INFO", logger=org_delete.log.name):
        assert await org_delete._content_keys(work) == 3
    assert shares == pytest.approx({"a": 150}, abs=5)  # 600 s over a, b, c and d's count
    assert "the content key step of 2 org(s) waits for the next pass" in caplog.text


async def test_the_content_shard_step_gives_each_org_a_share_and_keeps_one_for_later_steps(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org at the content shard step is given the whole pass, so the cache
    drops of one whose warehouse has a replica down hold every later org's shard step, and
    each org's erase, delete and count, for every pass until the replica is back. Each
    org's share is the time left over the orgs from it on, and one for the orgs at the
    later steps, counting one that finished its shard step earlier in the pass."""
    records = [Deletion(org=o, stop_from=NOW, d_s=0.0, step="content_shards") for o in "abc"]
    clock = [0.0]
    monkeypatch.setattr(org_delete, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    work = org_delete._Pass(records, 600, NOW)
    shares: dict[str, float] = {}

    async def _shards(record: Deletion, left_s: Callable[[], float]) -> bool:
        shares[record.org] = left_s()
        clock[0] += left_s()  # each takes all of its share
        return record.org != "a"  # a's cache drops wait for a replica that is down

    monkeypatch.setattr(org_delete_content, "shard_step", _shards)
    assert await org_delete._content_shards(work) == 1
    # 600 s over a, b and c; then 400 s over b and c; then 200 s over c and b, which moved
    # on to its erase step.
    assert shares == pytest.approx({"a": 200, "b": 200, "c": 100})
    store, _ = job
    assert store.saved == [("b", "erase"), ("c", "erase")]  # a waits with no round


@pytest.mark.parametrize("step", ["content_keys", "content_shards"])
async def test_a_content_step_failure_logs_what_failed_under_the_shard_client(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: str,
) -> None:
    """Fails when a content step's failure is logged with a shard client's own text alone,
    which names neither the shard nor what failed under it: the round's reason is only the
    error's code and message, so the log line is the one place that says why."""
    failure = BackendUnavailableError("ClickHouse is unavailable")
    failure.__cause__ = ConnectionRefusedError("connection refused")

    async def _fails(record: Deletion, left_s: Callable[[], float], **_kw: Any) -> bool:
        raise failure

    monkeypatch.setattr(org_delete_content, "key_step", _fails)
    monkeypatch.setattr(org_delete_content, "shard_step", _fails)
    record = Deletion(org="acme", stop_from=NOW, d_s=0.0, step=step, rounds=org_delete.ROUNDS - 1)
    work = org_delete._Pass([record], 600, NOW)
    with caplog.at_level("WARNING", logger=org_delete.log.name):
        if step == "content_keys":
            await org_delete._content_keys(work)
        else:
            await org_delete._content_shards(work)
    assert "failed: ClickHouse is unavailable (connection refused)" in caplog.text
    # The round's reason is the caller-facing text, as before.
    assert (record.step, record.cursor) == (org_delete.STUCK, {"failed": caller_text(failure)})


def _on_a_cell(monkeypatch: pytest.MonkeyPatch, pg_left: dict[str, dict[str, int]]) -> None:
    """A cell's passes: the admins not local, the Postgres batches holding nothing of any
    org and their publish done, no audit row pending, and `pg_left` the Postgres counts of
    each org it names."""
    monkeypatch.setattr(org_delete.org_admins, "local", lambda: False)
    monkeypatch.setattr(org_delete, "serves", lambda: True)
    _no_content(monkeypatch)

    async def _batches(work: Any) -> None:
        for record in work.due("pg"):
            record.step = "content_shards"  # the batch tables hold nothing of any org

    async def _publish(work: Any) -> None:
        return None

    async def _pending(org: str) -> int:
        return 0

    async def _counts(org: str) -> dict[str, int]:
        return pg_left.get(org, {})

    monkeypatch.setattr(org_delete, "_pg_batches", _batches)
    monkeypatch.setattr(org_delete, "_publish", _publish)
    monkeypatch.setattr(org_scope, "outbox_pending", _pending)
    monkeypatch.setattr(org_scope, "pg_counts", _counts)


async def test_on_a_cell_an_org_holding_a_parked_audit_row_ends_stuck(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row parked after its attempts never publishes: the count names it, round after
    round, until the org is stuck."""
    store, _ = job
    store.states = {"acme": "deleting"}
    _on_a_cell(monkeypatch, {"acme": {"pg:loom.audit_outbox": 1}})
    await _passes(store, 0, *(4200 + n * 100 for n in range(8)))
    record = store.records["acme"]
    assert record.step == "stuck" and record.rounds == 3
    assert record.cursor == {"left": {"pg:loom.audit_outbox": 1}}
    assert store.closed == []


@pytest.mark.parametrize("where", ["no pre-copy", "a pre-copy", "a cell"])
async def test_objects_and_parts_left_in_the_bucket_send_the_org_back_until_it_is_stuck(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when the count leaves out a prefix the bucket's object count names, or the
    compiler-tier parts, or reads them only while a pre-copy exists or only while none does,
    only while something else is left or only while nothing is, or only after the first
    round, or closes an org whose bucket still holds some: acme keeps a row in a table, in
    the pre-copy or its cell's Postgres where it has one, its documents, offloads and parts
    and goes round until it is stuck with each named, while beta, whose last offload goes
    after one round, and gamma, whose last parts go after one round, close. With a pre-copy
    that holds nothing of beta or gamma, and on a cell (no local admins, the Postgres
    batches and their publish before the count), the same."""
    store, chs = job
    store.states = {"acme": "deleting", "beta": "deleting", "gamma": "deleting"}
    chs.rows["loom.chunks"] = {"acme": 1}
    chs.after_delete = {"acme": 1}  # a row of acme lands after every delete
    if where == "a pre-copy":

        async def marker() -> authority_copy.Marker:
            return _COPY

        async def forget_org(copy: authority_copy.Marker, org: str, left_s: Any) -> None:
            return None

        async def org_residue(copy: authority_copy.Marker, org: str, left_s: Any) -> dict[str, int]:
            return {"copy:loom.memory_current": 1} if org == "acme" else {}

        monkeypatch.setattr(authority_copy, "marker", marker)
        monkeypatch.setattr(authority_copy, "forget_org", forget_org)
        monkeypatch.setattr(authority_copy, "org_residue", org_residue)
    posted: list[str] = []
    if where == "a cell":
        _on_a_cell(monkeypatch, {"acme": {"pg:loom.audit_outbox": 1}})

        async def ask_router(org: str, *_: Any, **__: Any) -> None:
            posted.append(org)  # a cell closes an org at the router

        monkeypatch.setattr(org_delete.tenancy, "ask_router", ask_router)
    objects = {
        "acme": [{"acme/": 2, "acme-offloads/": 1}] * 9,
        "beta": [{"beta-offloads/": 1}],
        "gamma": [],
    }
    parts_left = {"gamma": [2]}

    async def object_residue(org: str) -> dict[str, int]:
        return objects[org].pop(0) if objects[org] else {}

    async def part_residue(org: str) -> int:
        if org == "acme":
            return 3
        return parts_left[org].pop(0) if parts_left.get(org) else 0

    monkeypatch.setattr(org_scope, "object_residue", object_residue)
    monkeypatch.setattr(org_scope, "part_residue", part_residue)
    await _passes(store, 0, *(4200 + n * 100 for n in range(8)))
    record = store.records["acme"]
    assert record.step == "stuck" and record.rounds == 3
    parts = org_delete.object_store.scip_org_prefix("acme")
    left = {"loom.chunks": 1, "acme/": 2, "acme-offloads/": 1, parts: 3}
    left |= {
        "no pre-copy": {},
        "a pre-copy": {"copy:loom.memory_current": 1},
        "a cell": {"pg:loom.audit_outbox": 1},
    }[where]
    assert record.cursor == {"left": left}
    closed = posted if where == "a cell" else store.closed
    assert store.records["beta"].rounds == store.records["gamma"].rounds == 1
    assert sorted(closed) == ["beta", "gamma"]


class _Accounts:
    """The org's source worker accounts, each pass's revocation answering in turn: rows its
    workers confirmed and deleted, then whether one is left unconfirmed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *answers: tuple[int, bool]) -> None:
        self.answers = list(answers)
        self.walked: list[str] = []
        monkeypatch.setattr(org_delete.org_admins, "local", lambda: False)
        monkeypatch.setattr(org_delete, "revoke_for_org", self.revoke)
        monkeypatch.setattr(org_scope, "delete_pg_batch", self.batch)
        monkeypatch.setattr(org_delete.election_fence, "transaction", self.transaction)
        _no_content(monkeypatch)

    async def revoke(self, org: str, *, wait_s: float) -> int:
        assert wait_s > 0
        deleted, pending = self.answers.pop(0)
        if pending:
            kind = CleanupProgressed if deleted else CleanupIncomplete
            raise kind("worker-credential cleanup is incomplete; retry", retry_after_s=1)
        return deleted

    async def batch(
        self, conn: Any, org: str, batch: org_scope.Batch, after: Any, limit: int
    ) -> tuple[int, None, None]:
        self.walked.append(batch.table)
        return 0, None, None

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield None


async def _pg_pass(record: Deletion) -> None:
    await org_delete._pg_batches(org_delete._Pass([record], 60, NOW))


async def test_on_a_cell_the_batches_start_once_every_workers_token_is_deleted(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An account row is the only record of where its token is: no batch runs while one is
    unconfirmed. A pass that deleted rows counts no round; one that deleted none does."""
    accounts = _Accounts(monkeypatch, (2, True), (0, True), (1, False))
    record = Deletion(org="acme", stop_from=NOW, d_s=0.0, step="pg")
    await _pg_pass(record)
    assert (record.step, record.rounds, accounts.walked) == ("pg", 0, [])
    await _pg_pass(record)
    assert (record.step, record.rounds, record.cursor, accounts.walked) == ("pg", 1, None, [])
    await _pg_pass(record)
    assert (record.step, record.rounds) == ("content_shards", 1)
    # The accounts no worker could be asked about go with their batch.
    assert accounts.walked == [b.table for b in org_scope.PG_ORG_BATCHES]


async def test_on_a_cell_a_worker_that_never_confirms_leaves_the_org_stuck(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    accounts = _Accounts(monkeypatch, *[(0, True)] * 3)
    record = Deletion(org="acme", stop_from=NOW, d_s=0.0, step="pg")
    with caplog.at_level("ERROR", logger=org_delete.log.name):
        for _ in range(3):
            await _pg_pass(record)
    assert (record.step, record.rounds, accounts.walked) == ("stuck", 3, [])
    assert "has not confirmed" in record.cursor["failed"]
    assert "org 'acme' is stuck after 3 rounds" in caplog.text
    await _pg_pass(record)  # a stuck org is not asked again
    assert not accounts.answers and record.step == "stuck"


async def test_on_a_cell_a_busy_pool_while_revoking_counts_no_round(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    _Accounts(monkeypatch)

    async def _busy(org: str, *, wait_s: float) -> int:
        raise org_delete.pg.PgPoolBusyError("every pooled Postgres connection is in use")

    monkeypatch.setattr(org_delete, "revoke_for_org", _busy)
    record = Deletion(org="acme", stop_from=NOW, d_s=0.0, step="pg")
    with pytest.raises(org_delete.pg.PgPoolBusyError):
        await _pg_pass(record)
    assert (record.step, record.rounds) == ("pg", 0)


async def test_on_a_cell_a_worker_that_never_answers_counts_no_round_for_another_org(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two orgs in a 45 s pass ask their workers for REVOKE_WAIT_S, the least an org asks
    for, and an org reached with less than that left in the pass waits for the next pass
    with no round counted."""
    _Accounts(monkeypatch)
    clock = [0.0]
    asked: list[tuple[str, float]] = []

    async def _revoke(org: str, *, wait_s: float) -> int:
        asked.append((org, wait_s))
        if org == "beta" and wait_s >= 0.5:
            clock[0] += 0.5  # beta's worker answers in half a second
            return 0
        # acme's worker answers `overloaded` until just before the window ends, and beta's
        # answer comes too late for a shorter window
        clock[0] += max(wait_s - 0.2, 0.0)
        raise CleanupIncomplete("worker-credential cleanup is incomplete; retry", retry_after_s=1)

    monkeypatch.setattr(org_delete, "revoke_for_org", _revoke)
    monkeypatch.setattr(org_delete, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    acme, beta = (Deletion(org=o, stop_from=NOW, d_s=0.0, step="pg") for o in ("acme", "beta"))
    for _ in range(3):
        await org_delete._pg_batches(org_delete._Pass([acme, beta], 45, NOW))
    assert (acme.step, acme.rounds, beta.step, beta.rounds) == ("stuck", 3, "pg", 0)
    await org_delete._pg_batches(org_delete._Pass([acme, beta], 45, NOW))
    assert (beta.step, beta.rounds) == ("content_shards", 0)
    # Alone in the last pass, beta asks for all of it.
    assert asked == [("acme", org_delete.REVOKE_WAIT_S)] * 3 + [("beta", 45)]


async def test_on_a_cell_the_orgs_share_the_pass_for_their_workers(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each org at the step asks its workers for an even share of what is left of the pass:
    a lone org takes the whole pass, and time an org's workers did not need goes to the orgs
    after it and to the erase step acme reached."""
    _Accounts(monkeypatch)
    clock = [0.0]
    asked: list[tuple[str, float]] = []

    async def _revoke(org: str, *, wait_s: float) -> int:
        asked.append((org, wait_s))
        if org == "acme":
            clock[0] += 10.0  # acme's workers confirm every account in 10 s
            return 0
        # the others' workers confirm accounts until the window ends, and leave more
        clock[0] += wait_s
        raise CleanupProgressed("worker-credential cleanup is incomplete; retry", retry_after_s=1)

    monkeypatch.setattr(org_delete, "revoke_for_org", _revoke)
    monkeypatch.setattr(org_delete, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    acme, beta, gamma = (
        Deletion(org=o, stop_from=NOW, d_s=0.0, step="pg") for o in ("acme", "beta", "gamma")
    )
    await org_delete._pg_batches(org_delete._Pass([acme, beta, gamma], 300, NOW))
    assert asked == [
        ("acme", 100),
        ("beta", pytest.approx(290 / 3)),
        ("gamma", pytest.approx(290 / 3)),
    ]
    assert [(r.step, r.rounds) for r in (acme, beta, gamma)] == [
        ("content_shards", 0),
        ("pg", 0),
        ("pg", 0),
    ]
    asked.clear()
    await org_delete._pg_batches(org_delete._Pass([beta], 300, NOW))
    assert asked == [("beta", 300)]


async def test_on_a_cell_the_revoke_wait_keeps_a_share_for_an_org_at_its_count(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org at the Postgres batches asks its workers for the whole pass while
    another org is at its count, which then finds no time left for it in the pass."""
    _Accounts(monkeypatch)
    clock = [0.0]
    asked: list[tuple[str, float]] = []

    async def _revoke(org: str, *, wait_s: float) -> int:
        asked.append((org, wait_s))
        clock[0] += wait_s  # its workers take the whole window and leave more
        raise CleanupProgressed("worker-credential cleanup is incomplete; retry", retry_after_s=1)

    monkeypatch.setattr(org_delete, "revoke_for_org", _revoke)
    monkeypatch.setattr(org_delete, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    acme = Deletion(org="acme", stop_from=NOW, d_s=0.0, step="pg")
    beta = Deletion(org="beta", stop_from=NOW, d_s=0.0, step="count")
    await org_delete._pg_batches(org_delete._Pass([acme, beta], 300, NOW))
    assert asked == [("acme", 150)]


class _Workers:
    """The orgs' source workers in a `run` pass on a cell: an org in `fast` has its workers
    confirm every account in a second, and any other org's take all the time they are given
    and leave more."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *fast: str) -> None:
        from server.memory.app import pg_delivery

        self.accounts = _Accounts(monkeypatch)
        self.fast = fast
        self.clock = 0.0
        self.asked: list[tuple[str, float]] = []
        monkeypatch.setattr(org_delete, "serves", lambda: True)
        monkeypatch.setattr(org_delete, "revoke_for_org", self.revoke)
        monkeypatch.setattr(org_delete, "time", SimpleNamespace(monotonic=lambda: self.clock))
        monkeypatch.setattr(pg_delivery, "publish_audit_outbox", self.none)
        monkeypatch.setattr(org_scope, "outbox_pending", self.none)

    async def revoke(self, org: str, *, wait_s: float) -> int:
        self.asked.append((org, wait_s))
        if org in self.fast:
            self.clock += 1.0
            return 0
        self.clock += wait_s
        raise CleanupProgressed("worker-credential cleanup is incomplete; retry", retry_after_s=1)

    async def none(self, *_a: Any, **_k: Any) -> int:
        return 0


async def test_on_a_cell_a_slow_worker_leaves_the_other_steps_of_the_pass_their_share(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org whose workers take all the time they are given asks for one share of the
    pass, and the orgs mid-batch and at the erase step share the rest: in the same pass
    beta walks its batches, and beta and gamma reach their delete."""
    store, chs = job
    workers = _Workers(monkeypatch)
    store.states = dict.fromkeys(("acme", "beta", "gamma"), "deleting")
    mid_batch = {"table": 1, "after": None}
    store.records = {
        "acme": Deletion(org="acme", stop_from=NOW, d_s=0.0, step="pg"),
        "beta": Deletion(org="beta", stop_from=NOW, d_s=0.0, step="pg", cursor=mid_batch),
        "gamma": Deletion(org="gamma", stop_from=NOW, d_s=0.0, step="erase"),
    }
    chs.rows["loom.memory"] = {"beta": 1, "gamma": 1}
    await org_delete.run(600)
    # a share each for acme, beta and the steps after
    assert workers.asked == [("acme", 200)]
    assert workers.accounts.walked == [b.table for b in org_scope.PG_ORG_BATCHES[1:]]
    assert chs.deletes == [("loom.memory", ["beta", "gamma"])]
    steps = [(r.org, r.step, r.rounds) for r in store.records.values()]
    assert steps == [("acme", "pg", 0), ("beta", "count", 0), ("gamma", "count", 0)]


async def test_on_a_cell_an_org_that_finishes_its_batches_keeps_a_share_for_its_delete(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """acme's workers confirm at once and acme reaches the erase step in the pass, so beta's
    slow workers are asked for half of what is left, and acme's delete runs in the same
    pass."""
    store, chs = job
    workers = _Workers(monkeypatch, "acme")
    store.states = dict.fromkeys(("acme", "beta"), "deleting")
    store.records = {
        o: Deletion(org=o, stop_from=NOW, d_s=0.0, step="pg") for o in ("acme", "beta")
    }
    chs.rows["loom.memory"] = {"acme": 1}
    await org_delete.run(600)
    assert workers.asked == [("acme", 300), ("beta", 299.5)]
    assert chs.deletes == [("loom.memory", ["acme"])]
    steps = [(r.org, r.step, r.rounds) for r in store.records.values()]
    assert steps == [("acme", "count", 0), ("beta", "pg", 0)]


# The module's own functions, which the `job` fixture replaces.
_DELETE_RUNNING = org_scope.delete_running
_DELETE_ORGS = org_scope.delete_orgs


class _BatchLogs:
    """`loom.content_batch_logs` by org id, on the cell's ClickHouse, whose deletes run
    until `finish`."""

    def __init__(self, engine: str = "SharedMergeTree") -> None:
        self.engine = engine
        self.held = {7: 3, 8: 2}
        self.running: list[int] = []
        self.sent: list[str] = []
        self.waits: list[float | None] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        if "system.mutations" in sql:
            return {"n": len(self.running), "reason": ""}
        assert "FROM system.tables" in sql
        return {"engine": self.engine}

    async def query_all(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.sent.append(f"count {settings}")
        ids = params["org_ids"]
        return [{"org_id": i, "n": self.held[i]} for i in ids if i in self.held]

    async def execute(self, sql: str, **_: Any) -> None:
        self.sent.append(sql)

    async def delete(
        self, table: str, *, where: str, params: dict[str, Any], ch: Any, wait_s: float | None
    ) -> None:
        assert org_scope._MARK in where  # what `delete_running` and an operator find it by
        self.sent.append(f"delete {table} {params['org_ids']}")
        self.waits.append(wait_s)
        self.running = list(params["org_ids"])
        raise MutationStillRunning(table)

    def finish(self) -> None:
        for i in self.running:
            self.held.pop(i)
        self.running = []


# The content ids the orgs' deletions kept at their content key step.
_KEPT_IDS = {"acme": 7, "beta": 8}

_EVERY_REPLICA = "clusterAllReplicas({c:String}, system.mutations)"


class _TwoReplicas:
    """Two replicas of a Replicated Loom database, read through clickhouse-local: the job's
    delete of `loom.chunks` is done on replica 1, the one a statement reaches, and on
    replica 2 still running, where it last failed on a part, or not listed yet."""

    _COMMAND = "'DELETE WHERE (''loom.org_delete'' = ''loom.org_delete'')'"
    _LISTS = (
        "CREATE TABLE loom.replica_mutations (replica UInt8, database String, table String, "
        "mutation_id String, command String, is_done UInt8, latest_fail_reason String) "
        "ENGINE = Memory",
        "CREATE TABLE loom.replica_servers (cluster String) ENGINE = Memory",
        "INSERT INTO loom.replica_servers VALUES ('loom'), ('loom')",
        f"INSERT INTO loom.replica_mutations VALUES (1, 'loom', 'chunks', '0000000001', "
        f"{_COMMAND}, 1, '')",
    )
    _RUNNING = (
        f"INSERT INTO loom.replica_mutations VALUES (2, 'loom', 'chunks', '0000000001', "
        f"{_COMMAND}, 0, 'Code: 241. MEMORY_LIMIT_EXCEEDED')"
    )

    def __init__(self, other: str) -> None:
        self.setup = [*self._LISTS, *([self._RUNNING] if other == "running" else [])]

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        if sql == replicas.CLUSTER_SQL:
            return {"replicated": 1, "n": 2}
        if _EVERY_REPLICA in sql:
            sql = sql.replace(_EVERY_REPLICA, "loom.replica_mutations")
            sql = sql.replace("system.clusters", "loom.replica_servers")
        else:  # the connected replica's own list
            sql = sql.replace(
                "system.mutations", "(SELECT * FROM loom.replica_mutations WHERE replica = 1)"
            )
        rows = run(self.setup, sql, params)
        return rows[0] if rows else None


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("other", "reason"),
    [("running", "Code: 241. MEMORY_LIMIT_EXCEEDED"), ("unlisted", "")],
)
async def test_a_delete_another_replica_has_not_finished_is_found_running(
    monkeypatch: pytest.MonkeyPatch, other: str, reason: str
) -> None:
    """Fails when the job reads the replica its statement reaches alone, or counts a
    replica that does not list the delete yet as done with it: replica 1 finished the
    delete and counts none of the org's rows, while replica 2 still holds and serves
    them, so the job would count the table clean and go on."""
    monkeypatch.setattr(mutations, "replica_cluster", replicas.cluster)
    ch: Any = _TwoReplicas(other)
    assert await _DELETE_RUNNING("loom.chunks", ch=ch) == reason


class _NamespacesOnReplicas:
    """`loom.namespaces` read on two replicas: replica 1, which a statement reaches, has
    run the drop of the org's partition, and replica 2 still holds its rows."""

    def __init__(self) -> None:
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        assert sql == replicas.CLUSTER_SQL
        return {"replicated": 1, "n": 2}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.reads.append((sql, dict(params or {})))
        return [{"org": "acme", "n": 4}] if "clusterAllReplicas" in sql else []


async def test_the_namespaces_a_replica_still_holds_keep_the_org_s_deletion_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drop of an org's `loom.namespaces` partition answers before any replica has run
    it (`alter_sync = 0`). Fails when the count that closes the deletion reads the replica
    it reaches alone, which has run it, while another still serves the org's namespaces."""
    monkeypatch.setattr(mutations, "replica_cluster", replicas.cluster)
    ch: Any = _NamespacesOnReplicas()
    assert await org_scope.count_orgs(org_scope.NAMESPACES, ["acme"], ch=ch) == {"acme": 4}
    ((sql, params),) = ch.reads
    assert "FROM clusterAllReplicas({c:String}, view(SELECT org, count() AS held" in sql
    assert sql.endswith("SETTINGS skip_unavailable_shards = 0") and params["c"] == "loom"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_count_of_every_replica_runs_on_the_namespaces_table() -> None:
    """The count of every replica, its cluster read as one replica's `view()`, on the
    production table. Fails on a statement ClickHouse refuses."""
    sql = org_scope._COUNT_ON_REPLICAS_SQL.format(table=org_scope.NAMESPACES)
    one = sql.replace("clusterAllReplicas({c:String}, view(", "view(").replace(
        "GROUP BY org)) GROUP BY", "GROUP BY org) GROUP BY"
    )
    assert one != sql
    rows = run([ddl_of("namespaces")], one, {"orgs": ["acme"], "c": "loom"})
    assert rows == []


def _kept_ids(monkeypatch: pytest.MonkeyPatch, kept: dict[str, int]) -> None:
    """The deletions of `kept`'s orgs kept their content ids: the job reads them off its
    records, as its content key step left them."""

    def _ids(records: list[Deletion]) -> dict[int, str]:
        return {kept[r.org]: r.org for r in records if r.org in kept}

    monkeypatch.setattr(org_delete, "_content_ids", _ids)


def _content_ids(monkeypatch: pytest.MonkeyPatch, logs: _BatchLogs) -> None:
    async def _ids(sql: str, orgs: list[str]) -> list[dict[str, Any]]:
        assert "FROM loom.org_deletions WHERE org = ANY($1::text[]) AND content ? 'org_id'" in sql
        return [{"org": o, "org_id": _KEPT_IDS[o]} for o in orgs if o in _KEPT_IDS]

    monkeypatch.setattr(pg, "fetch", _ids)
    monkeypatch.setattr(org_scope, "_default_client", lambda: logs)
    monkeypatch.setattr(org_scope, "run_lightweight_delete", logs.delete)
    _kept_ids(monkeypatch, _KEPT_IDS)


@pytest.mark.parametrize("engine", ["SharedMergeTree", "ReplicatedMergeTree"])
async def test_batch_logs_are_counted_by_the_kept_content_id_once_every_acknowledged_row_shows(
    monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    """Fails when a count reads another org's rows, or a replica that has not fetched an
    acknowledged row."""
    logs = _BatchLogs(engine)
    _content_ids(monkeypatch, logs)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    ids = await org_deletions.content_ids(["acme", "unplaced"])
    assert await org_scope.count_batch_logs(ids) == {"acme": 3}
    if engine == "ReplicatedMergeTree":
        sync = "SYSTEM SYNC REPLICA loom.content_batch_logs LIGHTWEIGHT"
        assert logs.sent == [sync, "count None"]
    else:
        assert logs.sent == ["count {'select_sequential_consistency': 1}"]


async def test_the_job_reaches_the_batch_logs_under_the_postgres_authority_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Ch:
        async def query_all(self, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
            return []

    ch: Any = _Ch()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert org_scope.BATCH_LOGS not in await org_scope.org_tables(ch=ch)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert org_scope.BATCH_LOGS in await org_scope.org_tables(ch=ch)


@pytest.mark.parametrize(
    ("engine", "key", "drops"),
    [
        ("ReplicatedReplacingMergeTree", "org", True),
        ("ReplicatedReplacingMergeTree", "org, namespace", False),
        ("ReplicatedReplacingMergeTree", "cityHash64(org) % 16", False),
        ("ReplicatedReplacingMergeTree", "", False),
        ("SharedReplacingMergeTree", "org", False),
    ],
)
async def test_the_registry_loses_an_orgs_partition_only_where_it_has_one_for_each(
    monkeypatch: pytest.MonkeyPatch, engine: str, key: str, drops: bool
) -> None:
    """Fails when a replicated registry partitioned by org is emptied by a mutation, after
    which every sequentially consistent read of it answers code 289, or when another
    registry loses a partition, which may hold other orgs' rows."""
    sent: list[tuple[str, dict[str, Any]]] = []
    mutated: list[str] = []

    class _Ch:
        async def query_one(self, _sql: str, params: Any = None) -> dict[str, Any]:
            assert params["name"] == "namespaces"
            return {"partition_key": key}

        async def execute(self, sql: str, params: Any = None) -> None:
            sent.append((sql, params))

    async def _mutation(table: str, **_: Any) -> None:
        mutated.append(table)

    monkeypatch.setattr(org_scope, "run_mutation", _mutation)
    ch: Any = _Ch()
    await _DELETE_ORGS("loom.namespaces", engine, ["acme", "beta"], wait_s=60, ch=ch)
    if drops:
        assert [p for _, p in sent] == [{"org": "acme"}, {"org": "beta"}] and mutated == []
        assert all("DROP PARTITION {org:String}" in sql for sql, _ in sent)
        # A wait for the replicas that fails would leave the part's name in Keeper.
        assert all("alter_sync = 0" in sql for sql, _ in sent)
    else:
        assert sent == [] and mutated == ["loom.namespaces"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("key", "one_an_org"),
    [("org", True), ("(org, namespace)", False), ("cityHash64(org) % 16", False)],
)
async def test_the_partition_key_is_read_as_clickhouse_prints_it(
    tmp_path: Path, key: str, one_an_org: bool
) -> None:
    ch: Any = KeptCH(
        tmp_path,
        "CREATE TABLE loom.namespaces (org LowCardinality(String), namespace String) "
        f"ENGINE = MergeTree PARTITION BY {key} ORDER BY (org, namespace)",
    )
    assert await org_scope._one_partition_an_org(ch) is one_an_org


_REPLICATED = "ReplicatedReplacingMergeTree"
_DROP_REFUSED = DatabaseError("Code: 497. DB::Exception: loom: Not enough privileges")
_DROP_CUT = BackendTimeoutError("ClickHouse ddl statement exceeded 5 s")
_DROP_BUSY = OverloadedError("every ClickHouse connection of this process is busy")


class _Registry:
    """A replicated registry partitioned by org, whose drop of beta's partition runs `fail`."""

    def __init__(self, chs: _Tables, fail: Callable[[], Awaitable[Any]]) -> None:
        self.chs, self.fail = chs, fail
        self.sent: list[str] = []

    async def query_one(self, _sql: str, _params: Any = None, **_: Any) -> dict[str, Any]:
        return {"partition_key": "org"}

    async def execute(self, _sql: str, params: Any = None) -> None:
        self.sent.append(params["org"])
        if params["org"] == "beta":
            await self.fail()
        self.chs.rows["loom.namespaces"].pop(params["org"])


def _raising(error: Exception) -> Callable[[], Awaitable[Any]]:
    async def fail() -> None:
        raise error

    return fail


async def _hanging() -> None:
    await asyncio.sleep(60)


async def _retried() -> None:
    """A drop on a replica that lost Keeper, which the client sends again on two more
    connections: 2.1 s in all."""

    async def attempt() -> None:
        await asyncio.sleep(0.7)
        raise DatabaseError("Code: 242. DB::Exception: Table is in readonly mode")

    await _client()._with_retry("execute", attempt, cls="ddl")


@pytest.mark.parametrize(
    ("fail", "end", "why"),
    [
        (_hanging, "cut", "did not end in its time"),
        (_retried, "cut", "did not end in its time"),
        (_raising(_DROP_CUT), "cut", "exceeded 5 s"),
        (_raising(DatabaseError("Code: 159. DB::Exception: Timeout exceeded")), "cut", "159"),
        (_raising(_DROP_BUSY), "later", "connection of this process is busy"),
        (_raising(_DROP_REFUSED), "refused", "Not enough privileges"),
    ],
    ids=["hangs", "retried", "the client's bound", "the server's bound", "503", "refused"],
)
async def test_a_partition_drop_that_fails_holds_its_own_org_alone(
    monkeypatch: pytest.MonkeyPatch, fail: Callable[[], Awaitable[Any]], end: str, why: str
) -> None:
    """Fails when an org after one whose drop fails keeps its partition or is named as left,
    when the client's retries run past the drop's share, or when a passing failure reads as
    a refusal."""
    monkeypatch.setattr(org_scope, "_DROP_S", 0.0)
    chs = _Tables(["loom.namespaces"])
    chs.rows["loom.namespaces"] = {"acme": 1, "beta": 1, "gamma": 1}
    ch: Any = _Registry(chs, fail)
    started = time.monotonic()
    with pytest.raises(org_scope.DropsLeft, match=f"2 of 3 .*{why}.*: 'beta'") as stopped:
        await _DELETE_ORGS(
            "loom.namespaces", _REPLICATED, ["acme", "beta", "gamma"], wait_s=3, ch=ch
        )
    assert time.monotonic() - started < 1.9
    assert stopped.value.left == {"beta": end}
    assert chs.rows["loom.namespaces"] == {"beta": 1}


async def test_no_partition_drop_is_sent_once_the_time_is_out() -> None:
    ch: Any = _Registry(_Tables([]), _hanging)
    with pytest.raises(org_scope.DropsLeft, match="0 of 2 .*: 'acme', 'beta'") as stopped:
        await _DELETE_ORGS("loom.namespaces", _REPLICATED, ["acme", "beta"], wait_s=0, ch=ch)
    assert stopped.value.left == {"acme": "later", "beta": "later"} and ch.sent == []


async def test_a_partition_drop_with_less_than_the_least_time_left_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a drop gets what little the ones before it left, and counts as cut."""
    monkeypatch.setattr(org_scope, "_DROP_S", 0.4)
    ch: Any = _Registry(_Tables([]), _hanging)
    with pytest.raises(org_scope.DropsLeft) as stopped:
        await _DELETE_ORGS("loom.namespaces", _REPLICATED, ["beta", "gamma"], wait_s=0.6, ch=ch)
    assert stopped.value.left == {"beta": "cut", "gamma": "later"} and ch.sent == ["beta"]


async def test_the_partition_drops_error_names_every_org_left() -> None:
    """Fails when an org is left out of the log line, which has the only word of its error."""

    class _Refusing(_Registry):
        async def execute(self, _sql: str, params: Any = None) -> None:
            raise _DROP_BUSY if params["org"] == "o7" else _DROP_REFUSED

    ch: Any = _Refusing(_Tables([]), _hanging)
    orgs = [f"o{i}" for i in range(8)]
    with pytest.raises(org_scope.DropsLeft) as stopped:
        await _DELETE_ORGS("loom.namespaces", _REPLICATED, orgs, wait_s=600, ch=ch)
    refused = ", ".join(map(repr, orgs[:7]))
    assert f"Not enough privileges: {refused}; " in str(stopped.value)
    assert str(stopped.value).endswith("is busy: 'o7'")


@pytest.mark.parametrize(
    ("error", "rounds", "step", "gauge", "advice"),
    [
        (_DROP_CUT, 3, "stuck", {"waiting": 0, "stuck": 1}, "system.replication_queue"),
        (
            _DROP_REFUSED,
            3,
            "stuck",
            {"waiting": 0, "stuck": 1},
            "fix the cause that the org_delete",
        ),
        (_DROP_BUSY, 0, "delete", {"waiting": 1, "stuck": 0}, ""),
    ],
    ids=["out of time", "refused", "503"],
)
async def test_a_partition_drop_that_fails_at_every_pass_counts_rounds_for_its_org_alone(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    rounds: int,
    step: str,
    gauge: dict[str, int],
    advice: str,
) -> None:
    """Fails when an org whose partition is gone waits for the one whose drop fails or reads
    stuck with it, when that one never reads stuck or does for a passing failure, when a
    passing failure is left out of the waiting gauge, when the tables after the registry keep their rows, or when the log names no cause or sends the
    operator after a mutation."""
    store, chs = job
    registry: Any = _Registry(chs, _raising(error))

    async def tables() -> dict[str, str]:
        return {"loom.namespaces": _REPLICATED, "loom.tasks": "MergeTree"}

    async def delete(table: str, engine: str, orgs: list[str], *, wait_s: float) -> None:
        if table == "loom.namespaces":
            await _DELETE_ORGS(table, engine, orgs, wait_s=wait_s, ch=registry)
        else:
            await chs.delete_orgs(table, engine, orgs, wait_s=wait_s)

    monkeypatch.setattr(org_scope, "org_tables", tables)
    monkeypatch.setattr(org_scope, "delete_orgs", delete)
    gauges: list[dict[str, int]] = []
    monkeypatch.setattr(org_delete.metrics, "record_org_delete", lambda **kw: gauges.append(kw))
    orgs = ("acme", "beta", "gamma")
    store.states = dict.fromkeys(orgs, "deleting")
    chs.rows = {"loom.namespaces": dict.fromkeys(orgs, 1), "loom.tasks": dict.fromkeys(orgs, 1)}

    def steps() -> dict[str, tuple[str, int]]:
        return {org: (store.records[org].step, store.records[org].rounds) for org in orgs}

    await _passes(store, 0, 4200)
    assert chs.rows == {"loom.namespaces": {"beta": 1}, "loom.tasks": {}}
    first = min(rounds, 1)
    assert steps() == {"acme": ("count", 0), "beta": ("delete", first), "gamma": ("count", 0)}
    await _passes(store, 4300, 4400)
    assert steps() == {"acme": ("done", 0), "beta": (step, rounds), "gamma": ("done", 0)}
    assert gauges[-1] == gauge
    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len([m for m in lines if "loom.namespaces: " in m and m.endswith(": 'beta'")]) == 3
    stuck = [m for m in lines if "is stuck" in m]
    assert len(stuck) == (step == "stuck")
    assert all(advice in m and "loom org erase" in m and "KILL" not in m for m in stuck)


async def test_partition_drops_with_little_of_the_pass_left_count_no_round(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org reads stuck because other work took the passes' time."""
    store, _chs = job

    async def tables() -> dict[str, str]:
        return {"loom.namespaces": _REPLICATED}

    async def held(_table: str, orgs: list[str]) -> dict[str, int]:
        return dict.fromkeys(orgs, 1)

    async def delete(*_: Any, **__: Any) -> None:
        raise org_scope.DropsLeft("0 of 1 partition drops ended", {"acme": "cut"})

    monkeypatch.setattr(org_scope, "org_tables", tables)
    monkeypatch.setattr(org_scope, "count_orgs", held)
    monkeypatch.setattr(org_scope, "delete_orgs", delete)
    monkeypatch.setattr(org_delete._Pass, "left_s", lambda self: self.budget_s / 2)
    store.states = {"acme": "deleting"}
    await _passes(store, 0, 4200, 4300, 4400, 4500)
    assert (store.records["acme"].step, store.records["acme"].rounds) == ("delete", 0)


async def test_a_batch_log_delete_that_outlasts_its_pass_is_waited_for_and_sent_once(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the delete waits past the pass, a later pass sends it again while it runs,
    a round is counted for it, or another org's rows go."""
    store, _chs = job
    logs = _BatchLogs()
    _content_ids(monkeypatch, logs)

    async def _only() -> dict[str, str]:
        return {org_scope.BATCH_LOGS: "MergeTree"}

    monkeypatch.setattr(org_scope, "org_tables", _only)
    monkeypatch.setattr(org_scope, "delete_running", _DELETE_RUNNING)
    monkeypatch.setattr(org_scope, "delete_orgs", _DELETE_ORGS)
    store.states = {"acme": "deleting"}
    await _passes(store, 0, 4200, 4300)
    assert (store.records["acme"].step, store.records["acme"].rounds) == ("delete", 0)
    deletes = [s for s in logs.sent if s.startswith("delete")]
    assert deletes == ["delete loom.content_batch_logs [7]"]
    (wait,) = logs.waits
    assert wait is not None and 0 < wait <= 600  # the pass's budget
    logs.finish()
    await _passes(store, 4400, 4500)
    assert store.records["acme"].step == "done" and logs.held == {8: 2}


class _Unread:
    """Batch logs at the job's delete and count steps: acme's deletion kept a content id
    and beta's none; what `fault` names fails."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, chs: _Tables) -> None:
        self.fault = ""
        self.counts = 0
        self.statement_s = 0.0  # of a count that hangs

        async def _with_logs() -> dict[str, str]:
            return {**await chs.org_tables(), org_scope.BATCH_LOGS: "MergeTree"}

        monkeypatch.setattr(org_scope, "org_tables", _with_logs)
        monkeypatch.setattr(org_scope, "count_batch_logs", self.count)
        _kept_ids(monkeypatch, {"acme": 7})

    async def count(self, ids: dict[int, str]) -> dict[str, int]:
        self.counts += 1
        if self.fault == "count":
            raise RuntimeError("the replica did not sync")
        if self.fault == "hang":
            for _ in range(3):  # three statements, each shorter than the pass's time left
                await asyncio.sleep(self.statement_s)
        return {}


def _at(store: _Store, step: str, *orgs: str) -> None:
    store.states = dict.fromkeys(orgs, "deleting")
    store.records = {o: Deletion(org=o, stop_from=NOW, d_s=0.0, step=step) for o in orgs}


@pytest.mark.parametrize("step", ["delete", "count"])
async def test_batch_logs_that_cannot_be_counted_hold_only_the_orgs_that_may_have_some(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Fails when a failed replica sync or count closes the org, counts it no round, or
    holds or charges an org with no content namespace."""
    store, chs = job
    logs = _Unread(monkeypatch, chs)
    _at(store, step, "acme", "beta")
    logs.fault = "count"
    await org_delete.run(600)
    acme, beta = store.records["acme"], store.records["beta"]
    assert (acme.step, acme.rounds) == (step, 1)
    assert (beta.step, beta.rounds) == ("count" if step == "delete" else "done", 0)
    logs.fault = ""
    await _passes(store, 100, 200)
    assert store.records["acme"].step == store.records["beta"].step == "done"


async def test_a_batch_log_delete_that_fails_holds_only_the_orgs_with_batch_logs(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed batch-log delete ends the pass, or holds an org with none."""
    store, chs = job
    _Unread(monkeypatch, chs)

    async def held(_ids: dict[int, str]) -> dict[str, int]:
        return {"acme": 2}

    async def away(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("the service is away")

    monkeypatch.setattr(org_scope, "count_batch_logs", held)
    monkeypatch.setattr(org_scope, "delete_batch_logs", away)
    _at(store, "delete", "acme", "beta")
    await org_delete.run(600)
    acme, beta = store.records["acme"], store.records["beta"]
    assert (acme.step, acme.rounds, beta.step, beta.rounds) == ("delete", 1, "count", 0)


async def test_batch_logs_uncounted_for_want_of_time_cost_no_round(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a pass with no time left starts the count, charges an org for it, or holds
    an org that has no batch logs."""
    store, chs = job
    logs = _Unread(monkeypatch, chs)
    _at(store, "count", "acme", "beta")
    with caplog.at_level("INFO"):
        await org_delete.run(0)  # the pass's time is spent
    assert logs.counts == 0 and "wait for the next pass: 'acme'" in caplog.text
    assert (store.records["acme"].step, store.records["acme"].rounds) == ("count", 0)
    assert store.records["beta"].step == "done"  # it holds no batch logs to count


@pytest.fixture
async def clock(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ManualClock]:
    """The job and the running loop on one manual clock."""
    needs_session_loop(request)
    manual = ManualClock(t=1000.0)
    monkeypatch.setattr(org_delete, "time", manual)
    with idle_time(asyncio.get_running_loop(), manual):
        yield manual


@pytest.mark.parametrize("step", ["delete", "count"])
async def test_a_batch_log_count_that_hangs_for_most_of_a_pass_costs_a_round(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    clock: ManualClock,
    step: str,
) -> None:
    """Fails when a sync whose own limit is past the pass keeps its org at the step for good, runs
    past the pass, or charges an org with no batch logs."""
    store, chs = job
    logs = _Unread(monkeypatch, chs)
    logs.fault, logs.statement_s = "hang", 250.0
    _at(store, step, "acme", "beta")
    for done in range(1, org_delete.ROUNDS + 1):
        started = clock.t
        await org_delete.run(600)
        assert clock.t - started == pytest.approx(600)
        assert store.records["acme"].rounds == done
    acme, beta = store.records["acme"], store.records["beta"]
    assert acme.step == "stuck" and acme.cursor is not None
    assert acme.cursor["failed"] == f"the count of {org_scope.BATCH_LOGS} failed: TimeoutError"
    assert "it did not end in the 600 s the pass had left" in caplog.text
    assert "failing or hanging replica sync" in caplog.text
    assert beta.rounds == 0 and beta.step != step


@pytest.mark.parametrize("step", ["delete", "count"])
async def test_a_batch_log_count_other_work_left_little_time_costs_no_round(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
    step: str,
) -> None:
    """Fails when an org is charged for time other work took, however many passes do it, or
    the count's statements, each within the time left, together run past it."""
    store, chs = job
    logs = _Unread(monkeypatch, chs)
    logs.fault, logs.statement_s = "hang", 150.0

    async def _slow(table: str, orgs: list[str]) -> dict[str, int]:
        clock.advance(200)  # each of the two tables before the batch logs
        return {}

    monkeypatch.setattr(org_scope, "count_orgs", _slow)
    _at(store, step, "acme")
    for passes in range(1, org_delete.ROUNDS + 2):
        await org_delete.run(600)
        assert logs.counts == passes
        assert (store.records["acme"].step, store.records["acme"].rounds) == (step, 0)


@pytest.mark.parametrize(("left_s", "rounds"), [(299, 0), (300, 0), (301, 1)])
async def test_a_cut_batch_log_count_costs_a_round_past_half_the_passs_budget(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
    left_s: int,
    rounds: int,
) -> None:
    store, chs = job
    logs = _Unread(monkeypatch, chs)
    logs.fault, logs.statement_s = "hang", 250.0

    async def _slow(table: str, orgs: list[str]) -> dict[str, int]:
        if table == "loom.memory":
            clock.advance(600 - left_s)
        return {}

    monkeypatch.setattr(org_scope, "count_orgs", _slow)
    _at(store, "count", "acme")
    await org_delete.run(600)
    assert logs.counts == 1
    assert (store.records["acme"].step, store.records["acme"].rounds) == ("count", rounds)


@pytest.mark.parametrize("refusal", [RuntimeError("Code: 497"), TimeoutError()])
async def test_a_batch_log_delete_clickhouse_refuses_holds_and_names_its_orgs_alone(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    refusal: Exception,
) -> None:
    """Fails when a DELETE that is refused, or not answered in time, ends the pass, holds an
    org with no batch logs, or leaves the stuck org's advice without the delete."""
    store, chs = job
    _Unread(monkeypatch, chs)
    sent: list[str] = []

    async def _held(_ids: dict[int, str]) -> dict[str, int]:
        return {"acme": 2}

    async def _refused(table: str, **_kw: Any) -> None:
        sent.append(table)
        raise refusal

    monkeypatch.setattr(org_scope, "count_batch_logs", _held)
    monkeypatch.setattr(org_scope, "delete_orgs", _DELETE_ORGS)
    monkeypatch.setattr(org_scope, "_default_client", lambda: None)
    monkeypatch.setattr(org_scope, "run_lightweight_delete", _refused)
    _at(store, "delete", "acme", "beta")
    store.records["acme"].rounds = org_delete.ROUNDS - 1
    await org_delete.run(600)
    acme, beta = store.records["acme"], store.records["beta"]
    assert sent == [org_scope.BATCH_LOGS]
    assert acme.step == "stuck" and acme.cursor is not None
    why = f"the delete of {org_scope.BATCH_LOGS} failed: {type(refusal).__name__}"
    assert acme.cursor["failed"] == why
    assert f"count or delete of {org_scope.BATCH_LOGS}" in caplog.text
    assert (beta.step, beta.rounds) == ("count", 0)


async def test_a_stuck_org_names_the_failed_delete_and_the_unread_batch_logs(
    job: tuple[_Store, _Tables],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, chs = job
    _Unread(monkeypatch, chs).fault = "count"
    _at(store, "delete", "acme")
    store.records["acme"].rounds = org_delete.ROUNDS - 1
    chs.rows["loom.memory"] = {"acme": 1}
    chs.failing = {"loom.memory"}
    await org_delete.run(600)
    acme = store.records["acme"]
    assert acme.step == "stuck" and acme.cursor is not None
    why = acme.cursor["failed"]
    assert "the delete on loom.memory failed" in why
    assert "the count of loom.content_batch_logs failed" in why
    assert "fix the failing or hanging replica sync" in caplog.text
    assert "clear that delete first" in caplog.text


async def test_one_orgs_failed_erase_stops_no_other_org(
    job: tuple[_Store, _Tables], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, chs = job
    store.states = {"acme": "deleting", "beta": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1, "beta": 1}

    async def _drop(org: str, _scope: str) -> None:
        if org == "acme":
            raise RuntimeError("the transfer table is away")

    monkeypatch.setattr(org_delete, "drop_instance_transfers", _drop)
    await _passes(store, 0, 4200)
    assert chs.deletes == [("loom.memory", ["beta"])]
    assert (store.records["acme"].step, store.records["acme"].rounds) == ("erase", 1)
    await _passes(store, 4300, 4400)
    acme = store.records["acme"]
    assert acme.step == "stuck" and acme.cursor["failed"] == "RuntimeError"
    assert store.records["beta"].step == "done"


async def test_an_org_made_active_again_cancels_its_deletion_and_a_new_one_waits_again(
    job: tuple[_Store, _Tables],
) -> None:
    store, chs = job
    store.states = {"acme": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1}
    await _passes(store, 0)
    # A build before this one reactivated it after a rollback.
    store.states = {"acme": "active"}
    await _passes(store, 4200, 4300)
    assert not chs.deletes and store.records["acme"].step == "cancelled"
    assert store.saved.count(("acme", "cancelled")) == 1
    # Deleted again: a new record, whose stop wait counts from now.
    store.states = {"acme": "deleting"}
    await _passes(store, 5000)
    assert store.records["acme"].step == "wait"
    await _passes(store, 9199)
    assert not chs.deletes
    await _passes(store, 9200)
    assert chs.deletes == [("loom.memory", ["acme"])]


async def test_one_delete_a_table_names_every_org_due_up_to_a_thousand(
    job: tuple[_Store, _Tables],
) -> None:
    store, chs = job
    orgs = [f"o{n:04d}" for n in range(1200)]
    store.states = dict.fromkeys(orgs, "deleting")
    chs.rows["loom.memory"] = dict.fromkeys(orgs, 1)
    await _passes(store, 0, 4200)
    assert len(chs.deletes) == 1 and chs.deletes[0][1] == orgs[:1000]
    await _passes(store, 4300)
    assert len(chs.deletes) == 2 and chs.deletes[1][1] == orgs[1000:]


async def test_no_delete_is_issued_while_the_tables_last_one_runs(
    job: tuple[_Store, _Tables],
) -> None:
    store, chs = job
    store.states = {"acme": "deleting"}
    chs.rows["loom.memory"] = {"acme": 1}
    chs.running = {"loom.memory"}
    await _passes(store, 0, 4200, 4300)
    assert not chs.deletes and store.records["acme"].step == "delete"
    chs.running = set()
    await _passes(store, 4400)
    assert chs.deletes == [("loom.memory", ["acme"])]


async def test_the_job_writes_no_erasure_request_or_ledger_row() -> None:
    """The build before this one reads those; it could not judge an org's deletion."""
    import inspect

    from server.erasure.app import org_delete as job_module

    for module in (job_module, org_deletions, org_scope):
        source = inspect.getsource(module)
        assert "erasure_requests (" not in source and "erasure_ledger (" not in source


async def test_where_no_org_is_deleted_a_pass_reads_its_record_only(
    job: tuple[_Store, _Tables],
) -> None:
    store, chs = job
    assert await org_delete.run(600) == {"orgs": 0}
    assert not chs.deletes and not store.saved


@pytest.mark.parametrize("case", ["auth_off", "postgres_no_router"])
async def test_a_deployment_with_no_directory_runs_no_deletion(
    local: _Reads, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "auth_off":
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    else:
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", "postgresql:///loom")
    assert not org_delete.serves()
    assert await org_delete.run(600) == {"orgs": 0}


async def test_the_stop_bound_is_the_largest_deadline_of_the_enabled_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.workers import registry, status_store

    monkeypatch.setattr(registry, "enabled_worker_names", lambda: ["a", "b", "free"])
    monkeypatch.setattr(registry, "ORG_PICKS", {"a": "", "b": "", "c": ""})
    monkeypatch.setattr(
        registry, "pass_deadline_seconds", {"a": 900.0, "b": 60.0, "free": 9999.0}.__getitem__
    )

    async def _rows(**_k: Any) -> list[dict[str, Any]]:
        # b's last pass ran under a higher deadline; c is disabled.
        return [{"worker": "b", "deadline_s": 1800.0}, {"worker": "c", "deadline_s": 99999.0}]

    monkeypatch.setattr(status_store, "latest_rows", _rows)
    # "free" writes no org's rows: it is in no ORG_PICKS row.
    deadlines = await org_delete.worker_deadlines()
    assert deadlines == {"a": 900.0, "b": 1800.0}
    _org_holds(monkeypatch, repository=False)
    assert await org_delete.stop_bound_s("acme", deadlines) == 1800.0
    # A content writer appends its closing record at its idle release, after the last write.
    monkeypatch.setattr(settings, "content_writer_idle_release_seconds", 7200)
    # No writer listener, no writer.
    assert await org_delete.stop_bound_s("acme", deadlines) == 1800.0
    monkeypatch.setattr(settings, "content_writer_port", 7800)
    bound = await org_delete.stop_bound_s("acme", deadlines)
    assert bound > 1800 + 7200 + settings.content_writer_batch_seconds + rmt_carry.send_bound_s()


def _org_holds(monkeypatch: pytest.MonkeyPatch, *, repository: bool) -> None:
    """The org's repository registry row, as the record's read answers it."""
    from server.code.domain.index import repos

    async def _repository(org: str) -> bool:
        return repository

    monkeypatch.setattr(org_deletions, "held_repository", _repository)
    monkeypatch.setattr(repos, "operator_orgs", frozenset)


@pytest.mark.parametrize(
    ("repository", "operator", "expected"),
    [
        # The picked workers alone: a CLI upload's batches need no repository entry.
        (False, False, 900.0),
        (True, False, 7200.0),  # a repository registry row, active or removed
        (False, True, 7200.0),  # an operator entry names the org
    ],
)
async def test_the_stop_bound_counts_the_workers_that_can_write_the_orgs_rows(
    monkeypatch: pytest.MonkeyPatch, repository: bool, operator: bool, expected: float
) -> None:
    from server.code.domain.index import repos

    deadlines = {
        "memory_consolidation": 60.0,
        "code_scip_apply": 120.0,
        "code_scip_full": 7200.0,  # a repository worker
        "instance_transfers": 900.0,  # counts for every org
    }
    _org_holds(monkeypatch, repository=repository)
    if operator:
        monkeypatch.setattr(repos, "operator_orgs", lambda: frozenset({"acme"}))
    assert await org_delete.stop_bound_s("acme", deadlines) == expected


def test_the_job_runs_hourly_and_never_more_often_than_every_ten_minutes() -> None:
    from pydantic import ValidationError

    from server.settings.catalog import ErasureSettings

    assert ErasureSettings().org_delete_interval_seconds == 3600
    with pytest.raises(ValidationError):
        ErasureSettings.model_validate({"org_delete_interval_seconds": 599})


async def test_loom_org_erase_refuses_an_org_not_deleted_and_answers_for_each_deletion_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = {"acme": "suspended", "gone": "deleted", "new": "deleting", "waiting": "deleting"}

    async def _state(org: str) -> str:
        return states[org]

    reopened: list[tuple[str, str]] = []
    found: dict[str, str | None] = {"gone": "content_keys", "new": None, "waiting": "wait"}

    async def _reopen(org: str, step: str) -> str | None:
        reopened.append((org, step))
        return found[org]

    monkeypatch.setattr(org_deletions, "org_state", _state)
    monkeypatch.setattr(org_deletions, "reopen", _reopen)
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "pg_dsn", "postgresql:///loom")
    with pytest.raises(ValueError, match="suspended"):
        await org_delete.reopen("acme")
    assert "runs again" in await org_delete.reopen("gone")
    assert "stop wait included" in await org_delete.reopen("new")
    # A deletion still in its stop wait is left to it, and the operator is told so.
    assert "stop wait still runs" in await org_delete.reopen("waiting")
    assert reopened == [
        ("gone", "content_keys"),
        ("new", "content_keys"),
        ("waiting", "content_keys"),
    ]


async def test_a_carried_deletion_goes_only_to_a_router_that_answers_deleting_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.workers import org_directory_sync

    sent: list[dict[str, Any]] = []

    async def _ask(what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        sent.append(kw["json"])
        return {}

    monkeypatch.setattr(org_directory_sync, "ask", _ask)
    mine = {"org": "acme", "version": 4, "state": "deleted"}
    await org_directory_sync._carry(mine, {"org": "acme", "suspended_at": None})
    await org_directory_sync._carry(
        mine, {"org": "acme", "suspended_at": None, "deleting_at": None}
    )
    assert sent == [{"org": "acme", "version": 4}, mine]


# -- what a deleted org's clients still send -------------------------------------------------


def _request(org: str) -> Any:
    from server.observability import events

    return events.AgentEvent(
        ts=NOW,
        org=org,
        namespace="ns",
        agent="a",
        user_id="u",
        session_id="-",
        operation="memory.get",
        request_id="r",
        latency_ms=0,
        success=False,
        kind="request",
    )


async def test_with_no_router_a_deleted_orgs_refused_calls_leave_no_row_keyed_by_it(
    local: _Reads,
) -> None:
    from server.core.errors import OrgSuspendedError
    from server.observability.events import for_this_cell

    local.states = {"acme": "deleting", "gone": "deleted", "held": "suspended"}
    for org in ("acme", "gone", "held"):
        with pytest.raises(OrgSuspendedError):
            await tenancy.ensure_held(org, principal(Role.WRITER, org=org))
    # Rows of a deleting org would be found by its deletion's count, round after round.
    assert [for_this_cell(_request(o)).org for o in ("acme", "gone")] == ["-", "-"]
    assert for_this_cell(_request("acme")).user_id == "-"
    assert [for_this_cell(_request(o)).org for o in ("held", "other")] == ["held", "other"]


async def test_with_no_router_a_deleted_orgs_items_are_refused(local: _Reads) -> None:
    local.states = {"acme": "deleting", "gone": "deleted", "held": "suspended"}
    # A deleted org stays out of the picks' list, and every item of it is refused.
    refused = await org_registry.work_refused()
    assert refused == ["acme", "held"]
    assert not org_registry.takes_work("gone", refused)
    assert org_registry.takes_work("other", refused)


def test_on_a_cell_a_deleted_orgs_refused_calls_leave_no_row_keyed_by_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(tenancy, "_held", {"acme", "gone", "kept"})
    org_registry._reset_for_tests()
    try:
        found = org_registry.RegistryRead(
            {"acme": "deleting", "kept": "active"}, frozenset(), 0, [], True
        )
        org_registry.apply(found)
        # A deleted org has left the map, which a required registry refuses.
        assert not tenancy.attributable("acme") and not tenancy.attributable("gone")
        assert tenancy.attributable("kept")
    finally:
        org_registry._reset_for_tests()


async def test_a_restore_loads_the_org_feed_to_its_end_or_says_it_did_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import cell_restore
    from server.identity.workers import org_directory_sync

    reads: list[tuple[int, bool]] = []

    async def _read(cell: str) -> tuple[int, bool]:
        return reads.pop(0)

    monkeypatch.setattr(org_directory_sync, "read_feed", _read)
    monkeypatch.setattr(settings, "cell_router_token", "lcr_x")
    # A round that applied no row but did not reach the end reads on.
    reads[:] = [(5, False), (0, False), (0, True)]
    assert await cell_restore._load_orgs("eu-1") and not reads
    monkeypatch.setattr(cell_restore, "_LOAD_ROUNDS", 2)
    reads[:] = [(0, False), (0, False)]
    assert not await cell_restore._load_orgs("eu-1")

    async def _away(cell: str) -> tuple[int, bool]:
        raise RuntimeError("the router is away")

    monkeypatch.setattr(org_directory_sync, "read_feed", _away)
    assert not await cell_restore._load_orgs("eu-1")
    monkeypatch.setattr(settings, "cell_router_token", "")
    assert not await cell_restore._load_orgs("eu-1")
